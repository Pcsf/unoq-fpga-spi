# main.py - Linux (QRB2210) side of the Arduino UNO Q
# Reads 32-bit words from data.csv and pushes them to the MCU, which sends them
# to the FPGA over SPI at 5 MHz (see sketch.ino). Word 2 is a frame counter
# the MCU increments every burst, starting from its value in the file.

import pathlib
import sys
import time

from arduino.app_utils import App, Bridge

from loader import (LoadError, check_counter, heartbeat, load_words, loopback_errors,
                    measure_stream, send_words, start_stream, wait_for_mcu)
from words import read_words

DATA_FILE = pathlib.Path(__file__).parent / "data.csv"

# Base for numbers WITHOUT a 0x / 0b prefix. Use 16 for .mem/.coe-style files
# containing bare hex like DEADBEEF.
BARE_NUMBER_BASE = 10

# True only with D11 (MOSI) jumpered to D12 (MISO) and no FPGA connected.
LOOPBACK = False

# The whole array is sent this many times per second for as long as the app
# runs. Each burst must fit in one period: 18 words take ~119 us at 5 MHz.
RATE_HZ = 5000

# Bridge.call raises on failure and waits 10 s by default; a short timeout keeps
# the readiness poll responsive while the MCU boots.
PROBE_TIMEOUT_S = 1


def report_loopback(when):
    errors = loopback_errors(Bridge.call)
    verdict = "PASS" if errors == 0 else f"FAIL ({errors} bytes differ)"
    print(f"Loopback ({when}): {verdict}", flush=True)


def main():
    try:
        words = read_words(DATA_FILE, BARE_NUMBER_BASE)
    except ValueError as e:
        print(f"ERROR: {e}", flush=True)
        return 1
    print(f"Read {len(words)} words from {DATA_FILE.name}", flush=True)

    try:
        wait_for_mcu(lambda name: Bridge.call(name, timeout=PROBE_TIMEOUT_S))
        t0 = time.monotonic()
        load_words(Bridge.call, words)
        print(f"Loaded {len(words)} words in {time.monotonic() - t0:.2f} s", flush=True)

        n = send_words(Bridge.call, expected=len(words))
        print(f"Sent {n} words ({n * 4} bytes) at {Bridge.call('spi_hz') / 1e6:g} MHz", flush=True)
        start = check_counter(Bridge.call, words)
        if start is not None:
            print(f"Frame counter (word 2) starts at {start}", flush=True)
        if LOOPBACK:
            report_loopback("single burst")

        period_us = start_stream(Bridge.call, RATE_HZ)
        rate, overruns = measure_stream(Bridge.call)
        print(f"Streaming: target {RATE_HZ}/s (period {period_us} us, one burst "
              f"{Bridge.call('burst_time_us')} us), measured {rate:.0f}/s, {overruns} missed periods",
              flush=True)
        if LOOPBACK:
            report_loopback("while streaming")
    except LoadError as e:
        print(f"ERROR: {e}", flush=True)
        return 1
    return 0


if main() != 0:
    sys.exit(1)
# Beat once a second while the app runs: the MCU blinks its green LED and keeps
# streaming only while beats arrive, so stopping the app stops the stream.
App.run(user_loop=lambda: heartbeat(lambda name: Bridge.call(name, timeout=PROBE_TIMEOUT_S)))
