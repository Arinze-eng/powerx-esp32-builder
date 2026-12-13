"""`RPi.GPIO` shim for the PowerX Raspberry Pi run host.

The builder runs a Pi program with plain ``python3`` on an Ubuntu GitHub
Actions runner. That host is not a Raspberry Pi, so ``import RPi.GPIO`` —
the first line of most Pi programs — died with:

    ModuleNotFoundError: No module named 'RPi'

and the board showed a traceback instead of a run. This shim answers the
API the examples and the docs use, and records every pin write so the
browser can drive the canvas.

Output channel
--------------
Pin writes do NOT go to stdout: stdout is the user's serial monitor, and
mixing protocol lines into ``print()`` output would corrupt it. They go to
the file named by ``POWERX_GPIO_LOG``, one per line::

    GPIO <bcm_pin> <0|1>
    GPIO_SETUP <bcm_pin> <in|out>
    PWM_START <bcm_pin> <hz> <duty_pct>
    PWM_CHANGE <bcm_pin> <hz> <duty_pct>
    PWM_STOP <bcm_pin>

Same grammar the QEMU guest's injected shim speaks over ttyAMA1, so the
browser parses one format for both engines.

``RPi.GPIO`` is not installed on the runner, so nothing here shadows a real
library. The shim is appended to PYTHONPATH *after* the project source, so a
project carrying its own ``RPi`` package still wins.
"""

from __future__ import annotations

import os
import threading
import time

# ── Constants (RPi.GPIO 0.7.x) ────────────────────────────────────────────
BCM = "BCM"
BOARD = "BOARD"
OUT = "OUT"
IN = "IN"
HIGH = 1
LOW = 0
PUD_UP = 22
PUD_DOWN = 21
PUD_OFF = 20
RISING = 31
FALLING = 32
BOTH = 33

VERSION = "0.7.1a-powerx"
RPI_INFO = {
    "P1_REVISION": 3,
    "RAM": "1024M",
    "MANUFACTURER": "Sony",
    "PROCESSOR": "BCM2837",
    "TYPE": "Pi 3 Model B",
    "REVISION": "a02082",
}
RPI_REVISION = 3

# The 40-pin header, physical position -> BCM, for `setmode(BOARD)`.
_PHYSICAL_TO_BCM = {
    3: 2, 5: 3, 7: 4, 8: 14, 10: 15, 11: 17, 12: 18, 13: 27, 15: 22, 16: 23,
    18: 24, 19: 10, 21: 9, 22: 25, 23: 11, 24: 8, 26: 7, 29: 5, 31: 6, 32: 12,
    33: 13, 35: 19, 36: 16, 37: 26, 38: 20, 40: 21,
}

_lock = threading.Lock()
_mode: str | None = None
_direction: dict[int, str] = {}
_levels: dict[int, int] = {}
_pulls: dict[int, int] = {}
_warnings = True

# The log lives at import time in a module global so a program that closes and
# reopens stdout, or runs in a thread, still lands its writes in one file.
_LOG_PATH = os.environ.get("POWERX_GPIO_LOG", "")
_log_lock = threading.Lock()
_clock_start = time.monotonic()


def _emit(line: str) -> None:
    """Append one protocol line, flushed. Silent when no log is configured.

    Every failure here is swallowed on purpose: a program run with
    ``POWERX_GPIO_LOG`` pointing somewhere unwritable must still execute and
    print its own output, exactly as it would on a Pi with no browser
    attached. Losing the pin picture is acceptable; losing the run is not.
    """
    if not _LOG_PATH:
        return
    stamp = time.monotonic() - _clock_start
    try:
        with _log_lock:
            with open(_LOG_PATH, "a", encoding="utf-8") as handle:
                handle.write(f"{stamp:.4f} {line}\n")
                handle.flush()
    except OSError:
        pass


def _to_bcm(pin) -> int:
    """Resolve a pin argument to its BCM number.

    Accepts an int under either mode and the ``boardPin``/string forms a
    program may carry. An unknown BOARD index passes through unchanged, which
    matches how the real library behaves for headers it does not know.
    """
    if isinstance(pin, str):
        text = pin.strip().upper().replace("GPIO", "")
        try:
            pin = int(text)
        except ValueError:
            return -1
    try:
        pin = int(pin)
    except (TypeError, ValueError):
        return -1
    with _lock:
        mode = _mode
    if mode == BOARD and pin in _PHYSICAL_TO_BCM:
        return _PHYSICAL_TO_BCM[pin]
    return pin


# ── Mode ──────────────────────────────────────────────────────────────────
def setmode(mode) -> None:
    global _mode
    if mode not in (BCM, BOARD, None):
        raise ValueError("An illegal channel parameter was supplied.")
    _mode = mode


def getmode():
    return _mode


def setwarnings(flag: bool) -> None:
    global _warnings
    _warnings = bool(flag)


# ── Setup / read / write ──────────────────────────────────────────────────
def setup(pin, direction, pull_up_down=PUD_OFF, initial=None) -> None:
    bcm = _to_bcm(pin)
    if direction not in (IN, OUT):
        raise ValueError("An illegal direction parameter was supplied.")
    with _lock:
        _direction[bcm] = "out" if direction == OUT else "in"
        if pull_up_down in (PUD_UP, PUD_DOWN):
            _pulls[bcm] = PUD_UP if pull_up_down == PUD_UP else PUD_DOWN
        elif pull_up_down == PUD_OFF:
            _pulls.pop(bcm, None)
        if direction == OUT:
            if initial is not None:
                _levels[bcm] = 1 if initial else 0
            _levels.setdefault(bcm, 0)
        else:
            # A pulled-up input rests HIGH, and a program that never writes the
            # pin must read what a real one would, not 0.
            _levels.setdefault(bcm, 1 if _pulls.get(bcm) == PUD_UP else 0)
    # One line per setup, carrying the pull: `PiBridgeShim` reads the optional
    # third field, and emitting a bare line and a pud line would seed the pin
    # twice (and, for a pull, latch the un-pulled level first).
    pud = {PUD_UP: "pud_up", PUD_DOWN: "pud_down"}.get(pull_up_down, "pud_off")
    _emit(f"GPIO_SETUP {bcm} {'out' if direction == OUT else 'in'} {pud}")
    if direction == OUT and initial is not None:
        _emit(f"GPIO {bcm} {1 if initial else 0}")


def output(pin, value) -> None:
    bcm = _to_bcm(pin)
    level = 1 if value else 0
    with _lock:
        known = bcm in _levels
        previous = _levels.get(bcm)
        _levels[bcm] = level
        _direction.setdefault(bcm, "out")
    if not known:
        _emit(f"GPIO_SETUP {bcm} out")
    if previous != level:
        _emit(f"GPIO {bcm} {level}")


def input(pin) -> int:  # noqa: A001 - the library's own name
    bcm = _to_bcm(pin)
    with _lock:
        if bcm in _levels:
            return _levels[bcm]
        resting = 1 if _pulls.get(bcm) == PUD_UP else 0
    return resting


def gpio_function(pin) -> int:
    bcm = _to_bcm(pin)
    with _lock:
        return OUT if _direction.get(bcm) == "out" else IN


def cleanup(pin=None) -> None:
    global _mode
    with _lock:
        if pin is None:
            _direction.clear()
            _levels.clear()
            _pulls.clear()
            _mode = None
            return
        for bcm in ([pin] if isinstance(pin, int) else list(pin)):
            bcm = _to_bcm(bcm)
            _direction.pop(bcm, None)
            _levels.pop(bcm, None)
            _pulls.pop(bcm, None)


# ── Event detection ───────────────────────────────────────────────────────
_callbacks: dict[int, list] = {}


def add_event_detect(pin, edge, callback=None, bouncetime=None) -> None:
    bcm = _to_bcm(pin)
    with _lock:
        _direction[bcm] = "in"
        _levels.setdefault(bcm, 1 if _pulls.get(bcm) == PUD_UP else 0)
    if callback is not None:
        _callbacks.setdefault(bcm, []).append(callback)


def add_event_callback(pin, callback, bouncetime=None) -> None:
    _callbacks.setdefault(_to_bcm(pin), []).append(callback)


def remove_event_detect(pin) -> None:
    _callbacks.pop(_to_bcm(pin), None)


def event_detected(pin) -> bool:
    return False


def wait_for_edge(pin, edge, bouncetime=None, timeout=None):
    """Block for a real edge.

    No part on the canvas can drive an input in this run mode — there is no
    live socket to the program — so waiting would hang until the 120 s limit
    and the user would read that as a hung board. Returning ``None`` after the
    caller's own timeout (or immediately) lets a script finish; the monitor
    says so rather than pretending a press arrived.
    """
    bcm = _to_bcm(pin)
    if timeout is None or timeout <= 0:
        return None
    deadline = time.monotonic() + timeout / 1000.0
    while time.monotonic() < deadline:
        with _lock:
            if _levels.get(bcm):
                return bcm
        time.sleep(0.05)
    return None


# ── Software PWM ──────────────────────────────────────────────────────────
class PWM:
    """Duty-cycle only: no square wave is generated here.

    ``PiBridgeShim.applyPwm`` maps duty onto LED brightness and servo angle, so
    reporting the duty is what the canvas needs. A program measuring a real
    waveform would not see one; nothing in the Pi lane does.
    """

    def __init__(self, pin, frequency) -> None:
        self._pin = _to_bcm(pin)
        self._freq = float(frequency)
        self._duty = 0.0
        self._running = False
        _emit(f"GPIO_SETUP {self._pin} out")

    def start(self, duty_cycle: float) -> None:
        self._duty = float(duty_cycle)
        self._running = True
        _emit(f"PWM_START {self._pin} {self._freq:g} {self._duty:g}")

    def ChangeDutyCycle(self, duty_cycle: float) -> None:
        self._duty = float(duty_cycle)
        _emit(f"PWM_CHANGE {self._pin} {self._freq:g} {self._duty:g}")

    def ChangeFrequency(self, frequency: float) -> None:
        self._freq = float(frequency)
        if self._running:
            _emit(f"PWM_CHANGE {self._pin} {self._freq:g} {self._duty:g}")

    def stop(self) -> None:
        self._running = False
        _emit(f"PWM_STOP {self._pin}")


# ── Level helpers used by the gpiozero shim ───────────────────────────────
def _current_level(pin) -> int:
    return input(pin)


def _levels_snapshot() -> dict[int, int]:
    with _lock:
        return dict(_levels)
