"""Bounded local retention sweep; keep the dedicated purge gate on when draining."""

from django.core.management.base import BaseCommand, CommandError
from tasks.services.diagnostic_audit import purge


class Command(BaseCommand):
    help = 'Purge expired or withdrawn diagnostic turn receipts (no package bodies).'

    def add_arguments(self, parser):
        parser.add_argument('--max-batches', type=int, default=20)

    def handle(self, *args, **options):
        count = 0
        bound = options['max_batches']
        if not 1 <= bound <= 1000:
            raise CommandError('max-batches must be 1..1000')
        for _ in range(bound):
            deleted = purge()
            count += deleted
            if not deleted:
                break
        return str(count)
