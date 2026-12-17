# powerx-esp32-builder

Private GitHub Actions toolchain used by PowerX for reproducible browser compile checks. PowerX dispatches workflows with the GitHub Actions REST API; the browser never receives the repository token.

## Workflows

- `esp32-browser-compile.yml` compiles supported ESP32 Arduino and ESP-IDF requests.
- `raspberry-pi-browser-compile.yml` is the Raspberry Pi compile-and-test workflow. It validates Linux Python projects and runs included `test_*.py` / `*_test.py` tests, validates Pico MicroPython syntax, and compiles Pico Arduino firmware with Arduino CLI.

The Raspberry Pi workflow accepts these board kinds:

- Linux: `raspberry-pi-zero`, `raspberry-pi-1`, `raspberry-pi-2`, `raspberry-pi-3`, `raspberry-pi-4`, and `raspberry-pi-5`. Their target is `raspberry-pi:linux:<board-kind>` and their language is `python`.
- Microcontrollers: `raspberry-pi-pico` and `pi-pico-w`. Their targets are `rp2040:rp2040:rpipico`, `arduino:mbed_rp2040:pico`, or `rp2040:rp2040:rpipicow`; languages are `arduino` or `micropython`.

## ESP32 compile-only canvas trace

After a successful ESP32 build, `esp32-browser-compile.yml` assembles the
flashable image and extracts a bounded source trace with
`scripts/esp32_source_trace.py`. It does **not** boot the firmware, install a
QEMU runtime, or run server-side QEMU. PowerX replays the trace in the browser,
using the same PinManager and I2C component listeners used by the live engine.
The artifact contains the normal `binary_content` plus `program_gpio` events
and `trace_mode: "compile_only_source"`.

The trace captures literal `digitalWrite`, `analogWrite`, and pull-mode calls,
as well as explicit `PX_GPIO`, `PX_PWM`, `PX_PULL`, `PX_TONE`, `PX_ANALOG`,
`PX_DISP_CTRL`, `PX_DISP_BYTES`, and `PX_I2C_WRITE` markers. I2C bytes are
delivered through the existing browser bus models, so supported SSD1306 OLEDs,
PCF8574 HD44780 LCD backpacks, and other wired write-only devices can animate.
Sensor values supplied by the PowerX canvas remain compile-time shims and are
not falsely presented as measurements executed by an emulator.

This is intentionally a deterministic preview, not a general ESP32 emulator:
dynamic pin values and unsupported peripherals must use explicit PX markers or
remain unsupported. Compilation still validates the real board toolchain and
the returned image remains suitable for hardware flashing.

### build.extra_flags must keep `-DESP32`

`platform.txt` line 147 is

```
build.extra_flags=-DESP32 -DCORE_DEBUG_LEVEL={build.code_debug} {build.loop_core} {build.event_core} {build.defines} {build.extra_flags.{build.mcu}}
```

Passing `--build-property build.extra_flags=...` **replaces** that whole value.
Dropping `-DESP32` sends any ESP32-unaware guard down the AVR branch — notably
`Adafruit_SSD1306.cpp` line 54, which then includes the AVR-only
`<util/delay.h>` and fails with `util/delay.h: No such file or directory`.
Both lanes therefore pass `-DESP32` explicitly and re-append
`{build.extra_flags.<mcu>}` so USB-CDC and friends still reach the compiler.

## Dispatch contract

PowerX sends a `workflow_dispatch` request to the `main` branch with two string inputs:

- `job_id`: PowerX's unique action correlation id. It is included in the workflow run name and artifact name.
- `request_b64`: gzip-compressed, base64-encoded UTF-8 JSON containing `files`, `board_kind`, `board_fqbn`, and `language`.

The Raspberry Pi workflow always uploads a one-file artifact named `raspberry-pi-compile-<job_id>`. The artifact contains `result.json` with `success`, `stdout`, `stderr`, `error`, and, for successful Pico Arduino builds, base64 `binary_content`, `binary_type: "bin"`, and optional `uf2_content`. Linux Python runs add `program_stdout`, `program_exit`, `program_error`, and `program_gpio`.

### Raspberry Pi GPIO shims

`shims/` holds a pure-Python `RPi.GPIO` and `gpiozero`. The runner is an Ubuntu
host, not a Raspberry Pi, so neither package is installed there — and since both
are the first import of nearly every Pi program, every Linux Pi run died on
`ModuleNotFoundError: No module named 'RPi'` before it could print anything. The
job now checks the repository out and appends `shims/` to `PYTHONPATH` *after*
the project source, so a project that vendors a real copy still wins.

Pin writes are not mixed into `program_stdout` (that is the serial monitor and
must carry only the program's own `print()`). They are appended to the file named
by `POWERX_GPIO_LOG`, in the same grammar the QEMU guest's injected shim speaks:

```
<seconds-since-start> GPIO <bcm_pin> <0|1>
<seconds-since-start> GPIO_SETUP <bcm_pin> <in|out> <pud_up|pud_down|pud_off>
<seconds-since-start> PWM_START|PWM_CHANGE <bcm_pin> <hz> <duty_pct>
<seconds-since-start> PWM_STOP <bcm_pin>
```

The `Package result` step turns those lines into `program_gpio`, a list of
`{at, op, pin, args}`. PowerX replays them onto the board's pin map, which is what
lights an LED wired to GPIO17 in the browser.

The shims model pin state, not electronics: there is no live input in a one-shot
host run, so an unwired button or PIR reads inactive and a `while True` loop runs
to the 120 s limit rather than being interrupted by a click.

## PowerX configuration

The PowerX backend needs a GitHub token that can dispatch workflows and read artifacts in this private repository:

```text
POWERX_GITHUB_ACTIONS_TOKEN=...
POWERX_GITHUB_ACTIONS_REPOSITORY=Arinze-eng/powerx-esp32-builder
POWERX_GITHUB_ACTIONS_WORKFLOW=raspberry-pi-browser-compile.yml
POWERX_GITHUB_ACTIONS_REF=main
```

Optional polling controls are `POWERX_GITHUB_ACTIONS_POLL_SECONDS` and `POWERX_GITHUB_ACTIONS_TIMEOUT_SECONDS`. Keep the token server-side and do not place it in frontend environment variables.
