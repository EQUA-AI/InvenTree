"""Actor-bound on-demand reader. Only concurrent reads are shared; no completed cache."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, replace
from typing import Literal

from . import evidence_transport as transport
from .evidence_claims import Projection
from .evidence_deadline import by_deadline, decode_offloop
from .evidence_scope import Root, Selection, current, enabled, history_visible
from .evidence_wire import require

Status = Literal["AVAILABLE", "PARTIAL", "UNAVAILABLE"]
_lock = threading.Lock()
_flights = {}


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0


async def singleflight(key, start, until):
    loop = asyncio.get_running_loop()
    key = (loop, key)
    # No await in the critical section. Tasks never cross event loops. A
    # finished task can't be joined even before its last waiter has unwound.
    with _lock:
        f = _flights.get(key)
        if f is None or f.task.done():
            require(len(_flights) < 32 and loop.time() < until)
            f = _Flight(loop.create_task(start()))
            _flights[key] = f
        require(f.waiters < 32)
        f.waiters += 1
    try:
        async with asyncio.timeout_at(until):
            return await asyncio.shield(f.task)
    finally:
        with _lock:
            f.waiters -= 1
            if not f.waiters:
                if _flights.get(key) is f:
                    _flights.pop(key)
                if not f.task.done():
                    f.task.cancel()
                # Drain any late exception without retaining data or logging errors.
                f.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())


def _key(grant):
    return (
        grant.subject,
        grant.endpoint,
        grant.revision,
        grant.cut,
        grant.credential_epoch,
        grant.history,
        grant.pre_breach,
        grant.bindings,
        grant.signals,
        grant.series,
        grant.orders,
        grant.priors,
    )


def permitted():
    from ai.core.config import get_settings

    settings = get_settings()
    return (
        enabled()
        and settings.evidence_gate_mode == "enforce"
        and settings.foundry_diagnostic_payload_retention_enabled is False
    )


@dataclass(frozen=True, slots=True, repr=False)
class Read:
    evidence_status: Status = "UNAVAILABLE"
    root: Root | None = None
    projection: Projection | None = None
    authority: tuple = ()
    until: float = 0.0
    grant_expires: int = 0


async def get_foundry_diagnostic_evidence(
    machine_id, anomaly_id, *, actor, selection: Selection, until=None
) -> Read:
    """Candidate IDs only narrow the server's selected diagnostic record root."""
    from ai.core.analysis.evidence import validate_diagnostic_claims
    from ai.core.config import get_settings

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 8.0
    if until is not None:
        deadline = min(deadline, until)
    try:
        return await by_deadline(
            lambda: _acquire(
                machine_id,
                anomaly_id,
                actor,
                selection,
                deadline,
                validate_diagnostic_claims,
                get_settings().foundry_diagnostic_evidence_max_age_s,
            ),
            deadline - 1.4,
        )
    except Exception:
        return Read(until=deadline)


async def _acquire(machine_id, anomaly_id, actor, selection, deadline, validate_claims, max_age):
    loop = asyncio.get_running_loop()
    root = None
    try:
        require(
            type(selection) is Selection
            and type(machine_id) is int
            and machine_id == selection.machine_id
            and type(anomaly_id) is int
            and (selection.anomaly_id is None or anomaly_id == selection.anomaly_id)
            and permitted()
        )
        # Leave some of the absolute budget for completion and final access checks.
        async with asyncio.timeout_at(deadline - 1.4):
            root = await current(actor, selection)
            if root is None:
                raise ValueError("Diagnostic evidence unavailable")
            require(
                root.link_verified
                and root.event is not None
                and root.anomaly_id == anomaly_id
                and "maintenance_record" in root.classes
            )
            grant = await transport.delegation(actor, root, deadline)
            require(await current(actor, selection) == root and permitted())
            require(await history_visible(actor, root, grant))
            authority = _key(grant)

            async def load():
                # Share only transport bytes. No waiter's local authorization,
                # display, manual, history, deadline extension or cached result.
                require(await current(actor, selection) == root and permitted())
                return await transport.fetch(root, grant, deadline - 1.4)

            # Distinct threads may join only the same effective actor/credential,
            # machine/occurrence, original event, selected intervals and data cut.
            # Each caller still checks its own thread, scope and native rows before
            # admission and again before release; no display or completed cache.
            occurrence = (
                root.client_id,
                root.selection.machine_id,
                root.machine_key,
                root.selection.machine_revision,
                root.anomaly_id,
                root.anomaly_revision,
                root.event,
                root.event_id,
                root.correlation,
                root.subject,
                root.policy_version,
                root.classes,
                root.capabilities,
                root.bindings,
                root.linked_order,
            )
            body = await singleflight((occurrence, authority), load, deadline - 1.4)
            projection = await decode_offloop(
                validate_claims, body, root, replace(grant, bearer=""), max_age
            )
            require(await current(actor, selection) == root and permitted())
            refreshed = await transport.delegation(actor, root, deadline)
            require(await history_visible(actor, root, refreshed))
            require(
                _key(refreshed) == authority
                and time.time_ns() < projection.expires_ns
                and time.time() < min(grant.expires, refreshed.expires)
            )
            require(loop.time() < deadline and permitted())
            return Read(
                projection.status,
                root,
                projection,
                authority,
                deadline,
                min(grant.expires, refreshed.expires),
            )
    except Exception:
        return Read(root=root, until=deadline)


async def visible_projection(actor, read):
    """The caller must also re-resolve native/local sources at final emission."""
    if read.projection is None or read.root is None or not permitted():
        return None
    try:
        async with asyncio.timeout_at(read.until):
            require(
                await current(actor, read.root.selection) == read.root
                and time.time() < read.grant_expires
            )
            grant = await transport.delegation(actor, read.root, read.until)
            require(await history_visible(actor, read.root, grant))
            require(
                _key(grant) == read.authority and time.time() < read.grant_expires <= grant.expires
            )
            require(
                time.time_ns() < read.projection.expires_ns
                and asyncio.get_running_loop().time() < read.until
                and permitted()
            )
            return read.projection
    except Exception:
        return None
