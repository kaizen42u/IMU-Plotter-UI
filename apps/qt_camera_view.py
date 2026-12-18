"""Full-screen camera view driven by the control pad's keys.

Moving the mouse shows a slim bar of controls at the bottom for a few seconds.
"""

import ctypes
import sys
import time

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QPainter
from PySide6.QtMultimedia import QAudioInput, QCamera, QMediaCaptureSession, QMediaDevices, QVideoSink
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QHBoxLayout, QLabel, QLayout, QPushButton, QVBoxLayout, QWidget,
)

from apps.fpv_overlay import paint_overlay
from apps.video_surface import VideoSurface, graphics_ok
from audio_monitor import find_microphone
from camera_recorder import CameraRecorder

_STALL_S = 5     # restart a camera that sends no picture for this long
_MIC_WAIT_S = 4  # after a reconnect, how long a recording waits for the microphone
_BAR_MS = 3000   # how long the bar stays after the mouse stops
_STYLE = """
#bar { background: rgba(0, 0, 0, 150); border-radius: 8px; }
#bar QPushButton { color: white; background: transparent; border: none;
                   padding: 8px 10px; border-radius: 5px; }
#bar QPushButton:hover { background: rgba(255, 255, 255, 50); }
#bar QPushButton:pressed { background: rgba(255, 255, 255, 110); }
#bar QPushButton#stop { background: rgba(200, 30, 30, 200); font-weight: bold; }
#rec { color: #FF5050; font-weight: bold; background: rgba(0, 0, 0, 120);
       padding: 4px 8px; border-radius: 5px; }
"""

_MAX_WIDTH, _MAX_HEIGHT = 1920, 1080   # above this, decoding lags on a laptop


def camera_names() -> list[str]:
    return [c.description() for c in QMediaDevices.videoInputs()]


def match_camera(names: list[str], saved: str | None) -> str:
    """The attached camera that *saved* means, or ""."""
    if not saved or saved in names:
        return saved or ""
    product = saved.split(":")[0]   # Linux says "DH Camera: DH Camera", Windows "DH Camera"
    return next((n for n in names if n.split(":")[0] == product), "")


def default_camera(names: list[str], saved: str | None) -> str:
    """Saved choice if attached, else the first camera that isn't the laptop's own."""
    external = [n for n in names if "integrated" not in n.lower()]
    return match_camera(names, saved) or (external or names or [""])[0]


def _best_format(device):
    usable = [f for f in device.videoFormats()
              if f.resolution().width() <= _MAX_WIDTH and f.resolution().height() <= _MAX_HEIGHT]
    return max(
        usable,
        key=lambda f: (f.maxFrameRate() >= 24,
                       f.resolution().width() * f.resolution().height(),
                       f.maxFrameRate()),
        default=None,
    )


class CameraView(QWidget):
    """Shows one camera and forwards key presses to *pad*."""

    closed = Signal()
    camera_selected = Signal(str)
    recording_toggled = Signal(bool)
    info_toggled = Signal(bool)
    settings_requested = Signal()
    started = Signal(str)        # the camera sends pictures
    frame_shown = Signal(object)
    level_set = Signal(object)   # IMU angles while level, or None

    def __init__(self, pad, controls, camera: str, mic_id: str, record: bool,
                 telemetry, info: bool, level) -> None:
        super().__init__(None)
        self.setWindowTitle("Camera View")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._pad = pad
        self._mic_id = mic_id
        self._record = record
        self._telemetry = telemetry
        self._info = info
        self._level = level
        self._frame = None
        self._message = ""
        self._preferred = camera   # switch to this one whenever it is attached
        self._using = ""
        self._started_at = 0.0
        self._had_mic = False
        self._camera: QCamera | None = None
        self._session = QMediaCaptureSession(self)
        self._sink = QVideoSink(self)
        self._session.setVideoSink(self._sink)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._recorder = CameraRecorder(self._session, self)
        self._devices = QMediaDevices(self)
        self._devices.videoInputsChanged.connect(self._on_devices_changed)
        self._devices.audioInputsChanged.connect(self._on_mics_changed)

        self._surface = None
        if graphics_ok():
            self._surface = VideoSurface(self, self._paint_info)
            self._surface.failed.connect(self._on_graphics_failed, Qt.ConnectionType.QueuedConnection)
            self._surface.lower()

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        # The bar must never stretch the window past the screen's edge.
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._rec_lbl = QLabel("", self, objectName="rec")
        root.addWidget(self._rec_lbl, 0, Qt.AlignmentFlag.AlignRight)
        root.addStretch()
        self._bar = QWidget(self, objectName="bar")
        self._bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._bar_rows = QBoxLayout(QBoxLayout.Direction.LeftToRight, self._bar)
        self._bar_rows.setContentsMargins(8, 4, 8, 4)
        self._bar_rows.setSpacing(2)
        drive_row, view_row = QHBoxLayout(), QHBoxLayout()   # one line, or two if too wide
        row = drive_row

        def add(text: str, slot, name: str = "") -> QPushButton:
            btn = QPushButton(text, objectName=name)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)   # keep W/A/S/D on the robot
            btn.clicked.connect(lambda: slot())
            row.addWidget(btn)
            return btn

        for text, slot, name in controls:
            add(text, slot, name)
        row = view_row
        self._combo = QComboBox()
        self._combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        row.addWidget(self._combo)
        self._info_btn = add("", self._toggle_info)
        self._level_btn = add("Set level", self._set_level)
        self._level_btn.setToolTip("Only if the IMU is mounted at an angle: put the robot level, then click.\n"
                                   "Makes the horizon flat and the heading 0. Click again to undo.")
        self._rec_btn = add("", self._toggle_recording)
        add("Adjust", self.settings_requested.emit)
        add("Exit  Esc", self.close)
        for r in (drive_row, view_row):
            r.setSpacing(2)
            self._bar_rows.addLayout(r)
            self._bar_rows.setAlignment(r, Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self._bar, 0, Qt.AlignmentFlag.AlignHCenter)
        self.setStyleSheet(_STYLE)
        # Nothing in the bar may move when a label changes or a button hides.
        for btn, texts in ((self._info_btn, ("Hide info  H", "Show info  H")),
                           (self._level_btn, ("Set level", "Clear level")),
                           (self._rec_btn, ("Record", "Stop recording"))):
            self._fix_width(btn, texts)
        self._combo.setFixedWidth(200)
        policy = self._level_btn.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self._level_btn.setSizePolicy(policy)

        self._bar_timer = QTimer(self, singleShot=True, interval=_BAR_MS)
        self._bar_timer.timeout.connect(self._hide_bar)
        self._rec_timer = QTimer(self, interval=500)
        self._rec_timer.timeout.connect(self._update_rec_label)
        self._rec_timer.start()
        self._idle_timer = QTimer(self, interval=100)   # keeps the info live without video
        self._idle_timer.timeout.connect(self._refresh_idle)
        self._idle_timer.start()
        self._last_frame_at = 0.0
        for w in (self, self._bar, *self._bar.findChildren(QWidget)):
            w.setMouseTracking(True)
            w.installEventFilter(self)
        self._show_bar()
        self._update_info_btn()

        self._combo.currentTextChanged.connect(self._on_combo)
        self._on_devices_changed()

    # ------------------------------------------------------------------
    @staticmethod
    def _fix_width(btn: QPushButton, texts) -> None:
        """Make *btn* wide enough for every text it can show."""
        btn.ensurePolished()
        widths = []
        for text in texts:
            btn.setText(text)
            widths.append(btn.sizeHint().width())
        btn.setFixedWidth(max(widths))

    def _fill_combo(self, names: list[str], current: str) -> None:
        self._combo.blockSignals(True)
        self._combo.clear()
        self._combo.addItems(names)
        if current and current not in names:
            self._combo.addItem(current)   # unplugged, but still the one we wait for
        self._combo.setCurrentText(current)
        self._combo.blockSignals(False)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if sys.platform == "win32" and self._surface is not None:
            QTimer.singleShot(0, self._share_screen)   # Qt sets its own size after this event

    def _share_screen(self) -> None:
        """An OpenGL window of exactly the screen's size gets the screen to itself on Windows,
        and menus or the settings window can stay invisible. One extra row below avoids it."""
        g, r = self.screen().geometry(), self.screen().devicePixelRatio()
        ctypes.windll.user32.SetWindowPos(
            ctypes.c_void_p(int(self.winId())), None, g.x(), g.y(),
            round(g.width() * r), round(g.height() * r) + 1, 0x14)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._surface is not None:
            self._surface.setGeometry(self.rect())
        self._bar_rows.setDirection(QBoxLayout.Direction.LeftToRight)
        if self._bar.sizeHint().width() > self.width() - 32:
            self._bar_rows.setDirection(QBoxLayout.Direction.TopToBottom)

    def eventFilter(self, obj, event) -> bool:
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
            self._show_bar()
        return super().eventFilter(obj, event)

    def _show_bar(self) -> None:
        self._bar.show()
        self.unsetCursor()
        self._bar_timer.start()

    def _hide_bar(self) -> None:
        if self._bar.underMouse() or self._combo.view().isVisible():
            self._bar_timer.start()
            return
        self._bar.hide()
        self.setCursor(Qt.CursorShape.BlankCursor)

    # ------------------------------------------------------------------
    def _refresh_idle(self) -> None:
        now = time.monotonic()
        if self._info and now - self._last_frame_at > 0.3:
            self.update()
        if self._camera is not None and now - max(self._started_at, self._last_frame_at) > _STALL_S:
            self._start(self._using)

    def _toggle_info(self) -> None:
        self._info = not self._info
        self.info_toggled.emit(self._info)
        self._update_info_btn()
        self.update()

    def _update_info_btn(self) -> None:
        self._info_btn.setText("Hide info  H" if self._info else "Show info  H")
        self._level_btn.setVisible(self._info)
        self._level_btn.setText("Clear level" if self._level else "Set level")

    def _set_level(self) -> None:
        attitude = self._telemetry.get("attitude")
        if self._level:
            self._level = None
        elif attitude is not None:
            self._level = list(attitude)
        else:
            return
        self.level_set.emit(self._level)
        self._update_info_btn()

    def _toggle_recording(self) -> None:
        self._record = not self._record
        self.recording_toggled.emit(self._record)
        if not self._record:
            self._recorder.stop()
            self._recorder.error = ""
        self._update_rec_label()

    def _keep_recording(self) -> None:
        """Start, or start again: a new file can't begin until the last one is closed."""
        if not self._record or self._frame is None or self._recorder.error:
            return
        # The robot's microphone comes back a moment after its camera.
        if (self._had_mic and self._session.audioInput() is None
                and time.monotonic() - self._started_at < _MIC_WAIT_S):
            return
        self._recorder.start()   # does nothing while one is running

    def _update_rec_label(self) -> None:
        self._keep_recording()
        text = self._recorder.status()
        self._rec_lbl.setText(text)
        self._rec_lbl.setVisible(bool(text))
        self._rec_btn.setText("Stop recording" if self._record else "Record")

    def _on_combo(self, name: str) -> None:
        self._preferred = name
        self.camera_selected.emit(name)
        self._start(name)

    def _on_devices_changed(self) -> None:
        names = camera_names()
        # A robot that loses power must not leave us on the laptop's webcam: wait for it.
        wanted = match_camera(names, self._preferred) or self._using or default_camera(names, None)
        self._fill_combo(names, wanted)
        if self._camera is None or wanted != self._using or wanted not in names:
            self._start(wanted)

    def _on_mics_changed(self) -> None:
        """The robot's microphone can come back after its camera."""
        if (self._camera is not None and self._session.audioInput() is None
                and find_microphone(self._mic_id) is not None):
            if self._recorder.active:
                self._start(self._using)   # sound can't join a running recording
            else:
                self._add_mic()

    def _add_mic(self) -> None:
        mic = find_microphone(self._mic_id)
        if mic is not None:
            self._session.setAudioInput(QAudioInput(mic, self._session))
            self._had_mic = True

    def _stop(self) -> None:
        self._recorder.stop()   # finishes the file; a restart opens a new one
        self._session.setAudioInput(None)
        if self._camera is not None:
            self._camera.stop()
            self._session.setCamera(None)
            self._camera.deleteLater()
            self._camera = None
        self._frame = None
        if self._surface is not None:
            self._surface.set_frame(None)

    def _start(self, name: str) -> None:
        self._stop()
        self._using = name
        self._started_at = time.monotonic()
        device = next((c for c in QMediaDevices.videoInputs() if c.description() == name), None)
        if device is None:
            self._message = f"{name} disconnected, waiting for it…" if name else "No camera connected"
            self.update()
            return
        self._message = f"Starting {name}…"
        self._camera = QCamera(device, self)
        fmt = _best_format(device)
        if fmt is not None:
            self._camera.setCameraFormat(fmt)
        self._camera.errorOccurred.connect(self._on_error)
        self._session.setCamera(self._camera)
        self._recorder.error = ""
        self._add_mic()
        self._camera.start()
        self.update()

    def _on_error(self, error, text: str) -> None:
        if error != QCamera.Error.NoError:
            self._frame = None
            self._message = f"Camera error: {text}"
            self.update()

    def _on_frame(self, frame) -> None:
        if frame.isValid():
            first = self._frame is None
            self._last_frame_at = time.monotonic()
            self._frame = frame   # converted in paintEvent, so late frames are skipped
            if first:
                self.started.emit(self._using)
                self._keep_recording()
            if self._surface is not None:
                self._surface.set_frame(frame)
            self.update()
            self.frame_shown.emit(frame)

    # ------------------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self._surface is not None:
            return
        image = self._frame.toImage() if self._frame is not None else None
        if image is not None and not image.isNull():
            size = image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(
                QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                       size.width(), size.height()),
                image,
            )
        self._paint_info(painter)

    def _paint_info(self, painter: QPainter) -> None:
        if self._frame is None:
            painter.setPen(Qt.GlobalColor.white)
            painter.drawText(self.rect().adjusted(0, self.height() // 3, 0, 0),
                             Qt.AlignmentFlag.AlignCenter, self._message)
        if self._info:
            paint_overlay(painter, QRectF(self.rect()), self._telemetry, self._level,
                          self._pad.motor_levels(), self._pad.light_percent(), self._pad.auto_light())

    def update(self) -> None:
        if self._surface is not None:
            self._surface.update()
        else:
            super().update()

    def set_look(self, look) -> None:
        """Picture filter for the frames to come; without a usable graphics card nothing changes."""
        if self._surface is not None:
            self._surface.look = look

    def _on_graphics_failed(self, error: str) -> None:
        print(f"[Camera] plain drawing, the graphics card can't be used: {error}")
        if self._surface is not None:
            self._surface.hide()
            self._surface.deleteLater()
            self._surface = None
            self.update()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        elif event.key() == Qt.Key.Key_H:
            if not event.isAutoRepeat():
                self._toggle_info()
        else:
            self._pad.keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        self._pad.keyReleaseEvent(event)

    def closeEvent(self, event) -> None:
        self._stop()
        self.closed.emit()
        super().closeEvent(event)
