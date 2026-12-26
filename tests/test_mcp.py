"""Regression tests for MCP integration using the real WindowsInfo type."""

# Copyright (c) 2026 alm6iri. All rights reserved.
# Use is governed by the Personal and Internal Use License in LICENSE.

import json
import unittest
from unittest import mock

import mcp_server
from repair_core.platform_info import WindowsInfo


class TestMCPIntegration(unittest.TestCase):
    def test_detection_is_json_serializable(self):
        info = WindowsInfo()
        with mock.patch.object(mcp_server.platform_info, "detect", return_value=info):
            result = mcp_server._detect_platform()
        self.assertEqual(result["status"], "success")
        self.assertFalse(result["details"]["is_windows"])
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_repair_receives_real_info_and_emits_events(self):
        info = WindowsInfo()
        info.available = True
        module = mock.Mock()
        with (
            mock.patch.object(mcp_server.platform_info, "detect", return_value=info),
            mock.patch.object(mcp_server, "_is_admin", return_value=True),
        ):
            result = mcp_server._run_repair_tool(
                "run_network_repair", module, "net_start", "net_end"
            )
        self.assertEqual(result["status"], "success")
        self.assertEqual(len(result["events"]), 2)
        module.repair.assert_called_once()
        self.assertIs(module.repair.call_args.args[1], info)
        self.assertFalse(mcp_server._LOCK.locked())

    def test_warning_events_are_not_reported_as_plain_success(self):
        info = WindowsInfo()
        info.available = True
        module = mock.Mock()
        module.repair.side_effect = lambda runner, _i: (
            runner.note("cmd_timeout", ("x", 1), "warn") or {"reboot_required": False}
        )
        with (
            mock.patch.object(mcp_server.platform_info, "detect", return_value=info),
            mock.patch.object(mcp_server, "_is_admin", return_value=True),
        ):
            result = mcp_server._run_repair_tool(
                "run_update_repair", module, "net_start", "net_end"
            )
        self.assertEqual(result["status"], "completed_with_warnings")
        self.assertFalse(result["reboot_recommended"])

    def test_disk_reboot_recommendation_follows_the_module_result(self):
        info = WindowsInfo()
        info.available = True
        flags = []
        for required in (False, True):
            module = mock.Mock()
            module.repair.return_value = {"reboot_required": required}
            with (
                mock.patch.object(
                    mcp_server.platform_info, "detect", return_value=info
                ),
                mock.patch.object(mcp_server, "_is_admin", return_value=True),
            ):
                result = mcp_server._run_repair_tool(
                    "run_disk_repair", module, "disk_start", "disk_end"
                )
            flags.append(result["reboot_recommended"])
        self.assertEqual(flags, [False, True])

    def test_reboot_is_refused_while_a_repair_holds_the_lock(self):
        with mock.patch("subprocess.run") as run:
            self.assertTrue(mcp_server._LOCK.acquire(blocking=False))
            try:
                result = mcp_server._reboot_system(True)
            finally:
                mcp_server._LOCK.release()
        self.assertEqual(result["status"], "busy")
        run.assert_not_called()

    def test_non_windows_repair_blocks_without_mutation(self):
        module = mock.Mock()
        with mock.patch.object(
            mcp_server.platform_info, "detect", return_value=WindowsInfo()
        ):
            result = mcp_server._run_repair_tool(
                "run_network_repair", module, "net_start", "net_end"
            )
        self.assertEqual(result["status"], "blocked")
        module.repair.assert_not_called()
        self.assertFalse(mcp_server._LOCK.locked())

    def test_non_admin_repair_blocks_without_mutation(self):
        info = WindowsInfo()
        info.available = True
        module = mock.Mock()
        with (
            mock.patch.object(mcp_server.platform_info, "detect", return_value=info),
            mock.patch.object(mcp_server, "_is_admin", return_value=False),
        ):
            result = mcp_server._run_repair_tool(
                "run_network_repair", module, "net_start", "net_end"
            )
        self.assertEqual(result["status"], "blocked")
        module.repair.assert_not_called()

    def test_dry_run_previews_without_elevation(self):
        info = WindowsInfo()
        info.available = True
        module = mock.Mock()
        with (
            mock.patch.object(mcp_server.platform_info, "detect", return_value=info),
            mock.patch.object(mcp_server, "_is_admin", return_value=False),
            mock.patch.object(mcp_server.restore_point, "create") as create,
        ):
            result = mcp_server._run_repair_tool(
                "run_network_repair",
                module,
                "net_start",
                "net_end",
                dry_run=True,
                create_restore_point=True,
            )
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["reboot_recommended"])
        self.assertTrue(module.repair.call_args.args[0].dry_run)
        create.assert_not_called()
        messages = [e["message"] for e in result["events"]]
        self.assertNotIn(
            mcp_server._translate("net_end", ()), messages, "no success claim"
        )

    def test_restore_point_runs_before_repair_when_requested(self):
        info = WindowsInfo()
        info.available = True
        order = []
        module = mock.Mock()
        module.repair.side_effect = lambda *_a: order.append("repair")
        with (
            mock.patch.object(mcp_server.platform_info, "detect", return_value=info),
            mock.patch.object(mcp_server, "_is_admin", return_value=True),
            mock.patch.object(
                mcp_server.restore_point,
                "create",
                side_effect=lambda _r: order.append("restore"),
            ),
        ):
            mcp_server._run_repair_tool(
                "run_time_repair",
                module,
                "time_start",
                "time_end",
                create_restore_point=True,
            )
        self.assertEqual(order, ["restore", "repair"])

    def test_schemas_expose_preview_options_on_repair_tools_only(self):
        tools = {
            t["function"]["name"]: t["function"] for t in mcp_server.dump_schemas()
        }
        for name, spec in tools.items():
            props = spec["parameters"]["properties"]
            if name.startswith("run_"):
                self.assertIn("dry_run", props)
                self.assertIn("create_restore_point", props)
            else:
                self.assertNotIn("dry_run", props)

    def test_non_windows_reboot_blocks_without_shutdown(self):
        with (
            mock.patch.object(
                mcp_server.platform_info, "detect", return_value=WindowsInfo()
            ),
            mock.patch("subprocess.run") as shutdown,
        ):
            result = mcp_server._reboot_system(True)
        self.assertEqual(result["status"], "blocked")
        shutdown.assert_not_called()
