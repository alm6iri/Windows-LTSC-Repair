"""
MCP Server for Windows-LTSC-Repair.

Exposes the headless repair_core engine as callable MCP tools so that
AI agents (Claude, Cline, Cursor, ...) can programmatically repair a
Windows machine over the Model Context Protocol.

Design invariants:
* Imports ONLY repair_core - never FixTool.py or customtkinter. The GUI
  and the AI agent share the same engine but are strictly decoupled.
* Every tool returns a structured JSON payload (status / events / target)
  instead of human-oriented free text, so a model can branch on results.
* Only ONE repair runs at a time (a process-wide lock); concurrent calls
  are rejected with status "busy" rather than corrupting system state.
* Non-admin execution is detected and reported as status "blocked",
  never silently attempted.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import ctypes
import json
import threading
import time
from typing import Any

from repair_core import __version__ as CORE_VERSION
from repair_core import (
    diagnostics,
    disk_repair,
    network_repair,
    platform_info,
    restore_point,
    smb_repair,
    spooler_repair,
    system_repair,
    time_repair,
    update_repair,
)
from repair_core import strings as strings_mod
from repair_core.eventlog import EventLog
from repair_core.platform_info import system_exe
from repair_core.runner import Runner

try:  # The MCP SDK is a runtime dependency, not required for schema dumping.
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - exercised only in --dump-schemas
    FastMCP = None

EN_STRINGS = strings_mod.STRINGS["EN"]

# ---------------------------------------------------------------------------
# Tool registry - single source of truth for MCP tools, CLI schemas and docs.
# (repairs is a list; strings.STRINGS is a dict -> use list for order.)
# ---------------------------------------------------------------------------

REPAIR_MODULES = [
    ("network_repair", network_repair, "net_start", "net_end"),
    ("update_repair", update_repair, "upd_start", "upd_end"),
    ("time_repair", time_repair, "time_start", "time_end"),
    ("system_repair", system_repair, "sys_start", "sys_end"),
    ("disk_repair", disk_repair, "disk_start", "disk_end"),
    ("spooler_repair", spooler_repair, "spool_start", "spool_end"),
    ("smb_repair", smb_repair, "smb_start", "smb_end"),
]

TOOL_DESCRIPTIONS = {
    "detect_platform": (
        "Read-only system inspection. Returns Windows edition/build, "
        "elevation (UAC) status and architecture. Run this first."
    ),
    "run_network_repair": (
        "Deep network stack repair: resets Winsock/TCP-IP, rebuilds the "
        "network core services and refreshes adapters. Full effect needs "
        "a reboot. Considered medium-risk (drops connectivity briefly)."
    ),
    "run_update_repair": (
        "Windows Update maintenance: archives corrupted "
        "SoftwareDistribution/catroot2 stores, rebuilds update services, "
        "rescans for updates. Considered medium-risk."
    ),
    "run_time_repair": (
        "Re-registers the Windows Time service, resyncs against the "
        "configured NTP server and fixes clock skew. Low-risk."
    ),
    "run_system_repair": (
        "Deep system file repair: SFC scan followed by DISM "
        "RestoreHealth. Long-running (can exceed 15 minutes). Low-risk "
        "but CPU intensive."
    ),
    "run_disk_repair": (
        "Filesystem health check via CHKDSK. Schedules a scan that may "
        "require a reboot if the volume is locked. Low-risk."
    ),
    "run_spooler_repair": (
        "Print Spooler repair: stops the spooler, clears stuck print job "
        "files and restarts it. Low-risk; pending print jobs are discarded."
    ),
    "run_smb_repair": (
        "File sharing repair: restores the stock start mode of the "
        "Workstation/Server/NetBIOS helper services and purges name caches. "
        "Does not touch firewall rules. Low-risk."
    ),
    "diagnose_system": (
        "Read-only health snapshot: key services, disk space, pending "
        "restart, recent critical/error events, crashes and prioritized "
        "findings with recommended repair tools. Never changes the system; "
        "run this BEFORE proposing any repair."
    ),
    "analyze_crashes": (
        "Read-only blue-screen and unexpected-shutdown analysis: stop codes "
        "with likely causes and the list of crash dump files."
    ),
    "reboot_system": (
        "Reboot the machine to apply pending repairs (network stack, "
        "CHKDSK scan). Ask the user for confirmation before calling."
    ),
}

# Dangerous tools require explicit user confirmation by the calling agent.
DESTRUCTIVE_TOOLS = {"reboot_system"}

_LOCK = threading.Lock()

mcp = FastMCP("windows-ltsc-repair") if FastMCP else None  # pragma: no cover


# ---------------------------------------------------------------------------
# Structured response helpers
# ---------------------------------------------------------------------------


def _translate(key: str | None, params: tuple) -> str | None:
    """Render a translatable event key in English (the AI lingua franca).
    Returns None for raw-only entries."""
    if not key:
        return None
    try:
        return EN_STRINGS[key].format(*params)
    except Exception:  # noqa: BLE001 - malformed translation data degrades to None
        return None


def _event_to_json(entry: dict[str, Any]) -> dict[str, Any]:
    out = {
        "ts": entry.get("ts"),
        "level": entry.get("level", "info"),
        "message": _translate(entry.get("key"), entry.get("params", ())),
    }
    raw = entry.get("raw")
    if raw is not None:
        out["raw"] = raw
    if out["message"] is None and raw is None:
        out["message"] = "(untranslated event: {})".format(entry.get("key"))
    return out


def _on_event(eventlog: EventLog) -> None:
    """Runner callback - appends events into the shared log store."""

    def handler(key=None, params=(), raw=None, level="info", ts=None):
        eventlog.add(key=key, params=params, raw=raw, level=level, ts=ts)

    return handler


def _build_response(
    tool: str,
    eventlog: EventLog,
    started: float,
    status: str,
    extra: dict | None = None,
) -> dict[str, Any]:
    payload = {
        "tool": tool,
        "status": status,
        "engine_version": CORE_VERSION,
        "duration_seconds": round(time.time() - started, 1),
        "events": [_event_to_json(e) for e in eventlog.entries],
        "target_system": None,
    }
    if extra:
        payload.update(extra)
    return payload


def _is_admin() -> bool:
    """Read elevation independently of the WindowsInfo SKU snapshot."""
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except (AttributeError, OSError):
        return False


# Fallback when a repair module does not report `reboot_required` itself.
_REBOOT_RECOMMENDED_TOOLS = {
    "run_network_repair",
    "run_disk_repair",
    "run_update_repair",
}


def _run_repair_tool(
    tool: str,
    module,
    start_key: str,
    end_key: str,
    dry_run: bool = False,
    create_restore_point: bool = False,
) -> dict[str, Any]:
    """Shared executor for all repair tools.

    ``dry_run`` previews the plan without changing the system (no
    elevation needed); ``create_restore_point`` takes a best-effort System
    Restore point first (ignored in a dry run)."""
    if not _LOCK.acquire(blocking=False):
        return {
            "tool": tool,
            "status": "busy",
            "engine_version": CORE_VERSION,
            "error": "Another repair is already running in this server "
            "instance. Wait for it to finish before starting a new one.",
        }

    started = time.time()
    eventlog = EventLog()
    try:
        info = platform_info.detect()
        if not info.available:
            return _build_response(
                tool,
                eventlog,
                started,
                "blocked",
                {
                    "error": "This tool only works on Windows hosts.",
                },
            )
        if not dry_run and not _is_admin():
            return _build_response(
                tool,
                eventlog,
                started,
                "blocked",
                {
                    "error": "Administrator privileges are required. Relaunch "
                    "the MCP server elevated (UAC) and retry.",
                    "target_system": info.summary(),
                },
            )

        runner = Runner(_on_event(eventlog), dry_run=dry_run)
        if dry_run:
            runner.note("dry_run_banner")
        runner.note(start_key, level="info")
        if create_restore_point and not dry_run:
            restore_point.create(runner)
        result = module.repair(runner, info)
        runner.note("dry_run_end" if dry_run else end_key, level="info")
        flag = result.get("reboot_required") if isinstance(result, dict) else None
        if flag is None:
            flag = tool in _REBOOT_RECOMMENDED_TOOLS
        warned = any(e.get("level") == "warn" for e in eventlog.entries)
        return _build_response(
            tool,
            eventlog,
            started,
            "completed_with_warnings" if warned and not dry_run else "success",
            {
                "target_system": info.summary(),
                "dry_run": dry_run,
                "reboot_recommended": bool(flag) and not dry_run,
            },
        )
    except Exception as exc:  # noqa: BLE001 - structured failure for the agent
        return _build_response(
            tool,
            eventlog,
            started,
            "failed",
            {
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
    finally:
        _LOCK.release()


def _detect_platform() -> dict[str, Any]:
    started = time.time()
    eventlog = EventLog()
    try:
        info = platform_info.detect()
        runner = Runner(_on_event(eventlog))
        runner.note("sys_lbl", params=(info.summary(),), level="info")
        return _build_response(
            "detect_platform",
            eventlog,
            started,
            "success",
            {
                "target_system": info.summary(),
                "details": {
                    **vars(info),
                    "is_windows": info.available,
                    "is_admin": _is_admin(),
                    "label": info.summary(),
                    "release": info.release,
                    "build_full": info.build_full,
                },
            },
        )
    except Exception as exc:  # noqa: BLE001
        return _build_response(
            "detect_platform",
            eventlog,
            started,
            "failed",
            {
                "error": f"{type(exc).__name__}: {exc}",
            },
        )


def _read_only_tool(tool: str, produce) -> dict[str, Any]:
    """Shared wrapper for read-only diagnostics: structured success/failure,
    never raises, never mutates."""
    started = time.time()
    try:
        info = platform_info.detect()
        if not info.available:
            return {
                "tool": tool,
                "status": "blocked",
                "engine_version": CORE_VERSION,
                "error": "This tool only works on Windows hosts.",
            }
        result = produce(info)
        response = {
            "tool": tool,
            "status": "success",
            "engine_version": CORE_VERSION,
            "duration_seconds": round(time.time() - started, 1),
            "target_system": info.summary(),
            "is_admin": _is_admin(),
            "result": result,
        }
        if isinstance(result, dict) and result.get("available") is False:
            response["status"] = "failed"
            response["error"] = "Event log unavailable (administrator rights needed?)."
        return response
    except Exception as exc:  # noqa: BLE001 - structured failure for the agent
        return {
            "tool": tool,
            "status": "failed",
            "engine_version": CORE_VERSION,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _with_tool_names(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Add the MCP tool name for every suggested repair id."""
    snapshot["recommended_tools"] = [
        f"run_{name}_repair" for name in snapshot.get("recommended_repairs", [])
    ]
    return snapshot


def _diagnose_system(include_events: bool = True) -> dict[str, Any]:
    return _read_only_tool(
        "diagnose_system",
        lambda info: _with_tool_names(
            diagnostics.collect(info, include_events=include_events)
        ),
    )


def _analyze_crashes() -> dict[str, Any]:
    return _read_only_tool(
        "analyze_crashes", lambda _info: diagnostics.analyze_crashes()
    )


def _reboot_system(confirm: bool) -> dict[str, Any]:
    """Elevated reboot - gated behind an explicit boolean confirmation."""
    started = time.time()
    eventlog = EventLog()
    if not confirm:
        return _build_response(
            "reboot_system",
            eventlog,
            started,
            "rejected",
            {
                "error": "confirm must be true. Ask the user first.",
            },
        )
    if not _LOCK.acquire(blocking=False):
        return _build_response(
            "reboot_system",
            eventlog,
            started,
            "busy",
            {
                "error": "A repair is running in this server instance. "
                "Wait for it to finish before rebooting.",
            },
        )
    try:
        info = platform_info.detect()
        if not info.available:
            return _build_response(
                "reboot_system",
                eventlog,
                started,
                "blocked",
                {"error": "This tool only works on Windows hosts."},
            )
        if not _is_admin():
            return _build_response(
                "reboot_system",
                eventlog,
                started,
                "blocked",
                {
                    "error": "Administrator privileges are required.",
                },
            )
        import subprocess

        subprocess.run(
            [system_exe("shutdown"), "/r", "/t", "5"],
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return _build_response(
            "reboot_system",
            eventlog,
            started,
            "success",
            {
                "target_system": info.summary(),
                "note": "Reboot scheduled in 5 seconds (shutdown /r /t 5).",
            },
        )
    except Exception as exc:  # noqa: BLE001
        return _build_response(
            "reboot_system",
            eventlog,
            started,
            "failed",
            {
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
    finally:
        _LOCK.release()


# ---------------------------------------------------------------------------
# MCP tool registration (guarded so --dump-schemas works without the SDK)
# ---------------------------------------------------------------------------

if mcp is not None:  # pragma: no cover - runtime path only

    @mcp.tool()
    def detect_platform() -> dict[str, Any]:
        """Read-only Windows detection: edition, build, elevation, arch."""
        return _detect_platform()

    @mcp.tool()
    def run_network_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """Deep network stack repair (Winsock/TCP-IP reset, service rebuild)."""
        return _run_repair_tool(
            "run_network_repair",
            network_repair,
            "net_start",
            "net_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_update_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """Windows Update maintenance (archive stores, rebuild services)."""
        return _run_repair_tool(
            "run_update_repair",
            update_repair,
            "upd_start",
            "upd_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_time_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """Windows Time service re-registration and NTP resync."""
        return _run_repair_tool(
            "run_time_repair",
            time_repair,
            "time_start",
            "time_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_system_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """SFC + DISM deep system-file repair. Long-running."""
        return _run_repair_tool(
            "run_system_repair",
            system_repair,
            "sys_start",
            "sys_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_disk_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """CHKDSK filesystem health check; may schedule a reboot scan."""
        return _run_repair_tool(
            "run_disk_repair",
            disk_repair,
            "disk_start",
            "disk_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_spooler_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """Print Spooler repair: clear stuck print jobs and restart the service."""
        return _run_repair_tool(
            "run_spooler_repair",
            spooler_repair,
            "spool_start",
            "spool_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def run_smb_repair(
        dry_run: bool = False, create_restore_point: bool = False
    ) -> dict[str, Any]:
        """File sharing repair: stock service modes and name-cache purge."""
        return _run_repair_tool(
            "run_smb_repair",
            smb_repair,
            "smb_start",
            "smb_end",
            dry_run,
            create_restore_point,
        )

    @mcp.tool()
    def diagnose_system(include_events: bool = True) -> dict[str, Any]:
        """Read-only health snapshot with findings and recommended repairs."""
        return _diagnose_system(include_events)

    @mcp.tool()
    def analyze_crashes() -> dict[str, Any]:
        """Read-only blue-screen / unexpected-shutdown analysis."""
        return _analyze_crashes()

    @mcp.tool()
    def reboot_system(confirm: bool) -> dict[str, Any]:
        """Reboot the machine to apply pending repairs. Requires confirm=true."""
        return _reboot_system(confirm)


# ---------------------------------------------------------------------------
# CLI: dump function-calling schemas for OpenAI/Anthropic style agents
# ---------------------------------------------------------------------------


def dump_schemas(path: str | None = None) -> list[dict[str, Any]]:
    """Generate OpenAPI/Function-Calling JSON Schemas for every tool."""
    props = {}
    required = []
    for name, desc in TOOL_DESCRIPTIONS.items():
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        if name.startswith("run_"):
            schema["properties"]["dry_run"] = {
                "type": "boolean",
                "description": "Preview the planned steps without changing "
                "the system (no elevation required). Default false.",
            }
            schema["properties"]["create_restore_point"] = {
                "type": "boolean",
                "description": "Create a System Restore point first "
                "(best effort; ignored when dry_run is true). Default false.",
            }
        if name == "diagnose_system":
            schema["properties"]["include_events"] = {
                "type": "boolean",
                "description": "Also read the System event log. Default true.",
            }
        if name == "reboot_system":
            schema["properties"]["confirm"] = {
                "type": "boolean",
                "description": "Must be true to actually reboot.",
            }
            required.append("confirm")
        props[name] = {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": schema,
            },
        }
        if required:
            schema["required"] = required
    schemas = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "server": "windows-ltsc-repair",
        "engine_version": CORE_VERSION,
        "tools": props,
    }
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(schemas, fh, indent=2, ensure_ascii=False)
    return [props[name] for name in TOOL_DESCRIPTIONS]


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Windows-LTSC-Repair MCP server")
    parser.add_argument(
        "--dump-schemas",
        metavar="PATH",
        help="Write function-calling JSON schemas to PATH and exit",
    )
    args = parser.parse_args()
    if args.dump_schemas:
        dump_schemas(args.dump_schemas)
        return
    if mcp is None:
        raise SystemExit("The 'mcp' package is required: pip install mcp")
    # stdio only: privileged tools must never be exposed over a network transport.
    mcp.run(transport="stdio")  # pragma: no cover


if __name__ == "__main__":
    main()
