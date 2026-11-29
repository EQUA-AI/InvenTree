"""Contract v1.0 for Foundry SHADOW threshold-candidate summaries.

The body is a JSON object exactly as Foundry froze it at staging. Validation is
strict: unknown fields, duplicate keys, non-finite numbers, booleans posing as
numbers, naive timestamps and reordered windows are all rejected, so an event
either matches this contract exactly or is not accepted.

Observed-window timestamps describe when the recorded data was measured. They
are never used for authentication freshness and never shown as current values.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta

SCHEMA_VERSION = '1.0'
EVENT_TYPE = 'shadow_threshold_candidate_summary'
SEVERITIES = ('warning_candidate', 'critical_candidate')
THRESHOLD_KEYS = (
    'normal_min',
    'normal_max',
    'warn_min',
    'warn_max',
    'critical_min',
    'critical_max',
)
EVIDENCE_LIMITS = {
    'source_quality': 'NOT_AVAILABLE_IN_WIDE_TABLE',
    'voting_confirmed': None,
    'aimms_parity_verified': False,
    'confirmed_fault': False,
    'threshold_time_basis': 'CURRENT_CONFIG_ON_HISTORICAL_RECORDING',
}
TOP_LEVEL_KEYS = frozenset({
    'schema_version',
    'producer',
    'event_id',
    'event_type',
    'mode',
    'recorded',
    'machine_id',
    'client_id',
    'binding_id',
    'severity',
    'signal',
    'observed_window',
    'measurement_summary',
    'thresholds',
    'configuration_version',
    'evidence_limits',
    'source',
    'generated_at',
})

#: Bound the body before parsing. A complete v1.0 event is about 1.5 KB.
MAX_BODY_BYTES = 16_384
#: generated_at may run slightly ahead of this server's clock, no further.
FUTURE_SKEW = timedelta(minutes=5)
MAX_INT = (1 << 31) - 1
MAX_COUNT = 1_000_000_000

EVENT_ID_RE = re.compile(r'^[0-9a-f]{64}\Z')
RFC3339_RE = re.compile(
    r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})\Z'
)
#: Unicode control characters (C0, DEL, C1) and bidi overrides are not
#: displayable signal text; reject rather than render them.
UNSAFE_TEXT_RE = re.compile(r'[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]')


class ContractError(Exception):
    """The body does not satisfy the contract; ``field`` names where."""

    def __init__(self, code: str, field: str = '', message: str = ''):
        """Carry a stable code and the offending field path (never its value)."""
        super().__init__(message or code)
        self.code = code
        self.field = field
        self.message = message or 'The payload does not satisfy the contract.'


class MalformedBodyError(ContractError):
    """The body is not a single JSON object."""


def _reject_constant(name):
    raise MalformedBodyError('MALFORMED_BODY', '', 'Non-finite numbers are not JSON.')


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MalformedBodyError('MALFORMED_BODY', key, 'Duplicate JSON key.')
        result[key] = value
    return result


def parse_body(body: bytes) -> dict:
    """Decode a UTF-8 JSON object; a quoted JSON string or array is refused."""
    try:
        text = body.decode('utf-8')
        value = json.loads(
            text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicate_keys
        )
    except MalformedBodyError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise MalformedBodyError(
            'MALFORMED_BODY', '', 'Body is not valid JSON.'
        ) from exc
    if not isinstance(value, dict):
        raise MalformedBodyError(
            'BODY_NOT_OBJECT', '', 'Body must be a JSON object, not a string or list.'
        )
    return value


def canonical_digest(payload: dict) -> str:
    """SHA-256 over a key-sorted, whitespace-free serialization.

    Byte-identical retries always match; so do re-serializations that only
    reorder keys or change whitespace.
    """
    canonical = json.dumps(
        payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _exact_keys(value, keys, field):
    if not isinstance(value, dict):
        raise ContractError('INVALID_TYPE', field, 'Expected an object.')
    missing = sorted(set(keys) - set(value))
    if missing:
        raise ContractError('MISSING_FIELD', f'{field}.{missing[0]}'.lstrip('.'))
    extra = sorted(set(value) - set(keys))
    if extra:
        raise ContractError('UNKNOWN_FIELD', f'{field}.{extra[0]}'.lstrip('.'))


def _const(value, expected, field):
    # `type` as well as equality: True == 1 and False == 0 in Python.
    if type(value) is not type(expected) or value != expected:
        raise ContractError('INVALID_VALUE', field)


def _positive_id(value, field):
    if type(value) is not int or not 1 <= value <= MAX_INT:
        raise ContractError('INVALID_IDENTIFIER', field)
    return value


def _number(value, field):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ContractError('INVALID_NUMBER', field)
    return value


def _text(value, field, *, max_length, allow_empty=False):
    if type(value) is not str:
        raise ContractError('INVALID_TYPE', field, 'Expected a string.')
    if len(value) > max_length:
        raise ContractError('FIELD_TOO_LONG', field)
    if not allow_empty and not value.strip():
        raise ContractError('EMPTY_FIELD', field)
    if UNSAFE_TEXT_RE.search(value):
        raise ContractError('UNSAFE_TEXT', field)
    return value


def _timestamp(value, field):
    if type(value) is not str or len(value) > 40 or not RFC3339_RE.match(value):
        raise ContractError('INVALID_TIMESTAMP', field)
    text = value[:-1] + '+00:00' if value.endswith('Z') else value
    # Python accepts at most microseconds; truncate longer fractions for parsing.
    text = re.sub(r'(\.\d{6})\d+', r'\1', text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ContractError('INVALID_TIMESTAMP', field) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ContractError('INVALID_TIMESTAMP', field)
    return parsed


def validate(payload: dict, *, now: datetime) -> dict:
    """Validate a parsed v1.0 event and return its typed, normalized fields."""
    _exact_keys(payload, TOP_LEVEL_KEYS, '')

    if type(payload['schema_version']) is not str:
        raise ContractError('INVALID_VALUE', 'schema_version')
    if payload['schema_version'] != SCHEMA_VERSION:
        raise ContractError(
            'UNSUPPORTED_SCHEMA_VERSION',
            'schema_version',
            'Only schema_version 1.0 is supported.',
        )
    _const(payload['event_type'], EVENT_TYPE, 'event_type')
    _const(payload['mode'], 'SHADOW', 'mode')
    _const(payload['recorded'], True, 'recorded')

    producer = _text(payload['producer'], 'producer', max_length=64)
    event_id = payload['event_id']
    if type(event_id) is not str or not EVENT_ID_RE.match(event_id):
        raise ContractError('INVALID_EVENT_ID', 'event_id')

    machine_id = _positive_id(payload['machine_id'], 'machine_id')
    client_id = _positive_id(payload['client_id'], 'client_id')
    binding_id = _positive_id(payload['binding_id'], 'binding_id')

    severity = payload['severity']
    if type(severity) is not str or severity not in SEVERITIES:
        raise ContractError('INVALID_VALUE', 'severity')

    signal = payload['signal']
    _exact_keys(signal, ('external_key', 'display_name', 'unit'), 'signal')
    external_key = _text(signal['external_key'], 'signal.external_key', max_length=255)
    display_name = _text(signal['display_name'], 'signal.display_name', max_length=200)
    unit = _text(signal['unit'], 'signal.unit', max_length=32, allow_empty=True)

    window = payload['observed_window']
    _exact_keys(window, ('start', 'end'), 'observed_window')
    start = _timestamp(window['start'], 'observed_window.start')
    end = _timestamp(window['end'], 'observed_window.end')
    if start > end:
        raise ContractError('WINDOW_ORDER', 'observed_window')

    summary = payload['measurement_summary']
    _exact_keys(summary, ('count', 'min', 'max'), 'measurement_summary')
    count = summary['count']
    if type(count) is not int or not 1 <= count <= MAX_COUNT:
        raise ContractError('INVALID_COUNT', 'measurement_summary.count')
    low = _number(summary['min'], 'measurement_summary.min')
    high = _number(summary['max'], 'measurement_summary.max')
    if low > high:
        raise ContractError('SUMMARY_ORDER', 'measurement_summary')

    thresholds = payload['thresholds']
    _exact_keys(thresholds, THRESHOLD_KEYS, 'thresholds')
    for key in THRESHOLD_KEYS:
        if thresholds[key] is not None:
            _number(thresholds[key], f'thresholds.{key}')

    _text(payload['configuration_version'], 'configuration_version', max_length=64)

    limits = payload['evidence_limits']
    _exact_keys(limits, EVIDENCE_LIMITS, 'evidence_limits')
    for key, expected in EVIDENCE_LIMITS.items():
        if expected is None:
            if limits[key] is not None:
                raise ContractError('INVALID_VALUE', f'evidence_limits.{key}')
        else:
            _const(limits[key], expected, f'evidence_limits.{key}')

    source = payload['source']
    _exact_keys(source, ('dataset_rid', 'policy_version'), 'source')
    # Provenance only. Never dereferenced, fetched or rendered as a link.
    _text(source['dataset_rid'], 'source.dataset_rid', max_length=512)
    _text(source['policy_version'], 'source.policy_version', max_length=64)

    generated_at = _timestamp(payload['generated_at'], 'generated_at')
    if generated_at > now + FUTURE_SKEW:
        raise ContractError('GENERATED_IN_FUTURE', 'generated_at')
    if end > generated_at + FUTURE_SKEW:
        raise ContractError('WINDOW_AFTER_GENERATION', 'observed_window.end')

    return {
        'producer': producer,
        'event_id': event_id,
        'machine_id': machine_id,
        'client_id': client_id,
        'binding_id': binding_id,
        'severity': severity,
        'external_key': external_key,
        'display_name': display_name,
        'unit': unit,
        'observed_start': start,
        'observed_end': end,
        'count': count,
        'min': low,
        'max': high,
        'generated_at': generated_at,
    }
