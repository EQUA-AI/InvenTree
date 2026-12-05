"""Local administrative enrollment, separate from SHADOW and work-order registration."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from assets.models import AssetMachine, Client
from foundry_notifications.anomaly_auth import PRODUCER, valid_refs
from foundry_notifications.models import FoundryAnomalyProducer


class Command(BaseCommand):
    """Register a complete scope or revoke it. Never accept or print secret values."""

    help = 'Manage dedicated anomaly-upsert enrollment (platform credential references only).'

    def add_arguments(self, parser):
        """Require an explicit operation; no metadata-only implicit reactivation."""
        parser.add_argument('key')
        choice = parser.add_mutually_exclusive_group(required=True)
        choice.add_argument('--enroll', action='store_true')
        choice.add_argument('--revoke', action='store_true')
        parser.add_argument('--client', type=int)
        parser.add_argument('--machine', action='append', type=int, default=[])
        parser.add_argument('--key-ref', action='append', default=[])
        parser.add_argument('--rate', type=int)

    @transaction.atomic
    def handle(self, *args, **options):
        """Replace all grants atomically; revocation also works with the receiver off."""
        key = options['key']
        if not PRODUCER.fullmatch(key):
            raise CommandError('Invalid producer key.')
        producers = FoundryAnomalyProducer.objects.select_for_update()
        if options['revoke']:
            if (
                options['client'] is not None
                or options['machine']
                or options['key_ref']
                or options['rate'] is not None
            ):
                raise CommandError('Do not combine revocation and enrollment fields.')
            producer = producers.filter(key=key).first()
            if producer is None:
                raise CommandError('No such enrollment.')
            producer.allow_anomaly_upsert = False
            producer.key_refs = []
            producer.save(update_fields=['allow_anomaly_upsert', 'key_refs'])
            producer.allowed_machines.clear()
            self.stdout.write('Anomaly-upsert enrollment revoked.')
            return
        refs, ids = options['key_ref'], options['machine']
        rate = 60 if options['rate'] is None else options['rate']
        if (
            not options['client']
            or not ids
            or len(set(ids)) != len(ids)
            or not valid_refs(refs)
            or not 1 <= rate <= 600
        ):
            raise CommandError(
                'Enrollment requires one client, distinct machines, one or two distinct key refs and rate 1..600.'
            )
        producer = producers.filter(key=key).first()
        client = (
            Client.objects
            .select_for_update()
            .filter(pk=options['client'], active=True)
            .first()
        )
        if client is None:
            raise CommandError('Client is unknown or inactive.')
        if producer is not None and producer.client_id != client.pk:
            raise CommandError('Use a new producer identity for a different client.')
        machines = list(
            AssetMachine.objects
            .select_for_update()
            .filter(pk__in=ids, client=client, active=True)
            .order_by('pk')
        )
        if len(machines) != len(ids):
            raise CommandError('Not every machine belongs to this active client.')
        if producer is None:
            producer = FoundryAnomalyProducer(key=key, client=client)
        producer.allow_anomaly_upsert = True
        producer.key_refs = refs
        producer.rate_limit_per_minute = rate
        producer.save()
        producer.allowed_machines.set(machines)
        self.stdout.write(
            'Anomaly-upsert enrollment stored; this does not enable delivery.'
        )
