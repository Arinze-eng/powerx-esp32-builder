"""Extract deterministic PowerX canvas events from an ESP32 source tree.

This is intentionally a conservative compile-time preview, not an emulator. It
captures literal calls and explicit PX markers; dynamic values must be emitted
by the sketch as PX markers and cannot be guessed from source safely.
"""
from __future__ import annotations

import base64
import pathlib
import re
from typing import Any

MAX_EVENTS = 400
MAX_BYTES = 512

_CALLS = re.compile(
    r"\b(digitalWrite|analogWrite|pinMode)\s*\(\s*(\d+)\s*,\s*([^\)]+)\)", re.I
)
_PX = re.compile(r"\bPX_(GPIO|PWM|PULL|TONE|ANALOG)\s*\(\s*([^\)]*)\)", re.I)
_DISP_CTRL = re.compile(r"\bPX_DISP_CTRL\s*\(\s*(0x[0-9a-f]+|\d+)\s*,\s*(0x[0-9a-f]+|\d+)\s*\)", re.I)
_DISP_BYTES = re.compile(r"\bPX_DISP_BYTES\s*\(\s*(0x[0-9a-f]+|\d+)\s*,\s*\{([^}]*)\}\s*,\s*(\d+)\s*\)", re.I)
_I2C = re.compile(r"\bPX_I2C_WRITE\s*\(\s*(0x[0-9a-f]+|\d+)\s*,\s*\{([^}]*)\}\s*\)", re.I)
_LCD_DECL = re.compile(r"LiquidCrystal_I2C\s+([A-Za-z_]\w*)\s*\(\s*(0x[0-9a-f]+|\d+)\s*,", re.I)
_LCD_PRINT = re.compile(r"\b([A-Za-z_]\w*)\s*\.\s*print\s*\(\s*\"((?:\\.|[^\"])*)\"\s*\)", re.I)


def _mask_comments(text: str) -> str:
    """Blank C/C++ comments without touching quoted strings or line positions."""
    out = list(text)
    i = 0
    quote = ""
    while i < len(text):
        if quote:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == quote:
                quote = ""
            i += 1
            continue
        if text[i] in ("'", '"'):
            quote = text[i]
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = len(text) if j < 0 else j
            for k in range(i, j): out[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = len(text) if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n": out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def _number(value: str) -> int | None:
    try:
        return int(value.strip(), 0)
    except ValueError:
        return None


def _event(at: float, op: str, pin: int, args: list[str]) -> dict[str, Any] | None:
    if pin < 0 or pin > 127 or not args or len(args) > MAX_BYTES:
        return None
    return {"at": round(max(0.0, min(10.0, at)), 3), "op": op, "pin": pin, "args": args}


def extract_source_trace(root: pathlib.Path) -> list[dict[str, Any]]:
    records: list[tuple[int, dict[str, Any]]] = []
    files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".ino", ".h", ".hpp", ".c", ".cc", ".cpp"})
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Remove comments so examples in prose cannot become hardware events;
        # preserve URLs and comment-like sequences inside string literals.
        text = _mask_comments(text)
        lcd_addresses = {m.group(1): _number(m.group(2)) for m in _LCD_DECL.finditer(text)}
        for line_no, line in enumerate(text.splitlines()):
            for match in _LCD_PRINT.finditer(line):
                addr = lcd_addresses.get(match.group(1))
                if addr is not None:
                    # Keep the transport contract JSON-safe and byte exact; the
                    # browser decodes this into HD44780 character bytes.
                    raw = bytes(match.group(2), "utf-8").decode("unicode_escape").encode("utf-8")
                    if len(raw) <= 256:
                        event = _event(0, "LCD_TEXT", addr & 0x7F, [base64.b64encode(raw).decode("ascii")])
                        if event: records.append((line_no, event))
            for match in _DISP_CTRL.finditer(line):
                addr, value = _number(match.group(1)), _number(match.group(2))
                if addr is not None and value is not None:
                    event = _event(0, "I2C_DISP", addr & 0x7F, [str(value & 0xFF | 0x100)])
                    if event: records.append((line_no, event))
            for match in _DISP_BYTES.finditer(line):
                addr, count = _number(match.group(1)), _number(match.group(3))
                values = [_number(x) for x in match.group(2).split(",") if x.strip()]
                if addr is not None and count is not None and len(values) >= count and all(v is not None for v in values[:count]):
                    event = _event(0, "I2C_DISP", addr & 0x7F, [str(int(v) & 0xFF) for v in values[:count]])
                    if event: records.append((line_no, event))
            for match in _I2C.finditer(line):
                addr = _number(match.group(1))
                values = [_number(x) for x in match.group(2).split(",") if x.strip()]
                if addr is not None and values and all(v is not None for v in values):
                    event = _event(0, "I2C_DISP", addr & 0x7F, [str(int(v) & 0xFF) for v in values])
                    if event: records.append((line_no, event))
            for match in _PX.finditer(line):
                args = [x.strip() for x in match.group(2).split(",")]
                kind = match.group(1).upper()
                pin = _number(args[0]) if args else None
                if pin is None: continue
                if kind == "GPIO" and len(args) == 2:
                    value = args[1].strip().upper()
                    numeric = _number(args[1])
                    event = _event(0, "GPIO", pin, ["1" if value == "HIGH" or numeric == 1 else "0"]) if value in {"HIGH", "LOW"} or numeric in {0, 1} else None
                elif kind == "PWM" and len(args) == 2:
                    duty = _number(args[1]); event = _event(0, "PWM_CHANGE", pin, ["1000", str(duty)]) if duty is not None else None
                elif kind == "PULL" and len(args) == 2 and args[1].lower() in {"up", "down", "off"}:
                    event = _event(0, "GPIO_SETUP", pin, ["in", "pud_" + args[1].lower()])
                elif kind == "TONE" and len(args) == 2 and _number(args[1]) is not None:
                    event = _event(0, "PWM_START", pin, [str(_number(args[1])), "50"])
                elif kind == "ANALOG" and len(args) == 2 and _number(args[1]) is not None:
                    event = _event(0, "ANALOG_VOLTAGE", pin, [str(_number(args[1]))])
                else: event = None
                if event: records.append((line_no, event))
            for match in _CALLS.finditer(line):
                pin, value = int(match.group(2)), match.group(3).strip()
                if match.group(1).lower() == "digitalwrite" and value in {"HIGH", "LOW", "1", "0"}:
                    event = _event(0, "GPIO", pin, ["1" if value in {"HIGH", "1"} else "0"])
                elif match.group(1).lower() == "analogwrite" and _number(value) is not None:
                    event = _event(0, "PWM_CHANGE", pin, ["1000", str(round(int(_number(value)) * 100 / 255))])
                elif match.group(1).lower() == "pinmode" and value in {"INPUT_PULLUP", "INPUT_PULLDOWN", "INPUT"}:
                    pull = {"INPUT_PULLUP": "pud_up", "INPUT_PULLDOWN": "pud_down", "INPUT": "pud_off"}[value]
                    event = _event(0, "GPIO_SETUP", pin, ["in", pull])
                else: event = None
                if event: records.append((line_no, event))
    if not records:
        return []
    out: list[dict[str, Any]] = []
    # These are compile-time source hints, not an execution trace. Assigning
    # times by lexical order falsely implies runtime scheduling; replay uses a
    # simultaneous zero-time preview unless a future runtime trace proves time.
    for _line, event in records[:MAX_EVENTS]:
        event["at"] = 0.0
        out.append(event)
    return out


if __name__ == "__main__":
    import argparse, json
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=pathlib.Path)
    args = parser.parse_args()
    print(json.dumps(extract_source_trace(args.root)))
