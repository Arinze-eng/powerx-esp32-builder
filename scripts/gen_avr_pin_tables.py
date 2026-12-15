#!/usr/bin/env python3
"""Extract Arduino digital pin -> {port, bit} tables from ArduinoCore-avr headers.

Handles both styles used by variants/*/pins_arduino.h:
  standard (328P):  "PD, /* 0 */"  + bit masks "_BV(0)"
  mega (2560):      "PE , // PE 0 ** 0 ** USART0_RX"
"""
import json
import re
import sys


def section(text, name):
    m = re.search(rf"{name}\[.*?\] = \{{(.*?)\}};", text, re.S)
    return m.group(1) if m else ""


def extract_ports(body):
    ports = []
    for line in body.splitlines():
        expr = line.split("//")[0].split("/*")[0].strip().rstrip(",").strip()
        if not expr or expr.startswith(("#", "*")):
            continue
        m = re.search(r"_?P([A-L])\b", expr)
        ports.append(m.group(1) if m else None)
    return ports


def extract_bits(body):
    bits = []
    for line in body.splitlines():
        expr = line.split("//")[0].split("/*")[0].strip().rstrip(",").strip()
        if not expr or expr.startswith(("#", "*")):
            continue
        m = re.search(r"_BV\(\s*(\d+)\s*\)", expr)
        if m:
            bits.append(int(m.group(1)))
            continue
        m = re.fullmatch(r"(0x[0-9A-Fa-f]+|\d+)", expr)
        if m:
            v = int(expr, 0)
            bits.append(v.bit_length() - 1 if v in (1, 2, 4, 8, 16, 32, 64, 128) else None)
        else:
            bits.append(None)
    return bits


def extract(path):
    text = open(path).read()
    ports = extract_ports(section(text, "digital_pin_to_port_PGM"))
    bits = extract_bits(section(text, "digital_pin_to_bit_mask_PGM"))
    table = {}
    for pin, (p, b) in enumerate(zip(ports, bits)):
        if p and b is not None:
            table[str(pin)] = [p, b]
    return table


def main():
    out = {"atmega328p": extract(sys.argv[1]), "atmega2560": extract(sys.argv[2])}
    out["atmega2560"] = {k: out["atmega2560"][k] for k in sorted(out["atmega2560"], key=int)}
    print(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main()
