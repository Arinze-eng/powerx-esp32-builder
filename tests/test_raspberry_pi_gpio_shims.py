"""The Pi lane must be able to run a real Pi program.

Every Raspberry Pi program imports GPIO libraries that only exist on a Pi. The
builder runs on an Ubuntu runner, so without `shims/` the first line of every
example died:

    ModuleNotFoundError: No module named 'RPi'

which is the reported bug: the board "compiled" and then showed a traceback
instead of a run. These tests hold the fix in place — the shims exist, they are
actually reachable from the run step, and the pin trace is packaged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "raspberry-pi-browser-compile.yml"
SHIMS = ROOT / "shims"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def run_block() -> str:
    text = workflow_text()
    return text[text.index("- name: Run the program"): text.index("- name: Setup Arduino CLI")]


# ── The shims exist and are importable ────────────────────────────────────

def test_shim_files_are_present() -> None:
    assert (SHIMS / "RPi" / "__init__.py").is_file()
    assert (SHIMS / "RPi" / "GPIO.py").is_file()
    assert (SHIMS / "gpiozero.py").is_file()


def test_rpi_gpio_shim_answers_the_api_programs_use() -> None:
    """Import it the way a Pi program does and drive a pin."""
    code = """
import RPi.GPIO as GPIO
GPIO.setmode(GPIO.BCM)
GPIO.setwarnings(False)
GPIO.setup(17, GPIO.OUT)
GPIO.output(17, GPIO.HIGH)
assert GPIO.input(17) == 1
p = GPIO.PWM(18, 1000)
p.start(50); p.ChangeDutyCycle(20); p.stop()
GPIO.setup(2, GPIO.IN, pull_up_down=GPIO.PUD_UP)
assert GPIO.input(2) == 1   # a pulled-up input rests high
GPIO.cleanup()
print("rpi-ok")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(SHIMS), env={**os.environ, "PYTHONPATH": str(SHIMS),
                                               "POWERX_GPIO_LOG": ""})
    assert proc.returncode == 0, proc.stderr
    assert "rpi-ok" in proc.stdout


def test_gpiozero_shim_answers_the_device_classes_the_examples_import() -> None:
    """The shipped examples import exactly these names, with these shapes."""
    code = """
from gpiozero import LED, PWMLED, RGBLED, Button, MotionSensor
led = LED(17); led.on(); led.off(); led.blink(on_time=0.001, off_time=0.001, n=1)
assert led.value in (0, 1)
dim = PWMLED(18); dim.value = 0.5; dim.pulse(fade_in_time=0.001, fade_out_time=0.001, n=1)
rgb = RGBLED(red=5, green=6, blue=13, pwm=False)   # the shipped RGB example's call
rgb.color = (1, 0, 0); rgb.red = 0.0
assert len(rgb.value) == 3
btn = Button(2); pir = MotionSensor(4)
# An unconnected input must read inactive, never a phantom press or motion hit.
assert btn.is_pressed is False, "a floating button must not read pressed"
assert pir.motion_detected is False, "a floating PIR must not report motion"
print("gz-ok")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(SHIMS), env={**os.environ, "PYTHONPATH": str(SHIMS),
                                               "POWERX_GPIO_LOG": ""})
    assert proc.returncode == 0, proc.stderr
    assert "gz-ok" in proc.stdout


def test_shims_record_pin_writes_to_the_log_channel(tmp_path) -> None:
    """Protocol lines land in POWERX_GPIO_LOG, not in the program's stdout."""
    log = tmp_path / "gpio.log"
    code = """
import RPi.GPIO as GPIO
import sys
GPIO.setmode(GPIO.BCM)
GPIO.setup(17, GPIO.OUT)
GPIO.output(17, GPIO.HIGH)
print("only this line belongs to the serial monitor")
"""
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          cwd=str(SHIMS), env={**os.environ, "PYTHONPATH": str(SHIMS),
                                               "POWERX_GPIO_LOG": str(log)})
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "only this line belongs to the serial monitor"
    lines = log.read_text().splitlines()
    assert any(line.split()[1:3] == ["GPIO_SETUP", "17"] for line in lines)
    assert any(line.split()[1:] == ["GPIO", "17", "1"] for line in lines)


def test_a_run_without_the_log_configured_still_works(tmp_path) -> None:
    """POWERX_GPIO_LOG is optional: a plain `python3 main.py` must not crash."""
    proc = subprocess.run(
        [sys.executable, "-c", "import RPi.GPIO as G; import gpiozero; print('bare-ok')"],
        capture_output=True, text=True, cwd=str(tmp_path),
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(SHIMS)},
    )
    assert proc.returncode == 0, proc.stderr
    assert "bare-ok" in proc.stdout


# ── The workflow actually reaches the shims ───────────────────────────────

def test_workflow_checks_the_repository_out() -> None:
    """Without a checkout $GITHUB_WORKSPACE is empty and SHIM_DIR resolves to a
    folder that does not exist — the fix would silently do nothing."""
    text = workflow_text()
    assert "actions/checkout@" in text
    # ...and the scope a checkout needs. `permissions: {}` denies it.
    doc = yaml.safe_load(text)
    assert doc["permissions"].get("contents") == "read"


def test_run_step_puts_the_shims_on_the_python_path() -> None:
    block = run_block()
    assert "SHIM_DIR=" in block
    assert "$SHIM_DIR" in block
    assert "POWERX_GPIO_LOG" in block


def test_shims_come_after_the_project_source() -> None:
    """A project that vendors its own RPi/gpiozero must win over the shim.

    If SHIM_DIR were first on PYTHONPATH, a real library shipped inside the
    project would be shadowed by our stub and silently lose features.
    """
    block = run_block()
    line = next(l for l in block.splitlines() if "export PYTHONPATH=" in l)
    assert line.index("/tmp/powerx-source") < line.index("$SHIM_DIR")


def test_run_step_exports_the_gpio_log_path() -> None:
    block = run_block()
    assert "GPIO_LOG=" in block
    assert 'echo "gpio_log=$GPIO_LOG"' in block


def test_package_step_forwards_the_pin_trace(tmp_path) -> None:
    """`program_gpio` is what drives the canvas; it must reach result.json."""
    (tmp_path / "powerx-mode").write_text("python")
    (tmp_path / "compile.log").write_text("Syntax OK: main.py\n")
    (tmp_path / "run.log").write_text("Hello\n")
    log = tmp_path / "gpio.log"
    log.write_text("0.0010 GPIO_SETUP 17 out pud_off\n0.0200 GPIO 17 1\n")

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["validate"]["steps"]
    step = next(s for s in jobs if s.get("name") == "Package result")
    run = step["run"]
    start = run.index("python3 - <<'PY'\n") + len("python3 - <<'PY'\n")
    end = run.rindex("\nPY")
    script = run[start:end].replace("/tmp/", f"{tmp_path}/")

    env = {
        "PYTHON_OUTCOME": "success", "DECODE_OUTCOME": "success", "PYTHON_SKIP": "false",
        "PYTHON_STATUS": "0", "RUN_STATUS": "0", "RUN_RAN": "true",
        "GPIO_LOG": str(log), "PICO_OUTCOME": "skipped", "PICO_STATUS": "", "JOB_ID": "j",
        "PATH": "/usr/bin:/bin",
    }
    proc = subprocess.run([sys.executable, "-"], input=script, text=True,
                          capture_output=True, cwd=str(tmp_path), env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["success"] is True
    pins = result["program_gpio"]
    assert [e["op"] for e in pins] == ["GPIO_SETUP", "GPIO"]
    assert pins[1]["pin"] == 17 and pins[1]["args"] == ["1"]
    assert pins[1]["at"] == 0.02


def test_package_step_tolerates_a_missing_gpio_log(tmp_path) -> None:
    """An older run, or one with no GPIO writes, must not fail the build."""
    (tmp_path / "powerx-mode").write_text("python")
    (tmp_path / "compile.log").write_text("Syntax OK: main.py\n")
    (tmp_path / "run.log").write_text("Hello\n")

    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["validate"]["steps"]
    step = next(s for s in jobs if s.get("name") == "Package result")
    run = step["run"]
    script = run[run.index("python3 - <<'PY'\n") + len("python3 - <<'PY'\n"):run.rindex("\nPY")]
    script = script.replace("/tmp/", f"{tmp_path}/")

    env = {
        "PYTHON_OUTCOME": "success", "DECODE_OUTCOME": "success", "PYTHON_SKIP": "false",
        "PYTHON_STATUS": "0", "RUN_STATUS": "0", "RUN_RAN": "true",
        "GPIO_LOG": str(tmp_path / "absent.log"),
        "PICO_OUTCOME": "skipped", "PICO_STATUS": "", "JOB_ID": "j", "PATH": "/usr/bin:/bin",
    }
    proc = subprocess.run([sys.executable, "-"], input=script, text=True,
                          capture_output=True, cwd=str(tmp_path), env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["success"] is True
    assert result["program_gpio"] == []
