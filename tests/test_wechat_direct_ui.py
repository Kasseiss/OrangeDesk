"""Offline per-app routing UI checks; no installer, VPN or real service is used."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget


class FakeVendorHost(QWidget):
    changed = Signal(str, bool)

    def __init__(self):
        super().__init__()
        self.is_attached = False

    def detach(self):
        return True


fake_vendor_module = ModuleType("app.vendor_host")
fake_vendor_module.VendorHost = FakeVendorHost
fake_vendor_module.finish_pending_discovery = lambda: None
with patch.dict(sys.modules, {"app.vendor_host": fake_vendor_module}):
    from app import ui


class WechatDirectUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="orange-wechat-ui-test-")
        self.addCleanup(self.temp.cleanup)
        for name in ("VendorHost", "request", "ensure_service"):
            patcher = patch.object(ui, name, FakeVendorHost) if name == "VendorHost" else patch.object(ui, name, side_effect=AssertionError("unexpected real service access"))
            value = patcher.start()
            self.addCleanup(patcher.stop)
            if name == "request":
                self.request = value
        self.window = ui.CompanionWindow(preview=True, appearance_path=Path(self.temp.name) / "appearance.json")
        self.window.tray.hide()

    def tearDown(self):
        self.window._owned = False
        self.window._closed = True
        self.window.close()
        self.window.pool.waitForDone(5000)
        self.window.appearance_pool.waitForDone(5000)
        self.app.processEvents()

    def status(self, desired=True, enabled=False, state="waiting", **extra):
        self.window.preview = False
        self.window._apply_status({"state": "running", "connected": False,
            "session_direct": {"desired_enabled": desired, "enabled": enabled, "state": state, **extra}})

    def test_bundled_routes_do_not_install_anything(self):
        self.assertTrue(self.window.wechat_direct_switch.isChecked())
        self.assertIn("QQ", self.window.wechat_direct_switch.text())
        self.assertIn("随伴航启动", self.window.wechat_direct_status.text())
        self.assertFalse(hasattr(self.window, "wechat_direct_install"))
        self.request.assert_not_called()

    def test_counter_requires_verified_running_state(self):
        for state, enabled in (("waiting", False), ("pending", True), ("disabled", False),
                               ("error", True), ("running", False)):
            self.status(enabled=enabled, state=state, count=2)
            self.assertNotIn("已添加", self.window.wechat_direct_status.text())
        self.status(state="running", enabled=True, count=3, message="测试出口")
        self.assertIn("3 条路由", self.window.wechat_direct_status.text())
        self.assertEqual(self.window.wechat_direct_status.toolTip(), "测试出口")

    def test_preview_does_not_launch_or_prompt(self):
        with patch.object(ui.QMessageBox, "question") as prompt, patch.object(self.window, "_submit") as submit:
            self.window._request_wechat_direct(True)
            self.window._toggle_wechat_direct()
        prompt.assert_not_called()
        submit.assert_not_called()
        self.assertIn("预览", self.window.wechat_direct_message.text())

    def test_cancelled_authorization_allows_one_retry(self):
        self.status(state="cancelled")
        self.assertFalse(self.window.retry_direct.isHidden())
        with patch.object(self.window.pool, "start") as queue:
            self.window.retry_direct.click()
            self.window.retry_direct.click()
            self.assertEqual(queue.call_count, 1)
        self.assertIn("session-direct-enable", self.window._tasks)
        self.assertFalse(self.window.wechat_direct_switch.isEnabled())
        self.assertTrue(self.window.primary.isEnabled())

    def test_checkbox_waits_for_preference_ack(self):
        self.status(desired=False, state="disabled")
        with patch.object(self.window.pool, "start"):
            self.window.wechat_direct_switch.click()
        self.assertFalse(self.window.wechat_direct_switch.isChecked())
        self.assertIn("session-direct-enable", self.window._tasks)
        self.window._task_succeeded("session-direct-enable", {"session_direct": {"desired_enabled": True, "enabled": False, "state": "pending"}})
        self.window._task_finished("session-direct-enable")
        self.assertTrue(self.window.wechat_direct_switch.isChecked())
        self.assertIn("等待授权", self.window.wechat_direct_status.text())

    def test_disable_does_not_block_global_stop(self):
        self.status(enabled=True, state="running")
        with patch.object(self.window.pool, "start") as queue:
            self.window.wechat_direct_switch.click()
            self.assertIn("session-direct-disable", self.window._tasks)
            self.window._submit("stop")
            self.assertEqual(queue.call_count, 2)
        self.window._task_succeeded("session-direct-disable", {"session_direct": {"desired_enabled": False, "enabled": False, "state": "disabled"}})
        self.window._task_finished("session-direct-disable")
        self.assertFalse(self.window.wechat_direct_switch.isChecked())

    def test_error_does_not_claim_success(self):
        self.status(state="waiting")
        self.window._task_failed("session-direct-enable", "未确认")
        self.assertIn("未确认", self.window.wechat_direct_message.text())
        self.assertNotIn("已添加", self.window.wechat_direct_status.text())

    def test_two_search_origins_keep_utf8_and_do_not_embed_extra_parameters(self):
        from urllib.parse import urlsplit, parse_qs
        for international, host, lang in ((True, "www.bing.com", "en"), (False, "cn.bing.com", "zh-hans")):
            text = "小红书 + &cc=US #?"
            dest = urlsplit(ui.bing_address(text, international))
            self.assertEqual(dest.hostname,host)
            self.assertEqual(dest.scheme,"https")
            self.assertEqual(parse_qs(dest.query), {"q":[text]} if international else {"q":[text],"setlang":[lang]})

    def test_memory_only_search_opens_once_after_selection(self):
        self.status()
        with patch.object(ui.QDesktopServices, "openUrl", return_value=True) as opened:
            self.window._search(True)
            opened.assert_not_called()
            self.window.query.setText("小红书")
            self.window._search(False)
            self.assertEqual(opened.call_args.args[0].host(),"cn.bing.com")
            self.assertEqual(self.window.query.text(),"小红书")
            self.window._search(True)
            self.assertEqual(opened.call_args.args[0].host(),"www.bing.com")
            self.assertEqual(opened.call_count,2)
        self.request.assert_not_called()

    def test_no_wallpaper_widgets_or_legacy_snapshot_layer(self):
        for member in ("background_tiles","page_transition","energy_hero"):
            self.assertFalse(hasattr(self.window, member))

    def test_dual_outlet_preference_is_validated_and_persisted(self):
        self.window._choose_interface("wifi")
        self.window._choose_interface("guess")
        self.window.appearance_pool.waitForDone(3000)
        self.assertEqual(ui._read_appearance(self.window.appearance_path)["direct_preference"],"wifi")
        self.assertNotIn("background", ui._read_appearance(self.window.appearance_path))
