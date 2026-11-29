"""Register, scope, rotate or disable a Foundry notification producer.

Secrets are never entered, printed or stored here: only the *names* (refs) of
entries in the deployment's ``AIMMS_FOUNDRY_NOTIFICATION_SECRETS`` mapping.

    manage.py foundry_notification_producer foundry-aimms-dev \
        --client-code internal --machine 102 --secret-ref foundry-aimms-dev/2026-11
    manage.py foundry_notification_producer foundry-aimms-dev --show
    manage.py foundry_notification_producer foundry-aimms-dev --deactivate
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from assets.models import AssetMachine, Client
from foundry_notifications.authentication import (
    MAX_SECRET_REFS,
    MIN_SECRET_LENGTH,
    configured_secrets,
)
from foundry_notifications.models import FoundryNotificationProducer


class Command(BaseCommand):
    """Configure one producer's identity and scope."""

    help = 'Register or update a Foundry notification producer (no secret values).'

    def add_arguments(self, parser):
        """Producer key, scope and secret references."""
        parser.add_argument('key')
        parser.add_argument('--client-code')
        parser.add_argument('--machine', type=int, action='append', default=[])
        parser.add_argument(
            '--secret-ref',
            action='append',
            default=[],
            help='Replace the secret refs (repeat for rotation, at most two)',
        )
        parser.add_argument('--rate', type=int)
        parser.add_argument('--deactivate', action='store_true')
        parser.add_argument('--show', action='store_true')

    def handle(self, *args, **options):
        """Apply the requested change and print the resulting configuration."""
        if getattr(settings, 'AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED', False) is not True:
            raise CommandError(
                'AIMMS_FOUNDRY_NOTIFICATIONS_ENABLED is off; this is development-only.'
            )
        key = options['key']
        producer = FoundryNotificationProducer.objects.filter(key=key).first()

        if options['show']:
            if producer is None:
                raise CommandError(f'No producer {key!r}.')
            self._print(producer)
            return

        if options['deactivate']:
            if producer is None:
                raise CommandError(f'No producer {key!r}.')
            producer.active = False
            producer.save(update_fields=['active', 'updated_at'])
            self._print(producer)
            return

        refs = options['secret_ref']
        if len(refs) > MAX_SECRET_REFS:
            raise CommandError(f'At most {MAX_SECRET_REFS} secret refs.')

        with transaction.atomic():
            if producer is None:
                if not options['client_code'] or not options['machine'] or not refs:
                    raise CommandError(
                        'A new producer needs --client-code, --machine and --secret-ref.'
                    )
                client = self._client(options['client_code'])
                producer = FoundryNotificationProducer(key=key, client=client)
            elif options['client_code']:
                producer.client = self._client(options['client_code'])

            if refs:
                producer.secret_refs = refs
            if options['rate'] is not None:
                if not 1 <= options['rate'] <= 600:
                    raise CommandError('--rate must be between 1 and 600.')
                producer.rate_limit_per_minute = options['rate']
            producer.active = True
            producer.save()

            if options['machine']:
                machines = list(
                    AssetMachine.objects.filter(
                        pk__in=options['machine'], client=producer.client, active=True
                    )
                )
                if len(machines) != len(set(options['machine'])):
                    raise CommandError(
                        "Every --machine must be an active machine of the producer's client."
                    )
                producer.allowed_machines.set(machines)
            elif producer.allowed_machines.exclude(client=producer.client).exists():
                raise CommandError(
                    "Allowed machines must belong to the producer's client."
                )

        self._print(producer)

    @staticmethod
    def _client(code):
        client = Client.objects.filter(code=code, active=True).first()
        if client is None:
            raise CommandError(f'No active client with code {code!r}.')
        return client

    def _print(self, producer):
        secrets = configured_secrets()
        self.stdout.write(f'producer: {producer.key} (active={producer.active})')
        self.stdout.write(f'client: {producer.client.code} (pk={producer.client_id})')
        machines = producer.allowed_machines.order_by('pk')
        self.stdout.write(
            'machines: ' + ', '.join(f'{m.pk} {m.name}' for m in machines)
        )
        self.stdout.write(f'rate_limit_per_minute: {producer.rate_limit_per_minute}')
        for ref in producer.secret_refs:
            value = secrets.get(ref)
            ok = isinstance(value, str) and len(value) >= MIN_SECRET_LENGTH
            self.stdout.write(f'secret_ref: {ref} resolves={ok}')
