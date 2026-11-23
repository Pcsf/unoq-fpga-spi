# loader.py - drive the sketch's RPCs: wait for the MCU, load, send, check.
# `call(name, *args)` is Bridge.call on the board and a fake in the tests.

import time


class LoadError(RuntimeError):
    pass


def wait_for_mcu(call, timeout_s=15.0, poll_s=0.5, clock=time.monotonic, sleep=time.sleep):
    """The sketch may still be booting right after the app starts."""
    deadline = clock() + timeout_s
    while True:
        try:
            if call("clear_words") == 0:
                return
        except Exception:
            pass
        if clock() >= deadline:
            raise LoadError(f"MCU did not answer over Bridge within {timeout_s:g} s")
        sleep(poll_s)


def load_words(call, words):
    call("clear_words")
    for i, w in enumerate(words):
        if call("load_word", w) < 0:
            raise LoadError(f"MCU buffer full at word {i} of {len(words)}; "
                            "raise MAX_WORDS in sketch.ino")
    held = call("word_count")
    if held != len(words):
        raise LoadError(f"MCU holds {held} words, expected {len(words)}")
    for i in sorted({0, len(words) - 1}):
        got = call("read_word", i)
        if got != words[i]:
            raise LoadError(f"word {i} reads back as 0x{got:08X}, expected 0x{words[i]:08X}")


def send_words(call, expected=None):
    n = call("send_words")
    if expected is not None and n != expected:
        raise LoadError(f"MCU sent {n} words, expected {expected}")
    return n


def check_counter(call, words):
    """Word 2 is a frame counter the MCU increments every burst, starting from
    the file's value; check the burst just sent carried that start value.
    Returns it, or None for a one-word payload (no counter)."""
    if len(words) < 2:
        return None
    got = call("last_counter")
    if got < 0:
        raise LoadError("counter check: no burst sent since the last load")
    if got != words[1]:
        raise LoadError(f"counter started at 0x{got:08X}, expected 0x{words[1]:08X} "
                        "(word 2 of the file)")
    return got


def loopback_errors(call):
    errors = call("loopback_errors")
    if errors < 0:
        raise LoadError("loopback check: no burst sent since the last load")
    return errors


def heartbeat(call, period_s=1.0, sleep=time.sleep):
    """One beat per period; the sketch blinks its LED while beats keep arriving.
    A failed beat is reported, not raised, so a Bridge hiccup does not end the app."""
    try:
        call("heartbeat")
    except Exception as e:
        print(f"heartbeat failed: {e}", flush=True)
    sleep(period_s)


def start_stream(call, rate_hz):
    """Ask the MCU to repeat the loaded burst rate_hz times per second; returns
    the period in us. The MCU refuses (negative burst time) if a burst cannot fit."""
    if rate_hz <= 0:
        raise LoadError(f"stream rate must be positive, got {rate_hz}")
    period_us = call("start_stream", rate_hz)
    if period_us < 0:
        raise LoadError(f"{rate_hz} bursts/s needs a burst under {1_000_000 // rate_hz} us; "
                        f"this one takes {-period_us} us. Lower the rate or the word count")
    return period_us


def measure_stream(call, window_s=1.0, clock=time.monotonic, sleep=time.sleep):
    """Bursts per second and missed deadlines over window_s, from the MCU's counters."""
    b0, o0, t0 = call("stream_bursts"), call("stream_overruns"), clock()
    sleep(window_s)
    b1, o1, t1 = call("stream_bursts"), call("stream_overruns"), clock()
    return (b1 - b0) / (t1 - t0), o1 - o0
