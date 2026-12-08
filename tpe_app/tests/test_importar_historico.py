"""Tests para la vista y formularios de ayudante_importar_historico."""
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from tpe_app.models import AUTOTPE, Memorandum, PM, PM_SIM, PerfilUsuario, Resolucion, SIM


class AyudanteImportarHistoricoTests(TestCase):
    def setUp(self):
        self.pm_ayudante = PM.objects.create(
            nombre='CARLOS', paterno='MENDOZA', materno='LOPEZ', grado='CAP.'
        )
        self.user = User.objects.create_user(username='ayudante_test', password='Password123!')
        PerfilUsuario.objects.create(
            user=self.user, rol='AYUDANTE', pm=self.pm_ayudante, activo=True
        )
        self.client.force_login(self.user)

        self.pm1 = PM.objects.create(
            nombre='JUAN', paterno='PEREZ', materno='GOMEZ', grado='MY.'
        )
        self.pm2 = PM.objects.create(
            nombre='MARIA', paterno='QUISPE', materno='MAMANI', grado='TTE.'
        )
        self.sim = SIM.objects.create(
            codigo='DJE-100/24',
            tipo='DISCIPLINARIO',
            fecha_ingreso=date(2024, 5, 10),
            estado='PROCESO_EN_EL_TPE',
            fase='EN_DICTAMEN_1RA',
        )
        self.pm_sim1 = PM_SIM.objects.create(
            sim=self.sim, pm=self.pm1, estado='PROCESO_EN_EL_TPE', fase='EN_DICTAMEN_1RA'
        )
        self.pm_sim2 = PM_SIM.objects.create(
            sim=self.sim, pm=self.pm2, estado='PROCESO_EN_EL_TPE', fase='EN_DICTAMEN_1RA'
        )
        self.url = reverse('ayudante_importar_historico')

    def test_busqueda_por_paterno_materno_nombre_y_codigo(self):
        resp = self.client.get(self.url, {'paterno': 'PEREZ', 'materno': 'GOMEZ', 'nombre': 'JUAN', 'codigo': 'DJE-100'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['pm_sim'], self.pm_sim1)

    def test_busqueda_por_codigo_lista_multiples_militares(self):
        resp = self.client.get(self.url, {'codigo': 'DJE-100/24'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context['resultados']), 2)
        self.assertIsNone(resp.context['pm_sim'])

    def test_actualiza_estado_y_fase_individualmente(self):
        resp = self.client.post(self.url, {
            'pm_sim_id': self.pm_sim1.id,
            'estado': 'PROCESO_CONCLUIDO_TPE',
            'fase': 'CONCLUIDO',
        })
        self.assertEqual(resp.status_code, 302)

        self.pm_sim1.refresh_from_db()
        self.pm_sim2.refresh_from_db()
        self.sim.refresh_from_db()

        self.assertEqual(self.pm_sim1.estado, 'PROCESO_CONCLUIDO_TPE')
        self.assertEqual(self.pm_sim1.fase, 'CONCLUIDO')
        # El segundo militar no debe haber cambiado
        self.assertEqual(self.pm_sim2.estado, 'PROCESO_EN_EL_TPE')
        self.assertEqual(self.pm_sim2.fase, 'EN_DICTAMEN_1RA')
        # El SIM global sigue en trámite porque pm_sim2 sigue activo
        self.assertEqual(self.sim.estado, 'PROCESO_EN_EL_TPE')

    def test_agregar_memorandum_vinculado_a_resolucion(self):
        res = Resolucion.objects.create(
            sim=self.sim, pm=self.pm1, instancia='PRIMERA', numero='045/2024', fecha=date(2024, 6, 1)
        )
        resp = self.client.post(self.url, {
            'pm_sim_id': self.pm_sim1.id,
            'estado': 'PROCESO_EJECUTADO',
            'fase': 'MEMORANDUM_RETORNADO',
            'documento_vinculado': f'res:{res.id}',
            'memo_numero': '1245/2024',
            'memo_fecha': '2024-07-15',
            'memo_fecha_entrega': '2024-07-20',
        })
        self.assertEqual(resp.status_code, 302)

        memo = Memorandum.objects.get(numero='1245/2024')
        self.assertEqual(memo.resolucion, res)
        self.assertIsNone(memo.autotpe)
        self.assertEqual(memo.fecha, date(2024, 7, 15))
        self.assertEqual(memo.fecha_entrega, date(2024, 7, 20))

    def test_agregar_memorandum_vinculado_a_autotpe(self):
        auto = AUTOTPE.objects.create(
            sim=self.sim, pm=self.pm1, tipo='AUTO_EJECUTORIA', numero='012/2024', fecha=date(2024, 6, 15)
        )
        resp = self.client.post(self.url, {
            'pm_sim_id': self.pm_sim1.id,
            'estado': 'PROCESO_EJECUTADO',
            'fase': 'MEMORANDUM_RETORNADO',
            'documento_vinculado': f'auto:{auto.id}',
            'memo_numero': '999/2024',
            'memo_fecha': '2024-07-10',
        })
        self.assertEqual(resp.status_code, 302)

        memo = Memorandum.objects.get(numero='999/2024')
        self.assertEqual(memo.autotpe, auto)
        self.assertIsNone(memo.resolucion)

    def test_error_si_agrega_memorandum_sin_documentos_en_sim(self):
        resp = self.client.post(self.url, {
            'pm_sim_id': self.pm_sim1.id,
            'estado': 'PROCESO_EJECUTADO',
            'fase': 'MEMORANDUM_RETORNADO',
            'memo_numero': '555/2024',
            'memo_fecha': '2024-07-10',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Memorandum.objects.filter(numero='555/2024').exists())
        self.assertFalse(resp.context['edicion_form'].is_valid())
