"""Command-line interface for Windows-LTSC-Repair (scripting and silent use).

    python cli.py list
    python cli.py diagnose [--json] [--no-events]
    python cli.py crashes [--json]
    python cli.py report [--output FILE] [--lang EN|AR]
    python cli.py repair NAME [NAME ...] [--dry-run] [--restore-point] [--yes]

Diagnostics and ``--dry-run`` never change the system. A real repair
requires an elevated console and an explicit ``--yes``.

Exit codes: 0 success, 1 failure (an exception or any warning raised by a
repair), 2 usage error, 3 needs administrator, 4 confirmation (--yes)
missing, 5 unsupported platform.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import argparse
import ctypes
import json
import sys

from repair_core import __version__, diagnostics, platform_info, report, restore_point
from repair_core import strings as strings_mod
from repair_core.registry import REBOOT_RECOMMENDED, REPAIRS
from repair_core.runner import Runner

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_ADMIN, EXIT_CONFIRM, EXIT_PLATFORM = (
    0,
    1,
    2,
    3,
    4,
    5,
)


def _is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except (AttributeError, OSError):
        return False


def _out(text=""):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _print_findings(data, lang):
    findings = data.get("findings") or []
    _out(f"{data.get('system')}  ({data.get('generated')})")
    if not findings:
        _out("No problems detected.")
    for item in findings:
        _out(f"[{item['severity'].upper():6}] {item[lang.lower()]}")
    if data.get("recommended_repairs"):
        _out("Suggested repairs: " + ", ".join(data["recommended_repairs"]))
    for note in data.get("notes") or []:
        _out(f"note: {note}")


def cmd_list(_args):
    for name in REPAIRS:
        _out(name)
    return EXIT_OK


def cmd_diagnose(args):
    data = diagnostics.collect(include_events=not args.no_events)
    if args.json:
        _out(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        _print_findings(data, args.lang)
    return EXIT_OK


def cmd_crashes(args):
    data = diagnostics.analyze_crashes()
    if args.json:
        _out(json.dumps(data, indent=2, ensure_ascii=False))
        return EXIT_OK if data["available"] else EXIT_FAIL
    if not data["available"]:
        _out("Event log not available (run as administrator).")
        return EXIT_FAIL
    for crash in data["crashes"]:
        code = crash["stop_code"] or "-"
        _out(f"{crash['time']}  {code}  {crash['stop_name'] or crash['kind']}")
    if not data["crashes"]:
        _out("No recent crashes recorded.")
    return EXIT_OK


def cmd_report(args):
    data = diagnostics.collect()
    page = report.render_html(data, args.lang)
    path = report.save_report(page, args.output)
    if not path:
        _out("Could not save the report.")
        return EXIT_FAIL
    _out(f"Report saved: {path}")
    return EXIT_OK


def cmd_repair(args):
    info = platform_info.detect()
    if not info.available:
        _out("Repairs only work on Windows.")
        return EXIT_PLATFORM
    if not args.dry_run:
        if not args.yes:
            _out("Refusing to change the system without --yes (or use --dry-run).")
            return EXIT_CONFIRM
        if not _is_admin():
            _out("Administrator privileges are required (run an elevated console).")
            return EXIT_ADMIN

    table = strings_mod.for_lang(args.lang)

    def on_event(key=None, params=(), raw=None, level="info", ts=None):
        text = strings_mod.render(table, key, params) if key else raw
        prefix = {"warn": "[!] ", "cmd": "  > "}.get(level, "")
        _out(prefix + str(text))

    warnings = []

    def counting(key=None, params=(), raw=None, level="info", ts=None):
        if level == "warn":
            warnings.append(key or raw)
        on_event(key, params, raw, level, ts)

    runner = Runner(counting, dry_run=args.dry_run)
    failed = False
    reboot = False
    if args.restore_point and not args.dry_run:
        restore_point.create(runner)  # best effort, once for the whole run
    for name in args.names:
        module, start_key, end_key = REPAIRS[name]
        if args.dry_run:
            runner.note("dry_run_banner")
        runner.note(start_key)
        before = len(warnings)
        try:
            result = module.repair(runner, info)
        except Exception as exc:  # noqa: BLE001 - report and continue with the next repair
            _out(f"[!] {name} failed: {type(exc).__name__}: {exc}")
            failed = True
            continue
        if len(warnings) > before and not args.dry_run:
            # Any warning raised by the repair itself means it was not clean.
            failed = True
        runner.note("dry_run_end" if args.dry_run else end_key)
        flag = result.get("reboot_required") if isinstance(result, dict) else None
        if flag is None:
            flag = name in REBOOT_RECOMMENDED
        reboot = reboot or (bool(flag) and not args.dry_run)
    if reboot:
        runner.note("reboot_required_note")
    return EXIT_FAIL if failed else EXIT_OK


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cli.py", description="Windows-LTSC-Repair command line"
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--lang", choices=["EN", "AR"], default="EN")
    # Also accepted after the subcommand (cli.py report --lang AR).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lang", choices=["EN", "AR"], default=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "list", parents=[common], help="list repair operations"
    ).set_defaults(func=cmd_list)

    diag = sub.add_parser("diagnose", parents=[common], help="read-only health scan")
    diag.add_argument("--json", action="store_true")
    diag.add_argument("--no-events", action="store_true")
    diag.set_defaults(func=cmd_diagnose)

    crashes = sub.add_parser(
        "crashes", parents=[common], help="read-only crash analysis"
    )
    crashes.add_argument("--json", action="store_true")
    crashes.set_defaults(func=cmd_crashes)

    rep = sub.add_parser("report", parents=[common], help="write an HTML health report")
    rep.add_argument("--output", help="target file (default: Desktop)")
    rep.set_defaults(func=cmd_report)

    fix = sub.add_parser("repair", parents=[common], help="run repair operations")
    fix.add_argument("names", nargs="+", choices=list(REPAIRS), metavar="NAME")
    fix.add_argument("--dry-run", action="store_true", help="preview only")
    fix.add_argument("--restore-point", action="store_true")
    fix.add_argument("--yes", action="store_true", help="confirm real changes")
    fix.set_defaults(func=cmd_repair)
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # redirected output may be cp1252
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
