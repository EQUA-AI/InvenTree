"""Synthetic source contract witnesses for the combined LOCAL-TEST gate."""

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ai.core.integrations.foundry import evidence_client as client
from ai.core.integrations.foundry.evidence_wire import decode, instant, number


def sealed(value):
    def canonical(x):
        return json.dumps(x, separators=(",", ":"), sort_keys=True).encode()

    return canonical({**value, "evidence_package_id": hashlib.sha256(canonical(value)).hexdigest()})


def test_integrity_uses_python_numbers_and_exact_timestamps():
    original = sealed({"version": "aimms-diagnostic-evidence-v1", "x": 11.0})
    assert decode(original)["x"] == 11.0
    with pytest.raises(ValueError):
        decode(original.replace(b"11.0", b"11"))
    assert (
        instant("2020-01-01T00:00:00.000000002Z") - instant("2020-01-01T00:00:00.000000001+00:00")
        == 1
    )


@pytest.mark.parametrize("body", [b'{"x":0,"x":0}', b'{"x":NaN}', b"{}", b" " * 2_000_001])
def test_ambiguous_or_oversized_package_is_refused(body):
    with pytest.raises(ValueError):
        decode(body)


@pytest.mark.parametrize("value", [True, None, float("inf"), "1"])
def test_nonmeasurements_are_not_values(value):
    with pytest.raises(ValueError):
        number(value)


@pytest.mark.asyncio
async def test_singleflight_shares_only_outstanding_identical_keys():
    calls = []
    waiting = asyncio.Event()

    async def fetch():
        calls.append(1)
        await waiting.wait()
        return b"ok"

    budget = asyncio.get_running_loop().time() + 2
    jobs = [
        asyncio.create_task(client.singleflight(key, fetch, budget))
        for key in ((1, "r"), (1, "r"), (2, "r"))
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    waiting.set()
    assert await asyncio.gather(*jobs) == [b"ok"] * 3
    assert len(calls) == 2
    assert await client.singleflight((1, "r"), fetch, budget) == b"ok"
    assert len(calls) == 3


def joint_case(*, occurrence_and_sources=None):
    """Both joined projects on PYTHONPATH. Real package assembler, no network or database."""
    from myproject.tests._diagnostic_pull_fixture import context, fixture
    from ai.core.integrations.foundry.evidence_peer import PeerAuthority
    from ai.core.integrations.foundry.evidence_scope import Binding, Root, Selection

    a, fact = fixture() if occurrence_and_sources is None else occurrence_and_sources[:2]
    occurrence = a.scope.root
    coords = occurrence.coordinates
    sig = a.scope.signals[0]
    sel = Selection("thread-synthetic", coords.machine_id, occurrence.anomaly_id, "native-r1", 1, 0)
    root = Root(
        sel,
        a.stamp.subject,
        "p1",
        frozenset({"diagnostics.health.read", "diagnostics.machine.read"}),
        frozenset({"maintenance_record"}),
        coords.client_id,
        coords.machine_key,
        occurrence.anomaly_id,
        "occurrence-r1",
        fact.anomaly.event_time_utc,
        None,
        None,
        (
            Binding(
                sig.binding.binding_pk,
                sig.binding.binding_key,
                sig.source,
                "bar",
                "x",
                "binding-r1",
                True,
            ),
        ),
        None,
        "open",
    )
    p = PeerAuthority(
        root.subject,
        "p1",
        "https://synthetic.invalid/read",
        "issued-epoch",
        int(time.time()) + 85,
        a,
        root.event,
        tuple(root.sections()),
    )
    return (
        root,
        p,
        {
            "context": context(a, fact),
            **({} if occurrence_and_sources is None else occurrence_and_sources[2]),
        },
    )


def test_joined_producer_consumer_observation_and_missing_provenance():
    from ai.core.integrations.foundry import evidence_peer as peer, evidence_transport as tr
    from ai.core.integrations.foundry.evidence_claims import GAP, HYP, OBS, project

    root, p, sources = joint_case()
    a = p.access
    scope_request = {
        "subject": p.subject,
        "policy_version": p.policy_version,
        "audience": p.audience,
        "scope": "diagnostic_evidence.read",
        "selection": root.coordinates(),
        "sections": root.sections(),
    }
    issued = peer.delegation_document(
        scope_request,
        current=lambda: p,
        current_enabled=lambda: True,
        issued_bearer="synthetic-only",
        bearer_expires=p.expires,
    )
    assert issued is not None
    grant = tr._grant(
        issued,
        SimpleNamespace(subject=p.subject, policy_version=p.policy_version),
        root,
        p.audience,
    )
    request = {
        "version": "aimms-diagnostic-evidence-v1",
        "expected": root.coordinates(),
        "source_cut": a.stamp.context_revision,
        "authority_revision": a.stamp.authority_revision,
        "credential_epoch": p.credential_epoch,
        "sections": root.sections(),
        "include_related_equipment": False,
        "include_location": False,
    }
    status, headers, raw = peer.query_reply(
        request, current=lambda: p, current_enabled=lambda: True, sources=sources
    )
    assert status == 200 and headers["X-Diagnostic-Context-Revision"] == grant.cut
    projection = project(raw, root, grant, 60)
    doc = decode(raw)
    measurement = doc["trigger_measurements"][0]
    witness = next(c for c in projection.claims if c.section == OBS)
    assert witness.citation == projection.package + "#" + measurement["evidence_ref"] + "/value"
    for key in (
        "binding_key",
        "value",
        "unit",
        "source",
        "window_start",
        "window_end",
        "calculation",
    ):
        assert str(measurement[key]) in witness.text
    assert projection.status == "PARTIAL" and any(
        c.section == GAP and "provisional" in c.text for c in projection.claims
    )
    assert not any(c.section == HYP for c in projection.claims)
    assert (
        peer.query_reply(
            {
                **request,
                "expected": {**root.coordinates(), "machine_id": root.selection.machine_id + 1},
            },
            current=lambda: p,
            current_enabled=lambda: True,
            sources=sources,
        )[0]
        == 404
    )
    assert (
        peer.query_reply(
            request,
            current=lambda: replace(p, credential_epoch="rotated"),
            current_enabled=lambda: True,
            sources=sources,
        )[0]
        == 404
    )
    with pytest.raises(ValueError):
        project(raw, root, replace(grant, signals=frozenset()), 60)
    with pytest.raises(ValueError):
        project(raw, root, grant, 60, now_ns=projection.expires_ns)


def test_peer_disabled_never_resolves_subject_or_reads_sources():
    from ai.core.integrations.foundry.evidence_peer import query_reply

    def denied():
        pytest.fail("disabled boundary looked up a subject")

    status, headers, body = query_reply(
        {}, current=denied, current_enabled=lambda: False, sources={}
    )
    assert status == 404 and body == b"{}" and "no-store" in headers["Cache-Control"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,encoding,length,parts",
    [
        (403, "identity", None, ()),
        (302, "identity", None, ()),
        (200, "gzip", None, (b"x",)),
        (200, "identity", "100", ()),
        (200, "identity", None, (b"123", b"456")),
        (200, "identity", "3", (b"1",)),
    ],
)
async def test_unsafe_or_truncated_transport_is_unavailable(code, encoding, length, parts):
    from ai.core.integrations.foundry.evidence_transport import _body

    class Reply:
        status_code = code
        headers = {
            "content-type": "application/json",
            "content-encoding": encoding,
            **({"content-length": length} if length else {}),
        }

        async def aiter_raw(self, *, chunk_size):
            for part in parts:
                yield part

    with pytest.raises(ValueError):
        await _body(Reply(), 5)


@pytest.mark.asyncio
async def test_denied_or_disabled_reader_starts_no_remote_read(monkeypatch):
    from ai.core.integrations.foundry.evidence_scope import Selection

    sel = Selection("synthetic-thread", 2, 3, "rev", 1, 0)
    monkeypatch.setattr(
        client.transport, "delegation", lambda *a: pytest.fail("denied request reached the broker")
    )

    async def denied(*args):
        return None

    monkeypatch.setattr(client, "current", denied)
    for permitted in (False, True):
        monkeypatch.setattr(client, "permitted", lambda value=permitted: value)
        result = await client._acquire(
            2, 3, object(), sel, asyncio.get_running_loop().time() + 5, None, 60
        )
        assert result.evidence_status == "UNAVAILABLE" and result.projection is None
    assert not client._flights


@pytest.mark.asyncio
async def test_replay_only_returns_reference_without_read(monkeypatch):
    from ai.core.integrations.foundry import evidence_display as display

    msg = display.MARKER + " [explicit reread](/synthetic-reference)"
    result = SimpleNamespace(replayed=True, workflow_used=display.RAIL, message=msg)
    monkeypatch.setattr(display, "render", lambda *args: pytest.fail("replay reopened the reader"))
    assert await display.fresh_message(object(), result) == msg


@pytest.mark.asyncio
async def test_waiter_deadline_does_not_wait_for_transport_cleanup():
    from ai.core.integrations.foundry.evidence_deadline import by_deadline

    waiting = asyncio.Event()
    cleanup = asyncio.Event()
    finished = asyncio.Event()

    async def worker():
        try:
            await waiting.wait()
        finally:
            await cleanup.wait()
            finished.set()

    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                by_deadline(worker, asyncio.get_running_loop().time() + 0.02), 1.0
            )
        assert not finished.is_set()
    finally:
        cleanup.set()
    await asyncio.wait_for(finished.wait(), 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [True, False])
async def test_stream_contains_only_a_reference_not_the_report(monkeypatch, replay):
    from ai.core.integrations.foundry import evidence_display as display
    from ai.core.streaming import AGUIEvent, EventType

    msg = display.MARKER + " [Open a freshly authorized diagnostic view](/synthetic-reference)."
    result = SimpleNamespace(
        replayed=replay, workflow_used=display.RAIL, message=msg, thread_id="thread", turn_id="turn"
    )
    completed = asyncio.get_running_loop().create_future()
    completed.set_result(result)
    monkeypatch.setattr(display, "render", lambda *args: pytest.fail("stream queued a payload"))
    event = AGUIEvent(
        event_type=EventType.TEXT_MESSAGE_CONTENT,
        thread_id="thread",
        run_id="diag-read:turn",
        data={"delta": msg, "messageId": "diag-read:turn:response"},
    )
    actual = await display.stream_projection(object(), completed)(event)
    assert actual.data["delta"] == (msg if replay else msg + display.FRESH_SUFFIX)
    assert event.data["delta"] == msg


def test_joined_windows_cite_real_series_and_abstain_on_empty_statistics():
    from myproject.tests._diagnostic_pull_fixture import numeric_setup
    from myproject.tests.test_diagnostic_evidence_reads_v1 import numeric_source
    from myproject.diagnostic_evidence_package import TrendPoint
    from ai.core.integrations.foundry import evidence_peer as peer, evidence_transport as tr
    from ai.core.integrations.foundry.evidence_claims import GAP, OBS, SUP, project

    a, n, views, rule, series = numeric_setup()
    window = numeric_source(
        a,
        series,
        [
            TrendPoint("2020-01-02T23:00:00.123456789Z", 11.0, "GOOD"),
            TrendPoint("2020-01-02T23:45:00Z", 13.0, "GOOD"),
        ],
    )
    root, p, sources = joint_case(
        occurrence_and_sources=(
            a,
            n,
            {"rule_model": views.additive_sensor_properties(), "windows": window},
        )
    )
    auth = {
        "subject": p.subject,
        "policy_version": p.policy_version,
        "audience": p.audience,
        "scope": "diagnostic_evidence.read",
        "selection": root.coordinates(),
        "sections": root.sections(),
    }
    doc = peer.delegation_document(
        auth,
        current=lambda: p,
        current_enabled=lambda: True,
        issued_bearer="test",
        bearer_expires=p.expires,
    )
    assert doc is not None
    grant = tr._grant(
        doc, SimpleNamespace(subject=p.subject, policy_version=p.policy_version), root, p.audience
    )
    request = {
        "version": "aimms-diagnostic-evidence-v1",
        "expected": root.coordinates(),
        "source_cut": grant.cut,
        "authority_revision": grant.revision,
        "credential_epoch": p.credential_epoch,
        "sections": root.sections(),
        "include_related_equipment": False,
        "include_location": False,
    }
    status, _, raw = peer.query_reply(
        request, current=lambda: p, current_enabled=lambda: True, sources=sources
    )
    assert status == 200
    found = project(raw, root, grant, 60)
    wire = decode(raw)
    for w in wire["trend_windows"]:
        pointer = found.package + "#" + w["evidence_ref"] + "/stats"
        if w["stats"]["mean"] is None:
            assert any(c.section == GAP and c.citation == pointer for c in found.claims)
            assert not any(
                c.section == OBS and c.citation.startswith(pointer) for c in found.claims
            )
        else:
            c = next(
                c for c in found.claims if c.section == OBS and c.citation == pointer + "/mean"
            )
            assert all(
                str(w[k]) in c.text
                for k in (
                    "binding_key",
                    "window_start",
                    "window_end",
                    "source",
                    "unit",
                    "series_id",
                    "sync_rid",
                    "aggregation_method",
                )
            )
            assert str(w["stats"]["mean"]) in c.text
    assert {w["window_kind"] for w in wire["trend_windows"]} == {"1h", "24h", "pre_breach"}
    assert any(
        c.section == SUP and c.citation.endswith("/threshold_snapshot/critical_max")
        for c in found.claims
    )
