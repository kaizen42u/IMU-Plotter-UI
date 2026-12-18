"""Focus, exposure and colour of the robot's camera, adjusted while watching the picture."""

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QPushButton, QSlider,
    QVBoxLayout, QWidget,
)

from apps.camera_worker import run
from apps.qt_camera_view import camera_names, default_camera
from camera_controls import Control
from config_store import pool

_cfg = pool.section("control_pad", defaults={"camera_tuning": {}})

_GROUPS = (
    ("Focus", ("focus", "zoom", "pan", "tilt")),
    ("Light", ("exposure", "iris", "gain", "low_light", "backlight", "brightness", "contrast",
               "gamma", "power_line")),
    ("Colour", ("white_balance", "saturation", "hue", "sharpness")),
)
_LIVE = ("focus",)        # the rest report an old value while on Auto
_START_EXPOSURE = -5      # 1/32 s: the longest that keeps the full 30 pictures a second
_NAMES = {
    "low_light": "Slow down in the dark", "backlight": "Backlight boost",
    "power_line": "Lamp flicker filter", "white_balance": "White balance",
}
_TIPS = {
    "focus": "Untick Auto to hold the focus where it is now, e.g. when it keeps hunting in murky water.",
    "exposure": "Time per picture. Shorter: less blur when moving, but darker.\n"
                "Longer than 1/32 s lowers the frame rate.",
    "low_light": "Lets the camera drop frames to get a brighter picture.",
    "white_balance": "Untick Auto to stop the colours drifting. Higher: warmer, helps under water.",
    "power_line": "Stops flicker under mains lighting.",
}


def _tuning(name: str) -> dict:
    """The saved changes for this camera: {control: [value, auto]}."""
    saved = _cfg.camera_tuning.get(name.split(":")[0])
    return saved if isinstance(saved, dict) else {}


def apply_tuning(controls, saved: dict) -> None:
    """Send saved changes to a camera that just started: it forgets them without power."""
    available = controls.read()
    for key, entry in saved.items():
        c = available.get(key)
        try:
            value, auto = int(entry[0]), bool(entry[1])
            if c is not None:
                controls.set(key, min(c.maximum, max(c.minimum, value)), auto and c.has_auto)
        except (OSError, TypeError, ValueError, IndexError, KeyError, OverflowError) as e:
            print(f"[Camera] {key} not applied: {e}")


def prepare_camera(name: str, fresh: bool = False) -> None:
    """Settings for a camera that just started: the driver's own, or all automatic."""
    saved = dict(_tuning(name)) if _cfg.auto_picture is False else {}

    def job(controls) -> None:
        for c in controls.read().values():
            if c.key == "focus" and _cfg.auto_picture is not False:
                continue         # the automatic picture moves the lens itself
            if c.key not in saved:
                _to_default(controls, c)
        apply_tuning(controls, saved)
    run(name, job, fresh=fresh)


def _to_default(controls, c: Control) -> None:
    if (c.value, c.auto) == (c.default, c.auto_default) or (c.auto and c.auto_default):
        return
    try:
        if c.has_manual and c.value != c.default and not c.auto_default:
            controls.set(c.key, c.default)
        if c.auto_default:
            controls.set(c.key, c.default, True)
    except OSError as e:
        print(f"[Camera] {c.key} not reset: {e}")


def _text(key: str, value: int) -> str:
    if key == "exposure":
        return f"1/{2 ** -value} s" if value < 0 else f"{2 ** value} s"
    return f"{value} K" if key == "white_balance" else str(value)


class _Row:
    """One control: a slider, tick box or list, plus Auto where the camera has it."""

    def __init__(self, window, control: Control, grid: QGridLayout, line: int) -> None:
        self._window, self.control = window, control
        key = control.key
        caption = QLabel(_NAMES.get(key, key.capitalize()))
        caption.setToolTip(_TIPS.get(key, ""))
        grid.addWidget(caption, line, 0)
        self.value_lbl = QLabel()
        self.auto_box = None
        if key == "power_line":
            self.editor = QComboBox()
            for value, text in enumerate(("Off", "50 Hz", "60 Hz", "Auto")):
                if control.minimum <= value <= control.maximum:
                    self.editor.addItem(text, value)
            self.editor.activated.connect(lambda _: self._edited(self.editor.currentData()))
        elif control.maximum - control.minimum == 1:
            self.editor = QCheckBox("On")
            self.editor.toggled.connect(lambda on: self._edited(control.minimum + on))
        else:
            self.editor = QSlider(Qt.Orientation.Horizontal)
            self.editor.setRange(control.minimum, control.maximum)
            self.editor.setPageStep(max(control.step, (control.maximum - control.minimum) // 20))
            self.editor.setMinimumWidth(200)
            self.editor.valueChanged.connect(self._edited)
            self.value_lbl.setFixedWidth(64)
        self.editor.setToolTip(_TIPS.get(key, ""))
        grid.addWidget(self.editor, line, 1)
        grid.addWidget(self.value_lbl, line, 2)
        if control.has_auto and control.has_manual:
            self.auto_box = QCheckBox("Auto")
            self.auto_box.setToolTip(_TIPS.get(key, ""))
            self.auto_box.toggled.connect(self._auto_toggled)
            grid.addWidget(self.auto_box, line, 3)
        self.show_value(control.value, control.auto)

    def show_value(self, value: int, auto: bool) -> None:
        self.control.value, self.control.auto = value, auto
        with QSignalBlocker(self.editor):
            if isinstance(self.editor, QSlider):
                self.editor.setValue(value)
                live = not auto or self.control.key in _LIVE
                self.value_lbl.setText(_text(self.control.key, value) if live else "auto")
            elif isinstance(self.editor, QCheckBox):
                self.editor.setChecked(value > self.control.minimum)
            else:
                self.editor.setCurrentIndex(self.editor.findData(value))
        self.editor.setEnabled(not auto)
        if self.auto_box is not None:
            with QSignalBlocker(self.auto_box):
                self.auto_box.setChecked(auto)

    def _edited(self, value: int) -> None:
        c = self.control
        self.show_value(c.minimum + round((value - c.minimum) / c.step) * c.step, False)
        self._window.changed(c.key)

    def _auto_toggled(self, auto: bool) -> None:
        c = self.control
        value = c.value
        if c.key == "exposure" and not auto:
            value = min(c.maximum, max(c.minimum, _START_EXPOSURE))
        self.show_value(value, auto)
        self._window.changed(self.control.key)


class CameraSettingsWindow(QWidget):
    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowTitle("Camera Settings")
        # Stays above the full-screen view, and never takes the driving keys away from it.
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.WindowDoesNotAcceptFocus)
        self._name = ""
        self._turn = 0               # answers to older questions are ignored
        self._asking = False
        self._rows: dict[str, _Row] = {}
        self._pending: set[str] = set()

        root = QVBoxLayout(self)
        self._status = QLabel()
        self._status.setWordWrap(True)
        root.addWidget(self._status)
        auto = QGroupBox("Automatic")
        lines = QGridLayout(auto)
        lines.setColumnStretch(1, 1)
        self._picture_box = QCheckBox("Picture")
        self._picture_box.setToolTip("Focus, exposure, colours, contrast and sharpness follow the scene.\n"
                                     "Recordings keep the camera's original picture.")
        self._light_box = QCheckBox("Light")
        self._light_box.setToolTip("Uses the least light that keeps the video at full speed.\n"
                                   "The light keys take over until the view is opened again\n"
                                   "or this is ticked again.")
        self._auto_status = {}
        for line, (key, box) in enumerate((("focus", self._picture_box), ("light", self._light_box))):
            self._auto_status[key] = QLabel()
            self._auto_status[key].setStyleSheet("color: #888;")
            lines.addWidget(box, line, 0)
            lines.addWidget(self._auto_status[key], line, 1)
        self._picture_box.toggled.connect(self._picture_toggled)
        self._light_box.toggled.connect(self._light_toggled)
        root.addWidget(auto)
        self._body = QWidget()
        root.addWidget(self._body)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self._reset_btn = QPushButton("Reset to defaults")
        self._reset_btn.clicked.connect(self._reset)
        buttons.addWidget(self._reset_btn)
        root.addLayout(buttons)

        self._send_timer = QTimer(self, singleShot=True, interval=40)   # a drag sends many values
        self._send_timer.timeout.connect(self._send)
        self._save_timer = QTimer(self, singleShot=True, interval=800)
        self._save_timer.timeout.connect(pool.save)
        self._poll_timer = QTimer(self, interval=1000)   # what Auto is doing
        self._poll_timer.timeout.connect(self._poll)
        self._devices = QMediaDevices(self)
        self._devices.videoInputsChanged.connect(self._devices_changed)
        self._show_auto()

        area = self.screen().availableGeometry()
        self.move(max(area.left(), area.right() - self.sizeHint().width() - 40), area.top() + 60)

    # ------------------------------------------------------------------
    def _connect(self) -> None:
        self._disconnect()
        self._name = default_camera(camera_names(), _cfg.camera)
        self._status.setText(f"Reading {self._name}…")
        self._body.setEnabled(False)
        self._reset_btn.setEnabled(False)
        turn = self._turn
        run(self._name, lambda c: c.read(), lambda found, e: self._loaded(turn, found or {}, e))

    def _loaded(self, turn: int, found: dict[str, Control], error) -> None:
        if turn != self._turn:
            return
        if error is not None:
            self._status.setText(f"Not available: {error}")
        else:
            self._status.setText(self._name if found else f"{self._name} has nothing to adjust")
        body = QWidget()
        column = QVBoxLayout(body)
        column.setContentsMargins(0, 0, 0, 0)
        for title, keys in _GROUPS:
            keys = [k for k in keys if k in found]
            if not keys:
                continue
            box = QGroupBox(title)
            grid = QGridLayout(box)
            grid.setColumnStretch(1, 1)
            for line, key in enumerate(keys):
                self._rows[key] = _Row(self, found[key], grid, line)
            column.addWidget(box)
        self._body.parentWidget().layout().replaceWidget(self._body, body)
        body.show()   # needed when the window is already open
        self._body.hide()
        self._body.deleteLater()
        self._body = body
        self._show_auto()
        self.layout().activate()
        self.adjustSize()

    def _show_auto(self) -> None:
        from apps.auto_control import status   # it uses this module too
        picture = _cfg.auto_picture is not False
        for box, on in ((self._picture_box, picture), (self._light_box, _cfg.auto_light is not False and not status["by_hand"])):
            with QSignalBlocker(box):
                box.setChecked(on)
        for key, label in self._auto_status.items():
            label.setText(f"{key} {status[key]}" if status[key] else "")
        if status["by_hand"]:
            self._auto_status["light"].setText("light by hand for now")
        self._body.setEnabled(not picture)
        self._reset_btn.setEnabled(not picture and bool(self._rows))

    def _picture_toggled(self, on: bool) -> None:
        _cfg.auto_picture = on
        pool.save()
        prepare_camera(self._name)
        self._connect()

    def _light_toggled(self, on: bool) -> None:
        from apps.auto_control import status
        status["by_hand"] = False
        _cfg.auto_light = on
        pool.save()

    def _disconnect(self) -> None:
        self._send_timer.stop()
        self._pending.clear()
        self._rows.clear()
        self._turn += 1
        self._asking = False

    def _devices_changed(self) -> None:
        if self.isVisible():
            self._connect()

    # ------------------------------------------------------------------
    def changed(self, key: str) -> None:
        self._pending.add(key)
        if not self._send_timer.isActive():
            self._send_timer.start()

    def _send(self) -> None:
        keys, self._pending = self._pending, set()
        for key in keys:
            c = self._rows[key].control
            entry = [c.value, c.auto]
            run(self._name, lambda controls, k=key, e=entry: controls.set(k, *e),
                lambda _, error, n=self._name, k=key, e=entry: self._sent(n, k, e, error))

    def _sent(self, name: str, key: str, entry: list, error) -> None:
        if error is not None:
            self._status.setText(f"{name}: {key} not changed ({error})")
            return
        _cfg.camera_tuning = {**_cfg.camera_tuning,
                              name.split(":")[0]: {**_tuning(name), key: entry}}
        self._save_timer.start()

    def _poll(self) -> None:
        self._show_auto()
        keys = [k for k, row in self._rows.items() if k in _LIVE]
        if not keys or self._pending or self._asking:
            return
        self._asking, turn = True, self._turn
        run(self._name, lambda c: {k: c.get(k) for k in keys}, lambda now, e: self._polled(turn, now, e))

    def _polled(self, turn: int, now, error) -> None:
        if turn != self._turn:
            return
        self._asking = False
        for key, (value, auto) in ({} if error is not None else now).items():
            row = self._rows[key]
            if key not in self._pending and (row.control.auto or not self._body.isEnabled()):
                row.show_value(value, auto)

    def _reset(self) -> None:
        self._pending.clear()
        name = self._name.split(":")[0]
        _cfg.camera_tuning = {k: v for k, v in _cfg.camera_tuning.items() if k != name}
        pool.save()
        prepare_camera(self._name)
        for row in self._rows.values():
            row.show_value(row.control.default, row.control.auto_default)

    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._connect()
        self._poll_timer.start()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous():
            self._poll_timer.stop()
            self._disconnect()
