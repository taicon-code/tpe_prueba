# ============================================================
#  MODELOS DJANGO — SISTEMA DE SUMARIOS INFORMATIVOS MILITARES
#  Versión 4.2 — Reestructuración TSP: ApelacionTSP + ActuadoTSP
#                (reemplaza RecursoTSP y AUTOTSP)
# ============================================================

from django.db import models
from django.utils import timezone
from simple_history.models import HistoricalRecords
from datetime import date, timedelta


# Cache de feriados en memoria para evitar queries repetidas a la BD
_FERIADOS_CACHE = {}


# ============================================================
# MODELO 0: FeriadoBolivia — feriados nacionales configurables
# ============================================================
class FeriadoBolivia(models.Model):
    fecha       = models.DateField(unique=True, verbose_name='Fecha')
    descripcion = models.CharField(max_length=100, verbose_name='Descripción')
    anio        = models.IntegerField(db_index=True, verbose_name='Año')

    class Meta:
        db_table            = 'feriado_bolivia'
        verbose_name        = 'Feriado Bolivia'
        verbose_name_plural = 'Feriados Bolivia'
        ordering            = ['fecha']

    def __str__(self):
        return f"{self.fecha} — {self.descripcion}"


# Fallback para cuando la tabla aún no existe (primera migración)
_FERIADOS_FALLBACK = [
    date(2026, 1, 23), date(2026, 2, 16), date(2026, 2, 17),
    date(2026, 4, 3),  date(2026, 5, 1),  date(2026, 6, 4),
    date(2026, 6, 5),  date(2026, 6, 22), date(2026, 8, 6),
    date(2026, 8, 7),  date(2026, 11, 2), date(2026, 12, 25),
]

# Constante pública para uso en vistas
FERIADOS_2026 = _FERIADOS_FALLBACK


def add_business_days(fecha_inicio, dias):
    """Suma 'dias' días hábiles a fecha_inicio, excluyendo feriados (cached).

    Si fecha_inicio es None devuelve None (caso comun en sumarios historicos).
    """
    global _FERIADOS_CACHE

    if fecha_inicio is None:
        return None

    años_requeridos = {fecha_inicio.year, (fecha_inicio + timedelta(days=dias * 2 + 10)).year}

    # Cargar años faltantes en el caché
    for año in años_requeridos:
        if año not in _FERIADOS_CACHE:
            try:
                _FERIADOS_CACHE[año] = set(
                    FeriadoBolivia.objects.filter(anio=año).values_list('fecha', flat=True)
                )
                if not _FERIADOS_CACHE[año]:
                    _FERIADOS_CACHE[año] = set(_FERIADOS_FALLBACK)
            except Exception:
                _FERIADOS_CACHE[año] = set(_FERIADOS_FALLBACK)

    # Combinar feriados de todos los años necesarios
    feriados = set()
    for año in años_requeridos:
        feriados.update(_FERIADOS_CACHE.get(año, _FERIADOS_FALLBACK))

    fecha = fecha_inicio
    contados = 0
    while contados < dias:
        fecha += timedelta(days=1)
        if fecha.weekday() < 5 and fecha not in feriados:
            contados += 1
    return fecha


def get_pendientes_ejecutoria():
    """
    Retorna dos listas de casos pendientes de Auto de Ejecutoria:
    - por_res: Resoluciones PRIMERA notificadas sin RECONSIDERACION, plazo 15d vencido
    - por_rr:  Resoluciones RECONSIDERACION notificadas sin APELACION, plazo 15d vencido

    Implementacion con subqueries Exists() para evitar N+1: una sola query
    SQL por lista, en lugar de ~5 queries por resolucion. Para 1000
    resoluciones esto pasa de ~5000 queries a 2.
    """
    from django.db.models import Exists, OuterRef
    from django.utils import timezone

    hoy = timezone.now().date()

    # Subqueries reutilizables (referencian a la resolucion outer por pk/sim)
    tiene_rap          = ApelacionTSP.objects.filter(resolucion=OuterRef('pk'))
    tiene_memo_directo = Memorandum.objects.filter(resolucion=OuterRef('pk'))
    tiene_auto_ejec    = AUTOTPE.objects.filter(sim=OuterRef('sim'), tipo='AUTO_EJECUTORIA')
    tiene_custodia_ejec = CustodiaSIM.objects.filter(
        sim=OuterRef('sim'), motivo='EJECUTORIA', fecha_entrega__isnull=True
    )

    def _aplicar_exclusiones_comunes(qs):
        """Excluye resoluciones que ya tienen RAP, memo, auto de ejecutoria o custodia activa."""
        return (
            qs.annotate(
                _tiene_rap=Exists(tiene_rap),
                _tiene_memo=Exists(tiene_memo_directo),
                _tiene_auto_ejec=Exists(tiene_auto_ejec),
                _tiene_custodia=Exists(tiene_custodia_ejec),
            )
            .filter(_tiene_rap=False, _tiene_memo=False,
                    _tiene_auto_ejec=False, _tiene_custodia=False)
        )

    # ── PRIMERA RESOLUCION ───────────────────────────────────────────
    tiene_rr_contra = Resolucion.objects.filter(
        instancia='RECONSIDERACION', resolucion_origen=OuterRef('pk')
    )
    res_qs = (
        _aplicar_exclusiones_comunes(
            Resolucion.objects
            .filter(instancia='PRIMERA',
                    notificacion__isnull=False,
                    notificacion__fecha__isnull=False,
                    sim__estado='PROCESO_EN_EL_TPE')
            .select_related('sim', 'pm', 'abogado', 'notificacion')
        )
        .annotate(_tiene_rr=Exists(tiene_rr_contra))
        .filter(_tiene_rr=False)
    )

    por_res = []
    for res in res_qs:
        fecha_limite = add_business_days(res.notificacion.fecha, 15)
        if fecha_limite and fecha_limite <= hoy:
            res.fecha_limite = fecha_limite
            res.dias_vencido = (hoy - fecha_limite).days
            por_res.append(res)

    # ── RECURSO DE RECONSIDERACION ───────────────────────────────────
    rr_qs = _aplicar_exclusiones_comunes(
        Resolucion.objects
        .filter(instancia='RECONSIDERACION',
                notificacion__isnull=False,
                notificacion__fecha__isnull=False,
                sim__estado='PROCESO_EN_EL_TPE')
        .select_related('sim', 'pm', 'abogado', 'resolucion_origen', 'notificacion')
    )

    por_rr = []
    for rr in rr_qs:
        fecha_limite = add_business_days(rr.notificacion.fecha, 15)
        if fecha_limite and fecha_limite <= hoy:
            rr.fecha_limite = fecha_limite
            rr.dias_vencido = (hoy - fecha_limite).days
            por_rr.append(rr)

    return por_res, por_rr


def calcular_grado_esperado(anio_promocion, escalafon, anio_referencia=None):
    """Retorna el grado que debería tener un militar según años de servicio y escalafón."""
    if not anio_promocion or not escalafon:
        return None
    if anio_referencia is None:
        from datetime import datetime
        anio_referencia = datetime.now().year
    años = anio_referencia - anio_promocion

    if escalafon in ('GENERAL', 'OFICIAL SUPERIOR', 'OFICIAL SUBALTERNO'):
        if años < 6:    return 'SBTTE.'
        elif años < 11: return 'TTE.'
        elif años < 16: return 'CAP.'
        elif años < 21: return 'MY.'
        elif años < 26: return 'TCNL.'
        elif años < 31: return 'CNL.'
        else:           return 'GRAL. BRIG.'

    elif escalafon in ('SUBOFICIAL', 'SARGENTO'):
        if años < 4:    return 'SGTO. INCL.'
        elif años < 7:  return 'SGTO. 2DO.'
        elif años < 11: return 'SGTO. 1RO.'
        elif años < 16: return 'SOF. INCL.'
        elif años < 21: return 'SOF. 2DO.'
        elif años < 26: return 'SOF. 1RO.'
        elif años < 31: return 'SOF. MY.'
        else:           return 'SOF. MTRE.'

    return None


# ============================================================
# MODELO 1: PM — Personal Militar
# ============================================================
class PM(models.Model):

    ESCALAFON_CHOICES = [
        ('GENERAL',            'GENERAL'),
        ('OFICIAL SUPERIOR',   'OFICIAL SUPERIOR'),
        ('OFICIAL SUBALTERNO', 'OFICIAL SUBALTERNO'),
        ('SUBOFICIAL',         'SUBOFICIAL'),
        ('SARGENTO',           'SARGENTO'),
        ('TROPA',              'TROPA'),
        ('EMPLEADO CIVIL',     'EMPLEADO CIVIL'),
    ]
    GRADO_CHOICES = [
        ('GRAL. EJTO.', 'GRAL. EJTO.'), ('GRAL. DIV.',  'GRAL. DIV.'),
        ('GRAL. BRIG.', 'GRAL. BRIG.'),
        ('CNL.',  'CNL.'), ('TCNL.', 'TCNL.'), ('MY.',   'MY.'),
        ('CAP.',   'CAP.'), ('TTE.',   'TTE.'), ('SBTTE.', 'SBTTE.'),
        ('SOF. MTRE.', 'SOF. MTRE.'), ('SOF. MY.',   'SOF. MY.'),
        ('SOF. 1RO.',  'SOF. 1RO.'),  ('SOF. 2DO.',  'SOF. 2DO.'),
        ('SOF. INCL.', 'SOF. INCL.'),
        ('SGTO. 1RO.',  'SGTO. 1RO.'), ('SGTO. 2DO.',  'SGTO. 2DO.'),
        ('SGTO. INCL.', 'SGTO. INCL.'),
        ('CABO',  'CABO'), ('DGTE.', 'DGTE.'), ('SLDO.', 'SLDO.'),
        ('PROF. V', 'PROF. V'), ('PROF. IV', 'PROF. IV'), ('PROF. III', 'PROF. III'),
        ('PROF. II', 'PROF. II'), ('PROF. I', 'PROF. I'),
        ('TEC. V', 'TEC. V'), ('TEC. IV', 'TEC. IV'), ('TEC. III', 'TEC. III'),
        ('TEC. II', 'TEC. II'), ('TEC. I', 'TEC. I'),
        ('ADM. V', 'ADM. V'), ('ADM. IV', 'ADM. IV'), ('ADM. III', 'ADM. III'),
        ('ADM. II', 'ADM. II'), ('ADM. I', 'ADM. I'),
        ('APAD. V', 'APAD. V'), ('APAD. IV', 'APAD. IV'), ('APAD. III', 'APAD. III'),
        ('APAD. II', 'APAD. II'), ('APAD. I', 'APAD. I'),
    ]
    ARMA_CHOICES = [
        ('INF.',    'INF.'), ('CAB.',    'CAB.'), ('ART.',    'ART.'),
        ('ING.',    'ING.'), ('COM.',    'COM.'), ('LOG.',    'LOG.'),
        ('M.B.',    'M.B.'), ('INT.',    'INT.'), ('SAN.',    'SAN.'),
        ('MOT.',    'MOT.'), ('TGRAFO.', 'TGRAFO.'), ('AV.', 'AV.'), ('MÚS.',   'MÚS.'),
    ]
    ESTADO_CHOICES = [
        ('ACTIVO',             'ACTIVO'),
        ('SERVICIO ACTIVO',    'SERVICIO ACTIVO'),
        ('LETRA A',            'LETRA A'),
        ('SERVICIO PASIVO',    'SERVICIO PASIVO'),
        ('RETIRO OBLIGATORIO', 'RETIRO OBLIGATORIO'),
        ('RESERVA ACTIVA',     'RESERVA ACTIVA'),
        ('BAJA',               'BAJA'),
        ('FALLECIDO',          'FALLECIDO'),
        ('NO HABIDO',          'NO HABIDO'),
        ('OTRO',               'OTRO'),
    ]

    ci            = models.DecimalField(max_digits=13, decimal_places=0, unique=True, null=True, blank=True, verbose_name='Cédula de Identidad')
    escalafon     = models.CharField(max_length=20, choices=ESCALAFON_CHOICES, null=True, blank=True, verbose_name='Escalafón')
    grado         = models.CharField(max_length=20, choices=GRADO_CHOICES,     null=True, blank=True, verbose_name='Grado Actual')
    arma          = models.CharField(max_length=20, choices=ARMA_CHOICES,      null=True, blank=True, verbose_name='Arma')
    especialidad  = models.CharField(max_length=30, null=True, blank=True, verbose_name='Especialidad')
    nombre        = models.CharField(max_length=50, verbose_name='Nombre')
    paterno       = models.CharField(max_length=50, db_index=True, verbose_name='Apellido Paterno')
    materno       = models.CharField(max_length=50, null=True, blank=True, verbose_name='Apellido Materno')
    estado        = models.CharField(max_length=25, choices=ESTADO_CHOICES, default='ACTIVO', verbose_name='Estado')
    anio_promocion = models.IntegerField(null=True, blank=True, verbose_name='Año de Egreso')
    no_ascendio   = models.BooleanField(default=False, verbose_name='No ascendió al grado correspondiente')
    foto          = models.ImageField(upload_to='fotos_pm/', null=True, blank=True, verbose_name='Foto')

    history = HistoricalRecords()  # Auditoría: registra cambios en Personal Militar

    class Meta:
        db_table            = 'pm'
        verbose_name        = 'Personal Militar'
        verbose_name_plural = 'Personal Militar'
        ordering            = ['paterno', 'nombre']

    def __str__(self):
        return f"{self.get_grado_display()} {self.nombre} {self.paterno}"

    def save(self, *args, **kwargs):
        self.nombre      = self.nombre.upper()      if self.nombre      else self.nombre
        self.paterno     = self.paterno.upper()     if self.paterno     else self.paterno
        self.materno     = self.materno.upper()     if self.materno     else self.materno
        self.especialidad = self.especialidad.upper() if self.especialidad else self.especialidad
        super().save(*args, **kwargs)

    @property
    def años_servicio(self):
        if not self.anio_promocion:
            return None
        from datetime import datetime
        return datetime.now().year - self.anio_promocion

    @property
    def grado_esperado(self):
        if self.no_ascendio or not self.anio_promocion or not self.escalafon:
            return None
        return calcular_grado_esperado(self.anio_promocion, self.escalafon)

    @property
    def estado_carrera_calculado(self):
        años = self.años_servicio
        if años is None:
            return None
        if años < 30:
            return 'ACTIVO'
        elif años < 35:
            es_tope = (self.grado in ('GRAL. EJTO.', 'GRAL. DIV.', 'GRAL. BRIG.', 'SOF. MTRE.')
                       and not self.no_ascendio)
            return 'ACTIVO' if es_tope else 'SERVICIO ACTIVO'
        elif años == 35:
            return 'LETRA A'
        else:
            return 'SERVICIO PASIVO'



# ============================================================
# MODELO 2B: VOCAL_TPE — Vocales del Tribunal
# ============================================================
class VOCAL_TPE(models.Model):

    CARGO_CHOICES = [
        ('PRESIDENTE',       'Presidente'),
        ('VICEPRESIDENTE',   'Vicepresidente'),
        ('VOCAL',            'Vocal'),
        ('RELATOR',          'Vocal Relator'),
        ('SECRETARIO_ACTAS', 'Secretario de Actas'),
        ('ASESOR_JEFE',      'Asesor Jurídico del Dpto. I-PERS'),
        ('ASESOR_JURIDICO',  'Asesor Jurídico del Comando General'),
    ]

    pm       = models.ForeignKey(PM, on_delete=models.RESTRICT, verbose_name='Militar')
    cargo    = models.CharField(max_length=20, choices=CARGO_CHOICES, verbose_name='Cargo en Tribunal')
    cargo_em = models.CharField(max_length=100, null=True, blank=True, verbose_name='Cargo en Estado Mayor')
    activo   = models.BooleanField(default=True, verbose_name='Activo')

    class Meta:
        db_table            = 'vocal_tpe'
        verbose_name        = 'Vocal del Tribunal'
        verbose_name_plural = 'Vocales del Tribunal'
        ordering            = ['cargo', 'pm__paterno']

    def __str__(self):
        estado = '' if self.activo else ' (inactivo)'
        return f"{self.get_cargo_display()} — {self.pm}{estado}"

    @property
    def identificacion_completa(self):
        """Grado + nombre + cargo EM para mostrar en documentos."""
        partes = [str(self.pm)]
        if self.cargo_em:
            partes.append(self.cargo_em)
        return ' — '.join(partes)


# ============================================================
# MODELO 3: SIM — Sumario Informativo Militar (tabla central)
# ============================================================
class SIM(models.Model):

    TIPO_CHOICES = [
        ('DISCIPLINARIO',  'DISCIPLINARIO'),
        ('ADMINISTRATIVO', 'ADMINISTRATIVO'),
        ('ASCENSO POSTUMO', 'ASCENSO POSTUMO'),
        ('SOLICITUD DE RETIRO VOLUNTARIO', 'SOLICITUD DE RETIRO VOLUNTARIO'),
        ('SOLICITUD_LETRA_D',        'SOLICITUD LETRA D'),
        ('SOLICITUD_LICENCIA_MAXIMA', 'SOLICITUD LICENCIA MAXIMA'),
        ('SOLICITUD_RESTITUCION_ANTIGUEDAD', 'SOLICITUD RESTITUCIÓN ANTIGUEDAD'),
        ('SOLICITUD_DE_RESTITUCION_DE_DERECHOS_PROFESIONALES', 'SOLICITUD DE RESTITUCIÓN DE DERECHOS PROFESIONALES'),
        ('SOLICITUD_ASCENSO_AL_GRADO_INMEDIATO_SUPERIOR', 'SOLICITUD ASCENSO AL GRADO INMEDIATO SUPERIOR'),
        ('SOLICITUD DE EXIMIR REQUISITO DE ASCENSO', 'SOLICITUD DE EXIMIR REQUISITO DE ASCENSO'),
        ('SOLICITUD_ART_114_(Invalidez Instructor)',   'SOLICITUD ARTÍCULO 114 (INVALIDEZ INSTRUCTOR)'),
        ('SOLICITUD_ART_117_(Fallecimiento)',  'SOLICITUD ARTÍCULO 117 (FALLECIMIENTO)'),
        ('SOLICITUD_ART_118_(Invalidez Sldo)', 'SOLICITUD ARTÍCULO 118 (INVALIDEZ SLDO)'),
        ('INSTITUCIONAL', 'INSTITUCIONAL'),
    ]

    MOTIVO_REAPERTURA_CHOICES = [
        ('NULIDAD_OBRADOS',    'Nulidad de Obrados'),
        ('VICIO_PROCESAL',     'Vicio Procesal'),
        ('ERROR_JURIDICO',     'Error Jurídico'),
        ('FALTA_NOTIFICACION', 'Falta de Notificación'),
        ('OTRO',               'Otro Motivo'),
    ]

    ESTADO_CHOICES = [
        ('PARA_AGENDA',               'Para Agenda'),
        ('PROCESO_EN_EL_TPE',         'Proceso en el TPE'),
        ('PROCESO_EN_EL_TSP',         'Proceso en el TSP'),
        ('CUMPLIMIENTO_EN_TPE',       'En Cumplimiento (Devuelto por TSP)'),
        ('PROCESO_CONCLUIDO_TPE',     'Proceso Concluido (TPE)'),
        ('PROCESO_CONCLUIDO_TSP_TPE', 'Proceso Concluido (TSP-TPE)'),
        ('PROCESO_EJECUTADO',         'Proceso Ejecutado'),
        ('OBSERVADO',                 'Observado'),
        ('INSTITUCIONAL_VIGENTE',     'Vigente (Institucional)'),
        ('INSTITUCIONAL_CONCLUIDO',   'Concluido (Institucional)'),
    ]

    FASE_CHOICES = [
        # ── Ruta TPE (sin RAP) ───────────────────────────────────────────
        ('PARA_AGENDA',           'Para Agenda'),
        ('EN_DICTAMEN_1RA',       'En Dictamen (1ra. Resolución)'),
        ('1RA_RESOLUCION',        'Emitida 1ra. Resolución'),
        ('NOTIFICACION_1RA',      'En Proceso de Notificación (1ra.)'),
        ('NOTIFICADO_1RA',        'Notificado (1ra. Resolución)'),
        ('EN_ESPERA_RR',          'En Espera de RR (plazo 15 días)'),
        ('PARA_AGENDA_RR',        'Para Agenda (RR)'),
        ('EN_DICTAMEN_RR',        'En Dictamen (2da. Resolución / RR)'),
        ('2DA_RESOLUCION',        'Emitida 2da. Resolución (RR)'),
        ('NOTIFICACION_RR',       'En Proceso de Notificación (RR)'),
        ('NOTIFICADO_RR',         'Notificado (RR)'),
        ('EN_ESPERA_RAP',         'EN ESPERA DE SU REC. AP. (15 DIAS)'),
        ('EN_AGENDA_EJECUTORIA',      'Agendado para Ejecutoria'),
        ('EN_EJECUTORIA',             'Sesión de Ejecutoria Realizada'),
        ('EJECUTORIA_PARA_NOTIFICAR', 'Auto de Ejecutoria Emitido (Pte. Notificar)'),
        ('EJECUTORIA_NOTIFICADA',     'Ejecutoria Notificada (Pte. Archivo)'),
        ('PENDIENTE_ARCHIVO',     'Pendiente Archivo SPRODA'),
        ('CONCLUIDO',             'Archivado / Concluido (TPE)'),
        ('MEMORANDUM_RETORNADO',  'Memorándum Retornado (Proceso Ejecutado)'),
        # ── Ruta TSP (con RAP) ───────────────────────────────────────────
        ('ELEVADO_TSP',               'Elevado al TSP'),
        ('RECIBIDO_TSP',              'Pronunciamiento TSP Recibido en TPE'),
        ('EN_CUMPLIMIENTO',           'Auto de Cumplimiento/Ejecutoria en Elaboración'),
        ('EN_AGENDA_CUMPLIMIENTO',    'Agendado para Reunión (Cumplimiento TSP)'),
        ('CUMPLIMIENTO_EMITIDO',      'Auto de Cumplimiento/Ejecutoria Emitido'),
        ('CUMPLIMIENTO_NOTIFICADO',   'Cumplimiento TSP Notificado (Pte. Archivo)'),
        ('CONCLUIDO_TSP_TPE',         'Archivado / Concluido (TSP-TPE)'),
        ('NULIDAD_TSP',               'Nulidad de Obrados por el TSP'),
        # ── Ruta Institucional ────────────────────────────────────────────
        ('INSTITUCIONAL',             'Acto Institucional'),
    ]

    ESTADOS_CONCLUIDOS = (
        'PROCESO_CONCLUIDO_TPE',
        'PROCESO_CONCLUIDO_TSP_TPE',
        'PROCESO_EJECUTADO',
        'INSTITUCIONAL_CONCLUIDO',
    )

    ESTADO_JERARQUIA = {
        'PARA_AGENDA':               0,
        'OBSERVADO':                 0,
        'PROCESO_EN_EL_TPE':         1,
        'PROCESO_EN_EL_TSP':         2,
        'CUMPLIMIENTO_EN_TPE':       3,  # TSP devolvió doc, TPE ejecuta
        'PROCESO_CONCLUIDO_TPE':     4,  # era 3
        'PROCESO_CONCLUIDO_TSP_TPE': 4,  # mismo nivel que CONCLUIDO_TPE
        'PROCESO_EJECUTADO':         5,  # era 4
        'INSTITUCIONAL_VIGENTE':     10,
        'INSTITUCIONAL_CONCLUIDO':   11,
    }

    FASE_A_ESTADO = {
        # Ruta TPE
        'PARA_AGENDA':          'PARA_AGENDA',
        'EN_DICTAMEN_1RA':      'PROCESO_EN_EL_TPE',
        '1RA_RESOLUCION':       'PROCESO_EN_EL_TPE',
        'NOTIFICACION_1RA':     'PROCESO_EN_EL_TPE',
        'NOTIFICADO_1RA':       'PROCESO_EN_EL_TPE',
        'EN_ESPERA_RR':         'PROCESO_EN_EL_TPE',
        'PARA_AGENDA_RR':       'PROCESO_EN_EL_TPE',
        'EN_DICTAMEN_RR':       'PROCESO_EN_EL_TPE',
        '2DA_RESOLUCION':       'PROCESO_EN_EL_TPE',
        'NOTIFICACION_RR':      'PROCESO_EN_EL_TPE',
        'NOTIFICADO_RR':        'PROCESO_EN_EL_TPE',
        'EN_ESPERA_RAP':        'PROCESO_EN_EL_TPE',
        'EN_AGENDA_EJECUTORIA':      'PROCESO_EN_EL_TPE',
        'EN_EJECUTORIA':             'PROCESO_EN_EL_TPE',
        'EJECUTORIA_PARA_NOTIFICAR': 'PROCESO_EN_EL_TPE',
        'EJECUTORIA_NOTIFICADA':     'PROCESO_CONCLUIDO_TPE',
        'PENDIENTE_ARCHIVO':    'PROCESO_CONCLUIDO_TPE',
        'CONCLUIDO':            'PROCESO_CONCLUIDO_TPE',
        'MEMORANDUM_RETORNADO': 'PROCESO_EJECUTADO',
        # Ruta TSP
        'ELEVADO_TSP':             'PROCESO_EN_EL_TSP',
        'RECIBIDO_TSP':            'CUMPLIMIENTO_EN_TPE',       # TSP devolvió → nivel 3
        'EN_CUMPLIMIENTO':         'CUMPLIMIENTO_EN_TPE',
        'EN_AGENDA_CUMPLIMIENTO':  'CUMPLIMIENTO_EN_TPE',
        'CUMPLIMIENTO_EMITIDO':    'CUMPLIMIENTO_EN_TPE',
        'CUMPLIMIENTO_NOTIFICADO': 'PROCESO_CONCLUIDO_TSP_TPE', # notificado → concluye
        'CONCLUIDO_TSP_TPE':       'PROCESO_CONCLUIDO_TSP_TPE',
        'NULIDAD_TSP':             'PROCESO_CONCLUIDO_TSP_TPE',
        # Ruta Institucional
        'INSTITUCIONAL':           'INSTITUCIONAL_VIGENTE',
    }

    # Whitelist de transiciones válidas entre fases (máquina de estados)
    # Si fase actual no está aquí, cualquier nueva fase se permite (backward compat)
    FASE_TRANSICIONES_VALIDAS = {
        None: ['PARA_AGENDA'],  # Creación inicial
        'PARA_AGENDA': ['EN_DICTAMEN_1RA', 'EN_ESPERA_RAP'],  # Puede saltar a apelación temprano
        'EN_DICTAMEN_1RA': ['1RA_RESOLUCION'],
        '1RA_RESOLUCION': ['NOTIFICACION_1RA'],
        'NOTIFICACION_1RA': ['NOTIFICADO_1RA'],
        'NOTIFICADO_1RA': ['EN_ESPERA_RR', 'EN_ESPERA_RAP'],  # RR o directo a apelación
        'EN_ESPERA_RR': ['PARA_AGENDA_RR', 'PENDIENTE_ARCHIVO'],
        'PARA_AGENDA_RR': ['EN_DICTAMEN_RR'],
        'EN_DICTAMEN_RR': ['2DA_RESOLUCION'],
        '2DA_RESOLUCION': ['NOTIFICACION_RR', 'NOTIFICADO_RR'],
        'NOTIFICACION_RR': ['NOTIFICADO_RR'],
        'NOTIFICADO_RR': ['EN_ESPERA_RAP', 'EN_AGENDA_EJECUTORIA'],  # Apelación o ejecutoria
        'EN_ESPERA_RAP': ['ELEVADO_TSP'],
        'ELEVADO_TSP': ['RECIBIDO_TSP'],  # TSP responde
        'RECIBIDO_TSP': ['EN_CUMPLIMIENTO'],  # TPE ejecuta cumplimiento
        'EN_CUMPLIMIENTO': ['EN_AGENDA_CUMPLIMIENTO'],
        'EN_AGENDA_CUMPLIMIENTO': ['CUMPLIMIENTO_EMITIDO'],
        'CUMPLIMIENTO_EMITIDO': ['CUMPLIMIENTO_NOTIFICADO'],
        'CUMPLIMIENTO_NOTIFICADO': ['CONCLUIDO_TSP_TPE'],
        'EN_AGENDA_EJECUTORIA': ['EN_EJECUTORIA'],          # ADMIN1 confirma sesión
        'EN_EJECUTORIA': ['EJECUTORIA_PARA_NOTIFICAR'],    # ABOG2 crea Auto
        'EJECUTORIA_PARA_NOTIFICAR': ['EJECUTORIA_NOTIFICADA'],  # ADMIN3 notifica
        'EJECUTORIA_NOTIFICADA': ['PENDIENTE_ARCHIVO'],
        'PENDIENTE_ARCHIVO': ['CONCLUIDO', 'MEMORANDUM_RETORNADO'],
        'CONCLUIDO': ['MEMORANDUM_RETORNADO'],  # Memo llega después
        # TSP devolvió nulo → nueva versión (reapertura)
        'NULIDAD_TSP': ['PARA_AGENDA'],  # Reinicia como nuevo SIM
    }

    militares = models.ManyToManyField(PM, through='PM_SIM', verbose_name='Militares investigados')
    abogados  = models.ManyToManyField(PM, through='ABOG_SIM', related_name='sumarios_como_abogado', verbose_name='Abogados asignados')

    codigo             = models.CharField(max_length=25, db_index=True, verbose_name='Código SIM', help_text='Formato: PREFIJO-NUM/AÑO (ej: DJE-95/25)')
    version            = models.IntegerField(default=1, verbose_name='Versión', help_text='1=original, 2=1ª reapertura, etc.')
    origen             = models.ForeignKey(
                            'self', null=True, blank=True, on_delete=models.PROTECT,
                            related_name='reaperturas', verbose_name='SIM Original',
                            help_text='Si este SIM es reapertura de otro, referencia el original aquí')
    motivo_reapertura  = models.CharField(max_length=30, choices=MOTIVO_REAPERTURA_CHOICES,
                            null=True, blank=True, verbose_name='Motivo de Reapertura')
    fecha_ingreso      = models.DateField(null=True, blank=True, db_index=True, verbose_name='Fecha de Ingreso al TPE')
    numero_carpeta     = models.IntegerField(null=True, blank=True, verbose_name='N° Carpeta Física',
                            help_text='Número de ubicación física de la carpeta en el archivo (ej: 40–250)')
    estado             = models.CharField(max_length=30, choices=ESTADO_CHOICES,
                            default='PARA_AGENDA', db_index=True, verbose_name='Estado')
    fase               = models.CharField(max_length=30, choices=FASE_CHOICES,
                            default='PARA_AGENDA', null=True, blank=True, db_index=True,
                            verbose_name='Fase detallada del flujo')
    objeto             = models.TextField(verbose_name='Objeto del sumario')
    resumen            = models.CharField(max_length=200, verbose_name='Resumen')
    auto_final         = models.TextField(null=True, blank=True, verbose_name='Auto Final / Dictamen')
    tipo               = models.CharField(max_length=100, choices=TIPO_CHOICES, verbose_name='Tipo')
    fecha_registro     = models.DateTimeField(auto_now_add=True, verbose_name='Fecha de Registro')

    history = HistoricalRecords()  # Auditoría: registra todos los cambios en SIM

    class Meta:
        db_table            = 'sim'
        verbose_name        = 'Sumario Informativo Militar'
        verbose_name_plural = 'Sumarios Informativos Militares'
        ordering            = ['-fecha_registro']
        unique_together     = [('codigo', 'version')]

    def __str__(self):
        ver = f" v{self.version}" if self.version > 1 else ""
        estado_reap = " [REAPERTURA]" if self.origen else ""
        return f"{self.codigo}{ver}{estado_reap} — {self.resumen}"

    def get_estado_color(self):
        colores = {
            'PARA_AGENDA':      'primary',
            'PROCESO_EN_EL_TPE': 'warning',
            'EN_APELACION_TSP':  'danger',
        }
        return colores.get(self.estado, 'secondary')

    def get_fase_color(self):
        if not self.fase:
            return 'secondary'
        colores = {
            'PARA_AGENDA': 'primary', 'PARA_AGENDA_RR': 'primary',
            'EN_DICTAMEN_1RA': 'warning', 'EN_DICTAMEN_RR': 'warning',
            '1RA_RESOLUCION': 'success', '2DA_RESOLUCION': 'success',
            'NOTIFICACION_1RA': 'info', 'NOTIFICACION_RR': 'info',
            'EN_ESPERA_RR': 'danger', 'EN_ESPERA_RAP': 'danger',
            'ELEVADO_TSP': 'danger',
            'CONCLUIDO': 'success',
        }
        return colores.get(self.fase, 'secondary')

    def custodio_actual(self):
        return self.custodias.filter(fecha_entrega__isnull=True).first()

    def get_sim_original(self):
        if self.origen is None:
            return self
        return self.origen.get_sim_original()

    def get_arbol_genealogico(self):
        arbol = [self]
        for reapertura in self.reaperturas.order_by('id'):
            arbol.extend(reapertura.get_arbol_genealogico())
        return arbol

    def tiene_reaperturas(self):
        return self.reaperturas.exists()

    def recalcular_estado_desde_pm_sim(self):
        """Recalcula estado y fase resumen del SIM a partir de sus PM_SIM."""
        pms = list(self.pm_sim_set.all())
        if not pms:
            return
        activos = [p for p in pms if not p.esta_concluido]
        candidatos = activos if activos else pms
        elegido = max(candidatos, key=lambda p: self.ESTADO_JERARQUIA.get(p.estado, 0))
        if self.estado != elegido.estado or self.fase != elegido.fase:
            self.estado = elegido.estado
            self.fase = elegido.fase
            SIM.objects.filter(pk=self.pk).update(estado=self.estado, fase=self.fase)

    def resumen_estados_involucrados(self):
        """Retorna conteo de involucrados totales, concluidos y en trámite."""
        pms = list(self.pm_sim_set.all())
        concluidos = sum(1 for p in pms if p.esta_concluido)
        return {
            'total': len(pms),
            'concluidos': concluidos,
            'en_proceso': len(pms) - concluidos,
        }

    def actualizar_fase_involucrados(self, fase=None, pm=None, estado=None):
        """
        Actualiza fase/estado en PM_SIM para un militar específico (pm) o para
        los involucrados aún activos del sumario (cuando pm es None), y luego
        recalcula el estado/fase resumen del SIM.
        """
        qs = self.pm_sim_set.all()
        if pm is not None:
            pm_id = pm.pk if hasattr(pm, 'pk') else pm
            qs = qs.filter(pm_id=pm_id)
        pms = list(qs)
        if not pms:
            # Fallback si aún no existen PM_SIM asociados
            if fase:
                self.fase = fase
            if estado:
                self.estado = estado
            self.save()
            return

        for pm_sim in pms:
            # Si es acto conjunto (pm=None), no revertir militares ya concluidos
            # salvo que explícitamente se esté marcando conclusión/retorno/reapertura.
            if pm is None and pm_sim.esta_concluido and fase not in (
                'CONCLUIDO', 'CONCLUIDO_TSP_TPE', 'MEMORANDUM_RETORNADO',
                'PENDIENTE_ARCHIVO', 'PARA_AGENDA', 'INSTITUCIONAL',
            ):
                continue
            if fase:
                pm_sim.fase = fase
            if estado:
                pm_sim.estado = estado
            pm_sim.save(recalcular=False)
        self.recalcular_estado_desde_pm_sim()

    def save(self, *args, **kwargs):
        self.codigo    = self.codigo.upper()    if self.codigo    else self.codigo
        self.objeto    = self.objeto.upper()    if self.objeto    else self.objeto
        self.resumen   = self.resumen.upper()   if self.resumen   else self.resumen
        self.tipo      = self.tipo.upper()      if self.tipo      else self.tipo
        self.auto_final = self.auto_final.upper() if self.auto_final else self.auto_final

        # Validar transición de fase (máquina de estados)
        if self.pk:  # Solo si está siendo actualizado, no en creación
            try:
                sim_anterior = SIM.objects.get(pk=self.pk)
                fase_anterior = sim_anterior.fase
                fase_nueva = self.fase

                if fase_nueva != fase_anterior and fase_anterior is not None:
                    transiciones_validas = self.FASE_TRANSICIONES_VALIDAS.get(fase_anterior, [])
                    if transiciones_validas and fase_nueva not in transiciones_validas:
                        # En desarrollo, log. En producción, podrías lanzar ValidationError
                        import logging
                        logger = logging.getLogger('tpe_app')
                        logger.warning(
                            f'SIM {self.codigo}: transición inválida {fase_anterior} → {fase_nueva}. '
                            f'Transiciones válidas: {transiciones_validas}'
                        )
            except SIM.DoesNotExist:
                pass

        if self.fase and self.fase in self.FASE_A_ESTADO:
            nuevo_estado = self.FASE_A_ESTADO[self.fase]
            nivel_actual = self.ESTADO_JERARQUIA.get(self.estado, 0)
            nivel_nuevo  = self.ESTADO_JERARQUIA.get(nuevo_estado, 0)
            if nivel_nuevo >= nivel_actual:
                self.estado = nuevo_estado

        super().save(*args, **kwargs)


# ============================================================
# MODELO 4: PM_SIM — Tabla puente N:M (PM ↔ SIM)
# ============================================================
class PM_SIM(models.Model):

    sim           = models.ForeignKey(SIM, on_delete=models.PROTECT,  verbose_name='Sumario')
    pm            = models.ForeignKey(PM,  on_delete=models.RESTRICT, verbose_name='Militar')
    grado_en_fecha = models.CharField(
        max_length=20, choices=PM.GRADO_CHOICES,
        null=True, blank=True,
        verbose_name='Grado al momento del sumario'
    )
    estado = models.CharField(
        max_length=30, choices=SIM.ESTADO_CHOICES,
        default='PARA_AGENDA', db_index=True,
        verbose_name='Estado individual'
    )
    fase = models.CharField(
        max_length=30, choices=SIM.FASE_CHOICES,
        default='PARA_AGENDA', null=True, blank=True, db_index=True,
        verbose_name='Fase individual del flujo'
    )
    fecha_conclusion = models.DateField(
        null=True, blank=True,
        verbose_name='Fecha de conclusión individual'
    )

    class Meta:
        db_table            = 'pm_sim'
        verbose_name        = 'Militar en Sumario'
        verbose_name_plural = 'Militares en Sumario'
        unique_together     = ('sim', 'pm')

    def __str__(self):
        return f"{self.sim.codigo} — {self.pm}"

    @property
    def esta_concluido(self):
        return self.estado in SIM.ESTADOS_CONCLUIDOS

    def get_estado_badge_color(self):
        """Verde si concluyó su proceso, naranja si sigue en trámite."""
        return 'success' if self.esta_concluido else 'warning'

    def save(self, *args, **kwargs):
        recalcular = kwargs.pop('recalcular', True)
        if not self.pk and self.sim_id and self.estado == 'PARA_AGENDA' and self.fase == 'PARA_AGENDA':
            if self.sim.fase and self.sim.fase != 'PARA_AGENDA':
                self.fase = self.sim.fase
            if self.sim.estado and self.sim.estado != 'PARA_AGENDA':
                self.estado = self.sim.estado

        if self.fase and self.fase in SIM.FASE_A_ESTADO:
            nuevo_estado = SIM.FASE_A_ESTADO[self.fase]
            nivel_actual = SIM.ESTADO_JERARQUIA.get(self.estado, 0)
            nivel_nuevo  = SIM.ESTADO_JERARQUIA.get(nuevo_estado, 0)
            if nivel_nuevo >= nivel_actual:
                self.estado = nuevo_estado

        if self.esta_concluido and not self.fecha_conclusion:
            self.fecha_conclusion = timezone.now().date()

        super().save(*args, **kwargs)
        if recalcular and self.sim_id:
            self.sim.recalcular_estado_desde_pm_sim()


# ============================================================
# MODELO 4B: ABOG_SIM — Tabla puente N:M (ABOG ↔ SIM)
# ============================================================
class ABOG_SIM(models.Model):

    sim      = models.ForeignKey(SIM, on_delete=models.PROTECT,  verbose_name='Sumario')
    abogado  = models.ForeignKey(PM,  on_delete=models.RESTRICT, verbose_name='Abogado',
                                 related_name='asignaciones_abogado')
    agenda   = models.ForeignKey('AGENDA', null=True, blank=True, on_delete=models.SET_NULL,
                                 verbose_name='Agenda',
                                 help_text='Agenda en la que se agendó este sumario')
    es_responsable = models.BooleanField(
        default=False,
        verbose_name='Responsable de carpeta',
        help_text='El responsable custodia la carpeta física y puede entregarla'
    )

    class Meta:
        db_table            = 'abog_sim'
        verbose_name        = 'Abogado en Sumario'
        verbose_name_plural = 'Abogados en Sumario'
        unique_together     = ('sim', 'abogado')

    def __str__(self):
        marca = ' [RESP]' if self.es_responsable else ''
        return f"{self.abogado} → {self.sim.codigo}{marca}"


# ============================================================
# MODELO 4C: CustodiaSIM — Trazabilidad de quién tiene la carpeta física
# ============================================================
class CustodiaSIM(models.Model):

    TIPO_CHOICES = [
        ('ADMIN2_ARCHIVO',      'Archivo del Tribunal'),
        ('ABOG_ASESOR',         'Abogado Asesor'),
        ('ABOG_RR',             'Abogado (Reconsideración)'),
        ('ABOG_AUTOS',          'Abogado (Autos)'),
        ('VOCAL_SESION',        'Secretario de Actas'),
        ('ADMIN1_AGENDADOR',    'Agendador'),
        ('ADMIN3_NOTIFICADOR',  'Notificador'),
        ('TSP',                 'Tribunal Superior de Personal'),
        ('ARCHIVO',             'Archivo Permanente'),
    ]

    MOTIVO_CHOICES = [
        ('AGENDA',        'Para agenda del tribunal'),
        ('REVISION',      'Revisión del abogado'),
        ('NOTIFICACION',  'Para notificación'),
        ('APELACION_TSP', 'Elevado al TSP'),
        ('EJECUTORIA',          'Para ejecutoria/cumplimiento'),
        ('RESPUESTA_MEMORIAL',  'Respuesta a Memorial'),
        ('ARCHIVO',             'Archivado / Concluido'),
    ]

    DESTINO_FINAL_CHOICES = [
        ('SPRODA',      'SPRODA (Sección de Procesamiento de Datos)'),
        ('DGJURE',      'DGJURE (Dirección General Jurídica del Ejército)'),
        ('SDISCAPE',    'SDISCAPE (Sección de Disciplina y Capacitación)'),
        ('SCADE',       'SCADE (Sección de Cargos y Destinos)'),
        ('SASCENSO',    'SASCENSO (Sección Ascenso)'),
        ('OTRO',        'Otro destino'),
    ]

    ESTADO_CHOICES = [
        ('RECIBIDA_CONFORME',      'Recibida Conforme'),
        ('PENDIENTE_CONFIRMACION', 'Pendiente de Confirmación'),
    ]

    sim              = models.ForeignKey(SIM, on_delete=models.CASCADE,
                                         related_name='custodias', verbose_name='Sumario')
    tipo_custodio    = models.CharField(max_length=20, choices=TIPO_CHOICES, verbose_name='Tipo de Custodio')
    abogado          = models.ForeignKey(PM, on_delete=models.SET_NULL,
                                         null=True, blank=True, verbose_name='Abogado',
                                         related_name='custodias_como_abogado')
    nombre_abogado   = models.CharField(max_length=100, null=True, blank=True,
                                        verbose_name='Nombre Abogado (histórico)',
                                        help_text='Se completa automáticamente. Preserva el nombre si el abogado se elimina.')
    abogado_destino  = models.ForeignKey(PM, on_delete=models.SET_NULL,
                                         null=True, blank=True, verbose_name='Abogado Destino',
                                         related_name='custodias_como_destino')
    nombre_abogado_destino = models.CharField(max_length=100, null=True, blank=True,
                                              verbose_name='Nombre Abogado Destino (histórico)',
                                              help_text='Se completa automáticamente. Preserva el nombre si el abogado se elimina.')
    usuario          = models.ForeignKey('auth.User', on_delete=models.SET_NULL,
                                         null=True, blank=True, related_name='custodias_registradas',
                                         verbose_name='Usuario que registró')
    observacion      = models.TextField(null=True, blank=True, verbose_name='Observación')
    fecha_recepcion  = models.DateTimeField(auto_now_add=True, verbose_name='Fecha de Recepción')
    fecha_entrega    = models.DateTimeField(null=True, blank=True, verbose_name='Fecha de Entrega')
    motivo           = models.CharField(max_length=20, choices=MOTIVO_CHOICES,
                                        null=True, blank=True, verbose_name='Motivo')
    nro_oficio       = models.CharField(max_length=30, null=True, blank=True, verbose_name='Número de Oficio (TSP)')
    fecha_oficio     = models.DateField(null=True, blank=True, verbose_name='Fecha del Oficio (TSP)')
    nro_oficio_archivo   = models.CharField(max_length=30, null=True, blank=True, verbose_name='Número de Oficio (ARCHIVO/SPRODA)')
    fecha_oficio_archivo = models.DateField(null=True, blank=True, verbose_name='Fecha del Oficio (ARCHIVO/SPRODA)')
    destino_final    = models.CharField(max_length=30, null=True, blank=True, choices=DESTINO_FINAL_CHOICES,
                                        verbose_name='Destino Final de la Carpeta')
    archivo_oficio       = models.FileField(upload_to='oficios_custodia/%Y/', null=True, blank=True, verbose_name='PDF del Oficio')
    estado           = models.CharField(max_length=25, choices=ESTADO_CHOICES,
                                        default='RECIBIDA_CONFORME', verbose_name='Estado de la Custodia')

    class Meta:
        db_table            = 'custodia_sim'
        verbose_name        = 'Custodia SIM'
        verbose_name_plural = 'Custodias SIM'
        ordering            = ['-fecha_recepcion']

    def __str__(self):
        estado = "en poder" if not self.fecha_entrega else "entregada"
        return f"[{self.sim.codigo}] → {self.get_tipo_custodio_display()} ({estado})"

    def clean(self):
        from django.core.exceptions import ValidationError
        # abogado_destino requerido solo cuando Admin2 entrega A un abogado (ABOG_*)
        # No aplica cuando un abogado devuelve a Admin2 (ADMIN2_ARCHIVO sin destino)
        entrega_a_abogado = self.tipo_custodio and self.tipo_custodio.startswith('ABOG_')
        if self.estado == 'PENDIENTE_CONFIRMACION' and entrega_a_abogado and not self.abogado_destino:
            raise ValidationError({
                'abogado_destino': 'El abogado destino es obligatorio cuando se entrega a un abogado.'
            })

    def save(self, *args, **kwargs):
        self.clean()
        if self.abogado and not self.nombre_abogado:
            self.nombre_abogado = f"{self.abogado.grado} {self.abogado.paterno} {self.abogado.materno}".strip()
        if self.abogado_destino and not self.nombre_abogado_destino:
            self.nombre_abogado_destino = f"{self.abogado_destino.grado} {self.abogado_destino.paterno} {self.abogado_destino.materno}".strip()
        super().save(*args, **kwargs)

    @property
    def activa(self):
        return self.fecha_entrega is None


# ============================================================
# MODELO 3.5: AGENDA — Agendas de reuniones del tribunal
# ============================================================
class AGENDA(models.Model):

    TIPO_AGENDA_CHOICES = [
        ('ORDINARIA',      'Sesión Ordinaria'),
        ('EXTRAORDINARIA', 'Sesión Extraordinaria'),
        ('COMPLEMENTARIA', 'Sesión Complementaria'),
    ]

    ESTADO_CHOICES = [
        ('PROGRAMADA',   'Programada'),
        ('REALIZADA',    'Realizada'),
        ('SUSPENDIDA',   'Suspendida'),
        ('REPROGRAMADA', 'Reprogramada'),
    ]

    numero     = models.CharField(max_length=50, unique=True, verbose_name='Número de Agenda')
    fecha_prog = models.DateField(null=True, blank=True, verbose_name='Fecha Programada')
    fecha_real = models.DateField(null=True, blank=True, verbose_name='Fecha Realizada')
    tipo       = models.CharField(max_length=50, choices=TIPO_AGENDA_CHOICES,
                                  null=True, blank=True, verbose_name='Tipo de Agenda')
    estado     = models.CharField(max_length=20, choices=ESTADO_CHOICES,
                                  default='PROGRAMADA', verbose_name='Estado de la Agenda')

    class Meta:
        db_table            = 'agenda'
        verbose_name        = 'Agenda'
        verbose_name_plural = 'Agendas'
        ordering            = ['-fecha_prog']

    def __str__(self):
        return f"{self.numero} — {self.fecha_prog}"

    def save(self, *args, **kwargs):
        if self.numero:
            self.numero = self.numero.upper()
        super().save(*args, **kwargs)


# ============================================================
# MODELO 3.6: DICTAMEN — Dictamen de abogado en agenda
# ============================================================
class DICTAMEN(models.Model):

    numero     = models.CharField(max_length=20, null=True, blank=True, verbose_name='Número de Dictamen')
    conclusion = models.CharField(max_length=255, null=True, blank=True, verbose_name='Conclusión / Recomendación')
    agenda     = models.ForeignKey(AGENDA, on_delete=models.PROTECT, verbose_name='Agenda')
    sim        = models.ForeignKey(SIM, on_delete=models.PROTECT, verbose_name='Sumario')
    abogado    = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Abogado',
                   related_name='dictamenes_como_abogado')
    pm         = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Militar',
                   related_name='dictamenes_como_militar')
    secretario = models.ForeignKey(
        VOCAL_TPE, on_delete=models.SET_NULL, null=True, blank=True,
        verbose_name='Secretario de Actas que confirma',
        related_name='dictamenes_confirmados'
    )
    conclusion_secretario = models.TextField(null=True, blank=True, verbose_name='Conclusión confirmada/modificada por Secretario')
    estado     = models.CharField(
        max_length=20,
        choices=[
            ('PENDIENTE',  'Pendiente de confirmar'),
            ('CONFIRMADO', 'Confirmado sin cambios'),
            ('MODIFICADO', 'Modificado por secretario'),
        ],
        default='PENDIENTE',
        verbose_name='Estado de confirmación'
    )
    fecha_confirmacion = models.DateField(null=True, blank=True, verbose_name='Fecha de confirmación')
    resultado_tribunal = models.CharField(
        max_length=15,
        choices=[
            ('PROCEDENTE',   'Procedente'),
            ('IMPROCEDENTE', 'Improcedente'),
            ('MIXTO',        'Votos divididos'),
        ],
        null=True, blank=True,
        verbose_name='Resultado del tribunal'
    )

    class Meta:
        db_table            = 'dictamen'
        verbose_name        = 'Dictamen'
        verbose_name_plural = 'Dictámenes'
        ordering            = ['-id']

    def __str__(self):
        return f"Dictamen {self.numero or 'S/N'} — {self.sim.codigo}"

    def save(self, *args, **kwargs):
        self.numero    = self.numero.upper()    if self.numero    else self.numero
        self.conclusion = self.conclusion.upper() if self.conclusion else self.conclusion
        super().save(*args, **kwargs)


# ============================================================
# MODELO 4B: VotoVocal — Voto de cada vocal en un dictamen
# ============================================================
class VotoVocal(models.Model):

    VOTO_CHOICES = [
        ('APRUEBA',   'Aprueba / Procedente'),
        ('RECHAZA',   'Rechaza / Improcedente'),
        ('ABSTIENE',  'Se abstiene'),
        ('AUSENTE',   'Ausente en sesión'),
        ('EXCUSADO',  'Excusado del caso'),
    ]

    dictamen      = models.ForeignKey(DICTAMEN, on_delete=models.CASCADE, related_name='votos')
    vocal         = models.ForeignKey(VOCAL_TPE, on_delete=models.PROTECT, related_name='votos_emitidos')
    voto          = models.CharField(max_length=15, choices=VOTO_CHOICES)
    observacion   = models.TextField(null=True, blank=True)
    registrado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table            = 'voto_vocal'
        verbose_name        = 'Voto del Vocal'
        verbose_name_plural = 'Votos de Vocales'
        unique_together     = ('dictamen', 'vocal')
        ordering            = ['vocal__cargo', 'vocal__pm__paterno']

    def __str__(self):
        return f"{self.vocal} → {self.get_voto_display()} en Dictamen {self.dictamen.numero}"


# ============================================================
# MODELO 4C: AsistenciaVocal — Asistencia de vocales a sesiones
# ============================================================
class AsistenciaVocal(models.Model):

    ESTADO_CHOICES = [
        ('PRESENTE', 'Presente'),
        ('AUSENTE',  'Ausente'),
        ('EXCUSADO', 'Excusado'),
    ]

    agenda        = models.ForeignKey(AGENDA, on_delete=models.CASCADE, related_name='asistencias')
    vocal         = models.ForeignKey(VOCAL_TPE, on_delete=models.PROTECT, related_name='asistencias')
    estado        = models.CharField(max_length=10, choices=ESTADO_CHOICES, default='PRESENTE')
    justificacion = models.TextField(null=True, blank=True)

    class Meta:
        db_table            = 'asistencia_vocal'
        verbose_name        = 'Asistencia a Sesión'
        verbose_name_plural = 'Asistencias a Sesiones'
        unique_together     = ('agenda', 'vocal')
        ordering            = ['vocal__cargo', 'vocal__pm__paterno']

    def __str__(self):
        return f"{self.vocal} en {self.agenda.numero}: {self.get_estado_display()}"


# ============================================================
# MODELO 5: AUTOTPE — Autos del Tribunal de Personal del Ejército
# ============================================================
class AUTOTPE(models.Model):

    TIPO_CHOICES = [
        ('SOBRESEIDO',                 'SOBRESEÍDO'),
        ('NULIDAD_OBRADOS',            'NULIDAD DE OBRADOS'),
        ('SANCION_ARRESTO',            'SANCIÓN ARRESTO'),
        ('SANCION_LETRA_B',            'SANCIÓN LETRA B'),
        ('SANCION_RETIRO_OBLIGATORIO', 'SANCIÓN RETIRO OBLIGATORIO'),
        ('AUTO_CUMPLIMIENTO',          'AUTO DE CUMPLIMIENTO'),
        ('AUTO_EJECUTORIA',            'AUTO DE EJECUTORIA'),
        ('AUTO_EXCUSA',                'AUTO DE EXCUSA'),
        ('AUTO_RECUSA',                'AUTO DE RECUSA'),
        ('AUTO_ACLARATORIO',           'AUTO ACLARATORIO'),
        ('AUTO_RECHAZO_RECURSO',       'AUTO DE RECHAZO DE RECURSO'),
        ('AUTO_FACULTAD',              'AUTO DE FACULTAD'),
        ('AUTO_RESPUESTA',             'AUTO DE RESPUESTA'),
    ]

    sim                  = models.ForeignKey(SIM, on_delete=models.PROTECT, verbose_name='Sumario')
    abogado              = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Abogado',
                              related_name='autos_como_abogado')
    agenda               = models.ForeignKey(AGENDA, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Agenda')
    vocal_excusado       = models.ForeignKey('VOCAL_TPE', on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Vocal Excusado')
    pm                   = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Militar')
    resolucion           = models.ForeignKey('Resolucion', on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Resolución origen')
    apelacion_tsp        = models.ForeignKey('ApelacionTSP', on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Apelación TSP origen')
    documento_recurrente = models.ForeignKey('DocumentoRecurrente', on_delete=models.SET_NULL, null=True, blank=True,
                              verbose_name='Documento del Recurrente al que responde',
                              related_name='autos_respuesta')

    numero         = models.CharField(null=True, blank=True, max_length=15, db_index=True, verbose_name='Número de Auto')
    fecha          = models.DateField(null=True, blank=True, verbose_name='Fecha del Auto')
    texto          = models.TextField(null=True, blank=True, verbose_name='Resolución')
    tipo           = models.CharField(null=True, blank=True, max_length=100, choices=TIPO_CHOICES, verbose_name='Tipo de Auto')

    history = HistoricalRecords()  # Auditoría: registra cambios en Autos TPE

    class Meta:
        db_table            = 'autotpe'
        verbose_name        = 'Auto TPE'
        verbose_name_plural = 'Autos TPE'
        ordering            = ['-fecha']

    def __str__(self):
        return f"{self.numero} — {self.get_tipo_display()}"

    def save(self, *args, **kwargs):
        self.numero = self.numero.upper() if self.numero else self.numero
        self.texto  = self.texto.upper()  if self.texto  else self.texto
        super().save(*args, **kwargs)


# ============================================================
# MODELO 5b: Memorandum — Memorándum de ejecutoria o resolución
# ============================================================
class Memorandum(models.Model):

    resolucion    = models.ForeignKey('Resolucion', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='memorandums', verbose_name='Resolución vinculada')
    autotpe       = models.ForeignKey(AUTOTPE, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='memorandums', verbose_name='Auto TPE vinculado')
    numero        = models.CharField(max_length=60, verbose_name='N° Memorándum')
    fecha         = models.DateField(verbose_name='Fecha Memorándum')
    fecha_entrega = models.DateField(null=True, blank=True, verbose_name='Fecha Entrega Memorándum')

    class Meta:
        db_table            = 'memorandum'
        verbose_name        = 'Memorándum'
        verbose_name_plural = 'Memorándums'

    def __str__(self):
        if self.autotpe:
            return f"Memo {self.numero} — Auto {self.autotpe.numero}"
        elif self.resolucion:
            return f"Memo {self.numero} — RES {self.resolucion.numero}"
        else:
            return f"Memo {self.numero}"

    def clean(self):
        from django.core.exceptions import ValidationError
        vinculados = sum([
            bool(self.resolucion_id),
            bool(self.autotpe_id),
        ])
        if vinculados != 1:
            raise ValidationError(
                f'Memorandum debe estar vinculado a exactamente un documento '
                f'(resolucion o autotpe). Actualmente: {vinculados}.'
            )

    def save(self, *args, **kwargs):
        self.clean()
        self.numero = self.numero.upper() if self.numero else self.numero
        super().save(*args, **kwargs)


# ============================================================
# MODELO 10: ActuadoTSP — Documentos emitidos por el TSP
# (reemplaza AUTOTSP — incluye RAEE, NULIDAD y AUTO TSP)
# ============================================================
class ActuadoTSP(models.Model):

    INSTANCIA_CHOICES = [
        ('RAP',      'RECURSO DE APELACIÓN'),
        ('RAEE',     'RECURSO DE ACLARACIÓN, EXPLICACIÓN Y ENMIENDA'),
        ('NULIDAD',  'RECURSO DE NULIDAD'),
        ('AUTO_TSP', 'AUTO DEL TSP'),
    ]

    TIPO_CHOICES = [
        ('CONFIRMAR',         'CONFIRMAR'),
        ('REVOCAR',           'REVOCAR'),
        ('MODIFICAR',         'MODIFICAR'),
        ('SOBRESEIDO',        'SOBRESEÍDO'),
        ('NULIDAD_OBRADOS',   'NULIDAD DE OBRADOS'),
        ('CONFIRMA_SANCION',  'CONFIRMA SANCIÓN'),
        ('REDUCE_SANCION',    'REDUCE SANCIÓN'),
        ('REVOCA_SANCION',    'REVOCA SANCIÓN'),
        ('AUTO_CUMPLIMIENTO', 'AUTO DE CUMPLIMIENTO'),
        ('AUTO_EJECUTORIA',   'AUTO DE EJECUTORIA'),
        ('AUTO_EXCUSA',       'AUTO DE EXCUSA'),
        ('OTRO',              'OTRO'),
    ]

    apelacion_tsp            = models.ForeignKey('ApelacionTSP', on_delete=models.PROTECT,
                                   null=True, blank=True,
                                   verbose_name='Recurso de Apelación de origen',
                                   related_name='actuados')
    sim                      = models.ForeignKey(SIM, on_delete=models.PROTECT, verbose_name='Sumario')
    instancia                = models.CharField(max_length=30, choices=INSTANCIA_CHOICES,
                                   verbose_name='Tipo de Actuado TSP')
    numero                   = models.CharField(max_length=15, null=True, blank=True,
                                   db_index=True, verbose_name='Número del Actuado TSP')
    fecha                    = models.DateField(null=True, blank=True, verbose_name='Fecha')
    texto                    = models.TextField(null=True, blank=True, verbose_name='Parte Resolutiva')
    tipo                     = models.CharField(max_length=50, choices=TIPO_CHOICES,
                                   null=True, blank=True, verbose_name='Tipo de Resolución TSP')
    es_pronunciamiento_final = models.BooleanField(default=False,
                                   verbose_name='¿Es el pronunciamiento final del TSP?',
                                   help_text='Al activar, el sistema registrará que el TSP devolvió '
                                             'el caso al TPE para cumplimiento.')

    history = HistoricalRecords()

    class Meta:
        db_table            = 'actuado_tsp'
        verbose_name        = 'Actuado del TSP'
        verbose_name_plural = 'Actuados del TSP'
        ordering            = ['-fecha']

    def __str__(self):
        return f"{self.numero or 'S/N'} — {self.get_instancia_display()} ({self.sim.codigo})"

    def save(self, *args, **kwargs):
        self.numero = self.numero.upper() if self.numero else self.numero
        self.texto  = self.texto.upper()  if self.texto  else self.texto
        super().save(*args, **kwargs)


# ============================================================
# MODELO 10b: DocumentoRecurrente — Incidente / Recurso Fuera de Plazo / Amparo Constitucional
# Documentos que presenta el militar (recurrente) y deben responderse con Auto de Respuesta
# Flujo paralelo: NO modifica sim.estado ni sim.fase
# ============================================================
class DocumentoRecurrente(models.Model):

    TIPO_CHOICES = [
        ('INCIDENTE',             'INCIDENTE'),
        ('RECURSO_FUERA_PLAZO',   'RECURSO FUERA DE PLAZO'),
        ('AMPARO_CONSTITUCIONAL', 'AMPARO CONSTITUCIONAL'),
    ]

    sim             = models.ForeignKey(SIM, on_delete=models.PROTECT,
                          related_name='documentos_recurrente', verbose_name='Sumario')
    pm              = models.ForeignKey(PM, on_delete=models.PROTECT,
                          related_name='documentos_recurrente_como_recurrente',
                          verbose_name='Recurrente')
    abogado         = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True,
                          related_name='documentos_recurrente_asignados',
                          verbose_name='Abogado asignado')

    tipo            = models.CharField(max_length=30, choices=TIPO_CHOICES, db_index=True,
                          verbose_name='Tipo de Documento')
    ntd             = models.CharField(max_length=30, db_index=True, verbose_name='N° NTD')
    fecha_ingreso   = models.DateField(verbose_name='Fecha de Ingreso al TPE')
    objeto          = models.TextField(verbose_name='Objeto del Documento')
    plazo_respuesta = models.DateField(null=True, blank=True,
                          verbose_name='Plazo de Respuesta (si aplica)')

    history = HistoricalRecords()

    class Meta:
        db_table            = 'documento_recurrente'
        verbose_name        = 'Documento del Recurrente'
        verbose_name_plural = 'Documentos del Recurrente'
        ordering            = ['-fecha_ingreso']
        indexes = [
            models.Index(fields=['sim']),
            models.Index(fields=['pm']),
            models.Index(fields=['tipo']),
        ]

    def __str__(self):
        return f"{self.get_tipo_display()} NTD {self.ntd} — {self.sim.codigo}"

    def save(self, *args, **kwargs):
        self.ntd    = self.ntd.upper()    if self.ntd    else self.ntd
        self.objeto = self.objeto.upper() if self.objeto else self.objeto
        super().save(*args, **kwargs)


# ============================================================
# MODELO 11: DocumentoAdjunto — PDFs escaneados
# ============================================================
class DocumentoAdjunto(models.Model):

    TIPO_CHOICES = [
        ('resolucion',   'Resolución'),
        ('auto',         'Auto'),
        ('recurso',      'Recurso'),
        ('sim',          'Sumario SIM'),
        ('notificacion', 'Notificación'),
        ('otro',         'Otro'),
    ]

    sim           = models.ForeignKey('SIM',          null=True, blank=True, on_delete=models.PROTECT, related_name='documentos', verbose_name='Sumario SIM')
    resolucion    = models.ForeignKey('Resolucion',   null=True, blank=True, on_delete=models.PROTECT, related_name='documentos', verbose_name='Resolución')
    autotpe       = models.ForeignKey('AUTOTPE',      null=True, blank=True, on_delete=models.PROTECT, related_name='documentos', verbose_name='Auto TPE')
    apelacion_tsp = models.ForeignKey('ApelacionTSP', null=True, blank=True, on_delete=models.PROTECT, related_name='documentos', verbose_name='Apelación TSP (RAP)')
    actuado_tsp   = models.ForeignKey('ActuadoTSP',   null=True, blank=True, on_delete=models.PROTECT, related_name='documentos', verbose_name='Actuado TSP')

    tipo           = models.CharField(max_length=50, choices=TIPO_CHOICES, verbose_name='Tipo de documento')
    archivo        = models.FileField(upload_to='documentos/%Y/', verbose_name='Archivo PDF')
    nombre         = models.CharField(max_length=100, verbose_name='Nombre descriptivo')
    fecha_registro = models.DateTimeField(auto_now_add=True, verbose_name='Fecha de registro')

    # Cadena de custodia digital: permite probar que el PDF no fue alterado tras
    # subirse. SHA-256 se calcula automaticamente en save() la primera vez.
    sha256       = models.CharField(max_length=64, db_index=True, blank=True, default='',
                                    verbose_name='SHA-256 del archivo')
    tamano_bytes = models.BigIntegerField(null=True, blank=True, editable=False,
                                          verbose_name='Tamano en bytes')
    subido_por   = models.ForeignKey('auth.User', null=True, blank=True,
                                     on_delete=models.PROTECT,
                                     related_name='documentos_subidos',
                                     verbose_name='Subido por')
    ip_origen    = models.GenericIPAddressField(null=True, blank=True,
                                                verbose_name='IP de origen')

    class Meta:
        db_table            = 'documentos_adjuntos'
        verbose_name        = 'Documento Adjunto'
        verbose_name_plural = 'Documentos Adjuntos'

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        """Calcula SHA-256 y tamano la primera vez que se guarda el archivo.

        Si el archivo se reemplaza con otra instancia, recalcula. Si solo se
        editan campos de metadata, no recalcula (evita re-leer el blob).
        """
        recalcular = False
        if self.archivo and not self.sha256:
            recalcular = True
        elif self.pk:
            try:
                anterior = DocumentoAdjunto.objects.get(pk=self.pk)
                if anterior.archivo != self.archivo:
                    recalcular = True
            except DocumentoAdjunto.DoesNotExist:
                recalcular = bool(self.archivo)

        if recalcular and self.archivo:
            import hashlib
            sha = hashlib.sha256()
            tam = 0
            self.archivo.open('rb')
            try:
                for chunk in self.archivo.chunks():
                    sha.update(chunk)
                    tam += len(chunk)
            finally:
                self.archivo.close()
            self.sha256 = sha.hexdigest()
            self.tamano_bytes = tam

        super().save(*args, **kwargs)

    @property
    def sha256_corto(self):
        """Primeros 12 chars del hash, para mostrar en UI sin saturar."""
        return self.sha256[:12] if self.sha256 else ''


# ============================================================
# MODELO 11b: Resolucion — Tabla unificada RES + RR
# ============================================================
class Resolucion(models.Model):

    INSTANCIA_CHOICES = [
        ('PRIMERA',         'PRIMERA RESOLUCIÓN'),
        ('RECONSIDERACION', 'RECURSO DE RECONSIDERACIÓN'),
    ]

    TIPO_CHOICES = [
        ('ARCHIVO_OBRADOS',                'ARCHIVO DE OBRADOS'),
        ('ADMINISTRATIVO',                 'ADMINISTRATIVO'),
        ('SANCIONES_DISCIPLINARIAS',       'SANCIONES DISCIPLINARIAS'),
        ('NO_HA_LUGAR_SANCION_DISCIPLINARIA', 'NO HA LUGAR A LA SANCIÓN DISCIPLINARIA'),
        ('SOLICITUD_DE_RETIRO_VOLUNTARIO', 'SOLICITUD DE RETIRO VOLUNTARIO'),
        ('SANCION_ARRESTO',                'SANCIÓN ARRESTO (EJECUTIVA)'),
        ('SANCION_LETRA_B',                'SANCIÓN LETRA B'),
        ('PERDIDA_DE_ANTIGUEDAD',          'PÉRDIDA DE ANTIGÜEDAD'),
        ('SANCION_RETIRO_OBLIGATORIO',     'SANCIÓN RETIRO OBLIGATORIO'),
        ('SANCION_BAJA',                   'SANCIÓN BAJA'),
        ('SOLICITUD_LETRA_D',              'SOLICITUD LETRA D (PERMISO MÉDICO)'),
        ('SOLICITUD_LICENCIA_MAXIMA',      'SOLICITUD LICENCIA MÁXIMA'),
        ('SOLICITUD_ASCENSO',              'SOLICITUD DE ASCENSO'),
        ('SOLICITUD_ASCENSO_POSTUMO',      'SOLICITUD DE ASCENSO PÓSTUMO'),
        ('SOLICITUD_DE_EXIMIR_REQUISITO_DE_ASCENSO', 'SOLICITUD DE EXIMIR REQUISITO DE ASCENSO'),
        ('SOLICITUD_RESTITUCION_ANTIGUEDAD','SOLICITUD DE RESTITUCIÓN DE ANTIGÜEDAD'),
        ('SOLICITUD_RESTITUCION_DE_DERECHOS_PROFESIONALES', 'SOLICITUD DE RESTITUCIÓN DE DERECHOS PROFESIONALES'),
        ('SOLICITUD_ART_114_(Invalidez Instructor)',   'SOLICITUD ARTÍCULO 114 (INVALIDEZ INSTRUCTOR)'),
        ('SOLICITUD_ART_117_(Fallecimiento)',  'SOLICITUD ARTÍCULO 117 (FALLECIMIENTO)'),
        ('SOLICITUD_ART_118_(Invalidez Sldo)', 'SOLICITUD ARTÍCULO 118 (INVALIDEZ SLDO)'),
        ('OTRO', 'OTRO'),
        ('PROCEDENCIA',   'PROCEDENCIA A SU RECURSO DE RECONSIDERACIÓN'),
        ('PROCEDENCIA_EN_PARTE', 'PROCEDENCIA EN PARTE'),
        ('IMPROCEDENCIA', 'IMPROCEDENCIA A SU RECURSO DE RECONSIDERACIÓN'),
        ('POSESION',      'POSESIÓN DEL TPE'),
        ('CIERRE',        'CIERRE DEL TPE'),
    ]

    instancia          = models.CharField(max_length=20, choices=INSTANCIA_CHOICES, default='PRIMERA', verbose_name='Instancia')
    sim                = models.ForeignKey(SIM, on_delete=models.PROTECT, verbose_name='Sumario')
    abogado            = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Abogado',
                             related_name='resoluciones_como_abogado')
    agenda             = models.ForeignKey(AGENDA, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Agenda')
    pm                 = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Militar',
                             related_name='resoluciones_como_militar')
    dictamen           = models.ForeignKey('DICTAMEN', on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Dictamen origen (solo PRIMERA)')
    resolucion_origen  = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='recursos_reconsideracion',
        verbose_name='Resolución impugnada (solo RECONSIDERACION)')

    numero             = models.CharField(max_length=15, db_index=True, null=True, blank=True, verbose_name='Número de Resolución')
    fecha              = models.DateField(null=True, blank=True, verbose_name='Fecha')
    texto              = models.TextField(null=True, blank=True, verbose_name='Resolución')
    tipo               = models.CharField(max_length=100, choices=TIPO_CHOICES, null=True, blank=True, verbose_name='Tipo')
    fecha_presentacion = models.DateField(null=True, blank=True, verbose_name='Fecha Presentación (RECONSIDERACION)')
    fecha_limite       = models.DateField(null=True, blank=True, verbose_name='Fecha Límite 15 días (RECONSIDERACION)')

    history = HistoricalRecords()  # Auditoría: registra cambios en Resoluciones

    class Meta:
        db_table            = 'resolucion'
        verbose_name        = 'Resolución'
        verbose_name_plural = 'Resoluciones'
        ordering            = ['-fecha']
        unique_together     = [('numero', 'instancia','pm')]
        indexes = [
            models.Index(fields=['instancia']),
            models.Index(fields=['sim', 'instancia']),
            models.Index(fields=['fecha']),
            models.Index(fields=['abogado']),
        ]

    def __str__(self):
        return f"{self.numero} — {self.get_instancia_display()}"

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.instancia == 'RECONSIDERACION' and self.resolucion_origen:
            if self.resolucion_origen.instancia != 'PRIMERA':
                raise ValidationError({
                    'resolucion_origen': 'Un Recurso de Reconsideración solo puede apuntar a una Resolución PRIMERA.'
                })

        if self.instancia == 'PRIMERA' and self.resolucion_origen:
            raise ValidationError({
                'resolucion_origen': 'Una Resolución PRIMERA no puede tener resolución de origen.'
            })

    def save(self, *args, **kwargs):
        self.clean()
        if self.instancia == 'RECONSIDERACION' and self.fecha_presentacion and not self.fecha_limite:
            self.fecha_limite = add_business_days(self.fecha_presentacion, 15)
        self.numero = self.numero.upper() if self.numero else self.numero
        self.texto  = self.texto.upper()  if self.texto  else self.texto
        super().save(*args, **kwargs)

    def get_alerta_plazo(self):
        if self.instancia != 'RECONSIDERACION' or not self.fecha_limite:
            return 'secondary'
        hoy = timezone.now().date()
        diff = (self.fecha_limite - hoy).days
        if diff < 0:    return 'danger'
        elif diff <= 5: return 'warning'
        return 'success'


def next_resolucion_num(year=None):
    """Genera el siguiente número 'NN/AA' de Resolucion de forma thread-safe.

    Maneja números malformados silenciosamente (ej: números sin formato 'NN/AA').
    """
    from django.db import transaction
    if year is None:
        year = timezone.now().year
    year_suffix = str(year)[-2:]
    with transaction.atomic():
        qs = (Resolucion.objects
              .select_for_update()
              .filter(numero__endswith=f'/{year_suffix}'))
        max_n = 0
        for r in qs:
            if not r.numero:
                continue
            try:
                partes = r.numero.split('/')
                if len(partes) >= 2:
                    n = int(partes[0].strip())
                    if n > max_n:
                        max_n = n
            except (ValueError, IndexError, AttributeError):
                pass
        return f'{max_n + 1:02d}/{year_suffix}'


# ============================================================
# MODELO 11c: ApelacionTSP — Recurso de Apelación presentado al TSP
# (reemplaza RecursoTSP — solo el documento RAP del TPE)
# ============================================================
class ApelacionTSP(models.Model):

    sim                = models.ForeignKey(SIM, on_delete=models.PROTECT, verbose_name='Sumario')
    abogado            = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True,
                             verbose_name='Abogado',
                             related_name='apelaciones_tsp_como_abogado')
    pm                 = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True,
                             verbose_name='Recurrente',
                             related_name='apelaciones_tsp_como_recurrente')
    resolucion         = models.ForeignKey(Resolucion, on_delete=models.SET_NULL, null=True, blank=True,
                             verbose_name='Resolución impugnada')

    numero             = models.CharField(max_length=35, null=True, blank=True,
                             db_index=True, verbose_name='Número del RAP')
    fecha_presentacion = models.DateField(null=True, blank=True, verbose_name='Fecha de Presentación')

    # Datos de elevación física al TSP
    numero_oficio      = models.CharField(max_length=60, null=True, blank=True, verbose_name='N° Oficio Elevación')
    fecha_oficio       = models.DateField(null=True, blank=True, verbose_name='Fecha del Oficio')
    fecha_limite       = models.DateField(null=True, blank=True, verbose_name='Fecha Límite 3 días hábiles')

    history = HistoricalRecords()

    class Meta:
        db_table            = 'apelacion_tsp'
        verbose_name        = 'Apelación al TSP (RAP)'
        verbose_name_plural = 'Apelaciones al TSP (RAP)'
        ordering            = ['-fecha_presentacion']
        indexes = [
            models.Index(fields=['sim']),
            models.Index(fields=['pm']),
            models.Index(fields=['fecha_presentacion']),
        ]

    def __str__(self):
        return f"{self.numero or 'Sin número'} — RAP ({self.sim.codigo})"

    def save(self, *args, **kwargs):
        if self.fecha_oficio and not self.fecha_limite:
            self.fecha_limite = add_business_days(self.fecha_oficio, 3)
        self.numero_oficio = self.numero_oficio.upper() if self.numero_oficio else self.numero_oficio
        self.numero        = self.numero.upper()        if self.numero        else self.numero
        super().save(*args, **kwargs)

    def get_alerta_plazo(self):
        if not self.fecha_limite:
            return 'secondary'
        hoy = timezone.now().date()
        diff = (self.fecha_limite - hoy).days
        if diff < 0:    return 'danger'
        elif diff <= 2: return 'warning'
        return 'success'


def next_apelacion_tsp_num(year=None):
    """Genera el siguiente número 'NN/AA' de ApelacionTSP de forma thread-safe."""
    from django.db import transaction
    if year is None:
        year = timezone.now().year
    year_suffix = str(year)[-2:]
    with transaction.atomic():
        qs = (ApelacionTSP.objects
              .select_for_update()
              .filter(numero__endswith=f'/{year_suffix}'))
        max_n = 0
        for r in qs:
            if not r.numero:
                continue
            try:
                partes = r.numero.split('/')
                if len(partes) >= 2:
                    n = int(partes[0].strip())
                    if n > max_n:
                        max_n = n
            except (ValueError, IndexError, AttributeError):
                pass
        return f'{max_n + 1:02d}/{year_suffix}'


# ============================================================
# MODELO 11d: Notificacion — Datos de notificación de cualquier documento
# ============================================================
class Notificacion(models.Model):

    NOTIF_CHOICES = [
        ('FIRMA',   'FIRMA'),
        ('EDICTO',  'EDICTO'),
        ('CEDULON', 'CEDULÓN'),
    ]

    tipo         = models.CharField(max_length=10, choices=NOTIF_CHOICES, verbose_name='Tipo de Notificación')
    notificado_a = models.CharField(max_length=100, blank=True, verbose_name='Notificado a / Periódico / Dirección')
    fecha        = models.DateField(null=True, blank=True, verbose_name='Fecha de Notificación')
    hora         = models.TimeField(null=True, blank=True, verbose_name='Hora de Notificación')

    # Exactamente uno de estos debe ser no-nulo
    resolucion    = models.OneToOneField('Resolucion',   null=True, blank=True, on_delete=models.PROTECT,
                                         related_name='notificacion', verbose_name='Resolución')
    autotpe       = models.OneToOneField('AUTOTPE',      null=True, blank=True, on_delete=models.PROTECT,
                                         related_name='notificacion', verbose_name='Auto TPE')
    apelacion_tsp = models.OneToOneField('ApelacionTSP', null=True, blank=True, on_delete=models.PROTECT,
                                         related_name='notificacion', verbose_name='Apelación TSP (RAP)')
    actuado_tsp   = models.OneToOneField('ActuadoTSP',   null=True, blank=True, on_delete=models.PROTECT,
                                         related_name='notificacion', verbose_name='Actuado TSP')

    class Meta:
        db_table            = 'notificacion'
        verbose_name        = 'Notificación'
        verbose_name_plural = 'Notificaciones'
        ordering            = ['-fecha']

    def __str__(self):
        doc = (self.resolucion or self.autotpe or self.apelacion_tsp or self.actuado_tsp)
        return f"Notif {self.fecha} — {doc}"

    def save(self, *args, **kwargs):
        self.notificado_a = self.notificado_a.upper() if self.notificado_a else self.notificado_a
        vinculados = sum([
            bool(self.resolucion_id),
            bool(self.autotpe_id),
            bool(self.apelacion_tsp_id),
            bool(self.actuado_tsp_id),
        ])
        if vinculados != 1:
            from django.core.exceptions import ValidationError
            raise ValidationError(
                f'Notificacion debe estar vinculada a exactamente un documento '
                f'(resolucion, autotpe, apelacion_tsp o actuado_tsp). Actualmente: {vinculados}.'
            )
        super().save(*args, **kwargs)


# ============================================================
# MODELO: AccesoLog — Bitacora append-only de accesos sensibles
# ============================================================
class AccesoLog(models.Model):
    """Registro inmutable de accesos a vistas/exportaciones sensibles.

    Complementa `simple_history` (que registra CAMBIOS) con un registro de
    LECTURAS: quien consulto un sumario, descargo un PDF, exporto datos, etc.

    Las entradas se insertan, nunca se modifican ni borran. Solo el rol
    AUDITOR (o superuser) puede leer la tabla via panel admin.
    """

    ACCION_CHOICES = [
        ('VIEW_SIM',          'Consulta detalle SIM'),
        ('VIEW_PM',           'Consulta personal militar'),
        ('VIEW_HISTORIAL',    'Consulta historial personal'),
        ('EXPORT_PDF',        'Exportacion PDF'),
        ('EXPORT_EXCEL',      'Exportacion Excel'),
        ('EXPORT_BATCH',      'Exportacion por lotes'),
        ('DOWNLOAD_MEDIA',    'Descarga archivo media'),
        ('SEARCH',            'Busqueda'),
        ('LOGIN_OK',          'Login exitoso'),
        ('LOGIN_FAIL',        'Login fallido'),
        ('PASSWORD_CHANGE',   'Cambio de contrasena'),
        ('USER_CREATE',       'Creacion de usuario'),
        ('USER_ROLE_CHANGE',  'Cambio de rol'),
        ('PERMISSION_DENIED', 'Acceso denegado por rol'),
    ]

    usuario     = models.ForeignKey('auth.User', null=True, blank=True,
                                    on_delete=models.PROTECT,
                                    related_name='accesos_log',
                                    verbose_name='Usuario')
    accion      = models.CharField(max_length=30, choices=ACCION_CHOICES, db_index=True,
                                   verbose_name='Accion')
    objeto_tipo = models.CharField(max_length=30, blank=True, default='', db_index=True,
                                   verbose_name='Tipo de objeto')
    objeto_id   = models.IntegerField(null=True, blank=True, db_index=True,
                                      verbose_name='ID del objeto')
    detalle     = models.CharField(max_length=200, blank=True, default='',
                                   verbose_name='Detalle')
    ip          = models.GenericIPAddressField(null=True, blank=True, verbose_name='IP')
    user_agent  = models.CharField(max_length=200, blank=True, default='',
                                   verbose_name='User-Agent')
    fecha       = models.DateTimeField(auto_now_add=True, db_index=True,
                                       verbose_name='Fecha y hora')

    class Meta:
        db_table            = 'acceso_log'
        verbose_name        = 'Acceso (bitacora)'
        verbose_name_plural = 'Bitacora de accesos'
        ordering            = ['-fecha']
        indexes = [
            models.Index(fields=['usuario', '-fecha']),
            models.Index(fields=['accion', '-fecha']),
            models.Index(fields=['objeto_tipo', 'objeto_id']),
        ]

    def __str__(self):
        u = self.usuario.username if self.usuario else 'anon'
        return f'{self.fecha:%Y-%m-%d %H:%M} {u} {self.accion} {self.objeto_tipo}:{self.objeto_id or "-"}'


# ============================================================
# MODELO 12: PerfilUsuario — Sistema de roles
# ============================================================
class PerfilUsuario(models.Model):

    ROL_CHOICES = [
        ('MASTER',             'Master (Control Total)'),
        ('ADMINISTRADOR',      'Administrador de Sistemas'),
        ('AYUDANTE',           'Ayudante (Registro Histórico)'),
        ('ADMIN1_AGENDADOR',   'Administrativo 1 (Agendador)'),
        ('ADMIN2_ARCHIVO',     'Administrativo 2 (Archivo SIM)'),
        ('ADMIN3_NOTIFICADOR', 'Administrativo 3 (Notificador)'),
        ('ABOG1_ASESOR',       'Abogado 1 (Asesor/1ra Resolución)'),
        ('ABOG2_AUTOS',        'Abogado 2 (Autos de Ejecución)'),
        ('ABOG3_BUSCADOR',     'Abogado 3 (Búsqueda de Antecedentes)'),
        ('SECRETARIO_ACTAS',   'Secretario de Actas'),
        ('ASESOR_JEFE',        'Asesor Jefe (Supervisor de Procesos)'),
        ('ASESOR_JURIDICO',    'Asesor Jurídico del DPTO-I'),
        ('BUSCADOR',           'Buscador (General)'),
    ]

    # Todos los roles requieren vinculación a PM (fuente única de identidad)
    ROLES_CON_PM = {
        'MASTER', 'ADMINISTRADOR', 'AYUDANTE',
        'ADMIN1_AGENDADOR', 'ADMIN2_ARCHIVO', 'ADMIN3_NOTIFICADOR',
        'ABOG1_ASESOR', 'ABOG2_AUTOS', 'ABOG3_BUSCADOR',
        'ASESOR_JEFE', 'ASESOR_JURIDICO', 'BUSCADOR',
    }

    user   = models.OneToOneField('auth.User', on_delete=models.CASCADE, verbose_name='Usuario del sistema')
    rol    = models.CharField(max_length=20, choices=ROL_CHOICES, verbose_name='Rol/Perfil')
    vocal  = models.ForeignKey(VOCAL_TPE, on_delete=models.SET_NULL, null=True, blank=True,
                               verbose_name='Vinculado a Vocal TPE')
    pm     = models.ForeignKey(PM, on_delete=models.SET_NULL, null=True, blank=True,
                               verbose_name='Vinculado a Personal Militar')
    activo = models.BooleanField(default=True, verbose_name='Usuario activo')

    class Meta:
        db_table            = 'perfil_usuario'
        verbose_name        = 'Perfil de Usuario'
        verbose_name_plural = 'Perfiles de Usuario'

    def __str__(self):
        if self.pm:
            return f"{self.pm.grado} {self.pm.paterno} [{self.get_rol_display()}]"
        if self.vocal:
            return f"{self.vocal.pm.paterno} [{self.get_rol_display()}]"
        return f"{self.user.username} ({self.get_rol_display()})"

    @property
    def grado(self):
        if self.pm:
            return self.pm.grado
        if self.vocal:
            return self.vocal.pm.grado
        return ''

    @property
    def nombre_completo(self):
        if self.pm:
            return f"{self.pm.grado} {self.pm.nombre} {self.pm.paterno}".strip()
        if self.vocal:
            return str(self.vocal.pm)
        return self.user.get_full_name() or self.user.username
