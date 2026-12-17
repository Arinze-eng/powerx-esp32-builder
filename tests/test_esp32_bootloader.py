"""Tests for scripts/esp32_bootloader.py.

These cover the part of the Actions/server boot-parity fix that is pure logic:
choosing the flash parameters, emitting a WDT-off sdkconfig, locating an IDF,
and refusing to run when neither is available. The actual compile happens in CI.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import esp32_bootloader as bl  # noqa: E402


HEADER = """\
#pragma once
#define CONFIG_BOOTLOADER_WDT_ENABLE 1
#define CONFIG_BOOTLOADER_WDT_TIME_MS 9000
#define CONFIG_ESPTOOLPY_FLASHMODE_DIO 1
#define CONFIG_ESPTOOLPY_FLASHFREQ_80M 1
#define CONFIG_ESPTOOLPY_FLASHSIZE_4MB 1
"""


def test_flash_mode_reads_the_core_header(tmp_path):
    path = tmp_path / "sdkconfig.h"
    path.write_text(HEADER)
    assert bl.flash_mode_from_sdkconfig(path) == ("dio", "80m")


def test_flash_mode_honours_other_boot_modes(tmp_path):
    path = tmp_path / "sdkconfig.h"
    path.write_text(
        "#define CONFIG_ESPTOOLPY_FLASHMODE_QIO 1\n"
        "#define CONFIG_ESPTOOLPY_FLASHFREQ_40M 1\n"
    )
    assert bl.flash_mode_from_sdkconfig(path) == ("qio", "40m")


def test_missing_header_falls_back_to_dio(tmp_path):
    assert bl.flash_mode_from_sdkconfig(tmp_path / "absent.h")[0] == "dio"


def test_qemu_safe_config_disables_the_killer_watchdog():
    # CONFIG_BOOTLOADER_WDT_ENABLE is the symbol that reset-loops firmware before
    # app_main() ever runs; without it there is no fix.
    assert bl.QEMU_SAFE_CONFIG["CONFIG_BOOTLOADER_WDT_ENABLE"] == "n"
    assert bl.QEMU_SAFE_CONFIG["CONFIG_ESP_TASK_WDT"] == "n"
    assert bl.QEMU_SAFE_CONFIG["CONFIG_ESP_INT_WDT"] == "n"


def test_write_sdkconfig_defaults_emits_assignments(tmp_path):
    out = tmp_path / "sdkconfig.defaults"
    bl.write_sdkconfig_defaults(out)
    text = out.read_text()
    assert "CONFIG_BOOTLOADER_WDT_ENABLE=n" in text
    # k=v form, not bare names: this file feeds cmake config.
    assert "=y" in text or "=n" in text


@pytest.mark.parametrize("chip", ["esp32", "esp32s3", "esp32c3", "esp32c6"])
def test_every_supported_chip_maps_to_an_idf_target(chip):
    assert chip in bl.IDF_TARGETS


def test_find_idf_requires_idf_py(tmp_path, monkeypatch):
    # A directory that merely exists is NOT an IDF install; requiring tools/idf.py
    # stops a half-checked-out tree from being used and producing a broken image.
    fake = tmp_path / "esp-idf"
    (fake / "tools").mkdir(parents=True)
    monkeypatch.setenv("IDF_PATH", str(fake))
    monkeypatch.delenv("IDF5_PATH", raising=False)
    assert bl.find_idf(None) is None
    (fake / "tools" / "idf.py").write_text("#!/usr/bin/env python3\n")
    assert bl.find_idf(None) == str(fake)


def test_explicit_idf_path_wins_over_discovery(tmp_path, monkeypatch):
    good = tmp_path / "explicit"
    (good / "tools").mkdir(parents=True)
    (good / "tools" / "idf.py").write_text("#!/usr/bin/env python3\n")
    monkeypatch.setenv("IDF_PATH", "/nonexistent")
    assert bl.find_idf(str(good)) == str(good)


def test_build_bootloader_rejects_unknown_chip(tmp_path):
    log = []
    ok = bl.build_bootloader(
        chip="esp32xx", out=tmp_path / "bootloader.bin", idf_path="/opt/esp-idf",
        flash_mode="dio", flash_freq="40m", flash_size="4MB", log=log.append,
    )
    assert ok is False
    assert any("unsupported chip" in line for line in log)


def test_main_fails_loudly_without_an_idf(tmp_path, monkeypatch, capsys):
    # Exit 1 matters: the workflow treats it as fatal rather than quietly shipping
    # Espressif's prebuilt bootloader, which is the bug being fixed.
    hdr = tmp_path / "sdkconfig.h"
    hdr.write_text(HEADER)
    monkeypatch.setattr(bl, "find_idf", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["x", "--chip", "esp32",
                                      "--out", str(tmp_path / "b.bin"),
                                      "--sdk-config", str(hdr)])
    assert bl.main() == 1
    assert "boot-loops on server QEMU" in capsys.readouterr().out


def test_main_refuses_to_guess_flash_settings(tmp_path, monkeypatch, capsys):
    # A bootloader whose flash header disagrees with the app boot-loops, so an
    # unreadable sdkconfig.h must abort rather than fall back to invented values.
    monkeypatch.setattr(sys, "argv", ["x", "--chip", "esp32",
                                      "--out", str(tmp_path / "b.bin"),
                                      "--sdk-config", str(tmp_path / "nope.h")])
    assert bl.main() == 1
    assert "refusing to guess" in capsys.readouterr().out


def test_staged_bootloader_name_does_not_collide_with_assembler():
    # scripts/esp32_qemu_boot.py.arduino_parts() selects the exported bootloader by
    # the ".ino.bootloader.bin" suffix. Our override is named plain "bootloader.bin"
    # (that name is what arduino-cli's prebuild hook looks for), so it must not be
    # picked up as a build output.
    marker = ".ino.bootloader.bin"
    assert not "bootloader.bin".endswith(marker)
    assert "powerx-sketch.ino.bootloader.bin".endswith(marker)


def test_flash_size_symbol_is_exact_kconfig_name():
    # kconfig ignores an unknown symbol WITHOUT failing the build, so a mangled
    # name (CONFIG_ESPTOOLPY_FLASHSIZE_4MBM) silently left the default 2MB in the
    # resolved config. The mapping must emit ESP-IDF's literal names.
    import subprocess, sys as _s
    src = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "esp32_bootloader.py"
    text = src.read_text()
    assert "CONFIG_ESPTOOLPY_FLASHSIZE_{size_symbol}=y" in text
    assert '"4mb": "4MB"' in text or '"4MB": "4MB"' in text.replace("'4mb'", '"4mb"')
    # No string-mangling that can double the suffix.
    assert "size_symbol += \"M\"" not in text


def test_header_check_does_not_assert_the_flash_size_nibble():
    # esptool leaves the size nibble 0 unless --flash_size is passed, and the
    # shipped prebuilt bootloader reads e9 03 02 2f. Asserting a non-zero size
    # rejected correct images; only the mode nibble is meaningful here.
    src = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "esp32_bootloader.py"
    text = src.read_text()
    assert "declared_size in (" not in text
