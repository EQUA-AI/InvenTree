"""Exercise the native recorded GET against a synthetic Foundry v2 wire peer."""

import asyncio
import hashlib
import json
import os
import re
from secrets import token_urlsafe
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

import httpx
from asgiref.sync import sync_to_async

from assets.health_models import HealthSource, MachineSignalBinding
from assets.models import AssetMachine, Client, ClientScopeGrant
from common.models import InvenTreeSetting
from machine_health import foundry_recorded, replay_read_api
from users.models import RuleSet

_CAPTURE = '2031-02-03T04:05:06.123Z'
_EVENT = '2031-02-03T05:05:06.122999999+01:00'
_RUN = '00000000-0000-4000-8000-000000000010'
_SELECTOR = 'AIMMS_FOUNDRY_REPLAY_SELECTOR'
_DIGEST_KEYS = (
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


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


@override_settings(
    AIMMS_REPLAY_TELEMETRY_READ_ENABLED=True,
    AIMMS_MAINTENANCE_SCOPE_RESOLVER='tasks.scope.granted_client_scope_resolver',
    AIMMS_SINGLE_SITE_CLIENT_CODE='snapshot-missing-fallback',
)
class FoundryRecordedGET(TestCase):
    """Wrap only HTTP transport; scope, binding metadata and renderer are native."""

    @classmethod
    def setUpTestData(cls):
        """Create one native Work viewer, one active machine and five bindings."""
        cls.password = token_urlsafe(32)
        cls.viewer = get_user_model().objects.create_user(
            'foundry-replay-fixture', password=cls.password
        )
        group = Group.objects.create(name='Foundry replay fixture')
        cls.viewer.groups.add(group)
        RuleSet.objects.update_or_create(
            group=group, name='work_order', defaults={'can_view': True}
        )
        cls.tenant = Client.objects.create(name='Wire tenant', code='wire-tenant')
        cls.machine = AssetMachine.objects.create(
            name='Wire pump', client=cls.tenant, active=True
        )
        cls.grant = ClientScopeGrant.objects.create(user=cls.viewer, client=cls.tenant)
        cls.health_source = HealthSource.objects.create(
            name='Wire source', source_type='OTHER', client=cls.tenant
        )
        cls.bindings = [
            MachineSignalBinding.objects.create(
                machine=cls.machine,
                source=cls.health_source,
                external_key=f'wire:{i}',
                display_name='Current label',
                unit='current',
                active=i != 4,
            )
            for i in range(5)
        ]

    def setUp(self):
        """Use the native session and one mutable synthetic provider per test."""
        for key in ('LOGIN_ENFORCE_MFA', 'SERVER_RESTART_REQUIRED'):
            InvenTreeSetting.set_setting(key, False)
        cache.clear()
        self.assertTrue(
            self.client.login(username=self.viewer.username, password=self.password)
        )
        self.url = reverse(
            'machine-health-recorded-replay', kwargs={'pk': self.machine.pk}
        )
        self.calls = []
        self.status = 200
        self.on_fetch = None
        self.body_override = None
        self.stream_override = None
        refs = [
            [
                r,
                f'ri.foundry.main.dataset.00000000-0000-4000-8000-{i:012d}',
                f'ri.foundry.main.transaction.00000000-0000-4000-8000-{i:012d}',
            ]
            for i, r in enumerate(('payload', 'window', 'manifest', 'bindings'), 1)
        ]
        self.row = {
            'representationVersion': 'cedar-creek-dev-snapshot-v1',
            'generationId': 'wire:fixture',
            'sourceEnvironment': 'wire-lab',
            'feedId': 'wire-recorded',
            'clientId': str(self.tenant.pk),
            'machineId': str(self.machine.pk),
            'machineKey': f'wire:machine:{self.machine.pk}',
            'machineIncarnation': str(self.machine.uuid),
            'replayRunId': _RUN,
            'replayAsOf': _CAPTURE,
            'windowStartMs': '1927854306123',
            'windowEndMs': '1927857906123',
            'payloadSchema': 'telemetry-replay-snapshot-v1',
            'sensorCount': 5,
            'sourceRefsJson': _json(refs),
        }
        coords = [
            int(self.row[k])
            if k in {'clientId', 'machineId', 'windowStartMs', 'windowEndMs'}
            else self.row[k]
            for k in _DIGEST_KEYS
        ]
        self.row['snapshotKey'] = self.row['__primaryKey'] = _sha(_json(coords))
        shapes = [
            (
                'number',
                '__WIRE_NUMBER__',
                None,
                None,
                'RECORDED_NUMBER_QUALITY_UNKNOWN',
            ),
            ('boolean', None, False, None, 'RECORDED_BOOLEAN_QUALITY_UNKNOWN'),
            ('text', None, None, ' é:Spelling ', 'RECORDED_TEXT_QUALITY_UNKNOWN'),
            (None, None, None, None, 'NO_DATA_IN_REPLAY_WINDOW'),
            (None, None, None, None, 'INACTIVE_CONFIG'),
        ]
        self.payload = {
            'schema_version': self.row['payloadSchema'],
            'mode': 'RECORDED_REPLAY',
            'is_live': False,
            'feed_id': self.row['feedId'],
            'source_environment': self.row['sourceEnvironment'],
            'machine_key': self.row['machineKey'],
            'machine_id': self.machine.pk,
            'client_id': self.tenant.pk,
            'replay_run_id': _RUN,
            'replay_as_of': _CAPTURE,
            'sensors': [
                {
                    'binding_id': b.pk,
                    'source_id': self.health_source.pk,
                    'external_key': b.external_key,
                    'binding_active': b.active,
                    'binding_key': f'wire:binding:{b.pk}',
                    'display_state': state,
                    'value_type': kind,
                    'display_name': f'Historical {i + 1}',
                    'unit': 'm³/h',
                    'reading_id': f'wire:sample:{i}' if kind else None,
                    'display_number_value': number,
                    'display_boolean_value': boolean,
                    'display_text_value': text,
                    'event_time_candidate': _EVENT if kind else None,
                }
                for i, (b, (kind, number, boolean, text, state)) in enumerate(
                    zip(self.bindings, shapes, strict=True)
                )
            ],
        }
        self._pin(self._payload_text())
        self.enterContext(
            patch.object(replay_read_api, '_budget', replay_read_api._ReadBudget())
        )
        make_client = httpx.AsyncClient

        def wire_client(**kwargs):
            self.assertTrue(kwargs['verify'])
            self.assertFalse(kwargs['trust_env'])
            self.assertFalse(kwargs['follow_redirects'])
            return make_client(transport=httpx.MockTransport(self._wire), **kwargs)

        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=wire_client))

    def _payload_text(self):
        return _json(self.payload).replace('"__WIRE_NUMBER__"', '-0.0012300e-04')

    def _pin(self, text):
        self.row.update(
            payloadJson=text, payloadBytes=len(text.encode()), payloadSha256=_sha(text)
        )
        self.selector = {
            k: v
            for k, v in self.row.items()
            if k not in {'payloadJson', '__primaryKey'}
        }
        self.selector['nativeSourceId'] = self.health_source.pk

    async def _wire(self, req):
        self.calls.append((req.method, req.url.path))
        self.assertEqual(req.url.scheme, 'https')
        if req.url.path == '/multipass/api/oauth2/token':
            self.assertEqual(req.method, 'POST')
            self.assertIn(b'api%3Ause-ontologies-read', req.content)
            return httpx.Response(
                200, json={'token_type': 'Bearer', 'access_token': 'fixture-token'}
            )
        self.assertEqual(req.method, 'GET')
        self.assertEqual(
            req.url.path.split('/')[-2:],
            [
                'com.palantir.ontology.recordedReplaySnapshot',
                self.selector['snapshotKey'],
            ],
        )
        self.assertEqual(req.headers['authorization'], 'Bearer fixture-token')
        self.assertEqual(req.headers['accept-encoding'], 'identity')
        if self.on_fetch:
            await sync_to_async(self.on_fetch)()
        if self.status != 200:
            return httpx.Response(
                self.status, json={'operator_detail': 'withheld-wire-error'}
            )
        if self.body_override is not None:
            return httpx.Response(200, content=self.body_override)
        if self.stream_override is not None:
            return httpx.Response(200, stream=self.stream_override)
        return httpx.Response(200, json=self.row)

    def _get(self, query=None):
        with patch.dict(
            os.environ,
            {
                _SELECTOR: _json(self.selector),
                'AIMMS_PALANTIR_CLIENT_ID': 'fixture',
                'AIMMS_PALANTIR_CLIENT_SECRET': 'fixture-secret',
            },
        ):
            return self.client.get(self.url, query or {})

    def test_exact_foundry_read_through_the_native_route(self):
        """Preserve numeric lexemes, boolean false, text and original aware time."""
        reads = set()
        allowed = {
            'auth_user',
            'auth_group',
            'auth_user_groups',
            'auth_permission',
            'auth_group_permissions',
            'auth_user_user_permissions',
            'django_content_type',
            'django_session',
            'users_ruleset',
            'common_inventreesetting',
            'assets_clientscopegrant',
            'assets_client',
            'assets_assetmachine',
            'assets_healthsource',
            'assets_machinesignalbinding',
            'mfa_authenticator',
            'usersessions_usersession',
        }

        def observe(execute, sql, params, many, context):
            self.assertTrue(sql.lstrip().upper().startswith('SELECT '), 'Non-read SQL')
            tables = set(re.findall(r'\b(?:FROM|JOIN)\s+"?(\w+)', sql, re.I))
            self.assertTrue(tables and tables <= allowed, 'Non-metadata query')
            reads.update(tables)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            response = self._get({'cursor': '2031-02-03T04:05:00Z'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        doc = response.json()
        self.assertEqual(
            doc['recording'],
            {'origin': 'FOUNDRY_DIRECT_V1', 'replay_as_of': _CAPTURE, 'run_id': _RUN},
        )
        self.assertEqual(
            [s['binding_id'] for s in doc['sensors']], [b.pk for b in self.bindings]
        )
        self.assertEqual(
            [s['state'] for s in doc['sensors']], ['RECORDED'] * 3 + ['NO_DATA'] * 2
        )
        self.assertEqual(
            [s['event_time_candidate'] for s in doc['sensors']],
            [_EVENT] * 3 + [None] * 2,
        )
        self.assertEqual(
            [s['display_name'] for s in doc['sensors']],
            [f'Historical {i}' for i in range(1, 6)],
        )
        self.assertEqual([s['unit'] for s in doc['sensors']], ['m³/h'] * 5)
        self.assertEqual(doc['sensors'][0]['numberText'], '-0.0012300e-04')
        self.assertFalse(doc['sensors'][1]['booleanValue'])
        self.assertEqual(doc['sensors'][2]['textValue'], ' é:Spelling ')
        self.assertNotIn(b'wire:sample', response.content)
        self.assertNotIn(b'sourceRefs', response.content)
        self.assertIn('assets_machinesignalbinding', reads)
        self.assertEqual([method for method, _ in self.calls], ['POST', 'GET'])

    def test_disabled_and_native_denial_never_open_foundry(self):
        """Do not expose a configured source before native machine authorization."""
        with self.settings(AIMMS_REPLAY_TELEMETRY_READ_ENABLED=False):
            disabled = self._get()
        self.grant.delete()
        denied = self._get()
        self.assertEqual((disabled.status_code, denied.status_code), (404, 404))
        self.assertEqual(disabled.content, denied.content)
        self.assertEqual(self.calls, [])

    def test_masked_absence_denial_failure_and_oversize_are_unavailable(self):
        """A masked or missing object and an untrusted body never describe no data."""
        for status in (302, 403, 404, 429, 500, 200):
            with self.subTest(status=status):
                self.calls.clear()
                self.status = status
                self.body_override = b'x' * 196_609 if status == 200 else None
                response = self._get()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(
                    response.json(), {'detail': 'Replay data unavailable.'}
                )
                self.assertEqual(len(self.calls), 2)

    def test_changed_digest_even_when_row_redeclares_it(self):
        """Neither the exact key nor the fetched row's own digest authorizes new bytes."""
        text = self._payload_text().replace('-0.0012300e-04', '-0.0012301e-04')
        self.row.update(
            payloadJson=text, payloadBytes=len(text.encode()), payloadSha256=_sha(text)
        )
        self.assertEqual(self._get().status_code, 503)
        self.assertEqual(len(self.calls), 2)

    def test_wrong_run_in_envelope_never_discloses_right_payload(self):
        """Even the expected payload bytes do not authorize an unbound row."""
        self.row['replayRunId'] = '00000000-0000-4000-8000-000000000011'
        self.assertEqual(self._get().status_code, 503)
        self.assertEqual(len(self.calls), 2)

    def test_proven_empty_bindings_are_distinct_from_missing_object(self):
        """A full roster can prove no samples without claiming the object is absent."""
        for sensor in self.payload['sensors']:
            sensor.update(
                display_state='NO_DATA_IN_REPLAY_WINDOW'
                if sensor['binding_active']
                else 'INACTIVE_CONFIG',
                value_type=None,
                reading_id=None,
                event_time_candidate=None,
                display_number_value=None,
                display_boolean_value=None,
                display_text_value=None,
            )
        self._pin(self._payload_text())
        frame = self._get()
        self.assertEqual(frame.status_code, 200)
        self.assertEqual(frame.json()['state'], 'SNAPSHOT')
        self.assertEqual([s['state'] for s in frame.json()['sensors']], ['NO_DATA'] * 5)
        self.body_override = b'{}'
        self.assertEqual(self._get().status_code, 503)
        self.assertEqual([m for m, _ in self.calls], ['POST', 'GET', 'POST', 'GET'])

    def test_stream_limit_applies_without_content_length(self):
        """Stop reading at the first overflow and close the owned HTTP stream."""

        class Stream(httpx.AsyncByteStream):
            sent = 0
            closed = False

            async def __aiter__(self):
                for _ in range(32):
                    self.sent += 1
                    yield b' ' * 8192

            async def aclose(self):
                self.closed = True

        stream = self.stream_override = Stream()
        self.assertEqual(self._get().status_code, 503)
        self.assertEqual(stream.sent, 25)
        self.assertTrue(stream.closed)

    def test_single_deadline_cancels_slow_wire_and_closes_stream(self):
        """Exercise async deadline cancellation after the stream actually starts."""

        class Slow(httpx.AsyncByteStream):
            started = False
            closed = False

            async def __aiter__(self):
                self.started = True
                yield b'{'
                await asyncio.sleep(10)
                yield b'}'

            async def aclose(self):
                self.closed = True

        stream = self.stream_override = Slow()
        with patch.object(foundry_recorded, '_DEADLINE_SECONDS', 0.25):
            response = self._get()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(stream.started and stream.closed)

    def test_malformed_or_incomplete_pinned_payload_is_unavailable(self):
        """Pinning cannot substitute for validating the producer shape and whole roster."""
        original = self._payload_text()
        bid = self.bindings[0].pk
        for index, text in enumerate((
            original.replace(
                '"mode":"RECORDED_REPLAY"',
                '"mode":"RECORDED_REPLAY","mode":"RECORDED_REPLAY"',
            ),
            original.replace(
                f'"binding_id":{bid}', f'"binding_id":{self.bindings[1].pk}', 1
            ),
            original.replace('-0.0012300e-04', '1e9999'),
            original.replace(_EVENT, '2031-02-03T05:05:06.123000001+01:00', 1),
            original.replace(_EVENT, '2031-02-03T05:05:06.122999999', 1),
            original.replace(
                '"display_boolean_value":false', '"display_boolean_value":"false"', 1
            ),
            original.replace(
                '"display_state":"NO_DATA_IN_REPLAY_WINDOW"',
                '"display_state":"ORDERING_CONFLICT"',
            ),
        )):
            with self.subTest(case=index):
                self.assertNotEqual(text, original)
                self._pin(text)
                self.calls.clear()
                self.assertEqual(self._get().status_code, 503)
                self.assertEqual(len(self.calls), 2)

    def test_unselected_minute_and_incarnation_do_not_open_foundry(self):
        """The caller cannot widen or choose any other native source selector."""
        self.assertEqual(self._get({'cursor': '2031-02-03T04:06:00Z'}).status_code, 503)
        AssetMachine.objects.filter(pk=self.machine.pk).update(
            uuid='00000000-0000-4000-8000-000000000123'
        )
        self.assertEqual(self._get().status_code, 503)
        self.assertEqual(self.calls, [])

    def test_binding_remap_during_capture_withholds_all_values(self):
        """Recheck independent native bindings after source work, before emission."""

        def remap():
            MachineSignalBinding.objects.filter(pk=self.bindings[0].pk).update(
                external_key='other-fixture-tag'
            )

        self.on_fetch = remap
        response = self._get()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn(b'Historical', response.content)

    def test_grant_revoked_during_capture_is_still_native_denial(self):
        """A source result never authorizes another metadata read after revocation."""
        self.on_fetch = self.grant.delete
        with patch.object(
            replay_read_api,
            '_binding_inventory',
            wraps=replay_read_api._binding_inventory,
        ) as inventory:
            response = self._get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn(b'Historical', response.content)
        self.assertEqual(inventory.call_count, 1)

    def test_revocation_in_final_metadata_read_is_checked_before_emission(self):
        """Sequential fences cover revocation inside the last native inventory read."""
        native_inventory = replay_read_api._binding_inventory
        calls = 0

        def observe(*args):
            nonlocal calls
            calls += 1
            result = native_inventory(*args)
            if calls == 2:
                self.grant.delete()
            return result

        with patch.object(replay_read_api, '_binding_inventory', side_effect=observe):
            response = self._get()
        self.assertEqual(calls, 2)
        self.assertEqual((len(self.calls), response.status_code), (2, 404))
        self.assertNotIn(b'Historical', response.content)

    def test_grant_revoked_on_foundry_failure_is_still_native_denial(self):
        """A failure still rechecks authority and withholds upstream diagnostics."""
        self.on_fetch = self.grant.delete
        self.status = 404
        response = self._get()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn(b'withheld-wire-error', response.content)
