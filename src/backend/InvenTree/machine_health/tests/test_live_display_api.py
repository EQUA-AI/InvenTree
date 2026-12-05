"""Joined local gate: mounted Django routes, native session/role/scope, isolated cache transport."""

import base64
import hashlib
import hmac

import os
import secrets
import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from assets.health_models import (
    HealthSource,
    MachineAnomaly,
    MachineSignalBinding,
    MachineSignalState,
    SourceType,
)
from assets.models import AssetMachine, Client, ClientScopeGrant
from machine_health import live_display_api as reader, live_display_push as ingress
from machine_health.services.live_display_contract import PATH, pack
from machine_health.services.live_display_scope import native_cut
from users.models import RuleSet


class CellStore:
    def __init__(self):
        self.cells = {}
        self.writes = []
        self.leases = set()

    def write(self, changes):
        self.writes.append([c.key for c in changes])
        self.cells.update({c.key: ('FRESH', c.stamp, c.sample) for c in changes})

    def read(self, keys):
        return [self.cells.get(k, ('MISSING', None, None)) for k in keys]

    def lease(self, actor, token, op):
        if op == 'acquire':
            self.leases.add((actor, token))
        if op == 'release':
            self.leases.discard((actor, token))
            return True
        return (actor, token) in self.leases


@override_settings(
    AIMMS_LIVE_TELEMETRY_SSE_ENABLED=True,
    AIMMS_MAINTENANCE_SCOPE_RESOLVER='tasks.scope.granted_client_scope_resolver',
    AIMMS_SINGLE_SITE_CLIENT_CODE='no-display-default',
)
class LiveRoutes(TransactionTestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='Cell owner', code='cell-owner')
        self.foreign = Client.objects.create(name='Outside', code='outside-cell')
        self.machine, self.peer, self.stranger = [
            AssetMachine.objects.create(name=name, client=c, active=True)
            for name, c in [
                ('Left', self.tenant),
                ('Right', self.tenant),
                ('Other', self.foreign),
            ]
        ]
        self.viewer = get_user_model().objects.create_user('cell-reader')
        self.role = Group.objects.create(name='Native work readers')
        self.audience = Group.objects.create(name='Instrument readers')
        self.viewer.groups.add(self.role, self.audience)
        RuleSet.objects.update_or_create(
            group=self.role, name='work_order', defaults={'can_view': True}
        )
        self.scope = ClientScopeGrant.objects.create(
            user=self.viewer, client=self.tenant
        )
        self.source = HealthSource.objects.create(
            name='Observed stream',
            source_type=SourceType.SCADA,
            client=self.tenant,
            site_key='station',
            freshness_threshold_seconds=90,
        )
        self.bindings = [
            MachineSignalBinding.objects.create(
                machine=m,
                source=self.source,
                external_key='shared',
                unit='m',
                display_name='Level',
            )
            for m in (self.machine, self.peer)
        ]
        self.grants = []
        for b in self.bindings:
            n = {
                'pk': b.pk,
                'source_id': self.source.pk,
                'machine_id': b.machine_id,
                'machine__client_id': self.tenant.pk,
                'machine__uuid': b.machine.uuid,
                'source__site_key': 'station',
                'source__created_at': self.source.created_at,
                'created_at': b.created_at,
                'updated_at': b.updated_at,
                'source__source_type': self.source.source_type,
                'external_key': 'shared',
                'dictionary_point_id': None,
                'dictionary_hash': '',
                'transform': {},
                'unit': 'm',
                'source__freshness_threshold_seconds': 90,
            }
            self.grants.append(
                dict(
                    kid='SYNTH',
                    client=self.tenant.pk,
                    source=self.source.pk,
                    machine=b.machine_id,
                    binding=b.pk,
                    cut=hashlib.sha256(str(b.pk).encode()).hexdigest(),
                    native=native_cut(n),
                    groups={'source-reader': self.audience.pk},
                    categorical=False,
                    starts_ms=time.time_ns() // 1_000_000 - 5000,
                    ends_ms=time.time_ns() // 1_000_000 + 600000,
                )
            )
        self.key = secrets.token_bytes(32)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    'AIMMS_LIVE_DISPLAY_POLICY': pack(self.grants),
                    'AIMMS_LIVE_DISPLAY_HMAC_SYNTH': base64.b64encode(
                        self.key
                    ).decode(),
                },
            )
        )
        self.cache = CellStore()
        self.enterContext(patch.object(reader, 'POLL_SECONDS', 0))
        self.enterContext(
            patch.object(reader, 'configured_store', return_value=self.cache)
        )
        self.enterContext(
            patch.object(ingress, 'configured_store', return_value=self.cache)
        )
        self.client.force_login(self.viewer)

    def payload(self) -> dict[str, Any]:
        now = (
            datetime.now(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')
        )
        return dict(
            v='display-latest/v1',
            reading='a' * 64,
            client=self.tenant.pk,
            source=self.source.pk,
            observed=now,
            ingested=now,
            seq=str(2**63 - 1),
            quality='GOOD',
            targets=[
                dict(
                    machine=g['machine'],
                    binding=g['binding'],
                    cut=g['cut'],
                    groups=['source-reader'],
                    value=0.0,
                )
                for g in self.grants
            ],
        )

    def send(self, obj, key=None):
        from django.test import Client as HttpClient

        raw = pack(obj).encode()
        at = str(int(time.time()))
        mac = hmac.new(
            key or self.key,
            f'display-latest/v1\nPOST\n{PATH}\nSYNTH\n{at}\n'.encode() + raw,
            hashlib.sha256,
        ).hexdigest()
        return HttpClient().post(
            PATH,
            raw,
            content_type='application/json',
            secure=True,
            headers={
                'X-Display-Key': 'SYNTH',
                'X-Display-Time': at,
                'X-Display-Signature': mac,
            },
        )

    def get(self, machine, *, stream=False, cursor=None):
        path = reverse(
            'machine-health-live-stream' if stream else 'machine-health-live-snapshot',
            kwargs={'pk': machine.pk},
        )
        headers = {'Accept': 'text/event-stream' if stream else 'application/json'}
        if cursor:
            headers['Last-Event-ID'] = cursor
        return self.client.get(path, headers=headers)

    def test_one_observation_two_enrolled_pumps_only_no_native_state_or_anomaly(self):
        self.assertEqual(self.send(self.payload()).status_code, 204)
        self.assertEqual(len(self.cache.writes), 1)
        self.assertEqual(
            set(self.cache.writes[0]),
            {f'{self.tenant.pk}:{b.machine_id}:{b.pk}' for b in self.bindings},
        )
        for m, b in zip((self.machine, self.peer), self.bindings, strict=True):
            r = self.get(m)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                [(x['binding'], x['value']) for x in r.json()['rows']],
                [(str(b.pk), 0.0)],
            )
        self.assertFalse(MachineSignalState.objects.exists())
        self.assertFalse(MachineAnomaly.objects.exists())

    def test_foreign_scope_and_anonymous_rejected_before_cache(self):
        with patch.object(
            reader, 'configured_store', side_effect=AssertionError('unauthorized read')
        ):
            self.assertEqual(self.get(self.stranger).status_code, 404)
            self.client.logout()
            self.assertEqual(self.get(self.machine, stream=True).status_code, 404)

    def test_signed_batch_with_foreign_edge_or_inactive_mapping_never_partially_writes(
        self,
    ):
        body = self.payload()
        body['targets'][1]['machine'] = self.stranger.pk
        self.assertEqual(self.send(body).status_code, 403)
        self.assertEqual(
            self.send(self.payload(), secrets.token_bytes(32)).status_code, 403
        )
        self.bindings[1].active = False
        self.bindings[1].save(update_fields=['active'])
        self.assertEqual(self.send(self.payload()).status_code, 403)
        self.assertEqual(self.cache.writes, [])

    def test_current_audience_is_independent_of_current_work_role(self):
        self.assertEqual(self.send(self.payload()).status_code, 204)
        self.viewer.groups.remove(self.audience)
        self.assertEqual(self.get(self.machine).json()['rows'], [])
        self.viewer.groups.add(self.audience)
        self.assertEqual(len(self.get(self.machine).json()['rows']), 1)

    def test_expired_enrollment_cannot_write_or_reveal_previous_sample(self):
        self.assertEqual(self.send(self.payload()).status_code, 204)
        end = time.time_ns() // 1_000_000 - 1000
        expired = [{**g, 'starts_ms': end - 10000, 'ends_ms': end} for g in self.grants]
        with patch.dict(os.environ, {'AIMMS_LIVE_DISPLAY_POLICY': pack(expired)}):
            self.assertEqual(self.send(self.payload()).status_code, 403)
            self.assertEqual(self.get(self.machine).json()['rows'], [])

    def test_current_session_revocation_terminates_active_stream(self):
        self.assertEqual(self.send(self.payload()).status_code, 204)
        r = self.get(self.machine, stream=True)
        chunks = iter(r.streaming_content)
        self.assertIn(b'event: snapshot', next(chunks))
        self.client.session.delete()
        self.assertEqual(next(chunks), b'event: revoked\ndata: {}\n\n')
        self.assertEqual(list(chunks), [])
        r.close()
        self.assertFalse(self.cache.leases)

    def test_active_machine_scope_revocation_stops_an_existing_connection(self):
        r = self.get(self.machine, stream=True)
        chunks = iter(r.streaming_content)
        self.assertIn(b'event: snapshot', next(chunks))
        self.scope.delete()
        self.assertIn(b'event: revoked', next(chunks))
        r.close()

    def test_matching_resume_and_changed_snapshot_use_distinct_events(self):
        before = self.get(self.machine).json()['cursor']
        for mid, expected in ((before, b'event: resume'), ('f' * 64, b'event: resync')):
            r = self.get(self.machine, stream=True, cursor=mid)
            self.assertIn(expected, next(iter(r.streaming_content)))
            r.close()
        self.assertEqual(self.send(self.payload()).status_code, 204)
        r = self.get(self.machine, stream=True, cursor=before)
        self.assertIn(b'event: resync', next(iter(r.streaming_content)))
        r.close()

    def test_scope_withdrawn_during_read_never_yields_protected_values(self):
        self.assertEqual(self.send(self.payload()).status_code, 204)
        original = self.cache.read

        def revoke(keys):
            result = original(keys)
            self.viewer.groups.remove(self.audience)
            return result

        with patch.object(self.cache, 'read', side_effect=revoke):
            r = self.get(self.machine, stream=True)
            chunks = iter(r.streaming_content)
            self.assertEqual(next(chunks), b'event: rescope\ndata: {}\n\n')
            r.close()
        self.assertEqual(self.get(self.machine).json()['rows'], [])

    def test_incremental_events_and_heartbeat_share_the_admitted_cursor(self):
        with patch.object(reader, 'HEARTBEAT_SECONDS', 0):
            r = self.get(self.machine, stream=True)
            chunks = iter(r.streaming_content)
            first = next(chunks)
            self.assertIn(b'event: snapshot', first)
            beat = next(chunks)
            self.assertIn(b'event: heartbeat', beat)
            self.assertEqual(first.splitlines()[0], beat.splitlines()[0])
            self.assertEqual(self.send(self.payload()).status_code, 204)
            delta = next(chunks)
            self.assertIn(b'event: delta', delta)
            self.assertIn(b'"previous":"' + first.splitlines()[0][4:] + b'"', delta)
            r.close()

    def test_native_work_role_revocation_keeps_audience_membership_but_ends_stream(
        self,
    ):
        r = self.get(self.machine, stream=True)
        chunks = iter(r.streaming_content)
        self.assertIn(b'event: snapshot', next(chunks))
        self.viewer.groups.remove(self.role)
        self.assertIn(b'event: revoked', next(chunks))
        r.close()

    @override_settings(AIMMS_LIVE_TELEMETRY_SSE_ENABLED=False)
    def test_default_off_routes_do_not_open_store_or_publish(self):
        self.assertEqual(self.get(self.machine, stream=True).status_code, 404)
        self.assertEqual(self.get(self.machine).status_code, 404)
        self.assertEqual(self.send(self.payload()).status_code, 404)
        self.assertFalse(self.cache.writes)
        self.assertFalse(self.cache.leases)
