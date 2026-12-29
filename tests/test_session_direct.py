"""Mock-only session lifecycle and unprivileged, isolated bootstrap tests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from app import engine
from app import session_direct as direct


class DirectTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.resources = self.root / "resources"
        self.resources.mkdir()
        self.session = self.root / "network/sessions" / ("a" * 32)
        self.session.mkdir(parents=True)
        self.enter = [threading.Event() for _ in range(2)]
        self.release = [threading.Event() for _ in range(2)]
        self.calls = []

        def hold(*args):
            index = len(self.calls)
            self.calls.append(args)
            self.enter[index].set()
            self.release[index].wait(4)
            return 0

        self.manager = direct.SessionDirect(self.root, self.resources, writer=engine.atomic_json, run=hold)

        def cleanup():
            self.manager.stop()
            for event in self.release:
                event.set()
            self.wait_until(lambda: self.manager._active is None)

        self.addCleanup(cleanup)

    def wait_until(self, check):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(.01)
        self.fail("state did not settle: " + repr(self.manager.status()))

    def start(self):
        self.manager.start(self.session, 42, 639341449024541070)
        self.assertTrue(self.enter[0].wait(2))

    def write(self, **values):
        data = dict(updated_at=time.time(), state="running", count=3, message="临时路由")
        data.update(values)
        engine.atomic_json(self.session / "session-direct.json", data)
        self.manager.refresh()

    def test_read_only_startup_and_saved_preference(self):
        self.assertEqual(self.manager.status()["state"], "stopped")
        self.assertTrue(self.manager.status()["desired_enabled"])
        self.assertFalse((self.root / "session-direct-preferences.json").exists())
        self.assertEqual(self.manager.change(False)["state"], "disabled")
        self.manager.start(self.session, 42, 12345)
        self.assertFalse(self.calls)
        second = direct.SessionDirect(self.root, self.resources, writer=engine.atomic_json, run=Mock())
        self.assertFalse(second.status()["desired_enabled"])
        second.change(True)
        self.assertEqual(second.status()["state"], "stopped")
        second._run.assert_not_called()

    def test_only_fresh_heartbeats_can_report_running(self):
        self.write()
        self.start()
        self.assertFalse((self.session / "session-direct.json").exists())
        self.assertFalse(self.manager.status()["enabled"])
        for invalid in ({"updated_at": time.time()-60}, {"updated_at": time.time()+60},
                        {"count": True}, {"state": "wrong"}, {"message": None}):
            self.write(**invalid)
            self.assertFalse(self.manager.status()["enabled"])
        self.write()
        self.assertEqual(self.manager.status()["count"], 3)
        self.assertTrue(self.manager.status()["enabled"])
        (self.session / "session-direct.json").write_bytes(b'{"state":')
        self.manager.refresh()
        self.assertTrue(self.manager.status()["enabled"])  # one partial read
        with patch.object(direct.time, "monotonic", return_value=time.monotonic() + 30):
            self.manager.refresh()
        self.assertFalse(self.manager.status()["enabled"])
        self.write(state="waiting", count=0)
        self.assertEqual(self.manager.status()["state"], "waiting")
        self.write(state="running", count=2)
        self.assertTrue(self.manager.status()["enabled"])

    def test_uac_cancel_does_not_prompt_again_on_poll_or_repeat_start(self):
        denied = OSError("cancel")
        denied.winerror = 1223
        self.manager._run = Mock(side_effect=denied)
        for _ in range(4):
            self.manager.start(self.session, 99, 100)
            self.manager.refresh()
        self.wait_until(lambda: self.manager.status()["state"] == "cancelled")
        self.manager._run.assert_called_once()
        self.assertFalse(self.manager.status()["enabled"])
        self.assertTrue(self.manager.status()["desired_enabled"])
        self.manager.change(True)
        self.wait_until(lambda: self.manager._run.call_count == 2)
        self.wait_until(lambda: self.manager.status()["state"] == "cancelled")

    def test_quick_off_on_waits_for_last_process(self):
        self.start()
        self.write()
        self.manager.change(False)
        self.manager.change(True)
        self.assertEqual(self.manager.status()["state"], "stopping")
        self.assertTrue((self.session / "session-direct.stop").exists())
        self.assertEqual(len(self.calls), 1)
        self.release[0].set()
        self.assertTrue(self.enter[1].wait(2))
        self.assertFalse((self.session / "session-direct.stop").exists())
        self.assertFalse((self.session / "session-direct.json").exists())
        self.assertFalse(self.manager.status()["enabled"])
        self.assertEqual(self.calls[0], self.calls[1])
        self.manager.change(False)
        self.release[1].set()
        self.wait_until(lambda: self.manager.status()["state"] == "disabled")

    def test_worker_replacement_does_not_reset_old_stop(self):
        self.start()
        self.manager.stop()
        replacement = self.session.with_name("b" * 32)
        replacement.mkdir()
        self.manager.start(replacement, 43, 45)
        self.release[0].set()
        self.assertTrue(self.enter[1].wait(2))
        self.assertEqual(self.calls[1], (self.resources, replacement, 43, 45))
        self.assertTrue((self.session / "session-direct.stop").exists())

    def test_missing_identity_or_stopped_worker_refuses_launch(self):
        self.manager.start(self.session, 1, 0)
        self.assertEqual(self.manager.status()["state"], "error")
        (self.session / "stop").touch()
        self.manager.start(self.session, 1, 100)
        self.assertEqual(self.manager.status()["state"], "error")
        self.assertFalse(self.calls)

    def test_helper_failure_preserves_reason(self):
        self.start()
        self.write(state="error", count=0, message="missing interface")
        self.release[0].set()
        self.wait_until(lambda: self.manager._active is None)
        self.assertEqual(self.manager.status()["message"], "missing interface")
        self.assertFalse(self.manager.status()["enabled"])

    def test_rpc_has_no_old_install_path_and_never_prompts_when_stopped(self):
        controller = engine.Coordinator(self.resources, self.root)
        controller._session_direct = self.manager
        with patch.object(controller._wechat_direct, "change") as legacy:
            with self.assertRaises(engine.ServiceError):
                controller.dispatch("wechat-direct-enable")
            legacy.assert_not_called()
        for action, desired in [("session-direct-disable", False), ("session-direct-enable", True)]:
            result = controller.dispatch(action)
            self.assertEqual(result["session_direct"]["desired_enabled"], desired)
            self.assertEqual(result["session_direct"], controller.status()["session_direct"])
            self.assertFalse(self.calls)

    @patch("app.engine.vendor_shortcut", return_value=None)
    @patch("app.engine.vpn_running", return_value=True)
    def test_coordinator_starts_once_when_worker_ready_and_remains_responsive(self, *_):
        controller = engine.Coordinator(self.resources, self.root)
        controller._session_direct = self.manager
        controller._session = self.session
        controller._worker = Mock(pid=91)
        controller._worker.poll.return_value = None
        controller._worker_ticks = 99
        controller._state = "starting"
        with patch.object(controller._claude_protection, "refresh"):
            controller.refresh()
            self.assertFalse(self.calls)
            engine.atomic_json(self.session / "worker-status.json", {"State": "Running"})
            controller.refresh()
            self.assertTrue(self.enter[0].wait(2))
            for _ in range(3):
                controller.refresh()
                self.assertEqual(controller.status()["state"], "running")
                self.assertEqual(controller.status()["session_direct"]["state"], "pending")
            self.assertEqual(self.calls, [(self.resources, self.session, 91, 99)])
            controller._worker.poll.return_value = 0
            engine.atomic_json(self.session / "worker-status.json", {"State": "Stopped", "Result": 0})
            controller.refresh()
            self.assertTrue((self.session / "session-direct.stop").exists())
            self.assertEqual(controller.status()["state"], "stopped")

    def test_actual_packaged_resources_match_pins(self):
        code = direct._bootstrap(engine.resource_root(), self.session, 91, 99)
        self.assertIn("-ParentId 91 -ParentTicks 99", code)
        self.assertNotIn(str(self.session), code)
        with self.assertRaises(ValueError):
            direct._bootstrap(engine.resource_root(), self.session, "1;exit", 99)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell only")
    def test_bootstrap_checks_resources_again_after_preparation_without_uac(self):
        # Only a mock script in a temp directory is executed, as the test user.
        self.resources = self.root / "spaces-中文-'$()"
        self.resources.mkdir()
        for name in direct.PINS:
            (self.resources / name).write_bytes(b"mock")
        (self.resources / "SessionDirect.ps1").write_text(
            "param([int]$ParentId,[long]$ParentTicks,[string]$SessionPath)\n"
            "if($ParentId -ne 42 -or $ParentTicks -ne 639341449024541070){exit 3}\n"
            "[IO.File]::WriteAllText([IO.Path]::Combine($SessionPath,'done'),'ok')",
            encoding="utf-8-sig")
        pins = {name: hashlib.sha256((self.resources / name).read_bytes()).hexdigest()
                for name in direct.PINS}
        with patch.object(direct, "PINS", pins):
            code = direct._bootstrap(self.resources, self.session, 42, 639341449024541070)
            def launch():
                return subprocess.run([engine.powershell_path(), "-NoProfile", "-NonInteractive",
                                       "-ExecutionPolicy", "Bypass", "-EncodedCommand", direct._encoded(code)],
                                      capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
            finished = self.session / "done"
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(finished.read_text(), "ok")
            finished.unlink()
            (self.resources / "RouteApi.cs").write_bytes(b"modified")
            self.assertEqual(launch().returncode, 19)
            self.assertFalse(finished.exists())
            with self.assertRaisesRegex(ValueError, "校验失败"):
                direct._bootstrap(self.resources, self.session, 42, 639341449024541070)
