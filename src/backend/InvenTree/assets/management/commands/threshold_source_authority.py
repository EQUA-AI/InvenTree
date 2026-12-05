"""Inspect one source or explicitly compare-and-switch its threshold writer. No remote effects."""

from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from assets.health_models import DetectionAuthority, HealthSource
from machine_health.services.detection_authority import (
    AuthorityConflictError,
    switch_authority,
    term_producer,
)


class Command(BaseCommand):
    """Instance-custodian command; there is no end-user mode-switch endpoint or bulk selector."""

    help = 'Read one threshold writer; changing it requires the exact prior mode and revision.'

    def add_arguments(self, parser):
        """Read-only when only --source is supplied. The literal initial represents no prior switch."""
        parser.add_argument('--source', type=int, required=True)
        parser.add_argument('--to', choices=DetectionAuthority.values)
        parser.add_argument('--expect', choices=DetectionAuthority.values)
        parser.add_argument('--revision')

    def handle(self, *args, **options):
        """Report nonsecret selection/term only; do not print the source or its connector config."""
        source, target, expected, token = (
            options[k] for k in ('source', 'to', 'expect', 'revision')
        )
        if target is None and expected is None and token is None:
            row = (
                HealthSource.objects
                .filter(pk=source)
                .values_list('detection_authority', 'detection_revision')
                .first()
            )
            if row is None:
                raise CommandError('Source unavailable.')
            mode, revision = row
        elif target is not None and expected is not None and token is not None:
            try:
                revision = None if token == 'initial' else UUID(token)
                if revision is not None and str(revision) != token:
                    raise ValueError
                revision = switch_authority(
                    source_id=source,
                    expected=expected,
                    revision=revision,
                    target=target,
                )
            except (AuthorityConflictError, ValueError) as exc:
                raise CommandError(
                    'Invalid, stale, or unsafe source-authority transition.'
                ) from exc
            mode = target
        else:
            raise CommandError('Supply all of --to, --expect and --revision, or none.')
        self.stdout.write(f'mode={mode} revision={revision or "initial"}')
        if mode == DetectionAuthority.AUTHORITATIVE and revision is not None:
            self.stdout.write(
                f'required_producer={term_producer(revision)} (not enrolled by this command)'
            )
