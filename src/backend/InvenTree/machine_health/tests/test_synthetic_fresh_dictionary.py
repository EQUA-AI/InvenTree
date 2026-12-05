"""Exercise the pre-review import, not a simulation of a shipped review pack."""

from uuid import uuid4

from django.test import TestCase

from assets.models import Client
from assets.registry import import_dictionary, plan_dictionary, register_station
from assets.registry_models import DictionaryPoint


class SyntheticFreshDictionaryTests(TestCase):
    def test_fresh_import_creates_the_named_points_without_approving_them(self):
        client = Client.objects.create(name='Synthetic import', code='syn-import')
        station = register_station(
            client=client, name='Synthetic station', source_namespace='synthetic',
            source_key='synthetic-station', source_entity_uuid=str(uuid4()),
            public_uuid=str(uuid4()),
        )
        raw = b'{"dex":{"SYNTHETIC_ALPHA":"0","SYNTHETIC_BETA":"0"},"pd":{}}'
        plan = plan_dictionary(station, raw)
        import_dictionary(station, raw, expected_hash=plan['source_hash'])

        # A zero approved count alone would also pass if import dropped both tags.
        expected = ('/dex/SYNTHETIC_ALPHA', '/dex/SYNTHETIC_BETA')
        points = DictionaryPoint.objects.filter(station=station)
        self.assertCountEqual(
            points.filter(path__in=expected).values_list('path', flat=True), expected
        )
        self.assertFalse(points.filter(status='approved').exists())
