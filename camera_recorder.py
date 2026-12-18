"""Records a capture session (camera + optional microphone) to ./recordings."""

import shutil
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QUrl
from PySide6.QtMultimedia import QMediaFormat, QMediaRecorder

RECORDINGS_DIR = Path(__file__).resolve().parent / "recordings"
_VIDEO_BIT_RATE = 8_000_000          # about 60 MB a minute
_MIN_FREE_BYTES = 2_000_000_000


class CameraRecorder(QObject):
    def __init__(self, session, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.error = ""
        self._rec = QMediaRecorder(self)
        # Matroska stays playable if the app or PC dies mid-recording; MP4 doesn't.
        fmt = QMediaFormat(QMediaFormat.FileFormat.Matroska)
        fmt.setVideoCodec(QMediaFormat.VideoCodec.MPEG4)
        fmt.setAudioCodec(QMediaFormat.AudioCodec.AAC)
        self._rec.setMediaFormat(fmt)
        self._rec.setEncodingMode(QMediaRecorder.EncodingMode.AverageBitRateEncoding)
        self._rec.setVideoBitRate(_VIDEO_BIT_RATE)
        self._rec.setAudioBitRate(128_000)   # AAC refuses to open without one in this mode
        self._rec.errorOccurred.connect(self._on_error)
        session.setRecorder(self._rec)

    def start(self) -> None:
        if self.active:
            return
        self.error = ""
        try:
            RECORDINGS_DIR.mkdir(exist_ok=True)
        except OSError as e:
            self.error = str(e)
            return
        if not self._space_left():
            return
        name = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + ".mkv"
        self._rec.setOutputLocation(QUrl.fromLocalFile(str(RECORDINGS_DIR / name)))
        self._rec.record()

    def stop(self) -> None:
        self._rec.stop()

    @property
    def active(self) -> bool:
        return self._rec.recorderState() == QMediaRecorder.RecorderState.RecordingState

    def status(self) -> str:
        """Text for the corner label; call about once a second."""
        if self.active and self._space_left():
            s = self._rec.duration() // 1000
            return f"● REC {s // 60:02d}:{s % 60:02d}"
        if self.active:
            self.stop()
        return f"NOT RECORDING: {self.error}" if self.error else ""

    def _space_left(self) -> bool:
        if shutil.disk_usage(RECORDINGS_DIR).free >= _MIN_FREE_BYTES:
            return True
        self.error = "disk almost full"
        return False

    def _on_error(self, _error, text: str) -> None:
        self.error = text
