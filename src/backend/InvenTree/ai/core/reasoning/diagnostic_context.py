"""Server-owned diagnostic context factory for the voice reasoning path (Phase 3b).

Resolves the actor's authorized record roots (machines + non-terminal repair
packets in the user's maintenance scope) and diagnostic capabilities from the
repair domain, then builds an immutable ``DiagnosticContext`` for the Tier-2
reasoning turn.

Fail-closed by construction: returns ``None`` when the actor cannot be
rehydrated, holds no diagnostic capabilities, or has no authorized records -- in
which case the reasoning path exposes no diagnostic tools. Client-supplied turn
content is never used to widen the record scope; all authority is server-resolved
from the authenticated principal. The ordinary voice/model path has no live
telemetry. The separate default-off evidence reader projects fields to an
authorized HTTP display only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async

if TYPE_CHECKING:
    from ai.core.auth import AIPrincipal


def _build_sync(principal: AIPrincipal) -> Any | None:
    """Synchronous resolution (Django ORM) of one turn's diagnostic authority."""
    user_pk = getattr(principal, "user_pk", None)
    if user_pk is None:
        return None

    from repair.services import (
        diagnostic_capabilities_for_actor,
        diagnostic_rehydrate_actor,
        list_diagnostic_record_roots,
    )

    actor = diagnostic_rehydrate_actor(user_pk)
    if actor is None:
        return None

    capabilities = tuple(diagnostic_capabilities_for_actor(actor))
    if not capabilities:
        return None

    roots_data = list_diagnostic_record_roots(actor)
    if not roots_data:
        return None

    from ai.core.tools.diagnostics import DiagnosticRecordRoot, build_diagnostic_context

    try:
        roots = tuple(
            DiagnosticRecordRoot(
                entity_type=item["entity_type"],
                entity_id=item["entity_id"],
                expected_revision=item["expected_revision"],
                linked_machine_id=item["linked_machine_id"],
                authorization_class=item["authorization_class"],
                display_name=str(item.get("display_name", "") or ""),
            )
            for item in roots_data
        )
        return build_diagnostic_context(
            principal,
            server_record_roots=roots,
            server_allowed_capabilities=capabilities,
        )
    except (ValueError, TypeError, KeyError):
        # A malformed root or a capability that fails the strict builder
        # invariants must never widen authority; fail closed to the legacy path.
        return None


def focused_evidence_context(principal, focus_snapshot, scope_snapshot, query):
    """Prefer a confirmed focus; otherwise narrow current native authority to one record."""
    from ai.core.analysis.scope import MODE_EXPLICIT, scope_from_stored
    from ai.core.focus.contract import focus_from_stored
    from ai.core.tools.diagnostics import DiagnosticRecordRoot, build_diagnostic_context
    from ai.core.turn.targets import machine_candidates, resolve_target
    from repair.services import diagnostic_capabilities_for_actor, diagnostic_rehydrate_actor
    from tasks.scope import scoped_machines

    raw_focus = (focus_snapshot or {}).get("focus")
    focus = focus_from_stored(raw_focus)
    # A missing/invalid existing focus may not silently become another machine.
    if raw_focus is not None and (
        focus is None or focus.kind != "machine" or focus.machine_id != focus.id
    ):
        return None
    resolved = resolve_target(principal, query, focus_snapshot, None, scope_snapshot)
    if "error" in resolved:
        return None
    machine_id = focus.id if focus else resolved.get("id")
    if machine_id is None and scope_snapshot:
        narrow = scope_from_stored(scope_snapshot.get("scope"))
        if narrow.mode == MODE_EXPLICIT and len(narrow.machine_ids) == 1:
            machine_id = narrow.machine_ids[0]
    named = machine_candidates(query)
    if (
        type(machine_id) is not int
        or (named and named != {machine_id})
        or (resolved and (resolved.get("kind") != "machine" or resolved.get("id") != machine_id))
    ):
        return None
    actor = diagnostic_rehydrate_actor(principal.user_pk)
    if actor is None:
        return None
    caps = diagnostic_capabilities_for_actor(actor)
    if not {"diagnostics.machine.read", "diagnostics.health.read"} <= caps:
        return None
    row = (
        scoped_machines(actor)
        .filter(pk=machine_id, active=True, client__active=True)
        .only("updated_at")
        .first()
    )
    if row is None:
        return None
    root = DiagnosticRecordRoot("machine", row.pk, row.updated_at.isoformat(), None)
    return build_diagnostic_context(
        principal, server_record_roots=(root,), server_allowed_capabilities=tuple(caps)
    )


def verified_history_context(principal, root, actor, matched_work, prior_ids):
    """Attach native attestations to their own typed channel, never the model hypothesis list."""
    from dataclasses import replace
    from ai.core.tools.diagnostics import DiagnosticRecordRoot, build_diagnostic_context
    from tasks.services.verified_findings import diagnostic_history
    from tasks.diagnostic_policy import findings_enabled

    if (
        not findings_enabled()
        or principal.user_pk != str(actor.pk)
        or principal.subject != root.subject
        or not root.link_verified
        or "work_orders" not in root.sections()
        or not (root.linked_order or (matched_work and prior_ids))
    ):
        return None
    record = DiagnosticRecordRoot(
        "machine", root.selection.machine_id, root.selection.machine_revision, None
    )
    ctx = build_diagnostic_context(
        principal,
        server_record_roots=(record,),
        server_allowed_capabilities=tuple(root.capabilities),
    )
    return replace(
        ctx, verified_prior_findings=diagnostic_history(actor, root, matched_work, prior_ids)
    )


def evidence_selection(principal, context, focus_snapshot, scope_snapshot, thread_id, candidate):
    """Only one current, server-resolved diagnostic record root may be bound."""
    from datetime import UTC, datetime

    from ai.core.focus.contract import focus_from_stored
    from ai.core.integrations.foundry.evidence_scope import Selection
    from ai.core.integrations.foundry.evidence_wire import integer, require
    from ai.core.tools.diagnostics import DiagnosticContext

    if not isinstance(context, DiagnosticContext):
        raise ValueError("Authorized diagnostic context unavailable")
    require(
        context.principal is principal
        and context.actor == principal.actor
        and {"diagnostics.health.read", "diagnostics.machine.read"} <= set(context.capabilities)
    )
    age = (datetime.now(UTC) - context.issued_at).total_seconds()
    require(
        0 <= age < context.max_age_seconds
        and (focus_snapshot is None or type(focus_snapshot) is dict)
    )
    raw_focus = (focus_snapshot or {}).get("focus")
    target = focus_from_stored(raw_focus)
    if len(context.record_roots) != 1:
        raise ValueError("An exact diagnostic root is required")
    root = context.record_roots[0]
    if root.entity_type != "machine" or root.authorization_class != "maintenance_scope":
        raise ValueError("Authorized root unavailable")
    if raw_focus is not None and (
        target is None
        or target.kind != "machine"
        or target.id != target.machine_id
        or target.id != root.entity_id
    ):
        raise ValueError("Machine focus unavailable")
    return Selection(
        thread_id,
        root.entity_id,
        None if candidate is None else integer(candidate, 1),
        root.expected_revision,
        integer((focus_snapshot or {}).get("version", 0)),
        integer((scope_snapshot or {}).get("version", 0)),
        target is not None,
    )


async def build_voice_diagnostic_context(
    *,
    actor: AIPrincipal,
    trusted_context: Any,
    content: str,
    modality: str,
) -> Any | None:
    """Factory matching ``NormalizedTurnService.diagnostic_context_factory``.

    Authority is derived entirely from the authenticated principal server-side;
    ``trusted_context``, ``content`` and ``modality`` are intentionally not used
    to resolve record scope.
    """
    return await sync_to_async(_build_sync, thread_sensitive=True)(actor)
