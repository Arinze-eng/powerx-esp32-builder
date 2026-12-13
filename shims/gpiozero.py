"""`gpiozero` shim for the PowerX Raspberry Pi run host.

The Raspberry Pi examples in `frontend/src/data/examples.ts` are written
against gpiozero, not RPi.GPIO::

    from gpiozero import LED

Neither package exists on the Ubuntu Actions runner, so those examples died at
the import and the board's serial monitor stayed empty. This shim implements
the device classes the examples and docs actually use, on top of the
`RPi.GPIO` shim in this folder, so both imports land on one pin model and one
output channel (`POWERX_GPIO_LOG`).

What is modelled
----------------
Pin state, and the digital/PWM writes a program makes. The classes keep
gpiozero's property names and calling shapes (`led.on()`, `led.value`,
`button.is_pressed`, `sensor.wait_for_motion()`), so an unmodified example
runs.

What is NOT modelled
--------------------
gpiozero's real distance/angle *conversions* and its background event threads.
`DistanceSensor.values` are raw analogue levels, `MotionSensor.motion_detected`
reads the pin, and `wait_for_*` poll that pin instead of waiting on an edge —
there is no live input in a one-shot host run, so a real edge wait would hang
to the 120 s limit. `blink()` and `pulse()` honour their ``n`` count instead of
running forever.

Like the RPi shim this is appended to PYTHONPATH after the project source, so a
project that vendors real gpiozero keeps using it.
"""

from __future__ import annotations

import time

import RPi.GPIO as GPIO

__version__ = "1.6.2-powerx"


class PinFactoryFallback(Exception):
    pass


class Device:
    """Base: hold the pin, keep the mode consistent, and close cleanly."""

    def __init__(self, pin=None, active_high=True, pin_factory=None):
        self._pin = None if pin is None else _resolve(pin)
        self._active_high = bool(active_high)
        self._closed = False
        if self._pin is not None and GPIO.getmode() is None:
            # gpiozero is BCM-only in practice; the shim must not surprise a
            # program that later calls setmode(BOARD) itself.
            GPIO.setmode(GPIO.BCM)

    @property
    def pin(self):
        return self._pin

    @property
    def value(self):
        raise NotImplementedError

    def close(self) -> None:
        self._closed = True


class DigitalOutputDevice(Device):
    def __init__(self, pin=None, active_high=True, initial_value=None, pin_factory=None):
        super().__init__(pin, active_high, pin_factory)
        self._state = bool(initial_value) if initial_value is not None else not active_high
        if self._pin is not None:
            GPIO.setup(self._pin, GPIO.OUT, initial=GPIO.HIGH if self._state else GPIO.LOW)

    @property
    def value(self):
        return 1 if self._drives_high else 0

    @value.setter
    def value(self, new_value):
        self._write(bool(new_value))

    @property
    def _drives_high(self) -> bool:
        # `value` is the logical output; the pin level flips for an
        # active-low device.
        return self._state == self._active_high

    def _write(self, active: bool) -> None:
        self._state = bool(active)
        if self._pin is None:
            return
        GPIO.output(self._pin, GPIO.HIGH if self._drives_high else GPIO.LOW)

    def on(self) -> None:
        self._write(True)

    def off(self) -> None:
        self._write(False)

    def toggle(self) -> None:
        self._write(not self._state)

    def blink(self, on_time=1, off_time=1, n=None, background=True, prefix=None):
        """Honour ``n`` cycles and return; ``background`` is not threaded.

        Real gpiozero leaves a daemon thread blinking forever, which under a
        one-shot host run means the process never exits and the 120 s limit
        fires. Running the requested cycles inline keeps a blink example
        finishing with a clean exit code.
        """
        cycles = n if n is not None else 1
        for _ in range(cycles):
            self._write(True)
            time.sleep(on_time)
            self._write(False)
            time.sleep(off_time)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class LED(DigitalOutputDevice):
    def __init__(self, pin=None, active_high=True, initial_value=False, pin_factory=None):
        super().__init__(pin, active_high, initial_value, pin_factory)

    @property
    def is_lit(self) -> bool:
        return self._state


class PWMOutputDevice(Device):
    def __init__(self, pin=None, active_high=True, initial_value=0, frequency=100, pin_factory=None):
        super().__init__(pin, active_high, pin_factory)
        self._frequency = float(frequency)
        self._duty = float(initial_value)
        self._pwm = None
        if self._pin is not None:
            self._pwm = GPIO.PWM(self._pin, self._frequency)
            self._pwm.start(self._duty * 100)

    @property
    def value(self):
        return self._duty

    @value.setter
    def value(self, new_value):
        self._duty = min(1.0, max(0.0, float(new_value)))
        if self._pwm is not None:
            self._pwm.ChangeDutyCycle(self._duty * 100)

    @property
    def frequency(self):
        return self._frequency

    @frequency.setter
    def frequency(self, new_frequency):
        self._frequency = float(new_frequency)
        if self._pwm is not None:
            self._pwm.ChangeFrequency(self._frequency)

    def on(self) -> None:
        self.value = 1

    def off(self) -> None:
        self.value = 0

    def close(self) -> None:
        if self._pwm is not None:
            self._pwm.stop()
            self._pwm = None
        super().close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class PWMLED(PWMOutputDevice):
    def __init__(self, pin=None, active_high=True, initial_value=0, frequency=100, pin_factory=None):
        super().__init__(pin, active_high, initial_value, frequency, pin_factory)

    @property
    def is_lit(self) -> bool:
        return self._duty > 0

    def pulse(self, fade_in_time=1, fade_out_time=1, n=None, background=True):
        steps = 10
        cycles = n if n is not None else 1
        for _ in range(cycles):
            for i in range(steps + 1):
                self.value = i / steps
                time.sleep(fade_in_time / steps)
            for i in range(steps, -1, -1):
                self.value = i / steps
                time.sleep(fade_out_time / steps)


class RGBLED(Device):
    """Three pins. `color` is the (r, g, b) tuple in 0..1.

    `pwm=False` is what the shipped RGB example asks for
    (`RGBLED(red=17, green=27, blue=22, pwm=False)`): three plain digital
    channels, where a value above zero drives the pin high. Keyword pin names
    are part of that call, so they are the declared parameters here.
    """

    def __init__(self, red=None, green=None, blue=None, active_high=True,
                 initial_value=(0, 0, 0), pwm=True, pin_factory=None):
        super().__init__(None, active_high, pin_factory)
        self._pwm = bool(pwm)
        self._channels = []
        for pin in (red, green, blue):
            if self._pwm:
                self._channels.append(PWMOutputDevice(pin, active_high, 0, 100, pin_factory))
            else:
                self._channels.append(DigitalOutputDevice(pin, active_high, False, pin_factory))
        try:
            self.value = tuple(initial_value)
        except (TypeError, ValueError):
            pass

    @property
    def value(self):
        out = []
        for channel in self._channels:
            raw = channel.value
            out.append(raw if self._pwm else (1.0 if raw else 0.0))
        return tuple(out)

    @value.setter
    def value(self, new_value):
        for channel, level in zip(self._channels, new_value):
            if self._pwm:
                channel.value = level
            else:
                # A digital channel has no brightness; gpiozero accepts only
                # 0 and 1 here, so anything above threshold counts as on.
                channel.value = bool(level)

    @property
    def color(self):
        return self.value

    @color.setter
    def color(self, new_color):
        self.value = new_color

    @property
    def red(self):
        return self._channels[0].value

    @red.setter
    def red(self, new_red):
        self._channels[0].value = new_red

    @property
    def green(self):
        return self._channels[1].value

    @green.setter
    def green(self, new_green):
        self._channels[1].value = new_green

    @property
    def blue(self):
        return self._channels[2].value

    @blue.setter
    def blue(self, new_blue):
        self._channels[2].value = new_blue

    def on(self) -> None:
        self.value = (1, 1, 1)

    def off(self) -> None:
        self.value = (0, 0, 0)

    def close(self) -> None:
        for channel in self._channels:
            channel.close()
        super().close()


class Buzzer(DigitalOutputDevice):
    def __init__(self, pin=None, active_high=True, initial_value=False, pin_factory=None):
        super().__init__(pin, active_high, initial_value, pin_factory)

    def beep(self, on_time=1, off_time=1, n=None, background=True):
        self.blink(on_time, off_time, n, background)


class Servo(Device):
    def __init__(self, pin=None, initial_value=0.5, pin_factory=None):
        super().__init__(pin, True, pin_factory)
        self._value = float(initial_value)
        self._pwm = None
        if self._pin is not None:
            self._pwm = GPIO.PWM(self._pin, 50)
            self._write(self._value)

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, new_value):
        self._write(float(new_value))

    def _write(self, value: float) -> None:
        self._value = min(1.0, max(0.0, value))
        # 0.5 ms .. 2.5 ms of a 20 ms frame is the 180-degree sweep.
        if self._pwm is not None:
            self._pwm.start((1.0 + self._value * 2.0) / 20.0 * 100)

    @property
    def angle(self):
        return self._value * 180

    @angle.setter
    def angle(self, new_angle):
        self._write(float(new_angle) / 180.0)


class DigitalInputDevice(Device):
    """gpiozero's own default rule, which decides the idle reading:

    ``active_high=None`` means ``not pull_up``. With the default pull-up the
    line rests HIGH, so a device is "active" when the pin is pulled LOW. An
    unconnected input must therefore read inactive — a shim that reported
    active here would show a PIR triggering motion on every single run.
    """

    def __init__(self, pin=None, pull_up=True, active_high=None, initial_value=None, pin_factory=None):
        if active_high is None:
            active_high = not pull_up
        super().__init__(pin, active_high, pin_factory)
        self._pull_up = bool(pull_up)
        if self._pin is not None:
            GPIO.setup(
                self._pin,
                GPIO.IN,
                pull_up_down=GPIO.PUD_UP if self._pull_up else GPIO.PUD_DOWN,
            )

    @property
    def state(self) -> int:
        if self._pin is None:
            return 0
        return GPIO.input(self._pin)

    @property
    def value(self):
        # An active-low input (the common button wiring) is asserted when the
        # pin reads low.
        level = self.state
        return (1 - level) if not self._active_high else level

    @property
    def is_active(self) -> bool:
        return bool(self.value)

    def wait_for_active(self, timeout=None):
        return self._wait(True, timeout)

    def wait_for_inactive(self, timeout=None):
        return self._wait(False, timeout)

    def _wait(self, want: bool, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.is_active == want:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if deadline is None:
                # No live input exists in a host run: an unbounded wait would
                # only reach the 120 s limit. Give the program one poll and a
                # chance to finish instead of hanging it.
                time.sleep(0.05)
                return False
            time.sleep(0.05)


class Button(DigitalInputDevice):
    def __init__(self, pin=None, pull_up=True, active_high=None, bouncetime=None,
                 hold_time=None, bounce=None, pin_factory=None):
        # The base class already applies gpiozero's rule: with the default
        # pull-up a button wired pin->GND is active on a LOW, so an unpressed
        # button reads False.
        super().__init__(pin, pull_up, active_high, None, pin_factory)
        self.when_pressed = None
        self.when_released = None

    @property
    def is_pressed(self) -> bool:
        return self.is_active

    @property
    def is_held(self) -> bool:
        return self.is_active

    def wait_for_press(self, timeout=None):
        return self.wait_for_active(timeout)

    def wait_for_release(self, timeout=None):
        return self.wait_for_inactive(timeout)


class MotionSensor(DigitalInputDevice):
    """PIR on a pin. Inherits gpiozero's `active_high = not pull_up` rule, so an
    unconnected sensor reports no motion instead of triggering every run."""

    def __init__(self, pin=None, pull_up=True, active_high=None, queue_len=1,
                 threshold=0.5, sample_rate=10, pin_factory=None):
        super().__init__(pin, pull_up=pull_up, active_high=active_high,
                         initial_value=None, pin_factory=pin_factory)
        self.when_motion = None
        self.no_motion = None

    @property
    def motion_detected(self) -> bool:
        return self.is_active

    @property
    def values(self):
        return [self.state]

    def wait_for_motion(self, timeout=None):
        return self.wait_for_active(timeout)

    def wait_for_no_motion(self, timeout=None):
        return self.wait_for_inactive(timeout)


class InputDevice(DigitalInputDevice):
    pass


class OutputDevice(DigitalOutputDevice):
    pass


class DistanceSensor(Device):
    """Echo/trigger pair. Reports the pin state; no ultrasonic timing."""

    def __init__(self, echo=None, trigger=None, max_distance=400, queue_len=10,
                 pin_factory=None):
        super().__init__(echo, True, pin_factory)
        self._echo = None if echo is None else _resolve(echo)
        self._trigger = None if trigger is None else _resolve(trigger)
        self._max_distance = float(max_distance)
        if self._echo is not None:
            GPIO.setup(self._echo, GPIO.IN)
        if self._trigger is not None:
            GPIO.setup(self._trigger, GPIO.OUT, initial=GPIO.LOW)

    @property
    def value(self):
        return 0.0

    @property
    def distance(self):
        return 0.0

    @property
    def values(self):
        return [0.0, 0.0]


class AnalogInputDevice(Device):
    def __init__(self, pin=None, pin_factory=None):
        super().__init__(pin, True, pin_factory)

    @property
    def value(self):
        return 0.0

    @property
    def values(self):
        return [0.0]


class GPIOPin:
    """The small pin handle some examples pass in place of an int."""

    def __init__(self, number: int):
        self.number = int(number)


def _resolve(pin):
    """Accept an int, a `GPIO17` string or an object carrying `.number`."""
    if pin is None:
        return None
    if isinstance(pin, GPIOPin):
        return pin.number
    number = getattr(pin, "number", None)
    if isinstance(number, int):
        return number
    if isinstance(pin, str) and pin.upper().startswith("GPIO"):
        return int(pin[4:])
    return int(pin)


class Board:
    """`gpiozero.Board` namespace holder; unused by the examples today."""


class DeviceClosed(Exception):
    pass


class GPIOZeroError(Exception):
    pass


class PWMDevice(PWMOutputDevice):
    pass


__all__ = [
    "AnalogInputDevice",
    "Board",
    "Button",
    "Buzzer",
    "Device",
    "DeviceClosed",
    "DigitalInputDevice",
    "DigitalOutputDevice",
    "DistanceSensor",
    "GPIOPin",
    "GPIOZeroError",
    "InputDevice",
    "LED",
    "MotionSensor",
    "OutputDevice",
    "PWMDevice",
    "PWMLED",
    "PWMOutputDevice",
    "PinFactoryFallback",
    "RGBLED",
    "Servo",
]
