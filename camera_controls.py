"""Focus, exposure, colour... of a USB camera, through the system's own camera driver.

Values mean the same on Windows and Linux, so a profile works on both; exposure is in
powers of two of a second (-6 = 1/64 s). Works while the camera is streaming.
"""

import ctypes
import math
import struct
import sys
from dataclasses import dataclass


@dataclass
class Control:
    key: str
    minimum: int
    maximum: int
    step: int
    default: int
    value: int
    has_auto: bool = False
    has_manual: bool = True
    auto: bool = False
    auto_default: bool = False


def open_controls(device_id: str):
    """Controls of the camera with this QCameraDevice id. Raises OSError if it has none."""
    return (_Windows if sys.platform == "win32" else _Linux)(device_id)


# ---------------------------------------------------------------------- Windows
# key: (interface, property number)
_DSHOW = {
    "focus": ("cam", 6), "zoom": ("cam", 3), "pan": ("cam", 0), "tilt": ("cam", 1),
    "exposure": ("cam", 4), "iris": ("cam", 5), "low_light": ("cam", 19),
    "gain": ("amp", 9), "backlight": ("amp", 8), "brightness": ("amp", 0),
    "contrast": ("amp", 1), "gamma": ("amp", 5), "white_balance": ("amp", 7),
    "saturation": ("amp", 3), "hue": ("amp", 2), "sharpness": ("amp", 4),
    "power_line": ("amp", 13),
}
_AUTO, _MANUAL = 1, 2


class _Windows:
    def __init__(self, device_id: str) -> None:
        self._ole = ctypes.OleDLL("ole32")
        self._ole.CoInitialize(None)   # harmless if the thread already did
        self._filter = None
        self._limits: dict = {}      # asking for these can take a second
        self._api: dict[str, ctypes.c_void_p] = {}
        self._find(device_id)
        for name, iid in (("cam", "{C6E13370-30AC-11d0-A18C-00A0C9118956}"),
                          ("amp", "{C6E13360-30AC-11d0-A18C-00A0C9118956}")):
            p = ctypes.c_void_p()
            try:
                self._call(self._filter, 0, self._guid(iid), ctypes.byref(p))
                self._api[name] = p
            except OSError:
                pass

    def _guid(self, text: str):
        raw = (ctypes.c_byte * 16)()
        self._ole.CLSIDFromString(ctypes.c_wchar_p(text), raw)
        return raw

    @staticmethod
    def _call(obj, index: int, *args) -> int:
        """Call method *index* of a COM object; raises OSError on failure."""
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *(
            ctypes.c_long if isinstance(a, int) else ctypes.c_void_p for a in args))
        hr = proto(table[index])(obj, *(
            a if a is None or isinstance(a, int) else ctypes.cast(a, ctypes.c_void_p) for a in args))
        if hr < 0:
            raise OSError(f"camera driver error 0x{hr & 0xFFFFFFFF:08X}")
        return hr

    def _release(self, obj) -> None:
        if obj:
            self._call(obj, 2)

    def _find(self, device_id: str) -> None:
        dev_enum, monikers = ctypes.c_void_p(), ctypes.c_void_p()
        self._ole.CoCreateInstance(self._guid("{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}"), None, 1,
                                   self._guid("{29840822-5B84-11D0-BD3B-00A0C911CE86}"),
                                   ctypes.byref(dev_enum))
        try:
            found = self._call(dev_enum, 3, self._guid("{860BB310-5D01-11d0-BD3B-00A0C911CE86}"),
                               ctypes.byref(monikers), 0)
        finally:
            self._release(dev_enum)
        while found == 0 and monikers and self._filter is None:
            moniker = ctypes.c_void_p()
            if self._call(monikers, 3, 1, ctypes.byref(moniker), None) != 0:
                break
            try:
                if self._same(self._path(moniker), device_id):
                    p = ctypes.c_void_p()
                    self._call(moniker, 8, None, None,
                               self._guid("{56A86895-0AD4-11CE-B03A-0020AF0BA770}"), ctypes.byref(p))
                    self._filter = p
            finally:
                self._release(moniker)
        self._release(monikers)
        if self._filter is None:
            raise OSError("camera not found")

    @staticmethod
    def _same(a: str, b: str) -> bool:
        """Qt and DirectShow list one camera under different categories: "...#{category}"."""
        return bool(a) and a.lower().split("#{")[0] == b.lower().split("#{")[0]

    def _path(self, moniker) -> str:
        bag = ctypes.c_void_p()
        self._call(moniker, 9, None, None, self._guid("{55272A00-42CB-11CE-8135-00AA004BB851}"),
                   ctypes.byref(bag))
        variant = (ctypes.c_uint64 * 3)()
        try:
            self._call(bag, 3, ctypes.c_wchar_p("DevicePath"), variant, None)
            return ctypes.wstring_at(variant[1]) if variant[0] & 0xFFFF == 8 else ""
        except OSError:
            return ""   # a virtual camera
        finally:
            ctypes.OleDLL("oleaut32").VariantClear(variant)
            self._release(bag)

    def read(self) -> dict[str, Control]:
        out = {}
        for key, (api, prop) in _DSHOW.items():
            if api not in self._api:
                continue
            if key not in self._limits:
                limits = [ctypes.c_long() for _ in range(5)]
                try:
                    self._call(self._api[api], 3, prop, *map(ctypes.byref, limits))
                    self._limits[key] = [n.value for n in limits]
                except OSError:
                    self._limits[key] = None     # the camera lacks it
            if self._limits[key] is None:
                continue
            lo, hi, step, default, caps = self._limits[key]
            try:
                value, is_auto = self.get(key)
            except OSError:
                continue
            if hi > lo:
                auto = bool(caps & _AUTO)
                out[key] = Control(key, lo, hi, max(1, step), default, value, auto,
                                   bool(caps & _MANUAL), auto and is_auto, auto)
        return out

    def get(self, key: str) -> tuple[int, bool]:
        """(value, auto) right now."""
        api, prop = _DSHOW[key]
        value, flags = ctypes.c_long(), ctypes.c_long()
        self._call(self._api[api], 5, prop, ctypes.byref(value), ctypes.byref(flags))
        return value.value, bool(flags.value & _AUTO)

    def set(self, key: str, value: int, auto: bool = False) -> None:
        api, prop = _DSHOW[key]
        self._call(self._api[api], 4, prop, int(value), _AUTO if auto else _MANUAL)

    def close(self) -> None:
        for p in self._api.values():
            self._release(p)
        self._api = {}
        self._release(self._filter)
        self._filter = None


# ---------------------------------------------------------------------- Linux
_V4L2 = {
    "focus": 0x009A090A, "zoom": 0x009A090D, "pan": 0x009A0908, "tilt": 0x009A0909,
    "exposure": 0x009A0902, "iris": 0x009A0911, "low_light": 0x009A0903,
    "gain": 0x00980913, "backlight": 0x0098091C, "brightness": 0x00980900,
    "contrast": 0x00980901, "gamma": 0x00980910, "white_balance": 0x0098091A,
    "saturation": 0x00980902, "hue": 0x00980903, "sharpness": 0x0098091B,
    "power_line": 0x00980918,
}
# key: (its on/off switch, value for auto, value for manual)
_V4L2_AUTO = {
    "focus": (0x009A090C, 1, 0), "white_balance": (0x0098090C, 1, 0),
    "exposure": (0x009A0901, 3, 1), "gain": (0x00980912, 1, 0), "hue": (0x00980919, 1, 0),
}
_QUERYCTRL, _G_CTRL, _S_CTRL = 0xC0445624, 0xC008561B, 0xC008561C


def _stops(units: int) -> int:
    """V4L2 exposure (100 µs units) to powers of two of a second."""
    return round(math.log2(max(1, units) / 10000))


class _Linux:
    def __init__(self, device_id: str) -> None:
        self._file = open(device_id, "rb+", buffering=0)

    def _ioctl(self, request: int, data: bytes) -> bytes:
        import fcntl
        return fcntl.ioctl(self._file, request, data)

    def _query(self, cid: int):
        """(minimum, maximum, step, default), or None if the camera lacks it."""
        try:
            raw = self._ioctl(_QUERYCTRL, struct.pack("=I64x", cid))
        except OSError:
            return None
        _, _, _, lo, hi, step, default, flags = struct.unpack("=II32siiiiI8x", raw)
        return None if flags & 1 else (lo, hi, step, default)

    def _get(self, cid: int) -> int:
        return struct.unpack("=Ii", self._ioctl(_G_CTRL, struct.pack("=Ii", cid, 0)))[1]

    def _set(self, cid: int, value: int) -> None:
        self._ioctl(_S_CTRL, struct.pack("=Ii", cid, value))

    def read(self) -> dict[str, Control]:
        out = {}
        for key, cid in _V4L2.items():
            limits = self._query(cid)
            if limits is None or limits[1] <= limits[0]:
                continue
            try:
                value = self._get(cid)
                c = Control(key, *limits, value)
                if key == "exposure":
                    c = Control(key, _stops(limits[0]), _stops(limits[1]), 1, _stops(limits[3]),
                                _stops(value))
                switch = _V4L2_AUTO.get(key)
                q = self._query(switch[0]) if switch else None
                if q is not None:
                    c.has_auto, c.auto = True, self._get(switch[0]) != switch[2]
                    c.auto_default = q[3] != switch[2]
            except OSError:
                continue
            c.step = max(1, c.step)
            out[key] = c
        return out

    def get(self, key: str) -> tuple[int, bool]:
        """(value, auto) right now."""
        value, switch = self._get(_V4L2[key]), _V4L2_AUTO.get(key)
        return (_stops(value) if key == "exposure" else value,
                switch is not None and self._get(switch[0]) != switch[2])

    def set(self, key: str, value: int, auto: bool = False) -> None:
        switch = _V4L2_AUTO.get(key)
        if switch is not None and self._query(switch[0]) is not None:
            self._set(switch[0], switch[1] if auto else switch[2])
        if not auto:
            cid = _V4L2[key]
            if key == "exposure":
                lo, hi = self._query(cid)[:2]
                value = min(hi, max(lo, round(2.0 ** value * 10000)))
            self._set(cid, int(value))

    def close(self) -> None:
        self._file.close()
