"""Decides light, focus and colour correction from what the camera shows.

Plain logic, no Qt: each step() gets the time and measurements and returns what to do.

Light: in the dark the camera exposes longer, which lowers its frame rate. So the frame
rate says whether there is enough light: more than that only adds haze, heat and glare.
"""

from dataclasses import dataclass, field

import numpy as np

GRID_W, GRID_H = 48, 27      # coarse brightness map, also used for local contrast


@dataclass
class Stats:
    mean: float              # brightness 0..1
    clipped: float           # share of pixels that are burnt out
    detail: float            # edge strength: drops with haze and bad focus
    low: float               # brightness of the darkest / brightest 1 %
    high: float
    rgb: tuple               # average colour 0..1
    grid: np.ndarray         # GRID_H x GRID_W brightness, 0..1


def analyse(y: np.ndarray, rgb) -> Stats:
    """*y*: brightness, 0..255 full range, already thinned out to a few 10,000 pixels."""
    h, w = y.shape
    hist = np.bincount(y.ravel(), minlength=256)
    total = np.cumsum(hist) / y.size
    f = y.astype(np.float32)
    mean = float(f.mean()) / 255
    edges = float(np.abs(np.diff(f, axis=1)).mean() + np.abs(np.diff(f, axis=0)).mean()) / 255
    bh, bw = h // GRID_H, w // GRID_W
    grid = f[:bh * GRID_H, :bw * GRID_W].reshape(GRID_H, bh, GRID_W, bw).mean(axis=(1, 3)) / 255
    return Stats(mean, float(hist[250:].sum()) / y.size, edges / max(mean, .05),
                 float(np.searchsorted(total, .01)) / 255, float(np.searchsorted(total, .99)) / 255,
                 tuple(float(c) for c in rgb), grid)


LIGHT_MAX = 256
_LIGHT_GAMMA = 2.3


def to_pwm(seen: float) -> int:
    """Light as the eye sees it, 0..100 in even steps, to the lamp's 0..256."""
    return round(LIGHT_MAX * (min(100.0, max(0.0, seen)) / 100) ** _LIGHT_GAMMA)


def to_seen(pwm: int) -> float:
    return 100 * (pwm / LIGHT_MAX) ** (1 / _LIGHT_GAMMA)


class LightLogic:
    """Finds the lowest light that gives the full frame rate, then stays there.

    Goes up in big steps until the rate is full, then halves the gap between too little and
    enough. Later it tries a little less now and then. Works in to_seen() units.
    """

    SETTLE_S = 1.6           # the camera needs about a second to adapt to a new level
    FULL_RATE = .9           # of the best frame rate seen
    STEP = 12.0
    FINE = 2.0               # close enough
    TRY_LOWER_S = 30         # how often to check whether less would do

    def __init__(self) -> None:
        self._next = 0.0
        self._best_fps = 30.0
        self._too_little = None  # highest level known to be too dark
        self._enough = 100.0     # lowest level known to be enough
        self._rise = None        # (level, detail, fps) before the last step up
        self._glare_from = None  # (level that glared, until)
        self._lower_at = None
        self._lower_wait = self.TRY_LOWER_S
        self.reason = ""

    def step(self, now: float, s: Stats, fps: float, pwm: int) -> int:
        """The lamp value, 0..256, to use now."""
        if now < self._next:
            return pwm
        level = to_seen(pwm)
        self._best_fps = min(60.0, max(self._best_fps * .9999, fps))
        slow = fps < self._best_fps * self.FULL_RATE or s.mean < .2
        rise, self._rise = self._rise, None
        if self._glare_from is not None and now > self._glare_from[1]:
            self._glare_from = None
        if slow:
            if (rise is not None and fps < rise[2] * 1.05 and s.detail < rise[1] * .8 and s.mean >= .2):
                self._glare_from = (rise[0] + self.FINE, now + 60)
                return self._go(now, rise[0], "more light only adds haze")
            return self._more(now, s, fps, pwm, level)
        self._enough = level
        if s.clipped > .12 and pwm > 0:
            self._glare_from = (level, now + 60)
            return self._go(now, level - self.STEP / 2, "glare")
        if self._too_little is not None and level - self._too_little > self.FINE:
            low = to_pwm(self._too_little)
            if pwm - low > 1:
                middle = to_pwm((level + self._too_little) / 2)
                return self._go(now, to_seen(min(pwm - 1, max(low + 1, middle))), "fine tuning")
        self.reason = "enough light"
        if self._lower_at is None:
            self._lower_at = now + self._lower_wait
        elif now >= self._lower_at and pwm > 0:
            self._too_little = None
            self._lower_at = now + self.SETTLE_S     # still fine: carry on down
            return self._go(now, min(level - self.STEP / 3, to_seen(pwm - 1)), "trying less")
        return pwm

    def _more(self, now, s, fps, pwm, level) -> int:
        tuning = self.reason in ("fine tuning", "trying less")
        self._too_little = level
        if tuning:                                   # just below enough
            if self.reason == "trying less":
                self._lower_wait = min(240, self._lower_wait * 2)
                up = max(level + self.STEP / 3, to_seen(pwm + 1))
            else:
                up = self._enough
            self._lower_at = now + self._lower_wait
        else:
            self._lower_at = None
            up = level + self.STEP
        if self._glare_from is not None:
            up = min(up, self._glare_from[0] - self.FINE)
        if up <= level + .1 or pwm >= LIGHT_MAX:
            self.reason = "at its limit"
            return pwm
        self._rise = (level, s.detail, fps)
        return self._go(now, up, "fine tuning" if tuning else "too dark")

    def _go(self, now, level, reason) -> int:
        self._next = now + self.SETTLE_S
        self.reason = reason
        return to_pwm(level)


class FocusLogic:
    """Lets autofocus work, then holds it, so it can't hunt on drifting particles."""

    STEADY_S, GIVE_UP_S, RETRY_S = 1.5, 8.0, 15.0

    def __init__(self) -> None:
        self.restart(0.0)

    def restart(self, now: float) -> None:
        self.holding = False
        self._since = now
        self._seen: list = []    # (time, focus, detail)
        self._ref = None
        self._bad_since = None
        self._retry_at = None

    def step(self, now: float, s: Stats, focus: int):
        """None: leave it. "auto": let the camera focus. A number: hold that focus."""
        if not self.holding:
            self._seen.append((now, focus, s.detail))
            recent = [f for t, f, _ in self._seen if t >= now - self.STEADY_S]
            steady = now - self._since >= self.STEADY_S + .5 and max(recent) - min(recent) <= 20
            if not steady and now - self._since < self.GIVE_UP_S:
                return None
            self.holding = True
            self._ref, self._bad_since = (s.detail, s.grid), None
            if steady:
                self._retry_at = None
                return focus
            self._retry_at = now + self.RETRY_S      # hunting: take the sharpest it passed
            return max(self._seen, key=lambda e: e[2])[1]
        detail, grid = self._ref
        moved = float(np.abs(s.grid / max(s.mean, .05) - grid / max(float(grid.mean()), .05)).mean())
        if s.detail < detail * .7 or moved > .25:
            self._bad_since = self._bad_since or now
            if now - self._bad_since >= .6:
                self.restart(now)
                return "auto"
        else:
            self._bad_since = None
        if self._retry_at is not None and now >= self._retry_at:
            self.restart(now)
            return "auto"
        return None


@dataclass
class Look:
    """What the picture filter applies. The defaults change nothing."""
    gain: np.ndarray = field(default_factory=lambda: np.ones(3, np.float32))
    red: float = 0.0             # red rebuilt from green, where water swallowed it
    black: float = 0.0
    white: float = 1.0
    local: float = 0.0           # local contrast
    sharpen: float = 0.0
    grid: np.ndarray = field(default_factory=lambda: np.full((GRID_H, GRID_W), .5, np.float32))


def _ramp(x: float, lo: float, hi: float) -> float:
    return min(1.0, max(0.0, (x - lo) / (hi - lo)))


class LookLogic:
    """Follows the scene slowly enough that the picture never pumps."""

    def __init__(self) -> None:
        self.look = Look()
        self._last = None

    def step(self, now: float, s: Stats) -> Look:
        r, g, b = (min(.98, max(.02, c)) for c in s.rgb)
        water = _ramp(1 - r / max(g, b), .15, .45)     # 0 in air: colours stay as they are
        red = min(1.0, water * max(0.0, max(g, b) - r) / ((1 - r) * g))
        r2 = r + red * (1 - r) * g
        grey = (r2 + g + b) / 3
        gain = np.array([1 + .8 * water * (min(2.2, max(.6, grey / c)) - 1) for c in (r2, g, b)], np.float32)
        hazy = 1 - _ramp(s.high - s.low, .45, .85)
        target = Look(gain, red, min(.25, .9 * s.low) * (.4 + .6 * hazy),
                      max(.6, min(1.0, s.high + .04)) if hazy > 0 else 1.0,
                      .25 + .35 * hazy, .35 + .35 * hazy, s.grid.astype(np.float32))
        k = 1.0 if self._last is None else 1 - float(np.exp(-(now - self._last) / .8))
        self._last = now
        old = self.look
        self.look = Look(*(a + (b - a) * k for a, b in (
            (old.gain, target.gain), (old.red, target.red), (old.black, target.black),
            (old.white, target.white), (old.local, target.local), (old.sharpen, target.sharpen))),
            old.grid + (target.grid - old.grid) * max(k, .3))
        return self.look
