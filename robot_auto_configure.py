"""Auto Configure — identify the connected robot and initialise its hardware.

On every (re)connect:
  1. wait for the firmware REPL to answer,
  2. identify the robot by scanning for the I2C chip named in each profile's
     "robot" section, and switch to that profile,
  3. initialise every device in that profile's "robot.auto" list.

Thrusters are only initialised (armed at zero throttle); no drive command is sent.
PWM ESCs do run their normal +/-1 % arming pulses, exactly like the Init button.
"""

import json
import re

from PySide6.QtCore import QObject, QTimer, Signal

from config_store import pool
from configManager import list_config_profiles

_STEP_TIMEOUT_MS = 12000
_PROBE_TRIES = 6


def robot_profiles() -> list[tuple[str, dict]]:
    """(profile name, robot section) of every profile that can be detected."""
    found = []
    for name, path in list_config_profiles().items():
        try:
            robot = json.loads(path.read_text()).get("robot")
        except (OSError, ValueError, AttributeError):
            continue
        if robot and robot.get("detect"):
            found.append((name, robot))
    return sorted(found, key=lambda item: item[1]["detect"].get("order", 99))


class AutoConfigurator(QObject):
    status = Signal(str)
    finished = Signal(bool)

    def __init__(self, main_window, terminal, parser) -> None:
        super().__init__(main_window)
        self._main = main_window
        self._st = terminal
        self._parser = parser
        self.enabled = True
        self._was_connected = False
        self._run = 0   # bumped to cancel whatever is in flight
        terminal.register_connection_state_callback(self._on_connection)

    # ------------------------------------------------------------------
    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self._run += 1
        elif self._st.serial.is_connected():
            self.start()

    def _on_connection(self) -> None:
        connected = self._st.serial.is_connected()
        if connected == self._was_connected:
            return
        self._was_connected = connected
        self._run += 1
        if connected and self.enabled:
            run = self._run
            QTimer.singleShot(700, lambda: run == self._run and self.start())

    def start(self) -> None:
        self._run += 1
        self._say("connecting to robot…")
        self._probe(self._run, _PROBE_TRIES)

    # ------------------------------------------------------------------
    def _say(self, text: str) -> None:
        self._st.show_message(f"\x1b[36m[Auto Configure] {text}\x1b[0m")
        self.status.emit(text)

    def _fail(self, text: str) -> None:
        self._say(text)
        self.finished.emit(False)

    def _ask(self, run: int, cmd: str, callback, timeout_ms: int = _STEP_TIMEOUT_MS) -> None:
        """Send *cmd*; callback(lines, status) fires exactly once, "TIMEOUT" if silent."""
        done = []

        def finish(lines, status):
            if done or run != self._run:
                return
            done.append(True)
            callback(lines, status)

        self._parser.send(cmd, finish)
        QTimer.singleShot(timeout_ms, lambda: finish([], "TIMEOUT"))

    def _probe(self, run: int, tries: int) -> None:
        """The board may still be booting, so repeat until it answers."""
        def on_resp(_lines, status):
            if status in ("OK", "FAIL"):
                # A rebooted board has forgotten which events the UI wants.
                self._st.enable_registered_events()
                self._identify(run, robot_profiles(), [])
            elif tries > 1:
                self._parser.reset()   # lost while booting; show them as aborted
                self._probe(run, tries - 1)
            else:
                self._fail("no reply from the robot — nothing was configured")
        self._ask(run, "event list", on_resp, 1200)

    def _identify(self, run: int, candidates: list, failed: list) -> None:
        if not candidates:
            why = f" (scan failed: {', '.join(failed)})" if failed else ""
            self._fail("robot not recognised" + why + " — choose a profile and initialise manually")
            return
        name, robot = candidates[0]
        det = robot["detect"]

        def on_resp(lines, status):
            addrs = {int(a, 16) for a in re.findall(r"device at (0x[0-9A-Fa-f]+)", "\n".join(lines))}
            if status == "OK" and int(det["addr"], 16) in addrs:
                self._say(f"found {robot.get('name', name)} → {name}")
                self._main.apply_profile(name)
                self._steps(run, list(robot.get("auto", [])), [])
                return
            if status != "OK":
                failed.append(robot.get("name", name))
            self._identify(run, candidates[1:], failed)
        self._ask(run, f"i2c scan {det['scl']} {det['sda']}", on_resp)

    # ------------------------------------------------------------------
    def _steps(self, run: int, steps: list[str], bad: list[str]) -> None:
        if run != self._run:
            return
        if not steps:
            if bad:
                self._fail("finished, but these did not initialise: " + ", ".join(bad))
            else:
                self._say("ready")
                self.finished.emit(True)
            return
        step = steps[0]
        self._say(f"setting up {step}…")

        def done(ok: bool) -> None:
            if run != self._run:
                return
            if not ok:
                bad.append(step)
            self._steps(run, steps[1:], bad)
        self._start_step(run, step, done)

    def _start_step(self, run: int, step: str, done) -> None:
        if step == "ms5837":   # no window of its own
            cfg = pool.section("ms5837", defaults={"scl_gpio": "GPIO41", "sda_gpio": "GPIO40"})
            pins = f"{cfg.scl_gpio} {cfg.sda_gpio}".replace("GPIO", "")
            self._ask(run, "ms5837 deinit", lambda *_: self._ask(
                run, f"ms5837 init {pins}", lambda _l, status: done(status == "OK")))
            return

        win = self._main.device_window(step)
        if win is None:
            done(False)
            return

        # The board keeps running when only the UI restarts, and then refuses a
        # second init. Deinit first; on a fresh board that harmlessly FAILs.
        if step in ("bdshot", "esc"):
            units = win._devices if step == "bdshot" else [e for e in win._escs if e.is_selected()]
            pre = [f"{step} {u._id} deinit" for u in units]
        elif step == "ina228":
            units, pre = [], [f"ina228 {win._dev()} deinit"]
        elif step == "light":
            units, pre = [], []   # "light config" is already repeatable
        else:
            units, pre = [], [f"{step} deinit"]

        def begin() -> None:
            if step == "esc":
                win._init_selected()
            elif step == "bdshot":
                for dev in units:
                    dev._do_init()
            elif step == "light":
                win._init_light()
            elif step == "leakage":
                win._leakage_init()
            else:
                win._do_init()
            self._await(run, step, win, units, done)

        def run_pre() -> None:
            if pre:
                self._ask(run, pre.pop(0), lambda *_: run_pre())
            else:
                begin()
        run_pre()

    def _await(self, run: int, step: str, win, units: list, done) -> None:
        """Watch the responses to this step's init commands."""
        is_init = re.compile(rf"^{step} (\d+ )?(init|config|calibrate)\b")
        need = len(units) or 1
        seen: list[bool] = []
        state = {"over": False}
        timeout = _STEP_TIMEOUT_MS + (6000 * need if step == "esc" else 0)

        def end(ok: bool) -> None:
            if state["over"]:
                return
            state["over"] = True
            self._parser.unregister_response_callback(on_response)
            done(ok)

        def on_response(cmd: str, _lines, status: str) -> None:
            if run != self._run:
                state["over"] = True
                self._parser.unregister_response_callback(on_response)
                return
            if is_init.match(cmd):
                seen.append(status == "OK")
                if len(seen) >= need and (step != "leakage" or len(seen) >= 2):
                    # Let this command's own window callback and, for PWM ESCs,
                    # the timed arming pulses finish before the next step.
                    if step == "esc":
                        wait_armed()
                    else:
                        QTimer.singleShot(150, lambda: after_init(all(seen)))

        def after_init(ok: bool) -> None:
            if ok and step == "ina228" and run == self._run:
                win._do_start()
            end(ok)

        def wait_armed() -> None:
            if run != self._run or state["over"]:
                return
            if all(u._initialized for u in units):
                end(all(seen))
            else:
                QTimer.singleShot(200, wait_armed)

        self._parser.register_response_callback(on_response)
        QTimer.singleShot(timeout, lambda: end(False))
