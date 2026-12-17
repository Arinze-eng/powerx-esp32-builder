import json
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import esp32_qemu_boot as boot  # noqa: E402


def test_chip_mapping_covers_supported_variants_and_rejects_unknown() -> None:
    assert boot.chip_for_fqbn("esp32:esp32:esp32") == "esp32"
    assert boot.chip_for_fqbn("esp32:esp32:esp32cam") == "esp32"
    assert boot.chip_for_fqbn("esp32:esp32:esp32s3") == "esp32s3"
    assert boot.chip_for_fqbn("esp32:esp32:esp32c3") == "esp32c3"
    assert boot.chip_for_fqbn("esp32:esp32:esp32c6") == "esp32c6"
    assert boot.chip_for_fqbn("esp32:esp32:esp32h2") == "esp32h2"
    with pytest.raises(boot.BootError):
        boot.chip_for_fqbn("esp32:esp32:esp99")


def test_s2_has_a_chip_mapping_but_no_qemu_machine() -> None:
    chip = boot.chip_for_fqbn("esp32:esp32:esp32s2")
    assert chip == "esp32s2"
    assert chip not in boot.QEMU_MACHINES


def test_bootloader_offset_matches_arduino_esp32_layout() -> None:
    assert boot.bootloader_offset("esp32") == 0x1000
    assert boot.bootloader_offset("esp32s2") == 0x1000
    assert boot.bootloader_offset("esp32s3") == 0x0
    assert boot.bootloader_offset("esp32c3") == 0x0


def test_padded_flash_picks_smallest_size_that_fits() -> None:
    assert len(boot.padded_flash(b"\x01" * 10)) == 4 * boot.MIB
    assert len(boot.padded_flash(b"\x01" * (4 * boot.MIB + 1))) == 8 * boot.MIB
    assert len(boot.padded_flash(b"\x01" * (9 * boot.MIB))) == 16 * boot.MIB
    padded = boot.padded_flash(b"\x01\x02")
    assert padded[:2] == b"\x01\x02"
    assert set(padded[2:]) == {0xFF}


def test_padded_flash_rejects_oversized_image() -> None:
    with pytest.raises(boot.BootError):
        boot.padded_flash(b"\x00" * (16 * boot.MIB + 1))


def _fake_arduino_build(sketch: pathlib.Path) -> None:
    build = sketch / "build" / "esp32.esp32.esp32"
    build.mkdir(parents=True)
    (build / "powerx.ino.bootloader.bin").write_bytes(b"BOOT")
    (build / "powerx.ino.partitions.bin").write_bytes(b"PART")
    (build / "powerx.ino.bin").write_bytes(b"APP!")


def test_arduino_flash_image_places_parts_at_chip_offsets(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.arduino_flash_image(tmp_path, "esp32")
    assert image[0x1000:0x1004] == b"BOOT"
    assert image[0x8000:0x8004] == b"PART"
    assert image[0x10000:0x10004] == b"APP!"
    assert image[0xE000:0xE004] == b"\xff" * 4


def test_arduino_flash_image_uses_zero_bootloader_offset_on_c3(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.arduino_flash_image(tmp_path, "esp32c3")
    assert image[0x0:0x4] == b"BOOT"
    assert image[0x1000:0x1004] == b"\xff" * 4


def test_arduino_flash_image_reports_missing_parts(tmp_path) -> None:
    with pytest.raises(boot.BootError, match="bootloader"):
        boot.arduino_flash_image(tmp_path, "esp32")


def test_boot_image_reports_unbootable_chip_without_raising(tmp_path) -> None:
    outcome = boot.boot_image(
        mode="arduino",
        fqbn="esp32:esp32:esp32s2",
        sketch_dir=tmp_path,
        merged_bin=tmp_path / "missing.bin",
        seconds=5,
        work_root=tmp_path / "work",
    )
    assert outcome["program_runner"] is None
    assert outcome["program_exit"] is None
    assert "not booted" in outcome["program_error"]


def test_main_writes_json_with_program_keys(tmp_path, monkeypatch, capsys) -> None:
    out = tmp_path / "boot.json"
    code = boot.main(
        [
            "--mode", "espidf",
            "--fqbn", "esp32:esp32:esp32s2",
            "--merged-bin", str(tmp_path / "missing.bin"),
            "--work-root", str(tmp_path / "work"),
            "--out", str(out),
            "--seconds", "5",
        ]
    )
    assert code == 0
    data = json.loads(out.read_text())
    assert set(data) == {"program_runner", "program_stdout", "program_exit", "program_error",
                         "program_gpio", "program_panic"}


def test_assembled_image_keeps_app_and_drops_trailing_erased_bytes(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.assemble_arduino_image(tmp_path, "esp32:esp32:esp32")
    assert len(image) == 0x10000 + len(b"APP!")
    assert image[0x1000:0x1004] == b"BOOT"
    assert image[0x10000:] == b"APP!"


def test_assembled_image_never_cuts_inside_an_app_that_ends_in_0xff(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    (tmp_path / "build" / "esp32.esp32.esp32" / "powerx.ino.bin").write_bytes(b"AP\xff\xff")
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.assemble_arduino_image(tmp_path, "esp32:esp32:esp32")
    assert image[0x10000:] == b"AP\xff\xff"


def test_assembled_image_uses_c3_layout(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.assemble_arduino_image(tmp_path, "esp32:esp32:esp32c3")
    assert image[0x0:0x4] == b"BOOT"
    assert image[0x10000:0x10004] == b"APP!"


def test_write_merged_image_writes_file_and_main_flag_uses_it(tmp_path, monkeypatch) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    out = tmp_path / "merged.bin"
    code = boot.main(
        [
            "--assemble-only",
            "--fqbn", "esp32:esp32:esp32",
            "--sketch-dir", str(tmp_path),
            "--merged-bin", str(out),
        ]
    )
    assert code == 0
    assert out.read_bytes() == boot.assemble_arduino_image(tmp_path, "esp32:esp32:esp32")


def test_assemble_only_fails_cleanly_for_unknown_fqbn(tmp_path, monkeypatch, capsys) -> None:
    _fake_arduino_build(tmp_path)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    out = tmp_path / "merged.bin"
    code = boot.write_merged_image(tmp_path, "esp32:esp32:esp99", out)
    assert code == 1
    assert not out.exists()
    assert "assembly failed" in capsys.readouterr().err


def test_assemble_only_fails_cleanly_when_parts_are_missing(tmp_path) -> None:
    out = tmp_path / "merged.bin"
    assert boot.write_merged_image(tmp_path, "esp32:esp32:esp32", out) == 1
    assert not out.exists()


def test_missing_shared_libraries_is_empty_for_a_working_binary() -> None:
    assert boot.missing_shared_libraries(pathlib.Path(sys.executable)) == []


def _fake_build_with_declared_flash(sketch: pathlib.Path, mib: int) -> None:
    """A build whose images declare `mib` of flash, like the core stamps it
    for a "Flash Size: <n>MB" board option. Each exported part is a standalone
    esp_image, so its header starts at file offset 0."""
    build = sketch / "build" / "esp32.esp32.esp32"
    build.mkdir(parents=True)
    header = bytearray(24)
    header[0] = 0xE9
    header[3] = {1: 0, 2: 1, 4: 2, 8: 3, 16: 4}[mib] << 4
    (build / "powerx.ino.bootloader.bin").write_bytes(bytes(header))
    (build / "powerx.ino.partitions.bin").write_bytes(b"PART")
    (build / "powerx.ino.bin").write_bytes(bytes(header[:1]) + b"APP")


def test_declared_flash_bytes_reads_the_bootloader_header(tmp_path) -> None:
    _fake_build_with_declared_flash(tmp_path, 8)
    parts = boot.arduino_parts(tmp_path)
    assert boot.declared_flash_bytes(parts, "esp32") == 8 * boot.MIB


def test_flash_image_grows_to_the_size_the_header_declares(tmp_path, monkeypatch) -> None:
    """Regression: an 8 MB build on a 4 MB image made QEMU's flash probe fail
    with "Detected size(4096k) smaller than ... header(8192k)" and abort in
    do_core_init (startup.c:328) before setup() ran."""
    _fake_build_with_declared_flash(tmp_path, 8)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.arduino_flash_image(tmp_path, "esp32")
    assert len(image) == 8 * boot.MIB
    assert image[0x1000] == 0xE9


def test_sixteen_megabyte_build_is_not_attached_as_a_4_mb_drive(tmp_path, monkeypatch) -> None:
    _fake_build_with_declared_flash(tmp_path, 16)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.padded_flash(boot.arduino_flash_image(tmp_path, "esp32"))
    assert len(image) == 16 * boot.MIB


def test_assembled_image_is_trimmed_and_padding_restores_the_declared_size(tmp_path, monkeypatch) -> None:
    """Regression: an 8 MB build on a 4 MB drive made QEMU's flash probe fail
    with "Detected size(4096k) smaller than ... header(8192k)" and abort in
    do_core_init (startup.c:328) before setup() ran.

    The guarantee is that the drive QEMU attaches is at least the declared size.
    It does not have to live in the shipped artifact: a full 8 MB image is a
    ~11 MB base64 payload, which is what the proxy buffer-fails on (powerx issue
    #101). Every loader pads (backend
    app/services/esp32_flash_image.pad_to_flash_size, and padded_flash here), so
    assemble trims and the declaration in the bootloader header is what carries
    the requirement.
    """
    import base64
    _fake_build_with_declared_flash(tmp_path, 8)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.assemble_arduino_image(tmp_path, "esp32:esp32:esp32")
    assert image[0x1000] == 0xE9 and image[0x1003] >> 4 == 3
    assert len(image.rstrip(b"\xff")) == len(image), "shipped tail must be trimmed"
    # The declaration survives the trim, so whoever pads can honour it.
    assert boot.declared_flash_bytes_in_image(image) == 8 * boot.MIB
    assert len(boot.padded_flash(image)) == 8 * boot.MIB
    assert len(base64.b64encode(image)) < boot.MIB


def test_padded_flash_honours_a_declaration_in_the_image_bytes() -> None:
    image = bytearray(b"\xff" * (0x1000 + 8))
    image[0x1000] = 0xE9
    image[0x1003] = 3 << 4  # 8 MiB
    assert len(boot.padded_flash(bytes(image))) == 8 * boot.MIB


def test_four_megabyte_build_still_boots_in_a_4_mb_drive(tmp_path, monkeypatch) -> None:
    _fake_build_with_declared_flash(tmp_path, 4)
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.arduino_flash_image(tmp_path, "esp32")
    assert len(boot.padded_flash(image)) == 4 * boot.MIB


@pytest.mark.skipif(
    not os.environ.get("POWERX_ESP32_SKETCH_DIR"),
    reason="set POWERX_ESP32_SKETCH_DIR to a compiled Arduino sketch to boot it in QEMU",
)
def test_real_arduino_sketch_boots_in_qemu(tmp_path) -> None:
    """End-to-end: downloads Espressif QEMU, so it only runs when asked."""
    outcome = boot.boot_image(
        mode="arduino",
        fqbn=os.environ.get("POWERX_ESP32_FQBN", "esp32:esp32:esp32"),
        sketch_dir=pathlib.Path(os.environ["POWERX_ESP32_SKETCH_DIR"]),
        merged_bin=tmp_path / "unused.bin",
        seconds=20,
        work_root=tmp_path / "qemu",
    )
    assert outcome["program_error"] is None, outcome["program_error"]
    assert outcome["program_runner"] == boot.QEMU_RUNNER_NAME
    assert "POWERX_QEMU_SETUP_OK" in outcome["program_stdout"]
    assert "Adding SPI flash device" not in outcome["program_stdout"]


# ── gpio_events_from_serial: PX protocol + prose heuristics ─────────────────


def _gpio_only(events):
    return [(e["pin"], e["args"][0]) for e in events if e["op"] == "GPIO"]


def test_px_gpio_line_emits_structured_event() -> None:
    events = boot.gpio_events_from_serial("PX GPIO 26 1\nPX GPIO 26 0")
    assert _gpio_only(events) == [(26, "1"), (26, "0")]
    assert all(0.0 <= e["at"] <= 10.0 for e in events)
    assert [e["at"] for e in events] == sorted(e["at"] for e in events)


def test_px_lines_take_precedence_over_prose() -> None:
    # The same line contains "LED ... ON" prose and a PX event: only the
    # structured event may survive, and only for the named pin.
    events = boot.gpio_events_from_serial("Set LED ON then PX GPIO 26 0")
    assert _gpio_only(events) == [(26, "0")]


def test_px_pwm_line_becomes_pwm_change_event() -> None:
    events = boot.gpio_events_from_serial("PX PWM 25 40\nPX PWM 25 80")
    assert [(e["op"], e["pin"], e["args"]) for e in events] == [
        ("PWM_CHANGE", 25, ["1000", "40"]),
        ("PWM_CHANGE", 25, ["1000", "80"]),
    ]


def test_px_pwm_rejects_out_of_range_duty() -> None:
    assert boot.gpio_events_from_serial("PX PWM 25 101") == []


def test_px_pull_line_becomes_gpio_setup_event() -> None:
    events = boot.gpio_events_from_serial("PX PULL 4 up")
    assert [(e["op"], e["pin"], e["args"]) for e in events] == [
        ("GPIO_SETUP", 4, ["in", "pud_up"]),
    ]


def test_px_pin_bounds_match_the_frontend_validator() -> None:
    assert _gpio_only(boot.gpio_events_from_serial("PX GPIO 48 1")) == [(48, "1")]
    assert boot.gpio_events_from_serial("PX GPIO 99 1") == []


def test_widened_actuator_words_map_to_the_builtin_led() -> None:
    # Bare gadget words carry no pin number, so they can only ever name
    # BUILTIN_LED_PIN. This is documented, not a bug to chase.
    for line, level in (("Fan ON", "1"), ("Heater off", "0"),
                        ("Compressor is ON", "1"), ("close the valve? no", None)):
        events = _gpio_only(boot.gpio_events_from_serial(line))
        if level is None:
            assert events == [], line
        else:
            assert events == [(boot.BUILTIN_LED_PIN, level)], line


def test_numbered_devices_do_not_become_pin_numbers() -> None:
    # "fan 2" is a device ordinal; without a real pin name the event still
    # goes to BUILTIN_LED_PIN, and with "pin 25" it goes to 25.
    assert _gpio_only(boot.gpio_events_from_serial("fan 2 on")) == [(boot.BUILTIN_LED_PIN, "1")]
    assert _gpio_only(boot.gpio_events_from_serial("fan 2 on pin 25")) == [(25, "1")]


def test_blink_transcript_produces_alternating_edges() -> None:
    lines = []
    for _ in range(10):
        lines += ["LED ON", "LED OFF"]
    events = _gpio_only(boot.gpio_events_from_serial("\n".join(lines)))
    assert events == [(boot.BUILTIN_LED_PIN, "1"), (boot.BUILTIN_LED_PIN, "0")] * 10


def test_consecutive_same_state_is_deduplicated() -> None:
    assert _gpio_only(boot.gpio_events_from_serial("PX GPIO 2 1\nPX GPIO 2 1\nPX GPIO 2 1")) == \
        [(2, "1")]


def test_sensor_prose_stays_silent() -> None:
    for line in ("Sensor: 24.5 C", "DHT22 reading 61%", "connection lost",
                 "booting app", "uptime 12000 ms"):
        assert boot.gpio_events_from_serial(line) == [], line


def test_px_tone_line_becomes_pwm_start_event() -> None:
    events = boot.gpio_events_from_serial("PX TONE 25 440")
    assert [(e["op"], e["pin"], e["args"]) for e in events] == [
        ("PWM_START", 25, ["440", "50"]),
    ]


def test_px_analog_line_becomes_analog_voltage_event() -> None:
    events = boot.gpio_events_from_serial("PX ANALOG 36 1850")
    assert [(e["op"], e["pin"], e["args"]) for e in events] == [
        ("ANALOG_VOLTAGE", 36, ["1850"]),
    ]


def test_px_analog_rejects_out_of_range_mv() -> None:
    # ESP32 ADC full-scale is 3300 mV; higher readings are dropped.
    assert boot.gpio_events_from_serial("PX ANALOG 36 4000") == []


def test_px_disp_control_byte_is_flagged() -> None:
    # "PX DISP 60 cAE" -> addr 0x3C (60), a control byte flagged with 0x100.
    events = boot.gpio_events_from_serial("PX DISP 60 cAE")
    assert [(e["op"], e["pin"], e["args"]) for e in events] == [
        ("I2C_DISP", 60, ["430"]),   # 0xAE | 0x100 == 430
    ]


def test_px_disp_ctrl_then_data_in_bus_order() -> None:
    # A control byte (c-prefixed) then plain payload bytes, kept in order; only
    # the control byte carries the 0x100 flag, payload stays raw 8-bit.
    events = boot.gpio_events_from_serial("PX DISP 0x3C c00 42 FF")
    op, addr, args = events[0]["op"], events[0]["pin"], events[0]["args"]
    assert op == "I2C_DISP" and addr == 60
    # ctrl 0x00 -> 0x100 (256); 42 and FF are data (66, 255).
    assert args == ["256", "66", "255"]


def test_px_disp_rejects_malformed_bytes() -> None:
    # A non-hex token anywhere drops the whole line (no partial garbage).
    assert boot.gpio_events_from_serial("PX DISP 60 ZZ") == []
    assert boot.gpio_events_from_serial("PX DISP 60") == []


def test_px_disp_caps_byte_count() -> None:
    big = "PX DISP 60 " + " ".join(["AB"] * (boot.PX_MAX_DISP_BYTES + 10))
    assert boot.gpio_events_from_serial(big) == []
