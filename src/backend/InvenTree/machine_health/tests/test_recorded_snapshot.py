"""Synthetic application-contract fixtures; no provider or Django dependency."""

import hashlib
import json
from copy import deepcopy
from unittest import TestCase

CAPTURE = '2026-04-12T18:30:45.123456Z'
FRAME = '018f6b2a-7c4d-7e89-9a0b-1c2d3e4f5a6c'


def snapshot():
    """Build a capture with a sample and both active and inactive inventory gaps."""
    missing = {
        'binding_active': True,
        'state': 'NO_DATA',
        'numberText': None,
        'booleanValue': None,
        'textValue': None,
        'event_time_candidate': None,
    }
    return {
        'mode': 'RECORDED_REPLAY',
        'is_live': False,
        'state': 'SNAPSHOT',
        'recording': {
            'replay_as_of': CAPTURE,
            'run_id': '018f6b2a-7c4d-7e89-9a0b-1c2d3e4f5a6b',
            'source_ref': '9007199254740993123456789012345',
            'producer_ref': '1844674407370955161798765432109',
            'mapping_basis': 'LOCAL_AT_ADMISSION',
            'historical_mapping_verified': False,
            'mapping_observed_at': '2026-04-13T09:15:22.654321Z',
        },
        'sensors': [
            {
                **missing,
                'binding_id': 201,
                'display_name': 'Recorded discharge pressure',
                'unit': 'kPa',
                'state': 'RECORDED',
                'numberText': '9007199254740993.012300',
                'event_time_candidate': '2026-04-12T13:30:44.123456-05:00',
            },
            {
                **missing,
                'binding_id': 208,
                'display_name': 'Unobserved active point',
                'unit': '',
            },
            {
                **missing,
                'binding_id': 209,
                'display_name': 'Inactive inventory point',
                'unit': '',
                'binding_active': False,
            },
        ],
    }


def encoded(obj):
    """Encode the fixture as UTF-8 JSON without escaping its display labels."""
    return json.dumps(obj, ensure_ascii=False).encode('utf-8')


def descriptor(raw):
    """Bind the supplied bytes to the fixture capture time and expected inventory."""
    return {
        'frame_id': FRAME,
        'captured_at': CAPTURE,
        'sha256': hashlib.sha256(raw).hexdigest(),
        'binding_ids': [201, 208, 209],
    }


class MemorySource:
    """Serve synthetic catalog and frame bytes while recording scoped reads."""

    def __init__(self, scope):
        """Seed one matching frame in the given client and machine scope."""
        self.body = encoded(snapshot())
        self.index = {
            'version': 1,
            'complete': True,
            'client_id': scope[0],
            'machine_id': scope[1],
            'frames': [descriptor(self.body)],
        }
        self.calls = []

    def catalog(self, scope, max_bytes):
        """Record the catalog read and encode the current index."""
        self.calls.append(('catalog', scope, max_bytes))
        return encoded(self.index)

    def frame(self, scope, frame_id, max_bytes):
        """Record the requested frame identity and return the installed body."""
        self.calls.append(('frame', scope, frame_id, max_bytes))
        return self.body


class CatalogContract(TestCase):
    """Check selection against the whole catalog, not a plausible descriptor alone."""

    def test_selector_requires_an_exact_utc_minute(self):
        """An offset clock or nonzero seconds must not select a plausible but wrong frame."""
        from machine_health import recorded_snapshot as recorded

        scope = (1, 2)
        index = MemorySource(scope).index
        late = index['frames'][0]
        early = dict(
            late, frame_id=FRAME[:-1] + '0', captured_at='2026-04-12T17:30:22Z'
        )
        raw = encoded(dict(index, frames=[late, early]))
        self.assertEqual(
            recorded.select_frame(raw, scope, '2026-04-12T17:30:00Z'), early
        )
        self.assertEqual(
            recorded.select_frame(raw, scope, '2026-04-12T18:30:00Z'), late
        )
        for cursor in ('2026-04-12T18:30:00+01:00', '2026-04-12T18:30:59Z'):
            with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                recorded.select_frame(raw, scope, cursor)

    def test_only_complete_scoped_bounded_unambiguous_catalogs_select(self):
        """Reject malformed catalog bytes and ambiguous inventories; admit exact limits."""
        from machine_health import recorded_snapshot as recorded

        scope = (1, 1)
        index = MemorySource(scope).index
        frame = index['frames'][0]
        raw = encoded(index)
        variants = {
            'mutable': bytearray(raw),
            'text-not-bytes': raw.decode(),
            'oversize': raw.ljust(1048577),
            'utf16': raw.decode().encode('utf-16'),
            'bad-utf8': b'\xff',
            'duplicate-key': raw.replace(
                b'"version": 1', b'"version": 8, "version": 1'
            ),
            'nan': raw.replace(b'"version": 1', b'"version": NaN'),
            'deep': b'[' * 4000 + b']' * 4000,
        }
        for key, values in {
            'version': [True, 2, 1.0],
            'complete': [False, 1],
            'client_id': [True, 2],
            'machine_id': [True, '1', 2],
            'extra': ['private'],
            'frames': [
                [],
                [frame, frame],
                [frame, dict(frame, frame_id=FRAME[:-1] + '0')],
            ],
        }.items():
            for i, value in enumerate(values):
                variants[f'{key}-{i}'] = encoded(dict(index, **{key: value}))
        for key, values in {
            'captured_at': [
                '2026-02-29T12:00:00Z',
                '2026-02-28T24:00:00Z',
                '2026-04-12T18:30:45+00:00',
                '2026-04-12T18:30:45.1234567Z',
            ],
            'frame_id': [FRAME.upper(), FRAME.replace('-', '')],
            'sha256': ['A' * 64, 'a' * 63],
            'binding_ids': [
                [True],
                ['2'],
                [0],
                [2**53],
                [],
                [1, 1],
                list(range(1, 514)),
            ],
            'unknown': [False],
        }.items():
            for i, value in enumerate(values):
                variants[f'frame-{key}-{i}'] = encoded(
                    dict(index, frames=[dict(frame, **{key: value})])
                )
        # Make every frame valid and distinct, isolating the frame-count bound.
        frames = [
            dict(
                frame,
                frame_id=f'00000000-0000-0000-0000-{i:012x}',
                captured_at=f'2026-04-12T18:30:45.{i:06}Z',
            )
            for i in range(121)
        ]
        variants['too-many'] = encoded(dict(index, frames=frames))
        for field in index:
            copy = deepcopy(index)
            del copy[field]
            variants[f'absent-{field}'] = encoded(copy)
        for name, payload in variants.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                recorded.select_frame(payload, scope)
        self.assertEqual(recorded.select_frame(raw.ljust(1048576), scope), frame)
        self.assertEqual(
            recorded.select_frame(encoded(dict(index, frames=frames[:120])), scope),
            frames[0],
        )


class FrameContract(TestCase):
    """Check the public capture contract against digest-matched source bytes."""

    def test_exact_public_schema_and_no_incompatible_observations(self):
        """Refuse malformed shapes, contradictory observations and out-of-window times."""
        from machine_health import recorded_snapshot as recorded

        doc = snapshot()
        variants = {}

        def altered(section, changes, remove=None):
            copy = deepcopy(doc)
            obj = {
                'root': copy,
                'record': copy['recording'],
                'row': copy['sensors'][0],
                'missing': copy['sensors'][1],
            }[section]
            obj.update(changes)
            if remove:
                del obj[remove]
            return json.dumps(copy).encode('ascii')

        for section, fields in {
            'root': {
                'mode': ['LIVE'],
                'is_live': [0, True],
                'state': ['EMPTY'],
                'extra': ['private'],
            },
            'record': {
                'run_id': [FRAME.upper(), 1],
                'source_ref': ['0', 1, '01', '1' * 129],
                'producer_ref': ['-1', '1e2'],
                'mapping_basis': ['CURRENT'],
                'historical_mapping_verified': [0, True],
                'extra': ['private'],
                'mapping_observed_at': [
                    '2026-02-31T01:01:01Z',
                    '2026-01-01T00:00:00+00:00',
                ],
            },
            'row': {
                'binding_id': [True, '201', [201]],
                'extra': ['private'],
                'state': ['LIVE'],
                'binding_active': [0],
                'display_name': [None, '  ', 'n' * 256, '\ud800'],
                'unit': [False, 'x' * 33],
                'textValue': [False, 'double-value', 'x' * 4097],
                'booleanValue': [0, False],
                'numberText': [
                    12,
                    '',
                    '+1',
                    '01',
                    'NaN',
                    'Infinity',
                    '.5',
                    '-1.',
                    ' 1',
                    '\u0661',
                    '1e12345',
                    '1' * 129,
                ],
                'event_time_candidate': [
                    None,
                    '2026-02-29T00:00:00Z',
                    '2026-04-12T13:30:44',
                    '2026-04-12 13:30:44Z',
                    '2026-04-12T18:30:45.123456001Z',
                    '2026-04-12T13:30:44.0000000001Z',
                    '2026-04-12T13:30:44+00:62',
                    '2026-04-12T13:30:44+2400',
                ],
            },
            'missing': {
                'event_time_candidate': [CAPTURE],
                'booleanValue': [False],
                'numberText': ['0'],
                'textValue': [''],
            },
        }.items():
            for field, values in fields.items():
                for i, value in enumerate(values):
                    variants[f'{section}-{field}-{i}'] = altered(
                        section, {field: value}
                    )
        for section, obj in (
            ('root', doc),
            ('record', doc['recording']),
            ('row', doc['sensors'][0]),
        ):
            for field in obj:
                variants[f'absent-{section}-{field}'] = altered(
                    section, {}, remove=field
                )
        variants['duplicate-json-key'] = encoded(doc).replace(
            b'"binding_id": 201', b'"binding_id": 99, "binding_id": 201'
        )
        variants['raw-infinity'] = encoded(doc).replace(
            b'"numberText": null', b'"numberText": Infinity'
        )
        for label, raw in variants.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                recorded.checked_frame(raw, descriptor(raw))

    def test_scalar_and_clock_spellings_survive_without_fill_or_rounding(self):
        """Preserve distinct scalar spellings and exact event clocks in a large frame."""
        from machine_health import recorded_snapshot as recorded

        doc = snapshot()
        row = doc['sensors'][0]
        for i, (field, value) in enumerate(
            (
                ('numberText', '-0'),
                ('numberText', '1.2300e-002'),
                ('booleanValue', False),
                ('textValue', ' '),
                ('textValue', ''),
                ('textValue', None),
            ),
            300,
        ):
            doc['sensors'].append(
                dict(
                    row,
                    binding_id=i,
                    numberText=None,
                    binding_active=True,
                    event_time_candidate='2026-04-12T13:30:45.123456000-0500',
                )
                | {field: value}
            )
        for i in range(400, 480):
            doc['sensors'].append(dict(row, binding_id=i))
        raw = encoded(doc)
        self.assertGreater(len(raw), 16384)
        frame = dict(
            descriptor(raw),
            binding_ids=[201, 208, 209, *range(300, 306), *range(400, 480)],
        )
        self.assertIs(recorded.checked_frame(raw, frame), raw)

    def test_consumer_blank_name_and_utf16_limits(self):
        """Reject blank names and measure non-BMP labels in consumer code units."""
        from machine_health import recorded_snapshot as recorded

        for name, accept in (
            ('\ufeff \ufeff', False),
            ('x' + '🌱' * 127, True),
            ('🌱' * 128, False),
        ):
            doc = snapshot()
            doc['sensors'][0]['display_name'] = name
            raw = encoded(doc)
            with self.subTest(accept=accept, name_length=len(name)):
                if accept:
                    self.assertIs(recorded.checked_frame(raw, descriptor(raw)), raw)
                else:
                    with self.assertRaises(ValueError):
                        recorded.checked_frame(raw, descriptor(raw))
