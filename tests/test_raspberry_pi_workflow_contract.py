from pathlib import Path


WORKFLOW = Path(__file__).parents[1] / ".github/workflows/raspberry-pi-browser-compile.yml"


def test_workflow_declares_dispatch_contract_and_result_artifact() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in text
    assert "request_b64:" in text
    assert "job_id:" in text
    assert "path: result.json" in text
    assert "name: raspberry-pi-compile-${{ inputs.job_id }}" in text


def test_workflow_covers_all_raspberry_pi_kinds_and_rejects_invalid_paths() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for name in ("zero", "1", "2", "3", "4", "5"):
        assert f"raspberry-pi-{name}" in text or f"{name}'" in text
    assert "raspberry-pi-pico" in text
    assert "pi-pico-w" in text
    assert "unsupported Raspberry Pi board kind" in text
    assert "path.is_absolute()" in text
    assert "'..'" in text
    assert "duplicate source filename" in text


def test_workflow_runs_the_program_and_returns_its_output() -> None:
    """A Pi run must produce program output, not only a syntax check.

    The browser has no QEMU guest, so the builder's program output IS the Pi
    serial monitor. Without a run step the board shows an empty terminal.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "- name: Run the program" in text
    assert "python3 -u" in text
    assert "/tmp/run.log" in text
    assert "'program_stdout'" in text
    assert "'program_exit'" in text
    # Never execute sources that failed validation.
    assert "steps.python.outputs.status == '0'" in text
    # A hung program (a loop with no exit) must not hold the runner.
    assert "timeout 120" in text
    # --preserve-status would report the limit as 143, not 124 (see the
    # result-package tests): the browser reads 124 as "stopped at the limit".
    assert "--preserve-status" not in text
    # The program runs from its own folder, as it would on a Pi.
    assert "(cd /tmp/powerx-source && timeout 120" in text
    # The step runs under `bash -e`: a non-zero program exit must not stop the
    # step before it records the status and ran=true.
    assert "|| RUN_STATUS=$?" in text
    # The run step says whether it ran, so no exit status is invented when not.
    assert "echo 'ran=true'" in text
    assert "echo 'ran=false'" in text
    assert "RUN_RAN:" in text
    assert "'program_runner'" in text
    assert "'program_error'" in text


def test_decode_failure_cannot_run_pico_setup_or_build() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    gate = "steps.decode.outcome == 'success' && steps.python.outputs.skip == 'true'"
    assert text.count(gate) >= 2
    assert "if: always()" in text
    assert "DECODE_OUTCOME" in text
    assert "result.json" in text
