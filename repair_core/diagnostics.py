"""Read-only system diagnostics: health snapshot, event log and crash analysis.

Nothing in this module changes the system. External commands go through
``Runner.query`` which refuses anything that is not positively read-only,
and every probe degrades to "unknown" instead of raising, so a partial
snapshot is always returned (for example without administrator rights).

Findings carry both English and Arabic text plus an optional ``fix`` that
names the matching repair operation, so GUI, CLI, MCP and the HTML report
all consume the same structure.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import ctypes
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from datetime import datetime

from . import platform_info
from .platform_info import service_exists, service_start_type
from .runner import Runner
from .time_repair import _unsynchronized

try:
    import winreg
except ImportError:  # non-Windows host (tests, CI)
    winreg = None

_NS = "{http://schemas.microsoft.com/win/2004/08/events/event}"
_LEVELS = {"1": "critical", "2": "error", "3": "warning"}

# (service, repair that fixes it). Checked only when installed.
KEY_SERVICES = [
    ("EventLog", None),
    ("Winmgmt", None),
    ("Dhcp", "network"),
    ("Dnscache", "network"),
    ("NlaSvc", "network"),
    ("nsi", "network"),
    ("W32Time", "time"),
    ("Spooler", "spooler"),
    ("LanmanWorkstation", "smb"),
    ("LanmanServer", "smb"),
]

# Event provider -> repair operation that usually addresses it.
_PROVIDER_FIX = {
    "disk": "disk",
    "ntfs": "disk",
    "microsoft-windows-ntfs": "disk",
    "volmgr": "disk",
    "microsoft-windows-windowsupdateclient": "update",
    "microsoft-windows-time-service": "time",
    "microsoft-windows-dhcp-client": "network",
    "microsoft-windows-dns-client": "network",
    "microsoft-windows-servicingstack": "system",
    "microsoft-windows-cbs": "system",
}

_BUGCHECKS = {
    0x0A: ("IRQL_NOT_LESS_OR_EQUAL", "Driver or memory fault"),
    0x1A: ("MEMORY_MANAGEMENT", "Faulty RAM or driver - run Windows Memory Diagnostic"),
    0x1E: ("KMODE_EXCEPTION_NOT_HANDLED", "Driver or kernel exception"),
    0x3B: (
        "SYSTEM_SERVICE_EXCEPTION",
        "Driver fault - update graphics/chipset drivers",
    ),
    0x50: ("PAGE_FAULT_IN_NONPAGED_AREA", "Faulty RAM or driver"),
    0x7B: ("INACCESSIBLE_BOOT_DEVICE", "Storage driver or disk problem"),
    0x7E: ("SYSTEM_THREAD_EXCEPTION_NOT_HANDLED", "Driver fault"),
    0x9F: ("DRIVER_POWER_STATE_FAILURE", "Driver power-management fault"),
    0xC2: ("BAD_POOL_CALLER", "Driver misusing memory"),
    0xD1: ("DRIVER_IRQL_NOT_LESS_OR_EQUAL", "Faulty driver"),
    0xEF: ("CRITICAL_PROCESS_DIED", "System file or disk corruption - run SFC/DISM"),
    0xF4: ("CRITICAL_OBJECT_TERMINATION", "Disk or system file problem"),
    0x101: ("CLOCK_WATCHDOG_TIMEOUT", "CPU/firmware problem"),
    0x109: ("CRITICAL_STRUCTURE_CORRUPTION", "Faulty driver or hardware"),
    0x116: ("VIDEO_TDR_FAILURE", "Graphics driver problem"),
    0x124: ("WHEA_UNCORRECTABLE_ERROR", "Hardware error - check CPU/RAM/disk"),
    0x133: ("DPC_WATCHDOG_VIOLATION", "Driver or SSD firmware stall"),
}

_STATE_NAMES = {"RUNNING", "STOPPED", "START_PENDING", "STOP_PENDING", "PAUSED"}


def _finding(severity, code, en, ar, fix=None):
    return {"severity": severity, "code": code, "en": en, "ar": ar, "fix": fix}


def _quiet_runner():
    return Runner(lambda *_a, **_k: None)


# ---------------------------------------------------------------- probes


def _fixed_drives():
    if os.name != "nt":
        return [os.path.abspath(os.sep)]
    drives = []
    try:
        kernel32 = ctypes.windll.kernel32
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{letter}:\\"
            if kernel32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
                drives.append(root)
    except (AttributeError, OSError):
        pass
    return drives


def _disks():
    result = []
    for root in _fixed_drives():
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        percent = round(usage.free * 100 / usage.total, 1) if usage.total else 0.0
        result.append(
            {
                "drive": root,
                "total_gb": round(usage.total / 1024**3, 1),
                "free_gb": round(usage.free / 1024**3, 1),
                "free_percent": percent,
            }
        )
    return result


def _start_type(name):
    return service_start_type(name)


def _services(runner):
    result = []
    for name, fix in KEY_SERVICES:
        if not service_exists(name):
            continue
        state = runner.service_state(name)
        result.append(
            {
                "name": name,
                "state": state if state in _STATE_NAMES else (state or "UNKNOWN"),
                "start_type": _start_type(name),
                "fix": fix,
            }
        )
    return result


def _pending_reboot():
    """Reasons a reboot is pending, or None when it cannot be determined."""
    if winreg is None:
        return None
    reasons = []
    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion"
    for label, path in (
        ("component-servicing", base + r"\Component Based Servicing\RebootPending"),
        ("windows-update", base + r"\WindowsUpdate\Auto Update\RebootRequired"),
    ):
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path))
            reasons.append(label)
        except OSError:
            pass
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager",
        ) as key:
            winreg.QueryValueEx(key, "PendingFileRenameOperations")
            reasons.append("pending-file-rename")
    except OSError:
        pass
    return reasons


def _uptime_days():
    try:
        tick = ctypes.windll.kernel32.GetTickCount64
        tick.restype = ctypes.c_ulonglong
        return round(tick() / 86_400_000, 1)
    except (AttributeError, OSError):
        return None


def _minidumps():
    folder = os.path.join(platform_info.systemroot(), "Minidump")
    dumps = []
    try:
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith(".dmp"):
                continue
            path = os.path.join(folder, name)
            stat = os.stat(path)
            dumps.append(
                {
                    "name": name,
                    "modified": datetime.fromtimestamp(stat.st_mtime).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "size_kb": round(stat.st_size / 1024),
                }
            )
    except OSError:
        pass
    return dumps[-20:]


# ----------------------------------------------------------- event parsing


def parse_events(xml_text):
    """Parse ``wevtutil qe /f:RenderedXml`` output (concatenated <Event>
    elements, no root) into plain dicts. Malformed input yields []."""
    if not xml_text or "<Event" not in xml_text:
        return []
    start = xml_text.find("<Event")
    try:
        root = ET.fromstring("<Events>" + xml_text[start:] + "</Events>")
    except ET.ParseError:
        return []
    events = []
    for event in root.iter(_NS + "Event"):
        system = event.find(_NS + "System")
        if system is None:
            continue
        provider = system.find(_NS + "Provider")
        created = system.find(_NS + "TimeCreated")
        event_id = system.findtext(_NS + "EventID") or ""
        level = system.findtext(_NS + "Level") or ""
        data = [
            (item.text or "").strip()
            for item in event.iterfind(f"{_NS}EventData/{_NS}Data")
            if (item.text or "").strip()
        ]
        message = (event.findtext(f"{_NS}RenderingInfo/{_NS}Message") or "").strip()
        stamp = (
            (created.get("SystemTime") if created is not None else "")
            .replace("T", " ")
            .split(".")[0]
            .rstrip("Z")
        )
        events.append(
            {
                "time": f"{stamp} UTC" if stamp else "",
                "provider": provider.get("Name") if provider is not None else "",
                "id": event_id.strip(),
                "level": _LEVELS.get(level.strip(), level.strip() or "info"),
                "message": " ".join((message or "; ".join(data)).split())[:300],
                "data": data,
            }
        )
    return events


def _query_events(runner, xpath, count):
    result = runner.query(
        [
            "wevtutil",
            "qe",
            "System",
            f"/q:{xpath}",
            f"/c:{int(count)}",
            "/rd:true",
            "/f:RenderedXml",
        ],
        timeout=90,
    )
    if not result.ok:
        return None
    return parse_events(result.out)


def _bugcheck_info(data):
    """Extract (code, name, hint) from a BugCheck event's first data item,
    e.g. 'The bugcheck was: 0x0000009f (0x3, ...)'."""
    for item in data:
        match = re.search(r"0x([0-9a-fA-F]{1,8})", item)
        if match:
            code = int(match.group(1), 16)
            name, hint = _BUGCHECKS.get(
                code, ("UNKNOWN", "Check the minidump with WinDbg")
            )
            return f"0x{code:08X}", name, hint
    return None, None, None


# --------------------------------------------------------------- analysis


def analyze(snapshot):
    """Derive prioritized findings from a snapshot (pure function)."""
    findings = []
    for svc in snapshot.get("services", []):
        name, state, start = svc["name"], svc["state"], svc.get("start_type")
        if start == 4:
            findings.append(
                _finding(
                    "medium",
                    "svc_disabled",
                    f"Service {name} is disabled.",
                    f"الخدمة {name} معطّلة.",
                    svc.get("fix"),
                )
            )
        elif start == 2 and state not in ("RUNNING", "UNKNOWN"):
            findings.append(
                _finding(
                    "high",
                    "svc_not_running",
                    f"Service {name} should start automatically but is {state}.",
                    f"الخدمة {name} يجب أن تعمل تلقائياً لكنها {state}.",
                    svc.get("fix"),
                )
            )
    for disk in snapshot.get("disks", []):
        pct = disk["free_percent"]
        if pct < 5:
            severity = "high"
        elif pct < 10:
            severity = "medium"
        else:
            continue
        findings.append(
            _finding(
                severity,
                "disk_low",
                f"Drive {disk['drive']} has only {pct}% free space.",
                f"القرص {disk['drive']} متبقٍ فيه {pct}% فقط.",
            )
        )
    pending = snapshot.get("pending_reboot")
    if pending:
        # A queued file rename alone is routine (installers, antivirus).
        only_rename = pending == ["pending-file-rename"]
        findings.append(
            _finding(
                "low" if only_rename else "medium",
                "pending_reboot",
                "A restart is pending: " + ", ".join(pending) + ".",
                "هناك إعادة تشغيل معلّقة: " + ", ".join(pending) + ".",
            )
        )
    uptime = snapshot.get("uptime_days")
    if uptime is not None and uptime > 30:
        findings.append(
            _finding(
                "low",
                "long_uptime",
                f"The PC has run for {uptime} days without a restart.",
                f"الجهاز يعمل منذ {uptime} يوماً دون إعادة تشغيل.",
            )
        )
    if snapshot.get("time_unsynchronized"):
        findings.append(
            _finding(
                "medium",
                "time_unsynced",
                "The system clock is not synchronized.",
                "ساعة النظام غير متزامنة.",
                "time",
            )
        )
    crashes = snapshot.get("crashes") or []
    bugchecks = [c for c in crashes if c.get("kind") == "bugcheck"]
    if bugchecks:
        latest = bugchecks[0]
        findings.append(
            _finding(
                "high",
                "bugcheck",
                f"{len(bugchecks)} blue screen(s) recently; latest "
                f"{latest.get('stop_code')} {latest.get('stop_name')} "
                f"({latest.get('time')}).",
                f"{len(bugchecks)} شاشة زرقاء مؤخراً؛ آخرها "
                f"{latest.get('stop_code')} {latest.get('stop_name')}.",
                "system",
            )
        )
    elif any(c.get("kind") == "unexpected_shutdown" for c in crashes):
        findings.append(
            _finding(
                "medium",
                "unexpected_shutdown",
                "The PC shut down unexpectedly (power loss or hard reset).",
                "أُغلق الجهاز بشكل غير متوقع (انقطاع طاقة أو إعادة ضبط).",
            )
        )
    counts = {}
    for event in snapshot.get("events") or []:
        counts[event["provider"]] = counts.get(event["provider"], 0) + 1
    for provider, count in sorted(counts.items(), key=lambda kv: -kv[1])[:3]:
        if count >= 8:
            findings.append(
                _finding(
                    "medium",
                    "event_flood",
                    f"{count} recent errors from '{provider}'.",
                    f"{count} أخطاء حديثة من المصدر '{provider}'.",
                    _PROVIDER_FIX.get(provider.lower()),
                )
            )
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: order.get(f["severity"], 9))
    return findings


def recommend(findings):
    """Unique repair operation ids suggested by the findings, in order."""
    seen = []
    for finding in findings:
        fix = finding.get("fix")
        if fix and fix not in seen:
            seen.append(fix)
    return seen


# ------------------------------------------------------------ entry points


def analyze_crashes(runner=None, limit=20):
    """Recent blue screens and unexpected shutdowns from the System log."""
    runner = runner or _quiet_runner()
    xpath = (
        "*[System[(EventID=1001 and Provider[@Name='Microsoft-Windows-WER-"
        "SystemErrorReporting']) or (EventID=41 and Provider[@Name="
        "'Microsoft-Windows-Kernel-Power']) or EventID=6008]"
        " and TimeCreated[timediff(@SystemTime) <= 604800000]]"
    )
    events = _query_events(runner, xpath, limit)
    if events is None:
        return {"available": False, "crashes": [], "minidumps": _minidumps()}
    crashes = []
    for event in events:
        if event["id"] == "1001":
            code, name, hint = _bugcheck_info(event["data"])
            if code is None:
                continue
            crashes.append(
                {
                    "kind": "bugcheck",
                    "time": event["time"],
                    "stop_code": code,
                    "stop_name": name,
                    "hint": hint,
                }
            )
        else:
            crashes.append(
                {
                    "kind": "unexpected_shutdown",
                    "time": event["time"],
                    "stop_code": None,
                    "stop_name": None,
                    "hint": "Power loss, hard reset or a crash without a dump",
                }
            )
    return {"available": True, "crashes": crashes, "minidumps": _minidumps()}


def collect(info=None, include_events=True, event_limit=50):
    """Full read-only health snapshot with findings and recommendations."""
    runner = _quiet_runner()
    info = info or platform_info.detect()
    snapshot = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "system": info.summary(),
        "is_windows": bool(info.available),
        "uptime_days": _uptime_days(),
        "disks": _disks(),
        "services": _services(runner) if info.available else [],
        "pending_reboot": _pending_reboot(),
        "time_unsynchronized": False,
        "events": None,
        "crashes": None,
        "minidumps": [],
        "notes": [],
    }
    if info.available:
        w32 = next((s for s in snapshot["services"] if s["name"] == "W32Time"), None)
        if w32 and w32["state"] == "RUNNING":
            status = runner.query(["w32tm", "/query", "/status"], timeout=30)
            snapshot["time_unsynchronized"] = status.ok and _unsynchronized(status.out)
    if include_events and info.available:
        xpath = (
            "*[System[(Level=1 or Level=2) and TimeCreated[timediff(@SystemTime)"
            " <= 604800000]]]"
        )
        events = _query_events(runner, xpath, event_limit)
        if events is None:
            snapshot["notes"].append("event log unavailable (administrator rights?)")
        else:
            snapshot["events"] = events
        crash_data = analyze_crashes(runner)
        if crash_data["available"]:
            snapshot["crashes"] = crash_data["crashes"]
        snapshot["minidumps"] = crash_data["minidumps"]
    snapshot["findings"] = analyze(snapshot)
    snapshot["recommended_repairs"] = recommend(snapshot["findings"])
    return snapshot
