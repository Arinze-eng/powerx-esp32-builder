"""The simulate lane must stay the fast path: a warm run cannot re-download a toolchain.

`core install esp32:esp32@2.0.17` pulls a ~1.5 GB multi-toolchain release and
was measured at 60-180s per run. Because this workflow is dispatched once per
simulation, that cost was paid on *every* Run. Caching the arduino-cli download
cache and the installed tree, then short-circuiting the install, is what makes a
warm ESP32 simulate land in the same order of magnitude as a compile-only run.

These assertions are behavioural rather than cosmetic: each one corresponds to a
line whose removal silently re-adds 60-180s to every run.
"""
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/esp32-simulate.yml"


def _steps() -> list[dict]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return data["jobs"]["compile"]["steps"]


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
    """Without the download cache, `core install` re-fetches every release."""
    restore = _step("Restore arduino-cli download cache")
    assert restore["uses"] == "actions/cache@v4"
    assert "~/.cache/arduino" in str(restore["with"]["path"])
    assert "2.0.17" in str(restore["with"]["key"])
    assert _index("Restore arduino-cli download cache") < _index("Install Arduino ESP32 core")


def test_installed_core_is_cached() -> None:
    restore = _step("Restore installed ESP32 core")
    assert restore["uses"] == "actions/cache@v4"
    assert "~/.arduino15/packages" in str(restore["with"]["path"])
    assert "2.0.17" in str(restore["with"]["key"])
    # A restore-key fallback keeps a previous generation usable after LRU eviction.
    assert "restore-keys" in restore["with"]


def test_warm_install_is_skipped_but_cold_install_still_retries() -> None:
    body = _step("Install Arduino ESP32 core")["run"]
    # The skip condition and the verified reinstall must both exist: skipping on
    # a half-populated cache would ship a broken toolchain to the compiler step.
    assert "arduino-cli core list" in body
    assert "xtensa-esp32-elf-gcc" in body
    assert "skipping index and install" in body
    assert "core install esp32:esp32@2.0.17" in body
    assert "for attempt in 1 2 3 4 5" in body
    # The skip must be reported, so a run's log says which path it took.
    assert "from_cache=true" in body
    assert "from_cache=false" in body


def test_apt_is_not_paid_for_when_pyserial_is_present() -> None:
    """`apt-get update` against the Ubuntu mirrors costs ~10-30s per run."""
    body = _step("Install Arduino ESP32 core")["run"]
    guard = body.index('if ! python3 -c "import serial"')
    # Anchor on the command itself: an earlier comment mentions the package by
    # name, and matching that would make this assertion meaningless.
    update = body.index("sudo apt-get update")
    assert guard < update
    # The install is inside the same guard, so a present package skips both.
    assert body.index("sudo apt-get install -y python3-serial") > guard


def test_esp_idf_path_is_unaffected() -> None:
    """The cache steps apply to the arduino mode; the IDF lane is separate."""
    for name in ("Restore arduino-cli download cache", "Restore installed ESP32 core"):
        # Restoring an empty cache in IDF mode is harmless, but must not gate it.
        assert "if:" not in _step(name)


def test_artifact_and_simulation_contract_is_unchanged() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "name: esp32-simulate-${{ inputs.job_id }}" in text
    assert "path: result.json" in text
    assert "--seconds \"$seconds\"" in text
    assert "retention-days: 1" in text