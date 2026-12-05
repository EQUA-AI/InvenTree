"""A station-qualified exclusion must not disarm a namesake on another station."""

import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase

from assets.health_models import HealthSource, MachineSignalBinding
from assets.models import AssetMachine, Client, DictionaryPoint


class SyntheticStationLimitScopeTests(TestCase):
    def test_disarm_is_scoped_by_station_even_when_the_signal_key_repeats(self):
        key = '/dex/SYNTHETIC_PROBE'
        client = Client.objects.create(name='Synthetic limits', code='syn-limits')
        bindings = []
        for station_key in ('synthetic-a', 'synthetic-b'):
            station = AssetMachine.objects.create(
                name=station_key, asset_type='pumphouse', client=client,
                source_namespace='synthetic', source_key=station_key,
                source_entity_uuid=str(uuid4()),
            )
            source = HealthSource.objects.create(
                name=station_key, client=client, source_type='iot', active=True,
                connector_type='cosmos_pumphouse',
                config={'endpoint': 'https://example.invalid/',
                        'database': 'synthetic', 'readings_container': 'synthetic'},
            )
            point = DictionaryPoint.objects.create(
                station=station, machine=station, path=key, raw_tag=key,
                status='approved', data_type='number', unit='degC',
            )
            bindings.append(MachineSignalBinding.objects.create(
                source=source, machine=station, dictionary_point=point,
                external_key=key, display_name='Synthetic probe', unit='degC',
                active=True, warn_max=10, critical_max=20,
            ))

        # Equal starting bounds make accidental removal on either station visible.
        document = {'schema_version': 1, 'limits': [{
            'family': 'Synthetic probe', 'match': '^/dex/SYNTHETIC_PROBE$',
            'unit': 'degC', 'warn_max': 10, 'critical_max': 20,
            'citation': 'Synthetic test specification',
            'reasoning': 'Test station selection, not operating temperatures.',
            'exclude': [{'station': 'synthetic-a', 'key': key,
                         'reason': 'Deliberate first-station exclusion for this test.'}],
        }]}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'synthetic-limits.json'
            path.write_text(json.dumps(document), encoding='utf-8')
            call_command('apply_signal_limits', limits=path, stdout=StringIO())

        excluded, retained = bindings
        excluded.refresh_from_db()
        retained.refresh_from_db()
        self.assertEqual((excluded.warn_max, excluded.critical_max), (None, None))
        self.assertEqual((retained.warn_max, retained.critical_max), (10, 20))
