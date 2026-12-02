"""Read one operator-pinned, immutable Foundry recording; no disk/DB/cache IO."""

import asyncio
import hashlib
import json
import math
import re
from dataclasses import asdict
from datetime import datetime
from urllib.parse import quote

import httpx
from asgiref.sync import async_to_sync

from integration_state.palantir_transport import (
    ENV_SECRET_REFERENCE,
    ONTOLOGY_READ_SCOPE,
    environment_credentials,
)
from machine_health import recorded_snapshot as recorded

SELECTOR_ENV = 'AIMMS_FOUNDRY_REPLAY_SELECTOR'
# This reader and its OAuth credentials are pinned to the verified dev ontology;
# changes to a live connector's editable configuration cannot retarget them.
_ORIGIN = 'https://equaai.palantirfoundry.com'
_OBJECT = (
    f'{_ORIGIN}/api/v2/ontologies/ontology-6789446c-df42-4425-9c4f-cd31b4f84c54'
    '/objects/com.palantir.ontology.recordedReplaySnapshot'
)
_MAX_CONFIG = 8192
_MAX_BODY = 65_536
_MAX_WIRE = 196_608
_MAX_TOKEN = 16_384
_DEADLINE_SECONDS = 8
_EPOCH = datetime.fromisoformat('1970-01-01T00:00:00Z')
_DECIMAL_ID = re.compile(r'[1-9][0-9]{0,18}')
_RID_SUFFIX = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
_KEY_FIELDS = (
    'representationVersion',
    'generationId',
    'sourceEnvironment',
    'feedId',
    'clientId',
    'machineId',
    'machineKey',
    'machineIncarnation',
    'replayRunId',
    'replayAsOf',
    'windowStartMs',
    'windowEndMs',
)
_WIRE = (
    'snapshotKey',
    *_KEY_FIELDS,
    'sourceRefsJson',
    'payloadSchema',
    'sensorCount',
    'payloadBytes',
    'payloadSha256',
)
_JSON_FIELDS = {
    'feedId': 'feed_id',
    'sourceEnvironment': 'source_environment',
    'machineKey': 'machine_key',
    'replayRunId': 'replay_run_id',
    'replayAsOf': 'replay_as_of',
    'payloadSchema': 'schema_version',
}
_REQUIRED_SENSOR_KEYS = {
    'binding_id',
    'source_id',
    'external_key',
    'binding_active',
    'binding_key',
    'display_name',
    'unit',
    'reading_id',
    'display_state',
    'value_type',
    'display_number_value',
    'display_boolean_value',
    'display_text_value',
    'event_time_candidate',
}
_OPTIONAL_SENSOR_KEYS = {
    'display_group',
    'has_configured_limits',
    'normalization_kind',
    'mapping_version',
    'time_basis',
    'unit_status',
    'source_quality',
    'staleness_status',
}
_VALUE_FIELDS = {
    'number': 'display_number_value',
    'boolean': 'display_boolean_value',
    'text': 'display_text_value',
}


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _id(value):
    recorded._require(recorded._matches(_DECIMAL_ID, value))
    result = int(value)
    recorded._require(0 < result < 2**63)
    return result


def _time_ms(stamp):
    delta = recorded._utc(stamp) - _EPOCH
    recorded._require(delta.microseconds % 1000 == 0)
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _check_source_refs(raw):
    recorded._require(type(raw) is str and len(raw.encode('utf-8')) <= 4096)
    refs = recorded._decode(raw.encode('utf-8'))
    roles = ('payload', 'window', 'manifest', 'bindings')
    recorded._require(type(refs) is list and len(refs) == len(roles))
    for ref, role in zip(refs, roles, strict=True):
        recorded._require(type(ref) is list and len(ref) == 3 and ref[0] == role)
        for rid, kind in zip(ref[1:], ('dataset', 'transaction'), strict=True):
            recorded._require(
                type(rid) is str
                and re.fullmatch(rf'ri\.foundry\.main\.{kind}\.{_RID_SUFFIX}', rid)
            )


def selector(raw):
    """Admit only an out-of-band pin, not a key or digest from the HTTP caller."""
    recorded._require(type(raw) is str and 0 < len(raw) <= _MAX_CONFIG)
    wire = raw.encode('utf-8')
    recorded._require(len(wire) <= _MAX_CONFIG)
    config = recorded._decode(wire)
    recorded._keys(config, {*_WIRE, 'nativeSourceId'})
    recorded._require(
        config['representationVersion'] == 'cedar-creek-dev-snapshot-v1'
        and config['payloadSchema'] == 'telemetry-replay-snapshot-v1'
        and recorded._matches(recorded._UUID, config['machineIncarnation'])
        and recorded._matches(recorded._UUID, config['replayRunId'])
        and recorded._matches(recorded._DIGEST, config['payloadSha256'])
        and recorded._integer(config['payloadBytes'], _MAX_BODY)
        and recorded._integer(config['sensorCount'], recorded.MAX_BINDINGS)
        and recorded._integer(config['nativeSourceId'], 2**63 - 1)
    )
    for field in ('generationId', 'sourceEnvironment', 'feedId', 'machineKey'):
        value = config[field]
        recorded._require(recorded._label(value, 256) and bool(value.strip()))
    _check_source_refs(config['sourceRefsJson'])
    ids = ('clientId', 'machineId', 'windowStartMs', 'windowEndMs')
    coordinates = {field: _id(config[field]) for field in ids}
    recorded._require(
        coordinates['windowStartMs']
        < coordinates['windowEndMs']
        == _time_ms(config['replayAsOf'])
    )
    key = hashlib.sha256(
        _encoded([coordinates.get(key, config[key]) for key in _KEY_FIELDS])
    ).hexdigest()
    recorded._require(config['snapshotKey'] == key)
    return config


async def _read(client, method, url, limit, **kwargs):
    async with client.stream(method, url, **kwargs) as response:
        recorded._require(
            response.status_code == 200
            and response.headers.get('Content-Encoding', 'identity') == 'identity'
        )
        length = response.headers.get('Content-Length')
        if length is not None:
            recorded._require(_id(length) <= limit)
        body = bytearray()
        async for part in response.aiter_bytes(chunk_size=8192):
            recorded._require(len(body) + len(part) <= limit)
            body.extend(part)
        recorded._require(length is None or len(body) == int(length))
    result = recorded._decode(bytes(body))
    recorded._require(type(result) is dict)
    return result


async def _fetch(key, credentials):
    # The absolute wall deadline covers both requests and a slow-trickle body.
    async with (
        asyncio.timeout(_DEADLINE_SECONDS),
        httpx.AsyncClient(
            timeout=4,
            verify=True,
            trust_env=False,
            follow_redirects=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as client,
    ):
        # Reuse the deployment's existing service identity and least read scope.
        reply = await _read(
            client,
            'POST',
            f'{_ORIGIN}/multipass/api/oauth2/token',
            _MAX_TOKEN,
            data={'grant_type': 'client_credentials', 'scope': ONTOLOGY_READ_SCOPE},
            auth=httpx.BasicAuth(
                quote(credentials['client_id'], safe=''),
                quote(credentials['client_secret'], safe=''),
            ),
        )
        token = reply.get('access_token')
        scope = reply.get('scope')
        recorded._require(
            type(token) is str
            and re.fullmatch(r'[\x21-\x7e]{1,8192}', token)
            and str(reply.get('token_type', '')).lower() == 'bearer'
            and (
                scope is None
                or (type(scope) is str and set(scope.split()) == {ONTOLOGY_READ_SCOPE})
            )
        )
        return await _read(
            client,
            'GET',
            f'{_OBJECT}/{key}',
            _MAX_WIRE,
            params={'select': ','.join((*_WIRE, 'payloadJson'))},
            headers={'Authorization': f'Bearer {token}'},
        )


def fetch(key):
    """Get exactly one immutable object using the existing service principal."""
    recorded._require(recorded._matches(recorded._DIGEST, key))
    credentials = environment_credentials(ENV_SECRET_REFERENCE)
    return async_to_sync(_fetch)(key, asdict(credentials))


class _Number(str):
    """An original JSON number spelling, distinct from a quoted JSON string."""


class _Integer(_Number):
    """A number whose JSON token was an integer, for typed identity fields."""


def _unique(pairs):
    doc = dict(pairs)
    recorded._require(len(doc) == len(pairs))
    return doc


def _reject_constant(_):
    raise ValueError('Invalid recording number')


def _sensor_id(v):
    recorded._require(type(v) is _Integer)
    return _id(str(v))


def _decode_sensor(raw, expected, as_of):
    recorded._require(
        type(raw) is dict
        and raw.keys() >= _REQUIRED_SENSOR_KEYS
        and raw.keys() <= _REQUIRED_SENSOR_KEYS | _OPTIONAL_SENSOR_KEYS
    )
    binding = _sensor_id(raw['binding_id'])
    recorded._require(
        recorded._label(raw['binding_key'], 256)
        and bool(raw['binding_key'].strip())
        and recorded._label(raw['external_key'], 256)
        and bool(raw['external_key'].strip())
        and type(raw['binding_active']) is bool
        and expected.get(binding)
        == (_sensor_id(raw['source_id']), raw['external_key'], raw['binding_active'])
    )
    state = raw['display_state']
    kind = raw['value_type']
    slots = {name: raw[field] for name, field in _VALUE_FIELDS.items()}
    populated = [name for name, val in slots.items() if val is not None]
    event, reading = raw['event_time_candidate'], raw['reading_id']
    if not populated:
        recorded._require(
            (state == 'NO_DATA_IN_REPLAY_WINDOW' and raw['binding_active'] is True)
            or (state == 'INACTIVE_CONFIG' and raw['binding_active'] is False)
        )
        recorded._require(event is None and reading is None and kind is None)
        ui_state = 'NO_DATA'
    else:
        recorded._require(
            populated == [kind]
            and state == f'RECORDED_{kind.upper()}_QUALITY_UNKNOWN'
            and recorded._label(reading, 256)
            and bool(reading.strip())
        )
        if kind == 'number':
            token = slots['number']
            recorded._require(
                type(token) in (_Number, _Integer)
                and len(token) <= 128
                and recorded._NUMBER.fullmatch(token)
                and math.isfinite(float(token))
            )
            slots['number'] = str(token)
        ui_state = 'RECORDED'
    row = {
        'binding_id': binding,
        'binding_active': raw['binding_active'],
        'display_name': raw['display_name'],
        'unit': raw['unit'],
        'state': ui_state,
        'numberText': slots['number'],
        'booleanValue': slots['boolean'],
        'textValue': slots['text'],
        'event_time_candidate': event,
    }
    recorded._binding(row, as_of)
    return row


def project(config, foundry, bindings):
    """Verify pinned wire bytes and the independent native roster before rendering."""
    recorded._require(
        foundry.get('__primaryKey') == config['snapshotKey']
        and all(
            type(foundry.get(field)) is type(config[field])
            and foundry[field] == config[field]
            for field in _WIRE
        )
    )
    raw = foundry.get('payloadJson')
    recorded._require(type(raw) is str and 0 < len(raw) <= _MAX_BODY)
    payload = raw.encode('utf-8')
    recorded._require(
        len(payload) == config['payloadBytes']
        and hashlib.sha256(payload).hexdigest() == config['payloadSha256']
    )
    doc = json.loads(
        raw,
        parse_int=_Integer,
        parse_float=_Number,
        parse_constant=_reject_constant,
        object_pairs_hook=_unique,
    )
    recorded._keys(
        doc,
        {
            *_JSON_FIELDS.values(),
            'mode',
            'is_live',
            'client_id',
            'machine_id',
            'sensors',
        },
    )
    recorded._require(
        doc['mode'] == 'RECORDED_REPLAY'
        and doc['is_live'] is False
        and all(
            type(doc[k]) is str and doc[k] == config[f] for f, k in _JSON_FIELDS.items()
        )
        and str(_sensor_id(doc['client_id'])) == config['clientId']
        and str(_sensor_id(doc['machine_id'])) == config['machineId']
    )
    as_of = recorded._event_time(config['replayAsOf'])
    sensors = doc['sensors']
    recorded._require(
        type(sensors) is list and len(sensors) == len(bindings) == config['sensorCount']
    )
    rows = [_decode_sensor(sensor, bindings, as_of) for sensor in sensors]
    recorded._require({row['binding_id'] for row in rows} == bindings.keys())
    recorded._require(len({sensor['binding_key'] for sensor in sensors}) == len(rows))
    rendered = _encoded({
        'mode': 'RECORDED_REPLAY',
        'is_live': False,
        'state': 'SNAPSHOT',
        'recording': {
            'origin': 'FOUNDRY_DIRECT_V1',
            'run_id': config['replayRunId'],
            'replay_as_of': config['replayAsOf'],
        },
        'sensors': rows,
    })
    recorded._require(len(rendered) <= recorded.MAX_BYTES)
    return rendered
