"""Network-free hotspot guard tests. Never activate the VPN client."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import engine


class HotspotGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="orangedesk-guard-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "hotspot-guard.json"
        self.resources = self.root / "resources"
        (self.resources / "vendor").mkdir(parents=True)
        for target in ("runtime.ps1", "快橙一键启动.cmd", "vendor/FastOrangeSetup.exe"):
            (self.resources / target).write_bytes(b"mock")
        self.engine = engine.Coordinator(self.resources, self.root)

    def configure(self, enabled=True, fingerprint="a"*64):
        self.config.write_text(json.dumps({"enabled": enabled, "fingerprint": fingerprint}))

    def test_disabled_is_read_only(self):
        with patch.object(engine, "hidden_spawn") as spawn:
            self.engine._check_hotspot_guard()
            self.configure(False)
            self.engine._check_hotspot_guard()
            spawn.assert_not_called()

    def test_opt_in_and_invalid_configuration(self):
        with patch.object(engine, "get_hotspot_fingerprint", return_value="a"*64) as query:
            self.configure()
            self.engine._check_hotspot_guard()
            query.assert_called_once_with(self.resources)
            for invalid in ("", "[]", "{", "0", '{"enabled":"true"}', '{"enabled":true}', "x"*4097):
                self.config.write_text(invalid)
                with self.assertRaisesRegex(engine.ServiceError, "热点防护"):
                    self.engine._check_hotspot_guard()

    @patch("app.engine.get_hotspot_fingerprint", return_value="b"*64)
    @patch("app.engine.os.startfile", create=True)
    @patch("app.engine.vendor_shortcut", return_value=Path("mock.appref-ms"))
    @patch("app.engine.vpn_running", return_value=False)
    def test_mismatched_hotspot_blocks_manual_activation_and_install(self, running, shortcut, startfile, identity):
        self.configure()
        for action in ("open-vpn", "install-vpn"):
            with self.assertRaisesRegex(engine.ServiceError, "热点防护"):
                self.engine.dispatch(action)
        startfile.assert_not_called()

    @patch("app.engine.get_hotspot_fingerprint", return_value="b"*64)
    @patch("app.engine.os.startfile", create=True)
    @patch("app.engine.vendor_shortcut", return_value=Path("mock.appref-ms"))
    @patch("app.engine.process_identity", return_value=(42,"mock"))
    @patch("app.engine.hidden_spawn")
    def test_mismatch_blocks_launch_and_worker_for_existing_and_stopped_vpn(self, spawn, pid, shortcut, startfile, identity):
        self.configure()
        for alive in (True, False):
            with patch.object(engine, "vpn_running", return_value=alive):
                self.engine._start_job(False)
                self.assertEqual(self.engine.status()["state"], "error")
                self.assertTrue(self.engine.status()["message"].startswith("热点防护"))
        spawn.assert_not_called()
        startfile.assert_not_called()

    @patch("app.engine.get_hotspot_fingerprint", return_value="b"*64)
    def test_blocked_resume_stays_paused(self, identity):
        self.configure()
        self.engine._session = self.root
        self.engine._worker = Mock()
        self.engine._worker.poll.return_value = None
        self.engine.set_paused(True)
        with self.assertRaises(engine.ServiceError):
            self.engine.set_paused(False)
        self.assertTrue((self.root / "pause").exists())

    def test_cancel_during_identity_check_does_not_launch(self):
        def cancel(resources):
            self.engine._stop_requested.set()
            return "a" * 64
        self.engine._state = "starting"
        self.configure()
        with patch.object(engine, "get_hotspot_fingerprint", side_effect=cancel), \
             patch.object(engine, "vendor_shortcut", return_value=Path("mock.appref-ms")), \
             patch.object(engine.os, "startfile", create=True) as startfile:
            self.engine.open_vpn()
        startfile.assert_not_called()

    def test_guard_stop_is_visible_and_stops_session_routes(self):
        worker = Mock()
        worker.poll.return_value = 0
        self.engine._worker = worker
        self.engine._session = self.root
        engine.atomic_json(self.root / "worker-status.json",
                           dict(State="Stopped", Result=0, Reason="热点防护", ProxyRestored=True))
        with patch.object(self.engine._session_direct, "stop") as stop, \
             patch.object(engine, "vpn_running", return_value=True), \
             patch.object(engine, "vendor_shortcut", return_value=None):
            self.engine.refresh()
        self.assertEqual(self.engine.status()["state"], "stopped")
        self.assertTrue(self.engine.status()["message"].startswith("热点防护"))
        self.assertTrue(self.engine.status()["proxy_restored"])
        stop.assert_called_once()

    @patch("app.engine.powershell_path", return_value="powershell.exe")
    @patch("app.engine.hidden_spawn")
    def test_malformed_or_timed_out_identity_is_never_accepted(self, spawn, ps):
        proc = spawn.return_value
        proc.returncode = 0
        proc.communicate.return_value = (b"malformed", None)
        with self.assertRaises(engine.ServiceError):
            engine.get_hotspot_fingerprint(self.resources)
        proc.communicate.side_effect = [subprocess.TimeoutExpired([], 12), (b"", None)]
        with self.assertRaises(engine.ServiceError):
            engine.get_hotspot_fingerprint(self.resources)
        proc.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
