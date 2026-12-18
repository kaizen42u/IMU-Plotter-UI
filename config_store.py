"""Shared config pool.

Each subsystem registers a named section and reads/writes via plain attribute
access.  One pool.save() persists everything.

Usage
-----
    from config_store import pool

    cfg = pool.section("light", defaults={"gpio": "GPIO14", "frequency": "44100Hz"})

    gpio = cfg.gpio          # read
    cfg.gpio = "GPIO21"      # write

    pool.save()              # flush to disk (one call, anywhere)
    pool.load(path)          # switch profile → all sections rebind automatically
"""

import json
import os
import shutil
from math import isfinite
from pathlib import Path
from typing import Any

from app_paths import APP_DIR


# ---------------------------------------------------------------------------

_sections_read: set[str] = set()   # since run_with_fallback() started


def _fits(value: Any, default: Any) -> bool:
    """Whether a value from a (hand edited or damaged) profile can stand in for *default*."""
    if default is None:
        return True
    if isinstance(default, (dict, list)):
        return isinstance(value, type(default))
    if isinstance(default, bool):
        return isinstance(value, (bool, int))
    if isinstance(default, (int, float)):
        try:
            return isfinite(float(value))   # numbers are sometimes stored as text
        except (TypeError, ValueError, OverflowError):
            return False
    return isinstance(value, (str, int, float))


class ConfigSection:
    """Attribute-style proxy for a flat dict inside the pool.

    All reads fall through to `defaults` when the key is absent from the
    profile.  All writes go directly into the shared dict so pool.save()
    picks them up.
    """

    __slots__ = ('_data', '_defaults', '_name')

    def __init__(self, data: dict, defaults: dict, name: str = "") -> None:
        object.__setattr__(self, '_name', name)
        object.__setattr__(self, '_data', data)
        object.__setattr__(self, '_defaults', defaults)

    def __getattr__(self, key: str) -> Any:
        _sections_read.add(object.__getattribute__(self, '_name'))
        data = object.__getattribute__(self, '_data')
        default = object.__getattribute__(self, '_defaults').get(key)
        if key in data and _fits(data[key], default):
            return bool(data[key]) if isinstance(default, bool) else data[key]
        return default

    def __setattr__(self, key: str, value: Any) -> None:
        object.__getattribute__(self, '_data')[key] = value

    # ------------------------------------------------------------------ internal

    def _rebind(self, new_data: dict) -> None:
        object.__setattr__(self, '_data', new_data)


# ---------------------------------------------------------------------------

class ConfigPool:
    """Central config store.  Call .section(key) to get a per-app namespace."""

    def __init__(self) -> None:
        self._path: Path | None = None
        self._raw: dict = {}
        self._sections: dict[str, ConfigSection] = {}

    # ------------------------------------------------------------------ public

    def load(self, path: Path) -> None:
        """Load a profile file and rebind all existing sections to new data."""
        self._path = path
        try:
            self._raw = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(self._raw, dict):
                raise ValueError("not a profile")
        except (OSError, ValueError) as exc:
            print(f"[Config] cannot read {path}: {exc}")
            self._raw = {}
            self._keep_copy()
        self._rebind_all()
        print(f"[Config] loaded {path}")

    def section(self, key: str, defaults: dict | None = None) -> ConfigSection:
        """Get (or create) the named config section.

        `defaults` are used as fallback values when a key is missing from the
        profile.  Passing `defaults` on a subsequent call updates them.
        """
        if not isinstance(self._raw.get(key), dict):
            self._raw[key] = {}
        if key not in self._sections:
            self._sections[key] = ConfigSection(self._raw[key], defaults or {}, key)
        elif defaults is not None:
            object.__setattr__(self._sections[key], '_defaults', defaults)
        return self._sections[key]

    def save(self) -> None:
        """Write all sections to the active profile file."""
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Written aside first: losing power mid-write must not lose the profile.
            tmp = self._path.with_name(self._path.name + '.tmp')
            tmp.write_text(json.dumps(self._raw, indent=2) + '\n')
            os.replace(tmp, self._path)
            print(f"[Config] saved {self._path}")
        except IOError as exc:
            print(f"[Config] save error: {exc}")

    def run_with_fallback(self, action, report=print):
        """Run *action*; if it fails, retry with the settings it read set to defaults.

        Damaged settings must not keep a window from opening.
        """
        _sections_read.clear()
        try:
            return action()
        except Exception as exc:
            used = sorted(k for k in _sections_read if self._raw.get(k))
            if not used:
                raise
            report(f"damaged settings ({', '.join(used)}): using defaults")
            print(f"[Config] {', '.join(used)}: {type(exc).__name__}: {exc}")
            self._keep_copy()
            for key in used:
                self._raw[key].clear()
            return action()

    def _keep_copy(self) -> None:
        """The next save replaces the profile."""
        try:
            shutil.copy2(self._path, self._path.with_name(self._path.name + ".bad"))
        except (OSError, AttributeError):
            pass

    @property
    def active_path(self) -> Path | None:
        return self._path

    # ------------------------------------------------------------------ private

    def _rebind_all(self) -> None:
        for key, sec in self._sections.items():
            if not isinstance(self._raw.get(key), dict):
                self._raw[key] = {}
            sec._rebind(self._raw[key])


# ---------------------------------------------------------------------------
# Module-level singleton + helpers
# ---------------------------------------------------------------------------

def _resolve_startup_path() -> Path:
    base = APP_DIR
    global_json = base / 'global.json'
    if global_json.exists():
        try:
            data = json.loads(global_json.read_text())
            raw = data.get('active_config_path')
            if raw:
                p = Path(raw)
                if not p.is_absolute():
                    p = (base / p).resolve()
                if p.exists():
                    return p
        except Exception:
            pass
    for candidate in ('profiles/robot_present.json', 'profiles/config2.json', 'profiles/config.json', 'profiles/default.json'):
        p = base / candidate
        if p.exists():
            return p
    return base / 'profiles' / 'config.json'


def _read_global() -> dict:
    try:
        data = json.loads((APP_DIR / 'global.json').read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _update_global(key: str, value) -> None:
    """Set one key in global.json, keeping the others."""
    data = _read_global()
    data[key] = value
    try:
        (APP_DIR / 'global.json').write_text(json.dumps(data, indent=2))
    except IOError as exc:
        print(f"[Config] could not update global.json: {exc}")


def _persist_active(path: Path) -> None:
    """Update global.json so the next launch reopens the same profile."""
    _update_global('active_config_path', str(path))


def auto_configure_enabled() -> bool:
    """App-wide (not per profile): the profile isn't known until after it has run."""
    return bool(_read_global().get('auto_configure', True))


def set_auto_configure_enabled(enabled: bool) -> None:
    _update_global('auto_configure', enabled)


def switch_profile(path: Path) -> None:
    """Load a new profile and persist the choice for next launch."""
    pool.load(path)
    _persist_active(path)


pool = ConfigPool()
pool.load(_resolve_startup_path())
