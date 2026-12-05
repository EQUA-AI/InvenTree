"""Apply one signed decision. No polling, sweep, evidence service, or work command."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from assets.health_models import HealthSource, MachineAnomaly, MachineSignalBinding
from assets.models import AssetMachine, Client
from foundry_notifications import anomaly_contract as wire
from foundry_notifications.anomaly_route import FLAG
from foundry_notifications.contract import THRESHOLD_KEYS
from foundry_notifications.models import FoundryAnomalyDeliveryReceipt as Receipt
from foundry_notifications.models import FoundryAnomalyProducer
from machine_health.services import anomalies as native
from machine_health.services.detection_authority import (
    locked_sources,
    observe_effect,
    receiver_owns,
)
from machine_health.services.ingestion import coerce_datetime


class ScopeDeniedError(Exception):
    """No distinction between absent, foreign, reassigned and dark subjects on the wire."""


class TransitionConflictError(Exception):
    """Changed intent or a transition that cannot safely apply to this occurrence."""


class KeyMismatchError(Exception):
    """Supplied idempotency header is not the signed document's intent key."""


@dataclass(frozen=True)
class Scope:
    """Locked, current rows. Never construct this from a producer's supplied claims."""

    producer: FoundryAnomalyProducer
    machine: AssetMachine
    source: HealthSource
    binding: MachineSignalBinding
    fingerprint: str
    voters: tuple[MachineSignalBinding, ...]

    def matches(self, receipt):
        """Compare a historical association to current, authorized native identities."""
        return (
            receipt.client_id,
            receipt.machine_id,
            receipt.source_id,
            receipt.binding_pk,
            receipt.fingerprint,
        ) == (
            self.producer.client_id,
            self.machine.pk,
            self.source.pk,
            self.binding.pk,
            self.fingerprint,
        )


def _locked_scope(principal, p):
    if (
        getattr(settings, FLAG, False) is not True
        or principal.producer.key != p['producer']
    ):
        raise ScopeDeniedError
    producer = (
        FoundryAnomalyProducer.objects
        .select_for_update()
        .filter(
            pk=principal.producer.pk,
            key=p['producer'],
            allow_anomaly_upsert=True,
            client_id=p['client_id'],
        )
        .first()
    )
    if (
        producer is None
        or Client.objects
        .select_for_update()
        .filter(pk=producer.client_id, active=True)
        .first()
        is None
    ):
        raise ScopeDeniedError
    machine = (
        AssetMachine.objects
        .select_for_update()
        .filter(pk=p['machine_id'], active=True, client_id=producer.client_id)
        .first()
    )
    if (
        machine is None
        or producer.allowed_machines.through.objects
        .select_for_update()
        .filter(foundryanomalyproducer_id=producer.pk, assetmachine_id=machine.pk)
        .first()
        is None
    ):
        raise ScopeDeniedError
    # Match the native writer's machine -> ascending sources -> bindings order.
    # Voters may have a different writer. Lock their sources without granting
    # the producer authority to mutate any of those peer subjects.
    voter_ids = p['vote_evidence']['contributor_binding_pks']
    voters = MachineSignalBinding.objects.filter(machine=machine, pk__in=voter_ids)
    sources = {
        s.pk: s
        for s in locked_sources(
            Q(client_id=producer.client_id, active=True)
            & (Q(pk=p['source_id']) | Q(pk__in=voters.values('source_id')))
        )
    }
    source = sources.get(p['source_id'])
    if source is None or not receiver_owns(source, producer.key):
        raise ScopeDeniedError
    # Do not rejoin source rows for a later binding lock. A peer reassigned to
    # an unlocked source in between statements is no longer admissible evidence.
    bindings = {
        b.pk: b
        for b in MachineSignalBinding.objects
        .select_for_update()
        .filter(
            pk__in={p['binding_pk'], *voter_ids},
            machine=machine,
            active=True,
            source_id__in=sources,
        )
        .order_by('pk')
    }
    binding = bindings.get(p['binding_pk'])
    if (
        binding is None
        or binding.source_id != source.pk
        or binding.external_key != p['external_key']
        or any(pk not in bindings for pk in voter_ids)
    ):
        raise ScopeDeniedError
    fp = native.fingerprint_for(
        native.THRESHOLD_DETECTOR, binding.pk, binding.external_key
    )
    if fp != p['episode_fingerprint']:
        raise ScopeDeniedError
    return Scope(
        producer, machine, source, binding, fp, tuple(bindings[pk] for pk in voter_ids)
    )


def _current_rule(scope, p):
    """Check configuration and evidence membership, not a second machine-wide vote."""
    binding, vote = scope.binding, p['vote_evidence']
    if (
        any(p['threshold_snapshot'][k] != getattr(binding, k) for k in THRESHOLD_KEYS)
        or vote['group'] != (binding.vote_group or None)
        or vote['minimum'] != binding.vote_minimum
    ):
        raise TransitionConflictError
    if (
        p['observed_at'] is not None
        and binding.classify(p['observed_value']).upper() != p['raw_classification']
    ):
        raise TransitionConflictError
    if any(voter.vote_group != binding.vote_group for voter in scope.voters):
        raise ScopeDeniedError


def _episode(scope, event):
    """Find the exact owned standing row, or prove a new opening is admissible."""
    p = event.payload
    previous = (
        Receipt.objects
        .filter(producer=scope.producer, episode_id=p['episode_id'])
        .order_by('-pk')
        .first()
    )
    standing = list(
        MachineAnomaly.objects
        .select_for_update()
        .filter(
            machine=scope.machine,
            fingerprint=scope.fingerprint,
            status__in=native.STANDING_STATUSES,
        )
        .order_by('pk')[:2]
    )
    if previous is None:
        if standing or p['event_kind'] != wire.OPEN or event.start != event.last_breach:
            raise TransitionConflictError
        # An unseen, delayed opening must not resurrect a completed subject. The
        # watermark spans producers; handing off a key is not a new plant clock.
        if Receipt.objects.filter(
            machine_id=scope.machine.pk,
            fingerprint=scope.fingerprint,
            watermark_us__gte=event.start_us,
        ).exists():
            raise TransitionConflictError
        return None
    if (
        not scope.matches(previous)
        or previous.episode_started_us != event.start_us
        or previous.effect == 'resolved'
        or previous.watermark_us > event.watermark_us
        or previous.last_breach_us > event.last_breach_us
        or len(standing) != 1
    ):
        raise TransitionConflictError
    row = standing[0]
    # Fail closed on damaged provenance rather than replacing a human's data.
    stamp = (
        row.metrics.get('foundry_detection') if isinstance(row.metrics, dict) else None
    )
    if not isinstance(stamp, dict) or stamp.get('episode_id') != p['episode_id']:
        raise TransitionConflictError
    # Ignore the arrival clock and don't adopt a native, test, or sibling occurrence.
    last = datetime(1970, 1, 1, tzinfo=dt_timezone.utc) + timedelta(
        microseconds=previous.last_breach_us
    )
    if (
        row.pk != previous.anomaly_id
        or row.detector != native.THRESHOLD_DETECTOR
        or row.source_id != scope.source.pk
        or row.first_observed_at != coerce_datetime(event.start)
        or row.last_observed_at != coerce_datetime(last)
        or not row.bindings.filter(pk=scope.binding.pk).exists()
    ):
        raise TransitionConflictError
    if p['event_kind'] == wire.OPEN and previous.watermark_us == event.watermark_us:
        # A second voter may confirm the *same* reading. Other conflicting ties
        # are not ordered by delivery time. Exact retries were already returned.
        old_vote, new_vote = stamp.get('vote_evidence'), p['vote_evidence']
        if not (
            row.severity == 'warning'
            and p['computed_severity'] == 'CRITICAL'
            and stamp.get('raw_classification') == p['raw_classification'] == 'CRITICAL'
            and stamp.get('observed_value') == p['observed_value']
            and isinstance(old_vote, dict)
            and old_vote.get('confirmed') is False
            and new_vote['confirmed'] is True
            and old_vote.get('group') == new_vote['group']
            and old_vote.get('minimum') == new_vote['minimum']
            and any(
                pk != scope.binding.pk for pk in new_vote['contributor_binding_pks']
            )
        ):
            raise TransitionConflictError
    return row


def _metrics(event):
    p = event.payload
    # Explicit output allowlist; no caller-controlled metric name, raw reading document,
    # human acknowledgement, work links, repair fields or synthetic-alarm markers.
    return {
        k: p[k]
        for k in (
            'schema_version',
            'detection_event_id',
            'episode_id',
            'event_kind',
            'correlation_id',
            'episode_started_at',
            'observed_at',
            'last_breach_at',
            'ingested_at',
            'observed_value',
            'quality',
            'raw_classification',
            'computed_severity',
            'threshold_snapshot',
            'vote_evidence',
            'provisional_limits',
            'frozen',
        )
    }


def _apply(scope, event, row):
    p = event.payload
    metrics = (
        {**(row.metrics or {}), 'foundry_detection': _metrics(event)}
        if row
        else {'foundry_detection': _metrics(event)}
    )
    kind, severity = p['event_kind'], p['computed_severity'].lower()
    if kind != wire.OPEN:
        if row is None or row.severity != severity:
            raise TransitionConflictError
        if kind == wire.CLEAR and (
            event.observed is None
            or event.observed - event.last_breach < native.RESOLVE_AFTER
        ):
            raise TransitionConflictError
        native.resolve_threshold_episode(
            row, in_limits=kind == wire.CLEAR, now=timezone.now()
        )
        row.metrics = metrics
        row.save(update_fields=['metrics', 'updated_at'])
        return row.pk, 'resolved'
    vote = p['vote_evidence']
    unconfirmed = bool(
        p['raw_classification'] == 'CRITICAL'
        and vote['group']
        and vote['minimum']
        and not vote['confirmed']
    )
    assessed = 'warning' if unconfirmed else p['raw_classification'].lower()
    effective = 'critical' if row and row.severity == 'critical' else assessed
    if severity != effective:
        raise TransitionConflictError
    # Match the native display shape and keep ALL existing unrelated/human metrics.
    metrics.update(
        value=p['observed_value'],
        unit=scope.binding.unit,
        vote_group=vote['group'],
        vote_minimum=vote['minimum'],
        vote_confirmed=vote['count'],
    )
    for key in THRESHOLD_KEYS:
        metrics[key] = p['threshold_snapshot'][key]
    summary = f'{scope.binding.display_name} read {p["observed_value"]} {scope.binding.unit}'.strip()
    if unconfirmed:
        summary += ' — critical reading unconfirmed by the required distinct detectors.'
    if p['frozen']:
        summary += ' The reported value may be frozen.'
    old_severity = row.severity if row else None
    try:
        anomaly, created = native.record_anomaly(
            machine=scope.machine,
            fingerprint=scope.fingerprint,
            title=f'{scope.binding.display_name} outside configured limits',
            severity=severity,
            observed_at=coerce_datetime(event.observed),
            source=scope.source,
            bindings=[scope.binding],
            detector=native.THRESHOLD_DETECTOR,
            detector_version=native.THRESHOLD_DETECTOR_VERSION,
            evidence_summary=summary,
            metrics=metrics,
            notify_after_commit=True,
            threshold_issuer=scope.producer.key,
        )
    except native.AnomalyError:
        raise TransitionConflictError from None
    if (row is None) != created or (row is not None and anomaly.pk != row.pk):
        # A competing non-receiver writer won a native slot. Roll back the
        # entire attempt, including queued notifications, rather than adopting it.
        raise TransitionConflictError
    return anomaly.pk, (
        'opened'
        if created
        else 'escalated'
        if old_severity != severity
        else 'refreshed'
    )


@transaction.atomic
def accept(principal, event, *, key, reverify):
    """Return (immutable receipt, is_new). The producer lock serializes absent-key races."""
    p = event.payload
    scope = _locked_scope(principal, p)
    reverify(scope.producer)
    receipt = Receipt.objects.filter(
        producer=scope.producer, idempotency_key=key
    ).first()
    if receipt is not None:
        if receipt.payload_sha256 != event.digest:
            raise TransitionConflictError
        if (
            not scope.matches(receipt)
            or not MachineAnomaly.objects.filter(
                pk=receipt.anomaly_id,
                machine=scope.machine,
                fingerprint=scope.fingerprint,
                source=scope.source,
                detector=native.THRESHOLD_DETECTOR,
                bindings=scope.binding,
            ).exists()
        ):
            raise ScopeDeniedError
        observe_effect('receiver', 'duplicate')
        return receipt, False
    if key != wire.intent_key(p):
        raise KeyMismatchError
    _current_rule(scope, p)
    row = _episode(scope, event)
    anomaly_id, effect = _apply(scope, event, row)
    receipt = Receipt.objects.create(
        producer=scope.producer,
        idempotency_key=key,
        payload_sha256=event.digest,
        detection_event_id=p['detection_event_id'],
        episode_id=p['episode_id'],
        correlation_id=p['correlation_id'],
        event_kind=p['event_kind'],
        effect=effect,
        anomaly_id=anomaly_id,
        client_id=scope.producer.client_id,
        machine_id=scope.machine.pk,
        binding_pk=scope.binding.pk,
        source_id=scope.source.pk,
        fingerprint=scope.fingerprint,
        episode_started_us=event.start_us,
        last_breach_us=event.last_breach_us,
        watermark_us=event.watermark_us,
    )
    observe_effect(
        'receiver',
        {
            'opened': 'created',
            'escalated': 'severity_changed',
            'resolved': 'status_changed',
            'refreshed': 'refreshed',
        }[effect],
    )
    return receipt, True
