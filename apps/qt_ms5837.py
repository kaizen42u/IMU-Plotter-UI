"""MS5837 depth sensor window."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGroupBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from config_store import pool
from qt_gpio_combobox import QtGPIOCombobox

_NO_DEPTH, _NO_TEMP = "— m", "— °C"


class MS5837Window(QWidget):
    def __init__(self, serial_terminal, parser=None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("MS5837 Depth Sensor")
        self.setWindowFlag(Qt.WindowType.Window)
        self._st     = serial_terminal
        self._parser = parser
        self._initialized = False
        self._cfg = pool.section("ms5837", defaults={"scl_gpio": "GPIO41", "sda_gpio": "GPIO40"})

        self._build_ui()

        serial_terminal.register_event_callback("0x50", self._on_depth)
        serial_terminal.register_event_callback("0x51", self._on_temperature)
        serial_terminal.register_connection_state_callback(self._on_connection_changed)
        self._on_connection_changed()

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # ── Top bar ───────────────────────────────────────────────────
        bar = QHBoxLayout()
        self._sda_combo = self._pin_combo(bar, "SDA:", self._cfg.sda_gpio)
        self._scl_combo = self._pin_combo(bar, "SCL:", self._cfg.scl_gpio)
        bar.addSpacing(8)
        self._init_btn = QPushButton("Init")
        self._init_btn.clicked.connect(self._do_init)
        bar.addWidget(self._init_btn)
        self._deinit_btn = QPushButton("Deinit")
        self._deinit_btn.clicked.connect(self._do_deinit)
        bar.addWidget(self._deinit_btn)
        bar.addStretch()
        root.addLayout(bar)

        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet("color: #888; font-size: 11px;")
        root.addWidget(self._status_lbl)

        # ── Readings ──────────────────────────────────────────────────
        box = QGroupBox("Sensor Readings")
        readings = QVBoxLayout(box)
        self._depth_display = self._reading(readings, "Depth:", _NO_DEPTH, "#1E90FF")
        self._temp_display  = self._reading(readings, "Water:", _NO_TEMP, "#FF8C42")
        root.addWidget(box)
        self.adjustSize()

    @staticmethod
    def _pin_combo(bar: QHBoxLayout, caption: str, gpio: str) -> QtGPIOCombobox:
        bar.addWidget(QLabel(caption))
        combo = QtGPIOCombobox()
        combo.set_gpio(gpio)
        combo.setFixedWidth(100)
        bar.addWidget(combo)
        return combo

    @staticmethod
    def _reading(layout: QVBoxLayout, caption: str, text: str, color: str) -> QLabel:
        row = QHBoxLayout()
        cap = QLabel(caption)
        cap.setFixedWidth(60)
        row.addWidget(cap)
        lbl = QLabel(text)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setMinimumWidth(220)
        lbl.setStyleSheet(
            f"font-size: 28px; font-weight: bold; color: {color};"
            "background: #f0f0f0; border: 2px inset gray; padding: 4px;"
        )
        row.addWidget(lbl)
        layout.addLayout(row)
        return lbl

    # ------------------------------------------------------------------
    def _send(self, cmd: str, callback=None) -> None:
        if self._parser is not None:
            self._parser.send(cmd, callback)
        elif self._st.serial.is_connected():
            self._st.send_command(cmd + "\n")

    def _do_init(self) -> None:
        scl, sda = self._scl_combo.currentText(), self._sda_combo.currentText()

        def on_resp(lines, status):
            self._show_result(lines, status)
            if status == "OK":
                self._initialized = True
                self._cfg.scl_gpio, self._cfg.sda_gpio = scl, sda
                pool.save()
                self._update_state()
        self._send(f"ms5837 init {scl} {sda}", on_resp)

    def _do_deinit(self) -> None:
        def on_resp(lines, status):
            self._show_result(lines, status)
            if status == "OK":
                self._initialized = False
                self._clear()
                self._update_state()
        self._send("ms5837 deinit", on_resp)

    def _show_result(self, lines, status: str) -> None:
        # The firmware's log lines come first; its own answer starts with the name.
        self._status_lbl.setText(next((l.strip() for l in lines if l.strip().startswith(("MS5837", "Failed"))), status))

    # ------------------------------------------------------------------
    def _on_depth(self, _timestamp: str, data: str) -> None:
        self._show(self._depth_display, data, "{:.2f} m")

    def _on_temperature(self, _timestamp: str, data: str) -> None:
        self._show(self._temp_display, data, "{:.1f} °C")

    @staticmethod
    def _show(label: QLabel, data: str, fmt: str) -> None:
        try:
            label.setText(fmt.format(float(data)))
        except ValueError:
            pass   # a garbled line

    def _clear(self) -> None:
        self._depth_display.setText(_NO_DEPTH)
        self._temp_display.setText(_NO_TEMP)

    # ------------------------------------------------------------------
    def _update_state(self) -> None:
        connected = self._st.serial.is_connected()
        self._sda_combo.setEnabled(not self._initialized)
        self._scl_combo.setEnabled(not self._initialized)
        self._init_btn.setEnabled(connected and not self._initialized)
        self._deinit_btn.setEnabled(connected and self._initialized)

    def _on_connection_changed(self) -> None:
        if not self._st.serial.is_connected():
            self._initialized = False
            self._clear()
        self._update_state()

    def reload_from_config(self) -> None:
        """Sync the widgets from the pool after a profile switch."""
        self._sda_combo.set_gpio(self._cfg.sda_gpio)
        self._scl_combo.set_gpio(self._cfg.scl_gpio)
