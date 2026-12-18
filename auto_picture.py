"""Decides light, focus and colour correction from what the camera shows.

Plain logic, no Qt: each step() gets the time and measurements and returns what to do.

Light: left alone, the camera exposes longer in the dark, which lowers its frame rate and
burns out whatever the lamp hits. So BrightLogic fixes the exposure and sets the brightness
with the lamp. LightLogic is for cameras whose exposure can't be set: it goes by frame rate.
"""

from dataclasses import dataclass, field

import numpy as np

BURNT = 236                  # the robot's camera shows pure white as 240 of 255
GRID_W, GRID_H = 48, 27      # coarse brightness map, also used for local contrast


@dataclass
class Stats:
    mean: float              # brightness 0..1
    clipped: float           # share of pixels that are burnt out
    detail: float            # edge strength: drops with haze and bad focus
    low: float               # brightness of the darkest / brightest 1 %
    high: float
    top: float               # brightness that only 5 % exceed: ignores small reflections
    rgb: tuple               # average colour 0..1
    grid: np.ndarray         # GRID_H x GRID_W brightness, 0..1
    dark: np.ndarray = None  # darkest spot of each of those cells
    under: float = 0.0       # share of the picture darker than video black should be


def analyse(y: np.ndarray, rgb) -> Stats:
    """*y*: brightness, 0..255 full range, already thinned out to a few 10,000 pixels."""
    h, w = y.shape
    hist = np.bincount(y.ravel(), minlength=256)
    total = np.cumsum(hist) / y.size
    f = y.astype(np.float32)
    mean = float(f.mean()) / 255
    edges = float(np.abs(np.diff(f, axis=1)).mean() + np.abs(np.diff(f, axis=0)).mean()) / 255
    bh, bw = h // GRID_H, w // GRID_W
    cells = f[:bh * GRID_H, :bw * GRID_W].reshape(GRID_H, bh, GRID_W, bw)
    grid, dark = cells.mean(axis=(1, 3)) / 255, cells.min(axis=(1, 3)) / 255
    return Stats(mean, float(hist[BURNT:].sum()) / y.size, edges / max(mean, .05),
                 float(np.searchsorted(total, .01)) / 255, float(np.searchsorted(total, .99)) / 255,
                 float(np.searchsorted(total, .95)) / 255, tuple(float(c) for c in rgb), grid, dark)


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


class BrightLogic:
    """Holds the picture's brightness: with the lamp first, with the exposure when that's not enough.

    Exposures are powers of two seconds.
    """

    LONGEST_FULL_RATE = -5       # 1/32 s: the longest that still gives 30 pictures a second
    LONGEST, SHORTEST = -4, -11
    STOP = 1.55                  # how much brighter the picture gets per exposure step

    def __init__(self) -> None:
        self._next = 0.0
        self._glared = None          # (lamp value that was too bright, until)
        self._burnt_at = None        # lamp value when the picture started to burn out
        self._mirror = False
        self.reason = ""

    def level(self, s: Stats, pwm: int) -> float:
        """1 is right. Sees through the lamp's own reflection in glass."""
        if s.top < BURNT / 255:
            self._burnt_at, self._mirror = None, False
        elif self._burnt_at is None or pwm > self._burnt_at:
            self._burnt_at = pwm
        elif 0 < pwm <= self._burnt_at / 4:
            self._mirror = True              # as white with a quarter of the light: the lamp itself
            self._glared = None
        if self._mirror:
            return s.mean / .35              # judge by the rest of the picture
        return max(s.top / .86, s.mean / .5)

    def step(self, now: float, s: Stats, pwm: int, exposure: int) -> tuple[int, int]:
        """The lamp value, 0..256, and exposure to use now."""
        if now < self._next and not (s.mean > .85 and pwm > 0 and now > self._next - .2):
            return pwm, exposure
        level = self.level(s, pwm)
        band = .08 if pwm >= 12 else .13         # one lamp step is a big one down there
        if level > 1 + band:
            self.reason = "less glare"
            if exposure > self.LONGEST_FULL_RATE or (pwm == 0 and exposure > self.SHORTEST):
                return self._expose(now, pwm, exposure - 1)
            if pwm > 0:
                self._glared = (pwm, now + 120)
                burnt = s.top >= BURNT / 255 and not self._mirror              # can't tell by how much: take a big step
                return self._lamp(now, min(pwm - 1, round(pwm * ((.15 if s.mean > .85 else .3 if s.clipped > .25 else .6) if burnt else level ** -1.05)))), exposure
        elif level < 1 - band:
            longer = level * self.STOP < 1 + band
            if exposure < self.LONGEST_FULL_RATE:
                if longer:
                    self.reason = "too dark"
                    return self._expose(now, pwm, exposure + 1)
            elif pwm < LIGHT_MAX:
                more = min(4.0, max(level, .05) ** -1.05)
                new = min(LIGHT_MAX, max(pwm + 1, 4 if level < .6 else 0, round(pwm * more)))
                if self._glared is not None and (now > self._glared[1] or level < .5):
                    self._glared = None              # the scene has changed
                if self._glared is not None:         # or it would flicker between two levels
                    new = min(new, self._glared[0] - 1)
                if new > pwm:
                    self.reason = "too dark"
                    return self._lamp(now, new), exposure
            elif longer and exposure < self.LONGEST:
                return self._expose(now, pwm, exposure + 1)
            else:
                self.reason = "at its limit"
                return pwm, exposure
        self.reason = "ignoring a reflection" if self._mirror else "enough light"
        return pwm, exposure

    def _lamp(self, now: float, pwm: int) -> int:
        self._next = now + .4
        return pwm

    def _expose(self, now: float, pwm: int, exposure: int) -> tuple[int, int]:
        self._next = now + 1.0
        return pwm, exposure


def sharpness(y: np.ndarray, in_air: bool = False) -> tuple[float, float]:
    """Fine detail in a picture of raw brightness at full width (rows may be thinned out),
    and its share of the coarse detail, which tells blurred from sharp whatever the scene.

    Goes by areas, so a few hard edges or drifting particles can't outvote the rest, and
    leaves out burnt-out areas. Out of the water the robot's window mirrors its lamps and lens
    in the middle columns, sharp at the wrong distance: those are left out too.
    """
    h, w = y.shape[0] // 8 * 8, y.shape[1] // 128 * 128
    if not h or not w:
        return 0.0, 1.0
    q = y[:h, :w].astype(np.int16)
    g = np.zeros((h, w), np.float32)
    g[:, 1:-1] = q[:, 2:] - q[:, :-2]
    energy = np.square(g, out=g).reshape(8, h // 8, 16, w // 16).mean(axis=(1, 3))
    blocks = y[:h, :w].reshape(h, 128, -1).mean(axis=2, dtype=np.float32)
    steps = np.zeros_like(blocks)
    steps[:, :-1] = np.square(blocks[:, 1:] - blocks[:, :-1])
    coarse = steps.reshape(8, h // 8, 16, -1).mean(axis=(1, 3))
    light = y[:h, :w:4].reshape(8, h // 8, 16, -1).mean(axis=(1, 3))
    weight = np.ones((8, 16))
    weight[2:6, 4:12] = 2
    if in_air:
        weight[:, 6:11] = 0
    weight[light > 228] = 0
    if not weight.any():
        return 0.0, 0.0
    fine, coarse = (float((np.sqrt(e) * weight).sum() / weight.sum()) for e in (energy, coarse))
    return fine / max(float(light.mean()), 8.0) * 100, fine / max(coarse, .5)


def _change(a: np.ndarray, b: np.ndarray, coarse: bool = False) -> float:
    """How different two brightness maps are, whatever the light; *coarse*: and whatever the focus."""
    if coarse:
        a, b = (g.reshape(GRID_H // 3, 3, GRID_W // 6, 6).mean(axis=(1, 3)) for g in (a, b))
    return float(np.abs(a / max(float(a.mean()), .05) - b / max(float(b.mean()), .05)).mean())


class FocusLogic:
    """Small corrections from where the lens is; one quick pass over the range if that won't do.

    The camera's own autofocus starts over from the far end every time, which looks like
    zooming in and out. Going uphill only, on the other hand, gets stuck on dirt and
    reflections, so a result that isn't really sharp is always followed by a pass. And as the
    robot may move during a search, the result is checked, and the search repeated if it's off.
    """

    # Larger is nearer. Beyond about 580 the lens sees the dirt and drops on the robot's own
    # window, which would look like the sharpest thing around. Things touching it need about 520.
    LOW, HIGH = 160, 540
    STEP = 25
    MOVING_S = 1.2               # blurred for this long before searching while the view moves
    PASS_S = 4.0                 # and this long before a whole pass
    WAIT_S = 2.0                 # longest wait after searches that changed little
    DELAY_S = .09                # until a small move shows in the picture
    SPEED = 1400.0               # of a pass, per second
    LAG_S = .05                  # between a move and the picture of it, during a pass
    BLURRED = .28                # sharp pictures have a larger share of fine detail

    def __init__(self, position: int = 270) -> None:
        self.position = position
        self._search = None      # the running search, a generator
        self._settled = True     # it wants settled pictures, not every one
        self._ready_at = 0.0     # when the picture shows the last move
        self._values: list = []
        self._ref = None         # (sharpness, grid) when last focused
        self._smooth = None
        self._last = None
        self._bad_since = None
        self._begun_from = position
        self._allowed_at = 0.0   # no new search before this
        self._wait = .3
        self._share = 1.0        # share of fine detail now
        self._limit = self.BLURRED   # lower once a scene has proved to give no better
        self._best = (0.0, position)     # sharpest seen in this search
        self._pass_top = 0.0     # sharpest the last pass saw
        self._begun_grid = None  # the view when this search began
        self._unsure = False     # the view changed during the last search
        self._calm = (None, 0.0)     # (view, since when it has looked like that)
        self._last_pass = None   # (position, sharpness) a pass led to, while the scene stays
        self._ended_at = self._good_at = 0.0     # last search; last time it was sharp or had a pass
        self._may_pass = True
        self._passed = False     # this search has had its pass
        self._again = True       # focus as soon as possible

    @property
    def busy(self) -> bool:
        return self._search is not None

    def step(self, now: float, sharp: tuple, s: Stats, usable: bool = True):
        """Call with every picture. *sharp*: from sharpness(). *usable*: neither black nor burnt out.
        Returns a new position or None."""
        value, self._share = sharp
        if self._calm[0] is None or _change(s.grid, self._calm[0], True) > .06:
            self._calm = (s.grid, now)
        calm = now - self._calm[1] > .2
        if not usable:
            if self._search is not None:         # misleading from here on: start again later
                self._search, self._again = None, True
            self._smooth = self._bad_since = None
            return None
        if self._search is not None:
            if self._settled:
                if now < self._ready_at:
                    return None
                self._values.append(value)
                if len(self._values) < 2:
                    return None
                value, self._values = sum(self._values) / len(self._values), []
            if value > self._best[0]:
                self._best = (value, self.position)
            return self._advance(now, value)
        dt = 0.0 if self._last is None else min(.5, now - self._last)
        self._last = now
        if now < self._ready_at:
            return None
        self._smooth = value if self._smooth is None else self._smooth + (value - self._smooth) * min(1, dt / .12)
        if self._again:
            return self._begin(now, s.grid)
        blurred = self._share < self._limit
        if self._ref is None:
            self._unsure = _change(s.grid, self._begun_grid, True) > .06
            self._ref = (self._smooth, s.grid)
            if self._smooth < .7 * self._best[0]:        # not what the search promised
                self._last_pass = None
                return self._begin(now, s.grid)
            if self._passed:
                before, self._last_pass = self._last_pass, (self.position, self._smooth)
                same = (before is not None and abs(before[0] - self.position) < 40
                        and abs(before[1] / max(self._smooth, .01) - 1) < .2)
                if blurred and (same or self._smooth > .8 * self._pass_top
                                and _change(s.grid, self._begun_grid, True) < .06):
                    self._limit = .85 * self._share      # it doesn't get better here
            return None
        ref, grid = self._ref
        moved = _change(s.grid, grid)
        if moved > .12:
            self._last_pass = None
        if self._unsure and now - self._calm[1] > .3:
            return self._begin(now, s.grid)      # one small check now that it is still
        if self._smooth < ref * .72 or moved > .25 or blurred:
            self._bad_since = self._bad_since or now
            # A moving picture is blurred by the movement: give it a moment to calm down.
            news = calm and self._calm[1] > self._ended_at       # a new view, and now still
            if now - self._bad_since >= (.2 if calm else self.MOVING_S) and (news or now >= self._allowed_at):
                return self._begin(now, s.grid)
        else:
            self._bad_since = None       # sharpness drifts by itself: follow it slowly
            self._limit += (self.BLURRED - self._limit) * min(1, dt / 60)
            self._ref = (ref + (self._smooth - ref) * min(1, dt / 6), grid + (s.grid - grid) * min(1, dt / 6))
        return None

    # ------------------------------------------------------------------
    def _begin(self, now: float, grid: np.ndarray):
        self._again = False
        self._begun_grid = grid
        self._bad_since = None
        self._begun_from = self.position
        self._values = []
        blurred = self._share < self.BLURRED or self._ref is not None and self._smooth < .5 * self._ref[0]
        self._passed = False
        self._best = (0.0, self.position)
        # A pass looks like zooming, so not while moving, unless small steps haven't helped for long.
        if self._share >= self._limit:
            self._good_at = now
        self._may_pass = now - self._calm[1] > .2 or now - self._good_at > self.PASS_S or self._ref is None
        return self._start_pass(now, self._smooth) if blurred and self._may_pass else self._start_climb(now, self.position)

    def _start_pass(self, now: float, value: float):
        self._passed, self._settled, self._search = True, False, self._pass()
        next(self._search)
        return self._advance(now, value)

    def _start_climb(self, now: float, position: float, step: float = STEP):
        self._settled, self._search, self._values = True, self._climb(position, step), []
        next(self._search)                   # wants the value right here first
        return self._move(now, position)

    def _advance(self, now: float, value: float):
        try:
            self._settled, position = self._search.send((now, value))
        except StopIteration as end:
            best, sharp = end.value
            if not self._settled and sharp:                  # a pass is quick but a little off
                self._pass_top = sharp
                self._best = (0.0, self.position)            # its pictures say little about the result
                return self._start_climb(now, best, 18)
            if self._share < self._limit and not self._passed and self._may_pass:       # stuck on something blurred
                return self._start_pass(now, value)
            self._search = None
            self._ref = self._smooth = None
            # A search that changed little was not worth it: wait longer before the next one.
            self._wait = min(self.WAIT_S, self._wait * 1.8) if abs(best - self._begun_from) <= 50 else .3
            self._allowed_at = now + self._wait
            self._ended_at = now
            if self._share >= self._limit or self._passed:
                self._good_at = now
            out = self._move(now, best)
            self._ready_at = max(self._ready_at, now + .12)
            return out
        return self._move(now, position)

    def _move(self, now: float, position: float) -> int | None:
        position = round(min(self.HIGH, max(self.LOW, position)))
        distance = abs(position - self.position)
        if not distance:
            return None
        self.position = position
        self._ready_at = now + self.DELAY_S + min(.15, distance * .0006)
        return position

    def _climb(self, start: float, step: float = STEP):
        """Yields (True, position) to look at, gets (time, sharpness); returns (best, sharpness)."""
        seen = {}

        def look(position):
            position = round(min(self.HIGH, max(self.LOW, position)))
            if position not in seen:
                seen[position] = (yield True, position)[1]
            return position, seen[position]

        def top():
            best = max(seen, key=seen.get)
            return best, seen[best]

        here = yield from look(start)
        first = step
        up = yield from look(here[0] + step)
        if up[1] > here[1] * 1.015:
            way, last, before = 1, up, here
        else:
            down = yield from look(here[0] - step)
            if down[1] <= here[1] * 1.015:
                return _summit(down, here, up), here[1]      # already there
            way, last, before = -1, down, here
        while True:
            step = min(90, step * 1.5) if first == self.STEP else step   # only fine-tuning otherwise
            new = yield from look(last[0] + way * step)
            if new[0] == last[0]:                    # at the end of the range
                if abs(last[0] - before[0]) <= first:
                    return last
                new, last = last, (yield from look(last[0] - way * first))
                if last[1] <= new[1]:
                    return new
                break                                # went past the top
            if new[1] <= last[1]:
                break
            before, last = last, new
        best = _summit(before, last, new)
        if abs(new[0] - before[0]) > 110:            # wide apart: look once more at the top
            middle = yield from look(best)
            near = sorted(seen.items(), key=lambda e: abs(e[0] - middle[0]))
            low = next((e for e in near if e[0] < middle[0]), None)
            high = next((e for e in near if e[0] > middle[0]), None)
            if low and high and middle[1] >= max(low[1], high[1]):
                return _summit(low, middle, high), middle[1]
            return top()
        return best, last[1]

    def _pass(self):
        """Moves steadily to the nearer end, then to the other; yields (False, position) per picture."""
        now, value = yield False, self.position
        sent = [(now - 1, self.position)]            # (time, position)
        seen = [(self.position, value)]
        turned = False
        ends = (self.HIGH, self.LOW) if self.position > (self.LOW + self.HIGH) / 2 else (self.LOW, self.HIGH)
        first, share = value, self._share
        for end in (*ends, ends[0]):                 # the third only after turning around early
            if end == ends[0] and len(sent) > 1 and not turned:
                break
            if len(sent) > 1 and turned and end == ends[0] and share > self.BLURRED:
                break
            position, stop_at, before = float(self.position), None, now
            while True:
                if position != end:
                    reach = self.SPEED * min(.07, max(.02, now - before))
                    position = min(end, position + reach) if end > position else max(end, position - reach)
                    sent.append((now, position))
                    if position == end:
                        stop_at = now + self.LAG_S + .04
                before = now
                now, value = yield False, position
                seen.append((float(np.interp(now - self.LAG_S, [t for t, _ in sent], [p for _, p in sent])), value))
                best = max(v for _, v in seen)
                # Clearly over a real top: no need to look any further.
                share = max(share, self._share)
                if share > self.BLURRED and best > 2 * min(v for _, v in seen) and max(v for _, v in seen[-2:]) < .6 * best:
                    return self._peak(seen)
                if (end == ends[0] and not turned and abs(seen[-1][0] - self._begun_from) > 35
                        and max(v for _, v in seen[-2:]) < .94 * first and best < 1.05 * first):
                    turned = True                    # getting worse: try the other way first
                    break
                if stop_at is not None and now >= stop_at or position == end and stop_at is None:
                    break
        if max(v for _, v in seen) < 1.25 * min(v for _, v in seen):
            return self._begun_from, 0.0             # nothing to focus on: go back
        return self._peak(seen)

    @staticmethod
    def _peak(seen: list) -> tuple:
        """Middle of the sharpest stretch, so one lucky picture doesn't decide."""
        x, v = (np.array(a) for a in zip(*seen))
        i = int(v.argmax())
        near = (np.abs(x - x[i]) < 60) & (v > .8 * v[i])
        weight = (v[near] - .75 * v[i]) ** 2
        return float((x[near] * weight).sum() / weight.sum()), float(v[i])


def _summit(a, b, c) -> float:
    """Top of the curve through three (position, sharpness), b being the highest."""
    (x0, y0), (x1, y1), (x2, y2) = a, b, c
    if not (min(x0, x2) < x1 < max(x0, x2)):
        return x1
    y0, y1, y2 = (float(np.log(max(v, 1e-6))) for v in (y0, y1, y2))
    p, q = (x1 - x0) * (y1 - y2), (x1 - x2) * (y1 - y0)
    if p - q == 0:
        return x1
    x = x1 - .5 * ((x1 - x0) * p - (x1 - x2) * q) / (p - q)
    return min(max(x, min(x0, x2)), max(x0, x2))


@dataclass
class Look:
    """What the picture filter applies. The defaults change nothing."""
    gain: np.ndarray = field(default_factory=lambda: np.ones(3, np.float32))
    red: float = 0.0             # red rebuilt from green, where water swallowed it
    black: float = 0.0
    white: float = 1.0
    local: float = 0.0           # local contrast
    even: float = 0.0            # evens out the light: calms hot spots, lifts dark parts
    sharpen: float = 0.0
    lift: float = 0.0            # brightens dark parts: times 1 + this at black, nothing at white
    grid: np.ndarray = field(default_factory=lambda: np.full((GRID_H, GRID_W), .5, np.float32))
    veil: np.ndarray = field(default_factory=lambda: np.zeros((GRID_H, GRID_W), np.float32))  # haze to take off
    deep: float = 0.0            # 1: also show what the camera sends below video black (16)


EVEN = .4
LIFT = 2.5


def _soft(grid: np.ndarray) -> np.ndarray:
    """Blurred a little, so the filter leaves no edges around bright things."""
    g = np.pad(grid.astype(np.float32), 1, mode="edge")
    g = (g[:-2] + 2 * g[1:-1] + g[2:]) / 4
    return (g[:, :-2] + 2 * g[:, 1:-1] + g[:, 2:]) / 4


VEIL = .7


def _veil(dark: np.ndarray) -> np.ndarray:
    """Haze from backscatter or the lamp's reflection: smooth, and over dark things too. So it
    is what even the darkest spot of a wide surrounding has; a white thing rarely fills that."""
    def wide(a, size, how):
        pad = size // 2
        for axis in (0, 1):
            p = np.pad(a, [(pad, pad) if i == axis else (0, 0) for i in (0, 1)], mode="edge")
            a = how(np.lib.stride_tricks.sliding_window_view(p, size, axis=axis), axis=-1)
        return a
    return (VEIL * np.minimum(.5, wide(wide(dark, 13, np.min), 13, np.mean))).astype(np.float32)


def _ramp(x: float, lo: float, hi: float) -> float:
    return min(1.0, max(0.0, (x - lo) / (hi - lo)))


class LookLogic:
    """Follows the scene slowly enough that the picture never pumps."""

    def __init__(self) -> None:
        self.look = Look()
        self._last = None
        self._sends_deep = False

    def step(self, now: float, s: Stats) -> Look:
        # This camera says its black is 16 but sends down to 0: everything dark was cut off.
        self._sends_deep = self._sends_deep or s.under > .002
        r, g, b = (min(.98, max(.02, c)) for c in s.rgb)
        water = _ramp(1 - r / max(g, b), .15, .45)     # 0 in air: colours stay as they are
        red = min(1.0, water * max(0.0, max(g, b) - r) / ((1 - r) * g))
        r2 = r + red * (1 - r) * g
        grey = (r2 + g + b) / 3
        gain = np.array([1 + .8 * water * (min(2.2, max(.6, grey / c)) - 1) for c in (r2, g, b)], np.float32)
        hazy = 1 - _ramp(s.high - s.low, .45, .85)
        target = Look(gain, red, min(.25, .9 * s.low) * (.4 + .6 * hazy),
                      max(.6, min(1.0, s.high + .04)) if hazy > 0 else 1.0,
                      .25 + .35 * hazy, EVEN, .35 + .35 * hazy, LIFT, _soft(s.grid), self._haze(s))
        k = 1.0 if self._last is None else 1 - float(np.exp(-(now - self._last) / .8))
        self._last = now
        old = self.look
        self.look = Look(*(a + (b - a) * k for a, b in (
            (old.gain, target.gain), (old.red, target.red), (old.black, target.black),
            (old.white, target.white), (old.local, target.local), (old.even, target.even),
            (old.sharpen, target.sharpen), (old.lift, target.lift))),
            old.grid + (target.grid - old.grid) * max(k, .3), old.veil + (target.veil - old.veil) * k,
            old.deep + (self._sends_deep - old.deep) * k)
        return self.look

    @staticmethod
    def _haze(s: Stats) -> np.ndarray:
        return _veil(s.dark) if s.dark is not None else np.zeros((GRID_H, GRID_W), np.float32)
