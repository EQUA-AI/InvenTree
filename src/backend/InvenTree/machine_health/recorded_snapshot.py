"""Pure validation of the bounded v1 application contract (not a producer schema)."""

import hashlib
import json
import re
from datetime import datetime
from unicodedata import category

# The source must enforce this ceiling during transport, not only on return.
MAX_BYTES = 1024 * 1024
MAX_FRAMES = 120
MAX_BINDINGS = 512
_DATE = r'[0-9]{4}-[0-9]{2}-[0-9]{2}'
_HM = r'(?:[01][0-9]|2[0-3]):[0-5][0-9]'
_SECOND = rf'{_DATE}T{_HM}:[0-5][0-9]'
_UTC = re.compile(rf'{_SECOND}(?:\.[0-9]{{1,6}})?Z')
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_REF = re.compile(r'[1-9][0-9]{0,127}')
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,4})?')
_EVENT = re.compile(
    rf'({_SECOND})(?:\.([0-9]{{1,9}}))?(Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])'
)


def _require(ok):
    if not ok:
        raise ValueError('Invalid recording')


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _keys(obj, fields):
    _require(type(obj) is dict and obj.keys() == fields)


def _integer(value, maximum):
    return type(value) is int and 0 < value <= maximum


def _decode(raw):
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES)

    def unique(pairs):
        obj = dict(pairs)
        _require(len(obj) == len(pairs))
        return obj

    def integer(token):
        _require(len(token) <= 19)
        return int(token)

    def unsupported(token):
        raise ValueError('Invalid recording number')

    try:
        return json.loads(
            raw.decode('utf-8'),
            object_pairs_hook=unique,
            parse_int=integer,
            parse_float=unsupported,
            parse_constant=unsupported,
        )
    except RecursionError:
        raise ValueError('Invalid recording nesting') from None


def valid_cursor(value):
    """Only an actual, exact UTC minute is selectable."""
    if not re.fullmatch(rf'{_DATE}T{_HM}:00Z', value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _utc(value):
    _require(_matches(_UTC, value))
    return datetime.fromisoformat(value)


def select_frame(raw, scope, cursor=None):
    """Reject any incomplete/ambiguous catalog; select one actual capture."""
    _require(cursor is None or (type(cursor) is str and valid_cursor(cursor)))
    catalog = _decode(raw)
    _keys(catalog, {'version', 'complete', 'client_id', 'machine_id', 'frames'})
    _require(_integer(catalog['version'], 1) and catalog['complete'] is True)
    for field, expected in zip(('client_id', 'machine_id'), scope, strict=True):
        _require(_integer(catalog[field], 2**63 - 1) and catalog[field] == expected)
    frames = catalog['frames']
    _require(type(frames) is list and 0 < len(frames) <= MAX_FRAMES)
    by_time = {}
    identities = set()
    for frame in frames:
        _keys(frame, {'frame_id', 'captured_at', 'sha256', 'binding_ids'})
        key = frame['frame_id']
        _require(_matches(_UUID, key) and key not in identities)
        identities.add(key)
        instant = _utc(frame['captured_at'])
        _require(instant not in by_time)
        by_time[instant] = frame
        _require(_matches(_DIGEST, frame['sha256']))
        ids = frame['binding_ids']
        _require(type(ids) is list and 0 < len(ids) <= MAX_BINDINGS)
        _require(all(_integer(i, 2**53 - 1) for i in ids) and len(set(ids)) == len(ids))
    minute = (
        cursor[:16] if cursor is not None else by_time[max(by_time)]['captured_at'][:16]
    )
    return by_time[
        min(t for t, f in by_time.items() if f['captured_at'][:16] == minute)
    ]


def _event_time(value):
    # Compare whole aware seconds and nanoseconds without truncating either clock.
    match = _EVENT.fullmatch(value) if type(value) is str else None
    _require(match is not None)
    base, fraction, offset = match.groups()
    return datetime.fromisoformat(base + offset), int((fraction or '').ljust(9, '0'))


def _text(value, limit):
    # Count UTF-16 code units as in the public consumer; refuse invalid surrogates.
    return (
        type(value) is str
        and len(value) <= limit
        and len(value.encode('utf-16-le')) <= 2 * limit
    )


def _label(value, limit):
    return _text(value, limit) and all(category(ch) not in {'Cc', 'Cf'} for ch in value)


def _binding(row, as_of):
    _keys(
        row,
        {
            'binding_id',
            'binding_active',
            'display_name',
            'unit',
            'state',
            'numberText',
            'booleanValue',
            'textValue',
            'event_time_candidate',
        },
    )
    _require(
        _integer(row['binding_id'], 2**53 - 1) and type(row['binding_active']) is bool
    )
    name = row['display_name']
    _require(
        _label(name, 255)
        and re.search(r'[^\s\ufeff]', name)
        and _label(row['unit'], 32)
    )
    number, boolean, text = row['numberText'], row['booleanValue'], row['textValue']
    _require(number is None or (_text(number, 128) and _matches(_NUMBER, number)))
    _require(boolean is None or type(boolean) is bool)
    _require(text is None or _text(text, 4096))
    count = sum(v is not None for v in (number, boolean, text))
    if row['state'] == 'NO_DATA':
        _require(count == 0 and row['event_time_candidate'] is None)
    else:
        _require(row['state'] == 'RECORDED' and row['binding_active'] and count <= 1)
        _require(_event_time(row['event_time_candidate']) <= as_of)
    return row['binding_id']


def checked_frame(raw, frame):
    """Return the original bytes only when bound to the selected descriptor."""
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES)
    _require(hashlib.sha256(raw).hexdigest() == frame['sha256'])
    doc = _decode(raw)
    _keys(doc, {'mode', 'is_live', 'state', 'recording', 'sensors'})
    _require(
        doc['mode'] == 'RECORDED_REPLAY'
        and doc['is_live'] is False
        and doc['state'] == 'SNAPSHOT'
    )
    recording = doc['recording']
    _keys(
        recording,
        {
            'replay_as_of',
            'run_id',
            'source_ref',
            'producer_ref',
            'mapping_basis',
            'historical_mapping_verified',
            'mapping_observed_at',
        },
    )
    _require(
        recording['replay_as_of'] == frame['captured_at']
        and _matches(_UUID, recording['run_id'])
    )
    _require(
        _matches(_REF, recording['source_ref'])
        and _matches(_REF, recording['producer_ref'])
    )
    _require(
        recording['mapping_basis'] == 'LOCAL_AT_ADMISSION'
        and recording['historical_mapping_verified'] is False
    )
    _utc(recording['mapping_observed_at'])
    as_of = _event_time(frame['captured_at'])
    rows = doc['sensors']
    expected = frame['binding_ids']
    _require(type(rows) is list and len(rows) == len(expected))
    _require({_binding(row, as_of) for row in rows} == set(expected))
    return raw
