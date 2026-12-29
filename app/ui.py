"""Native Qt Widgets frontend. Network and process work never runs on the UI thread."""

from __future__ import annotations

import sys
import time
import json
import re
import os
from urllib.parse import urlencode
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QObject, QUrl, QPointF, QRunnable, QRectF, Qt,
    QThreadPool, QTimer, Signal, Slot, QVariantAnimation, QEasingCurve,
    QSaveFile, QIODevice,
)
from PySide6.QtGui import (
    QAction, QDesktopServices, QColor, QFont, QIcon, QLinearGradient, QPainter,
    QPen, QPixmap, QPolygonF, QPainterPath, QRadialGradient, QRegion, QShortcut,
)
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFrame, QHBoxLayout, QLabel,
    QMainWindow, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QScrollArea, QFileDialog, QMessageBox,
    QSizePolicy, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from .launcher import PageDeck, NavGuide, RouteDisplay
from .client import APP_VERSION, ensure_service, request
from .theme import APP_NAME, stylesheet_for
from .ui_kit import ElidedLabel, StatusPill, ToggleSwitch, apply_application_palette, color, mix, ui_font, animations_enabled
from .vendor_host import VendorHost, finish_pending_discovery
from .whitelist import normalize_target, WhitelistError
from .whitelist_ui import WhitelistDialog
from .engine import recent_destinations, service_root, initialize_storage, atomic_json


# First matching phrase wins; "未生效/未确认" must never read as green.
STATUS_RULES = (
    ("等待启动", "neutral"), ("未生效", "warn"), ("未确认", "warn"), ("待确认", "warn"), ("待启用", "warn"),
    ("需要", "warn"), ("异常", "danger"), ("暂未响应", "danger"),
    ("等待", "pending"), ("正在", "pending"), ("处理中", "pending"),
    ("已生效", "success"), ("已开启", "success"), ("已连接", "success"), ("运行中", "success"),
    ("", "neutral"),
)


def _appearance_file():
    return service_root() / "appearance.json"


def _read_appearance(path):
    """Only fixed IDs and two theme names cross the preference-file boundary."""
    result = {"theme": "dark", "direct_preference": "auto"}
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return result
        saved = json.loads(raw.decode("utf-8-sig"))
        if isinstance(saved, dict):
            if saved.get("direct_preference") in ("auto","wifi","ethernet"):
                result["direct_preference"] = saved["direct_preference"]
            if saved.get("theme") in ("dark", "light"):
                result["theme"] = saved["theme"]
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    return result


def _label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    value = QLabel(text)
    if name:
        value.setObjectName(name)
    value.setWordWrap(wrap)
    value.setTextFormat(Qt.TextFormat.PlainText)
    return value


def _card(name: str = "Card") -> QFrame:
    value = QFrame()
    value.setObjectName(name)
    return value


def _set_compact_label_text(label: QLabel, text: str, limit: int = 120):
    full = str(text)
    compact = " ".join(full.split())
    label.setText(compact if len(compact) <= limit else compact[:limit - 1] + "…")
    label.setToolTip(full)


def _button(text: str, name: str = "", tip: str = "") -> QPushButton:
    value = MotionButton(text)
    value.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        value.setObjectName(name)
    if tip:
        value.setToolTip(tip)
    return value


class MotionButton(QPushButton):
    """Finite hover glow, immediate press and a small release spring."""
    def __init__(self, text):
        super().__init__(text)
        self._hover = 0.0
        self._pulse = 1.0
        self._press_at = QPointF()
        self._compression = 0.0
        self._press_active = False
        self._keyboard_focus = False
        self.hover_motion = QVariantAnimation(self)
        self.hover_motion.setDuration(180)
        self.hover_motion.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.hover_motion.valueChanged.connect(self._hover_changed)
        self.press_motion = QVariantAnimation(self)
        self.press_motion.setDuration(360)
        self.press_motion.setStartValue(0.0)
        self.press_motion.setEndValue(1.0)
        self.press_motion.setEasingCurve(QEasingCurve.Type.Linear)
        self.press_motion.valueChanged.connect(self._pulse_changed)
        self.spring_motion = QVariantAnimation(self)
        self.spring_motion.valueChanged.connect(self._compression_changed)
        self.clicked.connect(self._click_feedback)

    def _hover_changed(self, value):
        self._hover = float(value)
        self.update()

    def _pulse_changed(self, value):
        self._pulse = float(value)
        self.update()

    def _compression_changed(self, value):
        self._compression = float(value)
        self.update()

    def _compress_to(self, target, release=False):
        if not animations_enabled():
            self._compression = target
            self.update()
            return
        current = self._compression
        self.spring_motion.stop()
        self.spring_motion.setDuration(320 if release else 85)
        curve = QEasingCurve(QEasingCurve.Type.OutBack if release else QEasingCurve.Type.OutCubic)
        if release:
            curve.setOvershoot(1.25)
        self.spring_motion.setEasingCurve(curve)
        self.spring_motion.setStartValue(current)
        self.spring_motion.setEndValue(target)
        self.spring_motion.start()

    def _begin_press(self, position):
        self._press_active = True
        self._press_at = position
        self._pulse = 0.0
        self.press_motion.stop()
        if animations_enabled():
            self.press_motion.start()
        else:
            self._pulse = 1.
        # The first rendered frame must already acknowledge the input.
        self._compression = max(.45, self._compression)
        self._compress_to(1.0)
        self.update()

    def _hover_to(self, target):
        if not animations_enabled():
            self._hover_changed(target)
            return
        current = self._hover
        self.hover_motion.stop()
        self.hover_motion.setStartValue(current)
        self.hover_motion.setEndValue(target)
        self.hover_motion.start()

    def enterEvent(self, event):
        if self.isEnabled():
            self._hover_to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover_to(0.0)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._begin_press(event.position())
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        # Keep _press_active set during clicked emission to avoid a second pulse.
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self._press_active:
            self._press_active = False
            self._compress_to(0.0, release=True)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.isAutoRepeat() and self.isEnabled():
            self._begin_press(QPointF(self.width() / 2, self.height() / 2))
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        super().keyReleaseEvent(event)
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.isAutoRepeat() and self._press_active:
            self._press_active = False
            self._compress_to(0.0, release=True)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._keyboard_focus = False
        if self._press_active:
            self._press_active = False
            self._compress_to(0.0, release=True)
        super().focusOutEvent(event)

    def _click_feedback(self):
        if not self._press_active and self.isEnabled():
            self._begin_press(QPointF(self.width() / 2, self.height() / 2))
            self._press_active = False
            self._compress_to(0.0, release=True)

    def _reset_motion(self):
        self.hover_motion.stop()
        self.press_motion.stop()
        self.spring_motion.stop()
        self._hover, self._pulse, self._compression = 0.0, 1.0, 0.0
        self._press_active = False
        self.update()

    def hideEvent(self, event):
        self._reset_motion()
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange and not self.isEnabled():
            self._reset_motion()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        bounds = QRectF(1, 1, self.width() - 2, self.height() - 2)
        name = self.objectName()
        primary, nav = name in ("Primary", "Launch"), name == "Nav"
        borderless = name in ("TextButton", "WindowControl")
        scale = 1.0 - (.015 if nav or borderless else .03) * self._compression
        p.translate(bounds.center() + QPointF(0, 1.0 * self._compression))
        p.scale(scale, scale)
        p.translate(-bounds.center())
        disabled = not self.isEnabled()
        hover = self._hover
        path = QPainterPath()
        radius = 15 if name == "Launch" else 7
        path.addRoundedRect(bounds, radius, radius)
        accented = self.isCheckable() and self.isChecked() and not nav
        border = None
        if primary:
            gradient = QLinearGradient(bounds.topLeft(), bounds.bottomLeft())
            if disabled:
                gradient.setColorAt(0, color("raised"))
                gradient.setColorAt(1, color("raised"))
                border = color("border")
            else:
                gradient.setColorAt(0, mix(color("accent"), color("accent_hi"), hover))
                gradient.setColorAt(1, mix(color("accent_lo"), color("accent"), hover))
            p.fillPath(path, gradient)
            ink = color("faint") if disabled else color("accent_ink")
        elif nav:
            p.fillPath(path, color("ink", int(15 * hover)))
            ink = mix(mix(color("ink_soft"), color("ink"), hover),
                      color("base"), getattr(self, "coverage", 0.))
        elif name == "SearchChoice":
            suggested = getattr(self, "suggested", False)
            p.fillPath(path, color("ink", int(16*hover)))
            ink = color("accent_text") if suggested else mix(color("muted"), color("ink"), hover)
        elif name == "WindowControl":
            p.fillPath(path, color("ink", int(18 * hover)))
            ink = mix(color("muted"), color("ink"), hover)
        elif name == "TextButton":
            ink = mix(color("accent_text"), color("accent_hi"), hover)
        else:
            fill = mix(color("raised"), color("accent"), .10 * hover + (.16 if accented else 0.0))
            p.fillPath(path, fill)
            border = mix(color("border_strong"), color("accent"), max(hover * .6, 1.0 if accented else 0.0))
            ink = color("danger") if name == "Danger" else color("ink")
            if name == "Danger":
                border = mix(color("border_strong"), color("danger"), .5 + .5 * hover)
        if disabled and not primary:
            ink = color("faint")
            if border is not None:
                border = color("border")
        if border is not None:
            p.setPen(QPen(border, 1))
            p.drawPath(path)


        if self._pulse < 1 and not disabled:
            p.setClipPath(path)
            bloom = QRadialGradient(self._press_at, max(10, bounds.width() * (.12 + .9 * self._pulse)))
            glow = QColor(255, 255, 255) if primary else color("accent")
            bloom.setColorAt(0, QColor(glow.red(), glow.green(), glow.blue(), int(70 * (1 - self._pulse))))
            bloom.setColorAt(1, QColor(glow.red(), glow.green(), glow.blue(), 0))
            p.fillRect(bounds, bloom)
            p.setClipping(False)
        p.setPen(ink)
        p.setFont(ui_font(14 if primary or nav else 13,
                          QFont.Weight.DemiBold if primary or (nav and self.isChecked()) else QFont.Weight.Normal))
        text_rect = bounds
        align = Qt.AlignmentFlag.AlignCenter
        if name == "Launch":
            text_width = p.fontMetrics().horizontalAdvance(self.text())
            x, y = bounds.center().x() - (text_width+20)/2, bounds.center().y()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ink)
            if self.text().startswith("停止"):
                p.drawRoundedRect(QRectF(x, y-5, 10, 10), 2, 2)
            elif self.isEnabled():
                p.drawPolygon(QPolygonF([QPointF(x+.5,y-6), QPointF(x+10,y), QPointF(x+.5,y+6)]))
            else:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(ink, 1.5))
                p.drawEllipse(QPointF(x+5,y),4,4)
            p.setPen(ink)
            text_rect = bounds.adjusted(20,0,0,0)
        p.drawText(text_rect, align, self.text())
        if self.hasFocus() and self._keyboard_focus:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(color("accent", 200), 1.5))
            p.drawRoundedRect(bounds.adjusted(-0.5, -0.5, 0.5, 0.5), radius + 1, radius + 1)


class InlineState(StatusPill):
    def paintEvent(self, event):
        p = QPainter(self)
        p.setFont(self._font())
        key = {"warn":"warn","danger":"danger","success":"success","pending":"accent_text"}.get(self.tone(),"faint")
        p.setPen(color(key))
        p.drawText(self.rect().adjusted(0,0,-6,0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self.text())


class AppearanceSignals(QObject):
    failed = Signal(str)
    finished = Signal(object)


class AppearanceTask(QRunnable):
    def __init__(self, path, preferences):
        super().__init__()
        self.path = Path(path)
        self.preferences = {"theme": preferences.get("theme"), "direct_preference": preferences.get("direct_preference", "auto")}
        self.signals = AppearanceSignals()

    @Slot()
    def run(self):
        try:
            if self.preferences.get("theme") not in ("light", "dark"):
                raise ValueError("不支持的外观选项")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            target = QSaveFile(str(self.path))
            if not target.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(target.errorString())
            data = json.dumps(self.preferences, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if target.write(data) != len(data) or not target.commit():
                raise OSError(target.errorString())
        except Exception as exc:
            self.signals.failed.emit(str(exc))
        finally:
            self.signals.finished.emit(self)


_MAINLAND_SITE = re.compile(
    r"^(?:小红书|小紅書|北京大学|北京大學|哔哩哔哩|抖音|淘宝|京东|美团|微信|知乎|微博|高德地图|百度地图|"
    r"中国知网|学信网|携程|拼多多|闲鱼|大众点评|12306|xiaohongshu|rednote|bilibili)"
    r"(?:\s|官网|下载|登录|网页版|电脑版|客户端|入口|$)", re.IGNORECASE)


def prefer_international(text: str) -> bool:
    return not _MAINLAND_SITE.match(text.strip())


def bing_address(text: str, international: bool) -> str:
    # Use two real origins. Only the selected origin receives the query.
    host = "www.bing.com" if international else "cn.bing.com"
    params = {"q": text.strip()}
    if not international:
        params["setlang"] = "zh-hans"
    return "https://" + host + "/search?" + urlencode(params)

class DragBar(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window().showNormal() if self.window().isMaximized() else self.window().showMaximized()
        super().mouseDoubleClickEvent(event)


class Logo(QWidget):
    def __init__(self, size: int = 46):
        super().__init__()
        self.setFixedSize(size, size)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(self.width() / 24, self.height() / 24)
        gradient = QLinearGradient(3, 2, 21, 22)
        gradient.setColorAt(0, QColor("#ffc279"))
        gradient.setColorAt(1, QColor("#ff8145"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawPolygon(QPolygonF([QPointF(14, 1), QPointF(4, 13),
            QPointF(11, 13), QPointF(9, 24), QPointF(21, 10), QPointF(14, 10)]))


class Metric(QFrame):
    def __init__(self, title):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.value = _label("—", "MetricValue")
        self.setFixedHeight(50)
        layout.addWidget(self.value)
        layout.addWidget(_label(title, "MetricName"))

    def update_value(self, value):
        text = f"{int(value):,}" if isinstance(value, (int, float)) else "—"
        if self.value.text() != text:
            self.value.setText(text)

class WorkerSignals(QObject):
    succeeded = Signal(str, object)
    failed = Signal(str, str)
    finished = Signal(str)


def _guard_mode(path):
    """None is an invalid preference: do not represent a damaged rule as off."""
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as stream:
            content = stream.read(4097)
            if len(content) > 4096:
                return None
            data = json.loads(content.decode("utf-8-sig"))
        if isinstance(data, dict):
            if data.get("enabled") is False:
                return False
            if data.get("enabled") is True and isinstance(data.get("fingerprint"), str) and re.fullmatch("[a-f0-9]{64}", data["fingerprint"]):
                return True
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        pass
    return None


class GuardTask(QRunnable):
    def __init__(self, path, enable):
        super().__init__()
        self.path = path
        self.enable = enable
        self.signals = WorkerSignals()

    @Slot()
    def run(self):
        try:
            data = {"enabled": self.enable}
            if self.enable:
                from .engine import get_hotspot_fingerprint
                identity = get_hotspot_fingerprint()
                if not re.fullmatch("[a-f0-9]{64}", identity):
                    raise ValueError()
                data["fingerprint"] = identity
            atomic_json(self.path, data)
            self.signals.succeeded.emit("guard", self.enable)
        except Exception:
            self.signals.failed.emit("guard", "未能保存。请确认只连接了自己的手机热点，再试一次。" if self.enable else "未能关闭，请检查设置目录的写入权限。")
        finally:
            self.signals.finished.emit("guard")


class ServiceTask(QRunnable):
    def __init__(self, action: str, payload=None):
        super().__init__()
        self.action, self.payload = action, payload
        self.signals = WorkerSignals()

    @Slot()
    def run(self):
        try:
            if self.action == "initialize":
                ensure_service()
                result = request("status", timeout=5)
            else:
                if self.action.startswith(("diagnostics-", "claude-protection-", "session-direct-")):
                    timeout = 120
                else:
                    timeout = 20 if self.action in ("start", "stop", "restore", "install_vpn") else 5
                result = request(self.action, self.payload, timeout=timeout)
            self.signals.succeeded.emit(self.action, result)
        except Exception as exc:
            self.signals.failed.emit(self.action, str(exc))
        finally:
            self.signals.finished.emit(self.action)


class CompanionWindow(QMainWindow):
    def __init__(self, preview: bool = False, appearance_path=None):
        super().__init__()
        self.preview = preview
        self.appearance_path = Path(appearance_path) if appearance_path is not None else _appearance_file()
        self.appearance = _read_appearance(self.appearance_path)
        QApplication.instance().setProperty("appearanceTheme", self.appearance["theme"])
        self._appearance_tasks = []
        self._guard_task = None
        self._guard_notice = False
        self._guard_path = self.appearance_path.with_name("hotspot-guard.json")
        self._guard_mode = False if preview else _guard_mode(self._guard_path)
        self._guard_feedback = ""
        self.appearance_pool = QThreadPool(self)
        self.appearance_pool.setMaxThreadCount(1)
        self._owned = False
        self._closing = False
        self._closed = False
        self._busy_action = ""
        self._tasks = {}
        self._status = {}
        self._last_logs = []
        self._errors = 0
        self._tray_hint_shown = False
        self._vendor_auto_embed = False
        self._vendor_launch_pending = False
        self._vendor_probe_at = 0.0
        self._vendor_probe_attempts = 0
        self._whitelist_dialog = None
        self._whitelist_vendor_hidden = False
        self._whitelist_mutation_epoch = 0
        self._whitelist_list_epoch = 0
        self._wechat_direct_feedback = ""
        self._pending_logs = []
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(3)
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        # Avoid a per-pixel translucent top-level surface on Windows. Preserve
        # rounded corners with the native region instead of alpha compositing.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.resize(1024, 610)
        self.setMinimumSize(880, 540)
        self.setWindowIcon(self._app_icon())
        self._build_ui()
        self._window_shape_ready = True
        self._update_window_mask()
        self._apply_appearance_theme(self.appearance["theme"])
        self.nav.button(0).setFocus(Qt.FocusReason.OtherFocusReason)
        self._build_tray()
        self._quick_whitelist_shortcuts = []
        for keys, callback in (("Ctrl+L", self._open_whitelist), ("Ctrl+K", self._focus_search),
                               ("Ctrl+Shift+D", lambda: self._clipboard_whitelist("direct")),
                               ("Ctrl+Shift+P", lambda: self._clipboard_whitelist("vpn"))):
            shortcut = QShortcut(keys, self)
            shortcut.activated.connect(callback)
            self._quick_whitelist_shortcuts.append(shortcut)


        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(2000)
        self.poll_timer.timeout.connect(self._poll)
        if preview:
            self._apply_status({"state": "stopped", "connected": False,
                "vpn_running": False, "paused": False, "version": APP_VERSION,
                "direct": None, "vpn": None, "active": None, "errors": None,
                "physical": "", "dns": "DoH", "vendor_installed": True,
                "message": "界面预览 · 未启动网络服务", "logs": [], "session_path": ""})
            self.service_chip.setText("预览模式 · 不改变网络")
            self.primary.setText("启动伴航")
            self.footer.setText("界面预览不会启动快橙、保活或分流，也不会改变系统代理。")
        else:
            self._submit("initialize")

    def _update_window_mask(self):
        if self.isMaximized() or self.isFullScreen():
            self.clearMask()
        else:
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(self.rect()), 18, 18)
            self.setMask(QRegion(shape.toFillPolygon().toPolygon()))

    def event(self, event):
        result = super().event(event)
        if getattr(self, "_window_shape_ready", False) and event.type() in (
            QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.WindowStateChange,
            QEvent.Type.DevicePixelRatioChange,
        ):
            self._update_window_mask()
        return result

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(event.rect(), color("base"))
        painter.end()
        super().paintEvent(event)

    def _app_icon(self) -> QIcon:
        logo = Logo(64)
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        logo.render(pixmap)
        return QIcon(pixmap)

    def _build_ui(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        shell = QVBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        bar = DragBar()
        bar.setFixedHeight(64)
        header = QHBoxLayout(bar)
        header.setContentsMargins(30, 0, 15, 0)
        header.setSpacing(4)
        header.addWidget(Logo(23))
        header.addWidget(_label(APP_NAME, "WindowBrand"))
        header.addStretch(3)
        search = _card("CommandBar")
        search.setMaximumWidth(394)
        search.setFixedHeight(35)
        search.setMinimumWidth(298)
        box = QHBoxLayout(search)
        box.setContentsMargins(9, 0, 4, 0)
        box.setSpacing(1)
        self.query = QLineEdit()
        self.query.setObjectName("SearchEntry")
        self.query.setAccessibleName("必应搜索词")
        self.query.setMaxLength(1024)
        self.query.setPlaceholderText("必应搜索    Ctrl+K")
        self.query.setToolTip("回车使用高亮的一版。小红书等常用国内网站优先直连，其他查询保留国际版。")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(lambda: self._search(prefer_international(self.query.text())))
        self.search_buttons = {}
        box.addWidget(self.query, 1)
        for intl, text, tip in ((False, "国内版", "cn.bing.com · 伴航直连"),
                                (True, "国际版", "www.bing.com · 伴航走快橙，回车搜索")):
            button = _button(text, "SearchChoice", tip)
            self.search_buttons[intl] = button
            button.setFixedSize(58, 28)
            button.setAccessibleName("必应搜索" + text)
            button.clicked.connect(lambda checked=False, international=intl: self._search(international))
            box.addWidget(button)
        self.query.textChanged.connect(self._update_search_choice)
        self._update_search_choice("")
        header.addWidget(search, 14)
        header.addStretch(2)
        self.whitelist_button = _button("白名单", "WindowControl", "Ctrl+L 打开分流白名单")
        self.whitelist_button.setFixedSize(58, 32)
        self.whitelist_button.clicked.connect(self._open_whitelist)
        header.addWidget(self.whitelist_button)
        self.background_button = _button("后台", "WindowControl", "收起至通知区，继续保活和分流")
        self.background_button.setFixedSize(46, 32)
        self.background_button.clicked.connect(self._hide_to_tray)
        header.addWidget(self.background_button)
        header.addSpacing(10)
        for glyph, title, action in (("−", "最小化", self.showMinimized), ("□", "切换最大化", self._maximize),
                                    ("×", "关闭", self.close)):
            btn = _button(glyph, "WindowControl", title)
            btn.setFixedSize(33, 30)
            btn.setAccessibleName(title)
            btn.clicked.connect(action)
            header.addWidget(btn)
        shell.addWidget(bar)
        content = QVBoxLayout()
        content.setContentsMargins(34, 0, 34, 0)
        self.pages = PageDeck()
        for builder in (self._overview_page, self._activity_page, self._settings_page, self._about_page, self._vendor_page):
            self.pages.addWidget(builder())
        content.addWidget(self.pages)
        shell.addLayout(content, 1)

        dock = _card("LaunchBar")
        dock.setFixedHeight(70)
        foot = QHBoxLayout(dock)
        foot.setContentsMargins(31, 0, 32, 0)
        foot.setSpacing(6)
        self.nav = QButtonGroup(self)
        for i, title in enumerate(("主页", "记录", "设置", "关于", "快橙")):
            btn = _button(title, "Nav")
            btn.setCheckable(True)
            btn.setFixedSize(62, 32)
            self.nav.addButton(btn, i)
            foot.addWidget(btn)
        self.nav.button(0).setChecked(True)
        self.nav.idClicked.connect(self._navigate)
        self.guide = NavGuide(dock)
        dock.installEventFilter(self)
        foot.addStretch()
        self.primary = _button("启动伴航", "Launch")
        self.primary.setFixedSize(125, 37)
        self.primary.setEnabled(False)
        self.primary.clicked.connect(self._toggle)
        foot.addWidget(self.primary)
        shell.addWidget(dock)
        QTimer.singleShot(0, self, lambda: self.guide.select(self.nav.checkedButton(), False))

    def _update_search_choice(self, text):
        target = prefer_international(text)
        for international, button in self.search_buttons.items():
            button.suggested = international == target
            button.setToolTip(("回车搜索 · " if button.suggested else "") +
                              ("国际版走快橙" if international else "国内版直连"))
            button.update()

    def _focus_search(self):
        self.query.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.query.selectAll()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Resize):
            if hasattr(self, "guide") and watched is self.guide.parent():
                self.guide.select(self.nav.checkedButton(), False)
        return super().eventFilter(watched, event)

    def _maximize(self):
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def _overview_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 28)
        layout.setSpacing(0)
        self.physical_label = ElidedLabel("", "muted", auto_tooltip=True)
        self.foreign_label = ElidedLabel("", "muted", auto_tooltip=True)
        self.fork = RouteDisplay(self.physical_label, self.foreign_label)
        layout.addWidget(self.fork, 1)

        base = QHBoxLayout()
        base.setSpacing(18)
        hero = QVBoxLayout()
        hero.setSpacing(5)
        self.hero_title = _label("正在连接…", "SceneTitle")
        self.hero_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hero.addWidget(self.hero_title)
        self.hero_description = _label("", "SceneCaption")
        self.hero_description.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hero.addWidget(self.hero_description)
        self.message_label = ElidedLabel("", "feedback", 1, hide_when_empty=True, auto_tooltip=True)
        hero.addWidget(self.message_label)
        base.addLayout(hero, 1)

        options = QWidget()
        options.setFixedWidth(328)
        features = QVBoxLayout(options)
        features.setContentsMargins(0, 0, 0, 0)
        features.setSpacing(10)
        features.addStretch()
        first = QHBoxLayout()
        first.setSpacing(10)
        first.addStretch()
        self.retry_direct = _button("重试", "TextButton")
        self.retry_direct.setFixedSize(36, 26)
        self.retry_direct.clicked.connect(lambda: self._request_wechat_direct(True))
        first.addWidget(self.retry_direct)
        self.wechat_direct_status = InlineState("等待启动", "neutral", STATUS_RULES)
        first.addWidget(self.wechat_direct_status)
        self.wechat_direct_switch = ToggleSwitch("微信与 QQ 直连", bold=False)
        self.wechat_direct_switch.trailing = True
        self.wechat_direct_switch.setFixedWidth(162)
        self.wechat_direct_switch.clicked.connect(self._toggle_wechat_direct)
        first.addWidget(self.wechat_direct_switch)
        features.addLayout(first)
        second = QHBoxLayout()
        second.setSpacing(10)
        second.addStretch()
        self.claude_protection_status = InlineState("未开启", "neutral", STATUS_RULES)
        second.addWidget(self.claude_protection_status)
        self.claude_protection_switch = ToggleSwitch("Claude 出口保护", bold=False)
        self.claude_protection_switch.trailing = True
        self.claude_protection_switch.setFixedWidth(162)
        self.claude_protection_switch.clicked.connect(self._toggle_claude_protection)
        second.addWidget(self.claude_protection_switch)
        features.addLayout(second)
        self.claude_protection_feedback = ElidedLabel("", "feedback", 1, hide_when_empty=True, auto_tooltip=True)
        features.addWidget(self.claude_protection_feedback)
        features.addStretch()
        base.addWidget(options)
        layout.addLayout(base)
        return page

    def _search(self, international):
        if self.preview:
            self.message_label.setText("预览模式不会发起搜索。")
            return
        text = self.query.text().strip()
        if not text:
            self.query.setFocus()
            return
        if not QDesktopServices.openUrl(QUrl(bing_address(text, international))):
            self.message_label.setText("无法打开默认浏览器。")

    def _activity_page(self):
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 12, 0, 16)
        box.setSpacing(10)
        header = QHBoxLayout()
        header.setSpacing(10)
        header.addWidget(_label("会话记录", "GroupTitle"))
        self.logs_count = StatusPill("0 条", "neutral")
        header.addWidget(self.logs_count)
        self.session_detail = ElidedLabel("", "muted", 1, auto_tooltip=True)
        header.addWidget(self.session_detail, 1)
        self.route_chip = StatusPill("待启动", "neutral", STATUS_RULES)
        header.addWidget(self.route_chip)
        self.open_vpn = _button("打开快橙", "TextButton")
        self.open_vpn.setFixedSize(72, 30)
        self.open_vpn.clicked.connect(self._open_vendor)
        header.addWidget(self.open_vpn)
        box.addLayout(header)
        counters = QHBoxLayout()
        counters.setContentsMargins(0, 7, 0, 9)
        self.metrics = {}
        for key, label in (("direct", "直连累计"), ("vpn", "代理累计"), ("active", "活跃连接"), ("errors", "异常累计")):
            self.metrics[key] = Metric(label)
            counters.addWidget(self.metrics[key], 1)
        box.addLayout(counters)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.log_view.setPlaceholderText("暂无运行记录。启动伴航后，事件会显示在这里。")
        self.log_view.setMaximumBlockCount(300)
        self.log_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.log_view.customContextMenuRequested.connect(self._log_whitelist_menu)
        box.addWidget(self.log_view, 1)
        self.session_label = ElidedLabel("当前没有会话", "caption", auto_tooltip=True)
        self.session_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(self.session_label)
        diagnostic_row = QHBoxLayout()
        diagnostic_row.setSpacing(8)
        diagnostic_text = QVBoxLayout()
        diagnostic_text.setSpacing(3)
        self.diagnostics_status = _label("连接监测 · 等待状态", "SettingName")
        self.diagnostics_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        diagnostic_text.addWidget(self.diagnostics_status)
        self.diagnostics_message = ElidedLabel("暂无诊断会话。", "muted", 2)
        self.diagnostics_message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        diagnostic_text.addWidget(self.diagnostics_message)
        self.diagnostics_feedback = ElidedLabel("", "feedback", 2, hide_when_empty=True, auto_tooltip=True)
        diagnostic_text.addWidget(self.diagnostics_feedback)
        diagnostic_row.addLayout(diagnostic_text, 1)
        self.diagnostics_deep_button = _button("深度记录", "Ghost", "点击后请求 Windows 管理员授权，仅用于补充本机诊断记录。")
        self.diagnostics_deep_button.clicked.connect(self._start_deep_diagnostics)
        diagnostic_row.addWidget(self.diagnostics_deep_button)
        self.diagnostics_export_button = _button("导出诊断日志", "Ghost", "将已有记录保存为 ZIP，停止伴航后也可导出。")
        self.diagnostics_export_button.clicked.connect(self._export_diagnostics)
        diagnostic_row.addWidget(self.diagnostics_export_button)
        box.addLayout(diagnostic_row)
        box.addWidget(_label("普通监测随伴航启动。深度记录需要 Windows 管理员授权。", "Caption", True))
        return page

    def _settings_page(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        page = QWidget()
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 12, 16, 14)
        box.setSpacing(6)
        box.addWidget(_label("外观", "GroupTitle"))
        appearance = _card("SettingRow")
        design = QVBoxLayout(appearance)
        design.setContentsMargins(0, 8, 0, 12)
        design.setSpacing(4)
        theme_row = QHBoxLayout()
        theme_copy = QVBoxLayout()
        theme_copy.setSpacing(5)
        theme_copy.addWidget(_label("界面主题", "SettingName"))
        theme_copy.addWidget(_label("记住这台电脑上的选择。", "Muted", True))
        theme_row.addLayout(theme_copy, 1)
        self.theme_choices = QButtonGroup(self)
        self.theme_choices.setExclusive(True)
        for index, (mode, title) in enumerate((("dark", "深色"), ("light", "浅色"))):
            choice = _button(title, "Ghost")
            choice.setCheckable(True)
            choice.setFixedSize(76, 34)
            choice.setChecked(mode == self.appearance["theme"])
            self.theme_choices.addButton(choice, index)
            choice.clicked.connect(lambda checked=False, selected=mode: self._select_theme(selected))
            theme_row.addWidget(choice)
        design.addLayout(theme_row)


        self.appearance_notice = _label("", "Muted", True)
        design.addWidget(self.appearance_notice)
        box.addWidget(appearance)
        box.addSpacing(6)
        heading = _label("连接管理", "GroupTitle")
        box.addWidget(heading)
        safety = _card("SettingRow")
        guard = QVBoxLayout(safety)
        guard.setContentsMargins(0, 8, 0, 13)
        guard.setSpacing(5)
        safety_top = QHBoxLayout()
        self.guard_switch = ToggleSwitch("仅在我的手机热点上启动伴航")
        self.guard_switch.setAccessibleName("校园网防误连，仅在我的手机热点上启动伴航")
        self.guard_switch.clicked.connect(self._toggle_guard)
        safety_top.addWidget(self.guard_switch)
        self.guard_status = ElidedLabel("", "muted", 1, auto_tooltip=True)
        safety_top.addWidget(self.guard_status, 1)
        guard.addLayout(safety_top)
        guard.addWidget(_label("换到校园网、插网线或无法识别网络时，伴航会停止分流和自动重连。快橙自身仍可能联网，换网前请先退出快橙。", "Muted", True))
        box.addWidget(safety)
        keepalive = _card("SettingRow")
        row = QHBoxLayout(keepalive)
        row.setContentsMargins(0, 9, 0, 14)
        text = QVBoxLayout()
        text.setSpacing(7)
        text.addWidget(_label("断线自动重连", "SettingName"))
        text.addWidget(_label("检测到快橙断线后重试。暂停保活时，国内分流继续生效。", "Muted", True))
        row.addLayout(text, 1)
        row.addSpacing(14)
        self.pause_button = _button("暂停保活")
        self.pause_button.clicked.connect(self._pause)
        row.addWidget(self.pause_button)
        box.addWidget(keepalive)
        outlet = _card("SettingRow")
        outlet_box = QVBoxLayout(outlet)
        outlet_box.setContentsMargins(0, 9, 0, 14)
        outlet_top = QHBoxLayout()
        outlet_top.addWidget(_label("双网卡时的直连出口", "SettingName"))
        outlet_top.addStretch()
        self.outlets = QButtonGroup(self)
        for i, (key, name) in enumerate((("auto", "不指定"), ("wifi", "Wi-Fi"), ("ethernet", "有线网卡"))):
            option = _button(name, "Ghost")
            option.setFixedSize(94, 34)
            option.setCheckable(True)
            option.setChecked(key == self.appearance["direct_preference"])
            option.clicked.connect(lambda checked=False, value=key: self._choose_interface(value))
            self.outlets.addButton(option,i)
            outlet_top.addWidget(option)
        outlet_box.addLayout(outlet_top)
        self.network_hint = _label("选择用于直连的网卡。快橙仍自行选择网络，无法保证使用手机流量。", "Muted", True)
        outlet_box.addWidget(self.network_hint)
        box.addWidget(outlet)
        routing = _card("SettingRow")
        routing_box = QVBoxLayout(routing)
        routing_box.setContentsMargins(0, 9, 0, 14)
        routing_box.setSpacing(10)
        routing_box.addWidget(_label("临时国内分流", "SettingName"))
        routing_box.addWidget(_label("网页按域名和 IPv4 地址分流。微信、QQ 直连要单独授权，只为识别到的国内目标及核验过的微信服务地址添加临时路由。同一目标 IP 的其他应用也会直连。", "Muted", True))
        routing_box.addWidget(_label("已建立的连接可能仍走原线路。新功能不保证首次连接、音视频 UDP 或 IPv6 直连。停止伴航会清理临时路由。", "Muted", True))
        self.wechat_direct_message = ElidedLabel("", "muted", 2, auto_tooltip=True)
        routing_box.addWidget(self.wechat_direct_message)
        routing_box.addWidget(_label("Claude 出口保护", "SettingName"))
        self.claude_protection_message = ElidedLabel("", "muted", 2, auto_tooltip=True)
        routing_box.addWidget(self.claude_protection_message)
        box.addWidget(routing)
        box.addSpacing(6)
        box.addWidget(_label("白名单与后台", "GroupTitle"))
        whitelist = _card("SettingRow")
        whitelist_box = QHBoxLayout(whitelist)
        whitelist_box.setContentsMargins(0, 9, 0, 14)
        whitelist_copy = QVBoxLayout()
        whitelist_copy.addWidget(_label("常用网址白名单", "SettingName"))
        whitelist_copy.addWidget(_label("固定直连或 VPN 后，命中域名跳过自动分流判断。支持粘贴网址、批量添加和最近连接一键设置。", "Muted", True))
        whitelist_box.addLayout(whitelist_copy, 1)
        manage = _button("管理白名单", "Ghost")
        manage.clicked.connect(self._open_whitelist)
        whitelist_box.addWidget(manage)
        box.addWidget(whitelist)
        behavior = _card("SettingRow")
        behavior_box = QVBoxLayout(behavior)
        behavior_box.setContentsMargins(0, 9, 0, 14)
        behavior_box.setSpacing(10)
        behavior_box.addWidget(_label("关闭与后台运行", "SettingName"))
        behavior_box.addWidget(_label("关闭窗口会停止本窗口启动的会话，快橙继续运行。选择「后台」保留分流，可从通知区重新打开。", "Muted", True))
        box.addWidget(behavior)
        box.addSpacing(6)
        box.addWidget(_label("恢复", "GroupTitle"))
        recovery = _card("SettingRow")
        recovery_row = QHBoxLayout(recovery)
        recovery_row.setContentsMargins(0, 9, 0, 14)
        recovery_text = QVBoxLayout()
        recovery_text.setSpacing(7)
        recovery_text.addWidget(_label("恢复残留设置", "SettingName"))
        recovery_text.addWidget(_label("意外关机后可尝试恢复伴航留下的临时代理。", "Muted", True))
        recovery_row.addLayout(recovery_text, 1)
        recovery_row.addSpacing(14)
        self.restore_button = _button("恢复设置", "Ghost")
        self.restore_button.clicked.connect(lambda: self._submit("restore"))
        recovery_row.addWidget(self.restore_button)
        box.addWidget(recovery)
        box.addStretch()
        scroll.setWidget(page)
        return scroll


    def _apply_appearance_theme(self, mode):
        QApplication.instance().setProperty("appearanceTheme", mode)
        QApplication.instance().setStyleSheet(stylesheet_for(mode))
        apply_application_palette(QApplication.instance(), mode)
        for button in self.nav.buttons():
            button.update()
        self.theme_choices.button(0 if mode == "dark" else 1).setChecked(True)
        self.update()

    def _select_theme(self, mode):
        if mode not in ("light", "dark"):
            return False
        self.appearance["theme"] = mode
        self._apply_appearance_theme(mode)

        self.appearance_notice.setText("深色模式已开启。" if mode == "dark" else "浅色模式已开启。")
        self._save_appearance()
        return True

    def _render_guard(self):
        idle = self._status.get("state") in ("stopped", "error") and not self._owned and not self._busy_action
        self.guard_switch.setChecked(self._guard_mode is not False)
        pending = self._guard_task is not None
        self.guard_switch.setEnabled(idle and not pending and not self._closing)
        if pending:
            hint = "正在核对网络…" if self._guard_task.enable else "正在关闭…"
        elif self._guard_mode is None:
            hint = "配置异常，已阻止启动。请先关闭再重新登记。"
        elif not idle:
            hint = ("已开启" if self._guard_mode else "未开启") + "，停止伴航后可以修改。"
        elif self._guard_feedback:
            hint = self._guard_feedback
        else:
            hint = "已登记热点。更换热点请先关闭再开启。" if self._guard_mode else "未开启。请先连上自己的手机热点。"
        self.guard_status.setText(hint)

    def _toggle_guard(self, checked):
        self.guard_switch.setChecked(self._guard_mode is not False)
        if self.preview:
            self._guard_feedback = "预览模式不读取或登记网络。"
            self._render_guard()
            return
        if not self.guard_switch.isEnabled() or self._guard_task or self._closed:
            return
        question = ("确认现在只连接着你自己的手机热点？\n\n将按当前 Wi-Fi 网络配置名和网卡识别热点，只保存本机校验值。同名网络可能被误认。检测有间隔，无法阻止快橙自己的联网或重连。\n\n连接校园网前，仍请先断开并退出快橙。"
                    if checked else "关闭后将清除已登记的热点。伴航可能在校园网等其他网络上启动并尝试重连。")
        choice = QMessageBox.question(self, "登记当前手机热点" if checked else "关闭校园网防误连",
            question, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Cancel)
        if choice != QMessageBox.StandardButton.Yes or not self.guard_switch.isEnabled() or self._closed:
            return
        self._guard_feedback = ""
        task = self._guard_task = GuardTask(self._guard_path, checked)
        task.signals.succeeded.connect(self._guard_saved)
        task.signals.failed.connect(self._guard_failed)
        task.signals.finished.connect(self._guard_finished)
        self._render_controls()
        self.appearance_pool.start(task)

    @Slot(str, object)
    def _guard_saved(self, _, enabled):
        self._guard_mode = enabled
        self._guard_feedback = "已登记当前热点。" if enabled else "已关闭并清除登记。"

    @Slot(str, str)
    def _guard_failed(self, _, hint):
        self._guard_feedback = hint

    @Slot(str)
    def _guard_finished(self, _):
        self._guard_task = None
        self._render_controls()

    def _choose_interface(self, value):
        if value not in ("auto", "wifi", "ethernet"):
            return
        self.appearance["direct_preference"] = value
        self.network_hint.setText("只有一张网卡时仍用该网卡。多出口时按这里的选择直连，不改变快橙本身使用的线路。")
        self._save_appearance()

    def _save_appearance(self):
        # One worker serializes saves, preserving the last choice on rapid clicks.
        task = AppearanceTask(self.appearance_path, self.appearance)
        if self.preview and self.appearance_path == _appearance_file():
            return
        self._appearance_tasks.append(task)
        task.signals.failed.connect(self._appearance_save_failed)
        task.signals.finished.connect(self._appearance_saved)
        self.appearance_pool.start(task)

    @Slot(str)
    def _appearance_save_failed(self, message):
        self.appearance_notice.setText(f"偏好暂未保存：{message}")

    @Slot(object)
    def _appearance_saved(self, task):
        if task in self._appearance_tasks:
            self._appearance_tasks.remove(task)

    def _about_page(self):
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 12, 0, 18)
        box.setSpacing(10)
        box.addStretch()
        brand = QHBoxLayout()
        brand.addWidget(Logo(47))
        brand.addSpacing(8)
        brand.addWidget(_label(APP_NAME, "Headline"))
        brand.addSpacing(6)
        brand.addWidget(_label(f"Windows 桌面版  ·  {APP_VERSION}", "Muted"))
        brand.addStretch()
        self.service_chip = StatusPill("正在连接本地服务", "neutral", STATUS_RULES)
        brand.addWidget(self.service_chip)
        box.addLayout(brand)
        box.addSpacing(20)
        for title, body in (
            ("连接与保活", "点击「启动伴航」后开始临时分流与保活。打开窗口时每 2 秒刷新状态，后台时每 5 秒刷新。"),
            ("快橙账号", "登录和线路选择由快橙客户端处理，伴航不接收或保存快橙密码。"),
            ("键盘快捷键", "Ctrl+K  必应搜索      Ctrl+L  管理白名单      Ctrl+Shift+D  剪贴板网址直连      Ctrl+Shift+P  剪贴板网址走 VPN"),
        ):
            box.addWidget(_label(title, "SettingName"))
            box.addWidget(_label(body, "Muted", True))
            box.addSpacing(8)
        box.addStretch(2)
        self.footer = ElidedLabel("关闭窗口将停止本窗口启动的会话。", "caption", 1, auto_tooltip=True)
        box.addWidget(self.footer)
        return page

    def _vendor_page(self):
        page = QWidget()
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 4)
        layout.setSpacing(22)

        info = QWidget()
        info.setMaximumWidth(230)
        details = QVBoxLayout(info)
        details.setContentsMargins(0, 4, 0, 0)
        details.setSpacing(12)
        details.addWidget(_label("快橙", "VendorTitle"))
        details.addWidget(_label("登录、选择线路和连接，\n都在这里完成。", "Body", True))
        self.vendor_notice = _label("点击「在此打开」，显示快橙原界面。", "Feedback", True)
        details.addWidget(self.vendor_notice)
        self.vendor_embed_button = _button("在此打开", "Primary")
        self.vendor_embed_button.clicked.connect(self._request_vendor_embed)
        details.addWidget(self.vendor_embed_button)
        self.vendor_detach_button = _button("独立窗口", "Ghost")
        self.vendor_detach_button.setEnabled(False)
        self.vendor_detach_button.clicked.connect(self._detach_vendor)
        details.addWidget(self.vendor_detach_button)
        expand = _button("展开界面", "Ghost")
        expand.clicked.connect(lambda: self.showMaximized())
        details.addWidget(expand)
        details.addStretch()
        details.addWidget(_label("选择「独立窗口」或关闭伴航后，快橙会恢复原来的窗口并继续运行。", "Caption", True))
        layout.addWidget(info)

        # Keep the official portrait window inside a dedicated screen area.
        # Its native parent and DPI context remain unchanged.
        viewport = QScrollArea()
        viewport.setWidgetResizable(True)
        viewport.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        viewport.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        viewport.setMinimumWidth(360)
        viewport.setMaximumWidth(480)
        self.vendor_host = VendorHost()
        self.vendor_host.setMinimumSize(340, 480)
        self.vendor_host.changed.connect(self._vendor_host_changed)
        placeholder = QVBoxLayout(self.vendor_host)
        placeholder.setContentsMargins(22, 20, 22, 20)
        placeholder.addStretch()
        slot_title = _label("快橙原界面", "SectionTitle")
        slot_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.addWidget(slot_title)
        slot_hint = _label("点击左侧「在此打开」\n区域较小时，点击「展开界面」", "Muted", True)
        slot_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.addWidget(slot_hint)
        placeholder.addStretch()
        viewport.setWidget(self.vendor_host)
        layout.addWidget(viewport, 1)
        return page

    @Slot(str, bool)
    def _vendor_host_changed(self, message, attached):
        self.vendor_notice.setText(message)
        self.vendor_embed_button.setText("已在此打开" if attached else "重新打开")
        self.vendor_embed_button.setEnabled(not attached and not self._closing)
        self.vendor_detach_button.setEnabled(attached and not self._closing)

    def _request_vendor_embed(self):
        if self.preview:
            self.vendor_notice.setText("界面预览不会打开或接管快橙。")
            return
        self._vendor_auto_embed = True
        self._vendor_probe_attempts = 0
        self._vendor_probe_at = 0.0
        self.vendor_detach_button.setEnabled(not self._closing)
        if self.vendor_host.is_attached:
            return
        if self._vendor_launch_pending or self._busy_action:
            self.vendor_notice.setText("正在处理操作，请稍候。")
            return
        if self._status.get("vpn_running"):
            self._probe_vendor()
        else:
            self._vendor_launch_pending = True
            self.vendor_notice.setText("正在打开快橙…")
            self._submit("open_vpn" if self._status.get("vendor_installed", True) else "install_vpn", {"embed": True})

    def _probe_vendor(self):
        now = time.monotonic()
        if self._vendor_probe_attempts >= 5 or now - self._vendor_probe_at < 2:
            return
        self._vendor_probe_at = now
        self._vendor_probe_attempts += 1
        self.vendor_host.request_attach()

    def _detach_vendor(self):
        self._vendor_auto_embed = False
        self._vendor_launch_pending = False
        try:
            if not self.vendor_host.detach():
                raise RuntimeError("快橙窗口尚未恢复，请重试。")
            self.vendor_notice.setText("快橙已恢复为独立窗口。")
        except Exception as exc:
            self.vendor_notice.setText(f"暂未恢复独立窗口：{exc}")
            self.vendor_detach_button.setEnabled(True)

    def _open_whitelist(self):
        if self._closed or self._closing:
            return
        if not self.isVisible():
            self._show_window()
        if self._whitelist_dialog is not None:
            self._whitelist_dialog.show()
            self._whitelist_dialog.raise_()
            self._whitelist_dialog.activateWindow()
            self._whitelist_dialog.input.setFocus()
            return
        dialog = WhitelistDialog(self, button_factory=_button, preview=self.preview)
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        self._whitelist_dialog = dialog
        # The official client is an independent native window. Hide its slot
        # while the editor is open so it cannot cover the editor's controls.
        self._whitelist_vendor_hidden = self.vendor_host.isVisible()
        if self._whitelist_vendor_hidden:
            self.vendor_host.hide()
        dialog.action_requested.connect(self._whitelist_action)
        dialog.finished.connect(self._whitelist_finished)
        if self.preview:
            dialog.apply_document({"version": 1, "revision": 0, "rules": [], "active": False})
        else:
            copied = QApplication.clipboard().text()
            if len(copied) <= 16384:
                try:
                    # Only prefill a recognizable single address, stripped of
                    # any query, path, userinfo and credentials.
                    dialog.fill_text(normalize_target(copied))
                except WhitelistError:
                    pass
            self._submit("whitelist-list")
        dialog.show()
        dialog.input.setFocus()

    def _whitelist_finished(self):
        dialog = self._whitelist_dialog
        self._whitelist_dialog = None
        if self._whitelist_vendor_hidden:
            self.vendor_host.show()
        self._whitelist_vendor_hidden = False
        if dialog is not None:
            dialog.deleteLater()

    def _whitelist_action(self, action, payload):
        if not self.preview and not self._closed and not self._closing:
            self._submit(action, payload)

    def _clipboard_whitelist(self, mode):
        if self.preview:
            self.message_label.setText("预览模式不会读取剪贴板或保存白名单。")
            return
        text = QApplication.clipboard().text()
        if not text.strip():
            self._open_whitelist()
            self._whitelist_dialog.show_error("剪贴板里没有网址，请粘贴或输入域名。")
            return
        self._whitelist_action("whitelist-add", {"text": text, "mode": mode, "subdomains": True})

    def _log_whitelist_menu(self, position):
        menu = self.log_view.createStandardContextMenu()
        cursor = self.log_view.cursorForPosition(position)
        hosts = recent_destinations([cursor.block().text()])
        if hosts:
            host = hosts[0]["host"]
            menu.addSeparator()
            for mode, title in (("direct", "固定直连"), ("vpn", "固定 VPN")):
                action = menu.addAction(title + " · " + host)
                action.triggered.connect(lambda checked=False, target=host, route=mode: self._whitelist_action(
                    "whitelist-add", {"text": target, "mode": route, "subdomains": True}))
        menu.exec(self.log_view.mapToGlobal(position))

    def _build_tray(self):
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip(APP_NAME)
        menu = QMenu()
        show_action = QAction("打开伴航", self)
        show_action.triggered.connect(self._show_window)
        menu.addAction(show_action)
        self.tray_toggle = QAction("启动伴航", self)
        self.tray_toggle.triggered.connect(self._toggle)
        menu.addAction(self.tray_toggle)
        open_action = QAction("打开快橙", self)
        open_action.triggered.connect(self._open_vendor)
        menu.addAction(open_action)
        whitelist_action = QAction("添加网址白名单…", self)
        whitelist_action.triggered.connect(self._open_whitelist)
        menu.addAction(whitelist_action)
        for mode, title in (("direct", "剪贴板网址 → 直连"), ("vpn", "剪贴板网址 → VPN")):
            action = QAction(title, self)
            action.triggered.connect(lambda checked=False, selected=mode: self._clipboard_whitelist(selected))
            menu.addAction(action)
        menu.addSeparator()
        exit_action = QAction("退出并恢复设置", self)
        exit_action.triggered.connect(self.close)
        menu.addAction(exit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    @Slot(int)
    def _navigate(self, index, open_vendor=True):
        if not 0 <= index < self.pages.count():
            return
        previous = self.pages.currentIndex()
        if previous != index:
            self.pages.setCurrentIndex(index)
            self.pages.update()
        self.nav.button(index).setChecked(True)
        self.guide.select(self.nav.button(index))
        if index == 1:
            self._show_log_lines(self._pending_logs)
        if index == 4 and previous != index and open_vendor:
            self._request_vendor_embed()

    def _submit(self, action, payload=None):
        if self.preview:
            self.message_label.setText("当前是界面预览，未执行网络或安装操作。")
            return
        if action in self._tasks or self._closed:
            return
        if action not in ("status", "initialize", "whitelist-list", "diagnostics-export", "diagnostics-deep-start", "claude-protection-enable", "claude-protection-disable", "session-direct-enable", "session-direct-disable"):
            if self._busy_action:
                if action.startswith("whitelist-") and self._whitelist_dialog is not None:
                    self._whitelist_dialog.show_error("正在处理其他操作，请稍后重试。")
                    self._whitelist_dialog.set_busy(False)
                return
            self._busy_action = action

            if action in ("start", "stop", "restore"):
                self.hero_title.setText("正在启动…" if action == "start" else "正在恢复原设置…")
            if action == "start":
                # Close must also stop a Start that is still in progress.
                self._owned = True
            self._render_controls()
        if action.startswith("whitelist-") and action != "whitelist-list" and self._whitelist_dialog is not None:
            self._whitelist_dialog.set_busy(True)
        if action == "whitelist-list":
            self._whitelist_list_epoch = self._whitelist_mutation_epoch
        elif action.startswith("whitelist-"):
            self._whitelist_mutation_epoch += 1
        task = ServiceTask(action, payload)
        self._tasks[action] = task
        task.signals.succeeded.connect(self._task_succeeded)
        task.signals.failed.connect(self._task_failed)
        task.signals.finished.connect(self._task_finished)
        self.pool.start(task)
        if action.startswith(("diagnostics-", "claude-protection-", "session-direct-")):
            self._render_controls()

    @Slot(str, object)
    def _task_succeeded(self, action, result):
        self._errors = 0
        self.service_chip.setText("本地服务已连接")
        if action.startswith("session-direct-"):
            if isinstance(result, dict):
                direct = result.get("session_direct")
                if isinstance(direct, dict):
                    self._status["session_direct"] = dict(direct)
                message = result.get("message")
            else:
                message = None
            self._wechat_direct_feedback = ""
            self._render_wechat_direct()
            return
        if action.startswith("claude-protection-"):
            if isinstance(result, dict):
                status = result.get("status")
                if isinstance(status, dict) and "state" in status:
                    self._apply_status(status)
                else:
                    protection = result.get("claude_protection")
                    if not isinstance(protection, dict) and "enabled" in result:
                        protection = result
                    if isinstance(protection, dict):
                        self._status["claude_protection"] = dict(protection)
                message = result.get("message")
            else:
                message = None
            _set_compact_label_text(self.claude_protection_feedback, message or "操作已提交，请以出口保护状态为准。")
            return
        if action.startswith("diagnostics-"):
            if isinstance(result, dict):
                status = result.get("status")
                if isinstance(status, dict) and "state" in status:
                    self._apply_status(status)
                elif isinstance(result.get("diagnostics"), dict):
                    self._status["diagnostics"] = dict(result["diagnostics"])
                    self._apply_diagnostics(result["diagnostics"])
                path = result.get("path") or result.get("export_path")
                if action == "diagnostics-export":
                    message = result.get("message") or (f"诊断日志已保存：{path}" if path else "诊断日志已导出。")
                    if result.get("omissions"):
                        message += " 部分记录未包含，详见压缩包说明。"
                else:
                    message = result.get("message") or "已提交深度记录请求，请完成 Windows 管理员授权。"
            else:
                message = "诊断操作已完成。"
            self.diagnostics_feedback.setText(str(message))
            return
        if action.startswith("whitelist-"):
            if self._whitelist_dialog is not None and (action != "whitelist-list" or self._whitelist_list_epoch == self._whitelist_mutation_epoch):
                self._whitelist_dialog.apply_document(result)
            if action != "whitelist-list":
                message = result.get("message", "白名单已保存。")
                self.message_label.setText(message)
                if not self.isVisible() and self.tray.isVisible():
                    self.tray.showMessage(APP_NAME, message, QSystemTrayIcon.MessageIcon.Information, 2500)
        if action in ("open_vpn", "install_vpn") and self._vendor_launch_pending:
            self._vendor_launch_pending = False
            if self._vendor_auto_embed and not self._closed and not self._closing and self.pages.currentIndex() == 4:
                self.vendor_notice.setText("等待快橙窗口准备就绪…")
                self._probe_vendor()
        if action == "start" and isinstance(result, dict) and result.get("started") is False:
            # A CLI may have acquired the session after our preceding status poll.
            # Merely attaching to that session does not transfer close ownership.
            self._owned = False
            if self._closing:
                self._finish_close()
                return
        if isinstance(result, dict):
            status = result.get("status", result)
            if isinstance(status, dict) and "state" in status:
                self._apply_status(status)
        if action == "initialize":
            self.poll_timer.start()
        if action in ("stop", "restore") and self._status.get("state") == "stopped":
            self._owned = False
        if self._closing and action == "stop":
            if self._status.get("state") == "stopped":
                self._finish_close()
            else:
                self.poll_timer.start(1000)

    @Slot(str, str)
    def _task_failed(self, action, message):
        if action.startswith("session-direct-"):
            self._wechat_direct_feedback = f"微信直连操作未完成：{message}"
            self._render_wechat_direct()
            return
        if action.startswith("claude-protection-"):
            _set_compact_label_text(self.claude_protection_feedback, f"出口保护操作未完成：{message}")
            return
        if action.startswith("diagnostics-"):
            self.diagnostics_feedback.setText(f"诊断操作未完成：{message}")
            return
        if action.startswith("whitelist-"):
            if self._whitelist_dialog is not None:
                self._whitelist_dialog.show_error(message)
            self.message_label.setText(f"白名单操作未完成：{message}")
            return
        self._errors += 1
        self.service_chip.setText("本地服务 · 暂未响应")
        self.message_label.setText(f"操作未完成：{message}")
        if action in ("open_vpn", "install_vpn") and self._vendor_launch_pending:
            self._vendor_launch_pending = False
            self.vendor_notice.setText(f"暂未打开快橙：{message}")
        if action == "initialize":
            self.poll_timer.start(5000)
        if self._closing:
            # Keep a reviewable window open if restoration could not be confirmed.
            self._closing = False
            self._show_window()
            self.hero_title.setText("恢复尚未完成")
            self.hero_description.setText("本地服务暂未响应，请重试停止。")
            self.footer.setText("窗口保持打开，以便重新尝试恢复设置。")

    @Slot(str)
    def _task_finished(self, action):
        self._tasks.pop(action, None)
        if self._busy_action == action:
            self._busy_action = ""
        if action.startswith("whitelist-") and action != "whitelist-list" and self._whitelist_dialog is not None:
            self._whitelist_dialog.set_busy(False)
        self._render_controls()
        if self._closing and action != "stop" and not self._busy_action:
            self._submit("stop")

    def _poll(self):
        if not self._busy_action and not self._closed:
            self._submit("initialize" if not self._status or self._errors >= 3 else "status")
            if self._whitelist_dialog is not None and self._whitelist_dialog.isVisible():
                self._submit("whitelist-list")

    def _apply_status(self, status):
        self._status = dict(status)
        self._wechat_direct_feedback = ""
        state = status.get("state", "stopped")
        connected = bool(status.get("connected"))
        paused = bool(status.get("paused"))
        titles = {"stopped": "准备就绪", "starting": "正在启动…",
                  "running": "连接守护中" if connected else "等待快橙连接",
                  "stopping": "正在恢复设置…", "error": "需要检查连接"}
        if paused and state == "running":
            titles["running"] = "保活已暂停"
        self.hero_title.setText(titles.get(state, "读取状态中…"))
        self.fork.sync(state == "running" and bool(status.get("physical")), state == "running" and connected)
        descriptions = {
            "stopped": "国内网站走本地网络，海外网站走快橙。",
            "starting": "正在准备临时分流与连接保活，请稍候。",
            "running": "网站分流已启用，快橙连接正常。" if connected else "代理分流已启用，等待快橙连接。",
            "stopping": "正在停止保活与分流，并恢复启动前的代理设置。",
            "error": "请查看运行记录，检查网络与快橙状态。",
        }
        self.hero_description.setText(descriptions.get(state, "正在读取服务状态。"))
        for key, metric in self.metrics.items():
            metric.update_value(status.get(key))
        self.route_chip.setText("运行中" if state == "running" else "未启动" if state == "stopped" else "请检查网络" if state == "error" else "正在切换")
        self.physical_label.setText(str(status.get("physical") or "等待网卡") if state == "running" else "启动后生效")
        self.foreign_label.setText("快橙已连接" if connected else "等待快橙连接" if state == "running" else "快橙已打开" if status.get("vpn_running") else "快橙未运行")
        detail = str(status.get("message") or "")
        blocked = detail.startswith("热点防护") and state in ("stopped", "error")
        self.message_label.setText(detail if state == "error" or blocked else "")
        if blocked:
            self.hero_title.setText("热点防护已拦截")
            self.hero_description.setText("请立即检查快橙，切换到校园网前请先退出快橙。")
            if not self._guard_notice and self.tray.isVisible() and not self.preview:
                self.tray.showMessage("热点防护", "网络未通过核验。请检查快橙是否仍在连接。", QSystemTrayIcon.MessageIcon.Warning, 7000)
        self._guard_notice = blocked
        self.hero_description.setToolTip(detail)
        self.session_detail.setText(detail)
        self.session_label.setText(f"会话目录：{status['session_path']}" if status.get("session_path") else "当前没有会话")
        self._apply_diagnostics(status.get("diagnostics"))
        self.open_vpn.setText("打开快橙" if status.get("vendor_installed", True) else "安装快橙")
        logs = [str(line) for line in status.get("logs", []) or []][-300:]
        self._pending_logs = logs
        if self.pages.currentIndex() == 1:
            self._show_log_lines(logs)
        if blocked and (state == "stopped" or not status.get("session_path")):
            self._owned = False
        if self._closing and state == "stopped":
            self._owned = False
            self._finish_close()
            return
        if not self._owned and state in ("running", "starting"):
            self.footer.setText("当前会话由其他入口运行；关闭此窗口不会停止它。")
        else:
            self.footer.setText("关闭窗口会停止本次伴航。要保持分流，请选择「后台」。")
        self._render_controls()
        if self._vendor_auto_embed and self.pages.currentIndex() == 4 and not self.preview and not self._closing and status.get("vpn_running") and not self.vendor_host.is_attached:
            self._probe_vendor()

    def _show_log_lines(self, logs):
        if logs != self._last_logs:
            at_bottom = self.log_view.verticalScrollBar().value() >= self.log_view.verticalScrollBar().maximum() - 5
            old = self._last_logs
            if old and len(logs) >= len(old) and logs[:len(old)] == old:
                self.log_view.appendPlainText("\n".join(logs[len(old):]))
            else:
                self.log_view.setPlainText("\n".join(logs))
            self._last_logs = logs
            if at_bottom:
                self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())
            self.logs_count.setText(f"{len(logs)} 条")

    def _render_controls(self):
        state = self._status.get("state", "stopped")
        working = state in ("running", "starting", "stopping") or self._owned
        active = bool(self._busy_action) or self._closing or state in ("starting", "stopping")
        texts = {"start": "正在启动…", "stop": "正在恢复…", "restore": "正在恢复…"}
        self.primary.setText(texts.get(self._busy_action, "停止伴航" if working else "启动伴航"))
        self._render_guard()
        locked = not working and (self._guard_task is not None or self._guard_mode is None)
        self.primary.setEnabled(not active and not locked and (bool(self._status) or self.preview))
        self.primary.setToolTip("请在设置中重新登记手机热点。" if self._guard_mode is None else
                                "仅允许在登记的手机热点上启动" if self._guard_mode and not working else "")
        self.open_vpn.setEnabled(not self._busy_action and not self._closing)
        self.whitelist_button.setEnabled(not self._closing)
        self.pause_button.setEnabled(state == "running" and not active)
        self.pause_button.setText("恢复保活" if self._status.get("paused") else "暂停保活")
        self.restore_button.setEnabled(state in ("stopped", "error") and not active)
        self.background_button.setEnabled(not self._closing)
        self._render_claude_protection()
        self._render_wechat_direct()
        self.diagnostics_export_button.setEnabled(not self._closing and "diagnostics-export" not in self._tasks)
        self.diagnostics_export_button.setText("正在导出…" if "diagnostics-export" in self._tasks else "导出诊断日志")
        diagnostics = self._status.get("diagnostics") or {}
        deep_state = str(diagnostics.get("deep_state") or "").lower()
        deep_running = deep_state in ("starting", "pending", "requesting", "recording", "running", "active")
        self.diagnostics_deep_button.setEnabled(bool(diagnostics.get("active")) and not deep_running and not self._closing and "diagnostics-deep-start" not in self._tasks)
        waiting_for_authorization = deep_state in ("starting", "pending", "requesting") or "diagnostics-deep-start" in self._tasks
        self.diagnostics_deep_button.setText("等待授权…" if waiting_for_authorization else "深度记录中" if deep_running else "深度记录")
        self.tray_toggle.setText("停止伴航" if working else "启动伴航")
        self.tray_toggle.setEnabled(not active and not locked)
        self.tray.setToolTip(f"{APP_NAME} · {self.hero_title.text()}")

    def _toggle(self):
        if not self.primary.isEnabled():
            return
        state = self._status.get("state", "stopped")
        self._submit("stop" if state in ("running", "starting", "stopping") or self._owned else "start")

    def _render_wechat_direct(self):
        direct = self._status.get("session_direct") or {}
        desired = direct.get("desired_enabled", True) is True
        state = direct.get("state", "stopped")
        busy = any(key.startswith("session-direct-") for key in self._tasks)
        self.wechat_direct_switch.setChecked(desired)
        self.wechat_direct_switch.setEnabled(not busy and not self._closing)
        titles = {"pending": "等待授权", "cancelled": "授权已取消", "waiting": "等待连接",
                  "error": "未生效", "stopping": "正在清理", "disabled": "已关闭"}
        title = titles.get(state, "随伴航启动" if desired else "已关闭")
        if state == "running":
            count = int(direct.get("count") or 0)
            title = f"已添加 {count} 条路由" if count > 0 else "等待连接"
            if not direct.get("enabled") or not desired:
                title = "未确认"
        self.wechat_direct_status.setText("正在设置" if busy else title)
        self.retry_direct.setVisible(state in ("cancelled", "error") and self._status.get("state") == "running")
        self.retry_direct.setEnabled(not busy and not self._closing)
        hint = "每次启动需 Windows 授权。仅为识别到的服务地址直连，停止时清理。"
        if not desired:
            hint = "微信与 QQ 的独立连接跟随系统路由。"
        if state not in ("stopped", "disabled"):
            hint = direct.get("message") or hint
        _set_compact_label_text(self.wechat_direct_message, self._wechat_direct_feedback or hint, limit=100)
        self.wechat_direct_status.setToolTip(str(hint))
        self.wechat_direct_switch.setToolTip(self.wechat_direct_message.toolTip())
        if self._wechat_direct_feedback:
            self.message_label.setText(self._wechat_direct_feedback)

    def _toggle_wechat_direct(self, _checked=False):
        desired = (self._status.get("session_direct") or {}).get("desired_enabled", True)
        self._request_wechat_direct(not desired)

    def _request_wechat_direct(self, enable):
        self._render_wechat_direct()
        if self.preview:
            self.wechat_direct_message.setText("预览模式不会更改网络设置。")
            return
        if self._closed or not self.wechat_direct_switch.isEnabled():
            return
        self._wechat_direct_feedback = ""
        self._submit("session-direct-enable" if enable else "session-direct-disable")

    def _render_claude_protection(self):
        protection = self._status.get("claude_protection")
        protection = protection if isinstance(protection, dict) else {}
        state = str(protection.get("state") or "disabled")
        pending = state == "pending" or any(action.startswith("claude-protection-") for action in self._tasks)
        checking = state == "checking"
        self.claude_protection_switch.setChecked(protection.get("enabled") is True and not checking)
        self.claude_protection_switch.setEnabled(not pending and not checking and not self._closing)
        titles = {"enabled": "已开启", "disabled": "未开启", "pending": "等待授权 / 处理中", "error": "需要检查"}
        title = "正在核验" if checking else "等待授权 / 处理中" if pending else titles.get(state, "状态待确认")
        if state == "enabled" and protection.get("enabled") is not True:
            title = "状态待确认"
        self.claude_protection_status.setText(title)
        message = "仅保护原生应用。在原项目终端手动运行 claude，退出伴航后规则仍有效。"
        if protection.get("message") and state not in ("disabled", "checking"):
            message += " " + str(protection["message"])
        if protection.get("interface_name"):
            message += f" 当前接口：{protection['interface_name']}。"
        apps = protection.get("apps")
        if isinstance(apps, list) and apps:
            message += f" 已识别 {len(apps)} 个程序。"
        _set_compact_label_text(self.claude_protection_message, message)
        self.claude_protection_switch.setToolTip(message)
        self.claude_protection_status.setToolTip(message)

    def _toggle_claude_protection(self, _checked=False):
        self._render_claude_protection()
        if self.preview:
            _set_compact_label_text(self.claude_protection_feedback, "界面预览不会修改出口保护或请求管理员授权。")
            return
        if not self.claude_protection_switch.isEnabled():
            return
        protection = self._status.get("claude_protection") or {}
        enabling = protection.get("enabled") is not True
        message = (
            "请先退出所有已有 Claude 会话，再开启保护；已建立的连接不一定能追溯拦截。\n\n"
            "请确认：当前已在快橙选择新加坡节点。程序不会自动验证节点国家。\n\n"
            "仅保护已识别的原生 claude.exe，不覆盖 Node 脚本版。若经其它本地代理转发，"
            "此开关无法保证代理程序的出口。\n\n"
            "需要 Windows 管理员授权。规则持续生效，关闭伴航不会解除，需从此开关关闭。\n\n"
            "此操作不会启动 Claude、读取凭据或切换节点，也不会更改命令路径或项目目录；"
            "你仍在原项目终端手动运行 claude。本机出口保护不能保证账号风控结果。"
            if enabling else
            "关闭出口保护需要 Windows 管理员授权，仅移除伴航自建的保护规则。\n"
            "这些规则不会随伴航关闭而自动移除。此操作不会启动或关闭 Claude，也不会切换节点。"
        )
        answer = QMessageBox.question(
            self, "开启 Claude 出口保护" if enabling else "关闭 Claude 出口保护", message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        current = self._status.get("claude_protection") or {}
        if self._closing or self._closed or current.get("state") in ("pending", "checking") or any(action.startswith("claude-protection-") for action in self._tasks) or (current.get("enabled") is True) != (not enabling):
            _set_compact_label_text(self.claude_protection_feedback, "出口保护状态已变化，请确认状态后重试。")
            return
        _set_compact_label_text(self.claude_protection_feedback, "正在请求 Windows 管理员授权…")
        self._submit("claude-protection-enable" if enabling else "claude-protection-disable", {"singapore_confirmed": True} if enabling else None)

    def _apply_diagnostics(self, diagnostics):
        diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
        if diagnostics.get("state") in ("error", "failed", "stale", "unknown"):
            title = "连接监测 · 需要检查"
        elif diagnostics.get("active"):
            title = "连接监测 · 记录中"
        elif diagnostics.get("session_path"):
            title = "连接监测 · 已保留记录"
        else:
            title = "连接监测 · 未启动"
        if diagnostics.get("incident_at"):
            title += " · 已捕获异常"
        self.diagnostics_status.setText(title)
        details = str(diagnostics.get("message") or ("本机记录可用于排查连接中断。" if diagnostics else "暂无诊断会话。"))
        if diagnostics.get("incident_at"):
            details += f" 异常时间：{diagnostics['incident_at']}"
        self.diagnostics_message.setText(details)
        self.diagnostics_message.setToolTip(str(diagnostics.get("session_path") or ""))

    def _export_diagnostics(self):
        if self.preview:
            self.diagnostics_feedback.setText("界面预览不会导出日志。")
            return
        if self._closing or "diagnostics-export" in self._tasks:
            return
        default = Path.home() / ("伴航诊断-" + time.strftime("%Y%m%d-%H%M%S") + ".zip")
        selected, _ = QFileDialog.getSaveFileName(self, "导出诊断日志", str(default), "ZIP 压缩包 (*.zip)")
        if not selected:
            return
        path = Path(selected).expanduser().absolute()
        if path.suffix.lower() != ".zip":
            path = Path(str(path) + ".zip")
        self.diagnostics_feedback.setText("正在整理本机诊断记录…")
        self._submit("diagnostics-export", {"path": str(path)})

    def _start_deep_diagnostics(self):
        if self.preview:
            self.diagnostics_feedback.setText("界面预览不会请求管理员授权。")
            return
        if not self.diagnostics_deep_button.isEnabled():
            return
        self.diagnostics_feedback.setText("正在请求 Windows 管理员授权；普通监测会继续运行。")
        self._submit("diagnostics-deep-start")

    def _open_vendor(self):
        if self.pages.currentIndex() == 4:
            self._request_vendor_embed()
        else:
            self._navigate(4)

    def _pause(self):
        self._submit("resume" if self._status.get("paused") else "pause")

    def _hide_to_tray(self):
        if self._whitelist_dialog is not None:
            self._whitelist_dialog.close()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.hide()

            if not self._tray_hint_shown:
                self.tray.showMessage(APP_NAME, "伴航继续运行。点击通知区图标可重新打开。",
                                      QSystemTrayIcon.MessageIcon.Information, 2500)
                self._tray_hint_shown = True
        else:
            self.showMinimized()
        self.poll_timer.setInterval(5000)

    def _show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()


        if not self.preview:
            self.poll_timer.setInterval(2000)
            self._poll()


    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._show_window()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "poll_timer"):
            self.poll_timer.setInterval(5000 if self.isMinimized() else 2000)

    def closeEvent(self, event):
        if self._whitelist_dialog is not None:
            self._whitelist_dialog.close()
        self._vendor_auto_embed = False
        self._vendor_launch_pending = False
        if hasattr(self, "vendor_host"):
            try:
                if not self.vendor_host.detach():
                    raise RuntimeError("请再点击一次「独立窗口」后退出。")
            except Exception as exc:
                self._closed = False
                self._closing = False
                self.vendor_notice.setText(f"快橙窗口恢复尚未完成：{exc}")
                self._navigate(4, open_vendor=False)
                self.vendor_detach_button.setEnabled(True)
                event.ignore()
                return
        if self._closed or self.preview:
            self.tray.hide()
            event.accept()
            return
        if not self._owned:
            self._closed = True
            self.poll_timer.stop()
            self.tray.hide()
            event.accept()
            return
        event.ignore()
        if not self._closing:
            self._closing = True
            self.hero_title.setText("正在恢复设置…")
            self.hero_description.setText("恢复完成后，窗口会自动关闭。快橙本体继续运行。")
            self._render_controls()
            if not self._busy_action:
                self._submit("stop")

    def _finish_close(self):
        self._closed = True
        self._closing = False
        self.poll_timer.stop()
        self.tray.hide()
        self.close()

    def capture(self, path: str) -> bool:
        """Exposed native capture hook used by packaging/visual QA."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        return self.grab().save(str(target), "PNG")


def run_gui(argv=None, screenshot_path: str | None = None, preview: bool = False) -> int:
    if not preview:
        initialize_storage()
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("FastOrangeCompanion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(True)
    window = CompanionWindow(preview=preview)
    window.show()
    if "--whitelist" in (argv or []):
        QTimer.singleShot(250, window._open_whitelist)
    if screenshot_path:
        def capture_and_close():
            if window._whitelist_dialog is not None and window._whitelist_dialog.isVisible():
                target = Path(screenshot_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                window._whitelist_dialog.grab().save(str(target), "PNG")
            else:
                window.capture(screenshot_path)
            window.close()
        QTimer.singleShot(1400, capture_and_close)
    result = app.exec()
    finish_pending_discovery()
    return result
