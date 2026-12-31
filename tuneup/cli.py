"""`hermes tuneup check|report|fix|models`: the fleet view, receipts, confirmed fixes and the models
you switch to, for the terminal."""

from __future__ import annotations

import json
from pathlib import Path

from . import confirm, fixes, profiles, render_text, report
from . import hermes_adapter as adapter
from . import models as models_mod

EXIT_CLEAN, EXIT_HIGH, EXIT_UNRESOLVED = 0, 1, 2


USAGE = (
    "Usage: hermes tuneup [check|report] [--only NAME] [--json] | hermes tuneup fix CODE"
    " | hermes tuneup models [add|remove PROVIDER:MODEL | days N]"
)
DESCRIPTION = (
    "When compaction really fires on every profile, and what wastes quota.\n"
    "A bare hermes tuneup runs a check, the same as hermes tuneup check."
)


def setup(parser) -> None:
    # Hermes takes -p/--profile from anywhere on the command line as its own profile switch
    # before tuneup sees it, so no tuneup option may use either name.
    parser.description = DESCRIPTION
    subs = parser.add_subparsers(dest="tuneup_command")
    check = subs.add_parser("check", help="Show when compaction fires on every profile and what to fix (the default)")
    check.add_argument("--only", metavar="NAME", help="Only this profile")
    check.add_argument("--json", action="store_true", help="Machine-readable report")
    rep = subs.add_parser("report", help="Show prediction receipts: predicted against actual compaction")
    rep.add_argument("--only", metavar="NAME", help="Only this profile")
    rep.add_argument("--json", action="store_true", help="Machine-readable receipts")
    fix = subs.add_parser("fix", help="Apply one finding's fix after you confirm it at this terminal")
    fix.add_argument("code", help="The six-character code shown with the finding; it also names the profile")
    models = subs.add_parser(
        "models",
        help="List, declare or forget the models this profile switches to, or set how many days a seen model counts",
    )
    models.add_argument("action", nargs="?", default="list", choices=("list", "add", "remove", "days"))
    models.add_argument("value", nargs="?", metavar="PROVIDER:MODEL|DAYS")
    parser.set_defaults(func=handle)


def exit_code(rep: dict) -> int:
    unresolved = any(p["status"] != "ok" for p in rep["profiles"]) or any(
        r["status"] == "unresolved" for p in rep["profiles"] for r in p.get("routes", [])
    )
    if unresolved or rep["notes"] or not rep["profiles"]:
        return EXIT_UNRESOLVED
    if any(f["severity"] == "high" for p in rep["profiles"] for f in p.get("findings", [])):
        return EXIT_HIGH
    return EXIT_CLEAN


def _unknown_profile(name: str | None) -> bool:
    try:
        known = profiles.profile_names() if name else set()
    except adapter.Unresolved:
        return False  # the report itself says why no profile could be listed
    if name and name not in known:
        listed = ", ".join(sorted(known)) or "none found"
        print(f"tuneup: no profile named {name!r}. Profiles: {listed}")
        return True
    return False


def _check(args) -> int:
    name = getattr(args, "only", None)
    if _unknown_profile(name):
        return EXIT_UNRESOLVED
    rep = report.build_report(only=name, terminal=True)
    print(json.dumps(rep, indent=2) if getattr(args, "json", False) else render_text.render_fleet(rep))
    return exit_code(rep)


def _fix(args) -> int:
    refusal = confirm.cli_refusal()
    if refusal:
        print(refusal)
        return EXIT_UNRESOLVED
    active = profiles.active_profile()
    try:
        plan = fixes.prepare(args.code, profile=None, active=active)
    except fixes.FixRefused as exc:
        print(exc)
        return EXIT_UNRESOLVED
    print(confirm.question(plan))
    if input("Type yes to apply: ").strip().lower() != "yes":
        print("Nothing changed.")
        return EXIT_CLEAN
    try:
        result = fixes.apply(plan)
    except fixes.FixRefused as exc:
        print(exc)
        return EXIT_UNRESOLVED
    print(fixes.describe(result))
    return EXIT_CLEAN if result.read_back_ok else EXIT_HIGH


def _report(args) -> int:
    name = args.only
    if _unknown_profile(name):
        return EXIT_UNRESOLVED
    rep = report.build_report(only=name, checks=[])
    if args.json:
        print(json.dumps({p["name"]: p.get("receipts") for p in rep["profiles"]}, indent=2))
    else:
        print(render_text.render_receipts(rep))
    return EXIT_UNRESOLVED if rep["notes"] else EXIT_CLEAN


def _models(args) -> int:
    from hermes_constants import get_hermes_home

    active = profiles.active_profile()
    words = [args.action] + ([args.value] if args.value is not None else [])
    ok, text = models_mod.command(
        words, prefix=report.hermes_command(active, "tuneup"), profile=active, profile_dir=Path(get_hermes_home())
    )
    print(text)
    return EXIT_CLEAN if ok else EXIT_UNRESOLVED


def handle(args) -> int:
    sub = getattr(args, "tuneup_command", None) or "check"
    if sub == "check":
        return _check(args)
    if sub == "report":
        return _report(args)
    if sub == "fix":
        return _fix(args)
    if sub == "models":
        return _models(args)
    print(USAGE)
    return EXIT_UNRESOLVED
