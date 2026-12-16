# main.py - Linux (QRB2210) side of the Arduino UNO Q
# Reads 32-bit words from data.csv and pushes them to the MCU, which sends them
# to the FPGA over SPI at 5 MHz (see sketch.ino) a set number of times: once
# when the app starts, then once for every request the `send` command leaves.
# Word 2 is a frame counter the MCU increments every burst, starting from its
# value in the file.

import pathlib
import time

from arduino.app_utils import App, Bridge

from loader import (LoadError, check_counter, heartbeat, load_words, loopback_errors,
                    start_stream, wait_for_mcu, wait_stream)
from words import read_count, read_words, write_result

DATA_FILE = pathlib.Path(__file__).parent / "data.csv"

# Bursts sent per run. A request is COUNT_FILE: `send` writes it, with another
# number for that run or empty for the default, and reads the run's report
# from RESULT_FILE.
DEFAULT_BURSTS = 100
COUNT_FILE = pathlib.Path(__file__).parent / "count.txt"
RESULT_FILE = pathlib.Path(__file__).parent / "result.txt"
POLL_S = 0.5

# Base for numbers WITHOUT a 0x / 0b prefix. Use 16 for .mem/.coe-style files
# containing bare hex like DEADBEEF.
BARE_NUMBER_BASE = 10

# True only with D11 (MOSI) jumpered to D12 (MISO) and no FPGA connected.
LOOPBACK = False

# Bursts per second. Each burst must fit in one period: 18 words take ~119 us
# at 5 MHz.
RATE_HZ = 5000

# Bridge.call raises on failure and waits 10 s by default; a short timeout keeps
# the readiness poll responsive while the MCU boots.
PROBE_TIMEOUT_S = 1


def probe(name):
    return Bridge.call(name, timeout=PROBE_TIMEOUT_S)


def run(count):
    """Load the file and send it count times; returns the report line. A failure
    is reported, not raised, so the app stays up for the next request."""
    try:
        words = read_words(DATA_FILE, BARE_NUMBER_BASE)
        print(f"Read {len(words)} words from {DATA_FILE.name}", flush=True)
        wait_for_mcu(probe)
        t0 = time.monotonic()
        load_words(Bridge.call, words)
        print(f"Loaded {len(words)} words in {time.monotonic() - t0:.2f} s", flush=True)

        period_us = start_stream(Bridge.call, RATE_HZ, count)
        overruns = wait_stream(Bridge.call, count, RATE_HZ)
        start = check_counter(Bridge.call, words, bursts=count)
        report = (f"Sent: {count} bursts of {len(words)} words at {RATE_HZ}/s (period {period_us} us, "
                  f"one burst {Bridge.call('burst_time_us')} us, SCK {Bridge.call('spi_hz') / 1e6:g} MHz), "
                  f"{overruns} missed periods")
        if start is not None:
            report += f", frame counter {start} to {(start + count - 1) & 0xFFFFFFFF}"
        if LOOPBACK:
            errors = loopback_errors(Bridge.call)
            if errors:
                raise LoadError(f"loopback: {errors} bytes differ in the last burst")
            report += ", loopback PASS"
    except (ValueError, LoadError, TimeoutError) as e:
        report = f"ERROR: {e}"
    print(report, flush=True)
    return report


def poll():
    """Serve a pending request, then beat: the MCU blinks its green LED while
    beats arrive, so the LED shows the app is up and taking requests."""
    if COUNT_FILE.exists():
        try:
            report = run(read_count(COUNT_FILE, DEFAULT_BURSTS))
        except ValueError as e:
            report = f"ERROR: {e}"
            print(report, flush=True)
        write_result(RESULT_FILE, report)
    heartbeat(probe, period_s=POLL_S)


# A request left while the app was down must not replace the default run.
COUNT_FILE.unlink(missing_ok=True)
RESULT_FILE.unlink(missing_ok=True)
write_result(RESULT_FILE, run(DEFAULT_BURSTS))
App.run(user_loop=poll)
