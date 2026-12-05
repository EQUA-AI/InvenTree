"""Synthetic acceptance source. Run on the joined candidate, never on plant input."""

import hashlib
import hmac
import json
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.test import Client as HttpClient
from django.test import (
    TestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)

from tasks.models import WorkOrder

from assets.health_models import HealthSource, MachineAnomaly, MachineSignalBinding
from assets.models import AssetMachine, Client
from common.models import NotificationMessage
from foundry_notifications import anomaly_services
from foundry_notifications.models import (
    FoundryAnomalyDeliveryReceipt,
    FoundryAnomalyProducer,
    FoundryNotificationProducer,
)
from InvenTree.unit_test import PluginRegistryMixin
from machine_health.services.alarm_notifications import CATEGORY
from machine_health.services.anomalies import (
    RESOLUTION_IN_LIMITS,
    RESOLUTION_UNASSESSABLE,
)
from machine_health.services.detection_authority import switch_authority, term_producer
from repair.models import RepairPacket

URL = '/api/integrations/foundry/anomalies/upsert/'
START = '2020-01-01T00:00:00.000000Z'
CLEAR = '2020-01-01T00:05:00.000000Z'


def sha(text):
    """An anonymous deterministic identifier."""
    return hashlib.sha256(text.encode()).hexdigest()


def key_for(p):
    """Independent sender implementation of the v1 intent tuple."""
    return sha(
        json.dumps(
            [
                p[k]
                for k in (
                    'detection_event_id',
                    'event_kind',
                    'observed_at',
                    'computed_severity',
                )
            ],
            separators=(',', ':'),
        )
    )


class AnomalyFixture:
    """Enroll only this generated key, client and machine in the dedicated registry."""

    def build(self):
        """Construct the authorized control on a disposable joined database."""
        suffix = uuid.uuid4().hex
        self.secret = secrets.token_hex(32)
        self.tenant = Client.objects.create(name=suffix, code=suffix[:12])
        self.machine = AssetMachine.objects.create(name=suffix, client=self.tenant)
        # P3-QUAL owns this persisted source authority; never fake it for a positive.
        self.source = HealthSource.objects.create(
            name=suffix, client=self.tenant, source_type='manual'
        )
        shadow = switch_authority(
            source_id=self.source.pk,
            expected='aimms_poller',
            revision=None,
            target='foundry_shadow',
        )
        revision = switch_authority(
            source_id=self.source.pk,
            expected='foundry_shadow',
            revision=shadow,
            target='foundry_authoritative',
        )
        self.source.refresh_from_db()
        self.binding = MachineSignalBinding.objects.create(
            source=self.source,
            machine=self.machine,
            external_key='channel',
            display_name='Sensor',
            warn_max=5,
            critical_max=10,
        )
        self.signer = FoundryAnomalyProducer.objects.create(
            key=term_producer(revision),
            client=self.tenant,
            key_refs=['current'],
            allow_anomaly_upsert=True,
        )
        self.signer.allowed_machines.add(self.machine)
        switch = override_settings(
            AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED=True,
            AIMMS_FOUNDRY_ANOMALY_KEY_RESOLVER=self.lookup,
        )
        switch.enable()
        self.addCleanup(switch.disable)

    def lookup(self, *, purpose, producer_key, key_ref):
        """A synthetic platform adapter, empty outside this exact triple."""
        if (purpose, producer_key, key_ref) == (
            'anomaly_upsert',
            self.signer.key,
            'current',
        ):
            return self.secret
        return None

    def event(self):
        """Freeze a single signed, versioned breach; no data comes from a recording."""
        return {
            'schema_version': 'aimms-anomaly-upsert-v1',
            'producer': self.signer.key,
            'detection_event_id': sha('transition'),
            'episode_id': sha('occurrence'),
            'correlation_id': uuid.uuid4().hex,
            'episode_fingerprint': sha(f'threshold|{self.binding.pk}|channel'),
            'event_kind': 'OPEN_OR_UPDATE',
            'client_id': self.tenant.pk,
            'machine_id': self.machine.pk,
            'binding_pk': self.binding.pk,
            'source_id': self.source.pk,
            'external_key': 'channel',
            'episode_started_at': START,
            'last_breach_at': START,
            'observed_at': START,
            'ingested_at': None,
            'quality': 'GOOD',
            'observed_value': 6,
            'raw_classification': 'WARNING',
            'computed_severity': 'WARNING',
            'threshold_snapshot': {
                'normal_min': None,
                'normal_max': None,
                'warn_min': None,
                'warn_max': 5,
                'critical_min': None,
                'critical_max': 10,
                'config_snapshot_sha256': sha('configuration'),
            },
            'vote_evidence': {
                'group': None,
                'minimum': None,
                'count': None,
                'contributor_binding_pks': [],
                'confirmed': False,
            },
            'provisional_limits': True,
            'frozen': False,
        }

    def post_event(self, p, *, key=None, body=None, client=None, **overrides):
        """Sign each delivery attempt independently of the server implementation."""
        raw = json.dumps(p, separators=(',', ':')).encode() if body is None else body
        ts = str(int(time.time()))
        headers = {
            'HTTP_X_AIMMS_PRODUCER': p['producer'],
            'HTTP_X_AIMMS_TIMESTAMP': ts,
            'HTTP_X_AIMMS_DELIVERY': uuid.uuid4().hex,
            'HTTP_X_CORRELATION_ID': p['correlation_id'],
            'HTTP_IDEMPOTENCY_KEY': key or key_for(p),
            'HTTP_X_AIMMS_SIGNATURE': hmac.digest(
                self.secret.encode(), ts.encode() + b'.' + raw, 'sha256'
            ).hex(),
        }
        # The producer is not a browser. A shared Django Client retains even
        # Set-Cookie deletion responses from earlier mixed-credential probes.
        # Keep explicitly supplied clients and all requested headers unchanged.
        sender = HttpClient() if client is None else client
        return sender.generic(
            'POST', URL, raw, 'application/json', **{**headers, **overrides}
        )


class AnomalyUpsertTest(AnomalyFixture, TestCase):
    """Receiver outcomes are durable identities, not claims about external delivery."""

    def setUp(self):
        """Create the private synthetic scope."""
        self.build()

    def test_receipt_replay_and_conflict(self):
        """Resign an ambiguous first response; never repeat the effect or its notification."""
        p = self.event()
        with (
            patch('machine_health.services.anomalies.notify_alarm') as notice,
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.post_event(p)
            self.assertEqual(first.status_code, 201)
            retry = self.post_event(p)
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(first.json()['receipt_id'], retry.json()['receipt_id'])
            self.assertEqual(first.json()['anomaly_id'], retry.json()['anomaly_id'])
            self.assertEqual(first.json()['idempotency_key'], key_for(p))
            self.assertEqual(first.json()['episode_id'], p['episode_id'])
            changed = deepcopy(p)
            changed['observed_value'] = 7
            self.assertEqual(self.post_event(changed).status_code, 409)
        self.assertEqual(notice.call_count, 1)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 1)
        self.assertEqual(MachineAnomaly.objects.count(), 1)

    def test_disabled_before_credential_or_body(self):
        """A dark route remains a 404 even with user credentials and an oversized body."""
        with (
            override_settings(AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED=False),
            self.assertNumQueries(0),
        ):
            result = self.client.generic(
                'POST',
                URL,
                b'x' * 16385,
                'application/json',
                HTTP_AUTHORIZATION='Bearer example',
            )
        self.assertEqual(result.status_code, 404)

    def test_empty_registry_missing_key_and_unrelated_enrollment(self):
        """A matching legacy key and scope are not proof for this endpoint."""
        p = self.event()
        legacy = FoundryNotificationProducer.objects.create(
            key=self.signer.key, client=self.tenant, secret_refs=['current']
        )
        legacy.allowed_machines.add(self.machine)
        with override_settings(
            AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED=True,
            AIMMS_FOUNDRY_NOTIFICATION_SECRETS={'current': self.secret},
        ):
            for resolver in (None, lambda **kwargs: None):
                with (
                    self.subTest(resolver=bool(resolver)),
                    override_settings(AIMMS_FOUNDRY_ANOMALY_KEY_RESOLVER=resolver),
                ):
                    self.assertEqual(self.post_event(p).status_code, 401)
            self.signer.delete()
            self.assertEqual(self.post_event(p).status_code, 401)
        self.assertFalse(FoundryAnomalyDeliveryReceipt.objects.exists())

    def test_rotation_and_revocation_are_current(self):
        """The second enrolled reference works; removing it blocks even an exact replay."""
        p = self.event()
        self.signer.key_refs = ['old', 'current']
        self.signer.save(update_fields=['key_refs'])
        self.assertEqual(self.post_event(p).status_code, 201)
        self.signer.key_refs = ['old']
        self.signer.save(update_fields=['key_refs'])
        self.assertEqual(self.post_event(p).status_code, 401)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 1)

    def test_auth_headers_schema_and_limits(self):
        """Mixed authority, signature or header tampering, oversize and schema are distinct refusals."""
        p = self.event()
        for header in (
            {'HTTP_COOKIE': 'sessionid=synthetic'},
            {'HTTP_AUTHORIZATION': 'Bearer synthetic'},
            {'HTTP_X_AIMMS_SIGNATURE': '0' * 64},
            {'HTTP_X_AIMMS_TIMESTAMP': '1000000000'},
        ):
            with self.subTest(header=next(iter(header))):
                self.assertEqual(self.post_event(p, **header).status_code, 401)
        for credentials in (
            {'HTTP_COOKIE': 'sessionid=synthetic'},
            {'HTTP_AUTHORIZATION': 'Bearer synthetic'},
        ):
            self.assertEqual(
                self.client.generic(
                    'POST', URL, b'{}', 'application/json', **credentials
                ).status_code,
                401,
            )
        for header in (
            {'HTTP_X_CORRELATION_ID': ''},
            {'HTTP_X_CORRELATION_ID': 'other-trace'},
            {'HTTP_IDEMPOTENCY_KEY': ''},
            {'HTTP_IDEMPOTENCY_KEY': '0' * 64},
        ):
            self.assertEqual(self.post_event(p, **header).status_code, 400)
        self.assertEqual(self.post_event(p, body=b'x' * 16385).status_code, 413)
        self.assertEqual(self.post_event(p, body=b'{"a":1,"a":2}').status_code, 400)
        for extra in (
            {'test_alarm': True},
            {'work_order_id': 1},
            {'binding_pk': True},
            {'observed_value': float('inf')},
            {'correlation_id': 'bad trace'},
            {'vote_evidence': {'unsafe': True}},
        ):
            with self.subTest(field=next(iter(extra))):
                bad = {**p, **extra}
                # An invalid trace header is 400 before body validation; an Infinity token is malformed JSON.
                status = (
                    400
                    if 'correlation_id' in extra or 'observed_value' in extra
                    else 422
                )
                self.assertEqual(self.post_event(bad).status_code, status)
        self.assertFalse(MachineAnomaly.objects.exists())

    def test_throttle(self):
        """Budget is per authenticated anomaly producer, including retries."""
        self.signer.rate_limit_per_minute = 1
        self.signer.save(update_fields=['rate_limit_per_minute'])
        p = self.event()
        self.assertEqual(self.post_event(p).status_code, 201)
        self.assertEqual(self.post_event(p).status_code, 429)

    def test_current_scope_precedes_replay(self):
        """Remove each grant or subject independently. Reinstatement allows the original replay."""
        p = self.event()
        self.assertEqual(self.post_event(p).status_code, 201)
        for obj, field, bad in (
            (self.tenant, 'active', False),
            (self.machine, 'active', False),
            (self.binding, 'active', False),
            (self.binding, 'external_key', 'rekeyed'),
            (self.source, 'active', False),
            (self.source, 'client_id', None),
            (self.source, 'detection_authority', 'foundry_shadow'),
            (self.source, 'detection_authority', 'aimms_poller'),
        ):
            with self.subTest(field=field, value=bad):
                records = type(obj).objects.filter(pk=obj.pk)
                old = getattr(obj, field)
                records.update(**{field: bad})
                try:
                    self.assertEqual(self.post_event(p).status_code, 403)
                finally:
                    records.update(**{field: old})
                self.assertEqual(self.post_event(p).status_code, 200)
        self.signer.allowed_machines.clear()
        self.assertEqual(self.post_event(p).status_code, 403)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 1)

    def test_close_recurrence_and_human_ownership(self):
        """A close only changes its owned occurrence; work, repair and acknowledgement survive."""
        p = self.event()
        work = WorkOrder.objects.create(
            machine=self.machine, title='Fixture', status='backlog', priority='low'
        )
        packet = RepairPacket.objects.create(
            machine=self.machine, work_order=work, fault_summary='Fixture'
        )
        work_before = list(WorkOrder.objects.order_by('pk').values())
        packets_before = list(RepairPacket.objects.order_by('pk').values())
        first = self.post_event(p)
        self.assertEqual(first.status_code, 201)
        original = MachineAnomaly.objects.get(pk=first.json()['anomaly_id'])
        original.status = 'acknowledged'
        original.acknowledgement_note = 'Human note'
        original.metrics['human_note'] = {'keep': True}
        original.work_order, original.repair_packet = work, packet
        original.save(
            update_fields=[
                'status',
                'acknowledgement_note',
                'metrics',
                'work_order',
                'repair_packet',
            ]
        )
        peer = MachineAnomaly.objects.create(
            machine=self.machine,
            source=self.source,
            fingerprint=sha('untouched'),
            title='Sibling',
            detector='threshold',
            severity='warning',
            first_observed_at=original.first_observed_at,
            last_observed_at=original.last_observed_at,
        )
        stronger = {
            **p,
            'observed_value': 11,
            'raw_classification': 'CRITICAL',
            'computed_severity': 'CRITICAL',
        }
        # A different reading at the same instant is not peer corroboration.
        self.assertEqual(self.post_event(stronger).status_code, 409)
        stronger.update(
            observed_at='2020-01-01T00:00:01.000000Z',
            last_breach_at='2020-01-01T00:00:01.000000Z',
        )
        self.assertEqual(self.post_event(stronger).status_code, 201)
        normal = {
            **stronger,
            'event_kind': 'RESOLVE_IN_LIMITS',
            'raw_classification': 'NORMAL',
            'observed_value': 1,
            'observed_at': '2020-01-01T00:05:01.000000Z',
        }
        self.assertEqual(
            self.post_event({**normal, 'observed_at': CLEAR}).status_code, 409
        )
        self.assertEqual(self.post_event(normal).status_code, 201)
        original.refresh_from_db()
        self.assertEqual(
            (original.status, original.resolution_note),
            ('resolved', RESOLUTION_IN_LIMITS),
        )
        self.assertEqual(
            (
                original.work_order_id,
                original.repair_packet_id,
                original.acknowledgement_note,
            ),
            (work.pk, packet.pk, 'Human note'),
        )
        self.assertEqual(original.metrics['human_note'], {'keep': True})
        later = '2020-01-01T00:06:00.000000Z'
        again = {
            **p,
            'detection_event_id': sha('next'),
            'episode_id': sha('recurrence'),
            'episode_started_at': later,
            'last_breach_at': later,
            'observed_at': later,
        }
        second = self.post_event(again)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(second.json()['anomaly_id'], original.pk)
        self.assertEqual(self.post_event(normal).status_code, 200)
        self.assertEqual(
            self.post_event({
                **normal,
                'detection_event_id': sha('late close'),
            }).status_code,
            409,
        )
        self.assertEqual(
            MachineAnomaly.objects.get(pk=second.json()['anomaly_id']).status, 'open'
        )
        peer.refresh_from_db()
        self.assertEqual(peer.status, 'open')
        self.assertEqual(list(WorkOrder.objects.order_by('pk').values()), work_before)
        self.assertEqual(
            list(RepairPacket.objects.order_by('pk').values()), packets_before
        )

    def test_unassessable_without_fabricated_clearing_sample(self):
        """Loss of assessability is not recovery; the original breach time remains."""
        p = self.event()
        first = self.post_event(p)
        self.assertEqual(first.status_code, 201)
        close = {
            **p,
            'event_kind': 'RESOLVE_UNASSESSABLE',
            'observed_at': None,
            'quality': None,
            'raw_classification': None,
            'observed_value': None,
        }
        self.assertEqual(self.post_event(close).status_code, 201)
        row = MachineAnomaly.objects.get(pk=first.json()['anomaly_id'])
        self.assertEqual(row.resolution_note, RESOLUTION_UNASSESSABLE)
        self.assertEqual(row.first_observed_at, row.last_observed_at)
        self.assertIsNone(row.metrics['foundry_detection']['observed_at'])

    def test_only_open_or_escalation_schedules_a_notice(self):
        """No quiet-period marker or recipient is needed to silence a pure refresh."""
        p = self.event()
        latest = '2020-01-01T00:01:00.000000Z'
        refresh = dict(p, observed_at=latest, last_breach_at=latest)
        with patch('machine_health.services.anomalies.notify_alarm') as notice:
            for event, status in ((p, 201), (refresh, 201), (refresh, 200)):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertEqual(self.post_event(event).status_code, status)
                self.assertEqual(notice.call_count, 1)
        self.assertEqual(MachineAnomaly.objects.count(), 1)

    def test_removed_bounds_close_requires_the_current_active_binding(self):
        """An explicit unassessable close is not a grant to act on a deleted rule subject."""
        p = self.event()
        first = self.post_event(p)
        self.assertEqual(first.status_code, 201)
        self.binding.warn_max = self.binding.critical_max = None
        self.binding.save(update_fields=['warn_max', 'critical_max'])
        close = dict(
            p,
            event_kind='RESOLVE_UNASSESSABLE',
            raw_classification='UNKNOWN',
            threshold_snapshot={
                **p['threshold_snapshot'],
                'warn_max': None,
                'critical_max': None,
                'config_snapshot_sha256': sha('bounds removed'),
            },
        )
        self.assertEqual(self.post_event(close).status_code, 201)
        row = MachineAnomaly.objects.get(pk=first.json()['anomaly_id'])
        self.assertEqual(row.resolution_note, RESOLUTION_UNASSESSABLE)
        self.binding.delete()
        self.assertEqual(self.post_event(close).status_code, 403)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 2)

    def test_receipt_failure_rolls_back_notification_and_effect(self):
        """A failed final receipt insert rolls back the native write AND callback registration."""
        with (
            patch('machine_health.services.anomalies.notify_alarm') as notice,
            self.captureOnCommitCallbacks(execute=True),
        ):
            with patch.object(
                FoundryAnomalyDeliveryReceipt.objects,
                'create',
                side_effect=RuntimeError('synthetic receipt failure'),
            ):
                with self.assertRaisesRegex(RuntimeError, 'synthetic receipt failure'):
                    self.post_event(self.event())
        self.assertFalse(MachineAnomaly.objects.exists())
        self.assertFalse(FoundryAnomalyDeliveryReceipt.objects.exists())
        notice.assert_not_called()

    def test_registration_never_reactivates_by_implication(self):
        """Deactivation works while dark; re-enrollment must respecify the full scope."""
        with override_settings(AIMMS_FOUNDRY_ANOMALY_UPSERT_ENABLED=False):
            call_command('foundry_anomaly_producer', self.signer.key, '--revoke')
        self.signer.refresh_from_db()
        self.assertFalse(self.signer.allow_anomaly_upsert)
        self.assertFalse(self.signer.allowed_machines.exists())
        with self.assertRaises(CommandError):
            call_command(
                'foundry_anomaly_producer', self.signer.key, '--enroll', '--rate', '5'
            )
        self.assertEqual(self.post_event(self.event()).status_code, 401)
        call_command(
            'foundry_anomaly_producer',
            self.signer.key,
            '--enroll',
            '--client',
            str(self.tenant.pk),
            '--machine',
            str(self.machine.pk),
            '--key-ref',
            'current',
        )
        self.assertEqual(self.post_event(self.event()).status_code, 201)


@skipUnlessDBFeature('has_select_for_update')
class ConcurrentAnomalyTest(AnomalyFixture, TransactionTestCase):
    """Separate database sessions contending on a genuinely missing receipt."""

    def test_simultaneous_delivery(self):
        """Two actual admission sessions race to insert the first receipt."""
        self.build()
        p = self.event()
        barrier = Barrier(2, timeout=15)

        admitted = []
        apply = anomaly_services.accept

        def together(*args, **kwargs):
            # The real authenticated request already used this connection; hold both
            # callers here before either enters the native receipt transaction.
            self.assertIsNotNone(connection.connection)
            admitted.append(id(connection.connection))
            barrier.wait()
            return apply(*args, **kwargs)

        def send():
            try:
                r = self.post_event(p, client=HttpClient())
                return (r.status_code, r.json()['receipt_id'], r.json()['anomaly_id'])
            finally:
                connections.close_all()

        with (
            patch('machine_health.services.anomalies.notify_alarm') as notice,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            with patch.object(anomaly_services, 'accept', side_effect=together):
                futures = [pool.submit(send) for _ in range(2)]
                results = [future.result(timeout=45) for future in futures]
        self.assertEqual(len(set(admitted)), 2)
        self.assertEqual(sorted(item[0] for item in results), [200, 201])
        row = FoundryAnomalyDeliveryReceipt.objects.get()
        self.assertEqual({item[1] for item in results}, {str(row.public_id)})
        self.assertEqual({item[2] for item in results}, {row.anomaly_id})
        self.assertEqual(notice.call_count, 1)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 1)
        self.assertEqual(MachineAnomaly.objects.count(), 1)

    def test_lost_ack_after_commit(self):
        """Discard the HTTP result before the sender sees it; inspect the durable original."""
        self.build()
        p = self.event()

        class LostAck(HttpClient):
            def generic(self, *args, **kwargs):
                """The response is lost after the native request handler returns."""
                super().generic(*args, **kwargs)
                raise TimeoutError('synthetic acknowledgement loss')

        with patch('machine_health.services.anomalies.notify_alarm') as notice:
            with self.assertRaisesRegex(TimeoutError, 'acknowledgement loss'):
                self.post_event(p, client=LostAck())
            original = FoundryAnomalyDeliveryReceipt.objects.get(
                producer=self.signer, idempotency_key=key_for(p)
            )
            self.assertTrue(
                MachineAnomaly.objects.filter(pk=original.anomaly_id).exists()
            )
            retry = self.post_event(p, client=HttpClient())
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(
                (retry.json()['receipt_id'], retry.json()['anomaly_id']),
                (str(original.public_id), original.anomaly_id),
            )
            self.assertEqual(notice.call_count, 1)
        self.assertEqual(MachineAnomaly.objects.count(), 1)
        self.assertEqual(FoundryAnomalyDeliveryReceipt.objects.count(), 1)


class AnomalyBellTest(AnomalyFixture, PluginRegistryMixin, TestCase):
    """Count actual native feed entries, not just calls to reconcile an alarm."""

    def test_distinct_voter_escalation_and_replay(self):
        """A peer at the same plant instant escalates the original row exactly once."""
        self.ensurePluginsLoaded(force=True)
        self.build()
        user = get_user_model().objects.create_superuser(
            'fixture-operator', 'fixture@example.invalid', None
        )
        distinct = MachineSignalBinding.objects.create(
            machine=self.machine,
            source=self.source,
            external_key='peer',
            display_name='Peer',
            critical_max=10,
            vote_group='pair',
            vote_minimum=2,
        )
        self.binding.vote_group, self.binding.vote_minimum = 'pair', 2
        self.binding.save(update_fields=['vote_group', 'vote_minimum'])
        p = self.event()
        p.update(
            raw_classification='CRITICAL',
            observed_value=11,
            vote_evidence={
                'group': 'pair',
                'minimum': 2,
                'count': 1,
                'contributor_binding_pks': [self.binding.pk],
                'confirmed': False,
            },
        )
        high = {
            **p,
            'computed_severity': 'CRITICAL',
            'vote_evidence': {
                **p['vote_evidence'],
                'count': 2,
                'contributor_binding_pks': sorted([self.binding.pk, distinct.pk]),
                'confirmed': True,
            },
        }

        def audience(actor):
            return (
                [{'customer_id': None, 'site_key': None, 'client_id': self.tenant.pk}]
                if actor.pk == user.pk
                else []
            )

        with override_settings(
            AIMMS_MAINTENANCE_SCOPE_RESOLVER=audience,
            EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ):
            rows = []
            refresh = dict(
                high,
                observed_at='2020-01-01T00:01:00.000000Z',
                last_breach_at='2020-01-01T00:01:00.000000Z',
            )
            for event, expected_status, messages in (
                (p, 201, 1),
                (p, 200, 1),
                (high, 201, 2),
                (refresh, 201, 2),
                (high, 200, 2),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    r = self.post_event(event)
                    self.assertEqual(r.status_code, expected_status)
                    rows.append(r.json()['anomaly_id'])
                self.assertEqual(
                    NotificationMessage.objects.filter(
                        category=CATEGORY, user=user
                    ).count(),
                    messages,
                )
        self.assertEqual(len(set(rows)), 1)
        self.assertEqual(MachineAnomaly.objects.get(pk=rows[0]).severity, 'critical')
