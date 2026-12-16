"""Reboot-loop detection and banner collapsing in the QEMU boot.

Espressif's QEMU restarts a hung guest in-process, so `-no-reboot` does not stop
a watchdog loop: the boot ROM banner reprints every cycle and the serial log
becomes an unreadable wall of identical `rst:0x7 (TG0WDT_SYS_RESET)` blocks. The
lane must turn that into ONE clear line naming the cause and count, while leaving
a healthy single-boot transcript untouched.
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import esp32_qemu_boot as boot  # noqa: E402


FIRST_BOOT = (
    "ets Jul 29 2019 12:21:46\n"
    "\n"
    "rst:0x1 (POWERON_RESET),boot:0x12 (SPI_FAST_FLASH_BOOT)\n"
    "configsip: 0, SPIWP:0xee\n"
    "clk_drv:0x00,q_drv:0x00,d_drv:0x00,cs0_drv:0x00,hd_drv:0x00,wp_drv:0x00\n"
    "mode:DIO, clock div:1\n"
    "load:0x3fff0030,len:1184\n"
    "entry 0x400805e4\n"
)


def _loop(count):
    """A first boot followed by `count` watchdog resets, each reprinting the banner."""
    text = FIRST_BOOT + "DHT SKETCH UP\ntemp=nan\n"
    for _ in range(count):
        text += ("\n" + FIRST_BOOT.replace("rst:0x1 (POWERON_RESET)", "rst:0x7 (TG0WDT_SYS_RESET)")
                 + "DHT SKETCH UP\ntemp=nan\n")
    return text


def test_healthy_single_boot_reports_no_reset():
    assert boot.analyse_resets(FIRST_BOOT + "hello\n") is None
    # Collapsing must be a no-op when there was only one boot.
    assert boot.collapse_reboot_banners(FIRST_BOOT + "hello\n") == FIRST_BOOT + "hello\n"


def test_one_extra_reset_is_not_called_a_loop():
    # A single reset can be legitimate (a brown-out at boot); only repeats are a loop.
    text = FIRST_BOOT + FIRST_BOOT.replace("rst:0x1 (POWERON_RESET)", "rst:0x3 (SW_RESET)")
    analysis = boot.analyse_resets(text)
    assert analysis is not None
    assert analysis["cause"] == "SW_RESET"
    assert analysis["count"] == 1


def test_watchdog_loop_is_detected_with_dominant_cause():
    analysis = boot.analyse_resets(_loop(12))
    assert analysis is not None
    assert analysis["cause"] == "TG0WDT_SYS_RESET"
    assert analysis["count"] == 12
    assert analysis["causes"]["TG0WDT_SYS_RESET"] == 12


def test_mixed_causes_pick_the_most_frequent():
    text = FIRST_BOOT
    text += FIRST_BOOT.replace("rst:0x1 (POWERON_RESET)", "rst:0x8 (TG1WDT_SYS_RESET)")
    for _ in range(5):
        text += FIRST_BOOT.replace("rst:0x1 (POWERON_RESET)", "rst:0x7 (TG0WDT_SYS_RESET)")
    analysis = boot.analyse_resets(text)
    assert analysis["cause"] == "TG0WDT_SYS_RESET"
    assert analysis["count"] == 6
    assert analysis["causes"]["TG1WDT_SYS_RESET"] == 1


def test_collapsing_keeps_first_banner_and_drops_duplicates():
    collapsed = boot.collapse_reboot_banners(_loop(12))
    # Exactly one boot preamble survives.
    assert collapsed.count("ets Jul 29 2019") == 1
    assert collapsed.count("rst:0x1 (POWERON_RESET)") == 1
    assert collapsed.count("rst:0x7 (TG0WDT_SYS_RESET)") == 0
    # And the summary names the cause and how many times it fired.
    assert "reset 12 time(s)" in collapsed
    assert "TG0WDT_SYS_RESET" in collapsed


def test_collapsing_preserves_real_program_output_once():
    collapsed = boot.collapse_reboot_banners(_loop(4))
    # The sketch's own print survives (deduplicated to a readable amount).
    assert "DHT SKETCH UP" in collapsed
    assert "temp=nan" in collapsed
    # It is NOT repeated once per reset anymore.
    assert collapsed.count("DHT SKETCH UP") <= 2


def test_rom_config_dump_is_removed_from_duplicate_blocks():
    collapsed = boot.collapse_reboot_banners(_loop(6))
    # configsip/clk_drv/load lines appear only in the retained first block.
    assert collapsed.count("configsip:") == 1
    assert collapsed.count("clk_drv:") == 1


def test_empty_or_garbage_transcript_is_safe():
    assert boot.analyse_resets("") is None
    assert boot.collapse_reboot_banners("") == ""
    assert boot.analyse_resets("no banners here at all") is None
