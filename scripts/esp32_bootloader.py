#!/usr/bin/env python3
"""Build a QEMU-safe second-stage bootloader and stage it for arduino-cli.

Why this exists
---------------
arduino-esp32 does NOT compile ESP-IDF from source. `platform.txt`'s prebuild
hook converts a PREBUILT ELF into bootloader.bin::

    [ -f "{build.source.path}/bootloader.bin" ] && cp -f ... \
      || ( [ -f "{build.variant.path}/{build.custom_bootloader}.bin" ] && cp ... \
           || esptool elf2image ... "{compiler.sdk.path}/bin/bootloader_{build.boot}_{build.boot_freq}.elf" )

The fallback ELF is Espressif's machine code, compiled with
``CONFIG_BOOTLOADER_WDT_ENABLE 1`` / ``CONFIG_BOOTLOADER_WDT_TIME_MS 9000``
(verified in esp32-2.0.17 `tools/sdk/esp32/dio_qspi/include/sdkconfig.h:25`).
That watchdog fires *before* app_main(), so no runtime patch and no
`--build-property -D...` can intercept it: the header only steers what gets
compiled, and the bootloader is already compiled. It is the reason firmware
built on Actions reset-loops on the server's QEMU with ``rst:0x7
(TG0WDT_SYS_RESET)`` while the identical sketch built by the server runs fine —
the server lane builds the bootloader from source via
`esp-idf-template/sdkconfig.defaults`, which turns the WDT off.

The first clause of that hook is the fix: **arduino-cli honours a
`bootloader.bin` placed in the sketch directory**, and never reaches the
prebuilt ELF when it is there. So we build the bootloader ourselves, from the
same IDF the core was cut from, with the same options the server uses, and drop
the result next to the sketch. Both lanes then emit a bootloader with matching
runtime contracts, without touching Espressif's binaries or maintaining a
second compiler.

We deliberately do NOT binary-patch the shipped ELF: locating and NOP-ing the
WDT sequence per chip/mode is fragile and breaks on every core bump. Nor do we
rely on the sdkconfig.h edit alone (`esp32_patch_core.py`), which fixes the
app-level watchdogs but is powerless against this file.

Usage
-----
    python3 scripts/esp32_bootloader.py \
        --chip esp32 \
        --sdk-config <core>/tools/sdk/esp32/dio_qspi/include/sdkconfig.h \
        --out /tmp/powerx-sketch/bootloader.bin \
        [--idf-path /opt/esp-idf] [--flash-mode dio] [--flash-freq 40m] \
        [--flash-size 4MB]

Exit codes: 0 = bootloader staged; 1 = could not build/stage (the caller must
treat this as fatal, because silently falling back re-introduces the boot loop).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

# The sdkconfig knobs that make a bootloader survive an emulator. Mirrors
# backend/app/services/esp-idf-template/sdkconfig.defaults in the PowerX repo:
# keep the two in sync, they exist to produce the same contract.
QEMU_SAFE_CONFIG = {
    # THE KILLER: 9000 ms hardware watchdog armed before app_main().
    "CONFIG_BOOTLOADER_WDT_ENABLE": "n",
    # QEMU timing is not wall-clock; a blocked loop() must not be reset.
    "CONFIG_ESP_TASK_WDT": "n",
    "CONFIG_ESP_INT_WDT": "n",
    # No supply can sag in an emulator.
    "CONFIG_ESP_BROWNOUT_DET": "n",
    # Print a fault once and halt rather than burying the cause under banners.
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_HALT": "y",
    "CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT": "n",
    # The merged image leaves the coredump partition erased; its init aborts.
    "CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH": "n",
    # Minimal logging: faster boots, less noise ahead of the app's own output.
    "CONFIG_BOOTLOADER_LOG_LEVEL_NONE": "y",
}

# Flash settings are NOT ours to choose. The bootloader header carries the flash
# mode/frequency the SPI attach runs at and must agree with what the partitions
# and app were built for. Forcing the server's DIO/40MHz here produced a
# bootloader whose header disagreed with the rest of the image and the guest
# reset-looped immediately (prebuilt byte3=0x2f vs forced-40m byte3=0x10). So we
# pass the core's own values through unchanged: the ONLY thing this script
# changes about the bootloader is the watchdog.

# Chip -> the IDF target name used by idf.py set-target.
IDF_TARGETS = {
    "esp32": "esp32",
    "esp32s2": "esp32s2",
    "esp32s3": "esp32s3",
    "esp32c2": "esp32c2",
    "esp32c3": "esp32c3",
    "esp32c6": "esp32c6",
    "esp32h2": "esp32h2",
}


def flash_mode_from_sdkconfig(sdk_config: pathlib.Path) -> tuple[str, str]:
    """(boot mode, boot freq) baked into the core's sdkconfig.h.

    Used only as a *fallback*. The parity target is the SERVER's choice, not the
    core's: `esp-idf-template/sdkconfig.defaults` pins DIO + 40 MHz because that
    is what the `esp32-picsimlab` QEMU machine is proven with, while the core
    defaults to DIO + 80 MHz (`CONFIG_ESPTOOLPY_FLASHFREQ_80M`). Matching the
    core would keep a second divergence between the lanes. The caller passes the
    server values explicitly; this function only answers "what did the header
    say" when nothing better is known.
    """
    mode, freq = "dio", "40m"
    try:
        text = sdk_config.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return mode, freq
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[0] != "#define":
            continue
        if parts[1] == "CONFIG_ESPTOOLPY_FLASHMODE_QIO":
            mode = "qio"
        elif parts[1] == "CONFIG_ESPTOOLPY_FLASHMODE_QOUT":
            mode = "qout"
        elif parts[1] == "CONFIG_ESPTOOLPY_FLASHMODE_DIO":
            mode = "dio"
        elif parts[1] == "CONFIG_ESPTOOLPY_FLASHMODE_DOUT":
            mode = "dout"
        elif parts[1].startswith("CONFIG_ESPTOOLPY_FLASHFREQ_"):
            # CONFIG_ESPTOOLPY_FLASHFREQ_80M -> 80m
            freq = parts[1].rsplit("_", 1)[1].lower()
    return mode, freq


def write_sdkconfig_defaults(path: pathlib.Path) -> None:
    lines = ["# Generated by scripts/esp32_bootloader.py -- QEMU-safe bootloader"]
    lines += [f"{key}={value}" for key, value in sorted(QEMU_SAFE_CONFIG.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run(cmd: list[str], cwd: pathlib.Path, env: dict[str, str], log) -> int:
    printable = " ".join(cmd)
    log(f"[bootloader] $ {printable}")
    proc = subprocess.run(
        cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    if proc.returncode != 0:
        tail = (proc.stdout or "").strip().splitlines()[-40:]
        log("[bootloader] command failed:\n" + "\n".join(tail))
    return proc.returncode


def find_idf(explicit: str | None) -> str | None:
    """An ESP-IDF checkout usable for building the bootloader.

    Order: the caller's argument, then IDF_PATH, then the locations each lane
    actually installs to. /tmp/esp-idf is where this repo's own "Setup ESP-IDF"
    workflow step clones it; /opt/esp-idf and /opt/esp-idf-v5 are what the
    published toolchain image and the server container use. A directory only
    counts when tools/idf.py exists, so a half-checked-out tree cannot be used
    and produce a subtly broken image.
    """
    candidates = []
    if explicit:
        candidates.append(explicit)
    candidates.append(os.environ.get("IDF_PATH", ""))
    candidates += [
        "/tmp/esp-idf",          # this repo's Setup ESP-IDF step
        "/opt/esp-idf",          # toolchain image / server container
        "/opt/esp-idf-v5",
        os.path.expanduser("~/esp-idf"),
    ]
    for cand in candidates:
        if cand and pathlib.Path(cand, "tools", "idf.py").is_file():
            return cand
    return None


def build_bootloader(
    *,
    chip: str,
    out: pathlib.Path,
    idf_path: str,
    flash_mode: str,
    flash_freq: str,
    flash_size: str,
    log,
) -> bool:
    """Compile the bootloader component alone and copy it to `out`."""
    target = IDF_TARGETS.get(chip.lower())
    if not target:
        log(f"[bootloader] unsupported chip {chip!r}")
        return False

    # Absolute: idf.py and ninja both run with cwd set inside the build tree, so a
    # relative --idf-path would resolve against that directory and vanish.
    idf_root = pathlib.Path(idf_path).expanduser().resolve()
    out = pathlib.Path(out).expanduser().resolve()
    idf_py = idf_root / "tools" / "idf.py"
    if not idf_py.is_file():
        log(f"[bootloader] {idf_py} not found")
        return False

    work = out.parent / f".bootloader-build-{target}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    project = work / "project"
    project.mkdir(parents=True, exist_ok=True)

    # A project whose only component IS the bootloader: idf.py builds
    # build/bootloader/bootloader.bin as part of any configure+build, and the
    # main component here is an empty stub so nothing else gets compiled.
    (project / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.16)\n"
        "include($ENV{IDF_PATH}/tools/cmake/project.cmake)\n"
        "project(powerx_bootloader)\n",
        encoding="utf-8",
    )
    main = project / "main"
    main.mkdir(exist_ok=True)
    (main / "CMakeLists.txt").write_text(
        'idf_component_register(SRCS "stub.c" INCLUDE_DIRS ".")\n', encoding="utf-8"
    )
    (main / "stub.c").write_text("void app_main(void) {}\n", encoding="utf-8")
    # Kconfig choice symbols are spelled exactly as ESP-IDF declares them, and a
    # wrong name is silently ignored (kconfig then keeps its own default and the
    # build still "succeeds"). Verified against v5.2's esptool_py/Kconfig.projbuild:
    #   ESPTOOLPY_FLASHSIZE_{1MB,2MB,4MB,8MB,16MB,32MB,64MB,128MB}
    # plus ESPTOOLPY_FLASHSIZE_{256K,512K}. Note there is NO "_4M" and no bare
    # "_4": appending an M to an already-MB-terminated value produced
    # CONFIG_ESPTOOLPY_FLASHSIZE_4MBM, which kconfig dropped, leaving 2MB in the
    # header and QEMU refusing to boot. Map explicitly instead of string-mangling.
    FLASH_SIZE_SYMBOLS = {
        "256k": "256K", "512k": "512K",
        "1m": "1MB", "2m": "2MB", "4m": "4MB", "8m": "8MB",
        "16m": "16MB", "32m": "32MB", "64m": "64MB", "128m": "128MB",
        "1mb": "1MB", "2mb": "2MB", "4mb": "4MB", "8mb": "8MB",
        "16mb": "16MB", "32mb": "32MB", "64mb": "64MB", "128mb": "128MB",
    }
    size_symbol = FLASH_SIZE_SYMBOLS.get(flash_size.strip().lower())
    if size_symbol is None:
        log(f"[bootloader] unrecognised flash size {flash_size!r}; not emitting a "
            "FLASHSIZE symbol rather than guessing one kconfig will ignore")
        return False
    defaults = [
        f"CONFIG_IDF_TARGET=\"{target}\"",
        f"CONFIG_ESPTOOLPY_FLASHMODE_{flash_mode.upper()}=y",
        f"CONFIG_ESPTOOLPY_FLASHFREQ_{flash_freq.upper()}=y",
        f"CONFIG_ESPTOOLPY_FLASHSIZE_{size_symbol}=y",
        # The bootloader must agree with the app about the chip's flash size or
        # the ROM rejects the image; keep detection on as the core has it.
        "CONFIG_ESPTOOLPY_FLASHSIZE_DETECT=y",
    ]
    defaults += [f"{k}={v}" for k, v in sorted(QEMU_SAFE_CONFIG.items())]
    (project / "sdkconfig.defaults").write_text("\n".join(defaults) + "\n", encoding="utf-8")

    env = dict(os.environ)
    env["IDF_PATH"] = str(idf_root)
    export_sh = idf_root / "export.sh"
    if export_sh.is_file():
        probe = subprocess.run(
            ["bash", "-lc", f"source {shlex.quote(str(export_sh))} >/dev/null 2>&1 && env"],
            capture_output=True, text=True,
        )
        if probe.returncode == 0:
            for line in probe.stdout.splitlines():
                if "=" in line:
                    key, _, value = line.partition("=")
                    env[key] = value
        else:
            log("[bootloader] export.sh failed; using ambient PATH")

    ninja = ["ninja"]
    build_dir = project / "build"
    rc = _run(
        ["python3", str(idf_py), "-D", f"IDF_TARGET={target}", "reconfigure"],
        project, env, log,
    )
    if rc != 0:
        return False
    # Only the bootloader matters; skipping the app saves most of the build.
    bootloader_bin = build_dir / "bootloader" / "bootloader.bin"
    rc = _run(ninja + ["bootloader"], build_dir, env, log)
    if rc != 0 or not bootloader_bin.is_file():
        return False

    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bootloader_bin, out)

    # Verify what we produced rather than trusting sdkconfig.defaults: kconfig drops
    # an unknown symbol without failing the build, so a typo looks like a success.
    # Only assert what is genuinely encoded here. In esp_image_header_t byte 2 holds
    # the flash MODE in its low nibble; the high nibble is the size but esptool
    # writes 0 there unless --flash_size is passed (the bootloader is flashed at a
    # fixed offset and detects the chip's size at runtime), so the shipped prebuilt
    # reads e9 03 02 2f and a correct source-built one reads e9 04 02 2f -- identical
    # except segment count. Asserting a non-zero size nibble rejects GOOD images,
    # which an earlier revision of this check did.
    data = out.read_bytes()
    if not data or data[0] != 0xE9:
        log(f"[bootloader] staged file has no image magic (got {data[:1].hex()!r})")
        return False
    declared_mode = {0: "qio", 1: "qout", 2: "dio", 3: "dout"}.get(data[2] & 0xF)
    log(f"[bootloader] header: segments={data[1]} mode={declared_mode} "
        f"raw={data[:4].hex()}")
    if declared_mode != flash_mode.lower():
        log(f"[bootloader] flash mode mismatch: asked {flash_mode}, got {declared_mode}")
        return False

    log(f"[bootloader] staged {out} ({len(data)} bytes, mode={declared_mode}, wdt=off)")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chip", required=True, help="esp32 | esp32s3 | esp32c3 ...")
    parser.add_argument("--out", required=True, type=pathlib.Path,
                        help="where to write bootloader.bin (must be the sketch dir)")
    parser.add_argument("--sdk-config", type=pathlib.Path, default=None,
                        help="core sdkconfig.h, to match its flash mode/frequency")
    parser.add_argument("--idf-path", default=None, help="ESP-IDF checkout root")
    parser.add_argument("--flash-mode", default=None)
    parser.add_argument("--flash-freq", default=None)
    parser.add_argument("--flash-size", default="4MB")
    args = parser.parse_args(argv)

    def log(msg: str) -> None:
        print(msg, flush=True)

    # Read the core's own flash configuration and pass it through untouched. If we
    # cannot read it we must NOT invent one: a bootloader whose header disagrees
    # with the app's reset-loops in QEMU, which is the very bug being fixed.
    if not args.sdk_config or not args.sdk_config.is_file():
        log(f"[bootloader] cannot read {args.sdk_config}; refusing to guess the "
            "flash mode/frequency (a mismatched bootloader boot-loops)")
        return 1
    hdr_mode, hdr_freq = flash_mode_from_sdkconfig(args.sdk_config)
    mode = args.flash_mode or hdr_mode
    freq = args.flash_freq or hdr_freq
    log(f"[bootloader] core header says mode={hdr_mode} freq={hdr_freq}; "
        f"building with mode={mode} freq={freq}")

    idf_path = find_idf(args.idf_path)
    if not idf_path:
        log("[bootloader] no ESP-IDF found; cannot rebuild the bootloader.\n"
            "[bootloader] WITHOUT this the firmware keeps Espressif's prebuilt "
            "bootloader and its 9 s watchdog, which boot-loops on server QEMU.")
        return 1

    ok = build_bootloader(
        chip=args.chip, out=args.out, idf_path=idf_path,
        flash_mode=mode, flash_freq=freq, flash_size=args.flash_size, log=log,
    )
    report = {"ok": ok, "chip": args.chip, "idf_path": idf_path,
              "flash_mode": mode, "flash_freq": freq,
              "flash_size": args.flash_size, "bootloader_wdt": "disabled"}
    log("[bootloader] " + json.dumps(report))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
