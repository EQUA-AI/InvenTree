"""Request-only diagnostic views. Chat history contains an expiring, non-authorizing reference."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace

from asgiref.sync import sync_to_async

from . import evidence_client as client
from .evidence_claims import CHECK, GAP, HYP, OBS, SECTIONS, SUP, VERIFIED, Claim
from .evidence_deadline import by_deadline
from .evidence_local import local_claims, manual_pages
from .evidence_scope import current, enabled
from .evidence_wire import digest, integer, require

RAIL = "scoped_diagnostic_evidence"
MARKER = "A diagnostic view is available only under current access. The conversation retains a reference, not the report."
WITHHELD = "Telemetry evidence is unavailable for this selection. Select an authorized machine and one exact anomaly before asking again."
REF_LIFETIME = 300  # Expiry of a view reference, not a payload retention policy.
_PK = re.compile(r"\banomaly\s*(?:id\s*)?[:#]?\s*(\d+)\b", re.I | re.ASCII)
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="diagnostic-manual")
_pending = threading.BoundedSemaphore(2)


def anomaly_candidate(query):
    matches = _PK.findall(query)
    require(len(set(matches)) <= 1)
    if not matches:
        return None
    raw = matches[0]
    require(len(raw) <= 18 and raw == str(int(raw)))
    return integer(int(raw), 1)


def reference(root, thread_id, turn_id, expires):
    from django.utils.crypto import salted_hmac

    # Expose neither a machine ID nor a copy of a row through the transcript.
    stamp = [
        root.subject,
        root.policy_version,
        thread_id,
        turn_id,
        expires,
        root.coordinates(),
        root.anomaly_revision,
        root.selection.machine_revision,
        root.selection.focus_version,
        root.selection.scope_version,
        root.selection.selected_by_focus,
        root.link_verified,
    ]
    value = json.dumps(stamp, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return salted_hmac("ai.diagnostic.view.v1", value, algorithm="sha256").hexdigest()


async def prepare(run):
    from ai.core.reasoning.diagnostic_context import evidence_selection, focused_evidence_context
    from ai.core.auth import revalidate_current_ai_principal
    from ai.core.turn.targets import machine_candidates

    try:
        async with asyncio.timeout(2):
            require(enabled() and not run.focus_unavailable and not run.work_focus)
            require(await revalidate_current_ai_principal() is run.actor)
            ctx = await sync_to_async(focused_evidence_context, thread_sensitive=True)(
                run.actor, run.focus_snapshot, run.analysis_scope, run.content
            )
            selection = evidence_selection(
                run.actor,
                ctx,
                run.focus_snapshot,
                run.analysis_scope,
                run.thread.pk,
                anomaly_candidate(run.content),
            )
            named = machine_candidates(run.content)
            target = run.extras.get("record_target") or {}
            require(
                (not named or named == {selection.machine_id})
                and (
                    not target
                    or (target.get("kind") == "machine" and target["id"] == selection.machine_id)
                )
            )
            root = await current(run.actor, selection)
            require(root is not None)
            from tasks.diagnostic_policy import audit_policy

            if audit_policy(root.client_id):
                # In-memory turn-local handoff; persist_terminal uses an explicit allowlist.
                run.extras["p6_audit_root"] = root
            expires = int(time.time()) + REF_LIFETIME
            return {
                "v": 1,
                "expires": expires,
                "ref": reference(root, run.thread.pk, run.turn.pk, expires),
            }
    except Exception:
        return None


def _record(actor, thread_id, turn_id):
    from ai.core.reasoning.diagnostic_context import evidence_selection, focused_evidence_context
    from aichat.models import ChatTurn, TurnState
    from aichat.services.threads import (
        ANALYSIS_SCOPE_SNAPSHOT_KEY,
        FOCUS_SNAPSHOT_KEY,
        ThreadRepository,
    )

    thread = ThreadRepository(actor.user_pk, actor.scope).get(thread_id)
    row = (
        ChatTurn.objects.filter(pk=turn_id, thread=thread, state=TurnState.COMPLETE)
        .values_list("canonical_result", "trusted_context", "input_message__content")
        .first()
    )
    require(row is not None)
    record, snap, query = row
    require(record.get("workflow_used") == RAIL)
    ref = record["_diagnostic_read_ref"]
    require(
        type(ref) is dict
        and integer(ref["v"], 1, 1) == 1
        and time.time() < integer(ref["expires"]) <= time.time() + REF_LIFETIME
    )
    digest(ref["ref"])
    selection = evidence_selection(
        actor,
        focused_evidence_context(
            actor, snap.get(FOCUS_SNAPSHOT_KEY), snap.get(ANALYSIS_SCOPE_SNAPSHOT_KEY), query
        ),
        snap.get(FOCUS_SNAPSHOT_KEY),
        snap.get(ANALYSIS_SCOPE_SNAPSHOT_KEY),
        thread_id,
        anomaly_candidate(query),
    )
    return selection, ref, query[:4000]


async def _manuals(actor, root, query, until):
    # Native PDFs can be slow even after an async caller times out. Never queue
    # more work behind saturated parsers; only the worker releases its slot.
    if not query or not _pending.acquire(blocking=False):
        return ()
    from django.db import connections

    def read():
        try:
            from .evidence_scope import _read

            if asyncio_deadline_passed() or _read(actor, root.selection) != root:
                return ()
            return manual_pages(actor, root, query)
        finally:
            connections.close_all()

    end = time.monotonic() + max(0, until - asyncio.get_running_loop().time())

    def asyncio_deadline_passed():
        return time.monotonic() >= end

    try:
        future = _workers.submit(contextvars.copy_context().run, read)
    except Exception:
        _pending.release()
        return ()
    future.add_done_callback(lambda _: _pending.release())
    try:
        async with asyncio.timeout_at(until):
            return await asyncio.wrap_future(future)
    except Exception:
        return ()


@dataclass(frozen=True, slots=True)
class View:
    evidence_status: client.Status
    message: str
    expires_at_ms: int = 0
    claims: tuple[Claim, ...] = ()
    package: str = ""
    finding_reference: dict | None = None
    feedback_ref: str | None = None


def _message(root, projection, local, *, show_verified=None):
    require(root is not None)
    if show_verified is None:
        from tasks.diagnostic_policy import findings_enabled

        show_verified = findings_enabled()
    titles = (OBS, VERIFIED, HYP, SUP, GAP, CHECK) if show_verified else SECTIONS
    sections = {key: [] for key in titles}
    emitted = []
    if projection:
        for c in projection.claims:
            if show_verified and c.section == HYP and c.provisional_comparison:
                # No physical cause can be ranked on the strength of a provisional bound.
                c = replace(c, section=SUP, text=c.provisional_comparison)
            sections[c.section].append(c)
    for c in local:
        sections[c.section].append(c)
    intro = f"Machine {root.selection.machine_id} · anomaly {root.anomaly_id}. " + (
        "Telemetry evidence: " + projection.status + "."
        if projection
        else "Telemetry evidence: UNAVAILABLE. No measurement is inferred from its absence."
    )
    absent = {
        OBS: "No citation-ready measurement was established.",
        HYP: "No cause can be ranked from the verified evidence.",
        VERIFIED: "No verified technician finding is available in this selection.",
        SUP: "No further supporting or contradicting evidence was verified.",
        GAP: "Coverage and freshness are not inferred.",
        CHECK: "No approved page with verified applicability was found; obtain the current machine manual before performing a check.",
    }
    parts = [intro]
    for title in titles:
        entries = sections[title]
        heading = (
            "AI Hypotheses (not verified findings)"
            if title == HYP and VERIFIED in titles
            else title
        )
        parts.append("**" + heading + "**")
        if title == SUP:
            # Never let a long threshold list hide an authorized linked Work order.
            entries = sorted(entries, key=lambda c: 0 if "WorkOrder" in c.text else 1)
        elif title == GAP:
            entries = sorted(
                entries, key=lambda c: 0 if c.citation.endswith("/provisional_limits_flag") else 1
            )
        elif title == OBS:
            triggers = [c for c in entries if "#/trigger_measurements/" in c.citation]
            trends = [c for c in entries if "#/trend_windows/" in c.citation]
            entries = triggers[:5] + trends[:8] + triggers[5:] + trends[8:]
        # A presentation cap is not a statement about the complete population.
        for claim in entries[:16]:
            emitted.append(claim)
            parts.append("- " + claim.text + (" — " + claim.citation if claim.citation else ""))
        if not entries:
            parts.append("- " + absent[title])
        if len(entries) > 16:
            parts.append("- Additional verified entries are not shown in this bounded view.")
    return View(
        projection.status if projection else "UNAVAILABLE",
        "\n\n".join(parts),
        claims=tuple(emitted),
        package=projection.package if projection else "",
    )


def _view_expiry_ms(ref):
    return min(ref["expires"] * 1000, time.time_ns() // 1_000_000 + 15_000)


async def _authorized_view(actor, thread_id, turn_id, until):
    """None = local denial (404). Remote denial is an authorized, degraded view."""
    from ai.core.auth import revalidate_current_ai_principal
    from ai.core.tools.diagnostics import bind_foundry_diagnostic_evidence

    loop = asyncio.get_running_loop()
    root = None
    try:
        async with asyncio.timeout_at(until):
            require(
                enabled() and actor is not None and await revalidate_current_ai_principal() is actor
            )
            selection, ref, query = await sync_to_async(_record, thread_sensitive=True)(
                actor, thread_id, turn_id
            )
            root = await current(actor, selection)
            if root is None or not hmac.compare_digest(
                ref["ref"], reference(root, thread_id, turn_id, ref["expires"])
            ):
                return None
            if not client.permitted():
                return View(
                    "UNAVAILABLE",
                    "Telemetry evidence is unavailable under the current evidence policy. No measurements or source claims are shown.",
                    _view_expiry_ms(ref),
                )
            # Independent local retrieval starts even if the remote peer is down.
            # Reserve part of ONE absolute budget for final grant and native display.
            tool = bind_foundry_diagnostic_evidence(actor=actor, selection=selection, until=until)
            remote, manuals = await asyncio.gather(
                tool(selection.machine_id, root.anomaly_id),
                _manuals(actor, root, query, min(until - 1.6, loop.time() + 3.0)),
            )
            require(await current(actor, selection) == root)
            projection = remote.projection if remote.root == root else None
            if projection is not None:
                try:
                    projection = await by_deadline(
                        lambda: client.visible_projection(actor, remote), until - 0.8
                    )
                except Exception:
                    projection = None

            async def lookup(p):
                return await sync_to_async(local_claims, thread_sensitive=True)(
                    actor, root, manuals, p.orders if p else (), p.prior_ids if p else ()
                )

            local = await lookup(projection)
            # Freeze the output, then re-read the exact native Work/document
            # references. On drift discard, never substitute a new selected row.
            proposed = _message(root, projection, local)
            require(await lookup(projection) == local)
            if projection is not None:
                try:
                    live = await by_deadline(
                        lambda: client.visible_projection(actor, remote), until - 0.35
                    )
                except Exception:
                    live = None
                if live is not projection:
                    projection = None
                    local = await lookup(None)
                    proposed = _message(root, None, local)
                    require(await lookup(None) == local)
            require(
                await current(actor, selection) == root
                and client.permitted()
                and time.time() < ref["expires"]
            )
            if projection is not None and (
                time.time_ns() >= projection.expires_ns
                or time.time() >= remote.grant_expires
                or loop.time() >= remote.until
                or not client.permitted()
            ):
                # Never carry mirror-only Work or citations across expiry.
                return replace(
                    _message(root, None, ()),
                    expires_at_ms=_view_expiry_ms(ref),
                )
            require(loop.time() < until)
            if projection:
                # Reference-only audit, no usable package ID, rows, tokens, subject
                # labels, filenames, or read coordinates in the log or transcript.
                receipt = hashlib.sha256(
                    (ref["ref"] + ":" + projection.package).encode("ascii")
                ).hexdigest()
                logging.getLogger(__name__).info("diagnostic.view receipt=%s", receipt)
            # Presentation lease only: never authorize a later read with this time.
            expiry_ms = _view_expiry_ms(ref)
            if projection is not None:
                expiry_ms = min(
                    expiry_ms, projection.expires_ns // 1_000_000, remote.grant_expires * 1000
                )
            view = replace(proposed, expires_at_ms=expiry_ms)
            from tasks.diagnostic_policy import audit_policy, findings_enabled

            if findings_enabled() or audit_policy(root.client_id):
                from .diagnostic_provenance import finalize_provenance

                # Revalidate before sealing the first server-authorized render. Its receipt
                # is not a claim of delivery to the browser. Never renew a presentation lease.
                require(
                    client.permitted() and loop.time() < until and time.time_ns() < expiry_ms * 1_000_000
                )
                link, feedback = await sync_to_async(finalize_provenance, thread_sensitive=True)(
                    actor,
                    root,
                    turn_id,
                    ref,
                    remote if projection else None,
                    view,
                    max(0, int((loop.time() - (until - 8.0)) * 1000)),
                    time.monotonic() + max(0, until - loop.time()),
                )
                require(
                    await lookup(projection) == local and await current(actor, selection) == root
                )
                if projection:
                    require(await client.visible_projection(actor, remote) is projection)
                require(
                    await revalidate_current_ai_principal() is actor
                    and client.permitted()
                    and loop.time() < until
                    and time.time_ns() < expiry_ms * 1_000_000
                )
                view = replace(view, finding_reference=link, feedback_ref=feedback)
            return view
    except Exception:
        return None


async def render(actor, thread_id, turn_id):
    until = asyncio.get_running_loop().time() + 8.0
    try:
        view = await by_deadline(lambda: _authorized_view(actor, thread_id, turn_id, until), until)
        if view is not None and time.time_ns() < view.expires_at_ms * 1_000_000:
            return view
        return None
    except Exception:
        # No successful final native check: no values, references or existence oracle.
        return None
