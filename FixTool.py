"""
Project:  Windows Repair Tool (LTSC + all Windows 10/11 editions)
GUI:      CustomTkinter front-end. All repair logic lives in repair_core.

Boot sequence:
  1. Platform guard (Windows only, graceful message otherwise).
  2. UAC elevation with correct argv quoting (v1 lost quoting and died
     silently when the user declined the prompt).
  3. DPI awareness for crisp rendering on scaled displays.
  4. GUI with race-free operation dispatch: one operation at a time,
     buttons disabled while running, live streaming log.
"""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.
# Commercial redistribution, resale, and sublicensing require written permission.

import ctypes
import os
import subprocess
import sys
import threading
import time
from typing import ClassVar

from repair_core import __version__ as CORE_VERSION

# ---------------------------------------------------------------------------
# Core engine (platform-independent and unit-testable without Windows)
# ---------------------------------------------------------------------------
from repair_core import (
    diagnostics,
    disk_repair,
    network_repair,
    platform_info,
    report,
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

# ---------------------------------------------------------------------------
# Boot helpers (no customtkinter dependency - usable pre-GUI)
# ---------------------------------------------------------------------------


def _is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:  # noqa: BLE001
        return False


def _message_box(text, caption, kind="error"):
    """Native Win32 message box - works before/without any GUI toolkit."""
    try:
        icon = 0x40 if kind == "info" else 0x10
        ctypes.windll.user32.MessageBoxW(0, text, caption, icon)
    except Exception:  # noqa: BLE001, S110
        pass


def _relaunch_elevated():
    """Relaunch the current process elevated (UAC). Returns a value
    greater than 32 on success (ShellExecuteW convention), 0 on failure."""
    if getattr(sys, "frozen", False):
        # PyInstaller exe: the executable IS the program.
        params = subprocess.list2cmdline(sys.argv[1:])
    else:
        # Dev mode: python.exe "<script.py>" <args...> - properly quoted.
        params = subprocess.list2cmdline(sys.argv)
    try:
        shell32 = ctypes.windll.shell32
        # Explicit prototypes: ShellExecuteW returns HINSTANCE, which is
        # POINTER-SIZED - with ctypes' default 32-bit c_int restype the
        # value can be truncated on 64-bit Windows.
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        shell32.ShellExecuteW.argtypes = [
            ctypes.c_void_p,  # hwnd
            ctypes.c_wchar_p,  # lpVerb
            ctypes.c_wchar_p,  # lpFile
            ctypes.c_wchar_p,  # lpParameters
            ctypes.c_wchar_p,  # lpDirectory
            ctypes.c_int,  # nShowCmd
        ]
        ret = shell32.ShellExecuteW(
            None, "runas", sys.executable, params or None, None, 1
        )
        return 0 if ret is None else int(ret)
    except Exception:  # noqa: BLE001
        return 0


def _enable_dpi_awareness():
    """Crisp text on high-DPI displays.

    Deliberately SYSTEM-DPI-aware (SetProcessDPIAware) and NOT
    Per-Monitor-V2: Tk 8.6 does not handle WM_DPICHANGED, so PMv2 would
    leave the window unscaled after a monitor change (blurry/wrong
    sizing). System-aware + CustomTkinter's internal scaling detection
    gives the sharpest RELIABLE rendering on every supported build.
    Do not "upgrade" this to PMv2 without changing the GUI toolkit."""
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001, S110
        pass


def _try_load_gui():
    """Load the GUI only on Windows, regardless of installed packages."""
    if os.name != "nt":
        return None
    try:
        import customtkinter as ctk

        return ctk
    except ImportError:
        ar = strings_mod.STRINGS["AR"]
        _message_box(ar["err_ctk_msg"], ar["err_ctk_title"])
        return None


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


class WindowsRepairApp:
    """Composition root: wires the GUI to the repair_core engine."""

    # operation id -> (module, start-key, end-key)
    OPERATIONS: ClassVar[dict] = {
        "net": (network_repair, "net_start", "net_end"),
        "upd": (update_repair, "upd_start", "upd_end"),
        "time": (time_repair, "time_start", "time_end"),
        "sys": (system_repair, "sys_start", "sys_end"),
        "disk": (disk_repair, "disk_start", "disk_end"),
        "spool": (spooler_repair, "spool_start", "spool_end"),
        "smb": (smb_repair, "smb_start", "smb_end"),
    }

    def __init__(self, ctk):
        self.ctk = ctk
        self.lang = "AR"
        self.info = platform_info.detect()
        self.log = EventLog()
        self.runner = Runner(on_event=self._on_core_event)
        self._busy_lock = threading.Lock()
        self._rendered_count = -1

        ctk.set_appearance_mode("Dark")
        ctk.set_default_color_theme("blue")

        self.root = ctk.CTk()
        self._apply_window_icon()
        self._build_ui()
        self.log.add("start_msg")
        self.log.add(raw=self.info.summary())
        self._refresh(force=True)
        self.root.after(250, self._poll_log)

    # ------------------------------------------------------------------ core
    @property
    def s(self):
        return strings_mod.STRINGS[self.lang]

    def _window_title(self):
        """Window title carries the release version (single source of
        truth: repair_core.__version__)."""
        return "{} v{}".format(self.s["title_win"], CORE_VERSION)

    def _on_core_event(self, key, params, raw, level):
        """Runner callback - executes on worker threads. Only appends to
        the in-memory log; every GUI/file touch happens on the main
        thread inside _poll_log (thread-safe by construction)."""
        self.log.add(key=key, params=params, raw=raw, level=level)

    # -------------------------------------------------------------------- ui
    def _apply_window_icon(self):
        """Icon lookup order: PyInstaller bundle (sys._MEIPASS, populated
        by the spec's datas) -> script directory -> skip silently."""
        candidates = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(os.path.join(meipass, "app_icon.ico"))
        candidates.append(
            os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "app_icon.ico")
        )
        for icon in candidates:
            if os.path.isfile(icon):
                try:
                    self.root.iconbitmap(icon)
                except Exception:  # noqa: BLE001, S110
                    pass
                return

    def _build_ui(self):
        s = self.s
        ctk = self.ctk
        self.root.title(self._window_title())
        width, height = 1040, 800
        try:  # never taller than the screen (e.g. 768 px laptops)
            height = min(height, self.root.winfo_screenheight() - 80)
        except Exception:  # noqa: BLE001, S110 - mock/headless roots
            pass
        self.root.geometry(f"{width}x{max(height, 600)}")
        self.root.resizable(False, False)

        # ---- header banner ----
        self.header_frame = ctk.CTkFrame(self.root, corner_radius=0, fg_color="#161B26")
        self.header_frame.pack(fill="x")
        self.title_label = ctk.CTkLabel(
            self.header_frame,
            text=s["header"],
            font=ctk.CTkFont(family="Segoe UI", size=26, weight="bold"),
            text_color="#61AFEF",
        )
        self.title_label.pack(pady=(16, 2))
        self.subtitle_label = ctk.CTkLabel(
            self.header_frame,
            text=s["subheader"],
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color="#ABB2BF",
        )
        self.subtitle_label.pack(pady=(0, 2))
        self.sysinfo_label = ctk.CTkLabel(
            self.header_frame,
            text=s["sys_lbl"].format(self.info.summary()),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color="#98C379",
        )
        self.sysinfo_label.pack(pady=(0, 14))

        # ---- status bar (packed first so it stays pinned to the bottom) ----
        self.status_label = ctk.CTkLabel(
            self.root,
            text=s["status_ready"],
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color="#98C379",
            anchor=s["anchor"],
        )
        self.status_label.pack(side="bottom", fill="x", padx=24, pady=(0, 10))

        # ---- action panel ----
        self.button_frame = ctk.CTkFrame(
            self.root, width=300, corner_radius=14, fg_color="#232A38"
        )
        self.button_frame.pack_propagate(False)

        def section(key):
            label = ctk.CTkLabel(
                self.button_frame,
                text=s[key],
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color="#7F8AA3",
                anchor="w",
            )
            self._section_labels[key] = label
            return label

        def make_button(text, color, hover, text_color, cmd):
            return ctk.CTkButton(
                self.button_frame,
                text=text,
                fg_color=color,
                hover_color=hover,
                text_color=text_color,
                font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                height=30,
                corner_radius=8,
                command=cmd,
            )

        self._section_labels = {}
        dark = "#1E1E1E"
        self.btn_net = make_button(
            s["btn_net"], "#98C379", "#7CB342", dark, lambda: self._run_operation("net")
        )
        self.btn_upd = make_button(
            s["btn_upd"], "#E5C07B", "#D1A139", dark, lambda: self._run_operation("upd")
        )
        self.btn_time = make_button(
            s["btn_time"],
            "#61AFEF",
            "#4B96DB",
            dark,
            lambda: self._run_operation("time"),
        )
        self.btn_sys = make_button(
            s["btn_sys"], "#C678DD", "#A85BD3", dark, lambda: self._run_operation("sys")
        )
        self.btn_disk = make_button(
            s["btn_disk"],
            "#56B6C2",
            "#3E999F",
            dark,
            lambda: self._run_operation("disk"),
        )
        self.btn_spool = make_button(
            s["btn_spool"],
            "#D19A66",
            "#BC8450",
            dark,
            lambda: self._run_operation("spool"),
        )
        self.btn_smb = make_button(
            s["btn_smb"], "#8FBCBB", "#78A5A4", dark, lambda: self._run_operation("smb")
        )
        self.btn_diag = make_button(
            s["btn_diag"],
            "#3B4252",
            "#4C566A",
            "#FFFFFF",
            lambda: self._run_tool(False),
        )
        self.btn_report = make_button(
            s["btn_report"],
            "#3B4252",
            "#4C566A",
            "#FFFFFF",
            lambda: self._run_tool(True),
        )
        self.chk_dry_run = ctk.CTkCheckBox(
            self.button_frame, text=s["chk_dry_run"], font=self._small_font()
        )
        self.chk_restore = ctk.CTkCheckBox(
            self.button_frame, text=s["chk_restore"], font=self._small_font()
        )
        self.btn_reboot = make_button(
            s["btn_reboot"], "#E06C75", "#D32F2F", "#FFFFFF", self.show_reboot_window
        )
        self.btn_lang = make_button(
            s["lang_btn"], "#4B5263", "#5C6370", "#FFFFFF", self.toggle_language
        )

        pad = {"padx": 16, "fill": "x"}
        section("sec_repairs").pack(pady=(12, 0), **pad)
        for btn in (
            self.btn_net,
            self.btn_upd,
            self.btn_time,
            self.btn_sys,
            self.btn_disk,
            self.btn_spool,
            self.btn_smb,
        ):
            btn.pack(pady=(4, 0), **pad)
        section("sec_tools").pack(pady=(10, 0), **pad)
        self.btn_diag.pack(pady=(4, 0), **pad)
        self.btn_report.pack(pady=(4, 0), **pad)
        section("sec_options").pack(pady=(10, 0), **pad)
        self.chk_dry_run.pack(pady=(6, 0), padx=18, anchor="w")
        self.chk_restore.pack(pady=(6, 0), padx=18, anchor="w")
        self.btn_lang.pack(pady=(12, 0), **pad)
        self.btn_reboot.pack(pady=(6, 10), **pad)

        self._action_buttons = [
            self.btn_net,
            self.btn_upd,
            self.btn_time,
            self.btn_sys,
            self.btn_disk,
            self.btn_spool,
            self.btn_smb,
            self.btn_diag,
            self.btn_report,
            self.chk_dry_run,
            self.chk_restore,
        ]

        # ---- log panel ----
        self.log_frame = ctk.CTkFrame(self.root, corner_radius=14, fg_color="#232A38")
        self.log_label = ctk.CTkLabel(
            self.log_frame,
            text=s["log_lbl"],
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        )
        self.log_label.pack(anchor=s["anchor"], padx=15, pady=8)

        self.log_text = ctk.CTkTextbox(
            self.log_frame,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#141821",
            text_color="#C8CFDD",
            corner_radius=10,
            wrap="word",
        )
        self.log_text.pack(fill="both", expand=True, padx=15, pady=(0, 12))
        self.log_text.configure(state="disabled")

        self._apply_layout_direction()

    # ------------------------------------------------------- layout / i18n
    def _apply_layout_direction(self):
        """Mirror the whole layout (RTL for Arabic, LTR for English)."""
        s = self.s
        self.button_frame.pack_forget()
        self.log_frame.pack_forget()
        self.button_frame.pack(side=s["side_btn"], fill="y", padx=(20, 10), pady=14)
        self.log_frame.pack(
            side=s["side_log"], fill="both", expand=True, padx=(10, 20), pady=14
        )
        self.log_text.configure(state="normal")
        self.log_text.tag_config("align", justify=s["justify"])
        self.log_text.configure(state="disabled")

    def toggle_language(self):
        """Instant AR/EN switch, including retroactive log translation."""
        self.lang = "EN" if self.lang == "AR" else "AR"
        s = self.s
        self.root.title(self._window_title())
        self.title_label.configure(text=s["header"])
        self.subtitle_label.configure(text=s["subheader"])
        self.sysinfo_label.configure(text=s["sys_lbl"].format(self.info.summary()))
        self.btn_net.configure(text=s["btn_net"])
        self.btn_upd.configure(text=s["btn_upd"])
        self.btn_time.configure(text=s["btn_time"])
        self.btn_sys.configure(text=s["btn_sys"])
        self.btn_disk.configure(text=s["btn_disk"])
        self.btn_spool.configure(text=s["btn_spool"])
        self.btn_smb.configure(text=s["btn_smb"])
        self.btn_diag.configure(text=s["btn_diag"])
        self.btn_report.configure(text=s["btn_report"])
        for key, label in self._section_labels.items():
            label.configure(text=s[key])
        self.btn_reboot.configure(text=s["btn_reboot"])
        self.chk_dry_run.configure(text=s["chk_dry_run"])
        self.chk_restore.configure(text=s["chk_restore"])
        self.btn_lang.configure(text=s["lang_btn"])
        # Preserve the busy state across the language switch (the text
        # must translate without resetting the visual state).
        busy = self._busy_lock.locked()
        self.status_label.configure(
            text=s["status_busy"] if busy else s["status_ready"],
            text_color="#E5C07B" if busy else "#98C379",
            anchor=s["anchor"],
        )
        # Re-apply the pack anchor: pack options are NOT updated by
        # configure(), so without this the log caption would keep its old
        # RTL/LTR alignment after a language switch (mirroring bug).
        self.log_label.pack_forget()
        self.log_label.configure(text=s["log_lbl"])
        self.log_label.pack(anchor=s["anchor"], padx=15, pady=5)
        self._apply_layout_direction()
        self._refresh(force=True)

    # ------------------------------------------------------------- log loop
    def _poll_log(self):
        """Main-thread pump (the ONLY place that touches Tk widgets):
        repaints the log when workers appended entries, applies pending
        busy-state transitions, and mirrors the log to disk. An exception
        in one cycle must never kill the pump."""
        try:
            if getattr(self, "_pending_busy_off", False):
                self._pending_busy_off = False
                self._set_busy(False)
            self._refresh()
        except Exception:  # noqa: BLE001, S110
            pass
        finally:
            try:
                self.root.after(250, self._poll_log)
            except Exception:  # noqa: BLE001, S110
                # Window already destroyed - nothing left to pump.
                pass

    def _refresh(self, force=False):
        entries = self.log.entries[:]  # snapshot: workers append concurrently
        if (
            not force
            and self.lang == getattr(self, "_rendered_lang", None)
            and len(entries) >= self._rendered_count
        ):
            # Append-only fast path: re-inserting the whole history on
            # every poll is O(n^2) while DISM/CHKDSK stream output.
            new_entries = entries[self._rendered_count :]
            if not new_entries:
                return
            self._append_log_lines(self.log.render(self.s, new_entries))
        else:
            # Language change or explicit refresh: full translated redraw.
            self._replace_log_lines(self.log.render(self.s, entries))

        self._rendered_count = len(entries)
        self._rendered_lang = self.lang
        # Throttled disk mirror (max once per 2s) so DISM's streamed
        # output cannot cause a write storm.
        now = time.monotonic()
        if force or now - getattr(self, "_last_save", 0.0) >= 2.0:
            self._last_save = now
            self.log.save(self.s)  # best-effort, never raises

    def _append_log_lines(self, lines):
        if not lines:
            return
        self.log_text.configure(state="normal")
        for line in lines:
            self.log_text.insert("end", line + "\n", "align")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _replace_log_lines(self, lines):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        for line in lines:
            self.log_text.insert("end", line + "\n", "align")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------ operations
    def _small_font(self):
        return self.ctk.CTkFont(family="Segoe UI", size=11)

    def _set_busy(self, busy):
        state = "disabled" if busy else "normal"
        for btn in self._action_buttons:
            btn.configure(state=state)
        # The reboot button is ALSO gated: rebooting mid-repair (e.g.
        # while an archive rename is in flight) must not be possible.
        self.btn_reboot.configure(state=state)
        # Switching language mid-operation would mix both languages in the log.
        self.btn_lang.configure(state=state)
        self.status_label.configure(
            text=self.s["status_busy"] if busy else self.s["status_ready"],
            text_color="#E5C07B" if busy else "#98C379",
        )

    def _run_operation(self, op_id):
        """Race-free dispatch: a non-blocking lock guarantees only one
        repair runs at a time; the GUI stays responsive via the poller."""
        module, start_key, end_key = self.OPERATIONS[op_id]
        if not self._busy_lock.acquire(blocking=False):
            return
        self._set_busy(True)
        dry_run = bool(self.chk_dry_run.get())
        want_restore = bool(self.chk_restore.get()) and not dry_run
        self.runner.dry_run = dry_run
        if dry_run:
            self.log.add("dry_run_banner")
        self.log.add(start_key)

        def work():
            result = {}
            try:
                if want_restore:
                    restore_point.create(self.runner)
                result = module.repair(self.runner, self.info) or {}
            except Exception as exc:  # noqa: BLE001 - log worker failure and keep UI responsive
                self.log.add("err_generic", (str(exc),), level="warn")
            finally:
                self.log.add("dry_run_end" if dry_run else end_key)
                if result.get("reboot_required") and not dry_run:
                    self.log.add("reboot_required_note")
                self._busy_lock.release()
                # Never call Tk from a worker thread: the main-thread
                # poller consumes this flag within 250 ms.
                self._pending_busy_off = True

        threading.Thread(target=work, daemon=True).start()

    def _run_tool(self, make_report):
        """Read-only scan (optionally exported as an HTML report). Shares
        the single-operation lock with the repairs."""
        if not self._busy_lock.acquire(blocking=False):
            return
        self._set_busy(True)
        self.log.add("diag_start")
        lang, strings = self.lang, self.s  # fixed for the whole scan

        def work():
            try:
                started = time.time()
                data = diagnostics.collect(self.info)
                self.log.add(
                    "diag_summary",
                    (
                        len(data.get("services") or []),
                        len(data.get("disks") or []),
                        len(data.get("events") or []),
                        len(data.get("crashes") or []),
                        f"{time.time() - started:.1f}",
                    ),
                )
                findings = data.get("findings") or []
                notes = data.get("notes") or []
                for item in findings:
                    level = "warn" if item["severity"] in ("high", "medium") else "info"
                    self.log.add(
                        "diag_finding",
                        (item["severity"].upper(), item[lang.lower()]),
                        level=level,
                    )
                for note in notes:
                    self.log.add("diag_note", (note,), level="warn")
                if not findings and not notes:
                    self.log.add("diag_clean")
                if data.get("recommended_repairs"):
                    names = report.REPAIR_NAMES[lang]
                    self.log.add(
                        "diag_recommend",
                        (
                            ", ".join(
                                names.get(r, r) for r in data["recommended_repairs"]
                            ),
                        ),
                    )
                self.log.add("diag_done", (len(findings),))
                if make_report:
                    page = report.render_html(
                        data, lang, self.log.render(strings, self.log.entries[:])
                    )
                    path = report.save_report(page)
                    if path:
                        self.log.add("report_saved", (path,))
                        opener = getattr(os, "startfile", None)
                        if opener:
                            try:
                                opener(path)
                            except OSError:
                                pass
                    else:
                        self.log.add("report_failed", level="warn")
            except Exception as exc:  # noqa: BLE001 - keep the UI responsive
                self.log.add("diag_failed", (str(exc),), level="warn")
            finally:
                self._busy_lock.release()
                self._pending_busy_off = True

        threading.Thread(target=work, daemon=True).start()

    # ---------------------------------------------------------------- reboot
    def show_reboot_window(self):
        if self._busy_lock.locked():
            return  # an operation is in flight; rebooting now is unsafe
        s = self.s
        win = self.ctk.CTkToplevel(self.root)
        win.title(s["reboot_title"])
        win.geometry("420x190")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        try:
            # A Toplevel that is not viewable yet rejects grab_set() with
            # TclError on real Tk. Best-effort: the dialog still works
            # without a grab, so never let this abort the callback.
            win.update_idletasks()
            win.grab_set()
        except Exception:  # noqa: BLE001, S110
            pass

        lbl = self.ctk.CTkLabel(
            win,
            text=s["reboot_msg"],
            font=self.ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
        )
        lbl.pack(pady=20)

        frame = self.ctk.CTkFrame(win, fg_color="transparent")
        frame.pack(pady=10)

        def do_reboot():
            win.destroy()
            try:
                result = subprocess.run(
                    [system_exe("shutdown"), "/r", "/t", "0", "/f"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                self.log.add("reboot_failed", (str(exc),), level="warn")
                return
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                if detail:
                    detail = detail.splitlines()[0][:160]
                else:
                    detail = f"exit code {result.returncode}"
                self.log.add("reboot_failed", (detail,), level="warn")

        self.ctk.CTkButton(
            frame,
            text=s["reboot_yes"],
            fg_color="#E06C75",
            hover_color="#D32F2F",
            width=140,
            command=do_reboot,
        ).grid(row=0, column=0, padx=10)
        self.ctk.CTkButton(
            frame,
            text=s["reboot_no"],
            fg_color="#4B5263",
            hover_color="#5C6370",
            width=140,
            command=win.destroy,
        ).grid(row=0, column=1, padx=10)

    def run(self):
        self.root.mainloop()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    # 1. Platform guard (dev/CI sandbox friendly) - localized message.
    if os.name != "nt":
        ar = strings_mod.STRINGS["AR"]
        sys.stderr.write(ar["err_unsupported_msg"] + "\n")
        return 1

    # 2. UAC elevation (correct quoting + graceful decline handling).
    if not _is_admin():
        ret = _relaunch_elevated()
        if ret <= 32:
            _message_box(
                strings_mod.STRINGS["AR"]["err_admin_msg"],
                strings_mod.STRINGS["AR"]["err_admin_title"],
            )
            return 1
        return 0  # elevated copy is starting; this instance steps aside.

    # 3. DPI awareness before any widget is created.
    _enable_dpi_awareness()

    # 4. GUI.
    ctk = _try_load_gui()
    if ctk is None:
        return 1
    try:
        app = WindowsRepairApp(ctk)
        app.run()
    except Exception as exc:  # noqa: BLE001 - show startup failure to the user
        _message_box(
            strings_mod.STRINGS["AR"]["err_generic"].format(exc),
            "Windows Repair Tool",
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
