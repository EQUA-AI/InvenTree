"""Unit and integration tests for FoundryPumphouseConnector."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import TestCase, override_settings

from assets.health_models import HealthSource, MachineSignalBinding, MachineSignalState
from assets.ingestion_models import IngestionCheckpoint
from assets.models import AssetMachine, Client
from assets.tasks import poll_cosmos_pumphouse_sources
from machine_health.connectors.base import (
    PUMPHOUSE_CONNECTOR_TYPES,
    get_connector,
    pumphouse_connector_class,
)
from machine_health.connectors.cosmos_pumphouse import bucket_of
from machine_health.connectors.foundry_pumphouse import (
    FoundryConfigError,
    FoundryHTTPError,
    FoundryPumphouseConnector,
    _clear_caches,
)
from machine_health.services.series import read_series

STATION_UUID = 'bafc976f-1ccc-4a91-aaa6-c3eac2470d36'


def _sensor_doc(
    *,
    binding_id: int,
    machine_pk: int,
    external_key: str,
    is_categorical: bool = False,
    latest_num=None,
    latest_text=None,
    latest_ms: int | None = 1753988395099,
    quality: str = 'GOOD',
):
    return {
        'bindingKey': f'aimms-dev:inventree_dev:binding:{binding_id}',
        'machineKey': f'aimms:epconchat-dev:machine:{machine_pk}',
        'externalKey': external_key,
        'isCategorical': is_categorical,
        'latestNumericValue': latest_num,
        'latestTextValue': latest_text,
        'latestObservedMs': str(latest_ms) if latest_ms is not None else None,
        'latestQuality': quality,
        'pointCount': '443482',
    }


class FoundryPumphouseConnectorTests(TestCase):
    """Exercise Ontology sensor discovery, Time Series v2 reads, and ingest."""

    @classmethod
    def setUpTestData(cls):
        """Seed one Cedar Creek style station, pump, source, checkpoint, and bindings."""
        cls.client_obj = Client.objects.create(
            name='Cedar Creek Test', code='cedar-creek-test', active=True
        )
        cls.station = AssetMachine.objects.create(
            name='Cedar Creek Station',
            client=cls.client_obj,
            asset_type='pumphouse',
            source_namespace='cosmos_pumphouse',
            source_entity_uuid=STATION_UUID,
            active=True,
        )
        cls.pump = AssetMachine.objects.create(
            name='Pump 08',
            client=cls.client_obj,
            parent=cls.station,
            asset_type='pump',
            source_key='P8',
            active=True,
        )
        cls.source = HealthSource.objects.create(
            name='Cedar Creek Foundry Test',
            client=cls.client_obj,
            connector_type='foundry_pumphouse',
            active=True,
            config={
                'foundry_host': 'https://equaai.palantirfoundry.com',
                'foundry_ontology': 'ontology-test',
                'machine_key_prefix': 'aimms:epconchat-dev:machine:',
                'stations': [STATION_UUID],
                'data_ranges': {
                    STATION_UUID: {
                        'from': '2025-07-01T03:00:02.525000+00:00',
                        'to': '2025-08-01T02:59:55.099000+00:00',
                    }
                },
            },
        )
        cls.checkpoint = IngestionCheckpoint.objects.create(
            source=cls.source,
            station=cls.station,
            station_uuid=STATION_UUID,
            hour_bucket=str(bucket_of(1751338802525)),
            sub_time_period=1751338802525,
            active=True,
        )
        cls.flow_binding = MachineSignalBinding.objects.create(
            machine=cls.pump,
            source=cls.source,
            external_key='/pd/P8/dv',
            display_name='Discharge flow',
            unit='cusec',
            active=True,
        )
        cls.status_binding = MachineSignalBinding.objects.create(
            machine=cls.pump,
            source=cls.source,
            external_key='/pd/P8/st',
            display_name='Equipment Status',
            unit='',
            active=True,
        )
        cls.station_status = MachineSignalBinding.objects.create(
            machine=cls.station,
            source=cls.source,
            external_key='/st',
            display_name='Station status',
            unit='',
            active=True,
        )

    def setUp(self):
        """Reset module caches and supply synthetic OAuth env credentials."""
        _clear_caches()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    'AIMMS_PALANTIR_CLIENT_ID': 'synthetic-client-id',
                    'AIMMS_PALANTIR_CLIENT_SECRET': 'synthetic-client-secret',
                },
            )
        )

    def _mock_http(self, *, points_by_pk=None, fail_on_stream=None):
        """Build a deterministic fake ``_http_json`` handler for Foundry v2 APIs."""
        calls = []
        station_sensors = [
            _sensor_doc(
                binding_id=101,
                machine_pk=self.station.pk,
                external_key='/st',
                is_categorical=True,
                latest_text='Running',
            )
        ]
        pump_sensors = [
            _sensor_doc(
                binding_id=739,
                machine_pk=self.pump.pk,
                external_key='/pd/P8/dv',
                is_categorical=False,
                latest_num=42.5,
            ),
            _sensor_doc(
                binding_id=711,
                machine_pk=self.pump.pk,
                external_key='/pd/P8/st',
                is_categorical=True,
                latest_text='Idle',
            ),
            _sensor_doc(
                binding_id=799,
                machine_pk=self.pump.pk,
                external_key='/pd/P8/empty',
                is_categorical=False,
                latest_num=None,
                latest_ms=None,
                quality='NO_DATA',
            ),
        ]
        points_map = points_by_pk or {
            'aimms-dev:inventree_dev:binding:739': [
                {'time': '2025-07-07T00:00:05.000Z', 'value': 12.25},
                {'time': '2025-07-07T00:15:05.000Z', 'value': 18.75},
                {'time': '2025-07-07T00:45:05.000Z', 'value': 0.0},
            ],
            'aimms-dev:inventree_dev:binding:711': [
                {'time': '2025-07-07T00:00:05.000Z', 'value': 'Idle'},
                {'time': '2025-07-07T00:30:05.000Z', 'value': 'Running'},
            ],
        }

        def handler(url, *, method='GET', headers=None, body=None, timeout=15.0):
            calls.append((method, url))
            if url.endswith('/multipass/api/oauth2/token'):
                return {'access_token': 'synthetic-token', 'expires_in': 3600}
            if f'machine%3A{self.station.pk}/links/' in url:
                return {'data': station_sensors}
            if f'machine%3A{self.pump.pk}/links/' in url:
                return {'data': pump_sensors}
            if url.endswith('/timeseries/timeSeriesId/streamPoints'):
                if fail_on_stream is not None:
                    raise fail_on_stream
                req_body = json.loads(body.decode('utf-8'))
                start = datetime.fromisoformat(
                    req_body['range']['startTime'].replace('Z', '+00:00')
                )
                end = datetime.fromisoformat(
                    req_body['range']['endTime'].replace('Z', '+00:00')
                )
                for bkey, pts in points_map.items():
                    if bkey.replace(':', '%3A') in url:
                        matched = [
                            p
                            for p in pts
                            if start
                            <= datetime.fromisoformat(p['time'].replace('Z', '+00:00'))
                            < end
                        ]
                        return {'data': matched}
                return {'data': []}
            raise AssertionError(f'Unexpected Foundry URL: {url}')

        return handler, calls

    def test_connector_is_registered_and_resolved_for_station_and_pump(self):
        """Registry resolves ``foundry_pumphouse`` identically to Cosmos connectors."""
        self.assertIn('foundry_pumphouse', PUMPHOUSE_CONNECTOR_TYPES)
        self.assertIs(
            pumphouse_connector_class('foundry_pumphouse'), FoundryPumphouseConnector
        )
        conn = get_connector(self.source, machine=self.pump)
        self.assertIsInstance(conn, FoundryPumphouseConnector)
        self.assertEqual(conn.station, STATION_UUID)

    def test_check_and_read_latest_preserve_numeric_and_canonical_status_codes(self):
        """Latest reads map Idle/Running back to I/R, skip NO_DATA, and cache token."""
        handler, calls = self._mock_http()
        with patch(
            'machine_health.connectors.foundry_pumphouse._http_json',
            side_effect=handler,
        ):
            conn = FoundryPumphouseConnector(self.source, station_uuid=STATION_UUID)
            self.assertEqual(conn.check(), (True, 'OK'))
            readings = conn.read_latest([
                '/pd/P8/dv',
                '/pd/P8/st',
                '/st',
                '/pd/P8/empty',
            ])

        by_key = {r.external_key: r for r in readings}
        self.assertEqual(set(by_key), {'/pd/P8/dv', '/pd/P8/st', '/st'})
        self.assertEqual(by_key['/pd/P8/dv'].value, 42.5)
        self.assertEqual(by_key['/pd/P8/st'].value, 'I')
        self.assertEqual(by_key['/st'].value, 'R')
        # Token minted only once across check() + read_latest().
        token_calls = [c for c in calls if c[1].endswith('/oauth2/token')]
        self.assertEqual(len(token_calls), 1)

    def test_check_classifies_auth_throttle_and_config_failures_cleanly(self):
        """Provider errors collapse to ERROR_CODES without leaking details."""
        for exc, expected in (
            (FoundryHTTPError(401), 'AUTH'),
            (FoundryHTTPError(403), 'AUTH'),
            (FoundryHTTPError(404), 'NOT_FOUND'),
            (FoundryHTTPError(429), 'THROTTLED'),
            (TimeoutError('timed out'), 'NETWORK'),
        ):
            _clear_caches()
            with (
                self.subTest(expected=expected),
                patch(
                    'machine_health.connectors.foundry_pumphouse._http_json',
                    side_effect=exc,
                ),
            ):
                conn = FoundryPumphouseConnector(self.source, station_uuid=STATION_UUID)
                self.assertEqual(conn.check(), (False, expected))

        _clear_caches()
        with patch.dict(os.environ, {'AIMMS_PALANTIR_CLIENT_ID': ''}):
            conn = FoundryPumphouseConnector(self.source, station_uuid=STATION_UUID)
            self.assertEqual(conn.check(), (False, 'CONFIG'))

    def test_read_windows_and_sample_windows_preserve_zero_and_status(self):
        """Complete, <=24h chunked, and >24h multi-day sampled reads work cleanly."""
        start = datetime(2025, 7, 7, 0, 0, 0, tzinfo=timezone.utc)
        end = datetime(2025, 7, 7, 1, 0, 0, tzinfo=timezone.utc)
        handler, _ = self._mock_http()
        with patch(
            'machine_health.connectors.foundry_pumphouse._http_json',
            side_effect=handler,
        ):
            conn = FoundryPumphouseConnector(self.source, station_uuid=STATION_UUID)
            full = conn.read_windows(['/pd/P8/dv', '/pd/P8/st'], start, end)
            self.assertEqual([r.value for r in full['/pd/P8/dv']], [12.25, 18.75, 0.0])
            self.assertEqual([r.value for r in full['/pd/P8/st']], ['I', 'R'])

            sampled_1h = conn.sample_windows(
                ['/pd/P8/dv', '/pd/P8/st'], start, end, slots=4
            )
            self.assertEqual(sampled_1h.slots, 4)
            self.assertEqual(
                [r.value for r in sampled_1h.readings['/pd/P8/dv']], [12.25, 18.75, 0.0]
            )
            self.assertEqual(
                [r.value for r in sampled_1h.readings['/pd/P8/st']], ['I', 'R']
            )

            # Multi-day (> 24h) probe path
            day_start = datetime(2025, 7, 7, 0, 0, 0, tzinfo=timezone.utc)
            day_end = day_start + timedelta(days=3)
            sampled_3d = conn.sample_windows(['/pd/P8/dv'], day_start, day_end, slots=3)
            self.assertEqual(sampled_3d.slots, 3)
            self.assertEqual(
                [r.value for r in sampled_3d.readings['/pd/P8/dv']], [12.25]
            )

    def test_read_series_integrates_with_display_shift_without_cosmos(self):
        """Existing ``read_series`` serves Foundry readings with shifted live clocks."""
        handler, _ = self._mock_http()
        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        # Shift moves 2025-08-01T02:59:55.099Z -> now; compute wall start for 2025-07-07T00:00Z.
        recorded_end = datetime(2025, 8, 1, 2, 59, 55, 99000, tzinfo=timezone.utc)
        shift = now - recorded_end
        wall_start = datetime(2025, 7, 7, 0, 0, 0, tzinfo=timezone.utc) + shift
        wall_end = wall_start + timedelta(hours=1)

        with patch(
            'machine_health.connectors.foundry_pumphouse._http_json',
            side_effect=handler,
        ):
            payload = read_series(
                self.pump,
                binding_ids=[self.flow_binding.pk, self.status_binding.pk],
                start=wall_start,
                end=wall_end,
                points=24,
                now=now,
            )

        by_id = {entry['binding_id']: entry for entry in payload['series']}
        self.assertTrue(by_id[self.flow_binding.pk]['available'])
        self.assertEqual(
            [s['v'] for s in by_id[self.flow_binding.pk]['samples']],
            [12.25, 18.75, 0.0],
        )
        self.assertTrue(by_id[self.status_binding.pk]['available'])
        self.assertEqual(
            [s['v'] for s in by_id[self.status_binding.pk]['samples']], [0.0, 1.0]
        )
        self.assertEqual(
            [s['raw'] for s in by_id[self.status_binding.pk]['samples']], ['I', 'R']
        )

    @override_settings(
        AIMMS_COSMOS_PUMPHOUSE_ENABLED=False, AIMMS_FOUNDRY_PUMPHOUSE_ENABLED=True
    )
    def test_scheduled_poll_and_ingest_update_signal_state_and_checkpoint(self):
        """Foundry polling runs independently of Cosmos flag and writes signal state."""
        handler, _ = self._mock_http()
        with patch(
            'machine_health.connectors.foundry_pumphouse._http_json',
            side_effect=handler,
        ):
            attempted = poll_cosmos_pumphouse_sources()

        self.assertEqual(attempted, 1)
        self.checkpoint.refresh_from_db()
        self.assertEqual(self.checkpoint.sub_time_period, 1753988395099)
        self.assertEqual(self.checkpoint.last_error_code, '')
        flow_state = MachineSignalState.objects.get(binding=self.flow_binding)
        self.assertEqual(flow_state.value['value'], 42.5)
        status_state = MachineSignalState.objects.get(binding=self.status_binding)
        self.assertEqual(status_state.value['value'], 'I')

    def test_ingest_refuses_mismatched_client_ownership(self):
        """Checkpoint ownership mismatch fails closed with FoundryConfigError."""
        other_client = Client.objects.create(
            name='Foreign Client', code='foreign-client', active=True
        )
        foreign_source = HealthSource.objects.create(
            name='Foreign Foundry Source',
            client=other_client,
            connector_type='foundry_pumphouse',
            active=True,
            config={'stations': [STATION_UUID]},
        )
        conn = FoundryPumphouseConnector(foreign_source, station_uuid=STATION_UUID)
        with self.assertRaises(FoundryConfigError):
            conn.ingest(self.checkpoint)
