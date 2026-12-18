"""Runs the automatic picture and light while the camera view is open."""

import time
from collections import deque

import numpy as np
from PySide6.QtCore import QObject
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

from app_paths import APP_DIR
from apps.camera_worker import run
from apps.qt_camera_settings import prepare_camera
from auto_picture import BrightLogic, FocusLogic, LightLogic, LookLogic, analyse, sharpness
from config_store import pool

_cfg = pool.section("control_pad")
_LOOK_S, _CONTROL_S = .12, .3
_WATER_M = .1               # deeper than this counts as under water
_THIN = 8                   # measure every 8th pixel

status = {"light": "", "focus": "", "by_hand": False}   # shared with the settings pane


def auto_picture_on() -> bool:
    return _cfg.auto_picture is not False


def auto_light_on() -> bool:
    """Wanted, and the driver hasn't taken the light over for now."""
    return _cfg.auto_light is not False and not status["by_hand"]


class AutoControl(QObject):
    def __init__(self, light, set_look, depth, parent=None) -> None:
        """*light()*: the LightControlWindow or None. *set_look*: gets a Look or None.
        *depth()*: metres or None."""
        super().__init__(parent)
        self._light, self._set_look, self._depth = light, set_look, depth
        status["by_hand"] = False
        self._name = ""
        self._hold_turn = 0
        self._turn = 0           # answers about an older camera are ignored
        self._can_focus = False
        self._exposure = None    # what we hold it at, None while the camera decides
        self._can_expose = None  # None: not known yet
        self._times: deque = deque(maxlen=90)
        self._look_at = self._control_at = 0.0
        self._look, self._focus, self._lamp = LookLogic(), FocusLogic(), LightLogic()
        self._bright = BrightLogic()
        self._picture_was_on = False
        self._stats = None
        self._focus_since, self._focus_path = 0.0, []
        self._dark_since = 0.0
        self._before = None      # light level before we took over

    # ------------------------------------------------------------------
    def camera_started(self, name: str) -> None:
        self._name = name
        self._close()
        prepare_camera(name, fresh=True)
        self._dark_since = time.monotonic()
        if auto_picture_on():
            self._hold_focus()
        self._times.clear()

    def stop(self) -> None:
        self._release_light()
        self._release_exposure()
        self._close()
        status.update(light="", focus="", by_hand=False)

    def _close(self) -> None:
        self._turn += 1
        self._can_focus = False
        self._exposure = self._can_expose = None

    def _hold_focus(self) -> None:
        """Take the lens over where it is now."""
        self._can_focus, turn = False, self._turn

        def job(controls):
            c = controls.read().get("focus")
            if c is None or not c.has_manual or c.maximum < FocusLogic.HIGH:
                return None
            position = min(FocusLogic.HIGH, max(FocusLogic.LOW, controls.get("focus")[0]))
            controls.set("focus", position, False)
            return position

        def answer(position, error) -> None:
            if turn == self._turn and error is None and position is not None:
                self._can_focus, self._focus = True, FocusLogic(position)
        run(self._name, job, answer)

    def _hold_exposure(self) -> None:
        """Take the exposure over, if this camera lets us."""
        self._hold_turn += 1
        self._can_expose, turn = False, (self._turn, self._hold_turn)      # until the answer comes

        def job(controls) -> bool:
            c = controls.read().get("exposure")
            if c is None or not (c.has_auto and c.has_manual and c.minimum <= -5 <= c.maximum):
                return False
            controls.set("exposure", BrightLogic.LONGEST_FULL_RATE, False)
            return True

        def answer(ok, error) -> None:
            if turn == (self._turn, self._hold_turn) and error is None and ok:
                self._can_expose = True
                self._exposure, self._bright = BrightLogic.LONGEST_FULL_RATE, BrightLogic()
        run(self._name, job, answer)

    def _release_exposure(self) -> None:
        if self._can_expose is not None:
            run(self._name, lambda c: c.set("exposure", BrightLogic.LONGEST_FULL_RATE, True))
            self._hold_turn += 1             # a late answer must not take it over again
            self._exposure = self._can_expose = None

    # ------------------------------------------------------------------
    def on_frame(self, frame: QVideoFrame) -> None:
        now = time.monotonic()
        self._times.append(now)
        picture = auto_picture_on()
        if picture != self._picture_was_on:
            self._picture_was_on = picture
            self._look = LookLogic()
            if not picture:
                self._set_look(None)
                self._can_focus = False
                status["focus"] = ""
            elif not self._can_focus and self._name:
                self._hold_focus()
        if not (picture and auto_light_on()):
            self._release_exposure()
        if picture and self._can_focus and self._focus.busy:
            self._step_focus(now, frame, self._stats)
        if now < self._look_at or not (picture or auto_light_on()):
            if not auto_light_on():
                self._release_light()
            return
        self._look_at = now + _LOOK_S
        stats = self._stats = measure(frame)
        if stats is None:
            return
        if picture and self._can_focus and not self._focus.busy:
            self._step_focus(now, frame, stats)
        if picture:
            deep = self._look.look.deep
            self._set_look(self._look.step(now, measure(frame, deep) or stats if deep else stats))
        if now < self._control_at:
            return
        self._control_at = now + _CONTROL_S
        if self._can_focus and self._focus.busy:
            return                           # one thing at a time, or they mislead each other
        if auto_light_on():
            self._step_light(now, stats)
        else:
            self._release_light()

    def _fps(self, now: float) -> float | None:
        recent = [t for t in self._times if t >= now - 1.0]
        if len(recent) < 4 or recent[-1] - recent[0] < .5:
            return None
        return (len(recent) - 1) / (recent[-1] - recent[0])

    def _in_air(self) -> bool:
        depth = self._depth()
        return depth is None or depth < _WATER_M

    def _step_focus(self, now: float, frame, stats) -> None:
        value = fine_detail(frame, self._in_air())
        if value is None:
            value = stats.detail * 100, 1.0
        was_busy = self._focus.busy
        if not was_busy:
            self._focus_since = now
        if stats.top > .25:
            self._dark_since = now
        # In the dark there is only noise to focus on: give the light a moment first.
        lit = now - self._dark_since < .05 or now - self._dark_since > 3
        to = self._focus.step(now, value, stats, lit and stats.clipped < .3 and value[0] > 0)
        if to is not None:
            run(self._name, lambda c: c.set("focus", to, False))
        if self._focus.busy or was_busy:
            self._focus_path.append((self._focus.position, value[0], value[1]))
            if not self._focus.busy:
                _log_focus(now - self._focus_since, self._focus_path)
                self._focus_path = []
        status["focus"] = "focusing" if self._focus.busy else "held"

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
            self._lamp, self._bright = LightLogic(), BrightLogic()
        if auto_picture_on() and self._can_expose is None:
            self._hold_exposure()
        level = light.pwm()
        if self._exposure is not None:
            logic = self._bright
            new, exposure = logic.step(now, stats, level, self._exposure)
            if exposure != self._exposure:
                self._exposure = exposure
                run(self._name, lambda c: c.set("exposure", exposure, False))
        else:
            logic = self._lamp
            new = logic.step(now, stats, fps, level)
        if new != level:
            light.set_pwm(new)
        status["light"] = f"{light.percent()}%, {logic.reason}"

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


def _log_focus(seconds: float, path: list) -> None:
    """One line per search: lens position:sharpness:share of fine detail, per picture."""
    try:
        log = APP_DIR / "session_logs" / "focus.log"
        with open(log, "a" if log.exists() and log.stat().st_size < 1_000_000 else "w") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + f" {seconds:.2f}s "
                    + " ".join(f"{p}:{v:.1f}:{share:.2f}" for p, v, share in path) + "\n")
    except OSError:
        pass                     # only for finding faults later


def fine_detail(frame: QVideoFrame, in_air: bool = False) -> tuple | None:
    if (frame.pixelFormat() != QVideoFrameFormat.PixelFormat.Format_NV12
            or not frame.map(QVideoFrame.MapMode.ReadOnly)):
        return None
    try:
        w, h, stride = frame.width(), frame.height(), frame.bytesPerLine(0)
        return sharpness(np.frombuffer(frame.bits(0), np.uint8)[:stride * h].reshape(h, stride)[::6, :w], in_air)
    finally:
        frame.unmap()


def measure(frame: QVideoFrame, deep: float = 0.0):
    """Stats of a frame, or None if it can't be read. *deep*: see Look.deep."""
    under = 0.0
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
            under = float((y < 12).mean())
            black = 16 * (1 - deep)
            y = np.clip((np.arange(256) - black) * 255 / (235 - black), 0, 255).astype(np.uint8)[y]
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
    stats = analyse(y, [c / 255 for c in rgb])
    stats.under = under
    return stats
