# tpe_app/views/ayudante_views.py
"""
Vistas para el rol AYUDANTE - Registro de datos históricos y búsqueda de antecedentes
"""

import logging
import unicodedata
from urllib.parse import urlencode
from django.core.exceptions import ValidationError
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.db import connection, transaction
from django.db.models import Q, Count, Value
from django.db.models.functions import Replace, Collate
from django.utils import timezone
from django.http import JsonResponse
from django.urls import reverse
from datetime import date
from ..decorators import rol_requerido
from ..utils.upload_validators import validar_imagen, validar_pdf, client_ip

logger = logging.getLogger(__name__)
from ..models import (
    SIM, PM, PM_SIM, AUTOTPE, ActuadoTSP, VOCAL_TPE, Resolucion, ApelacionTSP, Notificacion, Memorandum,
    DocumentoAdjunto,
)
from ..forms import (
    RESForm, NotificacionForm, RAPForm, ActuadoTSPForm, AUTOTPEHistoricoForm, MemorandumForm,
    PMSIMFormSet, WizardSIMForm, WizardRESForm, WizardRRForm, WizardAUTOTPEForm, WizardRAPForm, WizardRAEEForm, WizardAUTOTSPForm, WizardActuadoTSPForm,
    BuscarSIMHistoricoForm, EditarSIMHistoricoForm
)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_dashboard(request):
    """Dashboard principal del AYUDANTE"""
    from ..models import DocumentoAdjunto

    # Últimos SIM registrados
    ultimos_sim = SIM.objects.all().order_by('-fecha_registro')[:10]

    # Últimas Resoluciones PRIMERA registradas
    ultimas_res = Resolucion.objects.filter(instancia='PRIMERA').order_by('-fecha')[:10]

    # RES sin PDF (panel principal) — solo PRIMERA
    res_con_pdf = set(
        DocumentoAdjunto.objects.filter(resolucion__isnull=False).values_list('resolucion_id', flat=True)
    )
    res_sin_pdf = (
        Resolucion.objects.filter(instancia='PRIMERA')
        .exclude(id__in=res_con_pdf)
        .select_related('sim', 'abogado').order_by('-fecha')[:10]
    )
    total_res_sin_pdf = (
        Resolucion.objects.filter(instancia='PRIMERA')
        .exclude(id__in=res_con_pdf).count()
    )

    # Contadores generales
    total_sim = SIM.objects.count()
    total_res = Resolucion.objects.filter(instancia='PRIMERA').count()
    total_autotpe = AUTOTPE.objects.count()

    # Autos sin PDF
    autos_con_pdf = set(
        DocumentoAdjunto.objects.filter(autotpe__isnull=False).values_list('autotpe_id', flat=True)
    )
    total_autotpe_sin_pdf = AUTOTPE.objects.exclude(id__in=autos_con_pdf).count()

    # RES por año (solo instancia PRIMERA)
    res_por_anio = list(
        Resolucion.objects.filter(instancia='PRIMERA')
        .values('fecha__year')
        .annotate(total=Count('id'))
        .order_by('-fecha__year')
    )

    # Autos TPE por año
    autos_por_anio = list(
        AUTOTPE.objects.values('fecha__year')
        .annotate(total=Count('id'))
        .order_by('-fecha__year')
    )

    # Estadísticas de Personal Militar
    from django.db.models import Q

    total_pm = PM.objects.count()

    # Militares sin foto (ImageField: null o vacío)
    total_pm_sin_foto = PM.objects.filter(foto__isnull=True).count()

    # Militares sin año de promoción
    total_pm_sin_anio_promocion = PM.objects.filter(
        anio_promocion__isnull=True
    ).count()

    # Militares sin CI (DecimalField: solo null)
    total_pm_sin_ci = PM.objects.filter(ci__isnull=True).count()

    sims_institucionales = (
        SIM.objects.filter(tipo='INSTITUCIONAL')
        .prefetch_related('resolucion_set', 'autotpe_set')
        .order_by('-fecha_ingreso')
    )

    context = {
        'ultimos_sim': ultimos_sim,
        'ultimas_res': ultimas_res,
        'res_sin_pdf': res_sin_pdf,
        'total_res_sin_pdf': total_res_sin_pdf,
        'total_sim': total_sim,
        'total_res': total_res,
        'total_autotpe': total_autotpe,
        'total_autotpe_sin_pdf': total_autotpe_sin_pdf,
        'res_por_anio': res_por_anio,
        'autos_por_anio': autos_por_anio,
        'total_pm': total_pm,
        'total_pm_sin_foto': total_pm_sin_foto,
        'total_pm_sin_anio_promocion': total_pm_sin_anio_promocion,
        'total_pm_sin_ci': total_pm_sin_ci,
        'sims_institucionales': sims_institucionales,
    }

    return render(request, 'tpe_app/ayudante/dashboard.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_lista_res(request):
    """Lista de RES filtrada por gestión (año) con: grado, nombres, tipo, notificado"""

    # Parámetro GET: gestion (año), default = año actual
    gestion = request.GET.get('gestion', str(date.today().year))

    try:
        gestion = int(gestion)
    except (ValueError, TypeError):
        gestion = date.today().year

    # Query: Resoluciones PRIMERA del año especificado, ordenadas por grado/apellido
    resoluciones = (
        Resolucion.objects
        .filter(instancia='PRIMERA', fecha__year=gestion)
        .select_related('pm', 'sim')
        .order_by('pm__grado', 'pm__paterno', 'pm__nombre')
    )

    # Opciones de gestión disponibles (años únicos)
    gestiones_disponibles = (
        Resolucion.objects.filter(instancia='PRIMERA')
        .values_list('fecha__year', flat=True)
        .distinct()
        .order_by('-fecha__year')
    )

    context = {
        'resoluciones': resoluciones,
        'gestion_actual': gestion,
        'gestiones_disponibles': gestiones_disponibles,
    }

    return render(request, 'tpe_app/ayudante/lista_res.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_res(request):
    """Registrar una Resolución histórica (sin dictamen previo) + notificación opcional"""
    from ..forms import ResolucionConNotificacionForm

    if request.method == 'POST':
        form = ResolucionConNotificacionForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Crear la Resolución
                    res = Resolucion(
                        sim=form.cleaned_data['sim'],
                        pm=form.cleaned_data['pm'],
                        numero=form.cleaned_data['numero'],
                        fecha=form.cleaned_data['fecha'],
                        tipo=form.cleaned_data['tipo'],
                        texto=form.cleaned_data['texto'],
                        instancia='PRIMERA'
                    )
                    res.save()

                    # Si se proporcionan datos de notificación, crear el registro
                    if form.cleaned_data.get('notif_tipo'):
                        notif = Notificacion(
                            resolucion=res,
                            tipo=form.cleaned_data['notif_tipo'],
                            notificado_a=form.cleaned_data.get('notif_notificado_a', ''),
                            fecha=form.cleaned_data.get('notif_fecha'),
                            hora=form.cleaned_data.get('notif_hora')
                        )
                        notif.save()
                        messages.success(request, f'Resolución {res.numero} registrada con notificación')
                    else:
                        messages.success(request, f'Resolución {res.numero} registrada exitosamente')

                    # Actualizar la fase individual del militar (y recalcular SIM)
                    sim = res.sim
                    if form.cleaned_data.get('notif_tipo'):
                        sim.actualizar_fase_involucrados(fase='EN_ESPERA_RR', estado='PROCESO_EN_EL_TPE', pm=res.pm)
                    else:
                        sim.actualizar_fase_involucrados(fase='1RA_RESOLUCION', estado='PROCESO_EN_EL_TPE', pm=res.pm)

                    return redirect('ayudante_lista_res')
            except Exception as e:
                messages.error(request, f'Error al registrar la resolución: {str(e)}')
    else:
        form = ResolucionConNotificacionForm()

    context = {
        'form': form,
        'titulo': 'Registrar Resolución Histórica',
    }

    return render(request, 'tpe_app/ayudante/registrar_res.html', context)


@rol_requerido('AYUDANTE', 'ADMIN1_AGENDADOR', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_notificacion(request, res_id):
    """Registrar la notificación de una RES existente"""
    from ..models import Notificacion

    res = get_object_or_404(Resolucion, id=res_id)
    notif_existente = getattr(res, 'notificacion', None)

    next_url = request.GET.get('next', '').strip()

    if request.method == 'POST':
        form = NotificacionForm(request.POST, instance=notif_existente)
        if form.is_valid():
            try:
                with transaction.atomic():
                    notif = form.save(commit=False)
                    notif.resolucion = res
                    notif.save()
                    if res.instancia == 'PRIMERA':
                        res.sim.actualizar_fase_involucrados(fase='EN_ESPERA_RR', pm=res.pm)
                    messages.success(request, f'Notificación de RES {res.numero} registrada exitosamente')
                    if next_url:
                        return redirect(next_url)
                    rol = getattr(request.user.perfilusuario, 'rol', 'AYUDANTE')
                    if rol in ['ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR']:
                        return redirect('admin3_dashboard')
                    else:
                        return redirect('ayudante_lista_res')
            except Exception as e:
                messages.error(request, f'Error al registrar notificación: {str(e)}')
    else:
        form = NotificacionForm(instance=notif_existente)

    context = {
        'form': form,
        'res': res,
        'next_url': next_url,
        'titulo': f'Registrar Notificación - RES {res.numero}',
    }

    return render(request, 'tpe_app/ayudante/registrar_notificacion.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_rap(request):
    """Registrar un Recurso de Apelación al TSP histórico + notificación opcional"""
    from ..forms import RAPConNotificacionForm

    if request.method == 'POST':
        form = RAPConNotificacionForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Crear el RAP
                    rap = ApelacionTSP(
                        sim=form.cleaned_data['sim'],
                        pm=form.cleaned_data['pm'],
                        resolucion=form.cleaned_data.get('resolucion'),
                        fecha_presentacion=form.cleaned_data['fecha_presentacion'],
                        numero_oficio=form.cleaned_data.get('numero_oficio'),
                        fecha_oficio=form.cleaned_data.get('fecha_oficio'),
                        numero=form.cleaned_data['numero'],
                    )
                    rap.save()

                    # Si se proporcionan datos de notificación
                    if form.cleaned_data.get('notif_tipo'):
                        notif = Notificacion(
                            apelacion_tsp=rap,
                            tipo=form.cleaned_data['notif_tipo'],
                            notificado_a=form.cleaned_data.get('notif_notificado_a', ''),
                            fecha=form.cleaned_data.get('notif_fecha'),
                            hora=form.cleaned_data.get('notif_hora')
                        )
                        notif.save()
                        messages.success(request, f'RAP {rap.numero} registrado con notificación')
                    else:
                        messages.success(request, f'Recurso de Apelación {rap.numero} registrado exitosamente')

                    # Actualizar fase individual del recurrente
                    sim = rap.sim
                    sim.actualizar_fase_involucrados(fase='ELEVADO_TSP', estado='PROCESO_EN_EL_TSP', pm=rap.pm)

                    return redirect('ayudante_dashboard')
            except Exception as e:
                messages.error(request, f'Error al registrar RAP: {str(e)}')
    else:
        form = RAPConNotificacionForm()

    context = {
        'form': form,
        'titulo': 'Registrar Recurso de Apelación (RAP) Histórico',
    }

    return render(request, 'tpe_app/ayudante/registrar_rap.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_raee(request):
    """Registrar un RAEE (Aclaración, Explicación y Enmienda) histórico"""

    if request.method == 'POST':
        form = ActuadoTSPForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    actuado = form.save()
                    messages.success(request, f'Actuado TSP {actuado.numero} registrado exitosamente')
                    return redirect('ayudante_dashboard')
            except Exception as e:
                messages.error(request, f'Error al registrar actuado TSP: {str(e)}')
    else:
        form = ActuadoTSPForm(initial={'instancia': 'RAEE'})

    context = {
        'form': form,
        'titulo': 'Registrar Actuado del TSP (RAEE / Nulidad / Auto TSP)',
    }

    return render(request, 'tpe_app/ayudante/registrar_raee.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_autotpe(request):
    """Registrar un Auto del TPE histórico (con notificación y memorándum opcional)"""
    from ..forms import AUTOTPEHistoricoConNotificacionForm

    if request.method == 'POST':
        form = AUTOTPEHistoricoConNotificacionForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Crear el Auto TPE
                    autotpe = AUTOTPE(
                        sim=form.cleaned_data['sim'],
                        pm=form.cleaned_data['pm'],
                        numero=form.cleaned_data['numero'],
                        fecha=form.cleaned_data['fecha'],
                        tipo=form.cleaned_data['tipo'],
                        texto=form.cleaned_data['texto'],
                        resolucion=form.cleaned_data.get('resolucion')
                    )
                    autotpe.save()

                    # Si se proporcionan datos de notificación
                    if form.cleaned_data.get('notif_tipo'):
                        notif = Notificacion(
                            autotpe=autotpe,
                            tipo=form.cleaned_data['notif_tipo'],
                            notificado_a=form.cleaned_data.get('notif_notificado_a', ''),
                            fecha=form.cleaned_data.get('notif_fecha'),
                            hora=form.cleaned_data.get('notif_hora')
                        )
                        notif.save()

                    # Si es ejecutoria y se proporciona memorándum
                    has_memo = bool(form.cleaned_data.get('memo_numero')) and autotpe.tipo == 'AUTO_EJECUTORIA'
                    if has_memo:
                        memo = Memorandum(
                            autotpe=autotpe,
                            numero=form.cleaned_data['memo_numero'],
                            fecha=form.cleaned_data.get('memo_fecha')
                        )
                        memo.save()
                        messages.success(request, f'Auto TPE {autotpe.numero} registrado con memorándum')
                    else:
                        messages.success(request, f'Auto TPE {autotpe.numero} registrado exitosamente')

                    # Advertencia si Auto de Ejecutoria sin resolución vinculada
                    if autotpe.tipo == 'AUTO_EJECUTORIA' and not autotpe.resolucion:
                        messages.warning(request,
                            '⚠️ Auto de Ejecutoria registrado sin resolución vinculada. '
                            'Esto puede afectar los reportes de ejecutoria pendientes.')

                    # Actualizar fase/estado del SIM según el tipo de auto registrado.
                    # Guardia multi-persona: si el SIM ya está en un estado de proceso
                    if autotpe.tipo == 'AUTO_EJECUTORIA':
                        sim = form.cleaned_data['sim']
                        if has_memo:
                            nueva_fase_auto = 'MEMORANDUM_RETORNADO'
                        elif form.cleaned_data.get('notif_tipo'):
                            nueva_fase_auto = 'EJECUTORIA_NOTIFICADA'
                        else:
                            nueva_fase_auto = 'EN_EJECUTORIA'
                        sim.actualizar_fase_involucrados(fase=nueva_fase_auto, pm=autotpe.pm)

                    return redirect('ayudante_dashboard')
            except Exception as e:
                messages.error(request, f'Error al registrar Auto TPE: {str(e)}')
    else:
        form = AUTOTPEHistoricoConNotificacionForm()

    context = {
        'form': form,
        'titulo': 'Registrar Auto del TPE Histórico (con Notificación y Memorándum)',
    }

    return render(request, 'tpe_app/ayudante/registrar_autotpe.html', context)


@rol_requerido('AYUDANTE', 'ADMIN1_AGENDADOR', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_notificacion_rr(request, rr_id):
    """Registrar la notificación de un RR existente"""

    rr = get_object_or_404(Resolucion, id=rr_id, instancia='RECONSIDERACION')

    from ..models import Notificacion
    notif_existente = getattr(rr, 'notificacion', None)
    next_url = request.GET.get('next', '').strip()

    if request.method == 'POST':
        form = NotificacionForm(request.POST, instance=notif_existente)
        if form.is_valid():
            try:
                with transaction.atomic():
                    notif = form.save(commit=False)
                    notif.resolucion = rr
                    notif.save()
                    sim = rr.sim
                    sim.actualizar_fase_involucrados(fase='NOTIFICADO_RR', pm=rr.pm)
                    messages.success(request, f'Notificación de RR {rr.numero} registrada exitosamente')
                    if next_url:
                        return redirect(next_url)
                    rol = getattr(request.user.perfilusuario, 'rol', 'AYUDANTE')
                    if rol in ['ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR']:
                        return redirect('admin3_dashboard')
                    else:
                        return redirect('ayudante_dashboard')
            except Exception as e:
                messages.error(request, f'Error al registrar notificación: {str(e)}')
    else:
        form = NotificacionForm(instance=notif_existente)

    rr.RR_NUM = rr.numero
    rr.RR_FECPRESEN = rr.fecha_presentacion
    context = {
        'form': form,
        'rr': rr,
        'next_url': next_url,
        'titulo': f'Registrar Notificación - RR {rr.numero}',
    }

    return render(request, 'tpe_app/admin3/registrar_notificacion_rr.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_registrar_notificacion_auto(request, auto_id):
    """Registrar la notificación de un Auto TPE existente"""
    from ..models import Notificacion

    auto = get_object_or_404(AUTOTPE, id=auto_id)
    notif_existente = getattr(auto, 'notificacion', None)
    next_url = request.GET.get('next', '').strip()

    if request.method == 'POST':
        form = NotificacionForm(request.POST, instance=notif_existente)
        if form.is_valid():
            try:
                with transaction.atomic():
                    notif = form.save(commit=False)
                    notif.autotpe = auto
                    notif.save()
                    if auto.tipo == 'AUTO_EJECUTORIA' and auto.sim:
                        auto.sim.actualizar_fase_involucrados(fase='EJECUTORIA_NOTIFICADA', pm=auto.pm)
                    elif auto.tipo == 'AUTO_CUMPLIMIENTO' and auto.sim:
                        auto.sim.actualizar_fase_involucrados(fase='CUMPLIMIENTO_NOTIFICADO', pm=auto.pm)
                    messages.success(request, f'Notificación de Auto {auto.numero} registrada exitosamente')
                    if next_url:
                        return redirect(next_url)
                    rol = getattr(request.user.perfilusuario, 'rol', 'AYUDANTE')
                    if rol in ['ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR']:
                        return redirect('admin3_dashboard')
                    else:
                        return redirect('ayudante_dashboard')
            except Exception as e:
                messages.error(request, f'Error al registrar notificación: {str(e)}')
    else:
        form = NotificacionForm(instance=notif_existente)

    context = {
        'form': form,
        'auto': auto,
        'next_url': next_url,
        'titulo': f'Registrar Notificación - Auto {auto.numero}',
    }

    return render(request, 'tpe_app/ayudante/registrar_notificacion_auto.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def ayudante_lista_res_sin_pdf(request):
    """Lista de RES pendientes de subir PDF"""

    from ..models import DocumentoAdjunto
    res_con_pdf = DocumentoAdjunto.objects.filter(
        resolucion__isnull=False
    ).values_list('resolucion_id', flat=True)

    resoluciones_sin_pdf = (
        Resolucion.objects
        .filter(instancia='PRIMERA')
        .exclude(id__in=res_con_pdf)
        .select_related('pm', 'sim')
        .order_by('-fecha')
    )

    # Contadores
    total_sin_pdf = resoluciones_sin_pdf.count()
    total_con_pdf = Resolucion.objects.filter(
        instancia='PRIMERA', id__in=res_con_pdf
    ).count()
    total_res = Resolucion.objects.filter(instancia='PRIMERA').count()

    context = {
        'resoluciones': resoluciones_sin_pdf,
        'total_sin_pdf': total_sin_pdf,
        'total_con_pdf': total_con_pdf,
        'total_res': total_res,
    }

    return render(request, 'tpe_app/ayudante/lista_res_sin_pdf.html', context)


# ============================================================================
# WIZARD DE INGRESO RÁPIDO — 6 VISTAS NUEVAS
# ============================================================================

@rol_requerido('AYUDANTE')
def ayudante_wizard_buscar_sim(request):
    """AJAX: busca SIM por código y devuelve TODAS las versiones"""
    codigo = (request.GET.get('q') or '').strip().upper()
    if not codigo:
        return JsonResponse({'found': False})

    sims = list(SIM.objects.filter(codigo=codigo).order_by('version').values('id', 'codigo', 'version', 'resumen', 'estado'))

    if sims:
        # Por defecto seleccionar la última versión
        ultima_version = sims[-1]

        # Preparar lista de versiones para mostrar
        versiones = []
        for sim in sims:
            versiones.append({
                'id': sim['id'],
                'version': sim['version'],
                'label': f"v{sim['version']} - {sim['resumen'][:50] if sim['resumen'] else 'Sin resumen'} ({sim['estado']})",
                'resumen': sim['resumen'][:100] if sim['resumen'] else '',
            })

        return JsonResponse({
            'found': True,
            'versions': versiones,
            'ultima_version_id': ultima_version['id'],
            'ultima_version': ultima_version['version'],
            'sim_cod': codigo,
        })
    return JsonResponse({'found': False})


@rol_requerido('AYUDANTE')
def ayudante_wizard_paso1(request):
    """PASO 1 — Crear o seleccionar SIM (solo datos del sumario)"""
    if request.method == 'POST':
        sim_existente_id = request.POST.get('sim_existente_id')
        if sim_existente_id:
            sim = get_object_or_404(SIM, pk=sim_existente_id)
            messages.info(request, f'Usando SIM existente: {sim.codigo}')
            return redirect('ayudante_wizard_paso2', sim_id=sim.pk)

        form = WizardSIMForm(request.POST)

        if form.is_valid():
            try:
                with transaction.atomic():
                    sim = form.save()
                messages.success(request, f'SIM {sim.codigo} creado. Ahora agregue los militares.')
                return redirect('ayudante_wizard_paso2', sim_id=sim.pk)
            except Exception as e:
                messages.error(request, f'Error al guardar SIM: {str(e)}')
        else:
            # Debug: mostrar todos los errores en mensajes
            error_list = []
            for field, errors in form.errors.items():
                for error in errors:
                    error_list.append(f"{field}: {error}")
            if error_list:
                for err in error_list:
                    messages.error(request, err)
            else:
                messages.error(request, 'Por favor corrija los errores.')
    else:
        form = WizardSIMForm()

    return render(request, 'tpe_app/ayudante/wizard/paso1_sim.html', {
        'form': form,
        'paso_actual': 1,
        'total_pasos': 4,
    })


@rol_requerido('AYUDANTE')
def ayudante_wizard_paso2(request, sim_id):
    """PASO 2 — Agregar/quitar militares al SIM (un formulario simple por militar)"""
    sim = get_object_or_404(SIM, pk=sim_id)
    form_data = {}

    if request.method == 'POST':
        action = request.POST.get('action', '')

        if action == 'continue':
            if sim.militares.exists():
                return redirect('ayudante_wizard_paso2b', sim_id=sim.pk)
            else:
                messages.warning(request, 'Debe agregar al menos un militar antes de continuar.')

        elif action == 'remove':
            pm_id = request.POST.get('pm_id')
            if pm_id:
                PM_SIM.objects.filter(sim=sim, pm_id=pm_id).delete()
                messages.info(request, 'Militar quitado del sumario.')
            return redirect('ayudante_wizard_paso2', sim_id=sim.pk)

        elif action == 'add_one':
            ci_raw      = (request.POST.get('ci') or '').strip()
            nombre      = (request.POST.get('nombre') or '').strip().upper()
            paterno     = (request.POST.get('paterno') or '').strip().upper()
            materno     = (request.POST.get('materno') or '').strip().upper() or None
            grado_fecha = request.POST.get('grado_en_fecha') or None
            escalafon   = request.POST.get('escalafon') or None
            arma        = request.POST.get('arma') or None
            especialidad = (request.POST.get('especialidad') or '').strip() or None
            anio_raw    = request.POST.get('anio_promocion') or None

            # Guardar datos para repoblar el formulario en caso de error
            form_data = request.POST.dict()

            if not nombre or not paterno:
                messages.error(request, 'Nombre y Apellido Paterno son obligatorios.')
            else:
                ci_val = None
                if ci_raw:
                    if not ci_raw.isdigit():
                        messages.error(request, 'El CI debe contener solo números.')
                        ci_raw = None
                    else:
                        ci_val = int(ci_raw)

                anio_val = None
                if anio_raw:
                    try:
                        anio_val = int(anio_raw)
                        if not (1950 <= anio_val <= 2100):
                            messages.error(request, 'Año de egreso fuera de rango.')
                            anio_val = None
                    except ValueError:
                        messages.error(request, 'Año de egreso inválido.')

                if not messages.get_messages(request):
                    try:
                        with transaction.atomic():
                            # Buscar PM existente por CI o por nombre+paterno
                            pm = None
                            pm_existia = False
                            if ci_val:
                                pm = PM.objects.filter(ci=ci_val).first()
                            if not pm:
                                q = PM.objects.filter(nombre=nombre, paterno=paterno)
                                if materno:
                                    q = q.filter(materno=materno)
                                pm = q.first()

                            if pm:
                                pm_existia = True

                            # Si no existe, crearlo
                            if not pm:
                                pm = PM.objects.create(
                                    ci=ci_val,
                                    nombre=nombre,
                                    paterno=paterno,
                                    materno=materno,
                                    grado=grado_fecha,
                                    escalafon=escalafon,
                                    arma=arma,
                                    especialidad=especialidad,
                                    anio_promocion=anio_val,
                                )

                            # Crear o actualizar la relación PM_SIM
                            pm_sim, created = PM_SIM.objects.get_or_create(sim=sim, pm=pm)
                            if grado_fecha:
                                pm_sim.grado_en_fecha = grado_fecha
                                pm_sim.save(update_fields=['grado_en_fecha'])

                            if created:
                                messages.success(request, f'{pm.grado or ""} {pm.paterno} {pm.nombre} agregado al sumario.')
                            else:
                                messages.info(request, f'{pm.paterno} {pm.nombre} ya estaba en el sumario.')

                            # Advertir si el PM ya tiene otros sumarios en el sistema
                            if pm_existia:
                                otros = PM_SIM.objects.filter(pm=pm).exclude(sim=sim).select_related('sim').order_by('-sim__fecha_ingreso')
                                if otros.exists():
                                    codigos = ', '.join(ps.sim.codigo for ps in otros[:5])
                                    total = otros.count()
                                    sufijo = f' (y {total - 5} más)' if total > 5 else ''
                                    messages.warning(
                                        request,
                                        f'ANTECEDENTE: {pm.grado or ""} {pm.paterno} {pm.nombre} '
                                        f'ya figura en {total} sumario(s) previo(s): {codigos}{sufijo}.'
                                    )

                            form_data = {}  # Limpiar formulario tras éxito
                    except Exception as e:
                        messages.error(request, f'Error al agregar militar: {str(e)}')

    militares_actuales = sim.militares.all().order_by('paterno', 'nombre')
    return render(request, 'tpe_app/ayudante/wizard/paso2_pm.html', {
        'sim': sim,
        'militares_actuales': militares_actuales,
        'form_data': form_data,
        'grado_choices': PM.GRADO_CHOICES,
        'escalafon_choices': PM.ESCALAFON_CHOICES,
        'arma_choices': PM.ARMA_CHOICES,
        'paso_actual': 2,
        'total_pasos': 4,
    })


@rol_requerido('AYUDANTE')
def ayudante_wizard_paso2b(request, sim_id):
    """PASO 2.5 — Seleccionar militar para llenar documentos"""
    sim = get_object_or_404(SIM, pk=sim_id)
    militares = sim.militares.all().order_by('paterno', 'nombre')

    if not militares.exists():
        messages.warning(request, 'Debe agregar al menos un militar antes de continuar.')
        return redirect('ayudante_wizard_paso2', sim_id=sim.pk)

    if request.method == 'POST':
        pm_id = request.POST.get('pm_id')
        if pm_id:
            try:
                pm = PM.objects.get(id=pm_id, pm_sim__sim=sim)
                return redirect('ayudante_wizard_paso3', sim_id=sim.pk, pm_id=pm.pk)
            except PM.DoesNotExist:
                messages.error(request, 'Militar no encontrado en este sumario.')
        else:
            messages.error(request, 'Debe seleccionar un militar.')

    return render(request, 'tpe_app/ayudante/wizard/paso2b_militar.html', {
        'sim': sim,
        'militares': militares,
        'paso_actual': '2.5',
        'total_pasos': 4,
    })


def _guardar_memorandum_wizard(request, prefix, resolucion=None, autotpe=None):
    """Crea o actualiza un Memorándum vinculado a una Resolución o AUTOTPE.
    Retorna True si hubo error de validación, False si todo estuvo bien.
    """
    numero = request.POST.get(f'{prefix}_memo_numero', '').strip()
    fecha = request.POST.get(f'{prefix}_memo_fecha') or None
    fecha_entrega = request.POST.get(f'{prefix}_memo_fecha_entrega') or None

    if not numero:
        return False

    if not fecha:
        messages.error(request, 'Debe ingresar la fecha del Memorándum.')
        return True

    lookup = {'resolucion': resolucion} if resolucion is not None else {'autotpe': autotpe}
    Memorandum.objects.update_or_create(
        **lookup,
        defaults={
            'numero': numero,
            'fecha': fecha,
            'fecha_entrega': fecha_entrega,
        },
    )
    return False


def _aplicar_estado_fase_individual(request, sim, pm):
    """Aplica ajuste manual de estado y fase individual (PM_SIM) y recalcula el SIM."""
    if request.POST.get('ajustar_estado_pm') != '1':
        return
    nuevo_estado = request.POST.get('pm_estado', '').strip()
    nueva_fase = request.POST.get('pm_fase', '').strip()
    estados_validos = {c[0] for c in SIM.ESTADO_CHOICES}
    fases_validas = {c[0] for c in SIM.FASE_CHOICES}
    if nuevo_estado in estados_validos and nueva_fase in fases_validas:
        sim.actualizar_fase_involucrados(fase=nueva_fase, estado=nuevo_estado, pm=pm)
    else:
        messages.warning(request, 'Estado o fase individual no válidos; no se aplicó el ajuste manual.')


@rol_requerido('AYUDANTE')
def ayudante_wizard_paso3(request, sim_id, pm_id=None):
    """PASO 3 — Primera Resolución + RR opcional (para un militar específico)"""
    sim = get_object_or_404(SIM, pk=sim_id)

    # Determinar qué militar estamos procesando
    if pm_id:
        pm = get_object_or_404(PM, id=pm_id, pm_sim__sim=sim)
    else:
        # Retrocompatibilidad: usar el primer militar si no se especifica
        pm = sim.militares.first()
        if not pm:
            messages.warning(request, 'No hay militares en este sumario.')
            return redirect('ayudante_wizard_paso2', sim_id=sim.pk)

    res_existente = Resolucion.objects.filter(sim=sim, pm=pm, instancia='PRIMERA').first()
    rr_existente = Resolucion.objects.filter(sim=sim, pm=pm, instancia='RECONSIDERACION').first()
    pm_sim = PM_SIM.objects.filter(sim=sim, pm=pm).first()

    if request.method == 'POST':
        action = request.POST.get('action', 'save')

        if action == 'skip':
            return redirect('ayudante_wizard_paso4', sim_id=sim.pk, pm_id=pm.pk)

        guardar_res = request.POST.get('guardar_res') == '1'
        guardar_rr = request.POST.get('guardar_rr') == '1'

        res_form = WizardRESForm(request.POST if guardar_res else None, instance=res_existente, prefix='res')
        rr_form = WizardRRForm(request.POST if guardar_rr else None, instance=rr_existente, prefix='rr')

        errores = False
        try:
            with transaction.atomic():
                if guardar_res and res_form.is_valid():
                    res = res_form.save(commit=False)
                    res.sim = sim
                    res.pm = pm
                    res.save()
                    res_existente = res

                    # Guardar notificación RES si se proporciona
                    res_notif_tipo = request.POST.get('res_notif_tipo')
                    if res_notif_tipo:
                        try:
                            if hasattr(res, 'notificacion') and res.notificacion:
                                res.notificacion.delete()
                        except Exception as e:
                            logger.warning(f"No se pudo eliminar notificación anterior de RES: {e}")

                        notif = Notificacion(
                            resolucion=res,
                            tipo=res_notif_tipo,
                            notificado_a=request.POST.get('res_notif_notificado_a', ''),
                            fecha=request.POST.get('res_notif_fecha') or None,
                            hora=request.POST.get('res_notif_hora') or None
                        )
                        notif.save()

                    if _guardar_memorandum_wizard(request, 'res', resolucion=res):
                        errores = True

                    if res_notif_tipo:
                        sim.actualizar_fase_involucrados(fase='EN_ESPERA_RR', pm=pm)
                    else:
                        sim.actualizar_fase_involucrados(fase='1RA_RESOLUCION', pm=pm)

                elif guardar_res and not res_form.is_valid():
                    errores = True

                if guardar_rr and res_existente:
                    if rr_form.is_valid():
                        rr = rr_form.save(commit=False)
                        rr.sim = sim
                        rr.pm = res_existente.pm
                        rr.resolucion_origen = res_existente
                        rr.save()
                        rr_existente = rr

                        # Guardar notificación RR si se proporciona
                        rr_notif_tipo = request.POST.get('rr_notif_tipo')
                        if rr_notif_tipo:
                            try:
                                if hasattr(rr, 'notificacion') and rr.notificacion:
                                    rr.notificacion.delete()
                            except Exception as e:
                                logger.warning(f"No se pudo eliminar notificación anterior de RR: {e}")

                            notif = Notificacion(
                                resolucion=rr,
                                tipo=rr_notif_tipo,
                                notificado_a=request.POST.get('rr_notif_notificado_a', ''),
                                fecha=request.POST.get('rr_notif_fecha') or None,
                                hora=request.POST.get('rr_notif_hora') or None
                            )
                            notif.save()

                        if _guardar_memorandum_wizard(request, 'rr', resolucion=rr):
                            errores = True

                        sim.actualizar_fase_involucrados(fase='2DA_RESOLUCION', pm=rr.pm)
                    else:
                        errores = True

                if not errores:
                    _aplicar_estado_fase_individual(request, sim, pm)
                    messages.success(request, 'Resoluciones guardadas correctamente.')
                    return redirect('ayudante_wizard_paso4', sim_id=sim.pk, pm_id=pm.pk)

        except Exception as e:
            logger.error(f"Error en wizard paso3 POST para SIM {sim_id}: {type(e).__name__}: {str(e)}", exc_info=True)
            messages.error(request, f'Error al guardar: {str(e)}')

        if errores:
            messages.error(request, 'Por favor corrija los errores.')

    else:
        res_form = WizardRESForm(instance=res_existente, prefix='res')
        rr_form = WizardRRForm(instance=rr_existente, prefix='rr')

    # Solo mostrar el militar actual, no permitir cambio
    res_form.fields['pm'].queryset = PM.objects.filter(id=pm.id)
    res_form.fields['pm'].initial = pm

    # Obtener otros militares para el botón "Siguiente"
    otros_militares = sim.militares.exclude(id=pm.id).order_by('paterno', 'nombre')

    # Notificaciones y memorándums existentes para pre-poblar los campos del template
    try:
        res_notif = res_existente.notificacion if res_existente else None
    except Exception:
        res_notif = None
    try:
        rr_notif = rr_existente.notificacion if rr_existente else None
    except Exception:
        rr_notif = None
    res_memo = res_existente.memorandums.first() if res_existente else None
    rr_memo = rr_existente.memorandums.first() if rr_existente else None

    return render(request, 'tpe_app/ayudante/wizard/paso3_resoluciones.html', {
        'sim': sim,
        'pm': pm,
        'pm_sim': pm_sim,
        'res_form': res_form,
        'rr_form': rr_form,
        'res_existente': res_existente,
        'rr_existente': rr_existente,
        'res_notif': res_notif,
        'rr_notif': rr_notif,
        'res_memo': res_memo,
        'rr_memo': rr_memo,
        'estado_choices': SIM.ESTADO_CHOICES,
        'fase_choices': SIM.FASE_CHOICES,
        'otros_militares': otros_militares,
        'paso_actual': 3,
        'total_pasos': 4,
    })


@rol_requerido('AYUDANTE')
def ayudante_wizard_paso4(request, sim_id, pm_id=None):
    """PASO 4 — Auto TPE, RAP, RAEE, Auto TSP (para un militar específico)"""
    sim = get_object_or_404(SIM, pk=sim_id)

    # Determinar qué militar estamos procesando
    if pm_id:
        pm = get_object_or_404(PM, id=pm_id, pm_sim__sim=sim)
    else:
        # Retrocompatibilidad: usar el primer militar si no se especifica
        pm = sim.militares.first()
        if not pm:
            messages.warning(request, 'No hay militares en este sumario.')
            return redirect('ayudante_wizard_paso2', sim_id=sim.pk)

    autotpes_existentes  = AUTOTPE.objects.filter(sim=sim, pm=pm).order_by('fecha', 'id')
    apelacion_existente  = ApelacionTSP.objects.filter(sim=sim, pm=pm).first()
    # Actuados del TSP — uno por cada instancia, en orden
    rap_tsp_existente    = ActuadoTSP.objects.filter(sim=sim, instancia='RAP').first()
    raee_existente       = ActuadoTSP.objects.filter(sim=sim, instancia='RAEE').first()
    nulidad_existente    = ActuadoTSP.objects.filter(sim=sim, instancia='NULIDAD').first()
    autotsp_existente    = ActuadoTSP.objects.filter(sim=sim, instancia='AUTO_TSP').first()
    pm_sim               = PM_SIM.objects.filter(sim=sim, pm=pm).first()

    # Auto TPE en edición (si se seleccionó uno de la tabla)
    edit_auto_id = request.POST.get('edit_autotpe_id') or request.GET.get('edit_auto')
    auto_editar = None
    if edit_auto_id:
        auto_editar = get_object_or_404(AUTOTPE, pk=edit_auto_id, sim=sim, pm=pm)

    # Obtener otros militares para el botón "Siguiente"
    otros_militares = sim.militares.exclude(id=pm.id).order_by('paterno', 'nombre')

    def _guardar_actuado_tsp(form, instancia, existente_attr):
        """Guarda un ActuadoTSP y su notificación. Devuelve (actuado, errores)."""
        if form.is_valid():
            actuado = form.save(commit=False)
            actuado.sim = sim
            actuado.instancia = instancia
            actuado.save()
            notif_tipo = request.POST.get(f'{form.prefix}_notif_tipo', '').strip()
            if notif_tipo:
                Notificacion.objects.update_or_create(
                    actuado_tsp=actuado,
                    defaults={
                        'tipo': notif_tipo,
                        'notificado_a': request.POST.get(f'{form.prefix}_notif_notificado_a', '').strip(),
                        'fecha': request.POST.get(f'{form.prefix}_notif_fecha') or None,
                        'hora': request.POST.get(f'{form.prefix}_notif_hora') or None,
                    }
                )
            return actuado, False
        return None, True

    if request.method == 'POST':
        action = request.POST.get('action', 'save')

        if action == 'skip':
            if otros_militares.exists():
                return redirect('ayudante_wizard_paso2b', sim_id=sim.pk)
            else:
                return redirect('ayudante_wizard_resumen', sim_id=sim.pk)

        guardar_autotpe   = request.POST.get('guardar_autotpe') == '1'
        guardar_apelacion = request.POST.get('guardar_apelacion') == '1'

        guardar_rap_tsp   = request.POST.get('guardar_rap_tsp') == '1'
        guardar_raee      = request.POST.get('guardar_raee') == '1'
        guardar_nulidad   = request.POST.get('guardar_nulidad') == '1'
        guardar_autotsp   = request.POST.get('guardar_autotsp') == '1'

        autotpe_form   = WizardAUTOTPEForm(request.POST if guardar_autotpe else None, instance=auto_editar, prefix='autotpe')
        apelacion_form = WizardRAPForm(request.POST if guardar_apelacion else None,      instance=apelacion_existente, prefix='apelacion', sim=sim)
        rap_tsp_form   = WizardActuadoTSPForm(request.POST if guardar_rap_tsp else None, instance=rap_tsp_existente,   prefix='rap_tsp',   sim=sim)
        raee_form      = WizardActuadoTSPForm(request.POST if guardar_raee else None,    instance=raee_existente,      prefix='raee',       sim=sim)
        nulidad_form   = WizardActuadoTSPForm(request.POST if guardar_nulidad else None, instance=nulidad_existente,   prefix='nulidad',    sim=sim)
        autotsp_form   = WizardActuadoTSPForm(request.POST if guardar_autotsp else None, instance=autotsp_existente,   prefix='autotsp',    sim=sim)

        errores = False
        try:
            with transaction.atomic():
                if guardar_autotpe:
                    if autotpe_form.is_valid():
                        auto = autotpe_form.save(commit=False)
                        auto.sim = sim
                        auto.pm = pm
                        auto.save()
                        autotpes_existentes = AUTOTPE.objects.filter(sim=sim, pm=pm).order_by('fecha', 'id')

                        autotpe_notif_tipo = request.POST.get('autotpe_notif_tipo', '').strip()
                        if autotpe_notif_tipo:
                            Notificacion.objects.update_or_create(
                                autotpe=auto,
                                defaults={
                                    'tipo': autotpe_notif_tipo,
                                    'notificado_a': request.POST.get('autotpe_notif_notificado_a', '').strip(),
                                    'fecha': request.POST.get('autotpe_notif_fecha') or None,
                                    'hora': request.POST.get('autotpe_notif_hora') or None,
                                },
                            )
                        if _guardar_memorandum_wizard(request, 'autotpe', autotpe=auto):
                            errores = True
                    else:
                        errores = True

                if guardar_apelacion:
                    if apelacion_form.is_valid():
                        apelacion = apelacion_form.save(commit=False)
                        apelacion.sim = sim
                        apelacion.pm = pm
                        apelacion.save()
                        sim.actualizar_fase_involucrados(fase='ELEVADO_TSP', estado='PROCESO_EN_EL_TSP', pm=pm)
                        apelacion_existente = apelacion
                        # Notificación de apelacion
                        apelacion_notif_tipo = request.POST.get('apelacion_notif_tipo', '').strip()
                        if apelacion_notif_tipo:
                            Notificacion.objects.update_or_create(
                                apelacion_tsp=apelacion,
                                defaults={
                                    'tipo': apelacion_notif_tipo,
                                    'notificado_a': request.POST.get('apelacion_notif_notificado_a', '').strip(),
                                    'fecha': request.POST.get('apelacion_notif_fecha') or None,
                                    'hora': request.POST.get('apelacion_notif_hora') or None,
                                }
                            )
                    else:
                        errores = True

                if guardar_rap_tsp:
                    actuado, err = _guardar_actuado_tsp(rap_tsp_form, 'RAP', rap_tsp_existente)
                    if err:
                        errores = True
                    else:
                        rap_tsp_existente = actuado

                if guardar_raee:
                    actuado, err = _guardar_actuado_tsp(raee_form, 'RAEE', raee_existente)
                    if err:
                        errores = True
                    else:
                        raee_existente = actuado

                if guardar_nulidad:
                    actuado, err = _guardar_actuado_tsp(nulidad_form, 'NULIDAD', nulidad_existente)
                    if err:
                        errores = True
                    else:
                        nulidad_existente = actuado

                if guardar_autotsp:
                    actuado, err = _guardar_actuado_tsp(autotsp_form, 'AUTO_TSP', autotsp_existente)
                    if err:
                        errores = True
                    else:
                        autotsp_existente = actuado
                        if actuado and actuado.es_pronunciamiento_final:
                            sim.actualizar_fase_involucrados(fase='RECIBIDO_TSP', estado='CUMPLIMIENTO_EN_TPE', pm=pm)

                if not errores:
                    _aplicar_estado_fase_individual(request, sim, pm)
                    messages.success(request, 'Documentos guardados correctamente.')
                    if guardar_autotpe and not (guardar_apelacion or guardar_rap_tsp or guardar_raee or guardar_nulidad or guardar_autotsp):
                        return redirect('ayudante_wizard_paso4', sim_id=sim.pk, pm_id=pm.pk)
                    if otros_militares.exists():
                        return redirect('ayudante_wizard_paso2b', sim_id=sim.pk)
                    else:
                        return redirect('ayudante_wizard_resumen', sim_id=sim.pk)

        except Exception as e:
            messages.error(request, f'Error al guardar: {str(e)}')

        if errores:
            messages.error(request, 'Por favor corrija los errores en los formularios activos.')

    else:
        autotpe_form   = WizardAUTOTPEForm(instance=auto_editar, prefix='autotpe')
        apelacion_form = WizardRAPForm(instance=apelacion_existente,      prefix='apelacion', sim=sim)
        rap_tsp_form   = WizardActuadoTSPForm(instance=rap_tsp_existente, prefix='rap_tsp',   sim=sim)
        raee_form      = WizardActuadoTSPForm(instance=raee_existente,    prefix='raee',      sim=sim)
        nulidad_form   = WizardActuadoTSPForm(instance=nulidad_existente, prefix='nulidad',   sim=sim)
        autotsp_form   = WizardActuadoTSPForm(instance=autotsp_existente, prefix='autotsp',   sim=sim)

    # pm fijo en el formulario de auto TPE
    autotpe_form.fields['pm'].queryset = PM.objects.filter(id=pm.id)
    autotpe_form.fields['pm'].initial = pm

    try:
        autotpe_notif = auto_editar.notificacion if auto_editar else None
    except Exception:
        autotpe_notif = None
    autotpe_memo = auto_editar.memorandums.first() if auto_editar else None

    return render(request, 'tpe_app/ayudante/wizard/paso4_autos.html', {
        'sim': sim,
        'pm': pm,
        'pm_sim': pm_sim,
        'autotpe_form': autotpe_form,
        'autotpes_existentes': autotpes_existentes,
        'auto_editar': auto_editar,
        'autotpe_notif': autotpe_notif,
        'autotpe_memo': autotpe_memo,
        'apelacion_form': apelacion_form,
        'rap_tsp_form': rap_tsp_form,
        'raee_form': raee_form,
        'nulidad_form': nulidad_form,
        'autotsp_form': autotsp_form,
        'apelacion_existente': apelacion_existente,
        'rap_tsp_existente': rap_tsp_existente,
        'raee_existente': raee_existente,
        'nulidad_existente': nulidad_existente,
        'autotsp_existente': autotsp_existente,
        'estado_choices': SIM.ESTADO_CHOICES,
        'fase_choices': SIM.FASE_CHOICES,
        'otros_militares': otros_militares,
        'paso_actual': 4,
        'total_pasos': 4,
    })


@rol_requerido('AYUDANTE')
def ayudante_wizard_resumen(request, sim_id):
    """Vista de resumen final del wizard. Permite corrección manual de estado/fase."""
    sim = get_object_or_404(SIM.objects.prefetch_related('militares'), pk=sim_id)

    if request.method == 'POST':
        accion = request.POST.get('accion')
        estados_validos = [c[0] for c in SIM.ESTADO_CHOICES]
        fases_validas   = [c[0] for c in SIM.FASE_CHOICES]

        if accion == 'corregir_estado':
            nuevo_estado = request.POST.get('estado', '').strip()
            nueva_fase   = request.POST.get('fase', '').strip()
            if nuevo_estado in estados_validos and nueva_fase in fases_validas:
                sim.actualizar_fase_involucrados(fase=nueva_fase, estado=nuevo_estado)
                messages.success(request, f'Estado y fase del SIM {sim.codigo} actualizados correctamente.')
            else:
                messages.error(request, 'Valor de estado o fase no válido.')
            return redirect('ayudante_wizard_resumen', sim_id=sim.pk)

        if accion == 'corregir_estado_pm':
            pm_id = request.POST.get('pm_id')
            nuevo_estado = request.POST.get('estado', '').strip()
            nueva_fase   = request.POST.get('fase', '').strip()
            pm_obj = get_object_or_404(PM, pk=pm_id, pm_sim__sim=sim)
            if nuevo_estado in estados_validos and nueva_fase in fases_validas:
                sim.actualizar_fase_involucrados(fase=nueva_fase, estado=nuevo_estado, pm=pm_obj)
                sim.refresh_from_db()
                messages.success(
                    request,
                    f'Estado/fase de {pm_obj} actualizados. Sumario {sim.codigo}: '
                    f'{sim.get_estado_display()} / {sim.get_fase_display()}.'
                )
            else:
                messages.error(request, 'Valor de estado o fase individual no válido.')
            return redirect('ayudante_wizard_resumen', sim_id=sim.pk)

    resoluciones    = Resolucion.objects.filter(sim=sim).order_by('fecha')
    autos_tpe       = AUTOTPE.objects.filter(sim=sim).order_by('fecha')
    apelaciones_tsp = ApelacionTSP.objects.filter(sim=sim).order_by('fecha_presentacion')
    actuados_tsp    = ActuadoTSP.objects.filter(sim=sim).order_by('fecha')
    pm_sims         = sim.pm_sim_set.select_related('pm').order_by('pm__paterno', 'pm__nombre')

    return render(request, 'tpe_app/ayudante/wizard/resumen.html', {
        'sim': sim,
        'pm_sims': pm_sims,
        'resoluciones': resoluciones,
        'autos_tpe': autos_tpe,
        'apelaciones_tsp': apelaciones_tsp,
        'actuados_tsp': actuados_tsp,
        'estado_choices': SIM.ESTADO_CHOICES,
        'fase_choices':   SIM.FASE_CHOICES,
        'paso_actual': 5,
        'total_pasos': 4,
    })


# ============================================================================
# EDICIÓN DE PERSONAL MILITAR — Grado actual, año de egreso, no ascendió
# ============================================================================

@rol_requerido('AYUDANTE', 'ADMIN1_AGENDADOR')
def ayudante_editar_pm(request, pm_id):
    """Permite al Ayudante actualizar grado actual, año de egreso y estado de ascenso."""
    pm = get_object_or_404(PM, pk=pm_id)

    if request.method == 'POST':
        grado      = request.POST.get('grado') or None
        escalafon  = request.POST.get('escalafon') or None
        estado     = request.POST.get('estado') or pm.estado
        promocion  = request.POST.get('anio_promocion') or None
        no_asc     = request.POST.get('no_ascendio') == 'on'
        arma       = request.POST.get('arma') or None
        ci_raw     = request.POST.get('ci') or None
        foto       = request.FILES.get('foto')

        if promocion:
            try:
                promocion = int(promocion)
                if not (1950 <= promocion <= 2100):
                    messages.error(request, 'Año de egreso fuera de rango (1950-2100).')
                    promocion = pm.anio_promocion
            except ValueError:
                messages.error(request, 'Año de egreso inválido.')
                promocion = pm.anio_promocion
        else:
            promocion = None

        ci_val = None
        if ci_raw:
            try:
                ci_val = int(ci_raw)
            except ValueError:
                messages.error(request, 'Número de CI inválido.')
                ci_val = pm.ci

        pm.grado          = grado
        pm.escalafon      = escalafon
        pm.estado         = estado
        pm.anio_promocion = promocion
        pm.no_ascendio    = no_asc
        pm.arma           = arma
        pm.ci             = ci_val

        update_fields = ['grado', 'escalafon', 'estado', 'anio_promocion', 'no_ascendio', 'arma', 'ci']
        if foto:
            try:
                validar_imagen(foto)
            except ValidationError as e:
                messages.error(request, '; '.join(e.messages))
            else:
                if pm.foto:
                    pm.foto.delete(save=False)
                pm.foto = foto
                update_fields.append('foto')

        pm.save(update_fields=update_fields)

        messages.success(request, f'Datos de {pm.nombre} {pm.paterno} actualizados.')
        next_url = request.POST.get('next') or request.GET.get('next') or 'ayudante_dashboard'
        return redirect(next_url)

    return render(request, 'tpe_app/ayudante/editar_pm.html', {
        'pm': pm,
        'grado_choices': PM.GRADO_CHOICES,
        'escalafon_choices': PM.ESCALAFON_CHOICES,
        'estado_choices': PM.ESTADO_CHOICES,
        'arma_choices': PM.ARMA_CHOICES,
        'grado_esperado': pm.grado_esperado,
        'estado_calculado': pm.estado_carrera_calculado,
        'años_servicio': pm.años_servicio,
    })


# ============================================================================
# TABLA DE DOCUMENTOS — Filtrado por tipo y gestión con exportación
# ============================================================================

@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR')
def ayudante_tabla_documentos(request):
    """Tabla filtrada de Resoluciones, RR y Autos TPE con datos del militar"""
    from django.core.paginator import Paginator
    from urllib.parse import urlencode

    tipo_doc = request.GET.get('tipo_doc', 'resolucion')
    gestion = request.GET.get('gestion', '')
    page_num = request.GET.get('page', 1)

    if tipo_doc == 'resoluciones':
        # TODAS las resoluciones (PRIMERA + RECONSIDERACION)
        qs = (Resolucion.objects
              .filter(instancia__in=['PRIMERA', 'RECONSIDERACION'])
              .select_related('pm', 'sim'))
        tipo_label = 'Todas las Resoluciones'
        gestiones_disponibles = list(
            Resolucion.objects.filter(instancia__in=['PRIMERA', 'RECONSIDERACION'])
            .exclude(fecha__isnull=True)
            .values_list('fecha__year', flat=True)
            .distinct().order_by('-fecha__year')
        )
    elif tipo_doc == 'reconsideracion':
        qs = (Resolucion.objects
              .filter(instancia='RECONSIDERACION')
              .select_related('pm', 'sim'))
        tipo_label = 'Reconsideración (RR)'
        gestiones_disponibles = list(
            Resolucion.objects.filter(instancia='RECONSIDERACION')
            .exclude(fecha__isnull=True)
            .values_list('fecha__year', flat=True)
            .distinct().order_by('-fecha__year')
        )
    elif tipo_doc == 'autotpe':
        qs = (AUTOTPE.objects.all()
              .select_related('pm', 'sim'))
        tipo_label = 'Auto TPE'
        gestiones_disponibles = list(
            AUTOTPE.objects.exclude(fecha__isnull=True)
            .values_list('fecha__year', flat=True)
            .distinct().order_by('-fecha__year')
        )
    else:
        tipo_doc = 'resolucion'
        qs = (Resolucion.objects
              .filter(instancia='PRIMERA')
              .select_related('pm', 'sim'))
        tipo_label = 'Resolución (1ª Instancia)'
        gestiones_disponibles = list(
            Resolucion.objects.filter(instancia='PRIMERA')
            .exclude(fecha__isnull=True)
            .values_list('fecha__year', flat=True)
            .distinct().order_by('-fecha__year')
        )

    if gestion:
        try:
            qs = qs.filter(fecha__year=int(gestion))
        except (ValueError, TypeError):
            gestion = ''

    # Ordenamiento por número de forma natural para resoluciones
    if tipo_doc == 'resoluciones':
        from django.db.models import F, Value, CharField, IntegerField
        from django.db.models.functions import Cast, Substr, Coalesce
        # Extraer número y ordenar como entero
        qs = qs.annotate(
            numero_int=Cast(
                Coalesce(Substr(F('numero'), 1, 2), Value('0')),
                IntegerField()
            )
        ).order_by('numero_int', '-fecha', 'pm__paterno', 'pm__nombre')
    else:
        qs = qs.order_by('-fecha', 'pm__paterno', 'pm__nombre')

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(page_num)
    items = list(page_obj)
    ids_page = [obj.pk for obj in items]

    # Pre-fetch PDFs para esta página
    if tipo_doc in ('resolucion', 'reconsideracion', 'resoluciones'):
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(resolucion_id__in=ids_page)
            .values_list('resolucion_id', flat=True)
        )
        notifs_map = {
            n.resolucion_id: n
            for n in Notificacion.objects.filter(resolucion_id__in=ids_page)
        }
    else:
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(autotpe_id__in=ids_page)
            .values_list('autotpe_id', flat=True)
        )
        notifs_map = {
            n.autotpe_id: n
            for n in Notificacion.objects.filter(autotpe_id__in=ids_page)
        }

    # Para documentos sin PM directo, buscar el PM por cualquier vía (registros históricos)
    sims_sin_pm = [obj.sim_id for obj in items if not obj.pm_id and obj.sim_id]
    pm_por_sim = {}
    if sims_sin_pm:
        # 1) Tabla puente PM_SIM
        for ps in PM_SIM.objects.filter(sim_id__in=sims_sin_pm).select_related('pm'):
            if ps.sim_id not in pm_por_sim:
                pm_por_sim[ps.sim_id] = ps.pm
        # 2) Otros documentos del mismo SIM que sí tienen PM
        still_missing = [s for s in sims_sin_pm if s not in pm_por_sim]
        if still_missing:
            for res in Resolucion.objects.filter(
                    sim_id__in=still_missing, pm__isnull=False).select_related('pm'):
                if res.sim_id not in pm_por_sim:
                    pm_por_sim[res.sim_id] = res.pm
            for auto in AUTOTPE.objects.filter(
                    sim_id__in=still_missing, pm__isnull=False).select_related('pm'):
                if auto.sim_id not in pm_por_sim:
                    pm_por_sim[auto.sim_id] = auto.pm

    for item in items:
        item.notif_obj = notifs_map.get(item.pk)
        item.has_pdf = item.pk in docs_con_pdf
        item.pm_efectivo = item.pm if item.pm_id else pm_por_sim.get(item.sim_id)

    params = {k: v for k, v in request.GET.items() if k != 'page'}
    back_url = request.path + ('?' + urlencode(params) if params else '')

    context = {
        'items': items,
        'page_obj': page_obj,
        'tipo_doc': tipo_doc,
        'tipo_label': tipo_label,
        'gestion': gestion,
        'gestiones_disponibles': gestiones_disponibles,
        'back_url': back_url,
        'total_count': paginator.count,
    }
    return render(request, 'tpe_app/ayudante/tabla_documentos.html', context)


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR')
def subir_pdf_autotpe(request, auto_id):
    """Sube o reemplaza el PDF de un Auto TPE (acepta next para redirigir)"""
    auto = get_object_or_404(AUTOTPE, pk=auto_id)

    if request.method == 'POST':
        archivo_pdf = request.FILES.get('archivo_pdf')
        next_url = request.POST.get('next', '').strip()

        if not archivo_pdf:
            messages.error(request, 'Selecciona un archivo PDF')
            return redirect(next_url or 'ayudante_dashboard')

        try:
            validar_pdf(archivo_pdf)
        except ValidationError as e:
            messages.error(request, '; '.join(e.messages))
            return redirect(next_url or 'ayudante_dashboard')

        try:
            with transaction.atomic():
                DocumentoAdjunto.objects.filter(autotpe_id=auto.pk).delete()
                pm_label = (f'{auto.pm.grado} {auto.pm.paterno}' if auto.pm else 'S/N')
                DocumentoAdjunto.objects.create(
                    autotpe=auto,
                    tipo='auto',
                    archivo=archivo_pdf,
                    nombre=f'AUTO {auto.numero} - {pm_label}',
                    subido_por=request.user,
                    ip_origen=client_ip(request),
                )
                messages.success(request, f'PDF del Auto {auto.numero} subido correctamente')
                return redirect(next_url or 'ayudante_dashboard')
        except Exception as e:
            messages.error(request, f'Error al subir PDF: {str(e)}')

        return redirect(next_url or 'ayudante_dashboard')

    return redirect('ayudante_dashboard')


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR')
def ayudante_tabla_export_pdf(request):
    """Exporta a PDF la tabla filtrada de documentos"""
    from django.http import HttpResponse
    from io import BytesIO
    import os
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    _fonts_dir = r'C:\Windows\Fonts'
    _arial = os.path.join(_fonts_dir, 'arial.ttf')
    _arial_bold = os.path.join(_fonts_dir, 'arialbd.ttf')
    if os.path.exists(_arial):
        try:
            pdfmetrics.registerFont(TTFont('Arial', _arial))
            pdfmetrics.registerFont(TTFont('Arial-Bold', _arial_bold))
        except Exception:
            pass
        FONT_NORMAL = 'Arial'
        FONT_BOLD = 'Arial-Bold'
    else:
        FONT_NORMAL = 'Helvetica'
        FONT_BOLD = 'Helvetica-Bold'

    tipo_doc = request.GET.get('tipo_doc', 'resolucion')
    gestion = request.GET.get('gestion', '')

    if tipo_doc == 'resoluciones':
        qs = Resolucion.objects.filter(instancia__in=['PRIMERA', 'RECONSIDERACION']).select_related('pm', 'sim')
        titulo_tipo = 'TODAS LAS RESOLUCIONES'
    elif tipo_doc == 'reconsideracion':
        qs = Resolucion.objects.filter(instancia='RECONSIDERACION').select_related('pm', 'sim')
        titulo_tipo = 'RECONSIDERACIONES (RR)'
    elif tipo_doc == 'autotpe':
        qs = AUTOTPE.objects.all().select_related('pm', 'sim')
        titulo_tipo = 'AUTOS TPE'
    else:
        qs = Resolucion.objects.filter(instancia='PRIMERA').select_related('pm', 'sim')
        titulo_tipo = 'RESOLUCIONES (1RA INSTANCIA)'

    if gestion:
        try:
            qs = qs.filter(fecha__year=int(gestion))
        except (ValueError, TypeError):
            pass

    if tipo_doc == 'resoluciones':
        from django.db.models import F, Value, CharField, IntegerField
        from django.db.models.functions import Cast, Substr, Coalesce
        qs = qs.annotate(
            numero_int=Cast(
                Coalesce(Substr(F('numero'), 1, 2), Value('0')),
                IntegerField()
            )
        ).order_by('numero_int', '-fecha', 'pm__paterno', 'pm__nombre')
    else:
        qs = qs.order_by('-fecha', 'pm__paterno', 'pm__nombre')

    items = list(qs)
    ids_all = [obj.pk for obj in items]

    if tipo_doc in ('resolucion', 'reconsideracion', 'resoluciones'):
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(resolucion_id__in=ids_all)
            .values_list('resolucion_id', flat=True)
        )
        notifs_map = {
            n.resolucion_id: n
            for n in Notificacion.objects.filter(resolucion_id__in=ids_all)
        }
    else:
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(autotpe_id__in=ids_all)
            .values_list('autotpe_id', flat=True)
        )
        notifs_map = {
            n.autotpe_id: n
            for n in Notificacion.objects.filter(autotpe_id__in=ids_all)
        }

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(letter),
        rightMargin=1.5 * cm, leftMargin=1.5 * cm,
        topMargin=1.5 * cm, bottomMargin=1.5 * cm,
    )

    style_title = ParagraphStyle('title', fontName=FONT_BOLD, fontSize=11, spaceAfter=4)
    style_sub = ParagraphStyle('sub', fontName=FONT_NORMAL, fontSize=8, spaceAfter=8, textColor=colors.grey)

    titulo_gestion = f'GESTIÓN {gestion}' if gestion else 'TODAS LAS GESTIONES'
    story = [
        Paragraph(f'TRIBUNAL DE PERSONAL DEL EJÉRCITO — {titulo_tipo}', style_title),
        Paragraph(f'{titulo_gestion}  |  Total: {len(items)} registros', style_sub),
    ]

    headers = ['N°', 'MILITAR', 'FECHA', 'NOTIFICACIÓN', 'PDF', 'FOTO', 'AÑO PROM.', 'ARMA', 'CI', 'ESTADO SIM']
    data = [headers]

    def _fd(d):
        return d.strftime('%d/%m/%y') if d else '—'

    for obj in items:
        notif = notifs_map.get(obj.pk)
        pm = obj.pm
        if pm:
            militar = f'{pm.grado or ""} {pm.paterno or ""} {pm.nombre or ""}'.strip()
            foto_str = 'SI' if pm.foto else '—'
            año_str = str(pm.anio_promocion) if pm.anio_promocion else '—'
            arma_str = pm.arma or '—'
            ci_str = str(int(pm.ci)) if pm.ci else '—'
        else:
            militar = '(SIN MILITAR)'
            foto_str = '—'
            año_str = '—'
            arma_str = '—'
            ci_str = '—'

        notif_str = _fd(notif.fecha) if notif else 'PENDIENTE'
        pdf_str = 'SI' if obj.pk in docs_con_pdf else '—'
        estado_str = obj.sim.get_estado_display() if obj.sim else '—'
        data.append([
            obj.numero or '—', militar, _fd(obj.fecha),
            notif_str, pdf_str, foto_str,
            año_str, arma_str, ci_str, estado_str,
        ])

    col_widths = [1.6 * cm, 6.5 * cm, 1.8 * cm, 2.4 * cm, 1.2 * cm,
                  1.2 * cm, 2 * cm, 1.6 * cm, 2 * cm, 3.5 * cm]
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    tbl.setStyle(TableStyle([
        ('FONTNAME',    (0, 0), (-1, 0),  FONT_BOLD),
        ('FONTSIZE',    (0, 0), (-1, 0),  7),
        ('FONTNAME',    (0, 1), (-1, -1), FONT_NORMAL),
        ('FONTSIZE',    (0, 1), (-1, -1), 6.5),
        ('BACKGROUND',  (0, 0), (-1, 0),  colors.HexColor('#2c3e50')),
        ('TEXTCOLOR',   (0, 0), (-1, 0),  colors.white),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8f9fa')]),
        ('GRID',        (0, 0), (-1, -1), 0.25, colors.HexColor('#dee2e6')),
        ('VALIGN',      (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING',  (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
    ]))
    story.append(tbl)
    doc.build(story)

    buf.seek(0)
    fname = f'TPE_{tipo_doc.upper()}{"_" + gestion if gestion else ""}.pdf'
    response = HttpResponse(buf.read(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


@rol_requerido('AYUDANTE', 'ADMIN3_NOTIFICADOR', 'ADMIN1_AGENDADOR')
def ayudante_tabla_export_excel(request):
    """Exporta a Excel la tabla filtrada de documentos"""
    from django.http import HttpResponse
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    tipo_doc = request.GET.get('tipo_doc', 'resolucion')
    gestion = request.GET.get('gestion', '')

    if tipo_doc == 'resoluciones':
        qs = Resolucion.objects.filter(instancia__in=['PRIMERA', 'RECONSIDERACION']).select_related('pm', 'sim')
        titulo_tipo = 'TODAS LAS RESOLUCIONES'
    elif tipo_doc == 'reconsideracion':
        qs = Resolucion.objects.filter(instancia='RECONSIDERACION').select_related('pm', 'sim')
        titulo_tipo = 'RECONSIDERACIONES (RR)'
    elif tipo_doc == 'autotpe':
        qs = AUTOTPE.objects.all().select_related('pm', 'sim')
        titulo_tipo = 'AUTOS TPE'
    else:
        qs = Resolucion.objects.filter(instancia='PRIMERA').select_related('pm', 'sim')
        titulo_tipo = 'RESOLUCIONES (1RA INSTANCIA)'

    if gestion:
        try:
            qs = qs.filter(fecha__year=int(gestion))
        except (ValueError, TypeError):
            pass

    if tipo_doc == 'resoluciones':
        from django.db.models import F, Value, CharField, IntegerField
        from django.db.models.functions import Cast, Substr, Coalesce
        qs = qs.annotate(
            numero_int=Cast(
                Coalesce(Substr(F('numero'), 1, 2), Value('0')),
                IntegerField()
            )
        ).order_by('numero_int', '-fecha', 'pm__paterno', 'pm__nombre')
    else:
        qs = qs.order_by('-fecha', 'pm__paterno', 'pm__nombre')

    items = list(qs)
    ids_all = [obj.pk for obj in items]

    if tipo_doc in ('resolucion', 'reconsideracion', 'resoluciones'):
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(resolucion_id__in=ids_all)
            .values_list('resolucion_id', flat=True)
        )
        notifs_map = {
            n.resolucion_id: n
            for n in Notificacion.objects.filter(resolucion_id__in=ids_all)
        }
    else:
        docs_con_pdf = set(
            DocumentoAdjunto.objects.filter(autotpe_id__in=ids_all)
            .values_list('autotpe_id', flat=True)
        )
        notifs_map = {
            n.autotpe_id: n
            for n in Notificacion.objects.filter(autotpe_id__in=ids_all)
        }

    wb = Workbook()
    ws = wb.active
    ws.title = titulo_tipo[:31]

    hdr_fill = PatternFill('solid', fgColor='2C3E50')
    hdr_font = Font(bold=True, color='FFFFFF', size=10, name='Arial')
    data_font = Font(size=9, name='Arial')
    thin = Side(style='thin', color='DEE2E6')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center')

    headers = ['N°', 'GRADO', 'PATERNO', 'NOMBRE', 'MATERNO', 'FECHA DOC.',
               'NOTIFICACIÓN', 'PDF', 'FOTO', 'AÑO PROM.', 'ARMA', 'CI', 'ESTADO SIM']
    col_widths = [10, 15, 20, 20, 20, 14, 14, 8, 8, 12, 10, 14, 22]

    for col_idx, (hdr, w) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=col_idx, value=hdr)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = center
        cell.border = border
        ws.column_dimensions[cell.column_letter].width = w

    def _fd(d):
        return d.strftime('%d/%m/%Y') if d else ''

    for row_idx, obj in enumerate(items, 2):
        notif = notifs_map.get(obj.pk)
        pm = obj.pm
        grado_str = pm.grado or '' if pm else ''
        paterno_str = pm.paterno or '' if pm else ''
        nombre_str = pm.nombre or '' if pm else ''
        materno_str = pm.materno or '' if pm else ''
        foto_str = 'SÍ' if (pm and pm.foto) else ''
        año_str = pm.anio_promocion if (pm and pm.anio_promocion) else ''
        arma_str = pm.arma or '' if pm else ''
        ci_str = int(pm.ci) if (pm and pm.ci) else ''
        notif_str = _fd(notif.fecha) if notif else 'PENDIENTE'
        pdf_str = 'SÍ' if obj.pk in docs_con_pdf else ''
        estado_str = obj.sim.get_estado_display() if obj.sim else ''

        row_data = [
            obj.numero or '', grado_str, paterno_str, nombre_str, materno_str,
            _fd(obj.fecha), notif_str, pdf_str, foto_str,
            año_str, arma_str, ci_str, estado_str,
        ]
        alt_fill = PatternFill('solid', fgColor='F8F9FA') if row_idx % 2 == 0 else None
        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = data_font
            cell.border = border
            cell.alignment = Alignment(vertical='center')
            if alt_fill:
                cell.fill = alt_fill

    ws.freeze_panes = 'A2'
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f'TPE_{tipo_doc.upper()}{"_" + gestion if gestion else ""}.xlsx'
    response = HttpResponse(
        buf.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{fname}"'
    return response


# ============================================================
# IMPORTACIÓN HISTÓRICA - Análisis automático de documentos
# ============================================================

def _analizar_documentos_historicos(sim):
    """
    Analiza documentos existentes de un SIM e identifica patrones de llenado.
    Retorna lista de propuestas por militar.
    """
    propuestas = []

    for pm_sim in sim.pm_sim_set.select_related('pm').all():
        pm = pm_sim.pm

        # Buscar documentos relacionados
        res_primera = Resolucion.objects.filter(
            sim=sim, pm=pm, instancia='PRIMERA'
        ).select_related('abogado').first()

        res_rr = Resolucion.objects.filter(
            sim=sim, pm=pm, instancia='RECONSIDERACION'
        ).first()

        autos_tpe = AUTOTPE.objects.filter(
            sim=sim, pm=pm
        ).select_related('abogado')

        apelaciones_tsp = ApelacionTSP.objects.filter(
            sim=sim, pm=pm
        )

        # Análisis de patrones

        # Patrón 1: Solo RES PRIMERA (sin RR, sin autos)
        if res_primera and not res_rr and not autos_tpe.exists():
            propuesta = {
                'pm': pm,
                'patron': 'RES_SOLO',
                'titulo': 'Solo Resolución PRIMERA (sin apelación)',
                'documentos_encontrados': ['RES (PRIMERA)'],
                'falta': ['RR', 'Autos'],
                'estado_propuesto': 'PROCESO_CONCLUIDO_TPE',
                'fase_propuesta': 'NOTIFICADO_1RA',
                'acciones': 'Cambiar estado y fase (caso concluido sin apelación)'
            }
            propuestas.append(propuesta)

        # Patrón 2: RES PRIMERA + RR (sin autos)
        elif res_primera and res_rr and not autos_tpe.exists():
            propuesta = {
                'pm': pm,
                'patron': 'RES_RR_SOLO',
                'titulo': 'Resolución + Reconsideración (sin Ejecutoria)',
                'documentos_encontrados': ['RES (PRIMERA)', 'RES (RECONSIDERACIÓN)'],
                'falta': ['Autos'],
                'estado_propuesto': 'PROCESO_CONCLUIDO_TPE',
                'fase_propuesta': 'NOTIFICADO_RR',
                'acciones': 'Cambiar estado y fase (caso concluido en 2da instancia)'
            }
            propuestas.append(propuesta)

        # Patrón 3: RES PRIMERA + Autos TPE (sin RR explícito)
        elif res_primera and autos_tpe.exists() and not res_rr:
            auto_ejecutoria = autos_tpe.filter(tipo='AUTO_EJECUTORIA').first()
            if auto_ejecutoria:
                propuesta = {
                    'pm': pm,
                    'patron': 'RES_AUTO_EJECUTORIA',
                    'titulo': 'Resolución + Auto de Ejecutoria (ejecución directa)',
                    'documentos_encontrados': ['RES (PRIMERA)', 'AUTO EJECUTORIA'],
                    'falta': ['RR'],
                    'estado_propuesto': 'PROCESO_CONCLUIDO_TPE',
                    'fase_propuesta': 'MEMORANDUM_RETORNADO' if auto_ejecutoria.memorandums.exists() else 'EJECUTORIA_NOTIFICADA',
                    'acciones': 'Cambiar estado y fase (caso ejecutoriado)'
                }
                propuestas.append(propuesta)

        # Patrón 4: Todos los documentos (RES + RR + Autos)
        elif res_primera and res_rr and autos_tpe.exists():
            propuesta = {
                'pm': pm,
                'patron': 'COMPLETO',
                'titulo': 'Ciclo completo registrado',
                'documentos_encontrados': [
                    'RES (PRIMERA)',
                    'RES (RECONSIDERACIÓN)',
                    f'AUTOS ({autos_tpe.count()})'
                ],
                'falta': [],
                'estado_propuesto': 'PROCESO_CONCLUIDO_TPE',
                'fase_propuesta': 'MEMORANDUM_RETORNADO',
                'acciones': 'Estado y fase ya correctos (revisar si falta algo)'
            }
            propuestas.append(propuesta)

        # Patrón 5: Apelación al TSP
        if apelaciones_tsp.exists():
            propuesta = {
                'pm': pm,
                'patron': 'APELACION_TSP',
                'titulo': 'Caso en apelación al TSP',
                'documentos_encontrados': ['RAP (APELACIÓN TSP)'],
                'falta': ['Respuesta TSP'],
                'estado_propuesto': 'PROCESO_EN_EL_TSP',
                'fase_propuesta': 'ELEVADO_TSP',
                'acciones': 'Cambiar a estado TSP (caso elevado al Tribunal Supremo)'
            }
            propuestas.append(propuesta)

    return propuestas


def _normalizar_texto_busqueda(texto):
    """Quita acentos y ñ para búsqueda flexible en apellidos y nombres."""
    nfkd = unicodedata.normalize('NFKD', texto)
    sin_acentos = ''.join(c for c in nfkd if not unicodedata.combining(c))
    return sin_acentos.upper()


def _filtrar_pm_sim_por_campo(qs, campo, valor):
    """Filtra PM_SIM por un campo de PM (paterno, materno, nombre) de forma insensible a acentos."""
    valor_norm = _normalizar_texto_busqueda(valor)
    if connection.vendor == 'mysql':
        alias = f'{campo}_norm'
        qs = qs.annotate(**{
            alias: Collate(Replace(f'pm__{campo}', Value('Ñ'), Value('N')), 'utf8mb4_general_ci')
        })
        return qs.filter(**{f'{alias}__icontains': valor_norm})
    return qs.filter(**{f'pm__{campo}__icontains': valor.strip()})


@rol_requerido('AYUDANTE')
def ayudante_importar_historico(request):
    """
    Vista de actualización individual de estado, fase (PM_SIM) y registro de memorándum.
    GET: Busca por paterno, materno, nombre y/o código SIM; selecciona un PM_SIM para editar.
    POST: Guarda cambios individuales de estado/fase en PM_SIM, recalcula SIM y crea/actualiza Memorándum.
    """
    paterno = request.GET.get('paterno', '').strip()
    materno = request.GET.get('materno', '').strip()
    nombre = request.GET.get('nombre', '').strip()
    codigo = request.GET.get('codigo', '').strip()
    pm_sim_id = request.GET.get('pm_sim_id', '').strip()

    busqueda_params = {
        k: v for k, v in [
            ('paterno', paterno),
            ('materno', materno),
            ('nombre', nombre),
            ('codigo', codigo),
        ] if v
    }
    busqueda_realizada = bool(busqueda_params)
    busqueda_querystring = urlencode(busqueda_params)

    busqueda_form = BuscarSIMHistoricoForm(initial=busqueda_params)
    edicion_form = None
    pm_sim = None
    sim = None
    pm = None
    resultados = []
    otros_pm_sims = []
    propuestas = []
    memorandums = []

    if busqueda_realizada:
        qs = PM_SIM.objects.select_related('sim', 'pm')
        if codigo:
            qs = qs.filter(sim__codigo__icontains=codigo)
        if paterno:
            qs = _filtrar_pm_sim_por_campo(qs, 'paterno', paterno)
        if materno:
            qs = _filtrar_pm_sim_por_campo(qs, 'materno', materno)
        if nombre:
            qs = _filtrar_pm_sim_por_campo(qs, 'nombre', nombre)

        resultados = list(
            qs.order_by('-sim__fecha_ingreso', 'sim__codigo', 'pm__paterno', 'pm__nombre')[:50]
        )

    if pm_sim_id and pm_sim_id.isdigit():
        pm_sim = PM_SIM.objects.select_related('sim', 'pm').filter(id=int(pm_sim_id)).first()
        if not pm_sim:
            messages.error(request, 'No se encontró el registro militar-sumario seleccionado.')
    elif len(resultados) == 1:
        pm_sim = resultados[0]

    if request.method == 'POST':
        post_pm_sim_id = request.POST.get('pm_sim_id', '').strip()
        if not post_pm_sim_id or not post_pm_sim_id.isdigit():
            messages.error(request, 'No se especificó el registro individual a actualizar.')
        else:
            pm_sim = get_object_or_404(PM_SIM.objects.select_related('sim', 'pm'), id=int(post_pm_sim_id))
            sim = pm_sim.sim
            pm = pm_sim.pm
            edicion_form = EditarSIMHistoricoForm(request.POST, instance=pm_sim, sim=sim, pm=pm)

            if edicion_form.is_valid():
                nuevo_estado = edicion_form.cleaned_data['estado']
                nueva_fase = edicion_form.cleaned_data['fase']

                fecha_conclusion = pm_sim.fecha_conclusion
                if nuevo_estado in SIM.ESTADOS_CONCLUIDOS and not fecha_conclusion:
                    fecha_conclusion = timezone.now().date()

                with transaction.atomic():
                    PM_SIM.objects.filter(pk=pm_sim.pk).update(
                        estado=nuevo_estado,
                        fase=nueva_fase,
                        fecha_conclusion=fecha_conclusion,
                    )
                    sim.recalcular_estado_desde_pm_sim()
                    pm_sim.refresh_from_db()

                    memo_numero = (edicion_form.cleaned_data.get('memo_numero') or '').strip()
                    memo_fecha = edicion_form.cleaned_data.get('memo_fecha')
                    memo_fecha_entrega = edicion_form.cleaned_data.get('memo_fecha_entrega')
                    doc_vinculado = (edicion_form.cleaned_data.get('documento_vinculado') or '').strip()

                    if memo_numero and memo_fecha and doc_vinculado:
                        tipo_doc, doc_id = doc_vinculado.split(':', 1)
                        resolucion = None
                        autotpe = None
                        if tipo_doc == 'res':
                            resolucion = get_object_or_404(Resolucion, id=int(doc_id), sim=sim)
                        elif tipo_doc == 'auto':
                            autotpe = get_object_or_404(AUTOTPE, id=int(doc_id), sim=sim)

                        Memorandum.objects.update_or_create(
                            numero=memo_numero.upper(),
                            resolucion=resolucion,
                            autotpe=autotpe,
                            defaults={
                                'fecha': memo_fecha,
                                'fecha_entrega': memo_fecha_entrega or None,
                            }
                        )

                msg = (
                    f'Registro actualizado para {pm.get_grado_display() or ""} {pm.paterno} {pm.nombre} '
                    f'en {sim.codigo}. Estado: {pm_sim.get_estado_display()}, '
                    f'Fase: {pm_sim.get_fase_display() or "Sin fase"}'
                )
                if memo_numero:
                    msg += f' | Memorándum registrado: {memo_numero.upper()}'
                messages.success(request, msg)

                redirect_params = dict(busqueda_params)
                redirect_params['pm_sim_id'] = pm_sim.id
                return redirect(f"{reverse('ayudante_importar_historico')}?{urlencode(redirect_params)}")
            else:
                messages.error(request, 'Error al guardar los cambios. Verifica los datos ingresados.')

    if pm_sim:
        sim = pm_sim.sim
        pm = pm_sim.pm
        otros_pm_sims = list(
            sim.pm_sim_set.select_related('pm').order_by('pm__paterno', 'pm__nombre')
        )
        propuestas = [
            p for p in _analizar_documentos_historicos(sim) if p['pm'].id == pm.id
        ]
        memorandums = list(
            Memorandum.objects.filter(
                Q(resolucion__sim=sim) | Q(autotpe__sim=sim)
            ).select_related('resolucion', 'resolucion__pm', 'autotpe', 'autotpe__pm').order_by('-fecha', '-id')
        )
        if edicion_form is None:
            edicion_form = EditarSIMHistoricoForm(instance=pm_sim, sim=sim, pm=pm)

    context = {
        'form': busqueda_form,
        'edicion_form': edicion_form,
        'pm_sim': pm_sim,
        'sim': sim,
        'pm': pm,
        'resultados': resultados,
        'otros_pm_sims': otros_pm_sims,
        'busqueda_realizada': busqueda_realizada,
        'busqueda_querystring': busqueda_querystring,
        'propuestas': propuestas,
        'total_propuestas': len(propuestas),
        'memorandums': memorandums,
    }

    return render(request, 'tpe_app/ayudante/importar_historico.html', context)
