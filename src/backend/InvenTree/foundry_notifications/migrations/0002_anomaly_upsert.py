"""Add isolated, empty anomaly grants and delivery history to the demo notification graph.

Reverse only after disabling ingress, draining in-flight work, and preserving receipt history.
Prefer leaving the additive schema in place: dropping the ledger loses replay protection.
"""

import uuid

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def refuse_populated_reverse(apps, schema_editor):
    """An ordinary rollback must not erase historical idempotency or enrollment."""
    alias = schema_editor.connection.alias
    if getattr(
        settings, 'AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED', False
    ) is not False or any(
        apps.get_model('foundry_notifications', name).objects.using(alias).exists()
        for name in ('FoundryAnomalyProducer', 'FoundryAnomalyDeliveryReceipt')
    ):
        raise IrreversibleError(
            'Disable and drain ingress; retain the populated anomaly-upsert schema.'
        )


class Migration(migrations.Migration):
    """No backfill, implicit enrollment, legacy write grant, or change to existing rows."""

    dependencies = [('foundry_notifications', '0001_initial')]
    operations = [
        migrations.CreateModel(
            name='FoundryAnomalyProducer',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                ('key', models.SlugField(max_length=64, unique=True)),
                ('allow_anomaly_upsert', models.BooleanField(default=False)),
                (
                    'client',
                    models.ForeignKey(
                        'assets.client', on_delete=models.PROTECT, related_name='+'
                    ),
                ),
                (
                    'allowed_machines',
                    models.ManyToManyField(
                        'assets.assetmachine', blank=True, related_name='+'
                    ),
                ),
                ('key_refs', models.JSONField(default=list, blank=True)),
                ('rate_limit_per_minute', models.PositiveIntegerField(default=60)),
            ],
        ),
        migrations.CreateModel(
            name='FoundryAnomalyDeliveryReceipt',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                (
                    'public_id',
                    models.UUIDField(default=uuid.uuid4, unique=True, editable=False),
                ),
                (
                    'producer',
                    models.ForeignKey(
                        'foundry_notifications.foundryanomalyproducer',
                        on_delete=models.PROTECT,
                        related_name='+',
                    ),
                ),
                ('idempotency_key', models.CharField(max_length=64)),
                ('payload_sha256', models.CharField(max_length=64)),
                ('detection_event_id', models.CharField(max_length=64)),
                ('episode_id', models.CharField(max_length=64)),
                ('correlation_id', models.CharField(max_length=64)),
                ('event_kind', models.CharField(max_length=24)),
                ('effect', models.CharField(max_length=12)),
                ('anomaly_id', models.PositiveBigIntegerField()),
                ('client_id', models.PositiveBigIntegerField()),
                ('machine_id', models.PositiveBigIntegerField()),
                ('binding_pk', models.PositiveBigIntegerField()),
                ('source_id', models.PositiveBigIntegerField()),
                ('fingerprint', models.CharField(max_length=64)),
                ('episode_started_us', models.BigIntegerField()),
                ('last_breach_us', models.BigIntegerField()),
                ('watermark_us', models.BigIntegerField()),
                ('received_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(
                        fields=['producer', 'idempotency_key'],
                        name='fau_producer_key_uq',
                    ),
                    models.UniqueConstraint(
                        fields=['producer', 'episode_id'],
                        condition=models.Q(effect='opened'),
                        name='fau_open_episode_uq',
                    ),
                ],
                'indexes': [
                    models.Index(
                        fields=['machine_id', 'fingerprint', '-watermark_us'],
                        name='fau_subject_watermark',
                    )
                ],
            },
        ),
        migrations.RunPython(
            migrations.RunPython.noop, reverse_code=refuse_populated_reverse
        ),
    ]
