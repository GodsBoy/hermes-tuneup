"""A Hermes change tuneup does not know about degrades a report; it never breaks one."""

from __future__ import annotations

import functools
import json
from argparse import Namespace
from unittest import mock

import pytest

from tuneup import cli, commands, fixes, report, tool
from tuneup import hermes_adapter as adapter

PRUNING = """
model: {default: gpt-6.1-sol, provider: openai-codex}
fallback_providers: [{model: claude-opus-5-5, provider: anthropic}]
compression: {proactive_prune_tokens: 48000}
"""
CHECK_JSON = Namespace(tuneup_command="check", only=None, json=True)
CHECK_TEXT = Namespace(tuneup_command="check", only=None, json=False)


def _fail(*args, **kwargs):
    raise RuntimeError("sk-live-config-value")


@pytest.fixture
def profiles_unlisted(monkeypatch):
    import hermes_cli.profiles

    monkeypatch.setattr(hermes_cli.profiles, "list_profile_names", _fail)


def _shape(value):
    """The keys of a report, however deep, without its values."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items() if k != "factors"}
    if isinstance(value, list):
        return [_shape(v) for v in value]
    return None


@pytest.mark.parametrize("change", ["a new required argument", "removed"])
def test_a_changed_trigger_method_leaves_every_profile_and_the_other_checks(make_profile, monkeypatch, capsys, change):
    from agent.context_compressor import ContextCompressor

    make_profile("default", PRUNING)
    make_profile("alpha", PRUNING)
    before = report.build_report(active="default")
    if change == "removed":
        monkeypatch.delattr(ContextCompressor, "_derive_trigger")
    else:
        monkeypatch.setattr(ContextCompressor, "_derive_trigger", lambda self, model, window, provider, wire: None)

    assert cli.handle(CHECK_JSON) == cli.EXIT_UNRESOLVED
    after = json.loads(capsys.readouterr().out)
    assert _shape(after) == _shape(before)
    for entry in after["profiles"]:
        assert [r["status"] for r in entry["routes"]] == ["unresolved"] * 3
        assert "_derive_trigger" in entry["routes"][0]["note"]
        assert [f["check"] for f in entry["findings"]] == ["prune_cache"]


def test_one_failing_route_does_not_hide_the_others(make_profile, monkeypatch):
    from agent.context_compressor import ContextCompressor

    make_profile("default", PRUNING)
    derive = ContextCompressor._derive_trigger

    @functools.wraps(derive)  # tuneup reads the signature to decide what to pass
    def _fails_on_claude(self, model, *args, **kwargs):
        return _fail() if "claude" in model else derive(self, model, *args, **kwargs)

    monkeypatch.setattr(ContextCompressor, "_derive_trigger", _fails_on_claude)
    [entry] = report.build_report(active="default")["profiles"]
    assert {r["role"]: r["status"] for r in entry["routes"]} == {
        "main": "resolved",
        "fallback": "unresolved",
        "delegation": "resolved",
    }
    assert "sk-live" not in json.dumps(entry)


def test_a_check_that_cannot_run_is_named_and_the_rest_still_report(make_profile, monkeypatch, capsys):
    import agent.context_compressor as cc

    make_profile("default", PRUNING.replace("48000}", "48000, model_thresholds: {'openrouter:kimi': 0.8}}"))
    monkeypatch.setattr(cc, "_model_threshold_key_rank", _fail)
    assert cli.handle(CHECK_TEXT) == cli.EXIT_UNRESOLVED
    out = capsys.readouterr().out
    assert "proactive pruning is on" in out
    assert "dead_rules" in out and "default" in out
    assert "sk-live" not in out


CLEAN = "No findings: this profile's compaction settings look right"


def test_a_skipped_check_is_not_an_all_clear_when_every_route_resolves(make_profile, monkeypatch, capsys):
    import agent.model_metadata

    make_profile(
        "default",
        "model: {default: claude-opus-5-5, provider: anthropic}\n"
        "auxiliary: {compression: {provider: openai-codex, model: gpt-6-sol}}\n",
    )
    monkeypatch.delattr(agent.model_metadata, "MINIMUM_CONTEXT_LENGTH")
    assert cli.handle(CHECK_JSON) == cli.EXIT_UNRESOLVED
    [entry] = json.loads(capsys.readouterr().out)["profiles"]
    assert {r["status"] for r in entry["routes"]} == {"resolved"} and entry["findings"] == []
    text = commands.handle("")
    assert "summariser check did not run" in text and CLEAN not in text
    cli.handle(CHECK_TEXT)
    assert "No findings.\n" not in capsys.readouterr().out


@pytest.mark.parametrize("broken", ["main", "fallback"])
def test_an_unresolved_route_is_named_instead_of_an_all_clear(make_profile, monkeypatch, capsys, broken):
    from agent.context_compressor import ContextCompressor

    make_profile("default", PRUNING.replace("compression: {proactive_prune_tokens: 48000}", ""))
    derive = ContextCompressor._derive_trigger

    @functools.wraps(derive)
    def _fails_on_one(self, model, *args, **kwargs):
        return _fail() if ("claude" in model) == (broken == "fallback") else derive(self, model, *args, **kwargs)

    monkeypatch.setattr(ContextCompressor, "_derive_trigger", _fails_on_one)
    cli.handle(CHECK_TEXT)
    for text in (commands.handle(""), capsys.readouterr().out):
        assert "could not work out the trigger" in text
        assert "No findings from what could be checked" in text
        assert CLEAN not in text and "No findings.\n" not in text
    assert commands.handle("").count("fallback: claude-opus-5-5") == (broken == "fallback")
    [digest] = json.loads(tool.handle({"scope": "all"}))["profiles"]
    assert digest["unresolved_routes"] == (1 if broken == "fallback" else 2)


def test_an_unreadable_profile_is_neither_clean_nor_without_fixes(make_profile):
    make_profile("default", "model: [unclosed\n")
    chat = mock.MagicMock(**{"current_cron_execution.return_value": None})
    for text in (commands.handle(""), commands.handle("fix", ctx=chat, platform="cli")):
        assert "profile default could not be read (invalid YAML" in text
        assert "No findings" not in text and "Nothing to fix" not in text


def test_a_check_skipped_on_every_profile_is_one_note(make_profile, monkeypatch):
    import agent.context_compressor as cc

    rule = PRUNING.replace("48000}", "48000, model_thresholds: {'openrouter:kimi': 0.8}}")
    make_profile("default", rule)
    for n in range(7):
        make_profile(f"p{n}", rule)
    monkeypatch.setattr(cc, "_model_threshold_key_rank", _fail)
    [note] = json.loads(tool.handle({"scope": "all"}))["notes"]
    assert "dead_rules check did not run on 8 profiles: default, p0, p1, p2, p3 and 3 more" in note
    assert commands.handle("").count("did not run") == 1


def test_listing_or_looking_up_a_fix_says_when_a_check_did_not_run(make_profile, monkeypatch):
    import agent.context_compressor as cc

    rule = "model: {default: gpt-6.1-sol, provider: openai-codex}\ncompression: {model_thresholds: {'openrouter:kimi': 0.8}}\n"
    make_profile("default", rule)
    monkeypatch.setattr(cc, "_model_threshold_key_rank", _fail)
    chat = mock.MagicMock(**{"current_cron_execution.return_value": None})
    listed = commands.handle("fix", ctx=chat, platform="cli")
    assert "dead_rules check did not run" in listed and "Nothing to fix" not in listed
    for profile in ("default", None):
        with pytest.raises(fixes.FixRefused, match="dead_rules check did not run"):
            fixes.prepare("abc123", profile=profile, active="default")


def test_an_unknown_subagent_cap_is_not_priced_as_no_cap(make_profile, monkeypatch):
    import tools.delegate_tool

    make_profile("default", PRUNING + "delegation: {compression_threshold_tokens: 32000}\n")
    monkeypatch.setattr(tools.delegate_tool, "_child_compression_cap_tokens", _fail)
    [entry] = report.build_report(active="default")["profiles"]
    assert {r["role"]: r["status"] for r in entry["routes"]} == {
        "main": "resolved",
        "fallback": "resolved",
        "delegation": "unresolved",
    }


def test_a_bad_summariser_window_is_explained_without_its_value(make_profile):
    make_profile(
        "default",
        PRUNING + "auxiliary: {compression: {provider: custom, model: small, context_length: not-a-number}}\n",
    )
    [entry] = report.build_report(active="default")["profiles"]
    [summariser] = [r for r in entry["routes"] if r["role"] == "summariser"]
    assert summariser["status"] == "unresolved"
    assert "context_length" in summariser["note"] and "not-a-number" not in summariser["note"]


def test_a_malformed_subagent_url_does_not_break_the_report(make_profile):
    make_profile("default", PRUNING + 'delegation: {model: small, base_url: "http://[broken"}\n')
    [entry] = report.build_report(active="default")["profiles"]
    assert [r["provider"] for r in entry["routes"] if r["role"] == "delegation"] == ["custom"]


def test_every_surface_says_why_no_profile_could_be_listed(make_profile, profiles_unlisted, capsys):
    make_profile("default", PRUNING)
    reason = "could not list the profiles: RuntimeError"

    assert cli.handle(CHECK_JSON) == cli.EXIT_UNRESOLVED
    printed = json.loads(capsys.readouterr().out)
    assert printed["profiles"] == [] and reason in printed["notes"][0]

    chat = mock.MagicMock(**{"current_cron_execution.return_value": None})
    surfaces = [commands.handle(""), commands.handle("fix", ctx=chat, platform="cli")]
    surfaces += [tool.handle({}), tool.handle({"scope": "all"})]
    surfaces.append(tool.handle({"scope": "profile", "profile": "default"}))
    for args in (CHECK_TEXT, Namespace(tuneup_command="check", only="default", json=False)):
        assert cli.handle(args) == cli.EXIT_UNRESOLVED
        surfaces.append(capsys.readouterr().out)
    assert cli.handle(Namespace(tuneup_command="report", only=None, json=False)) == cli.EXIT_UNRESOLVED
    surfaces.append(capsys.readouterr().out)
    for text in surfaces:
        assert reason in text
        assert "sk-live" not in text and "Traceback" not in text


def test_a_fix_is_refused_with_the_reason(make_profile, profiles_unlisted):
    make_profile("default", PRUNING)
    for profile in ("default", None):
        with pytest.raises(fixes.FixRefused, match="could not list the profiles.*Nothing changed"):
            fixes.prepare("abc123", profile=profile, active="default")


@pytest.mark.parametrize("name", ["is_managed", "read_raw_config", "save_config"])
def test_a_fix_hermes_cannot_write_is_refused_before_the_file_is_touched(make_profile, monkeypatch, name):
    import hermes_cli.config

    home = make_profile("default", PRUNING)
    [finding] = report.build_report(active="default")["profiles"][0]["findings"]
    before = (home / "config.yaml").read_bytes()
    monkeypatch.setattr(hermes_cli.config, name, _fail)
    with pytest.raises(fixes.FixRefused, match="RuntimeError.*Nothing changed") as refused:
        fixes.prepare(finding["code"], profile="default", active="default")
    assert "sk-live" not in str(refused.value)
    monkeypatch.delattr(hermes_cli.config, name)
    with pytest.raises(fixes.FixRefused, match=f"does not provide hermes_cli.config.{name}.*Nothing changed"):
        fixes.prepare(finding["code"], profile="default", active="default")
    assert (home / "config.yaml").read_bytes() == before


def test_a_write_that_fails_after_the_preview_names_the_hermes_error(make_profile, monkeypatch):
    import hermes_cli.config

    make_profile("default", PRUNING)
    [finding] = report.build_report(active="default")["profiles"][0]["findings"]
    plan = fixes.prepare(finding["code"], profile="default", active="default")
    monkeypatch.setattr(hermes_cli.config, "save_config", _fail)
    with pytest.raises(fixes.FixRefused, match="could not write the config: RuntimeError.*backup:"):
        fixes.apply(plan)


def test_a_renamed_route_reservation_is_unresolved_not_ignored(make_profile, monkeypatch):
    module = pytest.importorskip("agent.compaction.output_reservation", reason="this Hermes reserves by provider")
    if not hasattr(module, "route_output_reservation"):
        pytest.skip("this Hermes reserves by provider")
    make_profile("default", PRUNING)
    monkeypatch.delattr(module, "route_output_reservation")
    [entry] = report.build_report(active="default")["profiles"]
    assert entry["routes"][0]["status"] == "unresolved"
    assert "route_output_reservation" in entry["routes"][0]["note"]


def test_nothing_raises_when_hermes_provides_none_of_it(make_profile, monkeypatch, capsys):
    make_profile("default", PRUNING)

    def _nothing(*names):
        raise adapter.Unresolved("Hermes 0 does not provide anything")

    monkeypatch.setattr(adapter, "_require", _nothing)
    adapter.runtime_identity.cache_clear()
    assert cli.handle(CHECK_TEXT) == cli.EXIT_UNRESOLVED
    assert "does not provide anything" in capsys.readouterr().out
    assert "does not provide anything" in commands.handle("")
    assert json.loads(tool.handle({}))["profiles"] == []
