"""Guards for the ESP32 build flags the lanes pass to arduino-cli.

`platform.txt` line 147 defines build.extra_flags starting with `-DESP32`.
Passing `--build-property build.extra_flags=...` replaces the whole value, so a
lane that forgets `-DESP32` compiles every library with an AVR fallback in the
wrong branch. Adafruit_SSD1306.cpp line 54 is the concrete casualty:

    #if !defined(__ARM_ARCH) && ... && !defined(ESP32) && ...
    #include <util/delay.h>
    #endif

which fails as `util/delay.h: No such file or directory`. Run 49779384654
produced exactly that for an OLED sketch; run 49781340337 passed once the flag
was restored.
"""
from pathlib import Path

LANES = (
    "esp32-simulate.yml",
    "esp32-browser-compile.yml",
)


def workflow(name: str) -> str:
    return (Path(__file__).parents[1] / ".github/workflows" / name).read_text(encoding="utf-8")


def test_each_esp32_lane_passes_desp32() -> None:
    for name in LANES:
        text = workflow(name)
        assert "-DESP32" in text, f"{name} drops -DESP32 from build.extra_flags"


def test_each_esp32_lane_reappends_per_mcu_flags() -> None:
    """The per-MCU block carries USB-CDC and related options; keep it."""
    for name in LANES:
        text = workflow(name)
        assert "{build.extra_flags." in text, f"{name} no longer re-appends the per-MCU flags"


def test_no_lane_assigns_bare_extra_flags() -> None:
    """A property value of exactly ${ESP32_BUILD_EXTRA_FLAGS} replaced the platform value."""
    for name in LANES:
        for line in workflow(name).splitlines():
            stripped = line.strip()
            if stripped.startswith('--build-property "build.extra_flags='):
                assert "{build.extra_flags." in stripped, (
                    f"{name} assigns build.extra_flags without re-appending the platform value: {stripped}"
                )