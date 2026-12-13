"""RPi package for the PowerX Raspberry Pi run host.

The builder executes a Pi program with plain ``python3`` on an Ubuntu runner.
That host is not a Raspberry Pi, so the hardware packages a Pi program imports
(``RPi.GPIO``, ``gpiozero``) do not exist there — and the program died on the
first import line:

    ModuleNotFoundError: No module named 'RPi'

These shims make the two imports succeed and turn every pin write into a line
on stdout, which the browser replays onto the canvas:

    GPIO <bcm_pin> <0|1>
    PWM_START <bcm_pin> <hz> <duty_pct>
    PWM_CHANGE <bcm_pin> <hz> <duty_pct>
    PWM_STOP <bcm_pin>

Same grammar the QEMU guest's RPi.GPIO shim speaks over ttyAMA1, so the
browser has one parser for both engines.

The shims are appended to PYTHONPATH *after* the project source, so a project
that ships its own ``RPi`` or ``gpiozero`` module wins.
"""