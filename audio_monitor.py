"""Plays a microphone (e.g. the robot's) live through the default speakers."""

import re

from PySide6.QtCore import QObject, Signal
from PySide6.QtMultimedia import QAudioInput, QAudioOutput, QMediaCaptureSession, QMediaDevices


def microphones() -> list[tuple[str, str]]:
    """(id, name) of every attached microphone. The id is stable across replugs."""
    return [(bytes(d.id()).decode(errors="replace"), d.description())
            for d in QMediaDevices.audioInputs()]


def match_microphone(saved: str, mics: list[tuple[str, str]]) -> str:
    """The id in *mics* for a saved id, or "".

    Windows ids are random, so a profile made on Linux can only match by product:
    "Microphone (UM10)" is the mic saved as "alsa_input.usb-..._UM10_...".
    """
    if not saved or any(mic_id == saved for mic_id, _ in mics):
        return saved
    for mic_id, name in mics:
        product = re.search(r"\((?:\d+- )?(.{3,})\)$", name)
        if product and product[1].replace(" ", "_") in saved:
            return mic_id
    return ""


def find_microphone(saved: str):
    """The attached device for this saved id, or None."""
    mic_id = match_microphone(saved, microphones())
    return next((d for d in QMediaDevices.audioInputs()
                 if mic_id and bytes(d.id()).decode(errors="replace") == mic_id), None)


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
