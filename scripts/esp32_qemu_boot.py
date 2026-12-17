#!/usr/bin/env python3
"""Boot a compiled ESP32 image in Espressif QEMU and capture its UART output.

Runs after a successful ESP32 compile in the GitHub Actions workflow. The
output is the board's serial monitor: whatever the sketch prints on UART0
during the boot window. The build result is not changed by this script; it
writes its own JSON file that the workflow merges into result.json.

Flash layout:
  - espidf: `idf.py merge-bin` already produced a complete flash image.
  - arduino: arduino-cli exports the parts separately. They are placed at
    the offsets Arduino-ESP32 uses: bootloader (0x1000 on ESP32 and ESP32-S2,
    0x0 on the newer chips), partition table 0x8000, boot_app0 0xE000 and the
    application 0x10000.

Flash size: the image is always at least as large as the size its bootloader
header declares. A board built with e.g. "Flash Size: 8MB" declares 8 MiB, and
attaching a smaller drive makes the SPI-flash probe fail:
  E (625) spi_flash: Detected size(4096k) smaller than the size in the binary
          image header(8192k). Probe failed.
  assert failed: do_core_init startup.c:328 (flash_ret == ESP_OK)
  E (635) esp_core_dump_flash: Core dump flash config is corrupted! CRC=...
so the sketch never reaches setup(). Declared sizes are honoured on both the
image handed back to the simulator and the drive QEMU boots.

Exit code 124 from `timeout` is the expected result for a sketch that loops
forever; it means the program was still running when the window closed.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import urllib.request

QEMU_RELEASE = "esp-develop-9.2.2-20261109"
QEMU_BASE_URL = f"https://github.com/espressif/qemu/releases/download/{QEMU_RELEASE}"
QEMU_RUNNER_NAME = "espressif-qemu-9.2.2"

# arch -> (release asset, SHA-256 of that asset, qemu binary name)
QEMU_ASSETS = {
    "xtensa": (
        "qemu-xtensa-softmmu-esp_develop_9.2.2_20261109-x86_64-linux-gnu.tar.xz",
        "fbc3bffa9fa71192847969a627a584aabe2e86d85bed4902a096ff06c2b8a815",
        "qemu-system-xtensa",
    ),
    "riscv32": (
        "qemu-riscv32-softmmu-esp_develop_9.2.2_20261109-x86_64-linux-gnu.tar.xz",
        "afa59465495295b8aa4f804768983fa30b0bbf33d0f68a047f9caa436b9164c0",
        "qemu-system-riscv32",
    ),
}

# chip -> (QEMU architecture, QEMU machine). ESP32-S2 has no machine in this
# release, so it is reported as not bootable rather than silently skipped.
QEMU_MACHINES = {
    "esp32": ("xtensa", "esp32"),
    "esp32s3": ("xtensa", "esp32s3"),
    "esp32c3": ("riscv32", "esp32c3"),
    "esp32c6": ("riscv32", "esp32c6"),
    "esp32h2": ("riscv32", "esp32h2"),
}

# FQBN variant (after the workflow's alias normalisation) -> chip.
VARIANT_CHIPS = {
    "esp32": "esp32",
    "esp32cam": "esp32",
    "esp32s2": "esp32s2",
    "esp32s3": "esp32s3",
    "esp32c3": "esp32c3",
    "esp32c6": "esp32c6",
    "esp32h2": "esp32h2",
}

# chip -> QEMU timer-group driver id, for disabling the emulated watchdogs.
# Espressif's QEMU arms TG0 WDT at reset, so a sketch that blocks past the
# 5s report / 10s reset window is rebooted by the dog rather than running.
# Under a runner with no `-icount` throttle, guest time races wall-clock and
# plain `delay()` calls trip it: the model then "fixes" correct firmware by
# inserting yield(), which on ESP32 cannot help -- delay() already yields to
# the idle task that feeds the dog. The observation lane wants the sketch's
# own behaviour, not a watchdog reprimand, so the dogs are switched off.
# NOTE: esp32s3 deliberately uses the *esp32c3* driver id -- S3 shares the C3
# timer-group implementation (per espressif/esp-toolchain-docs qemu/esp32s3).
WDT_DRIVER_IDS = {
    "esp32": "timer.esp32.timg",
    "esp32s2": "timer.esp32.timg",
    "esp32s3": "timer.esp32c3.timg",
    "esp32c3": "timer.esp32c3.timg",
    "esp32c6": "timer.esp32c3.timg",
    "esp32h2": "timer.esp32c3.timg",
}

# Bootloader flash offset per chip. Everything else is the same across chips.
BOOTLOADER_OFFSETS = {"esp32": 0x1000, "esp32s2": 0x1000}
DEFAULT_BOOTLOADER_OFFSET = 0x0
PARTITION_TABLE_OFFSET = 0x8000
BOOT_APP0_OFFSET = 0xE000
APP_OFFSET = 0x10000

# Partition-table record layout, as parsed within the exported partitions .bin:
# a 16-byte MD5 checksum over the entries, then 32-byte records from offset 16.
# Constants from esp-idf components/partition_table/gen_esp32part.py:
# MAGIC_BYTES = b'\xaa\x50' and STRUCT_FORMAT = '<2sBBLL16sL', so a record opens
# with the bytes AA 50 (little-endian 0x50AA), type at byte 2, subtype at byte 3,
# offset at bytes 4-7, size at bytes 8-11 and the 16-byte label at bytes 12-27.
# The entry list ends at the 0xEBEB end marker or the first erased 0xFFFF slot.
# (0x8000 is where the whole table sits in flash, not within this file.)
PARTITION_RECORDS_AT = 16
PARTITION_ENTRY_BYTES = 32
PARTITION_MAGIC = 0x50AA
PARTITION_STOP_MAGICS = (0xEBEB, 0xFFFF)
PARTITION_TYPE_DATA = 0x01
PARTITION_SUBTYPE_COREDUMP = 0x03
PARTITION_LABEL_AT = 12
PARTITION_LABEL_LEN = 16

# Flash sizes QEMU is asked for, smallest first. The image is padded up.
FLASH_SIZES_MIB = (4, 8, 16)
# Byte 3 of an esp_image_header holds the flash size in its high nibble:
# 0..4 mean 1, 2, 4, 8, 16 MiB. An image whose header declares more flash
# than the attached drive makes the SPI-flash probe fail, so the drive is
# always at least the declared size (see declared_flash_bytes).
FLASH_SIZE_NIBBLE_OFFSET = 3
MAX_FLASH_MIB = 16
OUTPUT_LIMIT = 60000
# QEMU prints these on stdout before the guest runs; they are not board output.
QEMU_INFO_PREFIXES = ("Adding SPI flash device",)
MIB = 1024 * 1024

# ── Reboot-loop detection and banner collapsing ──────────────────────────────
# A firmware that hangs on an unemulated peripheral (or a driver blocking on an
# unwired sensor) trips the hardware watchdog and restarts. Espressif's QEMU
# reboots the guest in-process, so `-no-reboot` does NOT stop it: the boot ROM
# banner reprints every cycle and the serial monitor fills with dozens of
# identical `rst:0x7 (TG0WDT_SYS_RESET)` blocks. That wall is unreadable and hides
# the one fact that matters — the sketch reset N times because of cause X.
#
# The policy here is honest, not permissive: we do NOT pretend a looping sketch
# ran fine. We keep the FIRST boot banner (so the log still reads like a real
# boot), collapse every later duplicate banner into nothing, and append a single
# summary line naming the dominant reset cause and how many times it fired. The
# caller also gets a structured `program_reset` field so the UI can show the cause
# as data rather than scraping prose.
RESET_BANNER_RE = re.compile(r"rst:0x([0-9a-fA-F]+)\s*\(([A-Z0-9_]+)\)")
# Boot ROM preamble that repeats verbatim on every reset; used to recognise a
# duplicate banner block so it can be dropped.
BOOT_PREAMBLE_MARK = "ets Jul 29 2019"


# A guest that traps prints a backtrace and stops; with `-no-reboot` it does not
# loop, so nothing resets and analyse_resets() reports None. That left runs like
# esp32-simulate-blink2-05 packaging as success=True while the transcript ended
# "Guru Meditation Error ... EXCVADDR: 0x00000000" — a dead board presented as a
# working one. Surface the trap as data instead.
PANIC_RE = re.compile(r"Guru Meditation Error|abort\(\)|assert failed:|Stack canary|Cache execution startup error")
EXCCAUSE_RE = re.compile(r"EXCCAUSE:\s*0x([0-9a-fA-F]+)")
EXCVADDR_RE = re.compile(r"EXCVADDR:\s*0x([0-9a-fA-F]+)")
MEPC_RE = re.compile(r"MEPC\s*:\s*0x([0-9a-fA-F]+)")
# Xtensa / RISC-V exception causes worth naming for the user.
EXCEPTION_CAUSES = {
    0x0: "IllegalInstruction", 0x1: "Syscall", 0x2: "InstructionFetchError",
    0x3: "LoadStoreError", 0x6: "IntegerDivideByZero", 0x7: "UnknownCause",
    0x8: "Privileged", 0x9: "LoadAlignment", 0xA: "StoreAlignment",
    0xC: "InstrPIFDataError", 0xD: "LoadStorePIFDataError",
    0xE: "LoadStorePIFAddrError", 0x10: "InstructionMMUFault",
    0x14: "InstrCacheError", 0x15: "LoadStoreCacheError",
}


def analyse_panic(text):
    """Describe the first fatal trap in a transcript, or None if there was none.

    Returns {reason, exccause, excname, excvaddr, mepc, line}. `line` is the
    panic line itself, which usually names the failing file and function and is
    what makes the difference between "it crashed" and "it crashed here".
    """
    if not text:
        return None
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if not PANIC_RE.search(line):
            continue
        # Look for register values in the dump that follows the panic banner.
        window = "\n".join(lines[index:index + 20])
        cause = EXCCAUSE_RE.search(window)
        addr = EXCVADDR_RE.search(window)
        mepc = MEPC_RE.search(window)
        code = int(cause.group(1), 16) if cause else None
        return {
            "reason": line.strip(),
            "exccause": code,
            "excname": EXCEPTION_CAUSES.get(code) if code is not None else None,
            "excvaddr": f"0x{addr.group(1)}" if addr else None,
            "mepc": f"0x{mepc.group(1)}" if mepc else None,
            "index": index,
        }
    return None


def analyse_resets(text):
    """Summarise the reset banners in a UART transcript.

    Returns None when the guest never reset past its first boot (the normal,
    healthy case), so callers only surface anything when there is genuinely a
    loop. Otherwise returns {cause, count, causes} where `cause` is the most
    frequent reset reason and `count` is the number of resets beyond power-on.
    """
    matches = list(RESET_BANNER_RE.finditer(text))
    if len(matches) < 2:
        return None
    causes = [m.group(2) for m in matches[1:]]
    tally = {}
    for cause in causes:
        tally[cause] = tally.get(cause, 0) + 1
    dominant = max(tally.items(), key=lambda kv: kv[1])[0]
    return {"cause": dominant, "count": len(causes), "causes": tally}


def collapse_reboot_banners(text):
    """Rewrite a reboot-looping transcript into one readable block.

    Keeps everything up to and including the first boot banner, drops each later
    duplicate header and its ROM config dump, and appends a single summary line
    naming the reset cause and count. Real program output between resets is kept.
    """
    analysis = analyse_resets(text)
    if analysis is None:
        return text
    out = []
    seen_banner = False
    skip_block = False
    # Program text that repeats verbatim on every reset (a sketch that prints the
    # same thing before it hangs) is kept once, not once per cycle.
    kept_program_lines = set()
    for line in text.split("\n"):
        is_preamble = BOOT_PREAMBLE_MARK in line
        is_banner = RESET_BANNER_RE.search(line) is not None
        if is_preamble or is_banner:
            if not seen_banner:
                out.append(line)
                if is_banner:
                    seen_banner = True
                continue
            skip_block = True
            continue
        if skip_block:
            # Drop the ROM config dump that trails each banner; stop skipping at
            # the first real program line so genuine output survives once.
            if line.startswith(("configsip", "clk_drv", "mode:", "load:", "entry ",
                                "SPIWP")):
                continue
            skip_block = False
        if seen_banner and line.strip():
            # After the first boot, a program line already emitted is a repeat from
            # another reset cycle: keep it once so the log stays readable.
            if line in kept_program_lines:
                continue
            kept_program_lines.add(line)
        out.append(line)
    body = "\n".join(out).rstrip()
    causes = ", ".join(f"{c} x{n}" for c, n in sorted(analysis["causes"].items()))
    note = ("\n\n[velxio] Firmware reset %d time(s) during the window - last cause "
            "%s. Breakdown: %s. This is the guest hanging and being restarted by the "
            "watchdog, not a build failure; a peripheral the emulator does not model "
            "or a driver blocking on an unwired input is the usual cause."
            % (analysis["count"], analysis["cause"], causes))
    return body + note


# ── Pin writes recovered from the UART transcript ───────────────────────────
# The browser has no guest of its own on this lane, so a sketch's pin writes have
# to be reconstructed here or every LED stays dark while the serial monitor
# happily prints "LED ON".
#
# Polling QEMU's GPIO registers was tried first and does not work: Espressif QEMU
# 9.2.2 accepts writes to GPIO_OUT_REG but reads back 0x00000000 for a sketch that
# is visibly blinking (verified against qemu-system-xtensa esp_develop_9.2.2), and
# giving the monitor its own chardev stops `-nographic` routing UART0 to stdout,
# which silently empties the serial capture. So the pins come from what the guest
# already prints instead, needing no emulator change at all.
#
# Two shapes are accepted:
#   1. The PX protocol (preferred): the sketch prints its own pin writes.
#        "PX GPIO 26 1"      -> GPIO on pin 26, high
#        "PX PWM 25 40"      -> PWM on pin 25 at 40 % duty (1 kHz)
#        "PX PULL 4 up"      -> INPUT_PULLUP-style pull on pin 4
#      Lines matching one of the PX_*_RE patterns are parsed first and consume
#      the line: a structured event always beats a fuzzy reading of the same
#      sentence.
#   2. Prose heuristics, for sketches that predate the protocol:
#        "pin 2 high" / "GPIO13=1" / "led off on pin 26"  -> that pin
#        "LED ON" / "fan 2 off"                           -> BUILTIN_LED_PIN
# The second case matters because it is what a stock Blink prints, and a sketch
# that says "LED ON" while the LED stays dark reads as a broken simulator. With no
# pin in the line the event is emitted for BUILTIN_LED_PIN (GPIO2, the DevKit v1
# onboard LED) and the frontend remaps it to the board's real onboard pin. A bare
# gadget word carries no pin number, so the number in "fan 2 on" is a device
# ordinal, not a pin — it maps to BUILTIN_LED_PIN like any other unpinned word.
# Sketches that drive another pin must say so ("fan 2 on pin 25").
# Anything ambiguous yields no events rather than a guessed one: a wrong edge is
# worse than a dark board.
PIN_WORD_LEVELS = {
    "high": True, "on": True, "set": True, "1": True, "true": True, "low": False,
    "off": False, "clear": False, "0": False, "false": False,
}
BUILTIN_LED_PIN = 2
# PX protocol lines. Pin bounds match the frontend validator (0-48, ESP32-S3).
# PWM duty is a percentage, 0-100; the replay treats the frequency as 1 kHz
# (Arduino-ESP32 analogWrite's default) unless a future macro prints one.
PX_GPIO_RE = re.compile(r"\bPX\s+GPIO\s+(\d{1,2})\s+([01])\b", re.IGNORECASE)
PX_PWM_RE = re.compile(r"\bPX\s+PWM\s+(\d{1,2})\s+(\d{1,3}(?:\.\d+)?)\b", re.IGNORECASE)
PX_PULL_RE = re.compile(r"\bPX\s+PULL\s+(\d{1,2})\s+(up|down|off)\b", re.IGNORECASE)
# Tone: "PX TONE <pin> <hz>" — drives buzzer/speaker frequency via setPwmFreq.
PX_TONE_RE = re.compile(r"\bPX\s+TONE\s+(\d{1,2})\s+(\d+)\b", re.IGNORECASE)
# Analog voltage: "PX ANALOG <pin> <mv>" — drives ADC display (0-3300 mV).
PX_ANALOG_RE = re.compile(r"\bPX\s+ANALOG\s+(\d{1,2})\s+(\d+)\b", re.IGNORECASE)
# Display: "PX DISP <addr> <hexbyte>..." — replays SSD1306 command/data bytes
# through the real VirtualSSD1306.writeByte path on the frontend, so the OLED
# shows exactly what the sketch drew. addr is 7-bit (e.g. 60 for 0x3C); a byte
# prefixed with 'c'/'C' is a command, otherwise data (matches U8g2's DC line).
PX_DISP_RE = re.compile(
    r"\bPX\s+DISP\s+(\d{1,3}|0[xX][0-9a-fA-F]{1,2})\s+([0-9a-fA-FcCdD ]+?)\s*$"
)
PX_PULL_WORDS = {"up": "pud_up", "down": "pud_down", "off": "pud_off"}
PX_MAX_PIN = 48
PX_MAX_DUTY = 100.0
PX_MAX_MILLIVOLTS = 3300  # ESP32 ADC full-scale
PX_MAX_DISP_BYTES = 512   # one GDDRAM page-ish chunk; bounds transcript size
# "pin 2 high" / "gpio13=1" / "io 4 low" — an explicit number beside a level word.
PIN_LEVEL_RE = re.compile(
    r"\b(?:pin|gpio|io)\s*(\d{1,2})\b[^\n]*?"
    r"\b(high|low|on|off|set|clear|true|false|0|1)\b"
    r"|\b(high|low|on|off|set|clear)\b[^\n]*?"
    r"\b(?:pin|gpio|io)\s*(\d{1,2})\b",
    re.IGNORECASE,
)
# A level word with no pin at all, but only next to something a board drives.
# Bare gadget words carry no pin number, so they can only ever map to
# BUILTIN_LED_PIN — this is why the PX protocol above is the documented way.
ACTUATOR_WORDS = (
    "led|relay|lamp|light|bulb|motor|buzzer|fan|compressor|heater|cooler|pump|"
    "valve|ac|air.?conditioner|hvac|blower|sprinkler|solenoid|servo|stirrer|"
    "humidifier|dehumidifier|alarm|siren|door|lock|shutter|conveyor"
)
LED_WORD_RE = re.compile(
    rf"\b({ACTUATOR_WORDS})\b[^\n]*?\b(on|off|high|low|set|clear)\b"
    rf"|\b(on|off|high|low)\b[^\n]*?\b({ACTUATOR_WORDS})\b",
    re.IGNORECASE,
)
MAX_GPIO_EVENTS = 400


class BootError(Exception):
    """The image could not be booted. The message is returned to the user."""


def chip_for_fqbn(fqbn: str) -> str:
    parts = str(fqbn).split(":")
    variant = (parts[2] if len(parts) > 2 else "esp32").lower()
    try:
        return VARIANT_CHIPS[variant]
    except KeyError:
        raise BootError(f"no chip mapping for ESP32 FQBN variant {variant!r}") from None


def bootloader_offset(chip: str) -> int:
    return BOOTLOADER_OFFSETS.get(chip, DEFAULT_BOOTLOADER_OFFSET)


def _one(paths: list[pathlib.Path], what: str) -> pathlib.Path:
    if not paths:
        raise BootError(f"arduino-cli produced no {what}")
    return sorted(paths)[0]


def find_boot_app0() -> pathlib.Path | None:
    """The otadata seed Arduino-ESP32 ships. Optional: without it the
    bootloader falls back to the first OTA app, which is what we want."""
    roots = [
        os.environ.get("ARDUINO_DATA_DIR", ""),
        str(pathlib.Path.home() / ".arduino15"),
    ]
    for root in roots:
        if not root:
            continue
        matches = glob.glob(
            os.path.join(root, "packages", "esp32", "hardware", "esp32", "*", "tools", "partitions", "boot_app0.bin")
        )
        if matches:
            return pathlib.Path(sorted(matches)[-1])
    return None


def arduino_parts(sketch_dir: pathlib.Path) -> dict[str, pathlib.Path]:
    """Locate the exported bootloader, partition table and application."""
    bins = [p for p in sketch_dir.rglob("*.bin") if p.is_file()]
    return {
        "bootloader": _one([p for p in bins if p.name.endswith(".ino.bootloader.bin")], "bootloader"),
        "partitions": _one([p for p in bins if p.name.endswith(".ino.partitions.bin")], "partition table"),
        "app": _one([p for p in bins if p.name.endswith(".ino.bin")], "application binary"),
    }


def flash_size_mib(header: bytes, at: int) -> int | None:
    """Flash size in MiB that an esp_image_header at `at` declares, or None.

    The header is reusable for the bootloader and for the application: both
    start with the same magic and byte-3 nibble. The core stamps the size the
    *project* was compiled for, so a "Flash Size: 8MB" board option yields an
    8 MiB declaration even though nothing in the image is that big.
    """
    if len(header) < at + FLASH_SIZE_NIBBLE_OFFSET + 1 or header[at] != 0xE9:
        return None
    code = header[at + FLASH_SIZE_NIBBLE_OFFSET] >> 4
    if code > 4:
        return None
    return 1 << code


def declared_flash_bytes(parts: dict[str, pathlib.Path], chip: str) -> int:
    """Flash size the exported parts require, in bytes (0 when undeclared).

    The bootloader and the application are each a standalone esp_image, so
    their header sits at file offset 0 (the flash offset is only where they
    get placed). The largest declaration wins: one mismatch fails the probe.
    """
    sizes = []
    for name in ("bootloader", "app"):
        try:
            data = parts[name].read_bytes()[: FLASH_SIZE_NIBBLE_OFFSET + 1]
        except OSError:
            continue
        mib = flash_size_mib(data, 0)
        if mib:
            sizes.append(mib * MIB)
    return max(sizes, default=0)


def coredump_partition(parts: dict[str, pathlib.Path]) -> tuple[int, int] | None:
    """(offset, size) of the `coredump` partition in the exported table, or None.

    Every arduino-esp32 partition CSV reserves one. Reading it from the built
    table rather than hard-coding an offset keeps this correct across schemes
    and flash sizes. The table's first 16 bytes are an MD5 over the entries, so
    the records start at 16.
    """
    try:
        table = parts["partitions"].read_bytes()
    except OSError:
        return None
    for pos in range(PARTITION_RECORDS_AT,
                     len(table) - (PARTITION_ENTRY_BYTES - 1),
                     PARTITION_ENTRY_BYTES):
        entry = table[pos : pos + PARTITION_ENTRY_BYTES]
        if entry == b"\xff" * PARTITION_ENTRY_BYTES:
            break
        # gen_esp32part.py MAGIC_BYTES b'\xaa\x50' -> little-endian 0x50AA.
        magic = struct.unpack_from("<H", entry, 0)[0]
        if magic in PARTITION_STOP_MAGICS:
            break
        if magic != PARTITION_MAGIC:
            continue
        kind, subtype = entry[2], entry[3]
        # STRUCT_FORMAT '<2sBBLL16sL': offset follows the two L fields after the
        # magic, so bytes 4-7 and 8-11; the label is bytes 12-27.
        offset, size = struct.unpack_from("<II", entry, 4)
        label = entry[PARTITION_LABEL_AT : PARTITION_LABEL_AT + PARTITION_LABEL_LEN]
        label = label.split(b"\x00", 1)[0].decode("utf-8", "replace")
        # ESP_PARTITION_TYPE_DATA (0x01) with the coredump subtype (0x03).
        if kind == PARTITION_TYPE_DATA and (subtype == PARTITION_SUBTYPE_COREDUMP or label == "coredump"):
            return offset, size
    return None


def blank_coredump_at_offset(image: bytearray, offset: int, size: int) -> None:
    """Zero a known coredump region. See blank_coredump_region for why."""
    if size <= 0 or offset < PARTITION_TABLE_OFFSET or offset >= len(image):
        return
    end = min(offset + size, len(image))
    image[offset:end] = b"\x00" * (end - offset)


def blank_coredump_in_table(image: bytearray, table_at: int) -> None:
    """Zero the coredump partition of an assembled image holding its table.

    Used for a merged ESP-IDF image, where the partition table is already
    embedded rather than a separate exported file.
    """
    table = image[table_at : table_at + PARTITION_TABLE_OFFSET]
    if len(table) < PARTITION_RECORDS_AT + PARTITION_ENTRY_BYTES:
        return
    if struct.unpack_from("<H", table, PARTITION_RECORDS_AT)[0] != PARTITION_MAGIC:
        return
    for pos in range(PARTITION_RECORDS_AT,
                     len(table) - (PARTITION_ENTRY_BYTES - 1),
                     PARTITION_ENTRY_BYTES):
        entry = table[pos : pos + PARTITION_ENTRY_BYTES]
        magic = struct.unpack_from("<H", entry, 0)[0]
        if magic in PARTITION_STOP_MAGICS:
            break
        if magic != PARTITION_MAGIC:
            continue
        kind, subtype = entry[2], entry[3]
        offset, size = struct.unpack_from("<II", entry, 4)
        label = entry[PARTITION_LABEL_AT : PARTITION_LABEL_AT + PARTITION_LABEL_LEN]
        label = label.split(b"\x00", 1)[0].decode("utf-8", "replace")
        if kind == PARTITION_TYPE_DATA and (subtype == PARTITION_SUBTYPE_COREDUMP or label == "coredump"):
            blank_coredump_at_offset(image, offset, size)
            return


def blank_coredump_region(image: bytearray, parts: dict[str, pathlib.Path]) -> None:
    """Write the coredump partition as all-zero instead of 0xFF erased.

    esp_core_dump_flash reads a 4-byte core-dump size at the start of its
    partition to decide whether a dump is stored. On erased (0xFF) flash that
    word is 0xFFFFFFFF, which is neither a valid header nor the value the
    library accepts for "empty", so the check fails, logs "Core dump flash
    config is corrupted! CRC=... instead of 0x0" and aborts before setup().
    Zeroed bytes read back as a size of 0: no dump present, boot continues.
    This mirrors what flashing a real board with erase-before-write achieves,
    which an emulator has no way to do.
    """
    found = coredump_partition(parts)
    if found is None:
        return
    offset, size = found
    blank_coredump_at_offset(image, offset, size)


def arduino_flash_image(sketch_dir: pathlib.Path, chip: str, erase_coredump: bool = True) -> bytes:
    parts = arduino_parts(sketch_dir)
    # The image must be at least as large as the bootloader header declares:
    # QEMU's flash probe compares the attached drive with that declaration and
    # fails ("Detected size(4096k) smaller than the size in the binary image
    # header(8192k)") when the drive is smaller. That failure surfaces as
    # `assert failed: do_core_init startup.c:328 (flash_ret == ESP_OK)` and
    # then "Core dump flash config is corrupted", so the sketch never runs.
    flash_bytes = max(declared_flash_bytes(parts, chip), FLASH_SIZES_MIB[0] * MIB)
    image = bytearray(b"\xff" * flash_bytes)
    placements = [
        (bootloader_offset(chip), parts["bootloader"]),
        (PARTITION_TABLE_OFFSET, parts["partitions"]),
        (APP_OFFSET, parts["app"]),
    ]
    boot_app0 = find_boot_app0()
    if boot_app0 is not None:
        placements.append((BOOT_APP0_OFFSET, boot_app0))
    for offset, path in placements:
        data = path.read_bytes()
        if offset + len(data) > len(image):
            image.extend(b"\xff" * (offset + len(data) - len(image)))
        image[offset : offset + len(data)] = data
    if erase_coredump:
        blank_coredump_region(image, parts)
    return bytes(image)


def assemble_arduino_image(sketch_dir: pathlib.Path, fqbn: str) -> bytes:
    """The flash image the simulator loads.

    Trimmed the way the backend trims its own local compile (issue #101):
    trailing erased bytes are dropped, but never anything inside the
    application. The declared flash size is deliberately NOT used as a floor
    here — the loader re-pads to it (backend
    app/services/esp32_flash_image.pad_to_flash_size), and keeping a full 4 MB
    image in the artifact costs a ~5.6 MB base64 payload that proxies buffer-fail
    with "No response from server".

    The core-dump partition is left erased for the same reason: zeroing it here
    would pin the trimmed length to its end. The loader blanks it instead.
    """
    chip = chip_for_fqbn(fqbn)
    image = arduino_flash_image(sketch_dir, chip, erase_coredump=False)
    app_size = arduino_parts(sketch_dir)["app"].stat().st_size
    keep = max(len(image.rstrip(b"\xff")), APP_OFFSET + app_size)
    return image[:keep]


def write_merged_image(sketch_dir: pathlib.Path, fqbn: str, out: pathlib.Path) -> int:
    try:
        image = assemble_arduino_image(sketch_dir, fqbn)
    except (BootError, OSError, KeyError) as error:
        print(f"ESP32 flash image assembly failed: {error}", file=sys.stderr)
        return 1
    out.write_bytes(image)
    print(f"[ESP32] Merged flash image: {len(image)} bytes at {out}")
    return 0


def declared_flash_bytes_in_image(image: bytes) -> int:
    """Flash size an assembled image declares, in bytes (0 when undeclared).

    Checked at both bootloader offsets because a merged image carries 0xFF at
    the one its chip does not use.
    """
    for offset in (BOOTLOADER_OFFSETS["esp32"], DEFAULT_BOOTLOADER_OFFSET):
        mib = flash_size_mib(image, offset)
        if mib:
            return mib * MIB
    return 0


def padded_flash(image: bytes) -> bytes:
    """Pad to the smallest QEMU flash size that holds the image.

    Never smaller than the size the bootloader header declares: QEMU compares
    the attached drive with that header and fails the probe when the drive is
    smaller, which aborts the boot before setup() runs.
    """
    required = max(len(image), declared_flash_bytes_in_image(image))
    for size_mib in FLASH_SIZES_MIB:
        size = size_mib * MIB
        if required <= size:
            return image + b"\xff" * (size - len(image))
    raise BootError(f"flash image is {required} bytes, larger than {MAX_FLASH_MIB} MiB")


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_qemu(arch: str, install_dir: pathlib.Path) -> pathlib.Path:
    """Download, verify and unpack the Espressif QEMU build for one arch.

    Returns the qemu binary inside the unpacked tree. The tarball lays out
    `qemu/bin/<binary>` and `qemu/share/qemu`; the binary reads its ROM and
    BIOS files from the share directory (passed with -L).
    """
    asset, expected_sha, binary = QEMU_ASSETS[arch]
    install_dir.mkdir(parents=True, exist_ok=True)
    existing = [p for p in install_dir.rglob(binary) if p.is_file()]
    if existing:
        return existing[0]
    archive = install_dir / asset
    urllib.request.urlretrieve(f"{QEMU_BASE_URL}/{asset}", archive)
    actual = sha256_file(archive)
    if actual != expected_sha:
        archive.unlink(missing_ok=True)
        raise BootError(f"QEMU archive checksum mismatch for {asset}: {actual}")
    with tarfile.open(archive, "r:xz") as tar:
        for member in tar.getmembers():
            if member.name.startswith("/") or ".." in pathlib.PurePosixPath(member.name).parts:
                raise BootError(f"unsafe path in QEMU archive: {member.name}")
        tar.extractall(install_dir, filter="data")
    found = [p for p in install_dir.rglob(binary) if p.is_file()]
    if not found:
        raise BootError(f"{binary} not found in {asset}")
    found[0].chmod(0o755)
    return found[0]


def missing_shared_libraries(binary: pathlib.Path) -> list[str]:
    result = subprocess.run(["ldd", str(binary)], capture_output=True, text=True, check=False)
    return [line.split("=>")[0].strip() for line in result.stdout.splitlines() if "not found" in line]


def _parse_disp_bytes(token_blob: str) -> list[int] | None:
    """Parse 'PX DISP' byte tokens into a byte list. Each token is a 2-hex-digit
    value optionally prefixed with c/C (command) or d/D (data). Returns None on
    any malformed token so a bad line yields no event rather than garbage bytes."""
    tokens = token_blob.split()
    if not tokens or len(tokens) > PX_MAX_DISP_BYTES:
        return None
    out: list[int] = []
    for tok in tokens:
        # Strip a leading DC marker; the frontend re-derives command/data from it.
        low = tok.lower()
        if low[:1] in ("c", "d"):
            hexpart = tok[1:]
        else:
            hexpart = tok
        if not hexpart or len(hexpart) > 2 or not all(ch in "0123456789abcdefABCDEF" for ch in hexpart):
            return None
        out.append(int(hexpart, 16))
    return out


def _px_disp_addr(raw: str) -> int:
    return int(raw, 16) if raw.lower().startswith("0x") else int(raw)


def _px_event(line: str) -> tuple[str, int, object] | None:
    """Parse one PX-protocol line. Wins over the fuzzy patterns; consumes it.

    Returns (kind, addr_or_pin, value). For 'disp', value is a list of ints where
    each int packs the DC bit (>=256 means command) with the byte (byte & 0xff).
    """
    match = PX_GPIO_RE.search(line)
    if match:
        pin = int(match.group(1))
        if pin <= PX_MAX_PIN:
            return ("gpio", pin, match.group(2) == "1")
        return None
    match = PX_PWM_RE.search(line)
    if match:
        pin, duty = int(match.group(1)), float(match.group(2))
        if pin <= PX_MAX_PIN and 0.0 <= duty <= PX_MAX_DUTY:
            return ("pwm", pin, duty)
        return None
    match = PX_PULL_RE.search(line)
    if match:
        pin = int(match.group(1))
        if pin <= PX_MAX_PIN:
            return ("pull", pin, PX_PULL_WORDS[match.group(2).lower()])
        return None
    # Tone: emits a PWM_START with hz only (no duty change); drives buzzer freq.
    match = PX_TONE_RE.search(line)
    if match:
        pin, hz = int(match.group(1)), int(match.group(2))
        if pin <= PX_MAX_PIN and 0 < hz <= 40_000_000:
            return ("tone", pin, hz)
        return None
    # Analog voltage: emits ANALOG_VOLTAGE op; drives ADC display.
    match = PX_ANALOG_RE.search(line)
    if match:
        pin, mv = int(match.group(1)), int(match.group(2))
        if pin <= PX_MAX_PIN and 0 <= mv <= PX_MAX_MILLIVOLTS:
            return ("analog", pin, mv)
        return None
    # Display: "PX DISP <addr> <bytes>" — replays SSD1306 writes on the frontend.
    # A 'c'-prefixed token is the I2C control byte; plain/d-prefixed tokens are
    # payload. We keep them as raw 8-bit values but mark the control byte with the
    # 0x100 bit so the frontend can feed writeByte in the exact bus order.
    match = PX_DISP_RE.search(line)
    if match:
        try:
            addr = _px_disp_addr(match.group(1)) & 0x7F
            raw_tokens = match.group(2)
        except ValueError:
            return None
        parsed = _parse_disp_bytes(raw_tokens)
        if parsed:
            packed: list[int] = []
            for tok in raw_tokens.split():
                low = tok.lower()
                is_ctrl = low[:1] == "c"
                hexpart = tok[1:] if low[:1] in ("c", "d") else tok
                val = int(hexpart, 16) & 0xFF
                if is_ctrl:
                    val |= 0x100
                packed.append(val)
            return ("disp", addr, packed)
    return None


def gpio_events_from_serial(text: str) -> list[dict]:
    """Recover pin edges from the sketch's own serial lines.

    Emits the same `{at, op, pin, args}` shape the Raspberry Pi builder uses, so the
    frontend replays both boards through one scheduler. `at` spreads the matched
    lines evenly over a short window: the log carries no timestamps, and a replay
    only needs the edges ordered and spaced for a blink to read as a blink.

    PX-protocol lines ("PX GPIO 26 1", "PX PWM 25 40", "PX PULL 4 up") are parsed
    first and skip the fuzzy patterns entirely. Everything else falls back to
    PIN_LEVEL_RE / LED_WORD_RE prose matching.
    """
    if not text:
        return []
    lines = text.splitlines()
    found: list[tuple[str, int, object]] = []
    for index, line in enumerate(lines):
        structured = _px_event(line)
        if structured is not None:
            found.append(structured)
            continue
        match = PIN_LEVEL_RE.search(line)
        if match:
            # Alternative 1 is "pin <n> ... <level>", alternative 2 the reverse, so
            # the groups pair as (1,2) or (4,3).
            number, word = ((match.group(1), match.group(2)) if match.group(1)
                           else (match.group(4), match.group(3)))
            pin = int(number) if number and number.isdigit() else -1
            key = word.lower() if word else ""
            if 0 <= pin <= 48 and key in PIN_WORD_LEVELS:
                found.append(("gpio", pin, PIN_WORD_LEVELS[key]))
                continue
        # No pin named: only treat it as the onboard LED when the line clearly
        # drives one, so ordinary prose ("connection lost") stays silent. A bare
        # gadget word carries no usable pin number — device ordinals in "fan 2"
        # are not pins — so these can only map to BUILTIN_LED_PIN.
        if LED_WORD_RE.search(line):
            tail = re.search(r"\b(on|off|high|low|set|clear)\b", line, re.IGNORECASE)
            if tail and tail.group(1).lower() in PIN_WORD_LEVELS:
                found.append(("gpio", BUILTIN_LED_PIN, PIN_WORD_LEVELS[tail.group(1).lower()]))
    if not found:
        return []
    events: list[dict] = []
    previous: dict[tuple[str, int], object] = {}
    span = float(len(found))
    for order, (kind, pin, value) in enumerate(found):
        # Consecutive writes of the same state are noise; keep only edges.
        if previous.get((kind, pin)) == value:
            continue
        previous[(kind, pin)] = value
        at = round(order / span * 10.0, 3)
        if kind == "gpio":
            events.append({"at": at, "op": "GPIO", "pin": pin,
                           "args": ["1" if value else "0"]})
        elif kind == "pwm":
            duty = str(int(value)) if float(value).is_integer() else str(value)
            events.append({"at": at, "op": "PWM_CHANGE", "pin": pin,
                           "args": ["1000", duty]})
        elif kind == "tone":
            # Tone: emit PWM_START with hz only; no duty (keeps current duty).
            events.append({"at": at, "op": "PWM_START", "pin": pin,
                           "args": [str(value), "50"]})
        else:  # pull or analog
            if kind == "pull":
                events.append({"at": at, "op": "GPIO_SETUP", "pin": pin,
                               "args": ["in", value]})
            elif kind == "analog":
                events.append({"at": at, "op": "ANALOG_VOLTAGE", "pin": pin,
                               "args": [str(value)]})
            else:  # disp — value is a packed byte list (0x100 bit = command)
                events.append({"at": at, "op": "I2C_DISP", "pin": pin,
                               "args": [str(b) for b in value]})
    if len(events) > MAX_GPIO_EVENTS:
        tail_events: dict[int, dict] = {}
        for event in events[MAX_GPIO_EVENTS:]:
            tail_events[event["pin"]] = event
        events = events[:MAX_GPIO_EVENTS - len(tail_events)] + list(tail_events.values())
    return events


def run_qemu(
    image: bytes,
    chip: str,
    qemu_binary: pathlib.Path,
    seconds: int,
    workdir: pathlib.Path,
) -> tuple[str, int, list[dict]]:
    """Boot the image for a fixed window and return (UART output, exit code, pin events)."""
    _, machine = QEMU_MACHINES[chip]
    workdir.mkdir(parents=True, exist_ok=True)
    flash = workdir / "flash.bin"  # QEMU may write to its drive: never the original.
    flash.write_bytes(image)
    uart = workdir / "uart.log"  # the board's UART0 (QEMU stdout)
    diagnostics = workdir / "qemu.err"  # QEMU's own messages (stderr)
    share_dir = qemu_binary.parent.parent / "share" / "qemu"
    # An unknown chip gets no flag rather than a wrong one: a bad driver id
    # makes QEMU exit outright, which would turn a bootable board into a
    # silent "simulation failed". Keep the shipped behaviour instead and let
    # analyse_resets() report any real watchdog loop honestly.
    wdt_driver = WDT_DRIVER_IDS.get(chip)
    command = [
        "timeout", "-k", "2s", f"{seconds}s",
        str(qemu_binary),
        *(["-L", str(share_dir)] if share_dir.is_dir() else []),
        "-nographic", "-machine", machine, "-nic", "none",
        "-drive", f"file={flash},if=mtd,format=raw",
        *(["-global", f"driver={wdt_driver},property=wdt_disable,value=true"]
          if wdt_driver else []),
        "-no-reboot",
    ]
    with uart.open("wb") as out, diagnostics.open("wb") as err:
        completed = subprocess.run(command, stdout=out, stderr=err, check=False)
    text = uart.read_bytes().decode("utf-8", errors="replace").replace("\r", "")
    lines = [line for line in text.split("\n") if not line.startswith(QEMU_INFO_PREFIXES)]
    cleaned = "\n".join(lines)
    # A watchdog reboot loop reprints the boot banner every cycle; collapse those
    # duplicates into one readable block and surface the cause as data, so a
    # hanging sketch reports "reset N times (cause)" instead of scrolling noise.
    # Pin events are read from the collapsed text: the surviving first-boot output
    # and any real prints between resets still carry them.
    reset = analyse_resets(cleaned)
    panic = analyse_panic(cleaned)
    cleaned = collapse_reboot_banners(cleaned)[-OUTPUT_LIMIT:]
    return cleaned, completed.returncode, gpio_events_from_serial(cleaned), reset, panic


def boot_image(
    *,
    mode: str,
    fqbn: str,
    sketch_dir: pathlib.Path,
    merged_bin: pathlib.Path,
    seconds: int,
    work_root: pathlib.Path,
) -> dict:
    """Build the flash image, boot it and return the program_* result keys."""
    outcome: dict = {"program_runner": None, "program_stdout": "", "program_exit": None,
                     "program_error": None, "program_gpio": [], "program_panic": None}
    try:
        chip = chip_for_fqbn(fqbn)
        if chip not in QEMU_MACHINES:
            raise BootError(f"{chip} has no QEMU machine in {QEMU_RUNNER_NAME}; not booted")
        arch, _ = QEMU_MACHINES[chip]
        if mode == "espidf":
            image = bytearray(merged_bin.read_bytes())
            # An ESP-IDF project's own sdkconfig decides whether the core-dump
            # path is compiled in; this lane does not carry the app repo's
            # sdkconfig.defaults. Erase the partition the table reserves so a
            # guest that does check it reads "no dump" instead of aborting.
            blank_coredump_in_table(image, PARTITION_TABLE_OFFSET)
            image = bytes(image)
        else:
            image = arduino_flash_image(sketch_dir, chip)
        image = padded_flash(image)
        qemu_binary = fetch_qemu(arch, work_root / "qemu")
        missing = missing_shared_libraries(qemu_binary)
        if missing:
            raise BootError("QEMU shared libraries not installed: " + ", ".join(missing))
        text, code, pins, reset, panic = run_qemu(image, chip, qemu_binary, seconds, work_root / "run")
    except (BootError, OSError, subprocess.SubprocessError, KeyError) as error:
        outcome["program_error"] = str(error)
        return outcome
    outcome.update(program_runner=QEMU_RUNNER_NAME, program_stdout=text, program_exit=code,
                   program_gpio=pins)
    if reset is not None:
        outcome["program_reset"] = reset
    if panic is not None:
        # The transcript keeps the whole backtrace; this field lets the UI say
        # "the sketch crashed (IntegerDivideByZero)" instead of showing a board
        # that silently stopped responding.
        outcome["program_panic"] = {k: v for k, v in panic.items() if k != "index"}
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("arduino", "espidf"))
    parser.add_argument("--fqbn", required=True)
    parser.add_argument("--sketch-dir", type=pathlib.Path, default=pathlib.Path("/tmp/powerx-sketch"))
    parser.add_argument("--merged-bin", type=pathlib.Path, default=pathlib.Path("/tmp/powerx-merged.bin"))
    parser.add_argument("--seconds", type=int, default=int(os.environ.get("BOOT_SECONDS", "20")))
    parser.add_argument("--work-root", type=pathlib.Path, default=pathlib.Path("/tmp/powerx-qemu"))
    parser.add_argument("--out", type=pathlib.Path, default=pathlib.Path("/tmp/qemu-boot.json"))
    parser.add_argument(
        "--assemble-only",
        action="store_true",
        help="write the Arduino flash image to --merged-bin and exit; no QEMU run",
    )
    args = parser.parse_args(argv)
    if args.assemble_only:
        return write_merged_image(args.sketch_dir, args.fqbn, args.merged_bin)
    if args.mode is None:
        parser.error("--mode is required unless --assemble-only is given")
    if not 1 <= args.seconds <= 120:
        parser.error("--seconds must be between 1 and 120")
    outcome = boot_image(
        mode=args.mode,
        fqbn=args.fqbn,
        sketch_dir=args.sketch_dir,
        merged_bin=args.merged_bin,
        seconds=args.seconds,
        work_root=args.work_root,
    )
    args.out.write_text(json.dumps(outcome), encoding="utf-8")
    if outcome["program_error"]:
        print(f"QEMU boot skipped: {outcome['program_error']}", file=sys.stderr)
    else:
        print(outcome["program_stdout"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
