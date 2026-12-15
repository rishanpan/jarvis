"""Pinouts for the two boards Rishan actually uses, with the traps in words."""

from __future__ import annotations

import re
from typing import Dict, List, Optional

BOARDS: Dict[str, List[dict]] = {
    "uno": [
        {"pin": "D0", "alias": "RX", "role": "serial receive", "warn": "shared with USB serial"},
        {"pin": "D1", "alias": "TX", "role": "serial transmit", "warn": "blocks uploads if wired"},
        {"pin": "D2", "alias": "", "role": "digital / interrupt 0", "warn": ""},
        {"pin": "D3", "alias": "", "role": "digital / PWM / interrupt 1", "warn": ""},
        {"pin": "D4", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D5", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D6", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D7", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D8", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D9", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D10", "alias": "SS", "role": "digital / PWM / SPI", "warn": ""},
        {"pin": "D11", "alias": "MOSI", "role": "digital / PWM / SPI", "warn": ""},
        {"pin": "D12", "alias": "MISO", "role": "digital / SPI", "warn": ""},
        {"pin": "D13", "alias": "SCK", "role": "digital / SPI / onboard LED", "warn": "LED loads D13"},
        {"pin": "A0", "alias": "ADC0", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A1", "alias": "ADC1", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A2", "alias": "ADC2", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A3", "alias": "ADC3", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A4", "alias": "SDA", "role": "analogue / I2C data", "warn": ""},
        {"pin": "A5", "alias": "SCL", "role": "analogue / I2C clock", "warn": ""},
        {"pin": "5V", "alias": "", "role": "5 V rail", "warn": "do not feed 5 V into a 3.3 V part"},
        {"pin": "3V3", "alias": "", "role": "3.3 V rail", "warn": "50 mA limit"},
        {"pin": "VIN", "alias": "", "role": "external supply 7-12 V", "warn": "not a 5 V output"},
        {"pin": "GND", "alias": "", "role": "ground", "warn": ""},
        {"pin": "AREF", "alias": "", "role": "ADC reference", "warn": ""},
        {"pin": "RESET", "alias": "", "role": "reset, active low", "warn": ""},
    ],
    "nano": [
        {"pin": "D0", "alias": "RX", "role": "serial receive", "warn": "shared with USB serial"},
        {"pin": "D1", "alias": "TX", "role": "serial transmit", "warn": "blocks uploads if wired"},
        {"pin": "D2", "alias": "", "role": "digital / interrupt 0", "warn": ""},
        {"pin": "D3", "alias": "", "role": "digital / PWM / interrupt 1", "warn": ""},
        {"pin": "D4", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D5", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D6", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D7", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D8", "alias": "", "role": "digital", "warn": ""},
        {"pin": "D9", "alias": "", "role": "digital / PWM", "warn": ""},
        {"pin": "D10", "alias": "SS", "role": "digital / PWM / SPI", "warn": ""},
        {"pin": "D11", "alias": "MOSI", "role": "digital / PWM / SPI", "warn": ""},
        {"pin": "D12", "alias": "MISO", "role": "digital / SPI", "warn": ""},
        {"pin": "D13", "alias": "SCK", "role": "digital / SPI / onboard LED", "warn": ""},
        {"pin": "A0", "alias": "ADC0", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A1", "alias": "ADC1", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A2", "alias": "ADC2", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A3", "alias": "ADC3", "role": "analogue in 10-bit", "warn": ""},
        {"pin": "A4", "alias": "SDA", "role": "analogue / I2C data", "warn": ""},
        {"pin": "A5", "alias": "SCL", "role": "analogue / I2C clock", "warn": ""},
        {"pin": "A6", "alias": "ADC6", "role": "analogue in only", "warn": "no digital, no pull-up"},
        {"pin": "A7", "alias": "ADC7", "role": "analogue in only", "warn": "no digital, no pull-up"},
        {"pin": "5V", "alias": "", "role": "5 V rail from USB or VIN", "warn": ""},
        {"pin": "3V3", "alias": "", "role": "3.3 V rail", "warn": "50 mA limit"},
        {"pin": "GND", "alias": "", "role": "ground", "warn": ""},
    ],
    "esp32": [
        {"pin": "GPIO0", "alias": "BOOT", "role": "strapping, boot mode", "warn": "strapping pin: low at reset enters flashing"},
        {"pin": "GPIO1", "alias": "TX0", "role": "UART0 transmit", "warn": "serial console"},
        {"pin": "GPIO3", "alias": "RX0", "role": "UART0 receive", "warn": "serial console"},
        {"pin": "GPIO2", "alias": "", "role": "strapping / onboard LED on some boards", "warn": "strapping pin"},
        {"pin": "GPIO4", "alias": "", "role": "digital / touch", "warn": ""},
        {"pin": "GPIO5", "alias": "", "role": "strapping / VSPI SS", "warn": "strapping pin"},
        {"pin": "GPIO6", "alias": "SD_CLK", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO7", "alias": "SD_D0", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO8", "alias": "SD_D1", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO9", "alias": "SD_D2", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO10", "alias": "SD_D3", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO11", "alias": "SD_CMD", "role": "SPI flash", "warn": "do not use: flash"},
        {"pin": "GPIO12", "alias": "MTDI", "role": "strapping, flash voltage", "warn": "strapping pin"},
        {"pin": "GPIO13", "alias": "", "role": "digital / touch / JTAG", "warn": ""},
        {"pin": "GPIO14", "alias": "", "role": "digital / touch / JTAG", "warn": "outputs PWM at boot"},
        {"pin": "GPIO15", "alias": "", "role": "strapping / JTAG", "warn": "strapping pin"},
        {"pin": "GPIO16", "alias": "", "role": "digital", "warn": ""},
        {"pin": "GPIO17", "alias": "", "role": "digital", "warn": ""},
        {"pin": "GPIO18", "alias": "SCK", "role": "digital / VSPI clock", "warn": ""},
        {"pin": "GPIO19", "alias": "MISO", "role": "digital / VSPI MISO", "warn": ""},
        {"pin": "GPIO21", "alias": "SDA", "role": "digital / I2C data (default)", "warn": ""},
        {"pin": "GPIO22", "alias": "SCL", "role": "digital / I2C clock (default)", "warn": ""},
        {"pin": "GPIO23", "alias": "MOSI", "role": "digital / VSPI MOSI", "warn": ""},
        {"pin": "GPIO25", "alias": "DAC1", "role": "digital / DAC / ADC2", "warn": ""},
        {"pin": "GPIO26", "alias": "DAC2", "role": "digital / DAC / ADC2", "warn": ""},
        {"pin": "GPIO27", "alias": "", "role": "digital / touch / ADC2", "warn": ""},
        {"pin": "GPIO32", "alias": "", "role": "digital / touch / ADC1", "warn": ""},
        {"pin": "GPIO33", "alias": "", "role": "digital / touch / ADC1", "warn": ""},
        {"pin": "GPIO34", "alias": "", "role": "input only / ADC1", "warn": "input only: no output, no pull-up"},
        {"pin": "GPIO35", "alias": "", "role": "input only / ADC1", "warn": "input only: no output, no pull-up"},
        {"pin": "GPIO36", "alias": "VP", "role": "input only / ADC1", "warn": "input only: no output, no pull-up"},
        {"pin": "GPIO39", "alias": "VN", "role": "input only / ADC1", "warn": "input only: no output, no pull-up"},
        {"pin": "3V3", "alias": "", "role": "3.3 V rail", "warn": "not 5 V tolerant"},
        {"pin": "VIN", "alias": "5V", "role": "5 V input from USB", "warn": ""},
        {"pin": "GND", "alias": "", "role": "ground", "warn": ""},
    ],
}

ALIASES = {"arduino": "uno", "uno r3": "uno", "nano": "nano", "esp32 devkit": "esp32", "esp": "esp32"}


def normalise_board(name: str) -> str:
    cleaned = (name or "").strip().lower()
    return ALIASES.get(cleaned, cleaned if cleaned in BOARDS else "uno")


def lookup(board: str, query: str = "") -> List[dict]:
    """Rows matching a pin name, alias, or nothing at all (the whole board)."""
    rows = BOARDS.get(normalise_board(board), [])
    cleaned = re.sub(r"\s+", " ", (query or "").strip().lower())
    if not cleaned:
        return rows
    cleaned = cleaned.replace("a ", "a").replace("gpio ", "gpio")
    wanted = cleaned.replace(" ", "")
    exact = []
    partial = []
    for row in rows:
        names = {row["pin"].lower(), row["alias"].lower()}
        if wanted in names:
            exact.append(row)
            continue
        haystack = names | {f'{row["pin"]}{row["alias"]}'.lower()}
        if any(wanted in item for item in haystack if item):
            partial.append(row)
    if exact:
        return exact
    # "D1" used to match D10-D13 as well; shortest name first is the least wrong.
    partial.sort(key=lambda row: len(row["pin"]))
    return partial or rows


class PinoutWidget:
    kind = "pinout"
    title = "Pinout"

    def for_board(self, board: str = "uno", query: str = "") -> dict:
        name = normalise_board(board)
        rows = lookup(name, query)
        return {
            "board": name,
            "boards": list(BOARDS),
            "query": query,
            "rows": rows,
            "matched": bool(query) and len(rows) < len(BOARDS[name]),
        }
