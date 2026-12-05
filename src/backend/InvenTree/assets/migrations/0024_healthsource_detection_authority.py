"""Keep all existing sources on the poller; do not register or activate anything."""

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError

VALUES = ['aimms_poller', 'foundry_shadow', 'foundry_authoritative']


def guard_reverse(apps, schema_editor):
    """Do not erase a source fence or race an enabled writer to drop its authority fields."""
    rows = apps.get_model('assets', 'HealthSource').objects.using(
        schema_editor.connection.alias
    )
    if (
        getattr(settings, 'AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED', False) is not False
        or rows.exclude(
            detection_authority='aimms_poller', detection_revision__isnull=True
        ).exists()
    ):
        raise IrreversibleError(
            'Disable and drain; retain the schema and historical source terms.'
        )


class Migration(migrations.Migration):
    """Add a server default for older native producers as well as the ORM default."""

    # 0023 is replaced by the cross-app legacy boundary on cold and upgraded DBs.
    # Preserve the same-app edge too so 0022 is not a second Django leaf.
    dependencies = [('assets', '0022_var_unit'), ('assets', '0023_registry_recorded_facts')]
    operations = [
        migrations.AddField(
            model_name='healthsource',
            name='detection_authority',
            field=models.CharField(
                max_length=24,
                choices=[
                    ('aimms_poller', 'AIMMS poller'),
                    ('foundry_shadow', 'AIMMS poller with read-only comparison'),
                    ('foundry_authoritative', 'Authorized Foundry receiver'),
                ],
                default='aimms_poller',
                db_default='aimms_poller',
                editable=False,
            ),
        ),
        migrations.AddField(
            model_name='healthsource',
            name='detection_revision',
            field=models.UUIDField(null=True, unique=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name='healthsource',
            constraint=models.CheckConstraint(
                condition=models.Q(detection_authority__in=VALUES)
                & (
                    models.Q(detection_authority='aimms_poller')
                    | models.Q(detection_revision__isnull=False)
                ),
                name='assets_known_detection_owner',
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse),
    ]
