"""Add isolated provenance tables; never rewrite old Work or chat rows."""

from django.conf import settings
from django.db import migrations, models
from django.db.models import deletion


def guard_reverse(apps, schema_editor):
    from django.db.migrations.exceptions import IrreversibleError

    db = schema_editor.connection.alias
    if any(
        getattr(settings, name, False)
        for name in (
            'AIMMS_VERIFIED_FINDINGS_ENABLED',
            'AIMMS_DIAGNOSTIC_AUDIT_ENABLED',
            'AIMMS_DIAGNOSTIC_AUDIT_PURGE_ENABLED',
        )
    ) or any(
        apps.get_model('tasks', model).objects.using(db).exists()
        for model in ('DiagnosticTurnAudit', 'VerifiedTechnicianFinding')
    ):
        raise IrreversibleError(
            'Disable and drain both features; retain populated provenance tables.'
        )


class Migration(migrations.Migration):
    dependencies = [
        ('tasks', '0062_merge_procedure_scope_staff_assignment'),
        ('assets', '0023_registry_recorded_facts'),
        ('aichat', '0056_merge_focus_and_investigation'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name='VerifiedTechnicianFinding',
            fields=[
                (
                    'id',
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                (
                    'closeout',
                    models.ForeignKey(
                        'tasks.workordercloseout',
                        on_delete=deletion.CASCADE,
                        related_name='diagnostic_findings',
                    ),
                ),
                (
                    'anomaly',
                    models.ForeignKey(
                        'assets.machineanomaly',
                        on_delete=deletion.CASCADE,
                        related_name='+',
                    ),
                ),
                ('client_pk', models.PositiveBigIntegerField()),
                ('machine_pk', models.PositiveBigIntegerField()),
                ('work_customer_pk', models.PositiveBigIntegerField(null=True)),
                ('evidence_package_id', models.CharField(max_length=64)),
                ('confirmed_cause', models.CharField(max_length=240)),
                ('corrective_action', models.CharField(max_length=240)),
                ('outcome', models.CharField(max_length=240)),
                (
                    'verified_by',
                    models.ForeignKey(
                        settings.AUTH_USER_MODEL,
                        on_delete=deletion.PROTECT,
                        related_name='+',
                    ),
                ),
                ('verified_at', models.DateTimeField(auto_now_add=True)),
                ('closeout_version', models.PositiveBigIntegerField()),
            ],
            options={
                'default_permissions': (),
                'constraints': [
                    models.UniqueConstraint(
                        fields=('closeout', 'anomaly'),
                        name='tasks_finding_closure_anomaly',
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name='DiagnosticTurnAudit',
            fields=[
                (
                    'turn',
                    models.OneToOneField(
                        'aichat.chatturn',
                        primary_key=True,
                        serialize=False,
                        on_delete=deletion.CASCADE,
                        related_name='+',
                    ),
                ),
                (
                    'anomaly',
                    models.ForeignKey(
                        'assets.machineanomaly',
                        on_delete=deletion.CASCADE,
                        related_name='+',
                    ),
                ),
                ('client_pk', models.PositiveBigIntegerField(db_index=True)),
                ('machine_pk', models.PositiveBigIntegerField()),
                ('selection', models.JSONField()),
                ('native_sources', models.JSONField(default=list)),
                ('scope_stamp', models.CharField(max_length=64)),
                ('grant_stamp', models.CharField(max_length=64, blank=True)),
                ('correlation_id', models.CharField(max_length=64)),
                ('evidence_package_id', models.CharField(max_length=64, blank=True)),
                ('schema_version', models.PositiveSmallIntegerField(default=1)),
                ('policy_version', models.CharField(max_length=64)),
                ('model_version', models.CharField(max_length=48)),
                ('prompt_version', models.CharField(max_length=48)),
                ('tool_versions', models.JSONField(default=dict)),
                ('cited_response', models.JSONField(default=dict)),
                ('citation_validation_result', models.CharField(max_length=32)),
                ('retrieval_degraded', models.BooleanField(null=True)),
                ('latency_ms', models.PositiveIntegerField()),
                ('technician_feedback', models.CharField(max_length=24, blank=True)),
                ('technician_feedback_at', models.DateTimeField(null=True)),
                ('created_at', models.DateTimeField()),
                ('expires_at', models.DateTimeField(db_index=True)),
            ],
            options={'default_permissions': ()},
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse),
    ]
