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
    assert set(data) == {"program_runner", "program_stdout", "program_exit", "program_error"}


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
