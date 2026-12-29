"""Legacy shutdown and migration. No real UAC, services or network."""
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock

from app.wechat_direct import WeChatDirect, WeChatDirectError


SID = "S-1-5-21-123-456-789-1001"


class WeChatDirectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="orange-wechat-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.resources = self.root / "resources"
        self.resources.mkdir()
        (self.resources / "Set-WeChatDirect.ps1").write_text("mock; never executed", encoding="utf-8")
        self.run = Mock()
        self.elevate = Mock(return_value=42)
        self.manager = self.new_manager()

    def new_manager(self):
        return WeChatDirect(self.root / "data", self.resources, "powershell.exe", SID,
                            run=self.run, elevate=self.elevate)

    def write(self, name, value):
        self.manager.directory.mkdir(parents=True, exist_ok=True)
        (self.manager.directory / name).write_text(json.dumps(value), encoding="utf-8")

    def receipt(self, requested=False, **extra):
        request = self.manager._pending["request_id"]
        value = dict(owner_sid=SID, request_id=request, desired_enabled=requested,
                     enabled=requested, state="running" if requested else "disabled",
                     interface_name="WLAN", message="verified")
        value.update(extra)
        self.write("request-" + request + ".result.json", value)

    def result(self, state="running", enabled=True, **extra):
        value = dict(owner_sid=SID, state=state, enabled=enabled, message="verified", interface_name="WLAN")
        value.update(extra)
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(value))

    def test_no_legacy_activation_even_with_saved_opt_in(self):
        self.write("preferences.json", dict(owner_sid=SID, desired_enabled=True))
        manager = self.new_manager()
        self.assertFalse(manager.status()["desired_enabled"])
        for value in (True, 0, "yes", None):
            with self.assertRaises(WeChatDirectError):
                manager.change(value)
        with self.assertRaises(WeChatDirectError):
            manager._command("Enable")
        self.assertFalse((manager.directory / "last-request.json").exists())
        self.run.assert_not_called()
        self.elevate.assert_not_called()

    def test_old_launch_marker_cancelled_without_replaying_old_receipt(self):
        request = dict(state="pending", request_id="d88b164c-1737-452c-b4a5-c77a4b7b6352",
                       desired_enabled=True, owner_sid=SID, started_at=time.time())
        self.write("last-request.json", request)
        self.write("request-" + request["request_id"] + ".result.json",
                   dict(request, state="running", enabled=True))
        manager = self.new_manager()
        self.assertFalse(manager.status()["enabled"])
        self.assertIsNone(manager._pending)
        self.assertEqual(json.loads((manager.directory / "last-request.json").read_text())["state"], "cancelled")
        self.run.assert_not_called()
        self.elevate.assert_not_called()
        manager.change(False)
        self.assertNotEqual(manager._pending["request_id"], request["request_id"])

    def test_only_owned_valid_requests_can_be_cancelled(self):
        request = dict(state="pending", request_id="d88b164c-1737-452c-b4a5-c77a4b7b6352",
                       desired_enabled=True, owner_sid=SID, started_at=time.time())
        for changed in (dict(owner_sid="wrong"), dict(request_id="bad"), dict(desired_enabled="true")):
            self.write("last-request.json", dict(request, **changed))
            manager = self.new_manager()
            self.assertIsNone(manager._pending)
            self.assertEqual(json.loads((manager.directory / "last-request.json").read_text())["state"], "pending")

    def test_only_disable_script_is_staged_before_explicit_authorization(self):
        def elevate(command):
            marker = json.loads((self.manager.directory / "last-request.json").read_text())
            self.assertEqual(marker, self.manager._pending)
            self.assertIs(marker["desired_enabled"], False)
            self.assertEqual(command[command.index("-Action") + 1], "Disable")
            self.assertEqual(command[command.index("-RequestId") + 1], marker["request_id"])
            script = Path(command[command.index("-File") + 1])
            self.assertEqual(list(script.parent.iterdir()), [script])
            self.assertEqual(script.read_bytes(), (self.resources / script.name).read_bytes())
            return 42
        self.elevate.side_effect = elevate
        self.assertEqual(self.manager.change(False)["state"], "pending")
        with self.assertRaises(WeChatDirectError):
            self.manager.change(False)
        self.assertEqual(self.elevate.call_count, 1)

    def test_confirmation_survives_restart_and_clears_old_preference(self):
        self.write("preferences.json", dict(owner_sid=SID, desired_enabled=True))
        self.manager.change(False)
        restarted = self.new_manager()
        self.assertEqual(restarted.status()["state"], "pending")
        self.receipt()
        self.assertEqual(restarted.status()["state"], "disabled")
        self.assertFalse(json.loads((self.manager.directory / "preferences.json").read_text())["desired_enabled"])

    def test_mismatched_or_failed_receipt_cannot_claim_success(self):
        for extra in ({"owner_sid": "other"}, {"request_id": "wrong"}, {"desired_enabled": True},
                      {"state": "error"}, {"enabled": True}):
            with self.subTest(extra=extra):
                self.manager.change(False)
                self.receipt(**extra)
                self.assertEqual(self.manager.status()["state"], "error")
                self.assertIsNone(self.manager._pending)
                self.assertFalse((self.manager.directory / "preferences.json").exists())

    def test_failed_disable_can_report_verified_old_service_running(self):
        self.manager.change(False)
        self.receipt(state="error", enabled=True, message="old service remains verified")
        state = self.manager.status()
        self.assertEqual(state["state"], "error")
        self.assertTrue(state["enabled"])
        self.assertFalse(state["desired_enabled"])

    def test_expired_disable_can_be_retried(self):
        self.manager.change(False)
        request = dict(self.manager._pending, started_at=time.time() - 601)
        self.write("last-request.json", request)
        restarted = self.new_manager()
        self.assertIsNone(restarted._pending)
        self.assertEqual(json.loads((restarted.directory / "last-request.json").read_text())["state"], "expired")
        restarted.change(False)
        self.assertNotEqual(restarted._pending["request_id"], request["request_id"])

    def test_cancelled_elevation_does_not_lock_out_retry(self):
        self.elevate.return_value = 5
        with self.assertRaises(WeChatDirectError):
            self.manager.change(False)
        self.assertIsNone(self.manager._pending)
        self.assertEqual(json.loads((self.manager.directory / "last-request.json").read_text())["state"], "cancelled")
        self.elevate.return_value = 42
        self.manager.change(False)

    def test_status_uses_packaged_script_without_staging_or_elevation(self):
        self.result("not-installed", False)
        self.manager._query()
        self.assertEqual(self.manager.status()["state"], "not-installed")
        command = self.run.call_args.args[0]
        self.assertEqual(command[command.index("-Action") + 1], "Status")
        self.assertEqual(Path(command[command.index("-File") + 1]), self.resources / "Set-WeChatDirect.ps1")
        self.assertFalse(self.manager.directory.exists())
        self.elevate.assert_not_called()

    def test_nonzero_status_preserves_validated_error_details_only(self):
        for field in ("message", "error"):
            value = dict(owner_sid=SID, state="error", enabled=False, **{field: "unknown service owner"})
            self.run.return_value = subprocess.CompletedProcess([], 1, json.dumps(value))
            self.manager._query()
            self.assertEqual(self.manager.status()["message"], "unknown service owner")
            self.assertFalse(self.manager.status()["enabled"])
        for bad in (dict(owner_sid="wrong"), dict(enabled=True), dict(state="running", enabled=True)):
            value = dict(owner_sid=SID, state="error", enabled=False, message="unverified detail")
            value.update(bad)
            self.run.return_value = subprocess.CompletedProcess([], 1, json.dumps(value))
            self.manager._query()
            self.assertNotIn("unverified detail", self.manager.status()["message"])
            self.assertFalse(self.manager.status()["enabled"])
            self.assertEqual(self.manager.status()["state"], "error")

    def test_query_failure_cannot_claim_running(self):
        self.manager._cache.update(enabled=True, state="running")
        self.run.side_effect = subprocess.TimeoutExpired("powershell.exe", 15)
        self.manager._query()
        self.assertFalse(self.manager.status()["enabled"])
        self.assertEqual(self.manager.status()["state"], "error")

    def test_invalid_or_inconsistent_status_is_an_error(self):
        for value in ([], {"owner_sid": SID, "state": "running", "enabled": False},
                      {"owner_sid": "wrong", "state": "running", "enabled": True}):
            self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(value))
            self.manager._query()
            self.assertEqual(self.manager.status()["state"], "error")

    def test_missing_helper_never_elevates(self):
        (self.resources / "Set-WeChatDirect.ps1").unlink()
        with self.assertRaises(WeChatDirectError):
            self.manager.change(False)
        self.elevate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
