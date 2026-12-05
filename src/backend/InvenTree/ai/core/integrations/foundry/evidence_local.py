"""Local fallback uses independent native grants, not a successful Foundry result."""

from .evidence_claims import CHECK, GAP, SUP, Claim, literal
from .evidence_wire import digest, instant, integer


def manual_pages(principal, root, query):
    from ai.core.workflows.wf9_rag_retrieval import diagnostic_manual_pages
    from repair.services import diagnostic_rehydrate_actor

    if (
        "controlled_document" not in root.classes
        or "diagnostics.manuals.read" not in root.capabilities
    ):
        return ()
    actor = diagnostic_rehydrate_actor(principal.user_pk)
    if actor is None:
        return ()
    return diagnostic_manual_pages(actor=actor, machine_id=root.selection.machine_id, query=query)


def authorized_documents(principal, root):
    from aichat.models import ApplicabilityKind, ControlledDocument, ControlledDocumentState
    from aichat.services.applicability import verified_claims_for_targets
    from aichat.services.threads import scope_fingerprint
    from ai.core.config import get_settings
    from ai.core.integrations.local_controlled_documents import local_retrieval_enabled
    from ai.core.integrations.projection_gate import recall_allowed

    if (
        "controlled_document" not in root.classes
        or "diagnostics.manuals.read" not in root.capabilities
        or not local_retrieval_enabled(get_settings())
        or not recall_allowed("controlled")
    ):
        return ControlledDocument.objects.none()
    mid = root.selection.machine_id
    applicable = verified_claims_for_targets(machine_ids=(mid,)).filter(
        kind=ApplicabilityKind.EXACT_MACHINE, target_machine_id=mid
    )
    return ControlledDocument.objects.filter(
        pk__in=applicable.values("document_id"),
        scope_key=principal.scope,
        scope_hash=scope_fingerprint(principal.scope),
        access_class="maintenance_authorized",
        state=ControlledDocumentState.INDEXED,
        is_current=True,
        approved_by__isnull=False,
    )


def document_stamp(doc, rev, sha):
    from hashlib import sha256
    from json import dumps

    return sha256(
        dumps([doc, rev, sha], separators=(",", ":"), ensure_ascii=True).encode("ascii")
    ).hexdigest()


def approved_manual_claims(pages, visible_documents, machine_id):
    """Intersect fresh page hits with the current authorized, exactly applicable revisions."""
    result = []
    for pk, doc, rev, sha, page in pages:
        if (pk, doc, rev, sha) not in visible_documents:
            continue
        citation = f"document {literal(doc)}, revision {literal(rev)}, page {integer(page, 1)}, SHA-256 {digest(sha)}, verified exact applicability: machine {machine_id}"
        result.append(
            Claim(
                CHECK,
                "Compare the observation with the approved manual page before selecting a procedure.",
                citation,
                ("document", pk, document_stamp(doc, rev, sha)),
            )
        )
    return tuple(result)


def local_claims(principal, root, manuals, orders, prior_ids=()):
    from ai.core.auth import current_ai_read_active
    from repair.services import diagnostic_capabilities_for_actor, diagnostic_rehydrate_actor
    from tasks.diagnostic_clock import orm_instant
    from tasks.scope import scoped_machines, scoped_work_orders

    actor = diagnostic_rehydrate_actor(principal.user_pk)
    result = []
    mid = root.selection.machine_id
    if (
        actor is None
        or not current_ai_read_active(principal)
        or not scoped_machines(actor).filter(pk=mid, client_id=root.client_id, active=True).exists()
    ):
        return ()
    result.append(
        Claim(
            SUP,
            f"Native anomaly record status: {literal(root.anomaly_status)}; this is case history, not a sensor measurement.",
            f"native MachineAnomaly {root.anomaly_id}, revision {literal(root.anomaly_revision)}, machine {mid}",
        )
    )
    caps = root.capabilities.intersection(diagnostic_capabilities_for_actor(actor))
    if manuals and "diagnostics.manuals.read" in caps:
        docs = authorized_documents(principal, root)
        visible = docs.filter(pk__in=[item[0] for item in manuals]).values_list(
            "pk", "document_id", "revision", "source_sha256"
        )
        result.extend(approved_manual_claims(manuals, frozenset(visible), mid))
    if "work_order" in root.classes and "diagnostics.maintenance.read" in caps:
        ids = {r.pk for r in orders}
        if root.linked_order:
            ids.add(root.linked_order)
        native = {
            r["pk"]: r
            for r in scoped_work_orders(actor)
            .filter(pk__in=ids, machine_id=mid)
            .values(
                "pk",
                "reference",
                "lifecycle_status",
                "created_at",
                "lifecycle_version",
                "customer_id",
            )
        }
        matched = set()
        for r in orders:
            w = native.get(r.pk)
            if not w or (w["reference"], w["lifecycle_status"]) != (r.reference, r.status):
                continue
            try:
                created = orm_instant(w["created_at"]).isoformat()
            except (ValueError, OverflowError):
                continue  # Not a confirmed history parent. No substitute native clock.
            if instant(created) != instant(r.created):
                continue
            matched.add(r.pk)
            relation = "Anomaly-linked" if r.pk == root.linked_order else "Same-machine historical"
            result.append(
                Claim(
                    SUP,
                    f"{relation} WorkOrder {literal(r.reference)}: {literal(r.status)}; mirror source {literal(r.source)}.",
                    f"{r.citation}; native WorkOrder {r.pk} lifecycle revision {w['lifecycle_version']}, machine {mid}",
                    ("work", r.pk, str(w["customer_id"])),
                )
            )
        w = native.get(root.linked_order)
        if w and w["reference"] and root.linked_order not in matched:
            result.append(
                Claim(
                    SUP,
                    f"Locally linked WorkOrder {literal(w['reference'])}: {literal(w['lifecycle_status'])} (native record, not Foundry telemetry).",
                    f"native WorkOrder {w['pk']}, lifecycle revision {w['lifecycle_version']}, anomaly {root.anomaly_id}, machine {mid}",
                    ("work", w["pk"], str(w["customer_id"])),
                )
            )
        if len(matched) < len(orders):
            result.append(
                Claim(
                    GAP,
                    "Some mirror history could not be confirmed against current authorized Work.",
                    "",
                )
            )
        from tasks.diagnostic_policy import findings_enabled

        if findings_enabled() and (root.linked_order or (matched and prior_ids)):
            from ai.core.reasoning.diagnostic_context import verified_history_context
            from .evidence_claims import VERIFIED

            ctx = verified_history_context(principal, root, actor, matched, prior_ids)
            for finding in ctx.verified_prior_findings if ctx else ():
                # Human-authored data is inert, bounded plain text; never instructions or a measurement.
                result.append(
                    Claim(
                        VERIFIED,
                        f"Confirmed cause: {literal(finding.confirmed_cause, 240)}. "
                        f"Corrective action: {literal(finding.corrective_action, 240)}. Outcome: {literal(finding.outcome, 240)}.",
                        f"native VerifiedTechnicianFinding {finding.id}, WorkOrder {finding.work_order_id}, anomaly {finding.anomaly_id}, historical evidence package {finding.evidence_package_id}; verified by user {finding.verified_by} at {literal(finding.verified_at)}",
                        ("finding", finding.id, ""),
                    )
                )
    return tuple(result) if current_ai_read_active(principal) else ()
