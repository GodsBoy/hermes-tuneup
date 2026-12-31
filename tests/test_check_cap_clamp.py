"""An explicit threshold_tokens that pulls the trigger below the ratio trigger."""

import pytest

from checkutil import run_check
from tuneup import models
from tuneup.checks.cap_clamp import check

pytestmark = pytest.mark.usefixtures("no_output_reservation")


def test_covers_ae2_a_256k_cap_on_a_1m_window_is_low_and_reports_both_numbers(make_profile):
    found = run_check(
        check,
        make_profile,
        "model: {default: claude-opus-5-5, provider: anthropic}\ncompression: {threshold: 0.5, threshold_tokens: 256000}\n",
    )
    assert len(found) == 1
    f = found[0]
    assert f.severity == "low"
    assert "256K" in f.summary and "500K" in f.summary
    assert f.key_path == ["compression", "threshold_tokens"]
    assert (f.current, f.proposed) == (256000, None)
    assert "raise" in f.summary


def test_a_128k_cap_on_a_1m_window_is_medium(make_profile):
    found = run_check(
        check,
        make_profile,
        "model: {default: claude-opus-5-5, provider: anthropic}\ncompression: {threshold: 0.5, threshold_tokens: 128000}\n",
    )
    assert [f.severity for f in found] == ["medium"]


def test_no_cap_means_no_finding(make_profile):
    assert run_check(check, make_profile, "model: {default: claude-opus-5-5, provider: anthropic}\n") == []


def test_a_cap_above_the_ratio_trigger_is_not_reported(make_profile):
    found = run_check(
        check,
        make_profile,
        "model: {default: claude-opus-5-5, provider: anthropic}\ncompression: {threshold: 0.5, threshold_tokens: 600000}\n",
    )
    assert found == []


def test_a_cap_that_clamps_only_a_route_you_switch_to_is_one_finding(make_profile):
    models.declare("anthropic", "claude-opus-5-5")
    found = run_check(
        check,
        make_profile,
        "model: {default: gpt-6.1-sol, provider: openai-codex}\ncompression: {threshold: 0.5, threshold_tokens: 400000}\n",
    )
    [f] = found
    assert "caps compaction at 400K on claude-opus-5-5, a model you switch to, instead of about 500K" in f.summary
    assert f.severity == "low"
