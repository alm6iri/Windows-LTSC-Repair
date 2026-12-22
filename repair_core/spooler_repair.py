"""Print Spooler repair - clears a stuck print queue and restarts the service.

A queue stuck on a corrupt job is the classic cause of a spooler that keeps
stopping or never prints. Only the spooler's own job files (*.SPL / *.SHD)
are removed, and only after the service is verifiably stopped.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import os

from . import platform_info
from .platform_info import service_exists, service_start_type

_JOB_SUFFIXES = (".spl", ".shd")


def _queue_dir():
    return os.path.join(platform_info.systemroot(), "System32", "spool", "PRINTERS")


def _job_files(folder):
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    return [
        os.path.join(folder, name)
        for name in names
        if name.lower().endswith(_JOB_SUFFIXES)
        and os.path.isfile(os.path.join(folder, name))
    ]


def repair(runner, info=None):
    if not service_exists("Spooler"):
        runner.note("spool_missing", (), "warn")
        return {"reboot_required": False}

    if service_start_type("Spooler") == 4:
        # An administrator disabled it on purpose (e.g. PrintNightmare hardening).
        runner.note("spool_disabled", (), "warn")
        return {"reboot_required": False}

    runner.note("spool_stopping")
    stopped = runner.stop_service("Spooler", timeout=30)
    if not getattr(runner, "dry_run", False):
        # stop_service also answers True when the state is unreadable.
        stopped = stopped and runner.service_state("Spooler") == "STOPPED"
    if not stopped:
        runner.note("spool_stop_failed", (), "warn")
        return {"reboot_required": False}

    jobs = _job_files(_queue_dir())
    if jobs is None:
        runner.note("spool_list_failed", (), "warn")
    elif not jobs:
        runner.note("spool_queue_empty")
    else:
        runner.note("spool_clearing", (len(jobs),))
        removed = sum(1 for job in jobs if runner.delete_path(job))
        if not getattr(runner, "dry_run", False):
            runner.note("spool_cleared", (removed, len(jobs)))

    runner.set_start_mode("Spooler", "auto")
    if not runner.start_service("Spooler"):
        runner.note("spool_start_failed", (), "warn")
    return {"reboot_required": False}
