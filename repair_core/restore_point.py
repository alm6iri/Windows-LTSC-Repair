"""Optional System Restore point taken before a repair.

Best effort by design: System Restore is frequently disabled on LTSC/IoT
builds and Windows throttles restore points to one per 24 hours, so a
failure is reported as a warning and never blocks the repair. This module
never enables System Restore itself - that would be an unrequested system
change.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

from .runner import is_dry_run

DESCRIPTION = "Windows-LTSC-Repair"

# -WarningAction Stop turns "restore is disabled" / "already created within
# 1440 minutes" warnings into catchable errors; the follow-up query proves
# the point really exists instead of trusting a silent no-op.
_PS_CREATE = (
    "$ErrorActionPreference = 'Stop'; "
    "try { "
    f"Checkpoint-Computer -Description '{DESCRIPTION}' "
    "-RestorePointType MODIFY_SETTINGS -WarningAction Stop; "
    "$cut = (Get-Date).AddMinutes(-10); "
    "$rp = Get-ComputerRestorePoint | Where-Object { "
    f"$_.Description -eq '{DESCRIPTION}' -and "
    "[Management.ManagementDateTimeConverter]::ToDateTime($_.CreationTime) "
    "-gt $cut } | Select-Object -Last 1; "
    "if ($rp) { 'RP_OK' } else { 'RP_FAIL: restore point not found after creation' } "
    "} catch { 'RP_FAIL: ' + $_.Exception.Message }"
)

_MARK_OK = "RP_OK"
_MARK_FAIL = "RP_FAIL:"


# PowerShell prefixes warnings escalated by -WarningAction Stop with this
# boilerplate; only the text after it explains the real cause.
_STOP_BOILERPLATE = "is set to Stop: "


def _reason(output):
    for line in (output or "").splitlines():
        line = line.strip()
        if line.startswith(_MARK_FAIL):
            text = line[len(_MARK_FAIL) :].strip()
            if _STOP_BOILERPLATE in text:
                text = text.split(_STOP_BOILERPLATE, 1)[1]
            return " ".join(text.split())[:300] or "unknown"
    return "no result"


def create(runner):
    """Create a restore point. Returns True only when it was verified."""
    runner.note("restore_creating")
    result = runner.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _PS_CREATE,
        ],
        timeout=300,
    )
    if is_dry_run(runner):
        return False
    if result.ok and _MARK_OK in (result.out or ""):
        runner.note("restore_created")
        return True
    runner.note(
        "restore_failed",
        (_reason(result.out) if result.rc is not None else "timeout",),
        "warn",
    )
    return False
