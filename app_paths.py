"""Where the app keeps its files: profiles, global.json, logs and recordings."""

import os
import shutil
import sys
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)   # running as the standalone .exe


def _app_dir() -> Path:
    if not FROZEN:
        return Path(__file__).resolve().parent
    folder = Path(sys.executable).resolve().parent
    try:   # next to the .exe, unless that folder is read-only (Program Files)
        probe = folder / ".write_test"
        probe.touch()
        probe.unlink()
        return folder
    except OSError:
        fallback = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "IMU Plotter UI"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


APP_DIR = _app_dir()


def _prepare_frozen() -> None:
    """First start of the .exe: put the built-in profiles where they can be edited."""
    built_in = Path(sys._MEIPASS) / "profiles"
    profiles = APP_DIR / "profiles"
    profiles.mkdir(exist_ok=True)
    for src in built_in.glob("*.json"):
        if not (profiles / src.name).exists():
            shutil.copyfile(src, profiles / src.name)
    # There is no console to print to; keep the output for when something goes wrong.
    logs = APP_DIR / "session_logs"
    logs.mkdir(exist_ok=True)
    try:
        sys.stdout = sys.stderr = open(logs / "launcher.log", "w", encoding="utf-8", buffering=1)
    except OSError:
        pass


if FROZEN:
    _prepare_frozen()
