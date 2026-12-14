import json, sys, pathlib
sys.path.insert(0, str(pathlib.Path("scripts")))
import esp32_qemu_boot as m

# 1) monitor reply parsing
assert m.parse_monitor_words("0000003ff44004: 0x00000004", 1) == [4]
assert m.parse_monitor_words("0000003ff44004: 0x00000004 0x00000000", 2) == [4, 0]
assert m.parse_monitor_words("(qemu) ", 2) is None
print("parse_monitor_words OK")

# 2) levels from OUT/ENABLE
lv = m.gpio_levels_from(0b100, 0, 0b100, 0)   # GPIO2 high, enabled
assert lv[2] is True and lv[1] is False
# driven high but NOT output-enabled -> must not light
lv2 = m.gpio_levels_from(0b100, 0, 0, 0)
assert lv2[2] is False
print("gpio_levels_from OK")

# 3) edge collapse: only changes emitted
samples = [
    (0.0, {2: False}),
    (0.5, {2: True}),
    (1.0, {2: True}),   # no change
    (1.5, {2: False}),
]
ev = m.gpio_events_from_samples(samples)
assert [(e["at"], e["pin"], e["args"]) for e in ev] == [
    (0.0, 2, ["0"]), (0.5, 2, ["1"]), (1.5, 2, ["0"])], ev
assert all(e["op"] == "GPIO" for e in ev)
print("gpio_events_from_samples OK ->", json.dumps(ev))

# 4) pins above 31 (OUT1_REG) are captured
hi = m.gpio_levels_from(0, 0b10, 0, 0b10)     # GPIO33 high
assert hi[33] is True
print("high-pin capture OK")

# 5) event cap keeps head + final level per pin
many = [(i * 0.1, {2: bool(i % 2)}) for i in range(1000)]
capped = m.gpio_events_from_samples(many)
assert len(capped) <= m.GPIO_MAX_EVENTS, len(capped)
assert capped[-1]["pin"] == 2 and capped[-1]["args"] == ["1"], capped[-1]
print("cap OK ->", len(capped), "events, last:", capped[-1])

# 6) boot_image outcome carries program_gpio key
src = pathlib.Path("scripts/esp32_qemu_boot.py").read_text()
assert '"program_gpio": []' in src and "program_gpio=pins" in src
print("boot_image keys OK")
print("\nALL BUILDER GPIO TESTS PASSED")
