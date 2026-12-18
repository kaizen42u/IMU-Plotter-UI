"""Control pad window with keyboard bindings (Qt port of apps/controlPadApp.py)."""

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from audio_monitor import AudioMonitor, match_microphone, microphones
from apps.fpv_overlay import Telemetry
from apps.auto_control import AutoControl, auto_light_on
from apps.qt_camera_view import CameraView, camera_names, default_camera
from config_store import pool
from qt_spinbox import HDoubleSpinBox

_cfg = pool.section("control_pad")

_BTN_STYLES = {
    "movement": ("background:#ADD8E6;", "background:#1E90FF;"),
    "stop":     ("background:#F08080;", "background:#FF0000;"),
    "rotation": ("background:#FFFFE0;", "background:#FFD700;"),
    "vertical": ("background:#D3D3D3;", "background:#2E8B57;"),
    "light":    ("background:#DCDCDC;", "background:#808080;"),
}


def _styled_btn(text: str, kind: str, w: int = 100, h: int = 70) -> QPushButton:
    btn = QPushButton(text)
    btn.setFixedSize(w, h)
    normal, pressed = _BTN_STYLES[kind]
    btn.setStyleSheet(f"QPushButton {{ {normal} }} QPushButton:pressed {{ {pressed} }}")
    return btn


class ControlPadWindow(QWidget):
    camera_settings_requested = Signal()

    def __init__(
        self,
        serial_terminal,
        light_control_app=None,
        esc_control_app=None,
        dshot_app=None,
        bdshot_app=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Control Pad")
        self.serial_terminal = serial_terminal
        self.light_control_app = None
        self.set_light_control_app(light_control_app)
        self.esc_control_app = esc_control_app   # PWM ESC backend
        self.dshot_app = dshot_app               # DShot backend
        self.bdshot_app = bdshot_app             # bidirectional DShot backend
        self._custom_power: dict[str, list[float]] = {}
        self._camera_view: CameraView | None = None
        self._auto: AutoControl | None = None
        self._telemetry = Telemetry(serial_terminal, self)
        # Which backend the pad drives: "pwm", "dshot", or "bdshot".
        self._esc_source: str = getattr(_cfg, "esc_source", None) or "pwm"

        self._audio = AudioMonitor(self)
        self._audio.devices_changed.connect(self._refresh_audio)

        self._build_ui()
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFocus()

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        # --- ESC output selector ---
        src_box = QGroupBox("ESC Output")
        src_row = QHBoxLayout(src_box)
        self._pwm_radio = QRadioButton("PWM ESC")
        self._dshot_radio = QRadioButton("DShot")
        self._bdshot_radio = QRadioButton("bDShot")
        self._src_radios = {
            "pwm": self._pwm_radio,
            "dshot": self._dshot_radio,
            "bdshot": self._bdshot_radio,
        }
        self._src_radios.get(self._esc_source, self._pwm_radio).setChecked(True)
        for rb in self._src_radios.values():
            rb.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keep WASD keys on the pad
            rb.toggled.connect(self._on_source_changed)
            src_row.addWidget(rb)
        src_row.addStretch()
        self._src_status = QLabel("")
        self._src_status.setStyleSheet("color:#888; font-size:11px;")
        src_row.addWidget(self._src_status)
        root.addWidget(src_box)

        # --- Audio + camera ---
        opts_row = QHBoxLayout()
        opts_row.addWidget(QLabel("Audio:"))
        self._audio_combo = QComboBox()
        self._audio_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._audio_combo.setToolTip("Listen to this microphone while the pad or camera view is open")
        self._audio_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._audio_combo.setMinimumContentsLength(18)   # some names are very long
        self._audio_combo.activated.connect(self._on_audio_chosen)
        opts_row.addWidget(self._audio_combo, stretch=1)
        opts_row.addWidget(QLabel("Camera:"))
        self._camera_combo = QComboBox()
        self._camera_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._camera_combo.setMinimumWidth(160)
        self._camera_combo.textActivated.connect(self._on_camera_chosen)
        self._video_devices = QMediaDevices(self)
        self._video_devices.videoInputsChanged.connect(self._refresh_cameras)
        opts_row.addWidget(self._camera_combo)
        self._camera_btn = QPushButton("Camera View")
        self._camera_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._camera_btn.setToolTip("Full-screen video, driven with the same keys. Records while open.")
        self._camera_btn.clicked.connect(lambda: self.open_camera_view())
        opts_row.addWidget(self._camera_btn)
        root.addLayout(opts_row)

        clusters = QHBoxLayout()

        # --- Movement cluster ---
        move_box = QGroupBox("Movement")
        move_grid = _GridLayout3x3()
        self._fwd_btn = _styled_btn("Forward", "movement")
        self._fwd_btn.clicked.connect(self._esc_forward)
        self._fwd_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._fwd_btn.customContextMenuRequested.connect(lambda: self._show_editor("forward"))
        move_grid.place(0, 1, self._fwd_btn)

        self._left_btn = _styled_btn("Rotate\nLeft", "movement")
        self._left_btn.clicked.connect(self._esc_left)
        self._left_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._left_btn.customContextMenuRequested.connect(lambda: self._show_editor("rotate_left"))
        move_grid.place(1, 0, self._left_btn)

        self._stop1_btn = _styled_btn("Stop", "stop")
        self._stop1_btn.clicked.connect(self._stop_escs)
        move_grid.place(1, 1, self._stop1_btn)

        self._right_btn = _styled_btn("Rotate\nRight", "movement")
        self._right_btn.clicked.connect(self._esc_right)
        self._right_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._right_btn.customContextMenuRequested.connect(lambda: self._show_editor("rotate_right"))
        move_grid.place(1, 2, self._right_btn)

        self._bwd_btn = _styled_btn("Backward", "movement")
        self._bwd_btn.clicked.connect(self._esc_backward)
        self._bwd_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._bwd_btn.customContextMenuRequested.connect(lambda: self._show_editor("backward"))
        move_grid.place(2, 1, self._bwd_btn)

        move_box.setLayout(move_grid)
        clusters.addWidget(move_box)

        # --- Rotation cluster ---
        rot_box = QGroupBox("Rotation")
        rot_grid = _GridLayout3x3()

        self._up_btn = _styled_btn("Up", "vertical")
        self._up_btn.clicked.connect(self._esc_up)
        self._up_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._up_btn.customContextMenuRequested.connect(lambda: self._show_editor("up"))
        rot_grid.place(0, 1, self._up_btn)

        self._roll_left_btn = _styled_btn("Roll\nLeft", "rotation")
        self._roll_left_btn.clicked.connect(self._esc_roll_left)
        self._roll_left_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._roll_left_btn.customContextMenuRequested.connect(lambda: self._show_editor("roll_left"))
        rot_grid.place(1, 0, self._roll_left_btn)

        self._stop2_btn = _styled_btn("Stop", "stop")
        self._stop2_btn.clicked.connect(self._stop_escs)
        rot_grid.place(1, 1, self._stop2_btn)

        self._roll_right_btn = _styled_btn("Roll\nRight", "rotation")
        self._roll_right_btn.clicked.connect(self._esc_roll_right)
        self._roll_right_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._roll_right_btn.customContextMenuRequested.connect(lambda: self._show_editor("roll_right"))
        rot_grid.place(1, 2, self._roll_right_btn)

        self._down_btn = _styled_btn("Down", "vertical")
        self._down_btn.clicked.connect(self._esc_down)
        self._down_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._down_btn.customContextMenuRequested.connect(lambda: self._show_editor("down"))
        rot_grid.place(2, 1, self._down_btn)

        rot_box.setLayout(rot_grid)
        clusters.addWidget(rot_box)

        # --- Light cluster ---
        light_box = QGroupBox("Light")
        light_layout = QVBoxLayout(light_box)
        self._light_up_btn = _styled_btn("+Light", "light", w=90, h=60)
        self._light_up_btn.clicked.connect(self._increase_light)
        self._light_dn_btn = _styled_btn("-Light", "light", w=90, h=60)
        self._light_dn_btn.clicked.connect(self._decrease_light)
        light_layout.addWidget(self._light_up_btn)
        light_layout.addWidget(self._light_dn_btn)
        light_layout.addStretch()
        clusters.addWidget(light_box)

        root.addLayout(clusters)
        self._update_src_status()
        self.adjustSize()

    # ------------------------------------------------------------------
    # Audio + camera view
    # ------------------------------------------------------------------

    def _refresh_audio(self) -> None:
        saved = _cfg.audio or ""
        combo = self._audio_combo
        combo.clear()
        combo.addItem("Off", "")
        mics = microphones()
        for mic_id, name in mics:
            combo.addItem(name, mic_id)
            combo.setItemData(combo.count() - 1, name, Qt.ItemDataRole.ToolTipRole)
        shown = match_microphone(saved, mics) or saved
        if combo.findData(shown) < 0:
            combo.addItem("Saved mic (not connected)", shown)   # resumes on replug
        combo.setCurrentIndex(combo.findData(shown))
        in_use = self.isVisible() or self._camera_view is not None
        self._audio.play(saved if in_use else "")

    def _on_audio_chosen(self, _index: int) -> None:
        _cfg.audio = self._audio_combo.currentData()
        pool.save()
        self._audio.play(_cfg.audio)

    def _refresh_cameras(self) -> None:
        names = camera_names()
        self._camera_combo.clear()
        self._camera_combo.addItems(names)
        self._camera_combo.setCurrentText(default_camera(names, _cfg.camera))

    def _on_camera_chosen(self, name: str) -> None:
        _cfg.camera = name
        self._camera_combo.setCurrentText(name)
        pool.save()

    def open_camera_view(self) -> None:
        if self._camera_view is not None:
            self._camera_view.raise_()
            self._camera_view.activateWindow()
            return
        if not self.isVisible():   # opened from the menu: showEvent hasn't filled this
            self._refresh_cameras()
        controls = [
            ("Forward  W", self._esc_forward, ""),
            ("Back  S", self._esc_backward, ""),
            ("Left  A", self._esc_left, ""),
            ("Right  D", self._esc_right, ""),
            ("STOP  X", self._stop_escs, "stop"),
            ("Up  U", self._esc_up, ""),
            ("Down  J", self._esc_down, ""),
            ("Roll L  I", self._esc_roll_left, ""),
            ("Roll R  K", self._esc_roll_right, ""),
            ("Light +  O", self._increase_light, ""),
            ("Light −  L", self._decrease_light, ""),
        ]
        view = CameraView(self, controls, _cfg.camera or "",
                          _cfg.audio or "", _cfg.record is not False,
                          self._telemetry, _cfg.info is not False, _cfg.level)
        view.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        view.camera_selected.connect(self._on_camera_chosen)
        view.recording_toggled.connect(self._on_recording_toggled)
        view.info_toggled.connect(lambda on: self._save_setting("info", on))
        view.level_set.connect(lambda angles: self._save_setting("level", angles))
        view.closed.connect(self._on_camera_view_closed)
        view.settings_requested.connect(self.camera_settings_requested)
        self._auto = AutoControl(lambda: self.light_control_app, view.set_look,
                                 lambda: self._telemetry.get("depth"), view)
        view.started.connect(self._auto.camera_started)
        view.frame_shown.connect(self._auto.on_frame)
        view.closed.connect(self._auto.stop)
        self._camera_view = view
        self._refresh_audio()
        view.showFullScreen()
        view.activateWindow()
        view.setFocus()

    def close_camera_view(self) -> None:
        if self._camera_view is not None:
            self._camera_view.close()

    def _on_recording_toggled(self, on: bool) -> None:
        self._save_setting("record", on)

    def _save_setting(self, key: str, value) -> None:
        setattr(_cfg, key, value)
        pool.save()

    def motor_levels(self) -> list[int]:
        """Power last commanded to each motor, in percent."""
        app = self._active_esc_app()
        return app.power_levels() if app else []

    def light_percent(self) -> int | None:
        return self.light_control_app.percent() if self.light_control_app else None

    def auto_light(self) -> bool:
        return auto_light_on()

    def _on_light_by_hand(self) -> None:
        if self._auto is not None:
            self._auto.light_taken_over()

    def _on_camera_view_closed(self) -> None:
        self._camera_view = None
        self._auto = None
        self._refresh_audio()
        self.setFocus()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_cameras()
        self._refresh_audio()

    def hideEvent(self, event) -> None:
        if not event.spontaneous() and self._camera_view is None:   # closed, not just minimised
            self._audio.stop()
        super().hideEvent(event)

    def reload_from_config(self) -> None:
        """Drop the previous robot's power levels after a profile switch."""
        self._custom_power.clear()
        self._esc_source = _cfg.esc_source or "pwm"
        for name, rb in self._src_radios.items():
            rb.blockSignals(True)
            rb.setChecked(name == self._esc_source)
            rb.blockSignals(False)
        self._update_src_status()
        self._refresh_cameras()
        self._refresh_audio()

    # ------------------------------------------------------------------
    # Keyboard control
    # ------------------------------------------------------------------

    _KEY_MAP = {
        Qt.Key.Key_W: "_fwd_btn",
        Qt.Key.Key_S: "_bwd_btn",
        Qt.Key.Key_A: "_left_btn",
        Qt.Key.Key_D: "_right_btn",
        Qt.Key.Key_U: "_up_btn",
        Qt.Key.Key_J: "_down_btn",
        Qt.Key.Key_I: "_roll_left_btn",
        Qt.Key.Key_K: "_roll_right_btn",
        Qt.Key.Key_O: "_light_up_btn",
        Qt.Key.Key_L: "_light_dn_btn",
    }

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        key = event.key()
        if key == Qt.Key.Key_X:
            for b in (self._stop1_btn, self._stop2_btn):
                b.setDown(True)
            self._stop_escs()
            return
        attr = self._KEY_MAP.get(key)
        if attr:
            btn: QPushButton = getattr(self, attr)
            btn.setDown(True)
            btn.click()

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        key = event.key()
        if key == Qt.Key.Key_X:
            for b in (self._stop1_btn, self._stop2_btn):
                b.setDown(False)
            return
        attr = self._KEY_MAP.get(key)
        if attr:
            getattr(self, attr).setDown(False)

    # ------------------------------------------------------------------
    # ESC actions
    # ------------------------------------------------------------------

    def _esc_forward(self) -> None:
        self._send_power("forward", [-0.15, 0.15, 0.0, 0.10])

    def _esc_backward(self) -> None:
        self._send_power("backward", [0.20, -0.20, 0.0, -0.15])

    def _esc_left(self) -> None:
        self._send_power("rotate_left", [0.0, 0.0, -0.15, -0.03])

    def _esc_right(self) -> None:
        self._send_power("rotate_right", [0.0, 0.0, 0.50, -0.03])

    def _esc_up(self) -> None:
        self._send_power("up", [0.25, 0.25, 0.0, 0.0])

    def _esc_down(self) -> None:
        self._send_power("down", [-0.15, -0.15, 0.0, 0.0])

    def _esc_roll_left(self) -> None:
        self._send_power("roll_left", [0.75, -0.3, 0.0, 0.0])

    def _esc_roll_right(self) -> None:
        self._send_power("roll_right", [-0.425, 0.6, 0.0, 0.0])

    def _active_esc_app(self):
        return {
            "pwm":    self.esc_control_app,
            "dshot":  self.dshot_app,
            "bdshot": self.bdshot_app,
        }.get(self._esc_source)

    def _on_source_changed(self) -> None:
        for name, rb in self._src_radios.items():
            if rb.isChecked():
                self._esc_source = name
                break
        _cfg.esc_source = self._esc_source
        pool.save()
        self._update_src_status()

    def _update_src_status(self) -> None:
        app = self._active_esc_app()
        if app is None:
            self._src_status.setText("(backend window not open)")
        else:
            self._src_status.setText(f"{app.num_escs} ESC(s)")

    def _stop_escs(self) -> None:
        app = self._active_esc_app()
        if app:
            n = app.num_escs
            levels = self._custom_power.get("stop") or getattr(_cfg, "stop", None) or [0.0] * n
            app.send_all_esc_power(levels)

    def _send_power(self, action: str, default: list[float]) -> None:
        app = self._active_esc_app()
        if app:
            levels = self._custom_power.get(action) or getattr(_cfg, action, None) or default
            app.send_all_esc_power(levels)

    def _increase_light(self) -> None:
        if self.light_control_app:
            self.light_control_app.increase_power()

    def _decrease_light(self) -> None:
        if self.light_control_app:
            self.light_control_app.decrease_power()

    # ------------------------------------------------------------------
    # Power level editor
    # ------------------------------------------------------------------

    def _show_editor(self, action: str) -> None:
        app = self._active_esc_app()
        if not app:
            return
        n = app.num_escs
        current = (self._custom_power.get(action) or getattr(_cfg, action, None) or [0.0]*n)[:n]
        while len(current) < n:
            current.append(0.0)

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Edit {action.replace('_',' ').title()} Power Levels")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel(f"ESC Power Levels (-1.0 to 1.0)"))

        form = QFormLayout()
        spinboxes: list[HDoubleSpinBox] = []
        for i, val in enumerate(current):
            sb = HDoubleSpinBox()
            sb.setRange(-1.0, 1.0)
            sb.setSingleStep(0.01)
            sb.setDecimals(3)  # DShot resolves finer than PWM; allow 3-dp input
            sb.setValue(val)
            spinboxes.append(sb)
            form.addRow(f"ESC {i+1}:", sb)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._custom_power[action] = [sb.value() for sb in spinboxes]
            self._save_custom_power()

    def _save_custom_power(self) -> None:
        for action, levels in self._custom_power.items():
            setattr(_cfg, action, levels)
        pool.save()

    # ------------------------------------------------------------------
    def set_light_control_app(self, app) -> None:
        if app is not None and app is not self.light_control_app:
            app.user_changed.connect(self._on_light_by_hand)
        self.light_control_app = app

    def set_esc_control_app(self, app) -> None:
        self.esc_control_app = app
        self._update_src_status()

    def set_dshot_app(self, app) -> None:
        self.dshot_app = app
        self._update_src_status()

    def set_bdshot_app(self, app) -> None:
        self.bdshot_app = app
        self._update_src_status()

    def closeEvent(self, event) -> None:
        self._save_custom_power()   # the camera view stays open and keeps working
        super().closeEvent(event)


class _GridLayout3x3(QHBoxLayout):
    """3×3 positional button grid backed by nested HBox/VBox layouts."""

    def __init__(self) -> None:
        super().__init__()
        from PySide6.QtWidgets import QGridLayout
        self._grid = QGridLayout()
        self._grid.setSpacing(4)
        self.addLayout(self._grid)

    def place(self, row: int, col: int, widget: QWidget) -> None:
        self._grid.addWidget(widget, row, col)
