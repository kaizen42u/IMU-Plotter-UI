"""Talks to the camera's controls on a thread of its own.

Drivers can take a second to answer. Waiting for them on the main thread would also hold
up the heartbeat, and the robot then stops its motors.
"""

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal
from PySide6.QtMultimedia import QMediaDevices

from camera_controls import open_controls


class _Return(QObject):
    """Brings results back to the main thread."""
    ready = Signal(object, object, object)

    def __init__(self) -> None:
        super().__init__()
        self.ready.connect(self._deliver)

    def _deliver(self, done, result, error) -> None:
        done(result, error)


_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera")
_open: dict = {}             # device id: its controls; only used on the worker thread
_back: _Return | None = None


def run(name: str, job, done=None, fresh: bool = False) -> None:
    """Run *job(controls)* for the camera called *name*, then *done(result, error)* here.

    Jobs run one after another in this order. *fresh*: the camera was just plugged in.
    """
    global _back
    if _back is None:
        _back = _Return()
    device = next((d for d in QMediaDevices.videoInputs() if d.description() == name), None)
    if device is None:
        if done is not None:
            done(None, OSError("camera not connected"))
        return
    _pool.submit(_work, bytes(device.id()).decode(errors="replace"), job, done, fresh, _back)


def _work(device_id: str, job, done, fresh: bool, back: _Return) -> None:
    result = error = None
    try:
        if fresh:
            _forget(device_id)
        if device_id not in _open:
            _open[device_id] = open_controls(device_id)
        result = job(_open[device_id])
    except OSError as e:
        error = e
        _forget(device_id)
    except Exception as e:   # noqa: BLE001 — would otherwise vanish in the thread
        error = e
        print(f"[Camera] {type(e).__name__}: {e}")
    if done is not None:
        try:
            back.ready.emit(done, result, error)
        except RuntimeError:
            pass             # the app is closing


def _forget(device_id: str) -> None:
    controls = _open.pop(device_id, None)
    if controls is not None:
        try:
            controls.close()
        except OSError:
            pass
