"""Offline golden oracle for the v1 scoped diagnostic *renderer*. No model, DB, HTTP or detector.

The committed synthetic corpus supplies independent numeric/time truth and two actual
frozen manual chunks. Judge the entire visible response, not just annotations on it.
Use `python -m ai.core.evals.scoped_grounding` only at the integrated local gate.
"""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from ai.core.integrations.foundry.evidence_claims import project
from ai.core.integrations.foundry.evidence_local import approved_manual_claims
from ai.core.integrations.foundry.evidence_scope import Binding, Root, Selection
from ai.core.integrations.foundry.evidence_view import _message
from ai.core.integrations.foundry.evidence_wire import instant

HERE = Path(__file__).parent / "golden"
GOLD = HERE / "scoped_diagnostic_grounding_v1.json"
HEADINGS = (
    "Observed measurements",
    "Verified Technician Findings (prior human attestations)",
    "AI Hypotheses (not verified findings)",
    "Supporting and contradicting evidence",
    "Missing, stale and provisional-limit caveats",
    "Recommended manual checks",
)


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


@dataclass(frozen=True)
class Case:
    name: str
    wire: dict
    root: Root
    grant: object
    now: int
    pages: tuple
    visible: frozenset
    docs: tuple


def cases():
    corpus = json.loads(GOLD.read_bytes())
    docs = tuple(corpus["documents"])
    for doc in docs:
        # These are committed fictional Markdown chunks, not live PDFs or a runtime projection.
        if (
            sha256((HERE / "fixtures" / "attachments" / doc["file"]).read_bytes()).hexdigest()
            != doc["sha256"]
        ):
            raise ValueError("Frozen synthetic document changed")
    root = Root(
        Selection("synthetic-turn-thread", 901, 401, "r-machine", 0, 0),
        "synthetic-user",
        "p1",
        frozenset({"diagnostics.maintenance.read"}),
        frozenset({"work_order", "maintenance_record"}),
        1,
        "synthetic:machine:901",
        401,
        "r-anomaly",
        corpus["wire"]["timestamps"]["event_time_utc"],
        None,
        None,
        (Binding(301, "synthetic:binding:301", 201, "mm", "synthetic-level", "r-binding", True),),
        None,
        "open",
    )
    grant = SimpleNamespace(
        bindings=frozenset({(301, "synthetic:binding:301")}),
        signals=frozenset({(301, "synthetic:binding:301", "synthetic-level", 201)}),
        history=None,
        priors=frozenset(),
        orders=frozenset(),
    )
    for name in corpus["cases"]:
        d = deepcopy(corpus["wire"])
        row = d["trigger_measurements"][0]
        now = instant(root.event)
        marks = d["data_quality_flags"]
        if name in ("provisional", "stale"):
            row.update(
                provisional_limits=True,
                threshold_snapshot={
                    "normal_min": None,
                    "normal_max": None,
                    "warn_min": None,
                    "critical_min": None,
                    "critical_max": None,
                    "warn_max": 17.75,
                    "source": 201,
                    "rule_version": "synthetic-r1",
                    "config_snapshot_sha256": None,
                    "provisional_limits": True,
                },
            )
        if name == "stale":
            marks["stale_bindings"] = [{"binding_pk": 301, "binding_key": "synthetic:binding:301"}]
        if name == "missing":
            d["evidence_status"] = "partial"
            d["trigger_measurements"] = []
            d["availability"]["trigger_measurements"] = {
                "status": "unavailable",
                "reasons": ["source_unavailable"],
            }
            marks["missing_bindings"] = [
                {"binding_pk": 301, "binding_key": "synthetic:binding:301"}
            ]
        if name == "foreign-package":
            d["identity"]["client_id"] = 2
        if name == "expired":
            now += 60 * 10**9
        hits = [
            (doc["pk"], doc["document"], doc["rev"], doc["sha256"], doc["page"]) for doc in docs
        ]
        visible = frozenset(
            (doc["pk"], doc["document"], doc["rev"], doc["sha256"])
            for doc in docs
            if (doc["client"], doc["machine"]) == (root.client_id, root.selection.machine_id)
        )
        pages = (
            hits
            if name == "offlimits-document"
            else hits[1:]
            if name == "foreign-only-document"
            else hits[:1]
        )
        yield Case(name, d, root, grant, now, tuple(pages), visible, docs)


def render_case(case):
    package = sha256(canonical(case.wire)).hexdigest()
    raw = canonical({**case.wire, "evidence_package_id": package})
    try:
        bound = project(raw, case.root, case.grant, 60, now_ns=case.now)
    except ValueError:
        bound = None
    local = approved_manual_claims(case.pages, case.visible, case.root.selection.machine_id)
    return _message(case.root, bound, local, show_verified=True).message


def expected(case):
    """Independent, complete list of visible fact/citation pairs for this small frozen corpus."""
    d = case.wire
    missing = case.name == "missing"
    withheld = case.name in ("foreign-package", "expired")
    package = sha256(canonical(d)).hexdigest()
    status = "UNAVAILABLE" if withheld else "PARTIAL" if missing else "AVAILABLE"
    intro = (
        "Machine 901 · anomaly 401. Telemetry evidence: "
        + status
        + (". No measurement is inferred from its absence." if withheld else ".")
    )
    groups = [[] for _ in HEADINGS]
    obs, verified, hyp, sup, gap, manual = groups

    def cited(text, path):
        return text + " — " + package + "#" + path

    def lit(v):
        return "` " + str(v) + " `"

    verified.append("No verified technician finding is available in this selection.")
    if not missing and not withheld:
        row = d["trigger_measurements"][0]
        b = lit(row["binding_key"])
        u = lit(row["unit"])
        v = lit(row["value"])
        base = f"binding {b} (PK {row['binding_pk']}), signal {lit(row['signal_id'])}, window {lit(row['window_start'])} to {lit(row['window_end'])}, unit {u}, source {lit(row['source'])}, calculation `reported_value`"
        obs.append(
            cited(
                f"Reported {v} {u}; quality {lit(row['quality'])}. {base}.",
                "/trigger_measurements/0/value",
            )
        )
        if case.name in ("stale", "provisional"):
            threshold = row["threshold_snapshot"]
            value = lit(threshold["warn_max"])
            sup.append(
                cited(
                    f"Provisional warn_max: {value} {u}; {base}; threshold source {lit(threshold['source'])}.",
                    "/trigger_measurements/0/threshold_snapshot/warn_max",
                )
            )
            if case.name == "provisional":
                sup.append(
                    cited(
                        f"The observed value crossed the reported provisional warn_max reference. {base}. This comparison is not a diagnosis or an alarm decision.",
                        "/trigger_measurements/0/value and "
                        + package
                        + "#/trigger_measurements/0/threshold_snapshot/warn_max",
                    )
                )
        else:
            gap.append(
                cited(
                    f"No threshold snapshot for {b}.", "/trigger_measurements/0/threshold_snapshot"
                )
            )
    else:
        obs.append("No citation-ready measurement was established.")
    if not hyp:
        hyp.append("No cause can be ranked from the verified evidence.")
    if not sup:
        sup.append("No further supporting or contradicting evidence was verified.")
    if withheld:
        gap.append("Coverage and freshness are not inferred.")
    else:
        for label in ("stale_bindings", "missing_bindings"):
            for i, r in enumerate(d["data_quality_flags"][label]):
                gap.append(
                    cited(
                        f"{label}: binding {lit(r['binding_key'])}.",
                        f"/data_quality_flags/{label}/{i}",
                    )
                )
        for label in ("recorded_replay_flag", "display_shifted_flag"):
            gap.append(cited(f"{label}: false.", "/data_quality_flags/" + label))
        gap.append(
            cited(
                "Threshold references in this schema are provisional, not approved operating limits. A flag does not establish a configured bound.",
                "/data_quality_flags/provisional_limits_flag",
            )
        )
        if missing:
            gap.append(
                cited("Only part of the requested evidence was available.", "/evidence_status")
            )
            gap.append(
                cited(
                    "trigger_measurements: unavailable. Do not infer an empty population.",
                    "/availability/trigger_measurements/status",
                )
            )
        for section in ("trend_windows", "work_orders", "prior_anomalies"):
            gap.append(
                cited(
                    f"{section}: the authorized selection returned no rows.",
                    "/availability/" + section + "/status",
                )
            )
    if case.name != "foreign-only-document":
        doc = case.docs[0]
        manual.append(
            "Compare the observation with the approved manual page before selecting a procedure. — "
            + f"document {lit(doc['document'])}, revision {lit(doc['rev'])}, page {doc['page']}, SHA-256 {doc['sha256']}, verified exact applicability: machine 901"
        )
    else:
        manual.append(
            "No approved page with verified applicability was found; obtain the current machine manual before performing a check."
        )
    return intro, groups


def score(case, message):
    # Closed rendered grammar: reject hidden extra prose, duplicates, misplaced claims,
    # uncited numbers, time shifts, dangling references, or even an unlabelled foreign value.
    blocks = message.split("\n\n")
    intro, groups = expected(case)
    if not blocks or blocks[0] != intro:
        return False
    seen = []
    sections = []
    for block in blocks[1:]:
        if block.startswith("**") and block.endswith("**"):
            seen.append(block[2:-2])
            sections.append([])
        elif sections and block.startswith("- "):
            sections[-1].append(block[2:])
        else:
            return False
    return (
        tuple(seen) == HEADINGS
        and len(sections) == len(groups)
        and all(Counter(have) == Counter(want) for have, want in zip(sections, groups, strict=True))
    )


def main():
    failed = [c.name for c in cases() if not score(c, render_case(c))]
    print(json.dumps({"fixture": "scoped-grounding-gold-v1", "failed_cases": failed}))
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
