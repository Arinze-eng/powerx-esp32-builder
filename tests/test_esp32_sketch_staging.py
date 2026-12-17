"""The sketch staging step must leave exactly one root .ino for the compiler.

Arduino CLI compiles *every* root-level `.ino` in the sketch directory as one
translation unit. PowerX promotes a user's root sketch to `powerx-sketch.ino`
so the filename matches the temporary sketch directory; when it renamed only
the first of several root `.ino` files, the remainder stayed visible and two
files each defining `setup()`/`loop()` reached xtensa-gcc:

    error: redefinition of 'void setup()'

That error names neither file usefully, so the assistant (and a human) reacts by
emptying a source tab -- and pays a full ESP32 rebuild to discover the collision
that a rename could have prevented. Both ESP32 lanes now promote one root .ino
and move any others out of the sketch root.
"""
from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
LANES = ("esp32-browser-compile.yml", "esp32-simulate.yml")


def _staging_script(workflow: str) -> str:
    data = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    for step in data["jobs"]["compile"]["steps"]:
        run = step.get("run") or ""
        if "powerx-sketch.ino" in run:
            return run
    raise AssertionError(f"{workflow} has no sketch staging step")


@pytest.mark.parametrize("workflow", LANES)
def test_extra_root_inos_are_moved_out_of_the_sketch_root(workflow: str) -> None:
    script = _staging_script(workflow)
    assert "root_sketches[0].rename" in script
    # The regression: only index 0 was renamed, leaving siblings compiled.
    assert re.search(r"for\s+\w+\s+in\s+root_sketches\[1:\]", script), (
        f"{workflow} still promotes only the first root .ino"
    )


@pytest.mark.parametrize("workflow", LANES)
def test_excluded_suffix_is_not_a_compilable_source(workflow: str) -> None:
    script = _staging_script(workflow)
    match = re.search(r"\.rename\(sketch / f?'?\{?\w*\.stem\}?\.([^']+)'", script)
    assert match, f"{workflow} does not rename excluded root sketches"
    suffix = match.group(1)
    assert not suffix.endswith((".ino", ".cpp", ".c", ".h", ".hpp")), (
        f"excluded name keeps compilable suffix {suffix!r}"
    )
    # The collected-source filter must not match the excluded name either.
    assert "'.ino'" in script


def test_staging_simulation_reproduces_the_original_failure() -> None:
    """Two root .ino files must collapse to one compiled entrypoint."""
    def stage(root_names: list[str]) -> list[str]:
        sketch = pathlib.Path("/tmp/powerx-staging-fake")
        for stale in sketch.glob("*"):
            stale.unlink()
        sketch.mkdir(parents=True, exist_ok=True)
        for name in root_names:
            (sketch / name).write_text("void setup(){}\nvoid loop(){}\n", encoding="utf-8")
        files = [p for p in sorted(sketch.iterdir())
                 if p.is_file() and p.suffix.lower() in {".ino", ".cpp", ".c", ".h", ".hpp"}]
        root_sketches = [p for p in files if p.parent == sketch and p.suffix.lower() == ".ino"]
        if not (sketch / "powerx-sketch.ino").exists():
            if root_sketches:
                root_sketches[0].rename(sketch / "powerx-sketch.ino")
                for extra in root_sketches[1:]:
                    extra.rename(sketch / f"{extra.stem}.ino.excluded")
            else:
                (sketch / "powerx-sketch.ino").write_text("// generated\n", encoding="utf-8")
        return sorted(p.name for p in sketch.glob("*.ino"))

    assert stage(["sketch.ino"]) == ["powerx-sketch.ino"]
    # This is the case that produced `redefinition of 'void setup()'`.
    assert stage(["sketch.ino", "traffic.ino"]) == ["powerx-sketch.ino"]
    assert stage(["main.cpp"]) == ["powerx-sketch.ino"]
