from django.db import migrations


def poblar_pm_sim_desde_sim(apps, schema_editor):
    PM_SIM = apps.get_model('tpe_app', 'PM_SIM')
    for pm_sim in PM_SIM.objects.select_related('sim').iterator(chunk_size=500):
        sim = pm_sim.sim
        if sim:
            PM_SIM.objects.filter(pk=pm_sim.pk).update(
                estado=sim.estado or 'PARA_AGENDA',
                fase=sim.fase or 'PARA_AGENDA',
            )


def revertir_pm_sim(apps, schema_editor):
    PM_SIM = apps.get_model('tpe_app', 'PM_SIM')
    PM_SIM.objects.all().update(estado='PARA_AGENDA', fase='PARA_AGENDA', fecha_conclusion=None)


class Migration(migrations.Migration):

    dependencies = [
        ('tpe_app', '0029_pm_sim_estado_pm_sim_fase_pm_sim_fecha_conclusion'),
    ]

    operations = [
        migrations.RunPython(poblar_pm_sim_desde_sim, reverse_code=revertir_pm_sim),
    ]
