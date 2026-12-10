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


def test_decode_failure_cannot_run_pico_setup_or_build() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    gate = "steps.decode.outcome == 'success' && steps.python.outputs.skip == 'true'"
    assert text.count(gate) >= 2
    assert "if: always()" in text
    assert "DECODE_OUTCOME" in text
    assert "result.json" in text
