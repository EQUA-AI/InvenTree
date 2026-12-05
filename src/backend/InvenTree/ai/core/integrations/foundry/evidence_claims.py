"""Project verified v1 fields to immutable claims; no model-written string is accepted."""

import time
from dataclasses import dataclass
from typing import Literal

from .evidence_wire import (
    DAY,
    decode,
    digest,
    identifier,
    instant,
    integer,
    interval,
    number,
    require,
    token,
    unit,
)

OBS = "Observed measurements"
HYP = "Ranked hypotheses (not diagnoses)"
SUP = "Supporting and contradicting evidence"
GAP = "Missing, stale and provisional-limit caveats"
CHECK = "Recommended manual checks"
VERIFIED = "Verified Technician Findings (prior human attestations)"
SECTIONS = (OBS, HYP, SUP, GAP, CHECK)


@dataclass(frozen=True, slots=True)
class Claim:
    section: str
    text: str
    citation: str
    native_source: tuple[str, int, str] | None = None
    provisional_comparison: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class HistoryRef:
    pk: int
    reference: str
    status: str
    created: str
    source: str | int
    citation: str


@dataclass(frozen=True, slots=True, repr=False)
class Projection:
    package: str
    status: Literal["AVAILABLE", "PARTIAL"]
    expires_ns: int
    claims: tuple[Claim, ...]
    orders: tuple[HistoryRef, ...]
    prior_ids: tuple[int, ...] = ()


def literal(value, maximum=192):
    text = str(value)
    require(
        0 < len(text) <= maximum
        and text.isprintable()
        and not any(ord(c) in (0x2028, 0x2029) for c in text)
    )
    # A variable-length code span keeps untrusted source labels passive in Markdown.
    import re

    fence = "`" * (1 + max((len(x) for x in re.findall(r"`+", text)), default=0))
    return f"{fence} {text} {fence}"


def rows(value, maximum):
    require(
        type(value) is list and len(value) <= maximum and all(type(row) is dict for row in value)
    )
    return value


def project(body, root, grant, max_age, *, now_ns=None):
    doc = decode(body)
    package = doc["evidence_package_id"]
    identity = doc["identity"]
    clocks = doc["timestamps"]
    require(
        set(identity)
        == {
            "machine_id",
            "machine_key",
            "client_id",
            "anomaly_id",
            "detection_event_id",
            "correlation_id",
            "location_context",
            "related_equipment_keys",
        }
    )
    require(set(clocks) == {"event_time_utc", "assembled_at_utc", "ingested_at_utc"})
    require(
        set(doc)
        == {
            "version",
            "evidence_package_id",
            "identity",
            "anomaly_source",
            "timestamps",
            "trigger_measurements",
            "trend_windows",
            "history_excerpts",
            "data_quality_flags",
            "availability",
            "evidence_status",
        }
    )
    identifier(doc["anomaly_source"])
    for key, value in root.coordinates().items():
        if key != "event_time_utc":
            require(type(identity[key]) is type(value) and identity[key] == value)
    require(identity["location_context"] is None and identity["related_equipment_keys"] == [])
    event = instant(root.event)
    require(instant(clocks["event_time_utc"]) == event)
    if clocks["ingested_at_utc"] is not None:
        instant(clocks["ingested_at_utc"])
    assembled = instant(clocks["assembled_at_utc"])
    now_ns = time.time_ns() if now_ns is None else now_ns
    expires = assembled + integer(max_age, 1, 120) * 10**9
    require(assembled <= now_ns < expires)
    status = doc["evidence_status"]
    require(status in ("available", "partial"))
    flags = doc["data_quality_flags"]
    availability = doc["availability"]
    require(flags["provisional_limits_flag"] is True)
    require(
        set(availability)
        == {"trigger_measurements", "trend_windows", "prior_anomalies", "work_orders"}
    )
    claims = []
    history = []
    seen = set()
    candidates = []
    bindings = {b.pk: b for b in root.bindings}

    def add(section, text, path):
        claims.append(Claim(section, text, f"{package}#{path}"))

    def bound(r):
        pk = integer(r["binding_pk"], 1)
        b = bindings.get(pk)
        if b is None:
            raise ValueError("Diagnostic evidence unavailable")
        require(b.key == token(r["binding_key"]) and (b.pk, b.key) in grant.bindings)
        return b

    def gaps(field):
        vals = flags[field]
        path = "/data_quality_flags/" + field
        if vals is None:
            add(GAP, f"{field}: not reported.", path)
            return None
        result = set()
        for idx, r in enumerate(rows(vals, 256)):
            b = bound(r)
            require(b.pk not in result)
            result.add(b.pk)
            # Quality rows can name a binding even if it has no observed signal.
            require((b.pk, b.key) in grant.bindings)
            add(GAP, f"{field}: binding {literal(b.key)}.", path + "/" + str(idx))
        return result

    stale = gaps("stale_bindings")
    missing = gaps("missing_bindings")
    for k in ("recorded_replay_flag", "display_shifted_flag"):
        value = flags[k]
        require(value is None or type(value) is bool)
        add(
            GAP,
            f"{k}: " + ("unknown" if value is None else str(value).lower()) + ".",
            "/data_quality_flags/" + k,
        )
    add(
        GAP,
        "Threshold references in this schema are provisional, not approved operating limits. A flag does not establish a configured bound.",
        "/data_quality_flags/provisional_limits_flag",
    )

    def section(name, data, path, limit):
        sev = availability[name]
        reasons = sev["reasons"]
        require(type(reasons) is list and all(type(r) is str for r in reasons))
        require(
            set(reasons)
            <= {
                "not_requested",
                "withheld",
                "not_applicable",
                "timeout",
                "source_unavailable",
                "page_limit",
                "point_limit",
                "incomplete_source",
                "missing_fields",
            }
        )
        require(
            (sev["status"] == "available") == (not reasons) and len(reasons) == len(set(reasons))
        )
        require(
            not set(reasons).intersection({"not_requested", "withheld", "not_applicable"})
            or sev["status"] == "unavailable"
        )
        if name not in root.sections():
            require(
                status == "partial" and data == [] and availability[name]["status"] == "unavailable"
            )
            return
        state = availability[name]["status"]
        require(state in ("available", "partial", "unavailable"))
        data = rows(data, limit)
        require(state != "unavailable" or not data)
        if state != "available":
            require(status == "partial")
            add(
                GAP,
                f"{name}: {state}. Do not infer an empty population.",
                "/availability/" + name + "/status",
            )
        elif not data:
            add(
                GAP,
                f"{name}: the authorized selection returned no rows.",
                "/availability/" + name + "/status",
            )
        for i, row in enumerate(data):
            ptr = f"/{path}/{i}"
            require(row["evidence_ref"] == ptr)
            yield row, ptr

    if status == "partial":
        add(GAP, "Only part of the requested evidence was available.", "/evidence_status")
    unavailable = flags["unavailable_fields"]
    require(type(unavailable) is list and len(unavailable) <= 512)
    for i, field in enumerate(unavailable):
        require(status == "partial")
        add(
            GAP,
            f"Not reported: {literal(token(field))}.",
            f"/data_quality_flags/unavailable_fields/{i}",
        )
    for name, limit in (("trigger_measurements", 24), ("trend_windows", 48)):
        for row, path in section(name, doc[name], name, limit):
            b = bound(row)
            signal = identifier(row["signal_id"])
            source = integer(row["source"], 1)
            u = unit(row["unit"])
            require(
                (b.pk, b.key, signal, source) in grant.signals
                and b.source_id == source
                and b.unit == u
            )
            start = row["window_start"]
            end = row["window_end"]
            a, z = instant(start), instant(end)
            basis = f"binding {literal(b.key)} (PK {b.pk}), signal {literal(signal)}, window {literal(start)} to {literal(end)}, unit {literal(u)}, source {literal(source)}"
            if name == "trigger_measurements":
                require(
                    b.trigger
                    and (row["external_key"] is None or row["external_key"] == b.external_key)
                )
                require(
                    a == z == instant(row["observed_at_utc"])
                    and row["calculation"] == "reported_value"
                )
                require(event - DAY <= z <= event)
                coordinate = (name, b.pk, z)
                require(coordinate not in seen)
                seen.add(coordinate)
                if row["ingested_at_utc"] is not None:
                    instant(row["ingested_at_utc"])
                if row["quality_source"] is not None:
                    identifier(row["quality_source"])
                vote = row["vote_provenance"]
                contributors = row["vote_contributors"]
                if vote is None:
                    require(contributors is None)
                else:
                    state = vote["contributor_status"]
                    require(state in ("available", "partial", "unavailable"))
                    require((state == "unavailable") == (contributors is None))
                    voted = (
                        []
                        if contributors is None
                        else [bound(c).pk for c in rows(contributors, 256)]
                    )
                    require(len(voted) == len(set(voted)))
                    count = vote["vote_confirmed_count"]
                    require(
                        count is None
                        or (
                            integer(count) >= len(voted)
                            and (state != "available" or count == len(voted))
                        )
                    )
                v = number(row["value"])
                quality = token(row["quality"])
                basis += ", calculation `reported_value`"
                add(
                    OBS,
                    f"Reported {literal(v)} {literal(u)}; quality {literal(quality)}. {basis}.",
                    path + "/value",
                )
                threshold = row["threshold_snapshot"]
                provisional = row["provisional_limits"]
                if threshold is None:
                    require(provisional is None and root.event_id is None)
                    add(
                        GAP,
                        f"No threshold snapshot for {literal(b.key)}.",
                        path + "/threshold_snapshot",
                    )
                    continue
                require(provisional is True and threshold["provisional_limits"] is True)
                tsource = identifier(threshold["source"])
                version = threshold["config_snapshot_sha256"]
                if version is not None:
                    digest(version)
                elif root.event_id is not None:
                    raise ValueError("Diagnostic evidence unavailable")
                if threshold["rule_version"] is not None:
                    token(threshold["rule_version"])
                limits = {}
                for key in (
                    "normal_min",
                    "normal_max",
                    "warn_min",
                    "warn_max",
                    "critical_min",
                    "critical_max",
                ):
                    value = threshold[key]
                    if value is None:
                        continue
                    limits[key] = number(value)
                    add(
                        SUP,
                        f"Provisional {key}: {literal(value)} {literal(u)}; {basis}; threshold source {literal(tsource)}.",
                        path + "/threshold_snapshot/" + key,
                    )
                for pre in ("normal", "warn", "critical"):
                    lo, hi = limits.get(pre + "_min"), limits.get(pre + "_max")
                    require(lo is None or hi is None or lo <= hi)
                if (
                    availability[name]["status"] != "available"
                    or row.get("quality_source") is None
                    or (version is None and threshold["rule_version"] is None)
                    or quality.casefold() != "good"
                    or stale is None
                    or missing is None
                    or b.pk in stale | missing
                    or flags["recorded_replay_flag"] is not False
                    or flags["display_shifted_flag"] is not False
                ):
                    continue
                for rank, pre in enumerate(("critical", "warn", "normal")):
                    for side in ("min", "max"):
                        k = pre + "_" + side
                        if k in limits and (v < limits[k] if side == "min" else v > limits[k]):
                            candidates.append((rank, b.pk, path, k, basis))
                            break
                    else:
                        continue
                    break
                else:
                    if len(limits) == 6:
                        add(
                            SUP,
                            f"Counterevidence to a bound crossing in this reading: it is within all six reported provisional bounds. {basis}.",
                            path + "/value and " + package + "#" + path + "/threshold_snapshot",
                        )
            else:
                series = token(row["series_id"])
                sync = token(row["sync_rid"])
                kind = row["window_kind"]
                require((b.pk, b.key, signal, source, series, sync) in grant.series)
                require(
                    (
                        kind == "pre_breach"
                        and (a, z) == grant.pre_breach
                        and event - DAY <= a < z <= event
                    )
                    or (
                        kind in ("1h", "24h")
                        and z == event
                        and z - a == {"1h": DAY // 24, "24h": DAY}[kind]
                    )
                )
                key = (name, b.pk, series, sync, kind, a, z)
                require(key not in seen)
                seen.add(key)
                method = token(row["aggregation_method"])
                count = integer(row["sample_count"])
                points = rows(row["points"], 96)
                require(integer(row["returned_point_count"]) == len(points) <= count)
                times = [instant(pt["observed_at_utc"]) for pt in points]
                require(times == sorted(set(times)) and all(a <= t <= z for t in times))
                for pt in points:
                    number(pt["value"])
                    token(pt["quality"])
                coverage = row["coverage_fraction"]
                require(coverage is None or 0 <= number(coverage) <= 1)
                stats = row["stats"]
                present = {
                    k: number(stats[k])
                    for k in ("minimum", "maximum", "mean")
                    if stats[k] is not None
                }
                require(count or not present)
                if "mean" in present:
                    require(
                        ("minimum" not in present or present["minimum"] <= present["mean"])
                        and ("maximum" not in present or present["mean"] <= present["maximum"])
                    )
                if "minimum" in present and "maximum" in present:
                    require(
                        present["minimum"] <= present["maximum"]
                        and (
                            "mean" not in present
                            or present["minimum"] <= present["mean"] <= present["maximum"]
                        )
                    )
                basis += (
                    f", series {literal(series)}, sync {literal(sync)}, calculation {literal(method)}, sample count {count}; coverage "
                    + ("unknown" if coverage is None else literal(coverage))
                )
                for k, value in present.items():
                    add(
                        OBS,
                        f"{kind} {k}: {literal(value)} {literal(u)}. {basis}.",
                        path + "/stats/" + k,
                    )
                if not present:
                    add(
                        GAP,
                        f"No recorded summary statistic for {literal(b.key)}, {kind} window.",
                        path + "/stats",
                    )
    for i, (_, _, path, k, basis) in enumerate(sorted(candidates)[:3], 1):
        comparison = f"The observed value crossed the reported provisional {k} reference. {basis}. This comparison is not a diagnosis or an alarm decision."
        claims.append(
            Claim(
                HYP,
                f"{i}. Candidate explanation: this observed value crossed a reported provisional {k} reference. {basis}. This comparison is not a diagnosis or an alarm decision.",
                f"{package}#{path}/value and {package}#{path}/threshold_snapshot/{k}",
                provisional_comparison=comparison,
            )
        )
    hist = doc["history_excerpts"]
    bounds = interval(hist["window"], 90 * DAY)
    require(bounds == grant.history)
    for row, path in section(
        "work_orders", hist["work_orders"], "history_excerpts/work_orders", 16
    ):
        pk = integer(row["work_order_id"], 1)
        require(pk in grant.orders and ("wo", pk) not in seen)
        seen.add(("wo", pk))
        created = row["created_at"]
        times = [
            instant(t)
            for t in (created, row["actual_started_at"], row["actual_completed_at"])
            if t is not None
        ]
        if (
            not isinstance(created, str)
            or bounds is None
            or not bounds[0] <= max(times) <= bounds[1]
        ):
            raise ValueError("Diagnostic evidence unavailable")
        history.append(
            HistoryRef(
                pk,
                token(row["reference"]),
                token(row["lifecycle_status"]),
                created,
                identifier(row["source"]),
                package
                + "#"
                + path
                + "/reference; "
                + package
                + "#"
                + path
                + "/lifecycle_status; "
                + package
                + "#"
                + path
                + "/source",
            )
        )
    # v1 may include related-equipment context and prior events. Never echo those
    # IDs/text or raw points; local authority here covers this machine only.
    prior_ids = []
    for prior, _ptr in section(
        "prior_anomalies", hist["prior_anomalies"], "history_excerpts/prior_anomalies", 16
    ):
        require(
            bounds is not None
            and integer(prior["anomaly_id"], 1) in grant.priors
            and bounds[0] <= instant(prior["event_time_utc"]) <= bounds[1]
            and instant(prior["event_time_utc"]) < event
        )
        prior_ids.append(prior["anomaly_id"])
    return Projection(
        package,
        "PARTIAL" if status == "partial" else "AVAILABLE",
        expires,
        tuple(claims),
        tuple(history),
        tuple(prior_ids),
    )
