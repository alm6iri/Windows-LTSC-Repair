"""Safe, console-free command runner and Windows service manager.

Design goals:
* No black console flashes (CREATE_NO_WINDOW) - mandatory for a GUI tool.
* Every command has a timeout - a hung repair must never hang the app.
* Structured events instead of blind execution: the GUI log receives
  what ran, what failed and why, in both Arabic and English.
* Service operations (stop/start/config) are poll-based with retries so
  shared svchost services (wuauserv etc.) are handled reliably on every
  build from 1507 to 25H2.
* No ``shell=True`` and no string interpolation of user data anywhere:
  commands are passed as argv lists, eliminating quoting/injection bugs.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import ctypes
import glob
import locale
import ntpath
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time

from .platform_info import system_exe

_ACCESS_DENIED = 5  # ERROR_ACCESS_DENIED

# 0x08000000 = CREATE_NO_WINDOW (Windows-only constant)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _console_encoding():
    """Code page that Windows console programs write when redirected.

    Using UTF-8 unconditionally turned localized `sc`/`netsh`/`w32tm`
    output into replacement characters on non-English builds. The OEM code
    page is what those tools actually emit; other platforms fall back to
    the process locale."""
    if os.name == "nt":
        try:
            return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        except Exception:  # noqa: BLE001, S110
            pass
    try:
        return locale.getpreferredencoding(False) or "utf-8"
    except Exception:  # noqa: BLE001
        return "utf-8"


_STATE_RE = re.compile(r"STATE\s*:\s*\d+\s+([A-Z]+)")

# SERVICE_STATUS_PROCESS.dwCurrentState values -> canonical names
# (language-independent numeric codes from the Service Control Manager).
_SERVICE_STATE_NAMES = {
    1: "STOPPED",
    2: "START_PENDING",
    3: "STOP_PENDING",
    4: "RUNNING",
    5: "CONTINUE_PENDING",
    6: "PAUSE_PENDING",
    7: "PAUSED",
}


def _native_service_state(name):
    """Query the *runtime* service state through the Service Control
    Manager API (QueryServiceStatusEx).

    This is deliberately NOT `sc query` parsing: sc.exe output is
    LOCALIZED (the STATE keyword is translated on Arabic/German/French
    Windows), which would silently break every stop/start decision on
    non-English systems. The SCM API returns numeric codes instead.

    Returns the canonical state name or None on any failure (and always
    None on non-Windows hosts, where the sc-parse fallback is used by
    tests)."""
    if os.name != "nt":
        return None
    try:
        advapi32 = ctypes.windll.advapi32
        SC_MANAGER_CONNECT = 0x0001
        SERVICE_QUERY_STATUS = 0x0004
        SC_STATUS_PROCESS_INFO = 0

        # Explicit HANDLE prototypes: ctypes otherwise assumes a 32-bit
        # ``int`` return/argument and truncates service handles on 64-bit
        # Windows, which made every native query fail silently and fell
        # back to parsing localized `sc` output.
        advapi32.OpenSCManagerW.restype = ctypes.c_void_p
        advapi32.OpenSCManagerW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        advapi32.OpenServiceW.restype = ctypes.c_void_p
        advapi32.OpenServiceW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        advapi32.QueryServiceStatusEx.restype = ctypes.c_int
        advapi32.QueryServiceStatusEx.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        advapi32.CloseServiceHandle.restype = ctypes.c_int
        advapi32.CloseServiceHandle.argtypes = [ctypes.c_void_p]

        manager = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
        if not manager:
            return None
        try:
            service = advapi32.OpenServiceW(manager, name, SERVICE_QUERY_STATUS)
            if not service:
                return None
            try:
                buf = ctypes.create_string_buffer(64)  # 36 bytes needed
                needed = ctypes.c_uint32(0)
                ok = advapi32.QueryServiceStatusEx(
                    service,
                    SC_STATUS_PROCESS_INFO,
                    buf,
                    ctypes.sizeof(buf),
                    ctypes.byref(needed),
                )
                if not ok:
                    return None
                # dwCurrentState is the second DWORD of the struct.
                code = struct.unpack_from("<I", buf, 4)[0]
                return _SERVICE_STATE_NAMES.get(code)
            finally:
                advapi32.CloseServiceHandle(service)
        finally:
            advapi32.CloseServiceHandle(manager)
    except Exception:  # noqa: BLE001
        return None


class CmdResult:
    """Uniform result object; ``rc`` is None when the command could not be
    launched at all (missing binary / timeout)."""

    __slots__ = ("err", "out", "rc")

    def __init__(self, rc=None, out="", err=""):
        self.rc = rc
        self.out = out or ""
        self.err = err or ""

    @property
    def ok(self):
        return self.rc == 0


def _resolve(cmd):
    """Pin the executable of an argv list to its System32 location."""
    if isinstance(cmd, (list, tuple)) and cmd:
        return [system_exe(cmd[0]), *cmd[1:]]
    return cmd


_READ_ONLY_PS_PREFIXES = ("get-physicaldisk", "if (get-appxpackage")
_PS_WRITE_VERB = re.compile(
    r"\b(add|checkpoint|disable|enable|new|register|remove|restart|set|start|stop)-",
    re.IGNORECASE,
)


# Statement separators, call operators, .NET/static member access and
# invocation helpers have no place in a read-only probe.
_PS_UNSAFE_SYNTAX = re.compile(
    r"[;&`>]|::|\[[a-z.]+\]|\binvoke-|\b(iex|out-file|del|erase|rm|ri|rd|rmdir|ni|mi|mv|move|cp|copy|sc|ac)\b",
    re.IGNORECASE,
)


def is_read_only(cmd):
    """True only for commands known to inspect without changing anything.

    Default-deny on purpose: a dry run must never execute a command that
    this function does not positively recognize as read-only."""
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return False
    exe = ntpath.basename(str(cmd[0])).lower().removesuffix(".exe")
    args = [str(a).lower() for a in cmd[1:]]
    if exe == "sc":
        return bool(args) and args[0] in ("query", "qc")
    if exe == "w32tm":
        return bool(args) and args[0] == "/query"
    if exe == "wevtutil":
        # /sbm and /savebookmark write a bookmark file.
        return (
            bool(args)
            and args[0] == "qe"
            and not any(a.startswith(("/sbm", "/savebookmark")) for a in args)
        )
    if exe == "powershell":
        script = str(cmd[-1]).strip()
        return (
            script.lower().startswith(_READ_ONLY_PS_PREFIXES)
            and not _PS_WRITE_VERB.search(script)
            and not _PS_UNSAFE_SYNTAX.search(script)
        )
    return False


def is_dry_run(runner):
    """Whether ``runner`` is a preview-only runner (duck-typed so test
    doubles without the attribute behave as real runs)."""
    return bool(getattr(runner, "dry_run", False))


def fmt_cmd(cmd):
    """Human-readable one-line rendering of an argv list (or raw string)."""
    if isinstance(cmd, str):
        return cmd
    return subprocess.list2cmdline(cmd)


class Runner:
    """Executes repair commands and reports every step through ``on_event``.

    ``on_event(key, params, raw, level)`` is called from worker threads.
    """

    def __init__(self, on_event, dry_run=False):
        self.on_event = on_event
        # Preview mode: read-only inspection still runs; every command or
        # filesystem/service change is only reported ("would run ...").
        self.dry_run = dry_run
        self._previewed = set()
        self._planned_stops = set()

    # ------------------------------------------------------------------ events
    def note(self, key, params=(), level="info"):
        self.on_event(key, tuple(params), None, level)

    def _preview(self, key, params):
        """Report a planned step once per run (modules legitimately stop
        the same service in two passes; the plan should list it once)."""
        marker = (key, tuple(params))
        if marker not in self._previewed:
            self._previewed.add(marker)
            self.note(key, params)

    def _raw(self, text, level="info"):
        self.on_event(None, (), text, level)

    def raw(self, text, level="info"):
        """Report a raw (non-translatable) line, e.g. command output."""
        self._raw(text, level)

    # ------------------------------------------------------------- subprocess
    def run(self, cmd, timeout=120, report=True, input=None):
        """Run a command, capture output, never raise. Returns CmdResult.
        ``input`` pipes stdin (used to answer CHKDSK's Y/N reboot prompt)."""
        if self.dry_run and not is_read_only(cmd):
            self.note("dry_run_cmd", (fmt_cmd(cmd),))
            return CmdResult(0)
        if report:
            self._raw(fmt_cmd(cmd), "cmd")
        kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": _console_encoding(),
            "errors": "replace",
            "timeout": timeout,
            "creationflags": _NO_WINDOW,
        }
        # Never inherit the GUI's stdin: a service prompt would otherwise
        # block the worker forever (the timeout only fires while waiting
        # for the process to exit, not while it waits for input).
        if input is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = input
        try:
            proc = subprocess.run(_resolve(cmd), **kwargs)  # noqa: PLW1510
            result = CmdResult(proc.returncode, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired:
            self.note("cmd_timeout", (fmt_cmd(cmd), timeout), "warn")
            return CmdResult(None)
        except (OSError, ValueError) as exc:
            # FileNotFoundError (binary removed, e.g. wmic on 24H2) and
            # anything else - always degrade, never crash the worker.
            self.note("cmd_missing", (fmt_cmd(cmd), str(exc)), "warn")
            return CmdResult(None)
        if not result.ok and report:
            self.note("cmd_failed", (result.rc, fmt_cmd(cmd)), "warn")
        return result

    def query(self, cmd, timeout=60):
        """Run a command only if it is positively read-only; anything else
        is refused. Used by diagnostics, which must never change the system."""
        if not is_read_only(cmd):
            return CmdResult(None, "", "refused: not a read-only command")
        return self.run(cmd, timeout=timeout, report=False)

    def run_stream(self, cmd, timeout=3600, on_line=None):
        """Run a long command (DISM/SFC/CHKDSK) and stream stdout lines
        live, with a HARD overall deadline.

        The read loop runs on a daemon reader thread while the main
        worker waits with ``proc.wait(timeout)``: if the process stalls
        without exiting (or floods output forever), we kill it at the
        deadline instead of hanging the worker thread - and, with it,
        the busy lock that gates the whole GUI.

        Returns the exit code (None on launch failure / timeout)."""
        if self.dry_run:
            self.note("dry_run_cmd", (fmt_cmd(cmd),))
            return 0
        self._raw(fmt_cmd(cmd), "cmd")
        try:
            proc = subprocess.Popen(
                _resolve(cmd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding=_console_encoding(),
                errors="replace",
                bufsize=1,
                creationflags=_NO_WINDOW,
            )
        except (OSError, ValueError) as exc:
            self.note("cmd_missing", (fmt_cmd(cmd), str(exc)), "warn")
            return None

        def _pump():
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line and on_line:
                        on_line(line)
            except Exception:  # noqa: BLE001, S110
                pass  # reader dies with the process; never propagates

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
        try:
            try:
                proc.wait(timeout=max(1, timeout))
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=10)  # reap the killed process (no
                except Exception:  # zombie, no ResourceWarning)  # noqa: BLE001, S110
                    pass
                self.note("cmd_timeout", (fmt_cmd(cmd), timeout), "warn")
                return None
            except OSError as exc:
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except Exception:  # noqa: BLE001, S110
                    pass
                self.note("cmd_failed", (None, str(exc)), "warn")
                return None
            reader.join(timeout=5)
            return proc.returncode
        finally:
            # Explicitly close the pipe: leaving it to the GC emits a
            # ResourceWarning (caught by the zero-warnings gate) and
            # leaks a descriptor until collection.
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001, S110
                pass

    def run_bytes(self, cmd, timeout=3600):
        """Run and capture raw bytes (needed for SFC, whose redirected
        output is UTF-16LE on all supported builds)."""
        if self.dry_run:
            self.note("dry_run_cmd", (fmt_cmd(cmd),))
            return 0, b""
        self._raw(fmt_cmd(cmd), "cmd")
        try:
            proc = subprocess.run(  # noqa: PLW1510
                _resolve(cmd),
                capture_output=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            self.note("cmd_timeout", (fmt_cmd(cmd), timeout), "warn")
            return None, b""
        except (OSError, ValueError) as exc:
            self.note("cmd_missing", (fmt_cmd(cmd), str(exc)), "warn")
            return None, b""
        return proc.returncode, proc.stdout

    # --------------------------------------------------------------- services
    def service_state(self, name):
        """Current service state string (RUNNING/STOPPED/...) or None when
        the service cannot be queried.

        Primary path: SCM API (locale-independent, zero subprocess cost).
        Fallback: `sc query` output parsing (English locale / non-Windows
        test hosts)."""
        state = _native_service_state(name)
        if state is not None:
            return state
        res = self.run(["sc", "query", name], timeout=30, report=False)
        if not res.ok:
            return None
        match = _STATE_RE.search(res.out + res.err)
        return match.group(1) if match else None

    def stop_service(self, name, timeout=30):
        """Stop a service and *wait* until it is really STOPPED.
        Returns True when stopped (or already stopped)."""
        state = self.service_state(name)
        if state in ("STOPPED",):
            return True
        if state is None:
            # Not installed or not queryable - nothing to do.
            return True
        if self.dry_run:
            self._planned_stops.add(name)
            self._preview("dry_run_service_stop", (name,))
            return True
        self.run(["sc", "stop", name], timeout=30)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.0)
            state = self.service_state(name)
            if state in ("STOPPED",):
                return True
            # STOP_PENDING keeps waiting; anything else (e.g. the service
            # disappeared) bails out safely.
            if state is None:
                return False
        self.note("service_stop_timeout", (name,), "warn")
        return False

    def start_service(self, name, wait=15, retries=1):
        """Start a service, retrying transient failures once.
        Non-fatal by design: failure is reported as a warning."""
        for attempt in range(retries + 1):
            state = self.service_state(name)
            if state == "RUNNING" and name not in self._planned_stops:
                return True
            if self.dry_run:
                self._planned_stops.discard(name)
                self._preview("dry_run_service_start", (name,))
                return True
            self.run(["sc", "start", name], timeout=30)
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(1.0)
                if self.service_state(name) == "RUNNING":
                    return True
            if attempt < retries:
                time.sleep(2.0)
        # Demand-start services with nothing to do report non-zero exit
        # codes - treat as warning, not error, exactly like the OS does.
        self.note("service_start_failed", (name,), "warn")
        return False

    def set_start_mode(self, name, mode):
        """Configure a service start mode via `sc config name start= mode`
        (note: sc requires the token `start=` followed by the value)."""
        cmd = ["sc", "config", name, "start=", mode]
        if self.dry_run:
            self._preview("dry_run_service_mode", (name, mode))
            return True
        self._raw(fmt_cmd(cmd), "cmd")
        result = self.run(cmd, timeout=30, report=False)
        if result.rc == _ACCESS_DENIED:
            # Protected services (e.g. Dnscache, msiserver, doSvc) refuse
            # reconfiguration even for administrators; this is expected.
            self.note("svc_protected", (name,))
        elif not result.ok and result.rc is not None:
            self.note("cmd_failed", (result.rc, fmt_cmd(cmd)), "warn")
        return result.ok

    # ------------------------------------------------------------ filesystem
    def rename_dir(self, path, suffix=".bak"):
        """Atomically archive a directory to `<path>.bak_<timestamp>`.
        Renaming (instead of deleting) lets Windows rebuild the folder
        while the old content stays recoverable - far safer than rd /s /q.
        Returns the new path, or None on failure (e.g. file locks)."""
        if not os.path.isdir(path):
            return None
        if self.dry_run:
            self.note("dry_run_rename", (path,))
            return None
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = f"{path}{suffix}_{stamp}"
        # Collision guard: two repairs inside the same second (or a
        # leftover archive from a previous session) must never make the
        # rename fail and be misreported as a "locked" directory.
        counter = 0
        while os.path.exists(target):
            counter += 1
            target = f"{path}{suffix}_{stamp}_{counter}"
        for _attempt in range(3):
            try:
                os.rename(path, target)
                return target
            except OSError:
                time.sleep(1.0)
        return None

    def delete_path(self, path):
        """Recursively delete a path, clearing read-only attributes first.
        Returns True on success."""
        if not os.path.exists(path):
            return True
        if self.dry_run:
            self.note("dry_run_delete", (path,))
            return True

        def _onerror(func, p, _exc):
            try:
                os.chmod(p, stat.S_IWRITE)
                func(p)
            except OSError:
                pass

        try:
            if os.path.isdir(path):
                # `onerror` is deprecated in favour of `onexc` since
                # Python 3.12 - pick the supported one (same signature).
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=_onerror)
                else:
                    shutil.rmtree(path, onerror=_onerror)
            else:
                os.chmod(path, stat.S_IWRITE)
                os.remove(path)
            return not os.path.exists(path)
        except OSError:
            return False

    def cleanup_backups(self, path, suffix=".bak"):
        """Remove leftovers from previous repair sessions:
        `<path>.bak_*` older archives - keeps the system tidy forever.
        A backup that cannot be deleted (e.g. still locked) is reported
        as a warning instead of failing silently."""
        removed = 0
        for old in glob.glob(glob.escape(path) + suffix + "_*"):
            if self.delete_path(old):
                removed += 1
            else:
                self.note("backup_delete_failed", (old,), "warn")
        return removed
