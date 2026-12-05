"""Current AIMMS identities intersect an independent approved cut. No enumeration by external tag."""

import os
import time
from dataclasses import dataclass
from functools import lru_cache

from django.contrib.auth.models import Group
from rest_framework.exceptions import NotFound

from assets.health_models import MachineSignalBinding
from machine_health.replay_read_api import _authorized_machine

from .live_display_contract import (
    MAX_AGE_MS,
    MAX_TARGETS,
    Denied,
    Target,
    Unavailable,
    digest,
    parse_policy,
)

# Explicit projection: do not load source settings, credentials, values or historical payloads.
_FIELDS = (
    'pk',
    'source_id',
    'machine_id',
    'machine__client_id',
    'machine__uuid',
    'source__site_key',
    'source__created_at',
    'source__source_type',
    'created_at',
    'updated_at',
    'external_key',
    'dictionary_point_id',
    'dictionary_hash',
    'transform',
    'unit',
    'source__freshness_threshold_seconds',
    'display_name',
)


def native_cut(row):
    """Pin an enrolled native binding incarnation, conversion and source, not its volatile poll status."""
    native = {k: row[k] for k in _FIELDS if k != 'display_name'}
    native['machine__uuid'] = str(native['machine__uuid'])
    for k in ('source__created_at', 'created_at', 'updated_at'):
        native[k] = native[k].isoformat()
    return digest(['display-native/v1', native])


_policy = lru_cache(maxsize=1)(parse_policy)


def enrollment():
    now = time.time_ns() // 1_000_000
    return tuple(
        g
        for g in _policy(os.environ.get('AIMMS_LIVE_DISPLAY_POLICY', ''))
        if g.starts_ms <= now < g.ends_ms
    )


def native_targets(grants):
    """One set lookup for a batch, not a discovery/fanout or a SELECT of telemetry history."""
    if len(grants) > MAX_TARGETS:
        raise Unavailable('target set exceeds display bound')
    allowed = {g.binding: g for g in grants}
    qs = MachineSignalBinding.objects.filter(
        pk__in=allowed,
        active=True,
        machine__active=True,
        machine__client__active=True,
        source__active=True,
        source__client__active=True,
    ).values(*_FIELDS, 'source__client_id')
    current = {}
    for row in qs:
        grant = allowed[row['pk']]
        if (
            row['machine__client_id'],
            row['source__client_id'],
            row['machine_id'],
            row['source_id'],
        ) != (grant.client, grant.client, grant.machine, grant.source) or native_cut(
            row
        ) != grant.native:
            continue
        fresh = row['source__freshness_threshold_seconds']
        if type(fresh) is int and fresh > 0:
            current[grant.binding] = Target(
                grant, row['display_name'], row['unit'], min(fresh * 1000, MAX_AGE_MS)
            )
    return current


@dataclass(frozen=True)
class Scope:
    actor: int
    client: int
    machine: int
    targets: tuple


def current_scope(request, machine):
    try:
        # This helper only revalidates native credentials, role, session hash and scoped_machines.
        # No catalog/snapshot read, poll, detector or ReplayReadView dispatch.
        owner = (
            _authorized_machine(request, machine).values_list('client_id', 'pk').first()
        )
    except NotFound:
        owner = None
    if owner is None:
        raise Denied
    actor = request.user.pk
    candidates = [g for g in enrollment() if (g.client, g.machine) == owner]
    if len(candidates) > MAX_TARGETS:
        raise Unavailable('display scope exceeds bound')
    ids = {v for g in candidates for _, v in g.groups}
    groups = set(
        Group.objects.filter(user=actor, pk__in=ids).values_list('pk', flat=True)
    )
    allowed = [g for g in candidates if any(v in groups for _, v in g.groups)]
    targets = native_targets(allowed)
    return Scope(actor, owner[0], owner[1], tuple(targets[k] for k in sorted(targets)))
