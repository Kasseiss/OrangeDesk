"""UI-only checks. No real hotspot query, daemon, browser, or VPN."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtCore import Qt, QPoint
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon
from app import ui


class LauncherUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            self.w = ui.CompanionWindow(preview=True, appearance_path=Path(tmp.name)/"appearance.json")
        self.w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.w.resize(880,540)
        self.w.show()
        self.app.processEvents()

    def tearDown(self):
        self.w.preview = True
        self.w.close()
        self.w.appearance_pool.waitForDone(5000)
        self.app.processEvents()

    def test_footer_and_switch_stay_visible_on_small_window(self):
        w = self.w
        for page in [2,0,1,2,3,4,0]:
            w.nav.button(page).click()
            self.app.processEvents()
            self.assertEqual(w.pages.currentIndex(),page)
            self.assertEqual(sum(item.isVisible() for item in w.pages.items),1)
            self.assertTrue(w.primary.isVisible())
            self.assertGreater(w.primary.mapTo(w,QPoint()).y(), w.height()-85)
            self.assertGreater(w.primary.mapTo(w,QPoint()).x(), w.width()-180)
            self.assertTrue(all(b.isVisible() for b in w.nav.buttons()))
        w.pages.settle()
        self.assertEqual(w.pages.currentWidget().pos(),QPoint())
        self.assertTrue(w.pages.tint.isHidden())

    def test_return_uses_only_one_marked_site_and_manual_click_can_override(self):
        w = self.w
        w.preview = False
        with patch.object(ui.QDesktopServices,'openUrl',return_value=True) as opened:
            for term,host in [('小红书','cn'),('小红书 官网','cn'),('小红书下载','cn'),
                              ('Microsoft Edge','www'),('在国外用哪个搜索引擎','www'),('AI + 中文','www')]:
                w.query.setText(term)
                self.assertTrue(w.search_buttons[host=='www'].suggested)
                w.query.returnPressed.emit()
                opened.assert_called_once()
                self.assertEqual(opened.call_args.args[0].host(),host+'.bing.com')
                opened.reset_mock()
            w.query.setText('小红书')
            w.search_buttons[True].click()
            opened.assert_called_once()
            self.assertEqual(opened.call_args.args[0].host(),'www.bing.com')

    def test_guard_off_by_default_preview_never_queries_or_writes(self):
        self.assertFalse(self.w.guard_switch.isChecked())
        with patch('app.engine.get_hotspot_fingerprint') as query:
            self.w.guard_switch.click()
            self.assertFalse(self.w.guard_switch.isChecked())
            self.assertFalse(self.w._guard_path.exists())
            query.assert_not_called()

    def test_guard_does_not_accept_an_unknown_identity_or_change_during_session(self):
        w = self.w
        w.preview=False
        with patch.object(QMessageBox, 'question',return_value=QMessageBox.StandardButton.Yes), \
             patch('app.engine.get_hotspot_fingerprint',side_effect=ValueError()):
            w.guard_switch.click()
            self.assertFalse(w.primary.isEnabled())
            w.appearance_pool.waitForDone(5000)
            self.app.processEvents()
            self.assertFalse(w._guard_path.exists())
            self.assertFalse(w.guard_switch.isChecked())
        w._apply_status({"state":"running","connected":True})
        self.assertFalse(w.guard_switch.isEnabled())
        self.assertTrue(w.primary.isEnabled())
        self.assertEqual(w.primary.text(),"停止伴航")

    def test_guard_enable_confirm_and_clear(self):
        w = self.w
        w.preview=False
        with patch.object(QMessageBox, 'question',return_value=QMessageBox.StandardButton.Cancel), \
             patch('app.engine.get_hotspot_fingerprint') as probe:
            w.guard_switch.click()
            probe.assert_not_called()
        with patch.object(QMessageBox, 'question',return_value=QMessageBox.StandardButton.Yes), \
             patch('app.engine.get_hotspot_fingerprint',return_value='a'*64) as probe:
            for enabled in [True, False]:
                w.guard_switch.click()
                w.appearance_pool.waitForDone(5000)
                self.app.processEvents()
                doc=json.loads(w._guard_path.read_text('utf8'))
                self.assertEqual(doc['enabled'],enabled)
                self.assertEqual('fingerprint' in doc,enabled)
                self.assertEqual(w.guard_switch.isChecked(),enabled)
                self.assertEqual(ui._guard_mode(w._guard_path),enabled)
            probe.assert_called_once()

    def test_invalid_config_and_interrupted_network(self):
        w = self.w
        for data in ['{"enabled":true}', '[]', '{"enabled":false}'+' '*4096]:
            w._guard_path.write_text(data)
            self.assertIsNone(ui._guard_mode(w._guard_path))
        w._owned=True
        w._apply_status({"state":"stopped","message":"热点防护：未匹配"})
        self.assertFalse(w._owned)
        self.assertIn("拦截",w.hero_title.text())
        self.assertIn("快橙",w.hero_description.text())
        self.assertEqual(w.primary.text(),"启动伴航")
