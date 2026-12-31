"""The only module in hermes-tuneup that imports undocumented Hermes internals.

Everything tuneup reports about a compaction trigger comes from Hermes' own
code: the compression-config parser, the ContextCompressor preview and the
model window lookup. Reads never touch a real profile: each one runs inside a
private temporary Hermes home that holds copies of the files Hermes needs, so
any backup or cache file Hermes writes lands there and is deleted.

If a name tuneup relies on is missing or takes different arguments, the functions
here that use it raise Unresolved naming it and the Hermes version. The others keep
working, so callers report one route or check as unresolved instead of guessing.
"""

from __future__ import annotations

import copy
import functools
import inspect
import pkgutil
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from .config_access import section as _section


def _called(positional: int, *keywords: str) -> tuple[int, tuple[str, ...]]:
    return positional, keywords


# Every Hermes name tuneup cannot do without, with how tuneup calls it (methods count self). An empty
# list is a plain value; two entries are two Hermes versions, and either will do.
_ENTRY_POINTS: dict[str, list[tuple[int, tuple[str, ...]]]] = {
    "agent.agent_init:_parse_compression_config": [_called(2)],
    "agent.agent_init:_compressor_max_tokens": [_called(1)],
    "agent.context_compressor:ContextCompressor": [
        _called(
            0,
            "model",
            "threshold_percent",
            "provider",
            "max_tokens",
            "model_thresholds",
            "threshold_tokens_cap",
            "quiet_mode",
            "custom_providers",
        )
    ],
    "agent.context_compressor:ContextCompressor._derive_trigger": [_called(4), _called(4, "reserve")],
    "agent.context_compressor:ContextCompressor._effective_threshold_cap": [_called(2)],
    "agent.context_compressor:ContextCompressor._compute_threshold_tokens": [_called(3)],
    "agent.context_compressor:_model_threshold_key_rank": [_called(3)],
    "agent.model_metadata:get_model_context_length": [
        _called(1, "base_url", "api_key", "config_context_length", "provider", "custom_providers")
    ],
    "agent.model_metadata:DEFAULT_FALLBACK_CONTEXT": [],
    "agent.model_metadata:DEFAULT_CONTEXT_LENGTHS": [],
    "agent.model_metadata:MINIMUM_CONTEXT_LENGTH": [],
    "agent.model_metadata:_longest_key_match": [_called(2)],
    "hermes_cli.auth:PROVIDER_REGISTRY": [],
    "hermes_cli.config:DEFAULT_CONFIG": [],
    "hermes_cli.config:is_managed": [_called(0)],
    "hermes_cli.config:read_raw_config": [_called(0)],
    "hermes_cli.config:save_config": [_called(1)],
    "hermes_cli.config_effective:load_user_config_effective": [_called(1, "fail_closed")],
    "hermes_cli.model_normalize:normalize_model_for_provider": [_called(2)],
    "hermes_cli.model_normalize:_AGGREGATOR_PROVIDERS": [],
    "hermes_cli.models:normalize_provider": [_called(1)],
    "hermes_cli.profiles:get_active_profile_name": [_called(0)],
    "hermes_cli.profiles:list_profile_names": [_called(0)],
    "hermes_cli.profiles:get_profile_dir": [_called(1)],
    "hermes_cli.providers:resolve_custom_provider": [_called(2)],
    "hermes_cli.providers:resolve_user_provider": [_called(2)],
    "hermes_constants:parse_reasoning_effort": [_called(1)],
    "providers:get_provider_profile": [_called(1)],
    "tools.delegate_tool:_child_compression_cap_tokens": [_called(1)],
}

# Needed as well where Hermes decides the output reservation from the route.
_ROUTE_RESERVATION = "agent.compaction.output_reservation:route_output_reservation"
_ROUTE_RESERVATION_ENTRY_POINTS = {
    "agent.model_metadata_http:offline": [_called(1)],
    "agent.models_dev:cached_catalog_only": [_called(0)],
    "hermes_cli.runtime_provider:_api_key_provider_api_mode": [_called(5, "opencode_by_model")],
}

# The only files a window lookup reads from a profile's home. Copied one by one and
# size-capped: a profile's cache/ directory can hold many gigabytes of unrelated data.
_CACHE_FILES = (
    "context_length_cache.yaml",
    "cache/local_endpoint_probes.json",
    "cache/openrouter_model_metadata.json",
    "cache/endpoint_model_metadata.json",
)
_MAX_COPY_BYTES = 8 * 1024 * 1024


class Unresolved(Exception):
    """Hermes could not answer this question faithfully; report it, never guess."""


@dataclass(frozen=True)
class Window:
    tokens: int
    source: str  # "config", "custom provider", "hermes" or "fallback"
    assumed: bool


@dataclass(frozen=True)
class TriggerPreview:
    tokens: int
    ratio_tokens: int
    base_percent: float
    effective_percent: float
    cap: int | None
    output_reservation: int | None
    matched_rule: str | None
    floor_applied: bool


def hermes_version() -> str:
    try:
        from hermes_cli import __version__

        return str(__version__)
    except Exception:
        return "unknown"


def _lookup(name: str) -> Any:
    """The object behind "module:attribute.path", or None when this Hermes does not have it."""
    try:
        return pkgutil.resolve_name(name)
    except Exception:
        return None


def _accepts(target: Any, calls: list[tuple[int, tuple[str, ...]]]) -> bool:
    for positional, keywords in calls:
        try:
            inspect.signature(target).bind(*[None] * positional, **dict.fromkeys(keywords))
        except (TypeError, ValueError):
            continue
        return True
    return not calls


def drift(*names: str) -> list[str]:
    """The names, out of these or all tuneup needs, that this Hermes lacks or takes other arguments for."""
    known = dict(_ENTRY_POINTS)
    if _lookup(_ROUTE_RESERVATION) is not None:
        known.update(_ROUTE_RESERVATION_ENTRY_POINTS)
    changed = []
    for name in names or known:
        target = _lookup(name)
        if target is None:
            changed.append(name.replace(":", "."))
        elif not _accepts(target, known[name]):
            changed.append(f"{name.replace(':', '.')} (different arguments)")
    return changed


def _require(*names: str) -> None:
    changed = drift(*names)
    if changed:
        raise Unresolved(f"Hermes {hermes_version()} does not provide {', '.join(changed)}")


def _asks_hermes(purpose: str, *names: str) -> Callable:
    """Make one adapter function fail alone: it needs only `names`, and any error becomes Unresolved.

    A Hermes error message can quote a config value, so only the error's type is reported.
    """

    def _wrap(function: Callable) -> Callable:
        @functools.wraps(function)
        def _asked(*args: Any, **kwargs: Any) -> Any:
            _require(*names)
            try:
                return function(*args, **kwargs)
            except Unresolved:
                raise
            except Exception as exc:
                raise Unresolved(f"Hermes {hermes_version()} could not {purpose}: {type(exc).__name__}") from None

        return _asked

    return _wrap


@contextmanager
def isolated_home(source_dir: Path | None = None) -> Iterator[Path]:
    """A throwaway Hermes home holding copies of a profile's config and caches."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    temp = Path(tempfile.mkdtemp(prefix="tuneup-home-"))
    try:
        if source_dir is not None:
            config = source_dir / "config.yaml"
            if config.is_file():
                shutil.copy2(config, temp / "config.yaml")
            for name in _CACHE_FILES:
                source = source_dir / name
                if source.is_file() and not source.is_symlink() and source.stat().st_size <= _MAX_COPY_BYTES:
                    (temp / name).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, temp / name)
        token = set_hermes_home_override(temp)
        try:
            yield temp
        finally:
            reset_hermes_home_override(token)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def _deep_merge(base: dict, overlay: dict) -> dict:
    merged = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


@_asks_hermes("read the config", "hermes_cli.config_effective:load_user_config_effective")
def load_raw_user_config(profile_dir: Path) -> dict:
    """The profile's user layer as Hermes reads it (env expanded, managed overlay), no defaults."""
    from hermes_cli.config_effective import load_user_config_effective

    with isolated_home(profile_dir) as home:
        try:
            return load_user_config_effective(home / "config.yaml", fail_closed=True)
        except Exception as exc:  # Hermes raises its YAML parser's error type
            raise Unresolved(f"invalid YAML in config.yaml: {type(exc).__name__}") from None


@_asks_hermes("read the config", "hermes_cli.config:DEFAULT_CONFIG")
def load_profile_config(profile_dir: Path, raw: dict | None = None) -> dict:
    """The profile's effective config merged over Hermes' defaults, read without side effects.

    Pass the already-loaded user layer as `raw` to avoid reading the profile twice.
    """
    from hermes_cli.config import DEFAULT_CONFIG

    return _deep_merge(DEFAULT_CONFIG, load_raw_user_config(profile_dir) if raw is None else raw)


@_asks_hermes(
    "list the profiles", "hermes_cli.profiles:list_profile_names", "hermes_cli.profiles:get_profile_dir"
)
def discover_profiles() -> list[tuple[str, Path]]:
    from hermes_cli.profiles import get_profile_dir, list_profile_names

    return [(name, Path(get_profile_dir(name))) for name in list_profile_names()]


def active_profile_name() -> str:
    try:
        from hermes_cli.profiles import get_active_profile_name

        return str(get_active_profile_name() or "default")
    except Exception:
        return "default"


@functools.lru_cache(maxsize=256)
@_asks_hermes(
    "name the route",
    "hermes_cli.model_normalize:_AGGREGATOR_PROVIDERS",
    "hermes_cli.model_normalize:normalize_model_for_provider",
    "hermes_cli.models:normalize_provider",
)
def runtime_identity(model: str, provider: str) -> tuple[str, str]:
    """The (model, provider) a running agent uses for a route, as Hermes normalises them at start-up.

    Hermes canonicalises the provider (an alias such as "claude" becomes "anthropic") and, except on
    an aggregator, rewrites the model id for it (Anthropic dots become hyphens). An empty or "auto"
    provider is left alone: Hermes resolves those from credentials, never from the name.

    Cached: the answer depends only on the two names (it is worked out in an empty home), and each
    fresh home makes Hermes rebuild its provider registry, which a report polled every minute
    would otherwise pay for every route.
    """
    from hermes_cli.model_normalize import _AGGREGATOR_PROVIDERS, normalize_model_for_provider
    from hermes_cli.models import normalize_provider

    model = (model or "").strip()
    raw = (provider or "").strip().lower()
    if raw in ("", "auto"):
        return model, raw
    with isolated_home():
        canonical = normalize_provider(raw)
        if not model or canonical in _AGGREGATOR_PROVIDERS:
            return model, canonical
        return normalize_model_for_provider(model, canonical), canonical


@_asks_hermes("rank a model_thresholds rule", "agent.context_compressor:_model_threshold_key_rank")
def rule_rank(key: str, model: str, provider: str) -> tuple[int, int] | None:
    """Hermes' own ranking of one model_thresholds key for a route; None when it does not apply."""
    from agent.context_compressor import _model_threshold_key_rank

    return _model_threshold_key_rank(str(key), model or "", (provider or "").strip().lower())


def _bedrock_window(model: str) -> Window | None:
    """A Bedrock model's window from Hermes' offline table, or None when that table is unavailable.

    Hermes' full lookup finds a Bedrock window by sending oversized prompts with the machine's AWS
    credentials. A read-only report must never do that, so Bedrock routes stop at the table Hermes
    itself falls back to, and an unknown model is reported as assumed.
    """
    try:
        from agent.bedrock_adapter import BEDROCK_DEFAULT_CONTEXT_LENGTH, bedrock_static_context_length
    except Exception:  # Hermes skips Bedrock entirely when its adapter cannot be imported
        return None
    try:
        known = bedrock_static_context_length(model)
    except Exception:
        known = None
    if isinstance(known, int) and known > 0:
        return Window(tokens=known, source="hermes", assumed=False)
    return Window(tokens=int(BEDROCK_DEFAULT_CONTEXT_LENGTH), source="fallback", assumed=True)


def _moa_aggregator(config: dict, preset: str) -> tuple[str, str] | None:
    """(model, provider) of the aggregator behind a Mixture of Agents preset, or None if it has none.

    Hermes' full lookup resolves the aggregator's base URL and API key and probes with them. tuneup
    reads the preset from config alone, so the aggregator is priced like any other route, without a key.
    """
    try:
        from hermes_cli.moa_config import resolve_moa_preset

        aggregator = resolve_moa_preset(config.get("moa") or {}, preset).get("aggregator") or {}
    except Exception:
        return None
    provider = str(aggregator.get("provider") or "").strip()
    model = str(aggregator.get("model") or "").strip()
    if not model or not provider or provider.lower() == "moa":
        return None
    return model, provider


@_asks_hermes(
    "work out the context window",
    "agent.model_metadata:DEFAULT_CONTEXT_LENGTHS",
    "agent.model_metadata:DEFAULT_FALLBACK_CONTEXT",
    "agent.model_metadata:_longest_key_match",
    "agent.model_metadata:get_model_context_length",
)
def resolve_window(config: dict, model: str, provider: str, *, main_route: bool = True) -> Window:
    """The route's context window. No base URL or key is ever passed, so no request carries credentials.

    Most routes are resolved from what Hermes ships. For OpenRouter and Nous routes, and for a route
    with no provider, Hermes' lookup may fetch OpenRouter's public model list; for Novita, Novita's.
    Bedrock and Mixture of Agents routes never reach that lookup: Hermes would probe AWS, or resolve
    the aggregator's key, to answer them.
    """
    from agent.model_metadata import (
        DEFAULT_CONTEXT_LENGTHS,
        DEFAULT_FALLBACK_CONTEXT,
        _longest_key_match,
        get_model_context_length,
    )

    model_cfg = _section(config, "model")
    custom_providers = config.get("custom_providers") if isinstance(config.get("custom_providers"), list) else None
    pin, source = None, "hermes"
    if main_route and model_cfg.get("context_length"):
        try:
            pin, source = int(model_cfg["context_length"]), "config"
        except (TypeError, ValueError):
            pin = None
    if pin is None and custom_providers:
        try:
            from hermes_cli.config import get_custom_provider_context_length

            found = get_custom_provider_context_length(
                model=model, base_url=str(model_cfg.get("base_url") or ""), custom_providers=custom_providers
            )
            if found:
                pin, source = int(found), "custom provider"
        except Exception:
            pin = None
    if pin is None and (provider or "") == "bedrock":
        bedrock = _bedrock_window(model)
        if bedrock is not None:
            return bedrock
    if pin is None and (provider or "").strip().lower() == "moa":
        aggregator = _moa_aggregator(config, model)
        if aggregator is None:
            return Window(tokens=int(DEFAULT_FALLBACK_CONTEXT), source="fallback", assumed=True)
        return resolve_window(config, *runtime_identity(*aggregator), main_route=False)
    with isolated_home():
        tokens = int(
            get_model_context_length(
                model,
                base_url="",
                api_key="",
                config_context_length=pin,
                provider=provider or "",
                custom_providers=custom_providers,
            )
        )
    if pin is None and tokens == DEFAULT_FALLBACK_CONTEXT and _longest_key_match(DEFAULT_CONTEXT_LENGTHS, model.lower()) is None:
        return Window(tokens=tokens, source="fallback", assumed=True)
    return Window(tokens=tokens, source=source, assumed=False)


@_asks_hermes("read the compression settings", "agent.agent_init:_parse_compression_config")
def compression_settings(config: dict, model: str, provider: str) -> SimpleNamespace:
    """Hermes' own parse of the compression section for one route."""
    from agent.agent_init import _parse_compression_config

    agent = SimpleNamespace(model=model, provider=provider or "", api_mode="", base_url="", max_tokens=None)
    return _parse_compression_config(agent, config)


def _custom_endpoint(config: dict, provider: str) -> tuple[str, str]:
    """(base URL, API mode) of a provider the user defines in config.yaml, or empty strings."""
    from hermes_cli.providers import resolve_custom_provider, resolve_user_provider

    providers = _section(config, "providers")
    found = resolve_user_provider(provider.removeprefix("custom:"), providers)
    if found is not None:
        entry = providers.get(found.id)
    else:
        entries = [e for e in config.get("custom_providers") or [] if isinstance(e, dict)]
        found = resolve_custom_provider(provider, entries)
        if found is None:
            return "", ""
        # By name through Hermes again, because two entries can share a URL and differ in API mode.
        entry = next((e for e in entries if resolve_custom_provider(provider, [e]) is not None), {})
    return found.base_url, str(entry.get("api_mode") or entry.get("transport") or "")


def _endpoint(config: dict, provider: str, pinned: dict | None) -> tuple[str, str]:
    """(base URL, configured API mode) of a route.

    In Hermes' order: the route's own pin, the entry of a provider the user defines (model.base_url and
    model.api_mode do not apply to it), the main model's when the provider is the same, the provider's default.
    """
    main = _section(config, "model")
    pinned = pinned or {}
    if not pinned.get("base_url"):
        base_url, api_mode = _custom_endpoint(config, provider) if provider != "custom" else ("", "")
        if base_url:
            return base_url, str(pinned.get("api_mode") or api_mode)
        if runtime_identity("", str(main.get("provider") or ""))[1] == provider:
            pinned = {**main, **{k: v for k, v in pinned.items() if v}}
    base_url, api_mode = (str(pinned.get(k) or "").strip() for k in ("base_url", "api_mode"))
    if not base_url:
        from hermes_cli.auth import PROVIDER_REGISTRY
        from providers import get_provider_profile

        base_url = getattr(get_provider_profile(provider), "base_url", "") or getattr(
            PROVIDER_REGISTRY.get(provider), "inference_base_url", ""
        )
    return base_url or "", api_mode


def _output_reservation(config: dict, model: str, provider: str, pinned: dict | None = None) -> int | None:
    """The output tokens Hermes keeps free on this route, which lowers the trigger.

    Newer Hermes versions decide it from how the route connects, for example from the Messages API's
    output ceiling on a Claude route, so the stand-in agent must name a base URL and an API mode. Both
    come from config and from what Hermes ships: no key is read and no catalogue is downloaded.
    """
    from agent.agent_init import _compressor_max_tokens

    model, provider = runtime_identity(model, provider)
    decided_by_wire = _lookup(_ROUTE_RESERVATION) is not None
    if not decided_by_wire and _compressor_max_tokens.__module__ != "agent.agent_init":
        # Only the older rule, which looks at the provider alone, lives in agent_init itself.
        raise Unresolved(f"Hermes {hermes_version()} does not provide {_ROUTE_RESERVATION.replace(':', '.')}")
    if decided_by_wire and provider == "moa":
        # Hermes would resolve the aggregator's API key here, so ask for the aggregator's route instead.
        aggregator = _moa_aggregator(config, model)
        return _output_reservation(config, *aggregator) if aggregator else None
    base_url, api_mode = _endpoint(config, provider, pinned)
    agent = SimpleNamespace(
        model=model,
        provider=provider,
        api_mode=api_mode,
        base_url=base_url,
        max_tokens=None,
        request_overrides={},
        _max_tokens_param=lambda value: {"max_tokens": value},
    )
    if not decided_by_wire:
        return _compressor_max_tokens(agent)
    _require(*_ROUTE_RESERVATION_ENTRY_POINTS)
    from agent.model_metadata_http import offline
    from agent.models_dev import cached_catalog_only
    from hermes_cli.runtime_provider import _api_key_provider_api_mode

    # offline() also makes Hermes read model_overrides from this config, not from the active profile's.
    with offline(config), cached_catalog_only():
        agent.api_mode = _api_key_provider_api_mode(
            provider, {"provider": provider, "api_mode": api_mode}, "", base_url, model, opencode_by_model=True
        )
        return _compressor_max_tokens(agent)


@_asks_hermes(
    "work out the trigger",
    "agent.agent_init:_compressor_max_tokens",
    "agent.context_compressor:ContextCompressor",
    "agent.context_compressor:ContextCompressor._derive_trigger",
    "agent.context_compressor:ContextCompressor._effective_threshold_cap",
    "agent.context_compressor:ContextCompressor._compute_threshold_tokens",
    "hermes_cli.auth:PROVIDER_REGISTRY",
    "hermes_cli.providers:resolve_custom_provider",
    "hermes_cli.providers:resolve_user_provider",
    "providers:get_provider_profile",
)
def preview_trigger(
    config: dict, model: str, provider: str, window: int, endpoint: dict | None = None
) -> TriggerPreview:
    """The compaction trigger Hermes would install for this route and window.

    `endpoint` holds the base_url and api_mode a fallback or subagent route sets for itself.
    """
    from agent.context_compressor import ContextCompressor

    provider = provider or ""
    cs = compression_settings(config, model, provider)
    reservation = _output_reservation(config, model, provider, endpoint)
    compressor = ContextCompressor(
        model=model,
        threshold_percent=cs.threshold,
        provider=provider,
        max_tokens=reservation,
        model_thresholds=cs.model_thresholds,
        threshold_tokens_cap=cs.threshold_tokens,
        quiet_mode=True,
        custom_providers=config.get("custom_providers") if isinstance(config.get("custom_providers"), list) else None,
    )
    # Hermes passes the reservation to this method since 29 December 2026; before that the method read it
    # from the compressor. Both ways it is the value the compressor was built with.
    takes_reserve = "reserve" in inspect.signature(compressor._derive_trigger).parameters
    reserve = {"reserve": compressor.max_tokens} if takes_reserve else {}
    base, effective, tokens = compressor._derive_trigger(model, window, provider, **reserve)
    ratio = compressor._compute_threshold_tokens(window, effective, compressor.max_tokens)
    ranked = [(rule_rank(k, model, provider), k) for k in cs.model_thresholds]
    best = max(((r, k) for r, k in ranked if r is not None), default=None)
    return TriggerPreview(
        tokens=int(tokens),
        ratio_tokens=int(ratio),
        base_percent=float(base),
        effective_percent=float(effective),
        cap=compressor._effective_threshold_cap(window),
        output_reservation=compressor.max_tokens,
        matched_rule=best[1] if best else None,
        floor_applied=float(effective) > float(base),
    )


@_asks_hermes("read the subagent cap", "tools.delegate_tool:_child_compression_cap_tokens")
def delegation_cap(raw: Any) -> int | None:
    """Hermes' validation of delegation.compression_threshold_tokens (an int >= 16000, else no cap)."""
    from tools.delegate_tool import _child_compression_cap_tokens

    return _child_compression_cap_tokens(raw)


def subagent_provider(delegation: dict, main_provider: str) -> str:
    """The provider Hermes runs a subagent on: a delegation.base_url makes the subagent leave the parent's.

    Mirrors Hermes' delegation resolver, which cannot be asked because it also resolves the API key.
    Whether a key is set changes the answer; the key itself is not looked at.
    """
    provider = str(delegation.get("provider") or "").strip()
    base_url = str(delegation.get("base_url") or "").strip()
    if not base_url or provider.lower() in ("bedrock", "vertex", "google", "google-genai"):
        return provider or main_provider
    if provider.lower() not in ("", "auto", "custom") and not delegation.get("api_key"):
        # Newer Hermes keeps a named provider, with its own key, on the URL.
        if _accepts(_lookup("agent.subagents.config:_runtime_provider_credentials"), [_called(3)]):
            return provider
    try:
        host = urlsplit(base_url).hostname
    except ValueError:  # malformed, so neither of the hosts below
        host = None
    if host == "api.anthropic.com":
        return "anthropic"
    if host == "chatgpt.com" and "/backend-api/codex" in base_url.lower():
        return "openai-codex"
    return "custom"


@_asks_hermes("read the reasoning effort", "hermes_constants:parse_reasoning_effort")
def parse_reasoning_effort(raw: Any) -> dict | None:
    """Hermes' reading of a reasoning effort: None if unset or unknown, {"enabled": False} if disabled."""
    from hermes_constants import parse_reasoning_effort as _parse

    return _parse(raw)


@_asks_hermes("name its smallest window", "agent.model_metadata:MINIMUM_CONTEXT_LENGTH")
def minimum_context_length() -> int:
    """The smallest window Hermes accepts for a summariser."""
    from agent.model_metadata import MINIMUM_CONTEXT_LENGTH

    return int(MINIMUM_CONTEXT_LENGTH)


@contextmanager
def profile_home(profile_dir: Path) -> Iterator[Path]:
    """Point Hermes' config writer at a real profile home, for a confirmed fix only."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(profile_dir)
    try:
        yield profile_dir
    finally:
        reset_hermes_home_override(token)


@_asks_hermes("say whether the config is managed", "hermes_cli.config:is_managed")
def is_managed() -> bool:
    """True when an administrator manages this config and Hermes refuses user writes."""
    from hermes_cli.config import is_managed as _is_managed

    return bool(_is_managed())


@_asks_hermes("write the config", "hermes_cli.config:read_raw_config", "hermes_cli.config:save_config")
def write_value(key_path: list, value: Any) -> None:
    """Set one key on a fresh read of the current home's config.yaml and save it through Hermes.

    Must run inside isolated_home() or profile_home(); the whole raw dict is round-tripped so
    dotted and colon-bearing keys such as "openai-codex:gpt-5.6" stay intact.
    """
    from hermes_cli.config import read_raw_config, save_config

    config = read_raw_config()
    node = config
    for key in key_path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[key_path[-1]] = copy.deepcopy(value)
    save_config(config)
