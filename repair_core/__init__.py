"""Windows LTSC Repair Tool - core engine package.

This package contains all platform-independent (testable) repair logic:
platform detection, a safe command runner, per-domain repair modules,
localization strings and an event log store.  The GUI lives in FixTool.py
and only *consumes* this package, which keeps every command decision
unit-testable on any OS.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

__version__ = "2.5.0"
__all__ = [
    "diagnostics",
    "disk_repair",
    "eventlog",
    "network_repair",
    "platform_info",
    "registry",
    "report",
    "restore_point",
    "runner",
    "smb_repair",
    "spooler_repair",
    "strings",
    "system_repair",
    "time_repair",
    "update_repair",
]
