"""Explicit human-only annotation of a completed native closure. No lifecycle/effect calls."""

import time
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404

from assets.health_models import MachineAnomaly
from tasks.diagnostic_clock import orm_instant
from tasks.diagnostic_models import VerifiedTechnicianFinding
from tasks.diagnostic_policy import findings_enabled
from tasks.permissions import require_permission
from tasks.scope import scoped_machines, scoped_work_orders
from tasks.services.closeout_amend import (
    VERIFY_CLOSEOUT,
    VerificationError,
    _require_completed_closure,
)
from tasks.workorder_models import WorkOrderCloseout


class FindingConflict(Exception):
    """The reviewed closure changed or a different finding is already recorded."""


@dataclass(frozen=True, slots=True, repr=False)
class PriorFinding:
    id: int
    work_order_id: int
    anomaly_id: int
    confirmed_cause: str
    corrective_action: str
    outcome: str
    verified_by: int
    verified_at: str
    evidence_package_id: str


def work_for(actor, pk, *, lock=False):
    if not findings_enabled():
        raise Http404
    machines = scoped_machines(actor).filter(active=True, client__active=True)
    rows = scoped_work_orders(actor).filter(pk=pk, machine__in=machines)
    if lock:
        rows = rows.select_for_update(of=('self',))
    w = rows.first()
    if w is None:
        raise Http404
    return w


def _eligible(actor, machine_id):
    # Both native parent rows must STILL describe the captured Work, machine and tenant.
    return (
        VerifiedTechnicianFinding.objects.filter(
            closeout__work_order__in=scoped_work_orders(actor),
            anomaly__work_order_id=F('closeout__work_order_id'),
            anomaly__machine__in=scoped_machines(actor).filter(
                active=True, client__active=True
            ),
            machine_pk=machine_id,
            closeout__work_order__machine_id=F('machine_pk'),
            anomaly__machine_id=F('machine_pk'),
            client_pk=F('anomaly__machine__client_id'),
        )
        .filter(
            Q(work_customer_pk=F('closeout__work_order__customer_id'))
            | Q(
                work_customer_pk__isnull=True,
                closeout__work_order__customer_id__isnull=True,
            )
        )
        .order_by('-verified_at', '-pk')
    )


def _projection(rows):
    return tuple(
        PriorFinding(
            r.pk,
            r.closeout.work_order_id,
            r.anomaly_id,
            r.confirmed_cause,
            r.corrective_action,
            r.outcome,
            r.verified_by_id,
            orm_instant(r.verified_at).isoformat(),
            r.evidence_package_id,
        )
        for r in rows.select_related('closeout')[:20]
    )


def prior_findings(actor, work):
    return _projection(
        _eligible(actor, work.machine_id).filter(closeout__work_order=work)
    )


def diagnostic_history(actor, root, matched_work, prior_ids):
    # A past occurrence is eligible only if the bound v1 package verified BOTH
    # its Work and its anomaly; a native exact current link is independent of it.
    selection = Q(pk__in=[])
    if root.linked_order:
        selection |= Q(
            closeout__work_order_id=root.linked_order, anomaly_id=root.anomaly_id
        )
    if matched_work and prior_ids:
        selection |= Q(
            closeout__work_order_id__in=matched_work, anomaly_id__in=prior_ids
        )
    return _projection(
        _eligible(actor, root.selection.machine_id).filter(
            selection, client_pk=root.client_id
        )
    )


def can_verify(actor, work, closeout):
    if (
        closeout is None
        or not actor.has_perm(VERIFY_CLOSEOUT)
        or getattr(settings, 'AIMMS_CLOSEOUT_VERIFY_POLICY', 'off')
        not in ('optional', 'supervisor')
        or (
            getattr(settings, 'AIMMS_CLOSEOUT_VERIFY_SEPARATION', True)
            and closeout.completed_by_id == actor.pk
        )
    ):
        return False
    try:
        _require_completed_closure(work, VerificationError, 'annotated')
    except VerificationError:
        return False
    return True


def _match(request, proof, pk):
    from ai.core.integrations.foundry.diagnostic_provenance import (
        native_root,
        root_stamp,
    )
    from ai.core.integrations.foundry.evidence_wire import require

    actor, p, root, ref = native_root(request, proof['selection'], proof['turn'])
    require(
        root.link_verified
        and proof['subject'] == p.subject
        and proof['work'] == root.linked_order == pk
        and proof['anomaly'] == root.anomaly_id
        and proof['root'] == root_stamp(root)
        and proof['ref'] == ref['ref']
        and 'work_orders' in root.sections()
        and time.time() < min(ref['expires'], proof['expires'])
    )
    return actor, p, root


def attest(request, work_id, data):
    from ai.core.integrations.foundry.diagnostic_provenance import (
        fingerprint,
        open_link,
        renew_grant,
    )
    from ai.core.integrations.foundry.evidence_wire import require

    work = work_for(request.user, work_id)
    require_permission(request.user, VERIFY_CLOSEOUT)
    if not can_verify(request.user, work, getattr(work, 'structured_closeout', None)):
        raise PermissionDenied
    proof = open_link(data['evidence_reference'])
    actor, p, root = _match(request, proof, work_id)
    # Never hold a database lock while waiting for a broker. No telemetry pull.
    expires = renew_grant(p, root, proof['grant'])
    with transaction.atomic():
        work = work_for(actor, work_id, lock=True)
        closeout = (
            WorkOrderCloseout.objects.select_for_update()
            .filter(work_order=work)
            .first()
        )
        anomaly = (
            MachineAnomaly.objects.select_for_update()
            .filter(pk=root.anomaly_id, work_order=work, machine_id=work.machine_id)
            .first()
        )
        actor, _, fresh = _match(request, proof, work_id)
        require(fresh == root and anomaly is not None and findings_enabled())
        if not can_verify(actor, work, closeout):
            raise PermissionDenied
        require(
            fingerprint('work-scope', [work.pk, work.customer_id, work.machine_id])
            == proof['work_scope']
        )
        if not (
            data['expected_version'] == work.lifecycle_version == proof['version']
            and data['closeout_id'] == closeout.pk == proof['closeout']
        ):
            raise FindingConflict
        values = {
            k: data[k] for k in ('confirmed_cause', 'corrective_action', 'outcome')
        }
        require(time.time() < min(expires, proof['expires']))
        row, created = VerifiedTechnicianFinding.objects.get_or_create(
            closeout=closeout,
            anomaly=anomaly,
            defaults={
                **values,
                'verified_by': actor,
                'machine_pk': work.machine_id,
                'client_pk': root.client_id,
                'work_customer_pk': work.customer_id,
                'closeout_version': work.lifecycle_version,
                'evidence_package_id': proof['package'],
            },
        )
        if not created and (
            row.client_pk != root.client_id
            or row.machine_pk != work.machine_id
            or row.work_customer_pk != work.customer_id
            or row.closeout_version != work.lifecycle_version
            or row.verified_by_id != actor.pk
            or row.evidence_package_id != proof['package']
            or any(getattr(row, k) != v for k, v in values.items())
        ):
            raise FindingConflict
        # auto_now_add supplies the actual model clock. Reject a lossy attestation
        # inside the transaction, including a write which waited past the lease.
        orm_instant(row.verified_at)
        require(time.time() < min(expires, proof['expires']))
        return row.pk, created
