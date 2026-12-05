"""Read-side glue for a host that already has the P4-PKG library and subject authority.

No route is mounted. No token is minted or decoded here. The host, not the
request, supplies current(), independent record selection, authenticated subject,
audience, credential epoch and P4 readers. Neither a service-wide token nor a
request echo is an implementation of current(). Can also bind the real two
libraries together in a disconnected, synthetic LOCAL-TEST harness.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from myproject.diagnostic_evidence_reads_v1 import AccessV1

from .evidence_wire import MAX_BYTES, VERSION, instant, integer, require, token


@dataclass(frozen=True, slots=True, repr=False)
class PeerAuthority:
    subject: str
    policy_version: str
    audience: str
    credential_epoch: str  # non-reusable across revocation or identity changes
    expires: int
    access: AccessV1  # independently selected, not supplied by the HTTP request
    event_time_utc: str  # native original clock, not assembly/arrival time
    sections: tuple[str, ...]


def _typed_access(proof):
    from myproject._evidence_pull_scope import validate
    from myproject.diagnostic_evidence_reads_v1 import AccessV1

    require(type(proof) is PeerAuthority and type(proof.access) is AccessV1)
    a = proof.access
    sel = validate(a)
    require(a.stamp.subject == token(proof.subject) and proof.policy_version and proof.audience)
    token(proof.credential_epoch)
    require(time.time() < integer(proof.expires))
    require(sel.location is None and not sel.related and instant(proof.event_time_utc) is not None)
    require(
        a.window_anchor_utc is None or instant(a.window_anchor_utc) == instant(proof.event_time_utc)
    )
    basic = ("trigger_measurements", "trend_windows", "prior_anomalies")
    require(proof.sections in (basic, (*basic, "work_orders")))
    if "work_orders" not in proof.sections:
        require(
            not a.scope.work_order_ids
            and a.orders in ("not_requested", "withheld")
            and a.work_scope is None
        )
    return a


def _coordinates(proof, a):
    root = a.scope.root
    return {
        **dict(root.coordinates._asdict()),
        "anomaly_id": root.anomaly_id,
        "correlation_id": root.correlation_id,
        "detection_event_id": root.detection_event_id,
        "event_time_utc": proof.event_time_utc,
    }


def _target(actual, wanted):
    require(type(wanted) is dict and wanted.keys() == actual.keys())
    for key, value in actual.items():
        require(type(wanted[key]) is type(value))
        require(
            instant(wanted[key]) == instant(value)
            if key == "event_time_utc"
            else wanted[key] == value
        )


def _signal(ref):
    return {
        "binding_pk": ref.binding.binding_pk,
        "binding_key": ref.binding.binding_key,
        "source_id": ref.source,
        "signal_id": ref.signal_id,
    }


def delegation_document(request, *, current, current_enabled, issued_bearer, bearer_expires):
    """Private UDS response to a verified local caller. Return None on any refusal.

    issued_bearer is an already subject+audience+scope-bound short-lived read
    credential supplied by the approved issuer. Never pass a general service token.
    """
    try:
        require(current_enabled() is True)
        p = current()
        a = _typed_access(p)
        s = a.scope
        require(
            request["subject"] == p.subject
            and request["policy_version"] == p.policy_version
            and request["scope"] == "diagnostic_evidence.read"
            and request["audience"] == p.audience
            and request["sections"] == list(p.sections)
        )
        coords = _coordinates(p, a)
        _target(coords, request["selection"])
        expiry = min(p.expires, integer(bearer_expires), int(time.time()) + 300)
        require(
            time.time() < expiry
            and isinstance(issued_bearer, str)
            and 0 < len(issued_bearer) <= 8192
        )
        doc = {
            "scope": "diagnostic_evidence.read",
            "subject": p.subject,
            "policy_version": p.policy_version,
            "audience": p.audience,
            "selection": coords,
            "sections": list(p.sections),
            "authority_revision": a.stamp.authority_revision,
            "source_cut": a.stamp.context_revision,
            "credential_epoch": p.credential_epoch,
            "bindings": [dict(b._asdict()) for b in s.bindings],
            "signals": [_signal(r) for r in s.signals],
            "series": [
                {**_signal(r.signal), "series_id": r.series_id, "sync_rid": r.sync_rid}
                for r in s.series
            ],
            "work_order_ids": list(s.work_order_ids),
            "prior_anomaly_ids": list(s.prior_anomaly_ids),
            "history_window": None
            if s.history_window is None
            else dict(s.history_window._asdict()),
            "pre_breach": None if a.pre_breach is None else dict(a.pre_breach._asdict()),
            "expires_at": expiry,
            "access_token": issued_bearer,
        }
        require(current() == p and current_enabled() is True and time.time() < expiry)
        return doc
    except Exception:
        return None


def query_reply(request, *, current, current_enabled, sources):
    """Return (HTTP status, headers, original package bytes) from a real scoped pull.

    The host has already authenticated an unexpired diagnostic-read bearer for
    this fixed audience and MUST resolve it again in current(). sources is the
    host's request-local, independently authorized native/rule/Work/window cut;
    never deserialize reader objects or import names from HTTP input.
    """
    headers = {"Cache-Control": "private, no-store", "Content-Type": "application/json"}
    try:
        require(current_enabled() is True)
        p = current()
        a = _typed_access(p)
        root = a.scope.root
        require(
            request["version"] == VERSION
            and request["authority_revision"] == a.stamp.authority_revision
            and request["source_cut"] == a.stamp.context_revision
            and request["credential_epoch"] == p.credential_epoch
            and request["sections"] == list(p.sections)
            and request["include_related_equipment"] is False
            and request["include_location"] is False
        )
        _target(_coordinates(p, a), request["expected"])
        from myproject.diagnostic_evidence_reads_v1 import bind_diagnostic_reads_v1
        from myproject.anomaly_evidence_adapter import pull_diagnostic_evidence_v1

        def active():
            return current_enabled() is True and time.time() < p.expires

        def access(coords, aid):
            require(
                active()
                and coords == root.coordinates
                and aid == root.anomaly_id
                and current() == p
            )
            return a

        require(
            set(sources)
            <= {
                "context",
                "rule_model",
                "work_cut",
                "subject_work",
                "work_clock",
                "work_max_age_seconds",
                "events",
                "windows",
            }
        )
        reader = bind_diagnostic_reads_v1(
            enabled=True,
            expected_machine=root.coordinates,
            anomaly_id=root.anomaly_id,
            current_access=access,
            current_enabled=active,
            **sources,
        )
        result = pull_diagnostic_evidence_v1(
            enabled=True,
            expected_machine=root.coordinates,
            anomaly_id=root.anomaly_id,
            assembled_at_utc=datetime.now(UTC).isoformat(),
            readers=reader,
        )
        if result.status not in ("available", "partial") or result.package is None:
            raise ValueError("Diagnostic evidence unavailable")
        data = result.package.canonical_json
        require(type(data) is bytes and 0 < len(data) <= MAX_BYTES)
        access(root.coordinates, root.anomaly_id)
        return (
            200,
            {
                **headers,
                "X-Diagnostic-Authority-Revision": a.stamp.authority_revision,
                "X-Diagnostic-Context-Revision": a.stamp.context_revision,
                "X-Diagnostic-Credential-Epoch": p.credential_epoch,
            },
            data,
        )
    except Exception:
        return 404, headers, b"{}"
