#!/usr/bin/env node
/*
 * PowerX Actions-lane headless AVR simulation (avr8js).
 *
 * Runs the compiled sketch firmware natively in Node with the same avr8js
 * core the PowerX browser simulator uses, and reports bounded observations:
 * UART0 TX, output pin transitions and a simulated-time clock. No circuit,
 * analog sensors or other peripherals beyond the ones avr8js models.
 *
 * Usage:
 *   node avr8js-sim.cjs --hex <file.hex> --chip atmega328p|atmega2560|attiny85 \
 *     --out <result.json> --seconds <1..30> [--uart-input-b64 <base64>] \
 *     [--wall-seconds <60>]
 *
 * Exits 0 whenever a JSON result was written, including simulated runs that
 * ended early on the wall limit. Non-zero only on load/setup failures.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const {
  CPU,
  avrInstruction,
  AVRIOPort,
  AVRTimer,
  AVRADC,
  AVRUSART,
  AVREEPROM,
  portBConfig,
  portCConfig,
  portDConfig,
  portAConfig,
  portEConfig,
  portFConfig,
  portGConfig,
  portHConfig,
  portJConfig,
  portKConfig,
  portLConfig,
  timer0Config,
  timer1Config,
  timer2Config,
  usart0Config,
  adcConfig,
  eepromConfig,
  ATtinyTimer1,
  attinyTimer1Config,
} = require('avr8js');

// ── Intel HEX loader (byte image → 16-bit program words) ────────────────────

function parseIntelHex(text) {
  const bytes = new Map(); // full byte address -> value
  let highAddr = 0;
  for (const rawLine of text.split('\n')) {
    const line = rawLine.trim();
    if (!line.startsWith(':')) continue;
    const byteCount = parseInt(line.slice(1, 3), 16);
    const addr = parseInt(line.slice(3, 7), 16);
    const type = parseInt(line.slice(7, 9), 16);
    if (!Number.isInteger(byteCount) || !Number.isInteger(addr) || !Number.isInteger(type)) {
      throw new Error('Malformed Intel HEX line');
    }
    if (type === 0x00) {
      for (let i = 0; i < byteCount; i++) {
        const v = parseInt(line.slice(9 + i * 2, 11 + i * 2), 16);
        bytes.set(((highAddr << 16) | addr) + i, v);
      }
    } else if (type === 0x01) {
      break;
    } else if (type === 0x02) {
      highAddr = parseInt(line.slice(9, 13), 16) << 4;
    } else if (type === 0x04) {
      highAddr = parseInt(line.slice(9, 13), 16) << 16;
    }
    // Other record types (data, extended addresses beyond flash) are ignored.
  }
  return bytes;
}

// ── Board profiles ──────────────────────────────────────────────────────────

// Arduino digital pin -> [port letter, bit], generated from the official
// ArduinoCore-avr variant headers (variants/standard, variants/mega).
const PIN_TABLES = JSON.parse(process.env.POWERX_AVR_PIN_TABLES || fs.readFileSync(
  path.join(__dirname, 'avr-pin-tables.json'), 'utf8'));

// ATtiny85 uses PORTB register addresses distinct from the ATmega328P and a
// 1-word interrupt vector table (mirrors frontend/src/simulation/AVRSimulator.ts).
const TINY85_PORTB = { PIN: 0x36, DDR: 0x37, PORT: 0x38, externalInterrupts: [] };
const TINY85_TIMER0 = {
  bits: 8,
  captureInterrupt: 0,
  compAInterrupt: 0x0a,
  compBInterrupt: 0x0b,
  compCInterrupt: 0,
  ovfInterrupt: 0x05,
  TIFR: 0x58,
  OCRA: 0x49,
  OCRB: 0x48,
  OCRC: 0,
  ICR: 0,
  TCNT: 0x52,
  TCCRA: 0x4a,
  TCCRB: 0x53,
  TCCRC: 0,
  TIMSK: 0x59,
  TOV: 0b00000010,
  OCFA: 0b00010000,
  OCFB: 0b00001000,
  OCFC: 0,
  TOIE: 0b00000010,
  OCIEA: 0b00010000,
  OCIEB: 0b00001000,
  OCIEC: 0,
  ICIE: 0,
};
const TINY85_EEPROM = {
  eepromReadyInterrupt: 0x06, EECR: 0x3c, EEDR: 0x3d, EEARL: 0x3e, EEARH: 0x3f,
  eraseCycles: 28800, writeCycles: 28800,
};
// The ATmega2560 keeps USART0 at the same register offsets as the 328P but
// its interrupt vectors sit at the 2560's own table positions.
const MEGA_USART0 = {
  ...usart0Config,
  rxCompleteInterrupt: 0x32,
  dataRegisterEmptyInterrupt: 0x34,
  txCompleteInterrupt: 0x36,
};
const MEGA_TIMER0 = { ...timer0Config, compAInterrupt: 0x2a, compBInterrupt: 0x2c, ovfInterrupt: 0x2e };
const MEGA_TIMER1 = { ...timer1Config, captureInterrupt: 0x20, compAInterrupt: 0x22, compBInterrupt: 0x24, ovfInterrupt: 0x28 };
const MEGA_TIMER2 = { ...timer2Config, compAInterrupt: 0x1a, compBInterrupt: 0x1c, ovfInterrupt: 0x1e };
const MEGA_ADC = { ...adcConfig, adcInterrupt: 0x3a };
const MEGA_EEPROM = { ...eepromConfig, eepromReadyInterrupt: 0x3c };

const CHIPS = {
  atmega328p: {
    flashWords: 0x8000 / 2, sram: 2048, freqHz: 16_000_000,
    ports: { B: portBConfig, C: portCConfig, D: portDConfig },
    pinTable: PIN_TABLES.atmega328p,
  },
  atmega2560: {
    flashWords: 0x40000 / 2, sram: 8192, freqHz: 16_000_000,
    ports: {
      A: portAConfig, B: portBConfig, C: portCConfig, D: portDConfig, E: portEConfig,
      G: portGConfig, H: portHConfig, J: portJConfig, K: portKConfig, L: portLConfig,
    },
    timers: { timer0: MEGA_TIMER0, timer1: MEGA_TIMER1, timer2: MEGA_TIMER2,
      usart0: MEGA_USART0, adc: MEGA_ADC, eeprom: MEGA_EEPROM },
    pinTable: PIN_TABLES.atmega2560,
  },
  attiny85: {
    flashWords: 0x2000 / 2, sram: 512, freqHz: 16_000_000,
    ports: { B: TINY85_PORTB },
    pinTable: Object.fromEntries(
      [0, 1, 2, 3, 4, 5].map((p) => [String(p), ['B', p]])
    ),
  },
};

// ── CLI ─────────────────────────────────────────────────────────────────────

function arg(name, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : fallback;
}

function main() {
  const hexPath = arg('hex', null);
  const outPath = arg('out', '/tmp/avrsim-result.json');
  const chip = arg('chip', 'atmega328p');
  const profile = CHIPS[chip];
  const seconds = Math.min(30, Math.max(1, Number(arg('seconds', '5')) || 5));
  const wallLimitMs = Math.max(5000, Number(arg('wall-seconds', '60')) * 1000);
  const uartInput = arg('uart-input-b64', '')
    ? Buffer.from(String(arg('uart-input-b64')).trim(), 'base64')
    : Buffer.alloc(0);

  const write = (payload) => {
    fs.writeFileSync(outPath, JSON.stringify(payload));
  };

  if (!hexPath || !fs.existsSync(hexPath)) {
    write({ ok: false, error: 'No firmware hex file was produced for simulation.' });
    return 1;
  }
  if (!profile) {
    write({ ok: false, error: `Chip ${chip} is not supported by the Actions AVR simulator lane.` });
    return 1;
  }

  let program;
  try {
    const bytes = parseIntelHex(fs.readFileSync(hexPath, 'utf8'));
    program = new Uint16Array(profile.flashWords);
    for (const [addr, value] of bytes) {
      if (addr >= profile.flashWords * 2) continue;
      const word = addr >> 1;
      if (addr & 1) program[word] = (program[word] & 0xff) | (value << 8);
      else program[word] = (program[word] & 0xff00) | value;
    }
  } catch (err) {
    write({ ok: false, error: `Failed to load firmware hex: ${err.message}` });
    return 1;
  }

  const cpu = new CPU(program, profile.sram);
  const ports = {};
  for (const [letter, config] of Object.entries(profile.ports)) {
    ports[letter] = new AVRIOPort(cpu, config);
  }
  const timers = chip === 'attiny85'
    ? [new AVRTimer(cpu, TINY85_TIMER0), new ATtinyTimer1(cpu, attinyTimer1Config)]
    : [
        new AVRTimer(cpu, (profile.timers && profile.timers.timer0) || timer0Config),
        new AVRTimer(cpu, (profile.timers && profile.timers.timer1) || timer1Config),
        new AVRTimer(cpu, (profile.timers && profile.timers.timer2) || timer2Config),
      ];
  if (chip !== 'attiny85') {
    // ADC channels read 0 V unless a harness injects a value; harmless default.
    new AVRADC(cpu, (profile.timers && profile.timers.adc) || adcConfig);
  }
  new AVREEPROM(cpu, (profile.timers && profile.timers.eeprom) || eepromConfig);

  let uart = null;
  const uartTx = [];
  const MAX_UART = 65536;
  let uartTruncated = false;
  if (chip !== 'attiny85') {
    uart = new AVRUSART(cpu, (profile.timers && profile.timers.usart0) || usart0Config,
      profile.freqHz);
    uart.onByteTransmit = (value) => {
      if (uartTx.length >= MAX_UART) uartTruncated = true;
      else uartTx.push(value & 0xff);
    };
  }

  // Pin observation is polled from the emulated registers, so it needs no
  // avr8js listener API: outputs read PORT via the port instance, inputs use
  // pinState (high-Z inputs report the pull/external state).
  const pins = Object.entries(profile.pinTable)
    .map(([pin, [letter, bit]]) => ({ pin: Number(pin), letter, bit, port: ports[letter] }))
    .filter((entry) => entry.port);
  const lastValue = new Map();
  const gpioEvents = [];
  const MAX_GPIO_EVENTS = 1000;
  const MAX_GPIO_PER_CHUNK = 200;

  const readPin = (entry) => {
    const state = entry.port.pinState(entry.bit);
    return state === 1 || state === 3 ? 1 : 0;
  };
  const samplePins = (tMs) => {
    let budget = MAX_GPIO_PER_CHUNK;
    for (const entry of pins) {
      if (budget-- <= 0) break;
      const value = readPin(entry);
      const previous = lastValue.get(entry.pin);
      if (previous !== value) {
        lastValue.set(entry.pin, value);
        if (gpioEvents.length < MAX_GPIO_EVENTS) {
          gpioEvents.push({ pin: entry.pin, value, t_ms: Math.round(tMs * 100) / 100 });
        }
      }
    }
  };

  const totalCycles = Math.round(seconds * profile.freqHz);
  const CHUNK = 60_000;
  const startWall = Date.now();
  let rxIndex = 0;
  let nextRxAtMs = 25; // give the sketch a moment to run Serial.begin()
  let stopReason = 'time_limit';
  let simulatedMs = 0;

  while (cpu.cycles < totalCycles) {
    const end = Math.min(cpu.cycles + CHUNK, totalCycles);
    while (cpu.cycles < end) {
      avrInstruction(cpu);
      cpu.tick();
    }
    simulatedMs = (cpu.cycles / profile.freqHz) * 1000;
    if (uart && rxIndex < uartInput.length && simulatedMs >= nextRxAtMs) {
      // avr8js has no RX FIFO: feed one byte when the data register accepts it.
      if (uart.writeByte(uartInput[rxIndex])) {
        rxIndex += 1;
        nextRxAtMs = simulatedMs + 5;
      }
    }
    samplePins(simulatedMs);
    if (Date.now() - startWall > wallLimitMs) {
      stopReason = 'wall_time_limit';
      break;
    }
  }

  const raw = Buffer.from(uartTx).toString('utf8');
  const printable = Array.from(raw)
    .map((ch) => (ch === '\n' || ch === '\t' || (ch >= ' ' && ch !== '\u007f') ? ch : ''))
    .join('');

  write({
    ok: true,
    chip,
    board_freq_mhz: profile.freqHz / 1_000_000,
    duration_ms: Math.round(simulatedMs),
    stop_reason: stopReason,
    uart_output: printable,
    uart_truncated: uartTruncated,
    uart_rx_delivered: rxIndex,
    uart_rx_total: uartInput.length,
    gpio_events: gpioEvents,
    gpio_events_truncated: gpioEvents.length >= MAX_GPIO_EVENTS,
  });
  return 0;
}

process.exitCode = main();
