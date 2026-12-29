"""Native, interruptible launcher navigation and a two-path connection display."""
from __future__ import annotations

from PySide6.QtCore import Qt, QRectF, QPointF, QEasingCurve, QVariantAnimation, QTimer
from PySide6.QtGui import QPainter, QPen, QLinearGradient, QPainterPath, QPixmap, QFont
from PySide6.QtWidgets import QWidget, QSizePolicy
from .ui_kit import color, ui_font, animations_enabled
from .theme import is_dark_theme


class NavGuide(QWidget):
    """Move one solid selection behind the labels, including on rapid reversal."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.lower()
        self.slide = QVariantAnimation(self)
        self.slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.slide.valueChanged.connect(self._advance)
        self._target = None

    def select(self, button, animate=True):
        if not button:
            return
        self._target = button
        self.slide.stop()
        self.resize(button.size())
        x = button.x()
        if not animate or not self.isVisible() or not animations_enabled():
            self._advance(x)
        elif self.x() != x:
            self.slide.setDuration(min(285, 175 + abs(self.x()-x)//3))
            self.slide.setStartValue(float(self.x()))
            self.slide.setEndValue(float(x))
            self.slide.start()

    def _advance(self, x):
        if self._target is None:
            return
        self.move(round(x), self._target.y())
        for tab in self._target.group().buttons():
            # The label turns dark when the moving highlight passes behind it.
            level = min(1., max(0., 1.65 - abs(self.x()-tab.x())*3.2/self.width()))
            if level != getattr(tab, "coverage", 0.):
                tab.coverage = level
                tab.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(color("ink"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1,1,-1,-1), 8, 8)


class RouteDisplay(QWidget):
    """The diagram is the live route legend. Never capture a page or its controls."""
    def __init__(self, direct_label, vpn_label):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.labels = direct_label, vpn_label
        for label in self.labels:
            label.setParent(self)
        self.setAccessibleName("本机分流线路")
        self.active = (False, False)
        self._cache_key = None
        self._track = QPixmap()
        self._paths = []
        self._progress = 1.
        self.flight = QVariantAnimation(self)
        self.flight.setDuration(950)
        self.flight.setStartValue(0.)
        self.flight.setEndValue(1.)
        self.flight.valueChanged.connect(self._fly)
        self._presented = False

    def sync(self, direct, vpn):
        if self.active != (direct, vpn):
            self.active = direct, vpn
            self._cache_key = None
            self.update()
            self.reveal()

    def reveal(self):
        if self.isVisible() and animations_enabled():
            self.flight.stop()
            self.flight.start()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._presented:
            self._presented = True
            QTimer.singleShot(0, self, self.reveal)

    def hideEvent(self, event):
        self.flight.stop()
        self._progress = 1.
        super().hideEvent(event)

    def _fly(self, value):
        self._progress = value
        self.update()

    def _points(self):
        w, h = self.width(), self.height()
        start = max(62, w*.108)
        end = w - max(172, w*.203)
        depth = min(h*.212, w*.116)
        return start, end, h*.5, depth

    def resizeEvent(self, event):
        super().resizeEvent(event)
        _, end, mid, depth = self._points()
        for i, label in enumerate(self.labels):
            x = round(end+32)
            y = mid + (1 if i else -1)*depth
            label.setGeometry(x, round(y+1), max(50, self.width()-x-4), 20)

    @staticmethod
    def _curve(left, right, mid, dy, strand):
        # Bundles share their origin and reunite at the two endpoint markers.
        span = right-left
        path = QPainterPath(QPointF(left,mid))
        path.cubicTo(left+span*.20, mid,
                     left+span*(.23+.03*strand), mid-dy*(.21+.29*strand),
                     left+span*.45, mid+dy*(.27+.18*strand))
        path.cubicTo(left+span*(.65+.06*strand), mid+dy*(.76+.61*strand),
                     left+span*.72, mid+dy,
                     right, mid+dy)
        return path

    def _redraw(self):
        dpr = self.devicePixelRatioF()
        self._track = QPixmap(round(self.width()*dpr), round(self.height()*dpr))
        self._track.setDevicePixelRatio(dpr)
        self._track.fill(color("base"))
        p = QPainter(self._track)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        left, right, mid, distance = self._points()
        dark = is_dark_theme()
        self._paths = []
        for i, hue in enumerate(("direct_line","vpn_line")):
            dy = distance if i else -distance
            tint = color(hue)
            combined = QLinearGradient(left, mid, right, mid)
            combined.setColorAt(0, color("muted"))
            combined.setColorAt(.45, color(hue))
            combined.setColorAt(1, tint)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for j in range(-7, 8):
                t = j/7
                path = self._curve(left, right, mid, dy, t)
                alpha = (.11 if dark else .14) + .25*(1-abs(t))
                p.setOpacity((1. if self.active[i] else .85) * alpha)
                p.setPen(QPen(combined, .82))
                p.drawPath(path)
            p.setOpacity(1.)
            line = self._curve(left, right, mid, dy, 0.)
            p.setPen(QPen(combined, 1.7 if self.active[i] else 1.15))
            p.drawPath(line)
            self._paths.append((line, tint))
            center = QPointF(right, mid+dy)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color(hue, 32 if self.active[i] else 20))
            p.drawEllipse(center, 15, 15)
            p.setPen(QPen(tint, 1.6))
            p.setBrush(tint if self.active[i] else color("base"))
            p.drawEllipse(center, 6, 6)
            p.setPen(color("ink"))
            p.setFont(ui_font(15, QFont.Weight.DemiBold))
            p.drawText(QRectF(right+32, mid+dy-25, 118, 26), Qt.AlignmentFlag.AlignVCenter,
                       "海外线路" if i else "国内直连")
        # Device symbol, drawn with the same stroke as the status endpoints.
        p.setBrush(color("base"))
        p.setPen(QPen(color("border_strong"), 1.2))
        p.drawEllipse(QPointF(left, mid), 27, 27)
        p.setPen(QPen(color("ink_soft"), 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawRoundedRect(QRectF(left-10, mid-8.5, 20, 14), 2.2, 2.2)
        p.drawLine(QPointF(left, mid+5.5), QPointF(left, mid+9))
        p.drawLine(QPointF(left-5, mid+9), QPointF(left+5, mid+9))
        p.end()

    def paintEvent(self, event):
        key = self.width(), self.height(), self.devicePixelRatioF(), is_dark_theme(), self.active
        if self._cache_key != key:
            self._redraw()
            self._cache_key = key
        p = QPainter(self)
        p.drawPixmap(0, 0, self._track)
        if self._progress >= 1:
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        for i, (curve, tint) in enumerate(self._paths):
            pos = (self._progress-i*.07)/.92
            if not 0. < pos < 1.:
                continue
            strength = min(1., pos*10, (1-pos)*9)
            for k in range(10, -1, -1):
                point = curve.pointAtPercent(max(0., pos-.005*k))
                p.setOpacity(strength*(1-k/11)**2)
                p.setBrush(tint if k else color("ink"))
                p.drawEllipse(point, 3.-.18*k, 3.-.18*k)


class PageDeck(QWidget):
    """A single live page. Spring-like travel and a short veil never capture a window."""
    class Tint(QWidget):
        def __init__(self, parent):
            super().__init__(parent)
            self.level = 0
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.hide()

        def paintEvent(self, event):
            if self.level:
                painter = QPainter(self)
                painter.fillRect(event.rect(), color("base", self.level))

    def __init__(self):
        super().__init__()
        self.items = []
        self.index = -1
        self.tint = self.Tint(self)
        self.move_in = QVariantAnimation(self)
        self.move_in.setDuration(285)
        self.move_in.setStartValue(0.)
        self.move_in.setEndValue(1.)
        self.move_in.valueChanged.connect(self._move)
        self.move_in.finished.connect(self.settle)
        self.origin = 0
        self.overcast = 0

    def addWidget(self, widget):
        widget.setParent(self)
        self.items.append(widget)
        widget.setVisible(self.index == -1)
        if self.index == -1:
            self.index = 0
        widget.setGeometry(self.rect())

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self.index

    def currentWidget(self):
        return self.items[self.index]

    def widget(self, index):
        return self.items[index]

    def setCurrentIndex(self, index):
        if index == self.index or not 0 <= index < len(self.items):
            return
        outgoing = self.currentWidget()
        direction = 1 if index > self.index else -1
        live = self.move_in.state() == QVariantAnimation.State.Running
        self.origin = direction * 38 if not live else direction * max(14, 38-abs(outgoing.x()))
        self.overcast = 154 if not live else min(100, self.tint.level + 45)
        self.move_in.stop()
        was_vendor = self.index == 4
        outgoing.hide()
        self.index = index
        page = self.currentWidget()
        page.setGeometry(self.rect())
        page.show()
        if not self.isVisible() or index == 4 or was_vendor or not animations_enabled():
            self.settle()
            return
        self.tint.setGeometry(self.rect())
        self.tint.raise_()
        self.tint.show()
        self._move(0.)
        self.move_in.start()

    def _move(self, t):
        # Position glides a fraction beyond the resting point. The wash clears sooner.
        x = round(self.origin * (1-t)**3 * (1-1.85*t))
        y = round(4 * (1-t)**4)
        self.currentWidget().move(x, y)
        self.tint.level = int(self.overcast * max(0., 1-t*1.55)**2)
        if self.tint.level:
            self.tint.update()
        else:
            self.tint.hide()

    def settle(self):
        self.move_in.stop()
        if self.items:
            self.currentWidget().move(0,0)
        self.tint.hide()

    def resizeEvent(self, event):
        self.settle()
        if self.items:
            self.currentWidget().setGeometry(self.rect())
        super().resizeEvent(event)

    def hideEvent(self, event):
        self.settle()
        super().hideEvent(event)
