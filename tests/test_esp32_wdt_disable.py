"""The observation lane must not let an emulated watchdog reboot correct firmware.

Espressif's QEMU emulates the Timer Group watchdogs and leaves TG0 WDT armed at
reset (`espressif/esp-toolchain-docs`, qemu/esp32 -> "Disabling the watchdogs").
On a runner with no `-icount` throttle, guest time advances far faster than
wall-clock, so an ordinary blink-style sketch that blocks in `delay()` is reset
mid-window and the transcript opens with `rst:0x7 (TG0WDT_SYS_RESET)`.

That reset is not the sketch's fault, and it cannot be fixed from the sketch in
the way the symptom suggests: on ESP32 Arduino-core `yield()` is `vPortYield()`,
and `delay()` already blocks into the idle task that feeds the dog. A model (or
a user) reading the banner concludes "blocking loop starved the watchdog" and
rewrites working code -- four rebuilds deep -- to chase a fault that never
existed. The simulator reports what the board prints; a watchdog reprimand is
not program behaviour, so the dogs are switched off for this lane.
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import esp32_qemu_boot as qb  # noqa: E402


def _captured_command(monkeypatch, tmp_path, chip: str) -> list[str]:
    """Run run_qemu() against a stubbed subprocess and return its argv."""
    recorded: dict[str, object] = {}

    class _Completed:
        returncode = 124

    def fake_run(command, **kwargs):
        recorded["command"] = list(command)
        # Emulate a healthy bounded window: QEMU killed by `timeout`.
        (tmp_path / "uart.log").write_bytes(b"Traffic light started\n")
        return _Completed()

    monkeypatch.setattr(qb.subprocess, "run", fake_run)
    binary = tmp_path / "qemu-system-xtensa"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    qb.run_qemu(b"\xff" * 4096, chip, binary, 5, tmp_path / "work")
    return recorded["command"]  # type: ignore[return-value]


def test_every_bootable_chip_disables_the_tg_watchdogs(monkeypatch, tmp_path) -> None:
    for chip in qb.QEMU_MACHINES:
        command = _captured_command(monkeypatch, tmp_path, chip)
        globals_ = [value for flag, value in zip(command, command[1:]) if flag == "-global"]
        assert any("property=wdt_disable,value=true" in entry for entry in globals_), (
            f"{chip} still runs with the emulated watchdog armed"
        )


def test_driver_id_matches_the_chip_family_not_the_machine_name(monkeypatch, tmp_path) -> None:
    # ESP32-S3 shares the ESP32-C3 timer-group implementation, so its driver id
    # is timer.esp32c3.timg. Using the S3 name here makes QEMU refuse to start.
    classic = _captured_command(monkeypatch, tmp_path, "esp32")
    s3 = _captured_command(monkeypatch, tmp_path, "esp32s3")
    c3 = _captured_command(monkeypatch, tmp_path, "esp32c3")
    assert "driver=timer.esp32.timg,property=wdt_disable,value=true" in classic
    assert "driver=timer.esp32c3.timg,property=wdt_disable,value=true" in s3
    assert s3 != classic


def test_unknown_chip_fails_before_qemu_launches(monkeypatch, tmp_path) -> None:
    # run_qemu() indexes QEMU_MACHINES directly, so an unmapped chip raises here
    # rather than reaching the -global logic with a guessed driver id. Pin that:
    # a wrong -global value aborts QEMU at startup and would surface as an
    # unexplained "simulation failed" instead of this clear KeyError.
    import pytest

    def unexpected_run(command, **kwargs):
        raise AssertionError("QEMU must not be launched for an unmapped chip")

    monkeypatch.setattr(qb.subprocess, "run", unexpected_run)
    binary = tmp_path / "qemu-system-xtensa"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    with pytest.raises(KeyError):
        qb.run_qemu(b"\xff" * 4096, "esp32xx", binary, 5, tmp_path / "work")


def test_driver_map_covers_every_bootable_chip() -> None:
    assert set(qb.QEMU_MACHINES) <= set(qb.WDT_DRIVER_IDS)
    assert set(qb.WDT_DRIVER_IDS) <= set(qb.VARIANT_CHIPS.values())


def test_watchdog_flag_does_not_disturb_the_existing_launch_contract(monkeypatch,
                                                                     tmp_path) -> None:
    command = _captured_command(monkeypatch, tmp_path, "esp32")
    assert command[:4] == ["timeout", "-k", "2s", "5s"]
    assert "-nographic" in command and "-no-reboot" in command
    assert "-nic" in command and "none" in command
    flash_index = command.index("-drive")
    assert "if=mtd,format=raw" in command[flash_index + 1]
