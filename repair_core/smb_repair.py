"""File sharing (SMB / network discovery client) repair.

Restores the stock start modes of the workstation/server services and
purges the NetBIOS name cache. Firewall rules and the SMB protocol
configuration are deliberately left untouched - widening network exposure
is outside the scope of a repair tool.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

from .platform_info import service_exists, service_start_type

# (service, stock start mode) - applied only when the service exists.
SERVICE_MODES = [
    ("LanmanWorkstation", "auto"),  # Workstation (SMB client)
    ("LanmanServer", "auto"),  # Server (file/print sharing)
    ("lmhosts", "demand"),  # TCP/IP NetBIOS Helper
]


def repair(runner, info=None):
    runner.note("smb_services")
    for name, mode in SERVICE_MODES:
        if not service_exists(name):
            runner.note("service_missing", (name,))
            continue
        if service_start_type(name) == 4:
            # Disabled on purpose (e.g. SMB hardening) - never re-enable it.
            runner.note("smb_disabled", (name,), "warn")
            continue
        runner.set_start_mode(name, mode)
        if mode == "auto" and not runner.start_service(name):
            runner.note("smb_start_failed", (name,), "warn")

    runner.note("smb_cache")
    runner.run(["nbtstat", "-R"], timeout=30)
    runner.run(["ipconfig", "/flushdns"], timeout=30)
    return {"reboot_required": False}
