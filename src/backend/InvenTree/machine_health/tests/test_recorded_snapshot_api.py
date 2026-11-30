"""Recorded GET over native credentials, scope and the real replay route."""

import re
from contextvars import copy_context
from datetime import timedelta
from secrets import token_urlsafe
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from oauth2_provider.models import get_access_token_model

from assets.models import AssetMachine, Client, ClientScopeGrant
from common.models import InvenTreeSetting
from InvenTree.backends import InvenTreeMaintenanceModeBackend
from machine_health import replay_read_api as api
from machine_health.replay_read_api import ReplayReadView
from machine_health.tests.test_recorded_snapshot import (
    FRAME,
    MemorySource,
    descriptor,
    encoded,
    snapshot,
)
from users.models import RuleSet
from users.oauth2_scopes import get_granular_scope


@override_settings(
    AIMMS_REPLAY_TELEMETRY_READ_ENABLED=True,
    AIMMS_MAINTENANCE_SCOPE_RESOLVER='tasks.scope.granted_client_scope_resolver',
    AIMMS_SINGLE_SITE_CLIENT_CODE='snapshot-missing-fallback',
)
class SnapshotGET(TestCase):
    """Exercise the recorded endpoint with native credentials and a synthetic source."""

    @classmethod
    def setUpTestData(cls):
        """Grant one ordinary Work viewer access to the fixture machine's client."""
        cls.password = token_urlsafe(32)
        cls.viewer = get_user_model().objects.create_user(
            'snapshot-viewer', password=cls.password
        )
        group = Group.objects.create(name='Snapshot readers')
        cls.viewer.groups.add(group)
        RuleSet.objects.update_or_create(
            group=group, name='work_order', defaults={'can_view': True}
        )
        cls.tenant = Client.objects.create(
            name='Recorded fixture', code='recorded-fixture'
        )
        cls.machine = AssetMachine.objects.create(
            name='Recorded pump', client=cls.tenant, active=True
        )
        ClientScopeGrant.objects.create(user=cls.viewer, client=cls.tenant)

    def setUp(self):
        """Log in through the native session backend and isolate each test's reads."""
        self.assertFalse(InvenTreeMaintenanceModeBackend().get_value())
        InvenTreeSetting.set_setting('LOGIN_ENFORCE_MFA', False)
        cache.clear()
        self.assertTrue(
            self.client.login(username=self.viewer.username, password=self.password)
        )
        self.url = reverse(
            'machine-health-recorded-replay', kwargs={'pk': self.machine.pk}
        )
        self.scope = (self.tenant.pk, self.machine.pk)
        self.source = MemorySource(self.scope)
        self.enterContext(
            patch.object(ReplayReadView, 'source', self.source, create=True)
        )
        # Isolate the real limiter when present. The original positive must also
        # reach HTTP dispatch on the unconfigured pre-implementation view.
        if hasattr(api, '_budget'):
            self.enterContext(patch.object(api, '_budget', api._ReadBudget()))

    def test_session_reads_one_whole_capture_without_operational_sql(self):
        """Return source bytes unchanged using only authority-related SQL reads."""
        tables = set()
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
            'mfa_authenticator',
            'usersessions_usersession',
        }

        def observe(execute, sql, params, many, context):
            self.assertTrue(
                sql.lstrip().upper().startswith('SELECT '), 'Unexpected non-read SQL'
            )
            names = re.findall(r'\b(?:FROM|JOIN)\s+"?(\w+)', sql, re.I)
            self.assertTrue(names and set(names) <= allowed, 'Unexpected table')
            tables.update(names)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(observe):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(response.json(), snapshot())
        self.assertEqual(response.content, self.source.body)
        self.assertIn('assets_assetmachine', tables)
        self.assertEqual(
            self.source.calls,
            [('catalog', self.scope, 1048576), ('frame', self.scope, FRAME, 1048576)],
        )

    def test_one_incompatible_binding_withholds_the_whole_capture(self):
        """Serve exact source bytes or withhold every row before constructing a snapshot response."""
        doc = snapshot()
        rows = doc['sensors']
        sample = rows[0]
        sample.update(display_name='Débit 🌱', unit='m³/h')
        for binding_id, field, value in (
            (301, 'booleanValue', True),
            (302, 'booleanValue', False),
            (303, 'numberText', '0'),
            (304, 'textValue', ''),
            (305, 'textValue', None),
        ):
            rows.append(
                dict(sample, binding_id=binding_id, numberText=None) | {field: value}
            )

        def get_capture():
            self.source.body = encoded(doc)
            self.source.index['frames'] = [
                dict(
                    descriptor(self.source.body),
                    binding_ids=[201, 208, 209, 301, 302, 303, 304, 305],
                )
            ]
            self.source.calls.clear()
            response = self.client.get(self.url)
            self.assertEqual(
                self.source.calls,
                [
                    ('catalog', self.scope, 1048576),
                    ('frame', self.scope, FRAME, 1048576),
                ],
            )
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            return response

        with patch.object(api, 'HttpResponse', wraps=api.HttpResponse) as construct:
            response = get_capture()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, encoded(doc))
            construct.assert_called_once()
            construct.reset_mock()
            for label, row, field, value in (
                ('inactive-recorded', rows[-1], 'binding_active', False),
                ('name-cc', sample, 'display_name', 'Flow\u0085rate'),
                ('name-cf', rows[2], 'display_name', 'Flow\u200drate'),
                ('unit-cc', rows[2], 'unit', 'k\tPa'),
                ('unit-cf', sample, 'unit', 'k\U000e0001Pa'),
            ):
                with self.subTest(label=label), patch.dict(row, {field: value}):
                    response = get_capture()
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(
                        response.json(), {'detail': 'Replay data unavailable.'}
                    )
                    construct.assert_not_called()

    def test_first_whole_frame_in_latest_or_exact_occupied_minute(self):
        """Select the earliest capture in the requested minute, never a neighboring one."""
        bodies = {}
        frames = []
        for i, stamp in enumerate((
            '2026-04-12T18:32:15.000002Z',
            '2026-04-12T18:30:45.123456Z',
            '2026-04-12T18:32:15.000001Z',
            '2026-04-12T18:30:44.123457Z',
        )):
            key = FRAME[:-1] + str(i)
            doc = snapshot()
            doc['recording']['replay_as_of'] = stamp
            doc['sensors'][0]['numberText'] = str(i)
            bodies[key] = encoded(doc)
            frames.append(
                dict(descriptor(bodies[key]), frame_id=key, captured_at=stamp)
            )
        self.source.index['frames'] = frames
        with patch.object(
            self.source, 'frame', side_effect=lambda scope, key, limit: bodies[key]
        ) as read:
            for params, index in (({}, 2), ({'cursor': '2026-04-12T18:30:00Z'}, 3)):
                with self.subTest(params=params):
                    response = self.client.get(self.url, params)
                    self.assertEqual(response.status_code, 200)
                    key = frames[index]['frame_id']
                    self.assertEqual(response.content, bodies[key])
                    read.assert_called_once_with(self.scope, key, 1048576)
                read.reset_mock()
            response = self.client.get(self.url, {'cursor': '2026-04-12T18:31:00Z'})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {'detail': 'Replay data unavailable.'})
            read.assert_not_called()

    def test_invalid_query_is_generic_only_after_authority(self):
        """Reject malformed queries without reading or revealing a denied machine."""
        for query in (
            '?cursor=',
            '?cursor=2026-02-29T00:00:00Z',
            '?cursor=2026-04-12T24:00:00Z',
            '?cursor=2026-04-12T18:30:01Z',
            '?cursor=2026-04-12T18:30:00.0Z',
            '?cursor=2026-04-12T18:30:00%2B00:00',
            '?cursor=x&cursor=y',
            '?provider=other',
            '?format=csv',
        ):
            with self.subTest(query=query):
                response = self.client.get(self.url + query)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'detail': 'Invalid replay query.'})
                self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertFalse(self.source.calls)
        ClientScopeGrant.objects.filter(user=self.viewer, client=self.tenant).delete()
        response = self.client.get(self.url + '?cursor=bad')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'detail': 'Not found.'})
        self.assertFalse(self.source.calls)

    def test_selected_body_must_match_digest_capture_and_complete_inventory(self):
        """Withhold suspect bytes and partial inventories rather than serving a subset."""
        doc = snapshot()
        raw = encoded(doc)
        sensors = doc['sensors']
        variants = {
            'digest-mismatch': (raw + b' ', descriptor(raw)),
            'different-time': (
                raw,
                dict(descriptor(raw), captured_at='2026-04-12T18:30:45Z'),
            ),
            'mutable-body': (bytearray(raw), descriptor(raw)),
            'missing-body': (None, descriptor(raw)),
        }
        for name, payload in {
            'partial': encoded(dict(doc, sensors=sensors[:-1])),
            'empty': encoded(dict(doc, sensors=[])),
            'extra-binding': encoded(
                dict(doc, sensors=[*sensors, dict(sensors[1], binding_id=210)])
            ),
            'duplicate-binding': encoded(dict(doc, sensors=[*sensors, sensors[2]])),
            'oversize': raw.ljust(1048577),
            'invalid-json': b'{',
            'invalid-utf8': b'\xff',
        }.items():
            variants[name] = (payload, descriptor(payload))
        for name, (body, frame) in variants.items():
            self.source.body = body
            self.source.index['frames'] = [frame]
            with self.subTest(name=name):
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(
                    response.json(), {'detail': 'Replay data unavailable.'}
                )
                self.assertEqual(response.headers['Cache-Control'], 'private, no-store')

    def test_withdrawal_during_private_work_withholds_data_and_stops_further_reads(
        self,
    ):
        """Recheck the client grant after each private stage, including source faults."""
        for obj, attr, expected, fail in (
            (self.source, 'catalog', ['catalog'], False),
            (api.recorded, 'select_frame', ['catalog'], False),
            (self.source, 'frame', ['catalog', 'frame'], False),
            (api, 'HttpResponse', ['catalog', 'frame'], False),
            (self.source, 'catalog', ['catalog'], True),
            (self.source, 'frame', ['catalog', 'frame'], True),
        ):
            self.source.calls.clear()
            original = getattr(obj, attr)

            def revoke(*args, original=original, fail=fail, **kwargs):
                result = original(*args, **kwargs)
                ClientScopeGrant.objects.filter(
                    user=self.viewer, client=self.tenant
                ).delete()
                if fail:
                    raise ValueError('private failure')
                return result

            with self.subTest(attr=attr, fail=fail):
                try:
                    with patch.object(obj, attr, side_effect=revoke) as reached:
                        response = self.client.get(self.url)
                finally:
                    ClientScopeGrant.objects.get_or_create(
                        user=self.viewer, client=self.tenant
                    )
                reached.assert_called_once()
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {'detail': 'Not found.'})
                self.assertEqual([c[0] for c in self.source.calls], expected)
        self.assertEqual(self.client.get(self.url).content, self.source.body)

    def test_bearer_scope_is_current_after_source_read(self):
        """Withhold the frame when the presented token loses its Work scope mid-read."""
        word = token_urlsafe(32)
        grant = get_granular_scope('view', 'work_order')
        token = get_access_token_model().objects.create(
            user=self.viewer,
            token=word,
            scope=grant,
            expires=timezone.now() + timedelta(hours=1),
        )
        header = {'HTTP_AUTHORIZATION': 'Bearer ' + word}
        self.assertEqual(self.client.get(self.url, **header).content, self.source.body)
        original = self.source.frame

        def narrow(*args):
            raw = original(*args)
            token.scope = get_granular_scope('view', 'admin')
            token.save(update_fields=['scope'])
            return raw

        with patch.object(self.source, 'frame', side_effect=narrow):
            response = self.client.get(self.url, **header)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'detail': 'Not found.'})
        self.source.calls.clear()
        self.assertEqual(self.client.get(self.url, **header).status_code, 404)
        self.assertFalse(self.source.calls)

    def test_provider_fault_is_generic_not_a_native_denial_or_empty_capture(self):
        """Return the same unavailable response for catalog and frame exceptions."""
        for attr, exc in (
            ('catalog', RuntimeError('synthetic-private')),
            ('frame', api.NotFound()),
        ):
            with (
                self.subTest(attr=attr),
                patch.object(self.source, attr, side_effect=exc) as reached,
            ):
                response = self.client.get(self.url)
                reached.assert_called_once()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(
                    response.json(), {'detail': 'Replay data unavailable.'}
                )
                self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(self.url).content, self.source.body)

    @patch.object(api, 'monotonic', create=True)
    def test_sixty_individual_source_calls_per_rolling_minute(self, clock):
        """Charge catalog and frame calls separately until the oldest call expires."""
        clock.return_value = 1000.0
        self.assertEqual(
            self.client.get(self.url, {'cursor': '2026-04-12T00:00:00Z'}).status_code,
            503,
        )
        for _ in range(29):
            self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(len(self.source.calls), 59)
        for t in (1000.0, 1059.999):
            clock.return_value = t
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json(), {'detail': 'Replay read limit reached.'})
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
            self.assertEqual(len(self.source.calls), 60)
            self.assertEqual(self.source.calls[-1][0], 'catalog')
        clock.return_value = 1060.0
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_only_two_requests_may_own_source_at_once(self):
        """Refuse a third overlapping request and release slots for subsequent reads."""
        original = self.source.frame
        nested = []
        entries = []

        def overlap(*args):
            raw = original(*args)
            entries.append(True)
            if len(entries) <= 2:
                nested.append(copy_context().run(self.client.get, self.url).status_code)
            return raw

        with patch.object(self.source, 'frame', side_effect=overlap):
            self.assertEqual(self.client.get(self.url).content, self.source.body)
        self.assertEqual(nested, [429, 200])
        self.assertEqual([c[0] for c in self.source.calls], ['catalog', 'frame'] * 2)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_withdrawal_during_read_admission_blocks_that_private_read(self):
        """Do not start the reserved read if its client grant has just been withdrawn."""
        allowed = api._budget.allow_read
        for position, expected in ((1, []), (2, ['catalog'])):
            self.source.calls.clear()
            with self.subTest(position=position):

                def reserve(position=position):
                    result = allowed()
                    if gate.call_count == position:
                        ClientScopeGrant.objects.filter(
                            user=self.viewer, client=self.tenant
                        ).delete()
                    return result

                try:
                    with patch.object(
                        api._budget, 'allow_read', side_effect=reserve
                    ) as gate:
                        response = self.client.get(self.url)
                finally:
                    ClientScopeGrant.objects.get_or_create(
                        user=self.viewer, client=self.tenant
                    )
                self.assertEqual(response.status_code, 404)
                self.assertEqual([c[0] for c in self.source.calls], expected)

    def test_disabled_or_unauthorized_request_does_not_call_installed_source(self):
        """Keep disabled and logged-out requests away from the private source."""
        with self.settings(AIMMS_REPLAY_TELEMETRY_READ_ENABLED=False):
            response = self.client.get(self.url, {'cursor': 'bad'})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json(), {'detail': 'Not found.'})
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertFalse(self.source.calls)

    def test_scope_cannot_follow_machine_to_another_granted_client(self):
        """Stop after catalog selection if the machine changes clients, even to a granted one."""
        second = Client.objects.create(
            name='Second recorded fixture', code='recorded-second'
        )
        ClientScopeGrant.objects.create(user=self.viewer, client=second)
        machine = AssetMachine.objects.create(
            name='Second pump', client=self.tenant, active=True
        )
        scope = (self.tenant.pk, machine.pk)
        self.assertNotEqual(*scope)
        self.source.index['machine_id'] = machine.pk
        url = reverse('machine-health-recorded-replay', kwargs={'pk': machine.pk})
        self.assertEqual(self.client.get(url).content, self.source.body)
        self.assertEqual(
            self.source.calls,
            [('catalog', scope, 1048576), ('frame', scope, FRAME, 1048576)],
        )
        original = self.source.catalog

        def move(*args):
            raw = original(*args)
            AssetMachine.objects.filter(pk=machine.pk).update(client=second)
            return raw

        self.source.calls.clear()
        with patch.object(self.source, 'catalog', side_effect=move):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.source.calls, [('catalog', scope, 1048576)])

    def test_max_inventory_and_byte_limit_can_return_a_whole_large_capture(self):
        """Return every binding unchanged at both the inventory and byte ceilings."""
        doc = snapshot()
        ids = [201, 208, 209, *range(300, 809)]
        doc['sensors'].extend(dict(doc['sensors'][0], binding_id=i) for i in ids[3:])
        self.source.body = encoded(doc).ljust(1048576)
        self.source.index['frames'] = [
            dict(descriptor(self.source.body), binding_ids=ids)
        ]
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.source.body)
        self.assertEqual(len(response.json()['sensors']), 512)

    def test_native_mfa_denial_is_no_store_only_for_replay_get(self):
        """Keep the native MFA denial body and restrict its cache header to replay."""
        InvenTreeSetting.set_setting('LOGIN_ENFORCE_MFA', True)
        cache.clear()
        sibling = self.client.get(
            reverse('machine-health-summary', kwargs={'pk': self.machine.pk})
        )
        self.assertEqual(sibling.status_code, 401)
        self.assertEqual(
            sibling.json(),
            {
                'id': 'mfa_register',
                'error': 'You must enable two-factor authentication before doing anything else.',
            },
        )
        self.assertNotIn('Cache-Control', sibling.headers)
        self.assertFalse(self.source.calls)

        for enabled in (True, False):
            with (
                self.subTest(enabled=enabled),
                self.settings(AIMMS_REPLAY_TELEMETRY_READ_ENABLED=enabled),
            ):
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.content, sibling.content)
                self.assertFalse(self.source.calls)
                self.assertEqual(
                    response.headers.get('Cache-Control'), 'private, no-store'
                )
