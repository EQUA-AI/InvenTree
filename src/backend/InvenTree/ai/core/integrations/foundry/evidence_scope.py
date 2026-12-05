"""The server/ORM owns the occurrence. User text and returned evidence never grant scope."""

from __future__ import annotations

from dataclasses import dataclass

from asgiref.sync import sync_to_async

from .evidence_wire import instant, integer, require, token


@dataclass(frozen=True, slots=True)
class Selection:
    thread_id: str
    machine_id: int
    anomaly_id: int | None
    machine_revision: str
    focus_version: int
    scope_version: int
    selected_by_focus: bool = True


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    pk: int
    key: str
    source_id: int
    unit: str
    external_key: str
    revision: str
    trigger: bool


@dataclass(frozen=True, slots=True, repr=False)
class Root:
    selection: Selection
    subject: str
    policy_version: str
    capabilities: frozenset[str]
    classes: frozenset[str]
    client_id: int
    machine_key: str
    anomaly_id: int
    anomaly_revision: str
    event: str | None
    event_id: str | None
    correlation: str | None
    bindings: tuple[Binding, ...]
    linked_order: int | None
    anomaly_status: str
    link_verified: bool = True

    def sections(self):
        sections = ["trigger_measurements", "trend_windows", "prior_anomalies"]
        if "work_order" in self.classes and "diagnostics.maintenance.read" in self.capabilities:
            sections.append("work_orders")
        return sections

    def coordinates(self):
        return {
            "client_id": self.client_id,
            "machine_id": self.selection.machine_id,
            "machine_key": self.machine_key,
            "anomaly_id": self.anomaly_id,
            "detection_event_id": self.event_id,
            "correlation_id": self.correlation,
            "event_time_utc": self.event,
        }


def enabled():
    from ai.core.config import get_settings

    settings = get_settings()
    return (
        getattr(settings, "foundry_diagnostic_evidence_enabled", False) is True
        and getattr(settings, "feature_wf1_diagnostics", False) is True
    )


def _occurrence_clock(row, client_id, machine_id, trigger_ids):
    """A known P3 occurrence cannot fall back to an unlinked native event.

    Native-only installations have no receipt model. If it is installed, read
    only this authorized occurrence's immutable coordinates, not payloads or
    producer credentials. A missing migration/receipt or ambiguous link degrades
    remote evidence, not the independently authorized native fallback.
    """
    from django.apps import apps
    from machine_health.services.anomalies import THRESHOLD_DETECTOR
    from tasks.diagnostic_clock import orm_instant

    try:
        try:
            model = apps.get_model("foundry_notifications", "FoundryAnomalyDeliveryReceipt")
        except LookupError:
            model = None
        receipts = model.objects.filter(anomaly_id=row.pk) if model is not None else None
        if "foundry_detection" not in row.metrics:
            require(receipts is None or not receipts.exists())
            return orm_instant(row.last_observed_at).isoformat(), None, None, True
        stamp = row.metrics["foundry_detection"]
        if not isinstance(stamp, dict) or receipts is None or row.detector != THRESHOLD_DETECTOR:
            raise ValueError("Diagnostic evidence unavailable")
        event_id = token(stamp["detection_event_id"])
        corr = token(stamp["correlation_id"])
        episode = token(stamp["episode_id"])
        require(
            receipts.filter(
                client_id=client_id,
                machine_id=machine_id,
                source_id=row.source_id,
                binding_pk__in=trigger_ids,
                fingerprint=row.fingerprint,
                episode_id=episode,
                detection_event_id=event_id,
                correlation_id=corr,
                event_kind=stamp["event_kind"],
            ).exists()
        )
        clock = stamp["observed_at"]
        if clock is not None:
            instant(clock)
        return clock, event_id, corr, True
    except Exception:
        return None, None, None, False


def _read(principal, selection):
    from ai.core.auth import current_ai_read_active

    require(current_ai_read_active(principal))
    root = _domain_root(principal, selection)
    require(current_ai_read_active(principal))
    return root


def _revision(clock):
    # Selection and native authorization compare the original ORM revision spelling.
    # Keep that contract, but don't bind a proof to a wall shared by two revisions.
    from tasks.diagnostic_clock import orm_instant

    orm_instant(clock)
    return clock.isoformat()


def _domain_root(principal, selection):
    """Native authority only. Each transport must independently authenticate its request."""
    from ai.core.analysis.scope import MODE_EXPLICIT, MODE_LEGACY, SOURCE_CLASSES, scope_from_stored
    from ai.core.config import get_settings
    from ai.core.focus.contract import focus_from_stored
    from ai.core.integrations.retrieval_authority import fresh_role
    from aichat.services.threads import ThreadRepository
    from assets.health_models import ACTIVE_ANOMALY_STATUSES, MachineAnomaly, MachineSignalBinding
    from repair.services import (
        authorize_diagnostic_read,
        diagnostic_capabilities_for_actor,
        diagnostic_rehydrate_actor,
    )
    from tasks.scope import scoped_machines

    settings = get_settings()
    require(
        enabled()
        and principal.scope
        and principal.scope == settings.single_site_policy_key
        and principal.policy_version == settings.policy_version
    )
    actor = diagnostic_rehydrate_actor(principal.user_pk)
    if (
        actor is None
        or principal.actor != principal.subject
        or principal.subject != f"user:{actor.pk}"
        or not fresh_role(actor, "work_order")
    ):
        raise ValueError("Diagnostic evidence unavailable")
    machine_id = integer(selection.machine_id, 1)
    # Use the owner-only repository, including namespace and tombstone checks. A
    # shared chat grant never becomes a grant to reassemble machine evidence.
    thread = ThreadRepository(actor, principal.scope).get(selection.thread_id)
    require(
        thread.focus_version == selection.focus_version
        and thread.analysis_scope_version == selection.scope_version
    )
    focus = focus_from_stored(thread.conversation_focus)
    if selection.selected_by_focus:
        require(
            focus is not None
            and focus.kind == "machine"
            and focus.id == focus.machine_id == machine_id
        )
    else:
        require(not thread.conversation_focus and focus is None)
    classes = frozenset(SOURCE_CLASSES)
    if thread.analysis_scope or selection.scope_version:
        scope = scope_from_stored(thread.analysis_scope)
        require(
            scope.mode != MODE_LEGACY
            and (scope.mode != MODE_EXPLICIT or machine_id in scope.machine_ids)
        )
        # A fixed Foundry package cannot implement an arbitrary narrower date cut.
        require(scope.date_from is None and scope.date_to is None)
        classes = frozenset(scope.source_classes)
    require("maintenance_record" in classes)
    caps = frozenset(diagnostic_capabilities_for_actor(actor))
    require({"diagnostics.health.read", "diagnostics.machine.read"} <= caps)
    machine = (
        scoped_machines(actor)
        .filter(pk=machine_id, active=True, client__active=True)
        .only("client_id", "updated_at")
        .first()
    )
    if machine is None or _revision(machine.updated_at) != selection.machine_revision:
        raise ValueError("Diagnostic evidence unavailable")
    require(
        authorize_diagnostic_read(
            actor=actor,
            capability="diagnostics.health.read",
            entity_type="machine",
            entity_id=machine_id,
            expected_revision=selection.machine_revision,
            linked_machine_id=None,
            check_id="foundry-diagnostic-evidence",
        )
        is not None
    )
    anomalies = MachineAnomaly.objects.filter(machine_id=machine_id)
    if selection.anomaly_id is None:
        # No use of recency as a tie breaker. Ambiguity requires an exact occurrence.
        candidates = list(
            anomalies.filter(status__in=ACTIVE_ANOMALY_STATUSES)
            .order_by("pk")
            .values_list("pk", flat=True)[:2]
        )
        require(len(candidates) == 1)
        aid = candidates[0]
    else:
        aid = integer(selection.anomaly_id, 1)
    row = (
        anomalies.filter(pk=aid)
        .only(
            "pk",
            "updated_at",
            "metrics",
            "last_observed_at",
            "work_order_id",
            "detector",
            "status",
            "source_id",
            "fingerprint",
        )
        .first()
    )
    if row is None or type(row.metrics) is not dict:
        raise ValueError("Diagnostic evidence unavailable")
    machine_key = (
        f"aimms:{settings.foundry_diagnostic_inventory_environment}:machine:{machine_id}"
        if settings.foundry_diagnostic_inventory_environment
        else ""
    )
    namespace = settings.foundry_diagnostic_binding_namespace
    # Native machine + active, same-client source are independent of package labels.
    triggers = set(row.bindings.order_by("pk").values_list("pk", flat=True)[:257])
    require(len(triggers) <= 256)
    event, event_id, corr, link_verified = _occurrence_clock(
        row, machine.client_id, machine_id, triggers
    )
    native = MachineSignalBinding.objects.filter(
        machine_id=machine_id, active=True, source__active=True, source__client_id=machine.client_id
    )
    # Prefer occurrence bindings; also admit a bounded set of other machine trends.
    fields = ("pk", "source_id", "unit", "external_key", "updated_at")
    rows = list(native.filter(pk__in=triggers).order_by("pk").values_list(*fields))
    rows += list(
        native.exclude(pk__in=triggers).order_by("pk").values_list(*fields)[: 256 - len(rows)]
    )
    bindings = tuple(
        Binding(
            pk,
            f"{namespace}:binding:{pk}" if namespace else "",
            source,
            u,
            external,
            _revision(rev),
            pk in triggers,
        )
        for pk, source, u, external, rev in rows
    )
    return Root(
        selection,
        principal.subject,
        principal.policy_version,
        caps,
        classes,
        machine.client_id,
        machine_key,
        aid,
        _revision(row.updated_at),
        event,
        event_id,
        corr,
        bindings,
        row.work_order_id,
        row.status,
        link_verified,
    )


def _native_history(principal, root, orders, priors):
    from ai.core.auth import current_ai_read_active
    from assets.health_models import MachineAnomaly
    from repair.services import diagnostic_rehydrate_actor
    from tasks.scope import scoped_machines, scoped_work_orders

    if not current_ai_read_active(principal):
        return False
    actor = diagnostic_rehydrate_actor(principal.user_pk)
    if (
        actor is None
        or not scoped_machines(actor)
        .filter(pk=root.selection.machine_id, client_id=root.client_id)
        .exists()
    ):
        return False
    if orders and (
        "work_orders" not in root.sections()
        or set(
            scoped_work_orders(actor)
            .filter(machine_id=root.selection.machine_id, pk__in=orders)
            .values_list("pk", flat=True)
        )
        != orders
    ):
        return False
    if priors and (
        root.anomaly_id in priors
        or set(
            MachineAnomaly.objects.filter(
                machine_id=root.selection.machine_id, pk__in=priors
            ).values_list("pk", flat=True)
        )
        != priors
    ):
        return False
    return current_ai_read_active(principal)


async def history_visible(principal, root, grant):
    if not grant.orders and not grant.priors:
        return True
    return await sync_to_async(_native_history, thread_sensitive=True)(
        principal, root, grant.orders, grant.priors
    )


async def current(principal, selection):
    from ai.core.auth import revalidate_current_ai_principal

    if (
        not enabled()
        or principal is None
        or await revalidate_current_ai_principal() is not principal
    ):
        return None
    try:
        return await sync_to_async(_read, thread_sensitive=True)(principal, selection)
    except Exception:
        return None
