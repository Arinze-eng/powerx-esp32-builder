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
import socket
import struct
import subprocess
import time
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

# ── GPIO capture ────────────────────────────────────────────────────────────
# The browser has no QEMU of its own on this lane, so a sketch's pin writes have
# to be recorded here or every LED on the canvas stays dark while the serial
# monitor happily prints "LED ON". Espressif QEMU models the GPIO block as plain
# MMIO (hw/gpio/esp32.c attaches it at DR_REG_GPIO_BASE), so the monitor's `xp`
# command reads the live output register without patching the emulator.
#
# Register offsets within the GPIO block, identical across the supported chips
# (TRM: GPIO_OUT_REG is base+0x04, GPIO_ENABLE_REG is base+0x2c). Only bit n of
# OUT_W1TS/OUT_W1TC touches pin n, so polling OUT_REG alone cannot miss an edge
# that lands between two samples: each sample is the complete pin state.
GPIO_REGISTER_OFFSETS = {
    "esp32":   0x3FF44000,
    "esp32s2": 0x3F000000,
    "esp32s3": 0x60004000,
    "esp32c3": 0x60030000,
    "esp32c6": 0x60003000,
    "esp32h2": 0x60003000,
}
GPIO_OUT_OFFSET = 0x04
GPIO_ENABLE_OFFSET = 0x2C
# Pins above 31 live in OUT1_REG. Reading only the low word would silently drop
# an LED on GPIO33..35, which the classic ESP32 exposes on some boards.
GPIO_OUT1_OFFSET = 0x18C
GPIO_ENABLE1_OFFSET = 0x218
# A blink loop toggles far faster than a person can watch, and the artifact is a
# JSON string. Cap the recorded edges; the tail matters most because it is the
# level the program actually leaves the board in.
GPIO_MAX_EVENTS = 400
# Samples per second. 20 Hz resolves a 500 ms blink cleanly and keeps the monitor
# round-trips negligible next to a 20 s boot window.
GPIO_SAMPLE_HZ = 20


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


_HEX_WORD = re.compile(r"0x([0-9a-fA-F]{1,8})")


def parse_monitor_words(reply: str, want: int) -> list[int] | None:
    """The `want` little-endian words QEMU's `xp` reply reports, or None.

    A monitor reply looks like `0000003ff44004: 0x00000004`, i.e. the address it
    read followed by one hex word per unit. Anything that does not carry the
    requested count is treated as unreadable rather than guessed at: a truncated
    reply would otherwise record a wrong pin level.
    """
    body = reply.split(":", 1)[-1] if ":" in reply else reply
    words = [int(m.group(1), 16) for m in _HEX_WORD.finditer(body)]
    return words if len(words) >= want else None


def gpio_levels_from(out_low: int, out_high: int, enable_low: int, enable_high: int) -> dict[int, bool]:
    """Pin levels the guest drives high, from the OUT/ENABLE register pair.

    A pin only counts as driven when its output-enable bit is set; an input pin
    reads whatever the pull resistor says and must not light an LED.
    """
    levels: dict[int, bool] = {}
    for base, out, enable in ((0, out_low, enable_low), (32, out_high, enable_high)):
        driven = out & enable
        for bit in range(32):
            pin = base + bit
            if pin >= 40:
                break
            levels[pin] = bool(driven >> bit & 1)
    return levels


def gpio_events_from_samples(samples: list[tuple[float, dict[int, bool]]]) -> list[dict]:
    """Collapse polled pin states into the `program_gpio` edge list the browser replays.

    The shape matches the Raspberry Pi builder's events (`at` seconds, `op`,
    `pin`, `args`) so `piPinReplay.ts` consumes ESP32 runs unchanged. Only changes
    are emitted: a steady HIGH for 20 s is one event, not four hundred.
    """
    events: list[dict] = []
    previous: dict[int, bool] = {}
    for at, levels in samples:
        for pin in sorted(levels):
            level = levels[pin]
            # Only report a pin once it has been driven, so the sketch's own
            # setup() produces the first edge instead of a phantom LOW.
            if pin in previous and previous[pin] == level:
                continue
            previous[pin] = level
            events.append({"at": round(at, 3), "op": "GPIO", "pin": pin,
                           "args": ["1" if level else "0"]})
    if len(events) > GPIO_MAX_EVENTS:
        # Keep the head so the blink pattern is visible, and the final edge of
        # every pin so the board rests in the state the program left it in.
        tail: dict[int, dict] = {}
        for event in events[GPIO_MAX_EVENTS:]:
            tail[event["pin"]] = event
        events = events[:GPIO_MAX_EVENTS - len(tail)] + list(tail.values())
    return events


class QemuMonitor:
    """Minimal HMP client over QEMU's unix-socket monitor.

    Used only to poll the GPIO registers while the guest runs. Every failure here
    degrades to "no pin data" — the UART capture is the primary product and must
    not depend on the monitor being reachable or speaking a known dialect.
    """

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.sock: socket.socket | None = None

    def __enter__(self):
        try:
            self.sock = socket.create_connection(str(self.path), timeout=5.0)
        except OSError:
            self.sock = None
            return self
        try:
            self._drain()
        except OSError:
            self.sock = None
        return self

    def __exit__(self, *_exc):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        return False

    @property
    def usable(self) -> bool:
        return self.sock is not None

    def _drain(self) -> str:
        """Read until the monitor pauses, which means it finished a reply."""
        assert self.sock is not None
        chunks: list[str] = []
        while True:
            try:
                data = self.sock.recv(4096)
            except OSError:
                raise
            if not data:
                break
            chunks.append(data.decode("utf-8", errors="replace"))
            if chunks[-1].endswith("(qemu)") or chunks[-1].endswith("\n"):
                # Give a split reply one more short chance, then stop.
                self.sock.settimeout(0.25)
                try:
                    extra = self.sock.recv(4096)
                except OSError:
                    extra = b""
                if extra:
                    chunks.append(extra.decode("utf-8", errors="replace"))
                    continue
                break
        return "".join(chunks)

    def command(self, line: str) -> str | None:
        if self.sock is None:
            return None
        try:
            self.sock.sendall((line + "\n").encode())
            return self._drain()
        except OSError:
            self.sock = None
            return None


def poll_gpio_samples(
    monitor: QemuMonitor,
    chip: str,
    started: float,
    limit: float,
) -> list[tuple[float, dict[int, bool]]]:
    """Sample the GPIO output registers until `limit` seconds after boot began."""
    base = GPIO_REGISTER_OFFSETS.get(chip)
    if base is None or not monitor.usable:
        return []
    interval = 1.0 / GPIO_SAMPLE_HZ
    samples: list[tuple[float, dict[int, bool]]] = []
    while True:
        now = time.monotonic() - started
        if now >= limit:
            break
        remaining = min(interval, limit - now)
        time.sleep(max(0.0, remaining))
        reply = monitor.command(f"xp /2xw {base + GPIO_OUT_OFFSET:#x}")
        words = parse_monitor_words(reply, 2) if reply else None
        if words is None:
            break
        en_reply = monitor.command(f"xp /2xw {base + GPIO_ENABLE_OFFSET:#x}")
        en_words = parse_monitor_words(en_reply, 2) if en_reply else None
        if en_words is None:
            break
        samples.append((now, gpio_levels_from(words[0], words[1], en_words[0], en_words[1])))
    return samples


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
    # `-nographic` routes UART0 to stdout and muxes the monitor onto it too, which
    # would corrupt the serial capture. Redirecting the monitor to its own socket
    # keeps stdout purely the board's output and still lets GPIO be polled.
    monitor_path = workdir / "monitor.sock"
    if monitor_path.exists():
        monitor_path.unlink()
    command = [
        "timeout", "-k", "2s", f"{seconds}s",
        str(qemu_binary),
        *(["-L", str(share_dir)] if share_dir.is_dir() else []),
        "-nographic", "-machine", machine, "-nic", "none",
        "-drive", f"file={flash},if=mtd,format=raw",
        "-no-reboot",
        "-monitor", f"unix:{monitor_path},server,nowait",
    ]
    started = time.monotonic()
    with uart.open("wb") as out, diagnostics.open("wb") as err:
        completed = subprocess.Popen(command, stdout=out, stderr=err)
        # QEMU creates the socket during machine init; wait briefly for it.
        monitor = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if monitor_path.exists():
                monitor = QemuMonitor(monitor_path)
                if monitor.usable:
                    break
                monitor.__exit__(None, None, None)
            time.sleep(0.25)
        samples: list[tuple[float, dict[int, bool]]] = []
        if monitor is not None and monitor.usable:
            try:
                samples = poll_gpio_samples(monitor, chip, started, float(seconds))
            finally:
                monitor.__exit__(None, None, None)
        elif monitor is None:
            monitor = QemuMonitor(monitor_path)
            monitor.__exit__(None, None, None)
        try:
            completed.wait(timeout=seconds + 30)
        except subprocess.TimeoutExpired:
            completed.kill()
            completed.wait()
    text = uart.read_bytes().decode("utf-8", errors="replace").replace("\r", "")
    lines = [line for line in text.split("\n") if not line.startswith(QEMU_INFO_PREFIXES)]
    return "\n".join(lines)[-OUTPUT_LIMIT:], completed.returncode, gpio_events_from_samples(samples)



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
                     "program_error": None, "program_gpio": []}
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
        text, code, pins = run_qemu(image, chip, qemu_binary, seconds, work_root / "run")
    except (BootError, OSError, subprocess.SubprocessError, KeyError) as error:
        outcome["program_error"] = str(error)
        return outcome
    outcome.update(program_runner=QEMU_RUNNER_NAME, program_stdout=text, program_exit=code,
                   program_gpio=pins)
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
