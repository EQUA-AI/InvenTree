"""Producer registry and durable receipts for Foundry SHADOW notifications.

Additive only: two new tables and an M2M table; no existing table is altered.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Create the producer registry and the receipt table."""

    initial = True

    dependencies = [('assets', '0022_var_unit')]

    operations = [
        migrations.CreateModel(
            name='FoundryNotificationProducer',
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
                    'key',
                    models.SlugField(
                        help_text='Sent as X-AIMMS-Producer and required to match the body',
                        max_length=64,
                        unique=True,
                        verbose_name='Producer key',
                    ),
                ),
                ('active', models.BooleanField(default=True, verbose_name='Active')),
                (
                    'secret_refs',
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text='Names of entries in AIMMS_FOUNDRY_NOTIFICATION_SECRETS; at most two',
                        verbose_name='Secret references',
                    ),
                ),
                (
                    'rate_limit_per_minute',
                    models.PositiveIntegerField(
                        default=60, verbose_name='Rate limit per minute'
                    ),
                ),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                (
                    'allowed_machines',
                    models.ManyToManyField(
                        blank=True,
                        related_name='+',
                        to='assets.assetmachine',
                        verbose_name='Allowed machines',
                    ),
                ),
                (
                    'client',
                    models.ForeignKey(
                        help_text='The only client this producer may report on',
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to='assets.client',
                        verbose_name='Client',
                    ),
                ),
            ],
            options={'verbose_name': 'Foundry notification producer'},
        ),
        migrations.CreateModel(
            name='FoundryShadowNotification',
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
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ('event_id', models.CharField(max_length=64)),
                ('payload_sha256', models.CharField(max_length=64)),
                ('payload', models.JSONField()),
                ('schema_version', models.CharField(max_length=8)),
                ('event_type', models.CharField(max_length=64)),
                ('severity', models.CharField(max_length=32)),
                ('signal_display_name', models.CharField(max_length=200)),
                ('signal_unit', models.CharField(blank=True, max_length=32)),
                ('observed_start', models.DateTimeField()),
                ('observed_end', models.DateTimeField()),
                ('generated_at', models.DateTimeField()),
                ('received_at', models.DateTimeField(auto_now_add=True)),
                ('first_delivery_id', models.CharField(max_length=128)),
                ('correlation_id', models.CharField(max_length=32)),
                ('duplicate_receipts', models.PositiveIntegerField(default=0)),
                ('last_duplicate_at', models.DateTimeField(blank=True, null=True)),
                (
                    'feed_status',
                    models.CharField(
                        choices=[
                            ('placed', 'Placed in feed'),
                            ('no_recipients', 'No authorized recipient'),
                        ],
                        max_length=16,
                    ),
                ),
                ('feed_recipient_count', models.PositiveIntegerField(default=0)),
                (
                    'binding',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to='assets.machinesignalbinding',
                    ),
                ),
                (
                    'client',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to='assets.client',
                    ),
                ),
                (
                    'machine',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to='assets.assetmachine',
                    ),
                ),
                (
                    'producer',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='+',
                        to='foundry_notifications.foundrynotificationproducer',
                    ),
                ),
            ],
            options={
                'verbose_name': 'Foundry shadow notification',
                'constraints': [
                    models.UniqueConstraint(
                        fields=('producer', 'event_id'),
                        name='foundry_notification_producer_event_unique',
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ('observed_start__lte', models.F('observed_end'))
                        ),
                        name='foundry_notification_window_ordered',
                    ),
                    models.CheckConstraint(
                        condition=models.Q(('event_id__regex', '^[0-9a-f]{64}$')),
                        name='foundry_notification_event_id_format',
                    ),
                ],
            },
        ),
    ]
