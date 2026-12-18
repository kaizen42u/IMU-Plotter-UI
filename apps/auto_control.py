"""Runs the automatic picture and light while the camera view is open."""

import time
from collections import deque

import numpy as np
from PySide6.QtCore import QObject
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

from apps.camera_worker import run
from apps.qt_camera_settings import prepare_camera
from auto_picture import FocusLogic, LightLogic, LookLogic, analyse
from config_store import pool

_cfg = pool.section("control_pad")
_LOOK_S, _CONTROL_S = .12, .3
_THIN = 8                   # measure every 8th pixel

status = {"light": "", "focus": "", "by_hand": False}   # shared with the settings pane


def auto_picture_on() -> bool:
    return _cfg.auto_picture is not False


def auto_light_on() -> bool:
    """Wanted, and the driver hasn't taken the light over for now."""
    return _cfg.auto_light is not False and not status["by_hand"]


class AutoControl(QObject):
    def __init__(self, light, set_look, parent=None) -> None:
        """*light()*: the LightControlWindow or None. *set_look*: gets a Look or None."""
        super().__init__(parent)
        self._light, self._set_look = light, set_look
        status["by_hand"] = False
        self._name = ""
        self._turn = 0           # answers about an older camera are ignored
        self._asking = False
        self._focus_at = None    # where the lens is, None if it can't be moved
        self._times: deque = deque(maxlen=90)
        self._look_at = self._control_at = 0.0
        self._look, self._focus, self._lamp = LookLogic(), FocusLogic(), LightLogic()
        self._picture_was_on = False
        self._before = None      # light level before we took over

    # ------------------------------------------------------------------
    def camera_started(self, name: str) -> None:
        self._name = name
        self._close()
        prepare_camera(name, fresh=True)
        self._ask_focus()
        self._times.clear()
        self._focus.restart(time.monotonic())

    def stop(self) -> None:
        self._release_light()
        self._close()
        status.update(light="", focus="", by_hand=False)

    def _close(self) -> None:
        self._turn += 1
        self._asking = False
        self._focus_at = None

    def _ask_focus(self) -> None:
        if self._asking:
            return
        self._asking, turn = True, self._turn

        def answer(value, error) -> None:
            if turn == self._turn:
                # After an error, ask again only once the camera has started again.
                self._asking = error is not None
                self._focus_at = None if error is not None else value[0]
        run(self._name, lambda c: c.get("focus"), answer)

    # ------------------------------------------------------------------
    def on_frame(self, frame: QVideoFrame) -> None:
        now = time.monotonic()
        self._times.append(now)
        picture = auto_picture_on()
        if picture != self._picture_was_on:
            self._picture_was_on = picture
            self._look = LookLogic()
            self._focus.restart(now)
            if not picture:
                self._set_look(None)
                status["focus"] = ""
        if now < self._look_at or not (picture or auto_light_on()):
            if not auto_light_on():
                self._release_light()
            return
        self._look_at = now + _LOOK_S
        stats = measure(frame)
        if stats is None:
            return
        if picture:
            self._set_look(self._look.step(now, stats))
        if now < self._control_at:
            return
        self._control_at = now + _CONTROL_S
        if picture and self._focus_at is not None:
            self._step_focus(now, stats)
        if auto_light_on():
            self._step_light(now, stats)
        else:
            self._release_light()

    def _fps(self, now: float) -> float | None:
        recent = [t for t in self._times if t >= now - 1.0]
        if len(recent) < 4 or recent[-1] - recent[0] < .5:
            return None
        return (len(recent) - 1) / (recent[-1] - recent[0])

    def _step_focus(self, now: float, stats) -> None:
        do = self._focus.step(now, stats, self._focus_at)
        if do == "auto":
            run(self._name, lambda c: c.set("focus", 0, True))
        elif do is not None:
            run(self._name, lambda c: c.set("focus", do, False))
        self._ask_focus()
        status["focus"] = "held" if self._focus.holding else "focusing"

    def _step_light(self, now: float, stats) -> None:
        light, fps = self._light(), self._fps(now)
        if light is None or light.percent() is None:
            self._before = None
            status["light"] = "not set up"
            return
        if fps is None:
            return
        if self._before is None:
            self._before = light.pwm()
            self._lamp = LightLogic()
        level = light.pwm()
        new = self._lamp.step(now, stats, fps, level)
        if new != level:
            light.set_pwm(new)
        status["light"] = f"{light.percent()}%, {self._lamp.reason}"

    def _release_light(self) -> None:
        """Back to the level from before, unless the driver changed it meanwhile."""
        light = self._light()
        if self._before is not None and light is not None and light.percent() is not None:
            light.set_pwm(self._before)
        self._before = None
        status["light"] = ""

    def light_taken_over(self) -> None:
        """The driver used the light control: theirs until the view is opened again."""
        self._before = None
        status["by_hand"] = True
        status["light"] = ""


def measure(frame: QVideoFrame):
    """Stats of a frame, or None if it can't be read."""
    if (frame.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_NV12
            and frame.map(QVideoFrame.MapMode.ReadOnly)):
        try:
            w, h = frame.width(), frame.height()
            s0, s1 = frame.bytesPerLine(0), frame.bytesPerLine(1)
            y = np.frombuffer(frame.bits(0), np.uint8)[:s0 * h].reshape(h, s0)[::_THIN, :w:_THIN].copy()
            c = np.frombuffer(frame.bits(1), np.uint8)[:s1 * (h // 2)].reshape(h // 2, s1)[::_THIN]
            u, v = float(c[:, :w:2 * _THIN].mean()) - 128, float(c[:, 1:w:2 * _THIN].mean()) - 128
        finally:
            frame.unmap()
        if frame.surfaceFormat().colorRange() != QVideoFrameFormat.ColorRange.ColorRange_Full:
            y = _TO_FULL[y]
            u, v = u * 255 / 224, v * 255 / 224
        m = float(y.mean())
        rgb = (m + 1.5748 * v, m - .1873 * u - .4681 * v, m + 1.8556 * u)
    else:
        image = frame.toImage()
        if image.isNull():
            return None
        image = image.convertToFormat(QImage.Format.Format_RGB32)
        p = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.bytesPerLine())
        p = p[:, :image.width() * 4].reshape(image.height(), image.width(), 4)[::_THIN, ::_THIN]
        y = (p[..., 2] * .2126 + p[..., 1] * .7152 + p[..., 0] * .0722).astype(np.uint8)
        rgb = tuple(float(p[..., i].mean()) for i in (2, 1, 0))
    if y.shape[0] < 27 or y.shape[1] < 48:
        return None
    return analyse(y, [c / 255 for c in rgb])


_TO_FULL = np.clip((np.arange(256) - 16) * 255 / 219, 0, 255).astype(np.uint8)
