"""LOCAL-TEST only: a new persistence-free, Unix-socket-only Redis, never the configured cache."""

import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import TestCase

import redis

from machine_health.services import live_display_store as store
from machine_health.services.live_display_contract import Change, Conflict, Unavailable


class LatestStoreTests(TestCase):
    def setUp(self):
        binary = shutil.which('redis-server')
        self.assertIsNotNone(binary, 'The isolated Redis prerequisite is required')
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sock = str(folder / 'redis.sock')
        server = subprocess.Popen(
            [
                binary,
                '--port',
                '0',
                '--unixsocket',
                sock,
                '--unixsocketperm',
                '700',
                '--save',
                '',
                '--appendonly',
                'no',
                '--dir',
                str(folder),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(server.wait, timeout=5)
        self.addCleanup(server.terminate)
        for _ in range(200):
            if Path(sock).exists():
                break
            time.sleep(0.01)
        self.admin = redis.Redis(unix_socket_path=sock, protocol=2)
        self.addCleanup(self.admin.close)
        self.admin.set(store.MARKER, 'sandbox')

        # Redis 7+: EVAL's declared key list is separate from the script's actual subcommand permissions.
        def fixture_role(purpose):
            user = 'fixture_' + purpose.lower()
            password = secrets.token_urlsafe(32)
            cells = '~' + store.PREFIX + '[0-9]*'
            leases = '~' + store.PREFIX + 'leases:*'
            marker = '~' + store.MARKER
            selectors = [
                f'(+eval {marker} {cells}'
                + (f' {leases})' if purpose == 'READER' else ')'),
                f'(+get +pttl {marker} {cells})',
            ]
            selectors.append(
                f'(+set {cells})'
                if purpose == 'WRITER'
                else f'(+zadd +zcard +zrem +zscore +zremrangebyscore +pexpire {leases})'
            )
            self.admin.execute_command(
                'ACL',
                'SETUSER',
                user,
                'reset',
                'on',
                '>' + password,
                '+role',
                '+acl|whoami',
                '+info',
                '+time',
                '+ping',
                *selectors,
            )
            client = redis.Redis(
                unix_socket_path=sock, username=user, password=password, protocol=2
            )
            self.addCleanup(client.close)
            return client, store.LatestStore(client, user, 'sandbox', purpose)

        self.raw_writer, self.writer = fixture_role('WRITER')
        self.raw_reader, self.cache = fixture_role('READER')
        self.ms = time.time_ns() // 1_000_000 - 50

    def change(self, binding, order, value=0, ttl=5000, ms=None):
        start = self.ms if ms is None else ms
        return Change(
            f'1:{binding}:{binding}',
            'f' * 64,
            order,
            start,
            start + ttl,
            {
                'observed_at': '2030-01-01T00:00:00.000001Z',
                'seq': str(int(order[-19:])),
                'quality': 'GOOD',
                'value': value,
                'expires_ms': start + ttl,
            },
        )

    def test_two_targets_one_atomic_write_no_third_binding(self):
        order = '2030-01-01T00:00:00.000001Z' + str(2**63 - 1).zfill(19)
        a, b = [self.change(i, order) for i in (11, 12)]
        self.writer.write([a, b])
        self.writer.write([a, b])
        self.assertEqual(
            [s[0] for s in self.cache.read([a.key, b.key, '1:13:13'])],
            ['FRESH', 'FRESH', 'MISSING'],
        )
        other = self.change(13, order, 9)
        with self.assertRaises(Conflict):
            self.writer.write([other, self.change(11, order, 99)])
        self.assertEqual(self.cache.read([other.key])[0][0], 'MISSING')

    def test_same_microsecond_uses_exact_large_sequence_and_prior_time_never_wins(self):
        t = '2030-01-01T00:00:00.000002Z'
        high = self.change(1, t + str(2**63 - 1).zfill(19), 12)
        low = self.change(1, t + str(2**63 - 2).zfill(19), 5)
        self.writer.write([low])
        self.writer.write([high])
        self.writer.write([low])
        self.writer.write(
            [
                self.change(
                    1, '2030-01-01T00:00:00.000001Z' + str(2**63 - 1).zfill(19), 42
                )
            ]
        )
        self.assertEqual(self.cache.read([high.key])[0][2]['value'], 12)

    def test_value_expires_old_delivery_cannot_refresh_it(self):
        change = self.change(1, '2030-01-01T00:00:00.000001Z' + '0' * 19, ttl=400)
        self.writer.write([change])
        time.sleep(0.45)
        self.assertEqual(self.cache.read([change.key]), [('STALE', change.stamp, None)])
        self.writer.write([change])
        self.assertEqual(self.cache.read([change.key])[0][0], 'STALE')

    def test_target_and_role_refusal_precedes_cache_io(self):
        with self.assertRaises(Unavailable):
            store.LatestStore(self.admin, 'fixture', 'sandbox', 'READER').read(
                ['1:1:1']
            )
        self.admin.set(store.MARKER, 'other')
        with self.assertRaises(Unavailable):
            self.cache.read(['1:1:1'])

    def test_reader_cannot_write_samples_and_writer_cannot_change_marker(self):
        with self.assertRaises(redis.exceptions.NoPermissionError):
            self.raw_reader.set(self.cache._keys('1:1:1')[1], 'denied')
        with self.assertRaises(redis.exceptions.NoPermissionError):
            self.raw_writer.set(store.MARKER, 'denied')
        self.assertEqual(self.admin.get(store.MARKER), b'sandbox')

    def test_misprovisioned_writer_refuses_whole_batch_before_first_set(self):
        first, second = [
            self.change(n, '2030-01-01T00:00:00.000001Z' + '0' * 19) for n in (11, 12)
        ]
        marker = '~' + store.MARKER
        cells = '~' + store.PREFIX + '[0-9]*'
        first_only = '~' + store.PREFIX + first.key + ':*'
        self.admin.execute_command(
            'ACL',
            'SETUSER',
            'fixture_writer',
            'clearselectors',
            f'(+eval {marker} {cells})',
            f'(+get +pttl {marker} {cells})',
            f'(+set {first_only})',
        )
        with self.assertRaises(Unavailable):
            self.writer.write([first, second])
        self.assertEqual(
            [r[0] for r in self.cache.read([first.key, second.key])],
            ['MISSING', 'MISSING'],
        )

    def test_distributed_user_limit_is_not_machine_or_worker_local(self):
        for token in ['first', 'second']:
            self.assertTrue(self.cache.lease(1, token, 'acquire'))
        self.assertFalse(self.cache.lease(1, 'third', 'acquire'))
        self.assertTrue(self.cache.lease(2, 'other', 'acquire'))
        self.cache.lease(1, 'first', 'release')
        self.assertFalse(self.cache.lease(1, 'first', 'renew'))
        self.assertTrue(self.cache.lease(1, 'third', 'acquire'))

    def test_persistent_or_lengthened_sample_is_not_fresh(self):
        change = self.change(1, '2030-01-01T00:00:00.000001Z' + '0' * 19)
        self.writer.write([change])
        _, key = self.cache._keys(change.key)
        self.admin.pexpire(key, 120000)
        with self.assertRaises(Unavailable):
            self.cache.read([change.key])
        self.admin.persist(key)
        with self.assertRaises(Unavailable):
            self.cache.read([change.key])
