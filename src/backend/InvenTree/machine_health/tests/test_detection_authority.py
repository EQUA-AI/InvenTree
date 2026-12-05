"""Source-mode regressions. Run only against the joined, disposable native database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from assets.health_models import DetectionAuthority as Mode
from assets.health_models import (
    HealthSource,
    MachineAnomaly,
    MachineSignalBinding,
    MachineSignalState,
)
from machine_health.services.anomalies import (
    RESOLUTION_UNASSESSABLE,
    AnomalyError,
    evaluate_thresholds,
    ingest_source_alarm,
    record_anomaly,
)
from machine_health.services.detection_authority import (
    AuthorityConflictError,
    switch_authority,
)

from .fixtures import HealthEnvMixin


class SourceAuthorityTest(HealthEnvMixin, TestCase):
    """A foreign writer can contribute evidence but cannot be swept, refreshed or adopted."""

    def setUp(self):
        """Two sources on one machine, one quorum, no operational notification transport."""
        self.build_health_env()
        self.source.client = self.client_tenant
        self.source.save(update_fields=['client'])
        self.binding.vote_group, self.binding.vote_minimum = 'pair', 2
        self.binding.save(update_fields=['vote_group', 'vote_minimum'])
        self.other = HealthSource.objects.create(
            name='Second synthetic input',
            client=self.client_tenant,
            source_type='manual',
        )
        self.peer = MachineSignalBinding.objects.create(
            source=self.other,
            machine=self.machine,
            external_key='b',
            display_name='B',
            critical_max=9,
            vote_group='pair',
            vote_minimum=2,
        )
        self.now = timezone.now()
        self.enterContext(patch('machine_health.services.anomalies.notify_alarm'))

    def move(self, src, target):
        """Use the same compare-and-switch service a custodian would use."""
        revision = switch_authority(
            source_id=src.pk,
            expected=src.detection_authority,
            revision=src.detection_revision,
            target=target,
        )
        src.refresh_from_db()
        self.assertEqual(
            (src.detection_authority, src.detection_revision), (target, revision)
        )

    def test_default_and_shadow_keep_one_native_writer(self):
        """Changing comparison eligibility is not a writer transfer or a second alarm."""
        self.assertEqual(
            (self.source.detection_authority, self.source.detection_revision),
            (Mode.POLLER, None),
        )
        self.set_signal(11, observed_at=self.now)
        [first] = evaluate_thresholds(self.machine)
        self.assertEqual(first.severity, 'warning')
        self.move(self.source, Mode.SHADOW)
        [again] = evaluate_thresholds(self.machine)
        self.assertEqual(again.pk, first.pk)
        with self.assertRaises(AuthorityConflictError):
            self.move(self.source, Mode.AUTHORITATIVE)
        self.assertEqual(MachineAnomaly.objects.count(), 1)

    def test_mixed_writers_keep_all_votes_but_only_mutate_owned_subjects(self):
        """No machine-wide skip; no losing the peer as evidence or closing its row."""
        self.move(self.other, Mode.SHADOW)
        self.move(self.other, Mode.AUTHORITATIVE)
        self.set_signal(11, observed_at=self.now)
        MachineSignalState.objects.create(
            binding=self.peer, value={'value': 11}, observed_at=self.now, quality='good'
        )
        [alarm] = evaluate_thresholds(self.machine)
        self.assertEqual(
            (alarm.source_id, alarm.severity, alarm.metrics['vote_confirmed']),
            (self.source.pk, 'critical', 2),
        )
        self.assertFalse(MachineAnomaly.objects.filter(source=self.other).exists())
        remote = MachineAnomaly.objects.create(
            machine=self.machine,
            source=self.other,
            fingerprint='missing-state',
            detector='threshold',
            title='Foreign standing',
            severity='critical',
            status='open',
            first_observed_at=self.now,
            last_observed_at=self.now,
        )
        MachineSignalState.objects.filter(binding=self.binding).delete()
        evaluate_thresholds(self.machine)
        alarm.refresh_from_db()
        remote.refresh_from_db()
        self.assertEqual(
            (alarm.status, alarm.resolution_note), ('resolved', RESOLUTION_UNASSESSABLE)
        )
        self.assertEqual((remote.status, remote.last_observed_at), ('open', self.now))

    def test_stale_admin_object_and_stale_switch_cannot_restore_old_authority(self):
        """An ordinary full save and a stale operator command must preserve a newer term."""
        stale = HealthSource.objects.get(pk=self.source.pk)
        self.move(self.source, Mode.SHADOW)
        old_term = self.source.detection_revision
        self.move(self.source, Mode.AUTHORITATIVE)
        stale.name = 'Renamed synthetic input'
        stale.save()
        self.source.refresh_from_db()
        self.assertEqual(
            (self.source.name, self.source.detection_authority),
            (stale.name, Mode.AUTHORITATIVE),
        )
        self.move(self.source, Mode.SHADOW)
        with self.assertRaises(AuthorityConflictError):
            switch_authority(
                source_id=self.source.pk,
                expected=Mode.SHADOW,
                revision=old_term,
                target=Mode.AUTHORITATIVE,
            )

    def test_unowned_standing_row_and_foreign_fingerprint_are_never_adopted(self):
        """Deleting/reassigning a source is not new evidence about its old occurrence."""
        self.set_signal(11, observed_at=self.now)
        [first] = evaluate_thresholds(self.machine)
        MachineAnomaly.objects.filter(pk=first.pk).update(source=None)
        self.set_signal(12, observed_at=self.now + timedelta(seconds=1))
        self.assertEqual(evaluate_thresholds(self.machine), [])
        MachineSignalState.objects.filter(binding=self.binding).delete()
        evaluate_thresholds(self.machine)
        first.refresh_from_db()
        self.assertEqual(
            (first.status, first.last_observed_at, first.source_id),
            ('open', self.now, None),
        )

    def test_direct_source_owned_write_rejects_old_native_tenure_after_return(self):
        """The generic native helper cannot revive captured work just because the mode is native again."""
        captured = HealthSource.objects.get(pk=self.source.pk)
        self.move(self.source, Mode.SHADOW)
        self.move(self.source, Mode.AUTHORITATIVE)

        def write(source):
            return record_anomaly(
                machine=self.machine,
                source=source,
                fingerprint='captured-native',
                detector='threshold',
                title='Synthetic',
                severity='warning',
            )

        with self.assertRaises(AnomalyError):
            write(self.source)
        self.move(self.source, Mode.POLLER)
        with self.assertRaises(AnomalyError):
            write(captured)
        self.assertFalse(MachineAnomaly.objects.exists())
        _, created = write(self.source)
        self.assertTrue(created)

    def test_reassignment_under_missing_state_does_not_retire_old_owner(self):
        """Neither the new writer nor a sweep on the old one may adopt a reassigned binding."""
        self.set_signal(11, observed_at=self.now)
        [alarm] = evaluate_thresholds(self.machine)
        self.move(self.other, Mode.SHADOW)
        self.move(self.other, Mode.AUTHORITATIVE)
        self.binding.source = self.other
        self.binding.save(update_fields=['source'])
        MachineSignalState.objects.filter(binding=self.binding).delete()
        self.assertEqual(evaluate_thresholds(self.machine), [])
        alarm.refresh_from_db()
        self.assertEqual((alarm.status, alarm.source_id), ('open', self.source.pk))

    def test_suppressed_refusal_keeps_incumbent_and_source_declared_alarms_independent(
        self,
    ):
        """A failed CAS never burns the only writer that can finish a standing occurrence."""
        self.move(self.source, Mode.SHADOW)
        rev = self.source.detection_revision
        self.set_signal(11, observed_at=self.now)
        [alarm] = evaluate_thresholds(self.machine)
        alarm.status = 'suppressed'
        alarm.save(update_fields=['status'])
        with self.assertRaises(AuthorityConflictError):
            self.move(self.source, Mode.AUTHORITATIVE)
        self.source.refresh_from_db()
        self.assertEqual(
            (self.source.detection_authority, self.source.detection_revision),
            (Mode.SHADOW, rev),
        )
        self.set_signal(1, observed_at=self.now + timedelta(seconds=300))
        evaluate_thresholds(self.machine)
        self.move(self.source, Mode.AUTHORITATIVE)
        source_alarm, created = ingest_source_alarm(
            machine=self.machine,
            source=self.source,
            alarm_code='device-fault',
            title='Declared alarm',
            severity='warning',
            observed_at=self.now,
        )
        self.assertTrue(created)
        self.assertNotEqual(source_alarm.detector, 'threshold')
        self.set_signal(11, observed_at=self.now + timedelta(seconds=301))
        self.assertEqual(evaluate_thresholds(self.machine), [])
        self.move(self.source, Mode.POLLER)
        source_alarm.refresh_from_db()
        self.assertEqual(source_alarm.status, 'open')

    def test_local_command_is_read_only_without_complete_compare_and_switch(self):
        """No bulk default, silent activation, or implicit old revision."""
        out = StringIO()
        call_command('threshold_source_authority', source=self.source.pk, stdout=out)
        self.assertIn('mode=aimms_poller revision=initial', out.getvalue())
        with self.assertRaises(CommandError):
            call_command(
                'threshold_source_authority',
                source=self.source.pk,
                to=Mode.AUTHORITATIVE,
            )
        with self.assertRaises(CommandError):
            call_command(
                'threshold_source_authority',
                source=self.source.pk,
                to=Mode.AUTHORITATIVE,
                expect=Mode.POLLER,
                revision='initial',
            )
        with self.assertRaises(ValueError):
            HealthSource.objects.create(
                name='No bypass',
                source_type='manual',
                detection_authority=Mode.AUTHORITATIVE,
            )
        call_command(
            'threshold_source_authority',
            source=self.source.pk,
            to=Mode.SHADOW,
            expect=Mode.POLLER,
            revision='initial',
            stdout=out,
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.detection_authority, Mode.SHADOW)
        self.assertIsNotNone(self.source.detection_revision)

    def test_sqlite_outside_fixture_cannot_change_writer(self):
        """An SQLite simulation is not an operational substitute for PostgreSQL row locking."""
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite-only fixture refusal')
        self.move(self.source, Mode.SHADOW)
        term = self.source.detection_revision
        with (
            override_settings(TESTING=False),
            self.assertRaises(AuthorityConflictError),
        ):
            self.move(self.source, Mode.AUTHORITATIVE)
        with (
            override_settings(TESTING=True),
            patch.dict(connection.settings_dict, NAME='synthetic-file.sqlite3'),
            self.assertRaises(AuthorityConflictError),
        ):
            self.move(self.source, Mode.AUTHORITATIVE)
        self.source.refresh_from_db()
        self.assertEqual(
            (self.source.detection_authority, self.source.detection_revision),
            (Mode.SHADOW, term),
        )


class TransferLockTest(HealthEnvMixin, TransactionTestCase):
    """A real blocker witness; a serial pair of operations cannot qualify a writer race."""

    def test_transfer_refuses_transaction_start_snapshot_and_preserves_term(self):
        """A configured or caller-selected repeatable snapshot is not a fresh post-lock read."""
        if connection.vendor != 'postgresql':
            self.skipTest('requires PostgreSQL transaction isolation selection')
        self.build_health_env()
        self.source.client = self.client_tenant
        self.source.save(update_fields=['client'])
        old = switch_authority(
            source_id=self.source.pk,
            expected=Mode.POLLER,
            revision=None,
            target=Mode.SHADOW,
        )
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            with self.assertRaises(AuthorityConflictError):
                switch_authority(
                    source_id=self.source.pk,
                    expected=Mode.SHADOW,
                    revision=old,
                    target=Mode.AUTHORITATIVE,
                )
        self.source.refresh_from_db()
        self.assertEqual(
            (self.source.detection_authority, self.source.detection_revision),
            (Mode.SHADOW, old),
        )

    def test_transfer_waits_for_committing_native_writer_then_refuses(self):
        """Run on isolated PostgreSQL: observe the exact blocker before letting the poller's outer tx commit."""
        if connection.vendor != 'postgresql':
            self.skipTest(
                'requires independent PostgreSQL sessions and pg_blocking_pids'
            )
        self.build_health_env()
        self.source.client = self.client_tenant
        self.source.save(update_fields=['client'])
        revision = switch_authority(
            source_id=self.source.pk,
            expected=Mode.POLLER,
            revision=None,
            target=Mode.SHADOW,
        )
        self.set_signal(11)
        self.enterContext(patch('machine_health.services.anomalies.notify_alarm'))
        native_pid, admin_pid, release = Queue(), Queue(), Event()

        def pid():
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_backend_pid()')
                return cursor.fetchone()[0]

        def write():
            try:
                with transaction.atomic():
                    [alarm] = evaluate_thresholds(self.machine)
                    native_pid.put(pid())
                    if not release.wait(15):
                        raise RuntimeError('timed out waiting for blocker witness')
                return alarm.pk
            finally:
                connections.close_all()

        def transfer():
            try:
                admin_pid.put(pid())
                return switch_authority(
                    source_id=self.source.pk,
                    expected=Mode.SHADOW,
                    revision=revision,
                    target=Mode.AUTHORITATIVE,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(write)
            try:
                holder = native_pid.get(timeout=8)
                op = pool.submit(transfer)
                waiter = admin_pid.get(timeout=8)
                self.assertEqual(len({pid(), holder, waiter}), 3)
                deadline = monotonic() + 6
                while True:
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [waiter])
                        blocked_by = cursor.fetchone()[0]
                    if holder in blocked_by:
                        break
                    if monotonic() >= deadline:
                        self.fail('transfer never waited on the native writer')
                    sleep(0.02)
            finally:
                release.set()
            alarm_pk = writer.result(timeout=8)
            with self.assertRaises(AuthorityConflictError):
                op.result(timeout=8)
        self.source.refresh_from_db()
        self.assertEqual(
            (self.source.detection_authority, self.source.detection_revision),
            (Mode.SHADOW, revision),
        )
        self.assertEqual(
            list(MachineAnomaly.objects.values_list('pk', flat=True)), [alarm_pk]
        )
