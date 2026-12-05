"""The published wire includes the additive observation without changing the S43 core."""

import pytest

from ai.core.agui.translate import (
    CUSTOM_CHANNELS,
    EXTENSION_CHANNELS,
    PUBLISHED_CUSTOM_CHANNELS,
    SpecTranslator,
)


def test_published_channels_are_a_disjoint_extension_of_the_frozen_core():
    assert EXTENSION_CHANNELS == ("aimms.sourceObservation",)
    assert set(CUSTOM_CHANNELS).isdisjoint(EXTENSION_CHANNELS)
    assert PUBLISHED_CUSTOM_CHANNELS == CUSTOM_CHANNELS + EXTENSION_CHANNELS
    assert len(PUBLISHED_CUSTOM_CHANNELS) == len(set(PUBLISHED_CUSTOM_CHANNELS))


@pytest.mark.parametrize("kind", ("source_observation", "source_record_analysis", "recorded_history_analysis"))
def test_observation_uses_the_published_extension(kind):
    payload = {"status": "unavailable"}
    translator = SpecTranslator(thread_id="synthetic-thread", run_id="synthetic-run")
    [event] = translator.translate(
        {"type": "STATE_DELTA", "timestamp": 1000, "kind": kind, "source_observation": payload}
    )
    assert event["type"] == "CUSTOM"
    assert event["name"] == "aimms.sourceObservation"
    assert event["name"] in PUBLISHED_CUSTOM_CHANNELS
    assert event["value"] == payload
