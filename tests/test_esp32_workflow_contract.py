from pathlib import Path


WORKFLOW = Path(__file__).parents[1] / ".github/workflows/esp32-browser-compile.yml"


def test_workflow_declares_dispatch_contract_and_result_artifact() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in text
    assert "request_b64:" in text
    assert "job_id:" in text
    assert "path: result.json" in text
    assert "name: esp32-compile-${{ inputs.job_id }}" in text


def test_arduino_core_install_provides_pyserial_for_bundled_esptool() -> None:
    """arduino-cli 2.0.17's esptool imports pyserial; the runner lacks it."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "apt-get install -y python3-serial" in text
    install = text.index("- name: Install Arduino ESP32 core")
    next_step = text.index("- name: Install declared Arduino libraries")
    assert install < text.index("python3-serial") < next_step


def test_firmware_is_booted_only_after_a_successful_build() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "- name: Boot the firmware in Espressif QEMU" in text
    assert "python3 scripts/esp32_qemu_boot.py" in text
    boot = text.index("- name: Boot the firmware in Espressif QEMU")
    boot_block = text[boot : text.index("- name: Package compile result")]
    assert "if: steps.build.outputs.status == '0'" in boot_block
    # A boot problem must never turn a good compile into a failed job.
    assert "continue-on-error: true" in boot_block
    # A firmware that loops forever must not hold the runner.
    assert "timeout" in boot_block


def test_qemu_runtime_libraries_are_installed_before_boot() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    libs = text.index("- name: Install QEMU runtime libraries")
    boot = text.index("- name: Boot the firmware in Espressif QEMU")
    assert libs < boot
    for package in ("libslirp0", "libpixman-1-0", "libgcrypt20", "libsdl2-2.0-0"):
        assert package in text


def test_package_step_returns_serial_output_keys() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "/tmp/qemu-boot.json" in text
    for key in ("program_runner", "program_stdout", "program_exit", "program_error",
                "program_gpio"):
        assert f"'{key}'" in text


def test_arduino_build_assembles_a_flashable_image_before_packaging() -> None:
    """The exported Arduino parts are not flashable alone; the package step
    must receive the merged flash image, and a failed assembly fails the build."""
    text = WORKFLOW.read_text(encoding="utf-8")
    compile_step = text.index("arduino-cli compile --fqbn")
    assemble = text.index("scripts/esp32_qemu_boot.py --assemble-only", compile_step)
    package = text.index("- name: Package compile result")
    assert compile_step < assemble < package
    assert "--merged-bin /tmp/powerx-merged.bin" in text[assemble:package]
    assemble_block = text[compile_step:package]
    assert 'if [ "$status" = "0" ]; then' in assemble_block
    assert "status=${PIPESTATUS[0]}" in assemble_block[assemble_block.index("--assemble-only") :]


def test_root_sketch_is_renamed_to_the_single_ino_the_builder_compiles() -> None:
    """This workflow is THE canonical copy: powerx keeps no mirror.

    The pins moved here from powerx's stale-mirror test when that mirror was
    deleted (2026-12-14). Flash-part offsets (0x1000/0x8000/0x10000) are no
    longer YAML strings at all — assembly lives in scripts/esp32_qemu_boot.py
    and is covered by tests/test_esp32_qemu_boot.py directly.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "root_sketches[0].rename(sketch / 'powerx-sketch.ino')" in text
