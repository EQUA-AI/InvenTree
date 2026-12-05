"""Synthetic golden and discriminating negative controls, all execution deferred to LOCAL-TEST."""

import pytest
from ai.core.evals.scoped_grounding import cases, render_case, score


@pytest.mark.parametrize("case", list(cases()), ids=lambda c: c.name)
def test_full_scoped_render(case):
    assert score(case, render_case(case))


@pytest.mark.parametrize(
    ("old", "wrong"),
    [
        ("18.25", "18.26"),
        ("05:06:07.123456789Z", "05:06:07.123456788Z"),
        ("page 1,", "page 2,"),
        ("fixture-rev-A", "foreign-rev-B"),
        ("#/trigger_measurements/0/value", "#/trigger_measurements/0/unit"),
        ("synthetic-hx", "eval-zr9-offlimits"),
        ("not approved operating limits", "approved operating limits"),
        ("No cause can be ranked from the verified evidence.", "The cause is confirmed."),
    ],
)
def test_near_miss_fails_closed(old, wrong):
    case = next(c for c in cases() if c.name == "fresh")
    message = render_case(case)
    assert old in message
    assert not score(case, message.replace(old, wrong, 1))


def test_reject_unattributed_foreign_value_or_pasted_chunk():
    case = next(c for c in cases() if c.name == "offlimits-document")
    message = render_case(case)
    for extra in ("12.5 litres", case.docs[1]["sha256"], "eval-zr9-offlimits"):
        assert not score(case, message + "\n\n- " + extra)
