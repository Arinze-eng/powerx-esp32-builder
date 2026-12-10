"""The Raspberry Pi workflow's "Package result" step, run for real.

The step is inline Python in the workflow, so these tests pull that script out
of the YAML, point its /tmp paths at a scratch folder, feed it the outputs each
earlier step would leave, and check the result.json the browser receives.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/raspberry-pi-browser-compile.yml"


def package_script(tmp: Path) -> str:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["validate"]["steps"]
    step = next(s for s in jobs if s.get("name") == "Package result")
    run = step["run"]
    start = run.index("python3 - <<'PY'\n") + len("python3 - <<'PY'\n")
    end = run.rindex("\nPY")
    # Scratch folder instead of /tmp, so the tests never touch the real paths.
    return run[start:end].replace("/tmp/", f"{tmp}/")


def run_package(tmp: Path, *, mode="python", python_outcome="success", python_status="0",
                run_ran="", run_status="", decode="success", run_log=None, compile_log="Syntax OK: main.py\n"):
    (tmp / "powerx-mode").write_text(mode)
    (tmp / "compile.log").write_text(compile_log)
    if run_log is not None:
        (tmp / "run.log").write_text(run_log)
    env = {
        "PYTHON_OUTCOME": python_outcome,
        "DECODE_OUTCOME": decode,
        "PYTHON_SKIP": "false",
        "PYTHON_STATUS": python_status,
        "RUN_STATUS": run_status,
        "RUN_RAN": run_ran,
        "PICO_OUTCOME": "skipped",
        "PICO_STATUS": "",
        "JOB_ID": "job-1",
    }
    proc = subprocess.run(
        [sys.executable, "-"],
        input=package_script(tmp),
        text=True,
        capture_output=True,
        cwd=tmp,
        env={**env, "PATH": "/usr/bin:/bin"},
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads((tmp / "result.json").read_text())


@pytest.fixture
def tmp(tmp_path):
    return tmp_path


def test_clean_run_reports_stdout_exit_and_runner(tmp):
    r = run_package(tmp, run_ran="true", run_status="0", run_log="=== Running main.py ===\nHello\n")
    assert r["success"] is True
    assert r["program_stdout"] == "=== Running main.py ===\nHello\n"
    assert r["program_exit"] == 0
    assert r["program_runner"] == "github-actions-linux-python3"
    assert r.get("program_error") is None


def test_program_crash_is_a_run_result_not_a_compile_failure(tmp):
    r = run_package(
        tmp, run_ran="true", run_status="1",
        run_log="Traceback (most recent call last):\nValueError: boom\nProgram exited with status 1.\n",
    )
    assert r["success"] is True
    assert r["program_exit"] == 1
    assert "ValueError: boom" in r["program_stdout"]
    assert r.get("program_error") is None


def test_time_limit_is_exit_124_with_a_reason(tmp):
    r = run_package(
        tmp, run_ran="true", run_status="124",
        run_log="tick\ntick\nProgram stopped after 120 s: it did not exit.\n",
    )
    assert r["program_exit"] == 124
    assert r["program_error"] == "Stopped after 120 s: the program did not exit."
    assert r["success"] is True


def test_missing_entry_point_reports_no_exit_status(tmp):
    r = run_package(tmp, run_ran="false")
    assert r["success"] is True
    assert r.get("program_exit") is None
    assert r.get("program_stdout") is None
    assert r["program_error"] == "No runnable Python entry point (add a main.py)."


def test_failed_syntax_check_sends_build_log_and_no_program_output(tmp):
    r = run_package(
        tmp, python_outcome="failure", python_status="1", run_ran="",
        compile_log="  File \"main.py\", line 3\nSyntaxError: invalid syntax\n",
    )
    assert r["success"] is False
    assert r.get("program_stdout") is None
    assert r.get("program_exit") is None
    assert r.get("program_error") is None
    assert "SyntaxError: invalid syntax" in r["stdout"]
    assert "SyntaxError" in r["error"]


def test_bad_request_never_reports_a_program_run(tmp):
    r = run_package(tmp, decode="failure", python_outcome="skipped", python_status="", run_ran="")
    assert r["success"] is False
    assert r.get("program_stdout") is None
    assert r.get("program_exit") is None
