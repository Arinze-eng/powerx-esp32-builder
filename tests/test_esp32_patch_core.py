"""Tests for scripts/esp32_patch_core.py — the fix for QEMU boot-loops.

The Actions lane compiles with arduino-cli against arduino-esp32's PREBUILT IDF
libraries. Its sdkconfig.h arrives with CONFIG_ESP_TASK_WDT=1, INT_WDT=1,
PANIC_PRINT_REBOOT=1, BROWNOUT_DET=1 and COREDUMP_ENABLE_TO_FLASH=1 — exactly the
settings the server lane disables in esp-idf-template/sdkconfig.defaults. Firmware
built on Actions therefore reset-looped under the server's QEMU and never reached
setup(), while the identical sketch built by the server ran fine.
"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import esp32_patch_core as patcher  # noqa: E402


HEADER = """\
#pragma once
#define CONFIG_ESP32_BROWNOUT_DET 1
#define CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT 1
#define CONFIG_ESP_INT_WDT 1
#define CONFIG_ESP_TASK_WDT 1
#define CONFIG_ESP_TASK_WDT_TIMEOUT_S 5
#define CONFIG_ESP_COREDUMP_ENABLE 1
#define CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH 1
#define CONFIG_FREERTOS_HZ 1000
#define CONFIG_SPI_FLASH_SUPPORT_MXIC_CHIP 1
"""


@pytest.fixture
def core(tmp_path):
    header = tmp_path / "tools" / "sdk" / "esp32" / "dio_qspi" / "include" / "sdkconfig.h"
    header.parent.mkdir(parents=True)
    header.write_text(HEADER)
    return tmp_path, header


def test_watchdogs_and_resets_are_disabled(core):
    root, header = core
    assert patcher.main(["--core-dir", str(root), "--chip", "esp32"]) == 0
    text = header.read_text()
    for name in ("CONFIG_ESP32_BROWNOUT_DET", "CONFIG_ESP_SYSTEM_PANIC_PRINT_REBOOT",
                 "CONFIG_ESP_INT_WDT", "CONFIG_ESP_TASK_WDT",
                 "CONFIG_ESP_COREDUMP_ENABLE", "CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH"):
        assert f"#define {name} 0" in text, name


def test_unrelated_defines_are_untouched(core):
    """A broad regex here could silently reconfigure flash, FreeRTOS or drivers."""
    root, header = core
    patcher.main(["--core-dir", str(root), "--chip", "esp32"])
    text = header.read_text()
    assert "#define CONFIG_ESP_TASK_WDT_TIMEOUT_S 5" in text
    assert "#define CONFIG_FREERTOS_HZ 1000" in text
    assert "#define CONFIG_SPI_FLASH_SUPPORT_MXIC_CHIP 1" in text
    assert "#pragma once" in text


def test_multiline_matching_actually_happens(core):
    """Regression: DEFINE_RE without re.MULTILINE matched nothing and reported
    'already correct', so the bug this script exists to fix stayed in place."""
    root, header = core
    changes, notes = patcher.patch_header(header, dry_run=True)
    assert changes >= 6, f"only {changes} defines matched — anchoring is broken"
    assert any("TASK_WDT" in n for n in notes)


def test_patch_is_idempotent(core):
    root, header = core
    patcher.main(["--core-dir", str(root), "--chip", "esp32"])
    first = header.read_text()
    changes, _ = patcher.patch_header(header, dry_run=False)
    assert changes == 0
    assert header.read_text() == first


def test_guarded_symbols_are_not_flipped(core):
    """Rewriting a define used inside #ifdef changes which code compiles, not just
    a constant value. Those are left alone."""
    root, header = core
    header.write_text(HEADER + '#ifdef CONFIG_ESP_TASK_WDT\n#define SOMETHING 1\n#endif\n')
    guarded = patcher.guarded_symbols(header.read_text())
    assert "CONFIG_ESP_TASK_WDT" in guarded
    changes, _ = patcher.patch_header(header, dry_run=True)
    names = [n.split(":")[0] for n in _]
    assert "CONFIG_ESP_TASK_WDT" not in names


def test_missing_header_fails_loudly(tmp_path):
    """Silently skipping the patch restores the boot-loop, so exit non-zero."""
    assert patcher.main(["--core-dir", str(tmp_path), "--chip", "esp32"]) == 1


def test_all_chip_dirs_get_patched(tmp_path):
    """An ESP32-S3 build reads tools/sdk/esp32s3/... and would keep its watchdogs."""
    for chip in ("esp32", "esp32s3", "esp32c3"):
        h = tmp_path / "tools" / "sdk" / chip / "dio_qspi" / "include" / "sdkconfig.h"
        h.parent.mkdir(parents=True)
        h.write_text(HEADER)
    assert patcher.main(["--core-dir", str(tmp_path)]) == 0
    for chip in ("esp32", "esp32s3", "esp32c3"):
        text = (tmp_path / "tools" / "sdk" / chip / "dio_qspi" / "include" / "sdkconfig.h").read_text()
        assert "#define CONFIG_ESP_TASK_WDT 0" in text, chip


def test_workflows_run_the_patcher_before_compiling():
    """Ordering matters: patching after arduino-cli compile changes nothing."""
    for wf in ("esp32-simulate.yml", "esp32-browser-compile.yml"):
        text = (Path(__file__).parents[1] / ".github" / "workflows" / wf).read_text()
        assert "scripts/esp32_patch_core.py" in text, wf
        assert text.index("scripts/esp32_patch_core.py") < text.index("arduino-cli compile"), wf
