#!/usr/bin/env bash
# One-click start for Linux. The first run on a new PC sets everything up.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY=.venv/bin/python
LOG=session_logs/launcher.log
mkdir -p session_logs

fail() {
    echo "$1" >&2
    command -v zenity >/dev/null && zenity --error --no-markup --width=500 --title="IMU Plotter UI" --text="$1"
    exit 1
}
ready() { "$PY" -c "import PySide6.QtMultimedia, pyqtgraph.opengl, serial, numpy" 2>/dev/null; }

if ! ready; then
    echo "First start: installing (needs internet, takes a few minutes)..."
    command -v notify-send >/dev/null && notify-send "IMU Plotter UI" "First start: installing, this takes a few minutes."
    { { [ -x "$PY" ] || python3 -m venv .venv; } && "$PY" -m pip install -r requirements-qt.txt; } 2>&1 | tee "$LOG"
    ready || fail "Setup failed. Python 3.10 or newer is needed (on Ubuntu/Mint: sudo apt install python3-venv).

$(tail -n 5 "$LOG")"
fi

"$PY" -u main_qt.py 2>&1 | tee "$LOG"
code=${PIPESTATUS[0]}
case $code in 0|130|143) exit 0 ;; esac   # closed normally, by Ctrl+C or by a kill
fail "The app stopped with an error (code $code).

$(tail -n 8 "$LOG")"
