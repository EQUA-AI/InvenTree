"""Native threshold writer selection. No scheduler, credentials, detection or transport."""

import logging
from uuid import UUID, uuid4

from django.conf import settings
from django.db import connection, transaction
from django.db.models import CharField, Func, Q, Value
from django.utils import timezone

from assets.health_models import (
    ACTIVE_ANOMALY_STATUSES,
    AnomalyStatus,
    HealthSource,
    MachineAnomaly,
    MachineSignalBinding,
)
from assets.health_models import DetectionAuthority as Mode
from assets.models import AssetMachine

NATIVE_MODES = (Mode.POLLER, Mode.SHADOW)
log = logging.getLogger('machine_health.threshold_effect')


class AuthorityConflictError(ValueError):
    """Missing ownership, stale operator intent or an unsafe transfer. No implicit fallback."""


def term_producer(revision):
    """Public v1 issuer alias for one managed writer tenure. It grants nothing on its own."""
    if type(revision) is not UUID:
        raise AuthorityConflictError('A managed source term is required.')
    return f'term-{revision.hex}'


def _sqlite_test_fixture():
    # TESTING can be present in an environment using a persistent database. Do
    # not let that marker qualify any file-backed store for writer transfers.
    return (
        connection.vendor == 'sqlite'
        and getattr(settings, 'TESTING', False) is True
        and connection.settings_dict.get('NAME')
        in (':memory:', 'file:memorydb_default?mode=memory&cache=shared')
    )


def receiver_owns(source, producer_key):
    """Called under the current source lock *in addition to* normal producer authorization."""
    if source.detection_authority != Mode.AUTHORITATIVE:
        return False
    if connection.vendor != 'postgresql' and not _sqlite_test_fixture():
        return False
    # The signed producer identifies the exact writer tenure, not just the
    # machine's enrollment. A missing term never grants a receiver access.
    return type(source.detection_revision) is UUID and producer_key == term_producer(
        source.detection_revision
    )


def locked_sources(predicate):
    """Both writers take machine, then source rows by PK before touching bindings or episodes."""
    return (
        HealthSource.objects
        .select_for_update()
        .filter(predicate)
        .only('pk', 'active', 'client_id', 'detection_authority', 'detection_revision')
        .order_by('pk')
    )


def lock_native_sources(machine, standing):
    """Hold the machine and all its relevant source modes until the native pass commits."""
    AssetMachine.objects.select_for_update().values_list('pk', flat=True).get(
        pk=machine.pk
    )
    bindings = MachineSignalBinding.objects.filter(machine=machine, active=True)
    sources = locked_sources(
        Q(pk__in=bindings.values('source_id')) | Q(pk__in=standing.values('source_id'))
    )
    owned = {s.pk for s in sources if s.detection_authority in NATIVE_MODES}
    if owned:
        # A reassignment or re-key between the vote and mutation must not lend the
        # old subject's authority to a new one. State ingestion itself is unchanged.
        list(bindings.select_for_update().order_by('pk').values_list('pk', flat=True))
    return owned


def owns_threshold_write(machine, source, issuer):
    """Fence even a direct source-owned record call. Caller holds an atomic transaction."""
    if not AssetMachine.objects.select_for_update().filter(pk=machine.pk).exists():
        return False
    current = locked_sources(Q(pk=source.pk)).first()
    if current is None or (current.detection_authority, current.detection_revision) != (
        source.detection_authority,
        source.detection_revision,
    ):
        return False
    return (
        current.detection_authority in NATIVE_MODES
        if issuer is None
        else receiver_owns(current, issuer)
    )


@transaction.atomic
def switch_authority(*, source_id, expected, revision, target):
    """Local custodian CAS; never enrolls a producer, enables ingress, sends or closes an episode."""
    if (
        type(source_id) is not int
        or source_id < 1
        or expected not in Mode.values
        or target not in Mode.values
        or (revision is not None and type(revision) is not UUID)
    ):
        raise AuthorityConflictError('Invalid source-authority selection.')
    changing_writer = expected != target and Mode.AUTHORITATIVE in (expected, target)
    query = locked_sources(Q(pk=source_id))
    if changing_writer and connection.vendor == 'postgresql':
        # Read the effective transaction isolation, including any outer atomic block.
        # A tx-start snapshot could miss an occurrence committed while we waited
        # for the source lock. Never change caller isolation or guess from settings.
        query = query.annotate(
            authority_isolation=Func(
                Value('transaction_isolation'),
                function='current_setting',
                output_field=CharField(),
            )
        )
    elif changing_writer and not _sqlite_test_fixture():
        raise AuthorityConflictError('Unqualified writer-transfer backend.')
    row = query.first()
    if row is None or (row.detection_authority, row.detection_revision) != (
        expected,
        revision,
    ):
        raise AuthorityConflictError('Source authority changed or is unavailable.')
    if target == expected:
        return revision
    if (
        changing_writer
        and connection.vendor == 'postgresql'
        and row.authority_isolation != 'read committed'
    ):
        raise AuthorityConflictError(
            'Writer transfer requires a fresh committed snapshot.'
        )
    if target == Mode.AUTHORITATIVE and (
        expected != Mode.SHADOW or not row.active or row.client_id is None
    ):
        raise AuthorityConflictError(
            'An active, client-owned shadow source is required.'
        )
    if (
        changing_writer
        and MachineAnomaly.objects.filter(
            source_id=source_id,
            detector='threshold',
            status__in=(*ACTIVE_ANOMALY_STATUSES, AnomalyStatus.SUPPRESSED),
        ).exists()
    ):
        raise AuthorityConflictError(
            'Standing threshold occurrences must finish under their current writer.'
        )
    fresh = uuid4()
    changed = HealthSource.objects.filter(
        pk=source_id, detection_authority=expected, detection_revision=revision
    ).update(
        detection_authority=target, detection_revision=fresh, updated_at=timezone.now()
    )
    if changed != 1:
        raise AuthorityConflictError('Source authority changed.')
    return fresh


def observe_effect(writer, outcome):
    """One low-cardinality signal after commit. No payload, IDs, feature switch or alert delivery."""
    transaction.on_commit(
        lambda: log.info('threshold_effect writer=%s outcome=%s', writer, outcome),
        robust=True,
    )
