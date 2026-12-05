"""Strict projection of one authoritative threshold transition, not an alarm detector.

Version 1 freezes clocks in UTC with six fractional digits. Detection-event IDs
identify events; episode IDs and opening times identify occurrences; a native
fingerprint may recur. A missing-state close carries no invented observation.
"""

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from foundry_notifications.contract import (
    THRESHOLD_KEYS,
    ContractError,
    canonical_digest,
    parse_body,
)

VERSION = 'aimms-anomaly-upsert-v1'
OPEN = 'OPEN_OR_UPDATE'
CLEAR = 'RESOLVE_IN_LIMITS'
UNASSESSABLE = 'RESOLVE_UNASSESSABLE'
TRACE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}', re.ASCII)
HEX = re.compile(r'[0-9a-f]{64}', re.ASCII)
UTC_STAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z', re.ASCII
)
MAX_VOTERS = 128
FIELDS = frozenset((
    'schema_version',
    'producer',
    'detection_event_id',
    'episode_id',
    'correlation_id',
    'episode_fingerprint',
    'event_kind',
    'client_id',
    'machine_id',
    'binding_pk',
    'source_id',
    'external_key',
    'episode_started_at',
    'last_breach_at',
    'observed_at',
    'ingested_at',
    'observed_value',
    'quality',
    'raw_classification',
    'computed_severity',
    'threshold_snapshot',
    'vote_evidence',
    'provisional_limits',
    'frozen',
))


def _require(ok, field):
    if not ok:
        # Only implementation-defined field names may be reflected to a caller.
        raise ContractError('INVALID_ANOMALY_EVENT', field)


def _object(value, keys, field):
    _require(type(value) is dict and value.keys() == set(keys), field)


def _text(value, limit):
    return (
        type(value) is str
        and 0 < len(value) <= limit
        and bool(value.strip())
        and not any(
            unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value
        )
    )


def _id(value):
    return type(value) is int and 1 <= value <= (1 << 31) - 1


def _finite(value):
    # Guard arbitrary-precision ints before math.isfinite converts them to float.
    return (type(value) is int and abs(value) <= (1 << 53) - 1) or (
        type(value) is float and math.isfinite(value)
    )


def _time(value, field) -> datetime:
    if type(value) is not str or not UTC_STAMP.fullmatch(value):
        raise ContractError('INVALID_ANOMALY_EVENT', field)
    try:
        stamp = datetime.fromisoformat(value[:-1] + '+00:00')
    except ValueError:
        raise ContractError('INVALID_ANOMALY_EVENT', field) from None
    _require(1 < stamp.year < 9999, field)
    return stamp


def _micros(stamp):
    delta = stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def intent_key(p):
    """Lowercase SHA-256 over the compact JSON array of four signed intent fields."""
    parts = [
        p[k]
        for k in (
            'detection_event_id',
            'event_kind',
            'observed_at',
            'computed_severity',
        )
    ]
    return hashlib.sha256(
        json.dumps(parts, separators=(',', ':')).encode('ascii')
    ).hexdigest()


@dataclass(frozen=True)
class Event:
    """Validated signed document and its separate plant-time ordering coordinates."""

    payload: dict
    start: datetime
    last_breach: datetime
    observed: datetime | None
    digest: str

    @property
    def start_us(self):
        """UTC opening instant independent of the server's timezone."""
        return _micros(self.start)

    @property
    def last_breach_us(self):
        """Plant time of the last assessed breach, not a wall-clock clearance timer."""
        return _micros(self.last_breach)

    @property
    def watermark_us(self):
        """Retain the newest actual plant instant; never synthesize a close reading."""
        return _micros(self.observed or self.last_breach)


def _validate_rule(p):
    snap = p['threshold_snapshot']
    _object(snap, (*THRESHOLD_KEYS, 'config_snapshot_sha256'), 'threshold_snapshot')
    for name in THRESHOLD_KEYS:
        _require(
            snap[name] is None or _finite(snap[name]), f'threshold_snapshot.{name}'
        )
    digest = snap['config_snapshot_sha256']
    _require(
        type(digest) is str and HEX.fullmatch(digest),
        'threshold_snapshot.config_snapshot_sha256',
    )
    # The current configuration contract has no OEM-attested limits.
    _require(p['provisional_limits'] is True, 'provisional_limits')
    _require(type(p['frozen']) is bool, 'frozen')


def _validate_votes(p):
    vote = p['vote_evidence']
    _object(
        vote,
        ('group', 'minimum', 'count', 'contributor_binding_pks', 'confirmed'),
        'vote_evidence',
    )
    group, floor, count, ids = (
        vote[k] for k in ('group', 'minimum', 'count', 'contributor_binding_pks')
    )
    _require(group is None or _text(group, 128), 'vote_evidence.group')
    _require(
        floor is None or (type(floor) is int and 0 <= floor <= 32767),
        'vote_evidence.minimum',
    )
    _require(
        type(ids) is list
        and len(ids) <= MAX_VOTERS
        and all(_id(pk) for pk in ids)
        and ids == sorted(set(ids)),
        'vote_evidence.contributor_binding_pks',
    )
    if group is None:
        _require(count is None and not ids, 'vote_evidence.count')
    else:
        _require(type(count) is int and count == len(ids), 'vote_evidence.count')
    raw_critical = p['raw_classification'] == 'CRITICAL'
    _require(
        (p['binding_pk'] in ids) == (group is not None and raw_critical),
        'vote_evidence.contributor_binding_pks',
    )
    confirmed = bool(raw_critical and group and floor and len(ids) >= floor)
    _require(vote['confirmed'] is confirmed, 'vote_evidence.confirmed')


def decode(raw: bytes) -> Event:
    """Reject extra fields, ambiguous IDs/times, and contradictory evidence before effects."""
    p = parse_body(raw)
    _object(p, FIELDS, 'body')
    _require(p['schema_version'] == VERSION, 'schema_version')
    _require(
        type(p['producer']) is str
        and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', p['producer']),
        'producer',
    )
    for name in ('detection_event_id', 'episode_id', 'correlation_id'):
        _require(type(p[name]) is str and TRACE.fullmatch(p[name]), name)
    _require(
        type(p['episode_fingerprint']) is str
        and HEX.fullmatch(p['episode_fingerprint']),
        'episode_fingerprint',
    )
    for name in ('client_id', 'machine_id', 'binding_pk', 'source_id'):
        _require(_id(p[name]), name)
    _require(_text(p['external_key'], 500), 'external_key')
    kind = p['event_kind']
    _require(kind in (OPEN, CLEAR, UNASSESSABLE), 'event_kind')
    _require(p['computed_severity'] in ('WARNING', 'CRITICAL'), 'computed_severity')
    start = _time(p['episode_started_at'], 'episode_started_at')
    last = _time(p['last_breach_at'], 'last_breach_at')
    observed = (
        None
        if kind == UNASSESSABLE and p['observed_at'] is None
        else _time(p['observed_at'], 'observed_at')
    )
    if p['ingested_at'] is not None:
        _time(p['ingested_at'], 'ingested_at')
    _require(start <= last and (observed is None or last <= observed), 'last_breach_at')
    if kind == OPEN:
        _require(observed == last, 'observed_at')
        _require(
            p['raw_classification'] in ('WARNING', 'CRITICAL'), 'raw_classification'
        )
    elif kind == CLEAR:
        _require(p['raw_classification'] == 'NORMAL', 'raw_classification')
    else:
        _require(
            p['raw_classification'] == ('UNKNOWN' if observed else None),
            'raw_classification',
        )
    if observed is None:
        _require(
            p['quality'] is None
            and p['ingested_at'] is None
            and p['observed_value'] is None,
            'observed_at',
        )
    else:
        _require(p['quality'] == 'GOOD', 'quality')
        _require(
            _finite(p['observed_value'])
            or (kind == UNASSESSABLE and p['observed_value'] is None),
            'observed_value',
        )
    _validate_rule(p)
    _validate_votes(p)
    return Event(p, start, last, observed, canonical_digest(p))
