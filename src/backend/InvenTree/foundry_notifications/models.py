"""Producer registry and durable receipts for Foundry SHADOW notifications.

Delivery (the producer's POST reaching this server), feed placement (rows in
the per-user notification feed) and each user's read/delete state are kept
apart: a receipt records what was accepted and how many feed entries were
written; ``common.NotificationMessage`` owns per-user read state; nothing here
records or implies that a browser displayed anything.
"""

import uuid

from django.db import models
from django.utils.translation import gettext_lazy as _


class FoundryNotificationProducer(models.Model):
    """An authenticated producer and the only scope it may report on.

    The producer authenticates with an HMAC secret held in deployment
    configuration under one of ``secret_refs`` - never in this table. Two refs
    may be active at once so a secret can be rotated without downtime.
    """

    key = models.SlugField(
        max_length=64,
        unique=True,
        verbose_name=_('Producer key'),
        help_text=_('Sent as X-AIMMS-Producer and required to match the body'),
    )
    active = models.BooleanField(default=True, verbose_name=_('Active'))
    client = models.ForeignKey(
        'assets.Client',
        on_delete=models.PROTECT,
        related_name='+',
        verbose_name=_('Client'),
        help_text=_('The only client this producer may report on'),
    )
    allowed_machines = models.ManyToManyField(
        'assets.AssetMachine',
        related_name='+',
        blank=True,
        verbose_name=_('Allowed machines'),
    )
    secret_refs = models.JSONField(
        default=list,
        blank=True,
        verbose_name=_('Secret references'),
        help_text=_(
            'Names of entries in AIMMS_FOUNDRY_NOTIFICATION_SECRETS; at most two'
        ),
    )
    rate_limit_per_minute = models.PositiveIntegerField(
        default=60, verbose_name=_('Rate limit per minute')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metaclass options."""

        verbose_name = _('Foundry notification producer')

    def __str__(self):
        """Producer key."""
        return self.key


class FeedStatus(models.TextChoices):
    """Whether accepted notifications were placed in any user's feed."""

    PLACED = 'placed', _('Placed in feed')
    NO_RECIPIENTS = 'no_recipients', _('No authorized recipient')


class FoundryShadowNotification(models.Model):
    """One accepted SHADOW threshold-candidate summary, stored exactly once."""

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    producer = models.ForeignKey(
        FoundryNotificationProducer, on_delete=models.PROTECT, related_name='+'
    )
    event_id = models.CharField(max_length=64)
    payload_sha256 = models.CharField(max_length=64)
    payload = models.JSONField()
    schema_version = models.CharField(max_length=8)
    event_type = models.CharField(max_length=64)
    severity = models.CharField(max_length=32)
    # Resolved and verified server-side; the body's identifiers only select them.
    client = models.ForeignKey(
        'assets.Client', on_delete=models.PROTECT, related_name='+'
    )
    machine = models.ForeignKey(
        'assets.AssetMachine', on_delete=models.PROTECT, related_name='+'
    )
    binding = models.ForeignKey(
        'assets.MachineSignalBinding', on_delete=models.PROTECT, related_name='+'
    )
    signal_display_name = models.CharField(max_length=200)
    signal_unit = models.CharField(max_length=32, blank=True)
    # Historical observation window - never the time of receipt.
    observed_start = models.DateTimeField()
    observed_end = models.DateTimeField()
    generated_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    first_delivery_id = models.CharField(max_length=128)
    correlation_id = models.CharField(max_length=32)
    duplicate_receipts = models.PositiveIntegerField(default=0)
    last_duplicate_at = models.DateTimeField(null=True, blank=True)
    feed_status = models.CharField(max_length=16, choices=FeedStatus.choices)
    feed_recipient_count = models.PositiveIntegerField(default=0)

    class Meta:
        """Database-enforced idempotency and window ordering."""

        verbose_name = _('Foundry shadow notification')
        constraints = [
            models.UniqueConstraint(
                fields=['producer', 'event_id'],
                name='foundry_notification_producer_event_unique',
            ),
            models.CheckConstraint(
                condition=models.Q(observed_start__lte=models.F('observed_end')),
                name='foundry_notification_window_ordered',
            ),
            models.CheckConstraint(
                condition=models.Q(event_id__regex=r'^[0-9a-f]{64}$'),
                name='foundry_notification_event_id_format',
            ),
        ]

    def __str__(self):
        """Plain, non-alarm wording for the feed's target reference."""
        return f'SHADOW candidate {self.event_id[:12]}'


class FoundryAnomalyProducer(models.Model):
    """Separate, initially empty anomaly-upsert enrollment; references, never key material."""

    key = models.SlugField(max_length=64, unique=True)
    allow_anomaly_upsert = models.BooleanField(default=False)
    client = models.ForeignKey(
        'assets.Client', on_delete=models.PROTECT, related_name='+'
    )
    allowed_machines = models.ManyToManyField(
        'assets.AssetMachine', blank=True, related_name='+'
    )
    key_refs = models.JSONField(default=list, blank=True)
    rate_limit_per_minute = models.PositiveIntegerField(default=60)


class FoundryAnomalyDeliveryReceipt(models.Model):
    """Append-only receiver facts. Historical IDs do not pin operational objects in place."""

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    producer = models.ForeignKey(
        FoundryAnomalyProducer, on_delete=models.PROTECT, related_name='+'
    )
    idempotency_key = models.CharField(max_length=64)
    payload_sha256 = models.CharField(max_length=64)
    detection_event_id = models.CharField(max_length=64)
    episode_id = models.CharField(max_length=64)
    correlation_id = models.CharField(max_length=64)
    event_kind = models.CharField(max_length=24)
    effect = models.CharField(max_length=12)
    anomaly_id = models.PositiveBigIntegerField()
    client_id = models.PositiveBigIntegerField()
    machine_id = models.PositiveBigIntegerField()
    binding_pk = models.PositiveBigIntegerField()
    source_id = models.PositiveBigIntegerField()
    fingerprint = models.CharField(max_length=64)
    # UTC integer microseconds: never order plant events on local wall time or arrival.
    episode_started_us = models.BigIntegerField()
    last_breach_us = models.BigIntegerField()
    watermark_us = models.BigIntegerField()
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """One immutable delivery and at most one opening per producer occurrence."""

        constraints = [
            models.UniqueConstraint(
                fields=['producer', 'idempotency_key'], name='fau_producer_key_uq'
            ),
            models.UniqueConstraint(
                fields=['producer', 'episode_id'],
                condition=models.Q(effect='opened'),
                name='fau_open_episode_uq',
            ),
        ]
        indexes = [
            models.Index(
                fields=['machine_id', 'fingerprint', '-watermark_us'],
                name='fau_subject_watermark',
            )
        ]
