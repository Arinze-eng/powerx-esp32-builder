# powerx-esp32-builder

Private GitHub Actions toolchain used by PowerX for reproducible browser compile checks. PowerX dispatches workflows with the GitHub Actions REST API; the browser never receives the repository token.

## Workflows

- `esp32-browser-compile.yml` compiles supported ESP32 Arduino and ESP-IDF requests.
- `raspberry-pi-browser-compile.yml` is the Raspberry Pi compile-and-test workflow. It validates Linux Python projects and runs included `test_*.py` / `*_test.py` tests, validates Pico MicroPython syntax, and compiles Pico Arduino firmware with Arduino CLI.

The Raspberry Pi workflow accepts these board kinds:

- Linux: `raspberry-pi-zero`, `raspberry-pi-1`, `raspberry-pi-2`, `raspberry-pi-3`, `raspberry-pi-4`, and `raspberry-pi-5`. Their target is `raspberry-pi:linux:<board-kind>` and their language is `python`.
- Microcontrollers: `raspberry-pi-pico` and `pi-pico-w`. Their targets are `rp2040:rp2040:rpipico`, `arduino:mbed_rp2040:pico`, or `rp2040:rp2040:rpipicow`; languages are `arduino` or `micropython`.

## ESP32 serial output and QEMU boot

After a successful ESP32 build, `esp32-browser-compile.yml` boots the firmware in Espressif QEMU for 20 seconds (`scripts/esp32_qemu_boot.py`) and returns what the board prints on UART0. Its result artifact `esp32-compile-<job_id>` adds these keys to `result.json`:

- `program_runner`: `espressif-qemu-9.2.2` when the boot ran, otherwise absent or null.
- `program_stdout`: UART output (ROM boot log plus the sketch's `Serial` output), the last 60000 characters.
- `program_exit`: `124` means the firmware was still running when the window closed, which is expected for a loop. Other values are QEMU's exit code.
- `program_error`: why the boot was skipped (unsupported chip, flash too large, QEMU download or library failure).

Chips: ESP32 (`esp32`), ESP32-S3, ESP32-C3, ESP32-C6 and ESP32-H2 boot. ESP32-S2 is not in this QEMU release and is reported as not booted. Arduino images are assembled from the exported bootloader, partition table, boot_app0 and app at the Arduino-ESP32 offsets. ESP-IDF images boot from the `idf.py merge-bin` output.

The boot is best effort: a failure never fails the compile.

### Sensor and display models do not exist in the QEMU boot

`scripts/esp32_qemu_boot.py` is a pure UART capture: it boots the image and
returns what the board prints. Nothing is attached to the emulated I2C bus.
A sketch that probes for a device therefore behaves exactly as it would on a
bare board with nothing wired:

- `bmp.begin()` / `mpu.begin()` return false and the driver reports `init FAILED`;
- `dht.readTemperature()` returns NaN;
- an OLED sketch still reaches `SSD1306 init OK` only because
  `Adafruit_SSD1306::begin()` accepts the address without a device answering —
  the display simply stays black.

The sensor models live on the live browser bridge instead
(`backend/app/services/esp32_i2c_slaves.py`, wired by the project's own parts).
Do not read a `*_FAILED` line from the Actions lane as a compiler or workflow
bug: it means the project did not wire that part.

### `analogRead()` stalls the emulated core

The SAR/ADC peripheral is not emulated, so a conversion never completes and the
sketch blocks in it. The interrupt watchdog then fires:

```
Guru Meditation Error: Core 1 panic'ed (Interrupt wdt timeout on CPU1)
```

The register dump shows `SAR : 0x0000001a`, the ADC's SAR unit, and the panic
lands on the first `analogRead()` — the line before it is the last thing
printed. Two runs of the same sketch, differing only in whether they call
`analogRead`, separate the cause: without it the firmware runs all eight
seconds and reports `exit: 124` with every pin event captured; with it the core
panics immediately.

Nothing in the workflow can fix this — it is the emulator, not the build. A
sketch that must run to completion in QEMU should avoid `analogRead()`, or the
lane will report a panic after the events already captured. `PX ANALOG` lines
still replay in the browser, where the ADC part is modelled.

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
