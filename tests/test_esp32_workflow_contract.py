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
    # The step was renamed when it grew include resolution; the ordering this
    # test guards (pyserial installed before anything runs esptool) is unchanged.
    next_step = text.index("- name: Install Arduino libraries")
    assert install < text.index("python3-serial") < next_step


def test_actions_lane_never_boots_server_side_qemu() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "Extract compile-only canvas trace" in text
    assert "scripts/esp32_source_trace.py" in text
    assert "Boot the firmware in Espressif QEMU" not in text
    assert "--work-root /tmp/powerx-qemu" not in text


def test_no_qemu_runtime_libraries_are_needed() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "Install QEMU runtime libraries" not in text


def test_package_step_returns_serial_output_keys() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "/tmp/powerx-trace.json" in text
    assert "result['program_gpio']" in text
    assert "trace_mode" in text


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


def test_workflow_serialises_per_powerx_job_id() -> None:
    """A backend retry must supersede the run it retries, not race it.

    Without a per-job concurrency group, a retried dispatch started a SECOND
    compile while the first still held a runner, and both contended for the
    same `esp32-compile-<job_id>` artifact name. Grouping by `github.ref`
    instead would serialise every user's build against all others.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "concurrency:" in text
    assert "group: esp32-compile-${{ inputs.job_id }}" in text
    assert "cancel-in-progress: true" in text
    assert "group: esp32-compile-${{ github.ref }}" not in text


def test_job_timeout_stays_under_the_backend_poll_budget() -> None:
    """The workflow must finish BEFORE the caller stops polling for it.

    The backend (powerx, github_actions_compile._MAX_S) polls until the builder
    uploads result.json. When the workflow's own timeout was 30 min and the
    backend gave up at 20, every slow build was abandoned mid-flight: the caller
    reported "did not upload a result", the AI concluded the build had died, and
    it dispatched a fresh run against work that was still executing.

    Both sides are now reconciled -- workflow 25 min, backend 30 min -- so the
    job always reaches a terminal state and reports before the poll window
    closes. This test pins the workflow side of that contract.
    """
    import re

    text = WORKFLOW.read_text(encoding="utf-8")
    match = re.search(r"^\s+timeout-minutes:\s*(\d+)\s*$", text, re.MULTILINE)
    assert match, "workflow no longer declares a job timeout"
    # 25 min, comfortably inside the backend's 30 min budget.
    assert int(match.group(1)) < 30, "job timeout must leave headroom under the backend poll budget"


def test_package_step_distinguishes_cancelled_and_pre_build_failures() -> None:
    """An empty steps.build.outputs.status must not collapse into one message.

    When a run was cancelled or died before the compile step, the packager used
    to report only "No compiler output was captured." with no indication of
    which phase failed, so the AI could not tell a code error from an
    infrastructure problem and retried blindly. The result now carries a
    machine-readable `build_status`/`failure_stage`.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "BUILD_OUTCOME: ${{ steps.build.outcome }}" in text
    assert "JOB_STATUS: ${{ job.status }}" in text
    assert "'build_status': 'success' if status == 0 else 'failed'" in text
    assert "'failure_stage': None if status == 0 else (" in text
    assert "the run was cancelled before the build step finished" in text
