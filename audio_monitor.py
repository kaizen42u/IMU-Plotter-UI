"""Plays a microphone (e.g. the robot's) live through the default speakers."""

from PySide6.QtCore import QObject, Signal
from PySide6.QtMultimedia import QAudioInput, QAudioOutput, QMediaCaptureSession, QMediaDevices


def microphones() -> list[tuple[str, str]]:
    """(id, name) of every attached microphone. The id is stable across replugs."""
    return [(bytes(d.id()).decode(errors="replace"), d.description())
            for d in QMediaDevices.audioInputs()]


def find_microphone(mic_id: str):
    """The attached device with this id, or None."""
    return next((d for d in QMediaDevices.audioInputs()
                 if bytes(d.id()).decode(errors="replace") == mic_id), None)


class AudioMonitor(QObject):
    devices_changed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._session: QMediaCaptureSession | None = None
        self._playing = ""
        self._devices = QMediaDevices(self)
        self._devices.audioInputsChanged.connect(self.devices_changed)
        self._devices.audioOutputsChanged.connect(self._on_outputs_changed)

    def play(self, mic_id: str) -> None:
        """Switch to *mic_id*; "" or a mic that isn't attached means silence."""
        device = find_microphone(mic_id)
        wanted = mic_id if device is not None else ""
        if wanted == self._playing:
            return
        self.stop()
        if device is None:
            return
        self._session = QMediaCaptureSession(self)
        self._session.setAudioInput(QAudioInput(device, self._session))
        self._session.setAudioOutput(
            QAudioOutput(QMediaDevices.defaultAudioOutput(), self._session))
        self._playing = wanted

    def stop(self) -> None:
        if self._session is not None:
            self._session.setAudioInput(None)
            self._session.setAudioOutput(None)
            self._session.deleteLater()
            self._session = None
        self._playing = ""

    def _on_outputs_changed(self) -> None:
        """Follow the new default speakers."""
        mic = self._playing
        if mic:
            self.stop()
            self.play(mic)
