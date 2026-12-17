"""Guards for the Actions/server parity fixes.

These lock in two behaviours that were missing, both of which made a sketch that
compiles on the server fail (or misreport) on GitHub Actions:

* undeclared `#include` headers must be resolved and installed, because the
  server's espidf_compiler resolves includes against its own library pool;
* a guest trap must reach the result as data, because `-no-reboot` stops the
  guest instead of looping it, so analyse_resets() sees nothing.
"""
from pathlib import Path
import sys

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github/workflows"
SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


SIMULATE = "esp32-simulate.yml"
COMPILE = "esp32-browser-compile.yml"


# ── Library resolution ────────────────────────────────────────────────────────

def test_both_workflows_resolve_includes_not_only_declared_libraries() -> None:
    """The 'DHT does not name a type' class of failure must be closed in each lane."""
    for name in (SIMULATE, COMPILE):
        text = _text(name)
        assert "scripts/esp32_libs.py" in text, name
        assert "--sketch-dir /tmp/powerx-sketch" in text, name
        assert "--install" in text, name


def test_declared_library_install_is_no_longer_fatal() -> None:
    """A single typo'd declared name should not abort an otherwise good build."""
    for name in (SIMULATE, COMPILE):
        step = _text(name)
        block = step[step.index("Install Arduino libraries"):
                    step.index("Setup ESP-IDF")]
        assert "check=True" not in block, name
        assert "::warning::could not install declared library" in block, name


def test_library_resolution_cannot_fail_the_build() -> None:
    text = _text(SIMULATE)
    assert 'echo "::warning::library resolution failed; continuing"' in text


def test_resolver_prefers_installed_core_headers_over_the_index() -> None:
    """WiFi.h/Wire.h come from the core; installing a look-alike would shadow them."""
    import esp32_libs

    assert esp32_libs.is_system("WiFi.h")
    assert esp32_libs.is_system("Wire.h")
    assert esp32_libs.is_system("Arduino.h")
    assert esp32_libs.is_system("driver/gpio.h")
    assert esp32_libs.is_system("math.h")
    assert esp32_libs.is_system("memory")
    # A real third-party header must stay resolvable.
    assert not esp32_libs.is_system("Adafruit_SSD1306.h")
    assert not esp32_libs.is_system("DHT.h")


def test_resolver_recognises_canonical_library_by_header() -> None:
    """Regression for the ranking bug that picked 'UncleRus' over Adafruit's lib.

    arduino-cli returns up to 70 substring hits and scores every package that
    merely declares esp32 support above the canonical one, so candidate order and
    winner choice must not follow the raw index ranking.
    """
    import esp32_libs

    stem = esp32_libs.norm("DHT")
    clone = {"name": "UncleRus", "architectures": ["esp32"], "dependencies": []}
    canonical = {"name": "DHT sensor library", "architectures": ["*"],
                 "dependencies": [{"name": "Adafruit Unified Sensor"}]}
    assert esp32_libs._score(canonical, stem) < esp32_libs._score(clone, stem)
    # ...yet the canonical entry is the one named after the header.
    assert esp32_libs.norm(canonical["name"]).startswith(stem)
    assert not esp32_libs.norm(clone["name"]).startswith(stem)


def test_archive_verification_is_cached_per_url() -> None:
    """Otherwise a compound header re-downloads the same archives every call."""
    import esp32_libs

    url = "https://example.invalid/pkg.zip"
    esp32_libs._ARCHIVE_CACHE[url] = ["Foo.h"]
    assert esp32_libs.archive_headers(url) == ["Foo.h"]
    del esp32_libs._ARCHIVE_CACHE[url]
    # An unreachable URL degrades to "not a match" rather than raising.
    assert esp32_libs.archive_headers("https://example.invalid/missing.zip") == []


def test_unreadable_sketchbook_does_not_abort_resolution() -> None:
    """/root/Arduino/libraries exists but is not listable for the runner user."""
    import esp32_libs

    assert esp32_libs._readable_dir(Path("/root/Arduino/libraries")) in (True, False)
    # Roots are filtered, so the caller never iterdir()s something forbidden.
    for root in esp32_libs._installed_dirs():
        assert esp32_libs._readable_dir(root)


# ── Crash reporting ───────────────────────────────────────────────────────────

PANIC_TRANSCRIPT = """blink sketch up
PX GPIO 2 1
Guru Meditation Error: Core  1 panic'ed (IntegerDivideByZero). Exception was unhandled.
Core 1 register dump:
PC      : 0x400d1c2f  PS      : 0x00060e30  A0      : 0x800d12ce  A1      : 0x3ffbc740
EXCCAUSE: 0x00000006
EXCVADDR: 0x00000000
"""


def test_panic_is_detected_from_a_real_transcript() -> None:
    import esp32_qemu_boot

    panic = esp32_qemu_boot.analyse_panic(PANIC_TRANSCRIPT)
    assert panic is not None
    assert panic["exccause"] == 6
    assert panic["excname"] == "IntegerDivideByZero"
    assert panic["excvaddr"] == "0x00000000"
    assert "Guru Meditation" in panic["reason"]


def test_healthy_run_reports_no_panic() -> None:
    """A false positive here would mark working sketches as crashed."""
    import esp32_qemu_boot

    assert esp32_qemu_boot.analyse_panic("hello\nlooping\nstill running") is None
    assert esp32_qemu_boot.analyse_panic("") is None


def test_other_fatal_forms_are_caught() -> None:
    import esp32_qemu_boot

    for text in ("assert failed: do_core_init startup.c:328",
                 "abort() was called at PC 0x40084c3d on core 1",
                 "Stack canary watchpoint triggered (loopTask)"):
        assert esp32_qemu_boot.analyse_panic(text) is not None, text


def test_boot_image_exposes_program_panic_key() -> None:
    """The packaging step copies a fixed key list; the field must exist."""
    import esp32_qemu_boot

    script = (SCRIPTS / "esp32_qemu_boot.py").read_text(encoding="utf-8")
    assert '"program_panic": None' in script
    assert "outcome[\"program_panic\"]" in script
    assert "'program_panic'" in _text(SIMULATE)


# ── QEMU caching and runtime libraries ────────────────────────────────────────

def test_qemu_download_is_cached_and_keyed_to_the_release() -> None:
    import esp32_qemu_boot

    text = _text(SIMULATE)
    assert "Restore Espressif QEMU" in text
    assert "/tmp/powerx-qemu/qemu" in text
    # The cache key must move when the pinned release moves, or a stale binary
    # with different machine names gets served forever.
    assert esp32_qemu_boot.QEMU_RELEASE in text


def test_libasound_install_survives_the_ubuntu_package_rename() -> None:
    """continue-on-error turned this into a silent 'QEMU will not start'."""
    text = _text(SIMULATE)
    assert "libasound2t64" in text and "libasound2" in text
    assert "|| sudo apt-get install -y libasound2)" in text


def test_workflows_stay_valid_yaml() -> None:
    for name in (SIMULATE, COMPILE):
        doc = yaml.safe_load(_text(name))
        steps = doc["jobs"]["compile"]["steps"]
        assert any("esp32_libs.py" in (s.get("run") or "") for s in steps), name
