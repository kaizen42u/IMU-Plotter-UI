"""Flight-style information drawn over the camera view.

Telemetry keeps the latest robot readings; paint_overlay() draws them.
"""

import time
from math import asin, atan2, cos, degrees, isfinite, radians, sin

from PySide6.QtCore import QLineF, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen

_STALE_S = 2.0         # older readings are shown as "--"
_AUTO_STOP_S = 6.0     # keep that warning up this long after the link is back
_MIN_VOLTS = 9.0       # shown red below this, or while the robot holds back its thrusters
_LINK_STALE_S = 1.5    # nothing at all for this long: warn
# Opaque, or the dark edge shows through and smears small text.
_TEXT = QColor(255, 255, 255)
_DIM = QColor(205, 205, 205)
_SHADOW = QColor(0, 0, 0, 170)
_VIEW_DEG = 60         # degrees of tilt that fit in the picture's height
_SKY = QColor(70, 170, 255)
_EARTH = QColor(205, 130, 60)
_WARN = QColor(255, 70, 70)
_CAUTION = QColor(255, 190, 60)
_LEAK_TEXT = {1: "MOISTURE", 2: "LEAK", 3: "LEAK!"}


# -- attitude ---------------------------------------------------------------
def _mul(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (aw * bw - ax * bx - ay * by - az * bz,
            aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw)


def _quat(yaw: float, pitch: float, roll: float):
    cy, sy = cos(radians(yaw) / 2), sin(radians(yaw) / 2)
    cp, sp = cos(radians(pitch) / 2), sin(radians(pitch) / 2)
    cr, sr = cos(radians(roll) / 2), sin(radians(roll) / 2)
    return _mul(_mul((cy, 0, 0, sy), (cp, 0, sp, 0)), (cr, sr, 0, 0))


def _euler(q):
    w, x, y, z = q
    return (degrees(atan2(2 * (x * y + z * w), 1 - 2 * (y * y + z * z))),
            degrees(asin(max(-1.0, min(1.0, 2 * (y * w - x * z))))),
            degrees(atan2(2 * (y * z + x * w), 1 - 2 * (x * x + y * y))))


def relative_attitude(now, level):
    """(heading 0-360 clockwise, pitch nose-up, roll right-down) in degrees.

    *now* and *level* are the IMU's (yaw, pitch, roll); *level* was captured with
    the robot level, which cancels an IMU that is mounted at an angle.
    Without *level* the heading is the robot's own ('bno085 heading' corrects it).
    """
    if level:
        w, x, y, z = _quat(*level)
        yaw, pitch, roll = _euler(_mul(_mul(_quat(*now), (w, -x, -y, -z)), _quat(level[0], 0, 0)))
        yaw -= level[0]
    else:
        yaw, pitch, roll = now
    return (-yaw) % 360, -pitch, roll


# -- data -------------------------------------------------------------------
class Telemetry(QObject):
    """Latest value of each reading. Registering also enables the events on the robot."""

    def __init__(self, terminal, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._st = terminal
        self._values: dict[str, tuple[float, object]] = {}
        self._last_any = 0.0
        self._auto_stop_until = 0.0

        # They raise on anything unusable, and the reading is then skipped.
        def number(text):
            value = float(text)
            if not isfinite(value):
                raise ValueError(text)
            return value

        def one(text):
            return number(text.split()[0])

        def second(text):                # "<device> <value> <unit>"
            return number(text.split()[1])

        def three(text):
            a, b, c = text.split()[:3]
            # Degrees: anything bigger is garbage and would only cost precision.
            return tuple(number(v) % 360 if abs(number(v)) > 360 else number(v) for v in (a, b, c))

        def leak(text):
            state, fault = text.split()[2:4]
            return int(state), int(fault)

        for event, name, convert in (
            ("0x10", "attitude", three),                           # BNO085
            ("0x12", "compass", lambda t: int(t.split()[0])),      # 0 unreliable .. 3 high
            ("0x18", "attitude", three),                           # MPU6050
            ("0x30", "leak", leak),
            ("0x50", "depth", one),
            ("0x51", "water_temp", one),
            ("0x60", "volts", one),                                # VC288
            ("0x61", "amps", one),
            ("0x70", "volts", second),                             # INA228
            ("0x71", "amps", lambda t: second(t) / 1000),
        ):
            terminal.register_event_callback(event, self._handler(name, convert))
        terminal.register_event_callback("0x80", self._on_erpm)       # bidirectional DShot
        terminal.register_event_callback("0x90", self._on_auto_stop)
        terminal.register_event_callback("0x91", self._handler("power_limited", lambda t: t.split()[0] == "1"))
        terminal.register_connection_state_callback(self._on_connection)

    def _handler(self, name, convert):
        def on_event(_timestamp: str, data: str) -> None:
            self._last_any = time.monotonic()
            try:
                self._values[name] = (self._last_any, convert(data))
            except (ValueError, IndexError):
                pass   # a garbled line; the value simply goes stale
        return on_event

    def _on_erpm(self, _timestamp: str, data: str) -> None:
        try:
            motor, erpm = (int(v) for v in data.split()[:2])
        except ValueError:
            return
        self._values[f"erpm{motor}"] = (time.monotonic(), erpm)

    def _on_auto_stop(self, _timestamp: str, data: str) -> None:
        stopped = data.strip() == "1"
        self._auto_stop_until = float("inf") if stopped else time.monotonic() + _AUTO_STOP_S

    @property
    def auto_stopped(self) -> bool:
        return time.monotonic() < self._auto_stop_until

    def _on_connection(self) -> None:
        self._values.clear()
        self._last_any = 0.0
        self._auto_stop_until = 0.0

    def get(self, name: str):
        at, value = self._values.get(name, (0.0, None))
        return value if time.monotonic() - at < _STALE_S else None

    def link(self) -> str:
        """Empty when data is flowing, else what is wrong."""
        if not self._st.serial.is_connected():
            return "NO LINK"
        if time.monotonic() - self._last_any > _LINK_STALE_S:
            return "NO DATA"
        return ""


# -- drawing ----------------------------------------------------------------
class _Pen:
    """Text and lines with a dark edge, readable on any picture."""

    def __init__(self, painter: QPainter, unit: float) -> None:
        self.p, self.u = painter, unit

    def text(self, x, y, text, size=15, align="l", color=_TEXT, bold=True):
        """*y* is the vertical centre."""
        font = QFont("Sans Serif")
        font.setPixelSize(max(9, round(size * self.u)))
        font.setBold(bold)
        self.p.setFont(font)
        w = QFontMetricsF(font).horizontalAdvance(text) + 4
        h = size * self.u * 1.6
        x0 = {"l": x, "c": x - w / 2, "r": x - w}[align]
        rect = QRectF(x0, y - h / 2, w, h)
        off = max(1.0, self.u * 1.3)
        self.p.setPen(_SHADOW)
        for dx, dy in ((off, off), (-off, off), (off, -off), (-off, -off)):
            self.p.drawText(rect.translated(dx, dy), Qt.AlignmentFlag.AlignCenter, text)
        self.p.setPen(color)
        self.p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def lines(self, lines, color=_TEXT, width=2.0):
        for c, w in ((_SHADOW, width + 2), (color, width)):
            pen = QPen(c, w * self.u)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            self.p.setPen(pen)
            self.p.drawLines(lines)


def _horizon(d: _Pen, cx, cy, height, pitch, roll) -> None:
    """Tilt lines: white horizon, blue towards the sky, brown towards the earth."""
    u, per_deg = d.u, height / _VIEW_DEG
    d.p.save()
    d.p.setClipRect(QRectF(cx - 330 * u, cy - 230 * u, 660 * u, 460 * u))
    d.p.translate(cx, cy)
    d.p.rotate(-roll)
    for deg in range(-80, 81, 10):
        y = (pitch - deg) * per_deg
        if abs(y) > 230 * u:
            continue
        if deg == 0:   # the horizon itself
            d.lines([QLineF(-290 * u, y, -60 * u, y), QLineF(60 * u, y, 290 * u, y)], _TEXT, 2.5)
            continue
        color = _SKY if deg > 0 else _EARTH
        d.lines([QLineF(-110 * u, y, -60 * u, y), QLineF(60 * u, y, 110 * u, y)], color, 2.5)
        d.text(118 * u, y, str(deg), 12, "l", color)
    d.p.restore()
    # The robot itself: fixed in the middle.
    d.lines([QLineF(cx - 34 * u, cy, cx - 12 * u, cy), QLineF(cx + 12 * u, cy, cx + 34 * u, cy),
             QLineF(cx, cy - 12 * u, cx, cy - 5 * u)], _CAUTION, 3)


def _heading(d: _Pen, cx, y, heading) -> None:
    u, per_deg, half = d.u, 5 * d.u, 36
    ticks = []
    for deg in range(int(heading) - half, int(heading) + half + 1):
        if deg % 10 == 0:
            x = cx + (deg - heading) * per_deg
            ticks.append(QLineF(x, y, x, y + (10 if deg % 30 == 0 else 6) * u))
            if deg % 30 == 0 and abs(x - cx) > 30 * u:
                d.text(x, y - 12 * u, str(deg % 360), 12, "c", _DIM, False)
    d.lines(ticks, _DIM, 1.5)
    d.text(cx, y - 13 * u, f"{round(heading) % 360:03d}°", 20, "c")
    d.lines([QLineF(cx, y, cx, y + 14 * u)], _CAUTION, 3)


def _motors(d: _Pen, x, y, levels, erpms) -> None:
    """Commanded power: bars grow up for forward and down for reverse. eRPM below if known."""
    u, half, w, gap = d.u, 34 * d.u, 14 * d.u, 46 * d.u
    for i, level in enumerate(levels):
        cx = x + gap * i + gap / 2
        box = QRectF(cx - w / 2, y - half, w, 2 * half)
        d.p.fillRect(box, QColor(0, 0, 0, 110))
        size = half * min(100, abs(level)) / 100
        if level:
            d.p.fillRect(QRectF(cx - w / 2, y - size if level > 0 else y, w, size),
                         _TEXT if level > 0 else _CAUTION)
        d.lines([QLineF(cx - w * .8, y, cx + w * .8, y)], _DIM, 1.2)
        d.text(cx, y - half - 12 * u, f"M{i + 1}", 12, "c", _DIM, False)
        d.text(cx, y + half + 12 * u, f"{level}%", 13, "c")
        if erpms[i] is not None:
            d.text(cx, y + half + 29 * u, _short(erpms[i]), 12, "c", _DIM)
    if any(e is not None for e in erpms):
        d.text(x + gap * len(levels) + 4 * u, y + half + 29 * u, "eRPM", 11, "l", _DIM, False)


def _short(n: int) -> str:
    return str(n) if n < 1000 else f"{n / 1000:.1f}k" if n < 99950 else f"{n / 1000:.0f}k"


def _fmt(value, spec: str, unit: str) -> str:
    if value is None:
        return f"-- {unit}"
    text = format(value, spec)
    if float(text) == 0:
        text = text.lstrip("-")
    return f"{text} {unit}"


def paint_overlay(painter: QPainter, rect: QRectF, data: Telemetry, level,
                  motors: list[int], light: int | None, auto_light: bool = False) -> None:
    """*motors*: commanded percent; *light*: percent, or None when not set up."""
    u = min(rect.width() / 1920, rect.height() / 1080) * 1.35
    d = _Pen(painter, u)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    cx, cy = rect.center().x(), rect.center().y()
    left, right = rect.left() + 28 * u, rect.right() - 28 * u

    attitude = data.get("attitude")
    if attitude is not None:
        heading, pitch, roll = relative_attitude(attitude, level)
        _horizon(d, cx, cy, rect.height(), pitch, roll)
        _heading(d, cx, rect.top() + 46 * u, heading)
        compass = data.get("compass")
        if compass is not None and compass < 2:
            d.text(cx, rect.top() + 76 * u, "UNCALIBRATED", 13, "c", _CAUTION)
    else:
        d.text(cx, rect.top() + 34 * u, "NO ATTITUDE", 14, "c", _DIM)

    d.text(right, cy - 14 * u, _fmt(data.get("depth"), ".2f", "m"), 30, "r")
    d.text(right, cy + 16 * u, "DEPTH", 12, "r", _DIM, False)
    d.text(right, cy + 46 * u, _fmt(data.get("water_temp"), ".1f", "°C"), 15, "r")

    volts, amps = data.get("volts"), data.get("amps")
    watts = volts * amps if volts is not None and amps is not None else None
    low_volts = data.get("power_limited") or (volts is not None and volts < _MIN_VOLTS)
    d.text(left, cy - 14 * u, _fmt(volts, ".1f", "V"), 30, "l", _WARN if low_volts else _TEXT)
    d.text(left, cy + 18 * u, _fmt(amps, ".2f", "A"), 17)
    d.text(left, cy + 46 * u, _fmt(watts, ".0f", "W"), 17)

    low = rect.bottom() - 130 * u   # clear of the control bar
    _motors(d, left - 10 * u, low, motors, [data.get(f"erpm{i + 1}") for i in range(len(motors))])
    d.text(right, low + 46 * u, "LIGHT --" if light is None else f"LIGHT {light}%", 15, "r")
    if auto_light:
        d.text(right, low + 66 * u, "AUTO", 12, "r", _DIM, False)

    warnings = [(t, _WARN) for t in (data.link(),) if t]
    leak = data.get("leak")
    if leak is not None:
        if leak[0] in _LEAK_TEXT:
            warnings.append((_LEAK_TEXT[leak[0]], _CAUTION if leak[0] == 1 else _WARN))
        if leak[1]:
            warnings.append(("LEAK SENSOR", _CAUTION))
    if data.auto_stopped:
        warnings.append(("AUTO-STOP", _WARN))
    for i, (text, color) in enumerate(warnings):
        d.text(cx, rect.top() + (120 + 38 * i) * u, text, 26, "c", color)
    painter.restore()
