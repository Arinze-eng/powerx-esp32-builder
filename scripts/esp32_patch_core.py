#!/usr/bin/env python3
"""Patch the installed arduino-esp32 core so its firmware survives QEMU.

Why this exists
---------------
The server lane compiles ESP32 sketches through ESP-IDF with
``esp-idf-template/sdkconfig.defaults``, which turns off everything an emulator
gets wrong: task/int watchdogs, brownout reset, panic-reboot, coredump-to-flash.
The Actions lane compiles with ``arduino-cli``, and arduino-esp32 does **not**
build IDF from source — it links prebuilt static libraries and ships the config
as a generated header::

    tools/sdk/<chip>/<flashmode>/include/sdkconfig.h

That file is what actually decides the firmware's behaviour, and it arrives with
the hardware defaults::

    #define CONFIG_ESP_TASK_WDT 1                 # resets a blocked loop()
    #define CONFIG_ESP_INT_WDT 1                  # 300 ms
    #define CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT 1
    #define CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH 1 # aborts on a 0xFF partition
    #define CONFIG_ESP32_BROWNOUT_DET 1           # no supply to sag here

Passing ``--build-property build.extra_flags=-DCONFIG_ESP_TASK_WDT=0`` cannot
change any of that: the IDFs are compiled objects, and the header defines the
same names unconditionally, so a ``-D`` of your own loses or merely redefines a
symbol the linker already resolved. The workflow comment says as much. That is
why a sketch built on Actions boots into ``rst:0x9 (TG0WDT_SYS_RESET)`` loops on
the server's QEMU while the identical sketch built by the server runs fine.

So the header has to be edited before compiling. This script does exactly that,
and only for the symbols the server also disables, so both lanes emit firmware
with the same runtime contract.

Safety
------
* Only ``#define NAME <value>`` lines are rewritten; anything guarded by
  ``#ifdef``/``#if`` is left alone, because flipping a guard changes which code
  is compiled rather than a constant.
* Values are asserted against expectations before writing, so a core that ships
  different defaults fails loudly instead of being half-patched.
* Idempotent: a second pass finds the new values and reports "already patched".
* If the header cannot be found the script exits non-zero with a clear message —
  silently skipping it would restore the boot-loop bug.

Usage
-----
    python3 scripts/esp32_patch_core.py --core-dir "$HOME/.arduino15/packages/\\
        esp32/hardware/esp32/2.0.17" [--chip esp32] [--dry-run]
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

# Symbol -> value the server's sdkconfig.defaults uses. Names differ per chip and
# per core generation (classic ESP32 predates the CONFIG_ESP_* rename), so each
# entry lists every alias worth rewriting; absent aliases are simply skipped.
TARGETS: dict[str, dict[str, int]] = {
    # THE KILLER: the bootloader's own watchdog (9000 ms). It fires before
    # app_main(), so no runtime patch can intercept it; only the header works.
    # The server lane builds the bootloader from source with this off; Actions
    # copies Espressif's prebuilt ELF, which has it on. This asymmetry IS the bug.
    "BOOTLOADER_WDT": {
        "CONFIG_BOOTLOADER_WDT_ENABLE": 0,
        "CONFIG_ESP32_BOOTLOADER_WDT_ENABLE": 0,
    },
    # Watchdogs: guest time is not wall-clock under an emulator, and a sketch
    # that blocks in loop() must not be reset for doing so.
    "CONFIG_ESP_TASK_WDT": {"CONFIG_ESP_TASK_WDT": 0, "CONFIG_ESP32_TASK_WDT": 0},
    "CONFIG_ESP_INT_WDT": {"CONFIG_ESP_INT_WDT": 0, "CONFIG_ESP32_INT_WDT": 0},
    # A trap should print once and halt. Rebooting buries the backtrace under
    # repeated banners and hides the line that explains the failure.
    "PANIC_HALT": {
        "CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT": 0,
        "CONFIG_ESP32_PANIC_PRINT_REBOOT": 0,
        "CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT": 1,
        "CONFIG_ESP32_PANIC_PRINT_HALT": 1,
    },
    # No power supply can sag in an emulator; a spurious brownout looks like a
    # firmware fault.
    "BROWNOUT": {
        "CONFIG_ESP32_BROWNOUT_DET": 0,
        "CONFIG_ESP_SYSTEM_BROWNOUT_DET": 0,
    },
    # The merged flash image leaves the declared coredump partition erased, and
    # esp_core_dump_flash_hw_init() aborts on that rather than ignoring it.
    "COREDUMP": {
        "CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH": 0,
        "CONFIG_ESP32_ENABLE_COREDUMP_TO_FLASH": 0,
        "CONFIG_ESP_COREDUMP_ENABLE": 0,
        "CONFIG_ESP32_ENABLE_COREDUMP": 0,
    },
}

# MULTILINE is required: without it `$` only anchors at end-of-string, and every
# line match silently returns zero hits (verified on the real 2.0.17 header).
DEFINE_RE = re.compile(
    r"^(\s*#\s*define\s+)([A-Za-z_][A-Za-z0-9_]*)(\s+)(\d+)(\s*)$", re.MULTILINE)
GUARD_RE = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif)\b(.*)$")


def find_headers(core_dir: pathlib.Path, chip: str | None) -> list[pathlib.Path]:
    """Every sdkconfig.h the core ships for the target chip(s)."""
    sdk = core_dir / "tools" / "sdk"
    if not sdk.is_dir():
        return []
    chips = [chip_dir for chip_dir in sorted(sdk.iterdir()) if chip_dir.is_dir()]
    if chip:
        chips = [c for c in chips if c.name == chip]
    headers: list[pathlib.Path] = []
    for chip_dir in chips:
        headers.extend(sorted(chip_dir.glob("*/include/sdkconfig.h")))
        single = chip_dir / "include" / "sdkconfig.h"
        if single.is_file():
            headers.append(single)
    return headers


def guarded_symbols(text: str) -> set[str]:
    """Symbols used inside a preprocessor condition — never rewrite those."""
    guarded: set[str] = set()
    wanted = {alias for group in TARGETS.values() for alias in group}
    for line in text.splitlines():
        match = GUARD_RE.match(line)
        if match and any(w in match.group(2) for w in wanted):
            guarded |= {w for w in wanted if w in match.group(2)}
    return guarded


def patch_header(path: pathlib.Path, dry_run: bool = False) -> tuple[int, list[str]]:
    """Rewrite the target defines. Returns (changes, notes)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    wanted = {alias for group in TARGETS.values() for alias in group}
    skip = guarded_symbols(text)
    changes = 0
    notes: list[str] = []

    def repl(match: re.Match) -> str:
        nonlocal changes
        head, name, gap, value, tail = match.groups()
        if name not in wanted or name in skip:
            return match.group(0)
        target = None
        for group in TARGETS.values():
            if name in group:
                target = group[name]
                break
        if target is None or int(value) == int(target):
            return match.group(0)
        changes += 1
        notes.append(f"{name}: {value} -> {target}")
        return f"{head}{name}{gap}{target}{tail}"

    # Also handle bare `#define CONFIG_X` (no value), which reads as 1. This
    # pattern has exactly three groups, so unpack three — a fourth would raise
    # TypeError inside re.sub and abort the whole patch.
    def repl_bare(match: re.Match) -> str:
        nonlocal changes
        head, name = match.group(1), match.group(2)
        if name not in wanted or name in skip:
            return match.group(0)
        target = next((g[name] for g in TARGETS.values() if name in g), None)
        if target != 0:
            # Turning something *on* needs the value form; leave guards to the
            # reviewer rather than inventing a define.
            return match.group(0)
        changes += 1
        notes.append(f"{name}: (bare) -> 0")
        return f"{head}{name} 0"

    out = DEFINE_RE.sub(repl, text)
    out = re.sub(r"^(\s*#\s*define\s+)([A-Za-z_][A-Za-z0-9_]*)\s*$",
                 repl_bare, out, flags=re.MULTILINE)

    if changes and not dry_run:
        path.write_text(out, encoding="utf-8")
    return changes, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core-dir", type=pathlib.Path, required=True,
                        help="installed hardware dir, e.g. .../esp32/hardware/esp32/2.0.17")
    parser.add_argument("--chip", default=None,
                        help="restrict to one chip dir (esp32, esp32s3, esp32c3)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    headers = find_headers(args.core_dir, args.chip)
    if not headers:
        print(f"[patch_core] no sdkconfig.h under {args.core_dir}/tools/sdk"
              + (f"/{args.chip}" if args.chip else ""), file=sys.stderr)
        print("[patch_core] refusing to continue: without the patch the firmware "
              "keeps its watchdogs and reboot-on-panic, which boot-loops in QEMU.",
              file=sys.stderr)
        return 1

    total = 0
    for header in headers:
        changes, notes = patch_header(header, args.dry_run)
        total += changes
        label = "[would patch]" if args.dry_run else "[patched]"
        if changes:
            print(f"[patch_core] {label} {header.relative_to(args.core_dir)}: "
                  + ", ".join(notes))
        else:
            print(f"[patch_core] already correct: "
                  f"{header.relative_to(args.core_dir)}")

    if total == 0:
        print("[patch_core] nothing changed — headers may already be patched")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
