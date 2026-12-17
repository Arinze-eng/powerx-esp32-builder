import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from esp32_source_trace import extract_source_trace


def test_extracts_common_literal_arduino_calls_and_explicit_i2c(tmp_path):
    (tmp_path / "powerx-sketch.ino").write_text(
        """
        void setup() {
          pinMode(2, OUTPUT);
          pinMode(4, INPUT_PULLUP);
          digitalWrite(2, HIGH);
          analogWrite(25, 128);
          PX_DISP_CTRL(0x3c, 0x00);
          PX_DISP_BYTES(0x3c, {0x21, 0xff}, 2);
          PX_I2C_WRITE(0x27, {0x4c, 0x4d});
        }
        """,
        encoding="utf-8",
    )
    events = extract_source_trace(tmp_path)
    assert {event["op"] for event in events} >= {"GPIO", "PWM_CHANGE", "GPIO_SETUP", "I2C_DISP"}
    display = [event for event in events if event["op"] == "I2C_DISP" and event["pin"] == 0x3c]
    assert display[0]["args"] == ["256"]
    assert ["255", "255"] not in [event["args"] for event in display]
    assert any(event["pin"] == 0x27 and event["args"] == ["76", "77"] for event in events)


def test_trace_is_bounded_and_ignores_comments(tmp_path):
    source = "// digitalWrite(2, HIGH)\n" + "\n".join("digitalWrite(2, %s);" % ("HIGH" if i % 2 else "LOW") for i in range(600))
    (tmp_path / "powerx-sketch.ino").write_text(source, encoding="utf-8")
    events = extract_source_trace(tmp_path)
    assert len(events) <= 400
    assert all(0 <= event["at"] <= 10 for event in events)


def test_liquid_crystal_i2c_literal_print_is_replayed(tmp_path):
    (tmp_path / "powerx-sketch.ino").write_text(
        'LiquidCrystal_I2C lcd(0x27, 16, 2);\nvoid loop() { lcd.print("HELLO"); }\n',
        encoding="utf-8",
    )
    events = extract_source_trace(tmp_path)
    assert events == [{"at": 0.0, "op": "LCD_TEXT", "pin": 0x27, "args": ["SEVMTE8="]}]


def test_strings_are_not_corrupted_and_source_order_does_not_invent_timing(tmp_path):
    (tmp_path / "powerx-sketch.ino").write_text(
        'const char* url = "https://host/path/*literal*/";\n'
        'PX_GPIO(2, HIGH);\nPX_GPIO(4, 0);\n// digitalWrite(9, HIGH)\n',
        encoding="utf-8",
    )
    events = extract_source_trace(tmp_path)
    assert [(e["pin"], e["args"][0]) for e in events] == [(2, "1"), (4, "0")]
    assert all(event["at"] == 0.0 for event in events)


def test_px_gpio_rejects_non_boolean_numeric_values(tmp_path):
    (tmp_path / "powerx-sketch.ino").write_text("PX_GPIO(2, 2);\nPX_GPIO(4, LOW);\n")
    assert extract_source_trace(tmp_path) == [{"at": 0.0, "op": "GPIO", "pin": 4, "args": ["0"]}]
