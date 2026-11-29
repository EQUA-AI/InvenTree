"""Accept a validated event: resolve scope, persist once, place it in the feed.

Only the per-user notification feed is written. This module deliberately does
not import or call anomaly, work-order, repair, work-package, maintenance
automation or AI services, and it never sends email: feed placement goes through
the built-in UI notification method alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

import structlog
from tasks.scope import ScopeError

import common.models
import InvenTree.helpers
import InvenTree.helpers_model
from assets.health_models import MachineSignalBinding
from assets.models import AssetMachine
from assets.registry_api import authorized_client_ids
from foundry_notifications.contract import canonical_digest
from foundry_notifications.models import FeedStatus, FoundryShadowNotification
from machine_health.services.ingestion import coerce_datetime
from users.permissions import check_user_role

logger = structlog.get_logger('inventree')

#: Feed category - distinct from the operational alarm category
#: ``machine_health.critical_alarm`` and its user preference.
CATEGORY = 'foundry.shadow_threshold_candidate'
#: User preference that silences this channel only.
USER_SETTING = 'NOTIFY_FOUNDRY_SHADOW_CANDIDATES'
UI_METHOD = 'inventree-ui-notification'

SEVERITY_LABEL = {
    'warning_candidate': 'Warning candidate',
    'critical_candidate': 'Critical candidate',
}


class ScopeDeniedError(Exception):
    """The producer may not report on this machine, client or binding.

    ``reason`` is for server logs only; callers receive one undifferentiated
    code so the response does not disclose which relationship failed.
    """

    def __init__(self, reason: str):
        """Keep the internal reason."""
        super().__init__(reason)
        self.reason = reason


class EventConflictError(Exception):
    """The event id was already accepted with a different canonical payload."""

    def __init__(self, receipt):
        """Keep the original receipt for its public id."""
        super().__init__('event id reused with a different payload')
        self.receipt = receipt


class FeedUnavailableError(Exception):
    """The UI notification method is not available; nothing was committed."""


@dataclass(frozen=True)
class Outcome:
    """Result of one accepted request."""

    receipt: FoundryShadowNotification
    created: bool


def resolve_scope(producer, fields):
    """Re-derive machine, client and binding from the database, then authorize.

    The body's identifiers only select rows; every relationship between them is
    checked here, and the producer must be allowed that client and machine.
    """
    machine = (
        AssetMachine.objects
        .select_related('client')
        .filter(pk=fields['machine_id'])
        .first()
    )
    if machine is None or not machine.active:
        raise ScopeDeniedError('machine_unknown_or_inactive')
    if machine.client_id is None or machine.client_id != fields['client_id']:
        raise ScopeDeniedError('machine_client_mismatch')
    if machine.client_id != producer.client_id or not producer.client.active:
        raise ScopeDeniedError('client_not_permitted')
    if not producer.allowed_machines.filter(pk=machine.pk).exists():
        raise ScopeDeniedError('machine_not_permitted')
    binding = MachineSignalBinding.objects.filter(
        pk=fields['binding_id'], machine_id=machine.pk
    ).first()
    if binding is None or not binding.active:
        raise ScopeDeniedError('binding_not_on_machine')
    if binding.external_key != fields['external_key']:
        raise ScopeDeniedError('binding_external_key_mismatch')
    return machine, binding


def recipients_for(machine):
    """Users who could open this machine's Health tab, and want this channel.

    The same two gates as operational alarm notifications - the ``work_order``
    view role and an exact client grant on the machine's client - with this
    channel's own opt-out, so silencing shadow candidates never silences alarms.
    """
    users = []
    for user in get_user_model().objects.filter(is_active=True).order_by('pk'):
        if not check_user_role(user, 'work_order', 'view'):
            continue
        if not common.models.InvenTreeUserSetting.get_setting(
            USER_SETTING, True, user=user
        ):
            continue
        try:
            clients = authorized_client_ids(user)
        except ScopeError:
            continue
        if machine.client_id in clients:
            users.append(user)
    return users


def _number(value):
    return f'{value:g}' if isinstance(value, float) else str(value)


def feed_text(receipt, fields):
    """Plain-text feed title and message; the frontend renders them as text."""
    severity = SEVERITY_LABEL[receipt.severity]
    name = (
        f'SHADOW · Recorded telemetry · {severity}: '
        f'{receipt.machine.name} · {receipt.signal_display_name}'
    )
    unit = f' {receipt.signal_unit}' if receipt.signal_unit else ''
    # From the validated, offset-bearing values - never the stored column,
    # which may be naive under USE_TZ=False.
    start = fields['observed_start'].astimezone(dt_timezone.utc)
    end = fields['observed_end'].astimezone(dt_timezone.utc)
    message = (
        f'Historical recording {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC; '
        f'{fields["count"]} readings, '
        f'{_number(fields["min"])} to {_number(fields["max"])}{unit}. '
        'Not a confirmed fault.'
    )
    return name[:250], message[:250]


def _place_in_feed(receipt, fields):
    """Write one unread feed entry per authorized recipient, bell only."""
    from plugin import registry

    method = registry.get_plugin(UI_METHOD)
    if method is None:
        raise FeedUnavailableError()
    users = method.filter_targets(recipients_for(receipt.machine))
    if not users:
        return 0
    name, message = feed_text(receipt, fields)
    path = InvenTree.helpers.pui_url(f'/machines/machine/{receipt.machine_id}/health')
    placed = method.send_notification(
        receipt,
        CATEGORY,
        users,
        {
            'name': name,
            'message': message,
            'link': InvenTree.helpers_model.construct_absolute_url(path),
        },
    )
    if not placed:
        raise FeedUnavailableError()
    return len(users)


def _existing(producer, event_id, digest, delivery_id, correlation_id):
    receipt = FoundryShadowNotification.objects.get(
        producer=producer, event_id=event_id
    )
    if receipt.payload_sha256 != digest:
        logger.warning(
            'Foundry notification event id reused with a different payload',
            producer=producer.key,
            event_id=event_id,
            delivery_id=delivery_id,
            correlation_id=correlation_id,
        )
        raise EventConflictError(receipt)
    FoundryShadowNotification.objects.filter(pk=receipt.pk).update(
        duplicate_receipts=F('duplicate_receipts') + 1, last_duplicate_at=timezone.now()
    )
    return Outcome(receipt, False)


def accept(producer, payload, fields, *, delivery_id, correlation_id) -> Outcome:
    """Persist a new event and its feed entries atomically, or match a retry.

    Concurrent first deliveries race on the database unique constraint: the
    loser's insert fails after the winner commits and it is answered as a
    duplicate (or a conflict), so exactly one receipt and one set of feed
    entries ever exists per producer and event id.
    """
    machine, binding = resolve_scope(producer, fields)
    digest = canonical_digest(payload)
    event_id = fields['event_id']

    if FoundryShadowNotification.objects.filter(
        producer=producer, event_id=event_id
    ).exists():
        return _existing(producer, event_id, digest, delivery_id, correlation_id)

    try:
        with transaction.atomic():
            receipt = FoundryShadowNotification.objects.create(
                producer=producer,
                event_id=event_id,
                payload_sha256=digest,
                payload=payload,
                schema_version=payload['schema_version'],
                event_type=payload['event_type'],
                severity=fields['severity'],
                client_id=machine.client_id,
                machine=machine,
                binding=binding,
                # The trusted, server-side name; the body's text stays in payload.
                signal_display_name=binding.display_name[:200],
                signal_unit=fields['unit'],
                # The project's USE_TZ convention at the database boundary only.
                observed_start=coerce_datetime(fields['observed_start']),
                observed_end=coerce_datetime(fields['observed_end']),
                generated_at=coerce_datetime(fields['generated_at']),
                first_delivery_id=delivery_id,
                correlation_id=correlation_id,
                feed_status=FeedStatus.NO_RECIPIENTS,
            )
            count = _place_in_feed(receipt, fields)
            if count:
                receipt.feed_status = FeedStatus.PLACED
                receipt.feed_recipient_count = count
                receipt.save(update_fields=['feed_status', 'feed_recipient_count'])
    except IntegrityError:
        return _existing(producer, event_id, digest, delivery_id, correlation_id)

    logger.info(
        'Foundry shadow notification accepted',
        producer=producer.key,
        event_id=event_id,
        notification_id=str(receipt.public_id),
        machine=machine.pk,
        feed_status=receipt.feed_status,
        recipients=receipt.feed_recipient_count,
        delivery_id=delivery_id,
        correlation_id=correlation_id,
    )
    return Outcome(receipt, True)
