"""Single registry of repair operations shared by the CLI and MCP server."""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

from . import (
    disk_repair,
    network_repair,
    smb_repair,
    spooler_repair,
    system_repair,
    time_repair,
    update_repair,
)

# name -> (module, start-key, end-key); order is the display order.
REPAIRS = {
    "network": (network_repair, "net_start", "net_end"),
    "update": (update_repair, "upd_start", "upd_end"),
    "time": (time_repair, "time_start", "time_end"),
    "system": (system_repair, "sys_start", "sys_end"),
    "disk": (disk_repair, "disk_start", "disk_end"),
    "spooler": (spooler_repair, "spool_start", "spool_end"),
    "smb": (smb_repair, "smb_start", "smb_end"),
}

# Operations that only fully apply after a restart.
REBOOT_RECOMMENDED = {"network", "update", "disk"}
