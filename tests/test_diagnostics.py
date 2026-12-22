"""Tests for read-only diagnostics, the HTML report, the CLI and the
spooler / SMB repair modules."""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.

import os
import subprocess
import tempfile
import unittest
from typing import ClassVar
from unittest import mock

import cli
import FixTool
import mcp_server
from repair_core import diagnostics, platform_info, report, smb_repair, spooler_repair
from repair_core import runner as runner_mod
from repair_core.platform_info import WindowsInfo
from repair_core.registry import REPAIRS
from repair_core.runner import CmdResult, Runner

NS = "http://schemas.microsoft.com/win/2004/08/events/event"


def _event(provider, event_id, level, data, when="2026-12-20T10:11:12.500Z"):
    items = "".join(f"<Data>{d}</Data>" for d in data)
    return (
        f"<Event xmlns='{NS}'><System><Provider Name='{provider}'/>"
        f"<EventID>{event_id}</EventID><Level>{level}</Level>"
        f"<TimeCreated SystemTime='{when}'/></System>"
        f"<EventData>{items}</EventData></Event>"
    )


class Recorder:
    """Runner stand-in that records commands and notes."""

    dry_run = False

    def __init__(self, states=None):
        self.runs, self.notes, self.modes, self.started = [], [], [], []
        self.deleted = []

    def note(self, key, params=(), level="info"):
        self.notes.append(key)

    def run(self, cmd, timeout=0, report=True, input=None):
        self.runs.append(list(cmd))
        return CmdResult(0)

    def set_start_mode(self, name, mode):
        self.modes.append((name, mode))

    def start_service(self, name, wait=15, retries=1):
        self.started.append(name)
        return True

    def stop_service(self, name, timeout=30):
        return True

    def service_state(self, name):
        return "STOPPED"

    def delete_path(self, path):
        self.deleted.append(path)
        return True


class TestEventParsing(unittest.TestCase):
    def test_parse_events_extracts_fields(self):
        xml = _event("Disk", 7, 2, ["\\Device\\Harddisk0"]) + _event("X", 1, 3, ["a"])
        events = diagnostics.parse_events(xml)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["provider"], "Disk")
        self.assertEqual(events[0]["id"], "7")
        self.assertEqual(events[0]["level"], "error")
        self.assertEqual(events[0]["time"], "2026-12-20 10:11:12 UTC")

    def test_parse_events_tolerates_garbage(self):
        self.assertEqual(diagnostics.parse_events(""), [])
        self.assertEqual(diagnostics.parse_events("<Event><broken"), [])

    def test_bugcheck_code_is_decoded(self):
        code, name, _hint = diagnostics._bugcheck_info(
            ["The bugcheck was: 0x00000133 (0x1, 0x2, 0x3, 0x4)."]
        )
        self.assertEqual((code, name), ("0x00000133", "DPC_WATCHDOG_VIOLATION"))
        self.assertEqual(diagnostics._bugcheck_info(["no code"]), (None, None, None))

    def test_crash_analysis_reports_bugchecks_and_power_loss(self):
        xml = _event(
            "Microsoft-Windows-WER-SystemErrorReporting", 1001, 2, ["0x0000009f (1)"]
        ) + _event("Microsoft-Windows-Kernel-Power", 41, 1, ["x"])
        runner = Runner(lambda *a, **k: None)
        with mock.patch.object(runner, "query", return_value=CmdResult(0, xml, "")):
            data = diagnostics.analyze_crashes(runner)
        kinds = [c["kind"] for c in data["crashes"]]
        self.assertEqual(kinds, ["bugcheck", "unexpected_shutdown"])
        self.assertEqual(data["crashes"][0]["stop_name"], "DRIVER_POWER_STATE_FAILURE")

    def test_crash_analysis_degrades_without_event_log(self):
        runner = Runner(lambda *a, **k: None)
        with mock.patch.object(
            runner, "query", return_value=CmdResult(1, "", "denied")
        ):
            data = diagnostics.analyze_crashes(runner)
        self.assertFalse(data["available"])


class TestAnalysis(unittest.TestCase):
    def test_findings_are_prioritized_and_recommend_repairs(self):
        snapshot = {
            "services": [
                {
                    "name": "Spooler",
                    "state": "STOPPED",
                    "start_type": 2,
                    "fix": "spooler",
                },
                {"name": "W32Time", "state": "STOPPED", "start_type": 4, "fix": "time"},
                {"name": "Dhcp", "state": "RUNNING", "start_type": 2, "fix": "network"},
            ],
            "disks": [{"drive": "C:\\", "free_percent": 3.0}],
            "pending_reboot": ["windows-update"],
            "uptime_days": 45,
        }
        findings = diagnostics.analyze(snapshot)
        codes = [f["code"] for f in findings]
        self.assertEqual(
            sorted(codes),
            sorted(
                [
                    "svc_not_running",
                    "svc_disabled",
                    "disk_low",
                    "pending_reboot",
                    "long_uptime",
                ]
            ),
        )
        self.assertEqual(findings[0]["severity"], "high")
        self.assertEqual(diagnostics.recommend(findings), ["spooler", "time"])

    def test_healthy_snapshot_has_no_findings(self):
        snapshot = {
            "services": [{"name": "Dhcp", "state": "RUNNING", "start_type": 2}],
            "disks": [{"drive": "C:\\", "free_percent": 60.0}],
            "pending_reboot": [],
            "uptime_days": 2,
        }
        self.assertEqual(diagnostics.analyze(snapshot), [])

    def test_event_flood_maps_provider_to_repair(self):
        events = [{"provider": "disk"}] * 9
        findings = diagnostics.analyze({"events": events})
        self.assertEqual(findings[0]["fix"], "disk")

    def test_collect_off_windows_is_safe(self):
        data = diagnostics.collect(WindowsInfo())
        self.assertFalse(data["is_windows"])
        self.assertEqual(data["services"], [])
        self.assertIn("findings", data)


class TestReadOnlyGuard(unittest.TestCase):
    def test_query_refuses_mutating_commands(self):
        runner = Runner(lambda *a, **k: None)
        with mock.patch("subprocess.run") as run:
            refused = runner.query(["sc", "stop", "Spooler"])
            runner.query(["wevtutil", "cl", "System"])
        run.assert_not_called()
        self.assertIsNone(refused.rc)

    def test_wevtutil_query_is_read_only_but_clear_is_not(self):
        self.assertTrue(runner_mod.is_read_only(["wevtutil", "qe", "System"]))
        self.assertFalse(runner_mod.is_read_only(["wevtutil", "cl", "System"]))
        self.assertFalse(runner_mod.is_read_only(["wevtutil", "sl", "System"]))

    def test_bookmark_saving_and_powershell_chaining_are_not_read_only(self):
        self.assertFalse(
            runner_mod.is_read_only(["wevtutil", "qe", "System", "/sbm:C:\\x"])
        )
        for script in (
            "Get-PhysicalDisk; [IO.File]::Delete('x')",
            "Get-PhysicalDisk | rm x",
            "Get-PhysicalDisk > out.txt",
        ):
            self.assertFalse(
                runner_mod.is_read_only(["powershell", "-Command", script]), script
            )
        self.assertTrue(
            runner_mod.is_read_only(
                [
                    "powershell",
                    "-Command",
                    "Get-PhysicalDisk | ForEach-Object { $_.FriendlyName }",
                ]
            )
        )

    def test_wevtutil_is_pinned_to_system32(self):
        with (
            mock.patch.object(platform_info, "IS_WINDOWS", True),
            mock.patch.object(platform_info, "systemroot", return_value="Z:\\Win"),
        ):
            self.assertTrue(platform_info.system_exe("wevtutil").startswith("Z:\\Win"))
            self.assertTrue(platform_info.system_exe("nbtstat").startswith("Z:\\Win"))


class TestSpoolerAndSmb(unittest.TestCase):
    def test_spooler_removes_only_job_files(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("00001.SPL", "00001.SHD", "keep.txt"):
                open(os.path.join(folder, name), "w").close()
            os.mkdir(os.path.join(folder, "sub.spl"))
            rec = Recorder()
            with (
                mock.patch.object(spooler_repair, "service_exists", return_value=True),
                mock.patch.object(spooler_repair, "_queue_dir", return_value=folder),
            ):
                spooler_repair.repair(rec)
        names = sorted(os.path.basename(p) for p in rec.deleted)
        self.assertEqual(names, ["00001.SHD", "00001.SPL"])
        self.assertEqual(rec.modes, [("Spooler", "auto")])
        self.assertEqual(rec.started, ["Spooler"])

    def test_spooler_leaves_queue_when_service_will_not_stop(self):
        rec = Recorder()
        rec.stop_service = lambda *a, **k: False
        with mock.patch.object(spooler_repair, "service_exists", return_value=True):
            spooler_repair.repair(rec)
        self.assertEqual(rec.deleted, [])
        self.assertIn("spool_stop_failed", rec.notes)

    def test_spooler_leaves_queue_when_state_is_not_confirmed_stopped(self):
        rec = Recorder()
        rec.service_state = lambda name: None
        with (
            mock.patch.object(spooler_repair, "service_exists", return_value=True),
            mock.patch.object(spooler_repair, "_queue_dir", return_value="x"),
        ):
            spooler_repair.repair(rec)
        self.assertEqual(rec.deleted, [])
        self.assertIn("spool_stop_failed", rec.notes)

    def test_disabled_services_are_not_re_enabled(self):
        rec = Recorder()
        with (
            mock.patch.object(spooler_repair, "service_exists", return_value=True),
            mock.patch.object(smb_repair, "service_exists", return_value=True),
            mock.patch.object(spooler_repair, "service_start_type", return_value=4),
            mock.patch.object(smb_repair, "service_start_type", return_value=4),
        ):
            spooler_repair.repair(rec)
            smb_repair.repair(rec)
        self.assertEqual((rec.modes, rec.started, rec.deleted), ([], [], []))
        self.assertIn("spool_disabled", rec.notes)
        self.assertEqual(rec.notes.count("smb_disabled"), 3)

    def test_spooler_skipped_when_not_installed(self):
        rec = Recorder()
        with mock.patch.object(spooler_repair, "service_exists", return_value=False):
            spooler_repair.repair(rec)
        self.assertEqual(rec.notes, ["spool_missing"])

    def test_smb_uses_only_cache_commands_and_stock_modes(self):
        rec = Recorder()
        with mock.patch.object(smb_repair, "service_exists", return_value=True):
            smb_repair.repair(rec)
        self.assertEqual(rec.runs, [["nbtstat", "-R"], ["ipconfig", "/flushdns"]])
        self.assertEqual(
            rec.modes,
            [
                ("LanmanWorkstation", "auto"),
                ("LanmanServer", "auto"),
                ("lmhosts", "demand"),
            ],
        )
        self.assertEqual(rec.started, ["LanmanWorkstation", "LanmanServer"])

    def test_preview_of_new_repairs_only_runs_read_only_commands(self):
        events = []
        runner = Runner(lambda k, p, r, lv: events.append(k), dry_run=True)
        launched = []

        def fake_run(argv, **_kw):
            launched.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with tempfile.TemporaryDirectory() as folder:
            job = os.path.join(folder, "1.SPL")
            open(job, "w").close()
            with (
                mock.patch("subprocess.run", side_effect=fake_run),
                mock.patch("time.sleep"),
                mock.patch.object(runner, "service_state", return_value="RUNNING"),
                mock.patch.object(spooler_repair, "service_exists", return_value=True),
                mock.patch.object(smb_repair, "service_exists", return_value=True),
                mock.patch.object(spooler_repair, "_queue_dir", return_value=folder),
            ):
                spooler_repair.repair(runner)
                smb_repair.repair(runner)
            self.assertTrue(os.path.exists(job))
        for argv in launched:
            self.assertTrue(runner_mod.is_read_only(argv), argv)
        self.assertIn("dry_run_delete", events)


class TestAnalysisAccuracy(unittest.TestCase):
    def test_routine_pending_rename_is_low_severity(self):
        only = diagnostics.analyze({"pending_reboot": ["pending-file-rename"]})
        mixed = diagnostics.analyze({"pending_reboot": ["windows-update"]})
        self.assertEqual(only[0]["severity"], "low")
        self.assertEqual(mixed[0]["severity"], "medium")

    def test_unreadable_service_state_is_not_a_failure(self):
        snapshot = {
            "services": [
                {
                    "name": "Spooler",
                    "state": "UNKNOWN",
                    "start_type": 2,
                    "fix": "spooler",
                }
            ]
        }
        self.assertEqual(diagnostics.analyze(snapshot), [])

    def test_crash_query_is_limited_to_the_last_week(self):
        seen = []
        runner = Runner(lambda *a, **k: None)
        runner.query = lambda cmd, timeout=60: seen.append(cmd) or CmdResult(0, "")
        diagnostics.analyze_crashes(runner)
        self.assertIn("604800000", " ".join(seen[0]))


class TestReport(unittest.TestCase):
    DATA: ClassVar[dict] = {
        "generated": "2026-12-22 10:00:00",
        "system": "Windows 11 <b>LTSC</b>",
        "pending_reboot": [],
        "findings": [
            {
                "severity": "high",
                "code": "x",
                "en": "<script>alert(1)</script>",
                "ar": "نص",
                "fix": "network",
            }
        ],
        "recommended_repairs": ["network"],
        "services": [{"name": "Dhcp", "state": "RUNNING"}],
        "disks": [
            {"drive": "C:\\", "free_gb": 10, "total_gb": 100, "free_percent": 10}
        ],
        "events": None,
        "crashes": [],
        "minidumps": [],
    }

    def test_output_is_escaped_and_self_contained(self):
        page = report.render_html(self.DATA, "EN", ["line <x>"])
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("&lt;b&gt;LTSC", page)
        self.assertIn("line &lt;x&gt;", page)
        self.assertNotIn("http://", page.replace("http-equiv", ""))

    def test_arabic_report_is_rtl(self):
        page = report.render_html(self.DATA, "AR")
        self.assertIn('dir="rtl"', page)
        self.assertIn("نص", page)

    def test_label_tables_stay_in_sync(self):
        self.assertEqual(set(report.LABELS["AR"]), set(report.LABELS["EN"]))
        self.assertEqual(set(report.REPAIR_NAMES["AR"]), set(report.REPAIR_NAMES["EN"]))
        self.assertEqual(set(report.REPAIR_NAMES["EN"]), set(REPAIRS))

    def test_save_report_writes_atomically(self):
        with tempfile.TemporaryDirectory() as folder:
            path = report.save_report("<html></html>", os.path.join(folder, "r.html"))
            self.assertEqual(os.listdir(folder), ["r.html"])
            self.assertTrue(path.endswith("r.html"))
        self.assertIsNone(report.save_report("x", os.path.join(folder, "no", "r.html")))


class TestCli(unittest.TestCase):
    def _windows(self):
        info = WindowsInfo()
        info.available = True
        return mock.patch.object(cli.platform_info, "detect", return_value=info)

    def test_real_repair_needs_confirmation_then_admin(self):
        with self._windows():
            self.assertEqual(cli.main(["repair", "time"]), cli.EXIT_CONFIRM)
            with mock.patch.object(cli, "_is_admin", return_value=False):
                self.assertEqual(cli.main(["repair", "time", "--yes"]), cli.EXIT_ADMIN)

    def test_dry_run_needs_no_privileges_and_calls_module(self):
        module = mock.Mock()
        fake = {"time": (module, "time_start", "time_end")}
        with (
            self._windows(),
            mock.patch.object(cli, "REPAIRS", fake),
            mock.patch.object(cli, "_is_admin", return_value=False),
            mock.patch.object(cli, "_out"),
        ):
            rc = cli.main(["repair", "time", "--dry-run"])
        self.assertEqual(rc, cli.EXIT_OK)
        module.repair.assert_called_once()
        self.assertTrue(module.repair.call_args[0][0].dry_run)

    def test_unsupported_platform_and_unknown_name(self):
        with mock.patch.object(cli.platform_info, "detect", return_value=WindowsInfo()):
            self.assertEqual(
                cli.main(["repair", "time", "--dry-run"]), cli.EXIT_PLATFORM
            )
        with self.assertRaises(SystemExit) as caught:
            cli.main(["repair", "nonsense"])
        self.assertEqual(caught.exception.code, 2)

    def test_lang_is_accepted_after_the_subcommand(self):
        args = cli.build_parser().parse_args(["report", "--lang", "AR"])
        self.assertEqual(args.lang, "AR")

    def test_json_crash_check_keeps_failure_exit_code(self):
        unavailable = {"available": False, "crashes": [], "minidumps": []}
        with (
            mock.patch.object(cli, "_out"),
            mock.patch.object(
                cli.diagnostics, "analyze_crashes", return_value=unavailable
            ),
        ):
            self.assertEqual(cli.main(["crashes", "--json"]), cli.EXIT_FAIL)

    def test_restore_point_once_and_warning_fails_the_run(self):
        calls = []

        class Mod:
            @staticmethod
            def repair(runner, info=None):
                runner.note("cmd_failed", (1, "x"), "warn")
                return {"reboot_required": False}

        fake = {
            "time": (Mod, "time_start", "time_end"),
            "smb": (Mod, "smb_start", "smb_end"),
        }
        with (
            mock.patch.object(cli, "REPAIRS", fake),
            mock.patch.object(cli, "_is_admin", return_value=True),
            mock.patch.object(cli, "_out"),
            mock.patch.object(
                cli.platform_info, "detect", return_value=mock.Mock(available=True)
            ),
            mock.patch.object(
                cli.restore_point, "create", side_effect=lambda r: calls.append(1)
            ),
        ):
            code = cli.main(["repair", "time", "smb", "--yes", "--restore-point"])
        self.assertEqual((len(calls), code), (1, cli.EXIT_FAIL))

    def test_report_command_writes_file(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "out.html")
            with mock.patch.object(cli, "_out"):
                self.assertEqual(cli.main(["report", "--output", target]), cli.EXIT_OK)
            self.assertTrue(os.path.getsize(target) > 500)


class TestWiring(unittest.TestCase):
    def test_gui_and_registry_cover_the_same_modules(self):
        gui = {m for m, _s, _e in FixTool.WindowsRepairApp.OPERATIONS.values()}
        self.assertEqual(gui, {m for m, _s, _e in REPAIRS.values()})

    def test_mcp_exposes_new_tools_with_schemas(self):
        schemas = {
            s["function"]["name"]: s["function"] for s in mcp_server.dump_schemas()
        }
        for name in (
            "run_spooler_repair",
            "run_smb_repair",
            "diagnose_system",
            "analyze_crashes",
        ):
            self.assertIn(name, schemas)
        self.assertIn(
            "dry_run", schemas["run_spooler_repair"]["parameters"]["properties"]
        )
        self.assertNotIn(
            "confirm", schemas["diagnose_system"]["parameters"]["properties"]
        )

    def test_mcp_diagnostics_never_raise_off_windows(self):
        with mock.patch.object(
            mcp_server.platform_info, "detect", return_value=WindowsInfo()
        ):
            result = mcp_server._diagnose_system()
        self.assertEqual(result["status"], "blocked")
        with (
            mock.patch.object(mcp_server.platform_info, "detect") as detect,
            mock.patch.object(
                mcp_server.diagnostics, "collect", side_effect=OSError("x")
            ),
        ):
            detect.return_value.available = True
            self.assertEqual(mcp_server._diagnose_system()["status"], "failed")


if __name__ == "__main__":
    unittest.main()
