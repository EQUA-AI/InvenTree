"""Explicit integration-test fixtures for the Foundry SHADOW receiver.

These build an isolated test client, machines and bindings in the test
database. They are not plant data and not operational alarms, and nothing here
is reachable from a deployed endpoint.
"""

import hashlib
import json
import time
import uuid

from django.contrib.auth import get_user_model
from django.test import override_settings

from assets.health_models import HealthSource, MachineSignalBinding, SourceType
from assets.models import AssetMachine, Client
from foundry_notifications.models import FoundryNotificationProducer
from machine_health.connectors.webhook import expected_signature

URL = '/api/integrations/foundry/notifications/'
PRODUCER = 'foundry-aimms-dev'
SECRET_REF = 'test/current'
NEXT_REF = 'test/next'
SECRET = 'fixture-secret-' + 'a' * 40
NEXT_SECRET = 'fixture-next-secret-' + 'b' * 40

#: username -> client id; read by the scope resolver installed for each test.
SCOPES: dict[str, int] = {}


def scope_by_username(actor):
    """Exact client-only grant for the client the test assigned this user."""
    client_id = SCOPES.get(getattr(actor, 'username', None))
    if client_id is None:
        return []
    return [{'customer_id': None, 'site_key': None, 'client_id': client_id}]


class ReceiverFixtureMixin:
    """Two clients, a permitted pump, decoys, a producer and three users."""

    def build_fixture(self):
        """Create the explicit test world and enable the receiver for it."""
        from django.core.cache import cache

        # Throttle windows live in the cache; start every test with a fresh budget.
        cache.clear()
        self.addCleanup(cache.clear)
        suffix = uuid.uuid4().hex[:8]
        self.tenant = Client.objects.create(
            name=f'Fixture {suffix}', code=f'fx-{suffix}'
        )
        self.other_tenant = Client.objects.create(
            name=f'Elsewhere {suffix}', code=f'fx-other-{suffix}'
        )
        source = HealthSource.objects.create(
            name=f'Fixture source {suffix}',
            source_type=SourceType.SCADA,
            connector_type='webhook',
            freshness_threshold_seconds=900,
        )
        self.pump = AssetMachine.objects.create(
            name=f'Fixture Pump 08 {suffix}', client=self.tenant
        )
        self.sibling = AssetMachine.objects.create(
            name=f'Fixture Pump 09 {suffix}', client=self.tenant
        )
        self.foreign = AssetMachine.objects.create(
            name=f'Foreign Pump {suffix}', client=self.other_tenant
        )
        self.binding = MachineSignalBinding.objects.create(
            machine=self.pump,
            source=source,
            external_key=f'FX-{suffix}.MOTOR_TEMP',
            display_name='Motor winding temperature',
            signal_kind='temperature',
            unit='degC',
        )
        self.sibling_binding = MachineSignalBinding.objects.create(
            machine=self.sibling,
            source=source,
            external_key=f'FX-{suffix}.SIB',
            display_name='Sibling signal',
            signal_kind='temperature',
            unit='degC',
        )
        self.foreign_binding = MachineSignalBinding.objects.create(
            machine=self.foreign,
            source=source,
            external_key=f'FX-{suffix}.FOREIGN',
            display_name='Foreign signal',
            signal_kind='temperature',
            unit='degC',
        )
        self.producer = FoundryNotificationProducer.objects.create(
            key=PRODUCER, client=self.tenant, secret_refs=[SECRET_REF]
        )
        self.producer.allowed_machines.set([self.pump])

        User = get_user_model()
        # Holds the work-order role, granted the pump's client.
        self.operator = User.objects.create_superuser(
            'operator', 'op@example.com', 'pw'
        )
        # Holds the role, granted a different client.
        self.elsewhere = User.objects.create_superuser(
            'elsewhere', 'else@example.com', 'pw'
        )
        # Granted the pump's client, but no work-order role.
        self.visitor = User.objects.create_user('visitor', 'visitor@example.com', 'pw')
        SCOPES.clear()
        SCOPES.update({
            'operator': self.tenant.pk,
            'elsewhere': self.other_tenant.pk,
            'visitor': self.tenant.pk,
        })
        self.addCleanup(SCOPES.clear)

        enabled = override_settings(
            AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED=True,
            AIMMS_FOUNDRY_NOTIFICATION_SECRETS={
                SECRET_REF: SECRET,
                NEXT_REF: NEXT_SECRET,
            },
            AIMMS_MAINTENANCE_SCOPE_RESOLVER=(
                'foundry_notifications.tests.fixtures.scope_by_username'
            ),
        )
        enabled.enable()
        self.addCleanup(enabled.disable)

    def event(self, **overrides):
        """A complete, valid v1.0 event for the permitted pump and binding."""
        seed = overrides.pop('seed', 'fixture-1')
        payload = {
            'schema_version': '1.0',
            'producer': PRODUCER,
            'event_id': hashlib.sha256(seed.encode()).hexdigest(),
            'event_type': 'shadow_threshold_candidate_summary',
            'mode': 'SHADOW',
            'recorded': True,
            'machine_id': self.pump.pk,
            'client_id': self.tenant.pk,
            'binding_id': self.binding.pk,
            'severity': 'critical_candidate',
            'signal': {
                'external_key': self.binding.external_key,
                'display_name': 'Motor winding temperature',
                'unit': 'degC',
            },
            'observed_window': {
                'start': '2025-07-12T00:01:00Z',
                'end': '2025-07-12T08:57:00+00:00',
            },
            'measurement_summary': {'count': 42, 'min': 101.5, 'max': 131.25},
            'thresholds': {
                'normal_min': None,
                'normal_max': 110.0,
                'warn_min': None,
                'warn_max': 120.0,
                'critical_min': None,
                'critical_max': 130.0,
            },
            'configuration_version': 'cfg-fixture-1',
            'evidence_limits': {
                'source_quality': 'NOT_AVAILABLE_IN_WIDE_TABLE',
                'voting_confirmed': None,
                'aimms_parity_verified': False,
                'confirmed_fault': False,
                'threshold_time_basis': 'CURRENT_CONFIG_ON_HISTORICAL_RECORDING',
            },
            'source': {
                'dataset_rid': 'ri.foundry.main.dataset.fixture-provenance-only',
                'policy_version': 'policy-fixture-1',
            },
            'generated_at': '2026-11-18T12:00:00Z',
        }
        payload.update(overrides)
        return payload

    def signed_headers(
        self,
        body: bytes,
        *,
        secret=SECRET,
        producer=PRODUCER,
        timestamp=None,
        idempotency_key=None,
    ):
        """Headers a correctly configured producer sends for one attempt."""
        timestamp = str(int(time.time())) if timestamp is None else timestamp
        headers = {
            'HTTP_X_AIMMS_PRODUCER': producer,
            'HTTP_X_AIMMS_TIMESTAMP': timestamp,
            'HTTP_X_AIMMS_DELIVERY': f'attempt-{uuid.uuid4().hex}',
            'HTTP_X_AIMMS_SIGNATURE': expected_signature(secret, timestamp, body),
        }
        if idempotency_key is not None:
            headers['HTTP_IDEMPOTENCY_KEY'] = idempotency_key
        return headers

    def send(self, payload=None, *, body=None, content_type='application/json', **kw):
        """POST one signed attempt; Idempotency-Key defaults to the event id."""
        payload = self.event() if payload is None and body is None else payload
        if body is None:
            body = json.dumps(payload).encode()
        if 'idempotency_key' not in kw and isinstance(payload, dict):
            kw['idempotency_key'] = payload.get('event_id')
        headers = self.signed_headers(body, **kw)
        return self.client.generic('POST', URL, body, content_type, **headers)
