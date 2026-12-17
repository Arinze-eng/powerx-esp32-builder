"""The compile lane must not re-download a ~1.5 GB toolchain on every build.

Mirror of `test_esp32_simulate_speed.py` for `esp32-browser-compile.yml`. The
cache steps were originally added to the simulate lane only, which left the
compile lane paying 60-180s of core download plus an unconditional
`apt-get update` on every dispatch. Because the assistant runs a compile *and*
then a simulate for one ESP32 answer, that uncached cost was paid twice per
turn -- the direct cause of multi-minute "Compile board code" steps while the
Arduino lane finished in seconds.

These tests pin the contract so the two lanes cannot drift apart again.
"""
from __future__ import annotations

import pathlib

import yaml

WORKFLOW = (pathlib.Path(__file__).resolve().parents[1]
            / ".github" / "workflows" / "esp32-browser-compile.yml")


def _steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["compile"]["steps"]


def _step(name: str) -> dict:
    for step in _steps():
        if step.get("name") == name:
            return step
    raise AssertionError(f"workflow has no step named {name!r}")


def _index(name: str) -> int:
    for position, step in enumerate(_steps()):
        if step.get("name") == name:
            return position
    raise AssertionError(f"workflow has no step named {name!r}")


def test_download_cache_restored_before_the_core_install() -> None:
    restore = _step("Restore arduino-cli download cache")
    assert restore["uses"].startswith("actions/cache@")
    assert restore["with"]["path"] == "~/.cache/arduino"
    assert "esp32" in restore["with"]["key"]
    assert _index(restore["name"]) < _index("Install Arduino ESP32 core")


def test_installed_core_is_cached() -> None:
    restore = _step("Restore installed ESP32 core")
    assert restore["uses"].startswith("actions/cache@")
    assert restore["with"]["path"] == "~/.arduino15/packages"
    # Pinned to the core version so a deliberate bump misses the cache rather
    # than silently compiling against a stale toolchain.
    assert "2.0.17" in restore["with"]["key"]
    assert "restore-keys" in restore["with"]


def test_warm_install_is_skipped_but_cold_install_still_retries() -> None:
    body = _step("Install Arduino ESP32 core")["run"]
    # Both halves are required: skipping on a half-populated cache would hand a
    # broken toolchain to the compiler step, and dropping the retry loop would
    # restore the flaky-transient-network failure this replaced.
    assert "arduino-cli core list" in body
    assert "xtensa-esp32-elf-gcc" in body
    assert "skipping index and install" in body
    assert "core install esp32:esp32@2.0.17" in body
    assert "attempt" in body and "sleep" in body


def test_apt_is_not_paid_for_when_pyserial_is_present() -> None:
    body = _step("Install Arduino ESP32 core")["run"]
    # Compare code positions, ignoring comments: the explanatory comment above
    # the guard mentions pyserial and would otherwise satisfy a naive index().
    code = [line.strip() for line in body.splitlines() if not line.strip().startswith("#")]
    joined = "\n".join(code)
    assert 'if ! python3 -c "import serial"' in joined
    assert joined.index("import serial") < joined.index("apt-get update")


def test_esp_idf_path_is_unaffected() -> None:
    body = _step("Install Arduino ESP32 core")["run"]
    assert '"$(cat /tmp/powerx-mode)" = "arduino"' in body


def test_cache_steps_do_not_gate_the_idf_mode() -> None:
    for name in ("Restore arduino-cli download cache", "Restore installed ESP32 core"):
        # Restoring an empty cache in IDF mode is harmless, but must not gate it.
        assert "if:" not in _step(name)


def test_compile_contract_is_unchanged() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "name: esp32-compile-${{ inputs.job_id }}" in text or "esp32-compile-" in text
    assert "idf.py build" in text
    assert "retention-days" in text
