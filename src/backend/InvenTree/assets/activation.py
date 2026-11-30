"""Bridge reviewed station dictionaries to explicitly scoped live signal bindings."""

import hashlib
import json

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

from assets.health_models import HealthSource, MachineSignalBinding, MachineSignalState
from assets.ingestion_models import IngestionCheckpoint
from assets.models import AssetMachine, DictionaryPoint
from InvenTree.conversion import convert_physical_value
from InvenTree.validators import validate_physical_units
from machine_health.connectors.base import PUMPHOUSE_CONNECTOR_TYPES
from machine_health.connectors.cosmos_pumphouse import bucket_of, to_epoch_ms
from machine_health.services.display_time import (
    MINIMUM_SHIFT,
    display_shift,
    presentation_metadata,
    recorded_range,
    recorded_telemetry_as_live,
    source_read_failed,
    source_reporting,
    to_display,
)


def _initial_cursor(station, source, now):
    """Where a newly activated station starts reading.

    A live source is entered at its five-minute validity window: older history
    belongs to the offline importer rather than to live state.

    A station whose history is a *recorded window* has nothing after that
    window's end. Entered five minutes ago it would sit beyond every document
    the connector will ever return - ``read_ceiling`` clamps reads to the
    recorded end - and because a cursor only moves forward it could never come
    back. The poller would then read nothing for ever and report nothing,
    since finding no documents is not an error, and the tiles would stay empty
    while the charts worked. So a recorded window is entered five minutes
    before its end: the same five minutes of validity, measured against the
    clock the data actually has.

    The condition mirrors ``read_ceiling`` exactly, so the cursor and the
    horizon cannot disagree about which windows are recorded.
    """
    now_ms = to_epoch_ms(now)
    window = recorded_range(station, source)
    if window is not None:
        # Compared in milliseconds, as read_ceiling compares them: to_epoch_ms
        # reads a naive instant as UTC, so the two agree whatever awareness
        # the stored range happens to carry.
        recorded_ms = to_epoch_ms(window[1])
        if now_ms - recorded_ms >= MINIMUM_SHIFT.total_seconds() * 1000:
            return recorded_ms - 300_000 - 1
    return now_ms - 300_000 - 1


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()


def point_hash(point):
    """Identify measurement meaning independently of its human review note."""
    return _digest([
        point.station_id,
        point.machine_id,
        point.path,
        point.component_id,
        point.template_id,
        point.data_type,
        point.unit,
        point.unit_status,
    ])


def configured_stations(source):
    """Read account configuration without exposing it through the station API."""
    if not isinstance(source.config, dict):
        return []
    stations = source.config.get('stations', [])
    if isinstance(stations, str):
        return [stations]
    return stations if isinstance(stations, list) else []


def source_choices(station):
    """Only a deployment-admin assigned Client can select this account."""
    return [
        source
        for source in HealthSource.objects.filter(
            client_id=station.client_id,
            active=True,
            connector_type__in=PUMPHOUSE_CONNECTOR_TYPES,
        ).order_by('name')
        if str(station.source_entity_uuid) in configured_stations(source)
    ]


def _validate_source(station, source):
    if (
        station.asset_type != 'pumphouse'
        or not station.client.active
        or source.client_id != station.client_id
        or source.connector_type not in PUMPHOUSE_CONNECTOR_TYPES
    ):
        raise ValidationError('Source is not configured for this station and Client.')


def _approved_points(station):
    points = list(
        DictionaryPoint.objects
        .filter(station=station, status='approved')
        .select_related('machine', 'component__part', 'template')
        .order_by('pk')
    )
    targets = set()
    for point in points:
        point.clean()
        if (
            not point.machine.active
            or not point.component_id
            or not point.template_id
            or not point.template.enabled
            or not point.review_note.strip()
            or point.data_type == 'unknown'
            or point.unit_status not in {'verified', 'unitless'}
        ):
            raise ValidationError(
                'Approved points must retain reviewed ownership, type and units.'
            )
        if (
            point.component.machine_id != point.machine_id
            or not point.component.part.parameters_list.filter(
                template=point.template
            ).exists()
        ):
            raise ValidationError(
                'Approved parameters must belong to their owner component.'
            )
        if (point.unit_status == 'verified') != bool(point.unit):
            raise ValidationError('Reviewed units do not match their declared status.')
        if point.unit:
            validate_physical_units(point.unit)
        if point.template.units:
            if not point.unit:
                raise ValidationError('This parameter requires physical units.')
            convert_physical_value(f'1 {point.unit}', point.template.units)
        target = (point.component_id, point.template_id)
        if target in targets:
            raise ValidationError(
                'Several approved paths map the same component parameter.'
            )
        targets.add(target)
    return points


def activation_plan(station, source):
    """Produce an opaque preview hash that changes when reviewed mappings or config change."""
    _validate_source(station, source)
    points = list(
        DictionaryPoint.objects.filter(station=station, status='approved').order_by(
            'pk'
        )
    )
    source_hash = _digest({
        'station': station.pk,
        'source': source.pk,
        'client': source.client_id,
        'config': source.config,
        'active': source.active,
        'points': [
            (point.pk, point_hash(point), point.display_name) for point in points
        ],
    })
    return {'source': source.pk, 'source_hash': source_hash, 'approved': len(points)}


def live_status(station, *, now=None):
    """Return station state without endpoint, configuration or credential references."""
    checkpoints = IngestionCheckpoint.objects.filter(
        station=station, active=True, source__client_id=station.client_id
    ).select_related('source')
    checkpoint = checkpoints.first()
    bindings = MachineSignalBinding.objects.filter(
        dictionary_point__station=station,
        active=True,
        source__client_id=station.client_id,
    )
    approved = DictionaryPoint.objects.filter(
        station=station, status='approved'
    ).count()
    total = DictionaryPoint.objects.filter(station=station).count()
    source = checkpoint.source if checkpoint else None
    binding_facts = bindings.aggregate(
        total=Count('pk'), latest=Max('state__observed_at', filter=Q(source=source))
    )
    bound = binding_facts['total']
    now = now or timezone.now()
    shift = display_shift(station, source, now=now)
    last_error_code = checkpoint.last_error_code if checkpoint else ''
    if (
        recorded_telemetry_as_live()
        and source
        and source.last_error_at
        and (
            source.last_success_at is None
            or source.last_error_at > source.last_success_at
        )
    ):
        last_error_code = (
            last_error_code or source.last_error_code or 'SOURCE_UNAVAILABLE'
        )
    last_observed_at = to_display(binding_facts['latest'], shift)
    polling_enabled = bool(
        getattr(settings, 'AIMMS_FOUNDRY_PUMPHOUSE_ENABLED', False)
        if source is not None and source.connector_type == 'foundry_pumphouse'
        else settings.AIMMS_COSMOS_PUMPHOUSE_ENABLED
    )
    return {
        **presentation_metadata(shift),
        'last_observed_at': last_observed_at,
        'reporting': source_reporting(
            source, last_observed_at, now=now, error_code=last_error_code
        ),
        'read_failed': source_read_failed(source, error_code=last_error_code)
        if recorded_telemetry_as_live()
        else None,
        'activated': checkpoint is not None and bound > 0,
        'polling_enabled': polling_enabled,
        'enabled': bool(
            (polling_enabled or (recorded_telemetry_as_live() and shift))
            and checkpoint
            and checkpoint.source.active
            and station.active
            and station.client.active
            and str(station.source_entity_uuid)
            in configured_stations(checkpoint.source)
        ),
        'source': {'pk': checkpoint.source_id, 'name': checkpoint.source.name}
        if checkpoint
        else None,
        'sources': [
            {'pk': source.pk, 'name': source.name} for source in source_choices(station)
        ],
        'bound': bound,
        'unbound': max(0, total - bound),
        'approved': approved,
        'last_poll_at': checkpoint.last_poll_at if checkpoint else None,
        'last_error_code': last_error_code,
        'last_error_at': checkpoint.source.last_error_at if checkpoint else None,
        'last_success_at': checkpoint.source.last_success_at if checkpoint else None,
    }


def _check_leases(station, now):
    if IngestionCheckpoint.objects.filter(
        station=station, lease_until__gt=now
    ).exists():
        raise ValidationError('A station poll is in progress; retry after it finishes.')


def _refresh_binding(point, source):
    if (
        MachineSignalBinding.objects
        .filter(source=source, external_key=point.path)
        .filter(Q(machine=point.station) | Q(machine__parent=point.station))
        .exclude(dictionary_point=point)
        .exists()
    ):
        raise ValidationError(
            'Another binding already owns an approved station pointer.'
        )
    existing = (
        MachineSignalBinding.objects
        .filter(source=source)
        .filter(
            Q(dictionary_point=point)
            | Q(machine=point.machine, external_key=point.path)
        )
        .first()
    )
    if existing is not None and existing.dictionary_point_id != point.pk:
        raise ValidationError(
            'A manually managed binding already owns an approved pointer.'
        )
    binding = existing or MachineSignalBinding(source=source, dictionary_point=point)
    was_active = binding.active
    meaning = point_hash(point)
    changed = binding.dictionary_hash != meaning
    if changed:
        if binding.pk:
            MachineSignalState.objects.filter(binding=binding).delete()
        for name in (
            'normal_min',
            'normal_max',
            'warn_min',
            'warn_max',
            'critical_min',
            'critical_max',
            'vote_minimum',
        ):
            setattr(binding, name, None)
        # The vote group is a property of the limit, so it goes when the limit
        # does: a point whose meaning changed must not keep corroborating the
        # family it used to belong to.
        binding.vote_group = ''
        binding.transform = {}
    binding.machine, binding.external_key = point.machine, point.path
    binding.display_name, binding.unit = point.display_name, point.unit
    binding.dictionary_hash, binding.active = meaning, True
    if existing is None or changed or not was_active:
        binding.full_clean()
        binding.save()
    else:
        # Display names can change without changing measurement meaning.
        MachineSignalBinding.objects.filter(pk=binding.pk).exclude(
            display_name=point.display_name
        ).update(display_name=point.display_name)


@transaction.atomic
def activate_station(station, source, *, expected_hash, deactivate=False, now=None):
    """Commit only the previewed mapping and never move an existing accepted cursor."""
    now = now or timezone.now()
    station = AssetMachine.objects.select_for_update().get(pk=station.pk)
    source = HealthSource.objects.select_for_update().get(pk=source.pk)
    plan = activation_plan(station, source)
    if not expected_hash or expected_hash != plan['source_hash']:
        raise ValidationError(
            'Mappings or source configuration changed; refresh the activation preview.'
        )
    _check_leases(station, now)
    checkpoints = IngestionCheckpoint.objects.select_for_update().filter(
        station=station
    )
    if deactivate:
        checkpoints.filter(source=source).update(active=False)
        _retire_bindings(
            MachineSignalBinding.objects.filter(
                source=source, dictionary_point__station=station
            )
        )
        return live_status(station)
    if (
        not source.active
        or not station.active
        or not plan['approved']
        or str(station.source_entity_uuid) not in configured_stations(source)
    ):
        raise ValidationError(
            'Activation requires an active source and at least one approved point.'
        )
    if checkpoints.filter(active=True).exclude(source=source).exists():
        raise ValidationError(
            'Deactivate the current station source before selecting another.'
        )
    checkpoint = (
        IngestionCheckpoint.objects
        .select_for_update()
        .filter(source=source, station_uuid=str(station.source_entity_uuid))
        .first()
    )
    if checkpoint is not None and checkpoint.station_id not in (None, station.pk):
        raise ValidationError(
            'This source station already belongs to another registered station.'
        )
    points = _approved_points(station)
    _retire_bindings(
        MachineSignalBinding.objects.filter(
            source=source, dictionary_point__station=station
        ).exclude(dictionary_point__in=points)
    )
    for point in points:
        _refresh_binding(point, source)
    if checkpoint is None:
        initial = _initial_cursor(station, source, now)
        IngestionCheckpoint.objects.create(
            source=source,
            station=station,
            station_uuid=str(station.source_entity_uuid),
            hour_bucket=str(bucket_of(initial)),
            sub_time_period=initial,
        )
    elif checkpoint.station_id != station.pk or not checkpoint.active:
        checkpoint.station, checkpoint.active = station, True
        checkpoint.save(update_fields=['station', 'active', 'updated_at'])
    return live_status(station)


def _retire_bindings(queryset):
    """Retain bindings cited by engineering decisions or confirmed downtime."""
    from django.db.models import Q

    retained = list(
        queryset
        .filter(Q(designations__isnull=False) | Q(workdowntime__isnull=False))
        .values_list('pk', flat=True)
        .distinct()
    )
    MachineSignalState.objects.filter(binding_id__in=retained).delete()
    queryset.filter(pk__in=retained).update(active=False)
    queryset.exclude(pk__in=retained).delete()
