"""Concurrent first deliveries of one event race on the database, not in Python."""

import json
import threading

from django.db import connection
from django.test import Client as HttpClient
from django.test import TransactionTestCase, skipUnlessDBFeature

from common.models import NotificationMessage
from foundry_notifications.models import FoundryShadowNotification
from foundry_notifications.services import CATEGORY
from InvenTree.unit_test import PluginRegistryMixin

from .fixtures import URL, ReceiverFixtureMixin

PARALLEL = 6


@skipUnlessDBFeature('has_select_for_update')
class ConcurrentDuplicateTest(
    ReceiverFixtureMixin, PluginRegistryMixin, TransactionTestCase
):
    """Six simultaneous identical posts: one 201, five 200, one receipt."""

    def setUp(self):
        """Explicit fixture world, committed so other connections can see it."""
        super().setUp()
        self.ensurePluginsLoaded(force=True)
        self.build_fixture()

    def test_concurrent_identical_requests_store_one_notification(self):
        """The unique constraint arbitrates; losers answer duplicate."""
        payload = self.event(seed='concurrent')
        body = json.dumps(payload).encode()
        barrier = threading.Barrier(PARALLEL)
        results = []

        def attempt():
            client = HttpClient()
            headers = self.signed_headers(body, idempotency_key=payload['event_id'])
            try:
                barrier.wait()
                response = client.generic(
                    'POST', URL, body, 'application/json', **headers
                )
                results.append((response.status_code, response.json()))
            finally:
                connection.close()

        threads = [threading.Thread(target=attempt) for _ in range(PARALLEL)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        statuses = sorted(status for status, _ in results)
        self.assertEqual(statuses, [200] * (PARALLEL - 1) + [201], results)
        self.assertEqual(len({body['notification_id'] for _, body in results}), 1)
        self.assertEqual(FoundryShadowNotification.objects.count(), 1)
        self.assertEqual(
            NotificationMessage.objects.filter(category=CATEGORY).count(), 1
        )
        self.assertEqual(
            FoundryShadowNotification.objects.get().duplicate_receipts, PARALLEL - 1
        )
