"""Synthetic clock boundaries independent of the native endpoint witnesses."""

from datetime import datetime, timezone

from django.test import SimpleTestCase, override_settings
from django.utils.timezone import override

from tasks.diagnostic_clock import orm_datetime, orm_instant, purge_cutoff
from tasks.diagnostic_policy import (
    Agreement,
    authorized_until,
    effective_deadline,
)

UTC = timezone.utc


@override_settings(USE_TZ=False, TIME_ZONE='America/New_York')
class DiagnosticClockTests(SimpleTestCase):
    def test_z_lease_shortens_local_retention_regardless_of_display_zone(self):
        start = datetime(2024, 1, 15, 12)
        stored = datetime(2024, 1, 15, 12, 2)
        lease = datetime(2024, 1, 15, 17, 0, 30, tzinfo=UTC)
        with override('Asia/Tokyo'):
            limit = authorized_until(start, stored, Agreement('synthetic', 90, lease))
            self.assertEqual(limit, datetime(2024, 1, 15, 12, 0, 30))
            self.assertEqual(orm_instant(limit), lease)

    def test_elapsed_seconds_cross_the_spring_jump(self):
        start = datetime(2024, 3, 10, 1, 59, 45)
        stored = datetime(2024, 3, 10, 4)
        policy = Agreement('synthetic', 30, datetime(2024, 3, 11, tzinfo=UTC))
        self.assertEqual(authorized_until(start, stored, policy), datetime(2024, 3, 10, 3, 0, 15))

    def test_gap_and_both_folds_cannot_establish_naive_provenance(self):
        for wall in (datetime(2024, 3, 10, 2, 30), datetime(2024, 11, 3, 1, 30)):
            for fold in (0, 1):
                with self.subTest(wall=wall, fold=fold), self.assertRaises(ValueError):
                    orm_instant(wall.replace(fold=fold))
        for hour in (5, 6):
            with self.subTest(hour=hour), self.assertRaises(ValueError):
                orm_datetime(datetime(2024, 11, 3, hour, 30, tzinfo=UTC))

    def test_purge_cannot_take_a_later_fold_for_an_expired_row(self):
        wall = datetime(2024, 11, 3, 1, 15)
        cutoff = purge_cutoff(datetime(2024, 11, 3, 5, 30, tzinfo=UTC))
        self.assertGreater(wall, cutoff)
        self.assertEqual(cutoff, datetime(2024, 11, 3, 0, 59, 59, 999999))
        self.assertLessEqual(wall, purge_cutoff(datetime(2024, 11, 3, 6, 30, tzinfo=UTC)))

    def test_absolute_shortening_needs_no_lossy_orm_round_trip_on_read(self):
        start, stored = datetime(2024, 11, 3, 0), datetime(2024, 11, 3, 3)
        for hour in (5, 6):
            lease = datetime(2024, 11, 3, hour, 30, tzinfo=UTC)
            policy = Agreement('synthetic', 86400, lease)
            self.assertEqual(effective_deadline(start, stored, policy), lease)
            with self.assertRaises(ValueError):
                authorized_until(start, stored, policy)

    def test_missing_and_out_of_calendar_range_are_not_substituted(self):
        with self.assertRaises(ValueError):
            orm_instant(None)
        with self.assertRaises((ValueError, OverflowError)):
            orm_instant(datetime.max)

    @override_settings(USE_TZ=True)
    def test_aware_storage_keeps_distinct_instants_and_rejects_naive_input(self):
        for hour in (5, 6):
            absolute = datetime(2024, 11, 3, hour, 30, tzinfo=UTC)
            self.assertEqual(orm_instant(orm_datetime(absolute)), absolute)
        with self.assertRaises(ValueError):
            orm_instant(datetime(2024, 11, 3, 1, 30))
