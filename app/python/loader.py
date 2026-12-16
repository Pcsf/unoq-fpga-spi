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


def check_counter(call, words, bursts=1):
    """Word 2 is a frame counter the MCU increments every burst, starting from
    the file's value; check the last of the bursts sent since the load carried
    the value that follows. Returns the start value, or None for a one-word
    payload (no counter)."""
    if len(words) < 2:
        return None
    got = call("last_counter")
    if got < 0:
        raise LoadError("counter check: no burst sent since the last load")
    want = (words[1] + bursts - 1) & 0xFFFFFFFF
    if got != want:
        raise LoadError(f"counter is 0x{got:08X} after {bursts} burst(s), expected 0x{want:08X} "
                        f"(word 2 of the file + {bursts - 1})")
    return words[1]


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


def start_stream(call, rate_hz, count):
    """Ask the MCU to send the loaded burst count times, rate_hz per second;
    returns the period in us. The MCU refuses (negative burst time) if a burst
    cannot fit."""
    if rate_hz <= 0:
        raise LoadError(f"stream rate must be positive, got {rate_hz}")
    if count <= 0:
        raise LoadError(f"burst count must be positive, got {count}")
    period_us = call("start_stream", rate_hz, count)
    if period_us < 0:
        raise LoadError(f"{rate_hz} bursts/s needs a burst under {1_000_000 // rate_hz} us; "
                        f"this one takes {-period_us} us. Lower the rate or the word count")
    return period_us


def wait_stream(call, count, rate_hz, poll_s=0.2, clock=time.monotonic, sleep=time.sleep):
    """Keep the heartbeat going until the MCU has sent count bursts; returns the
    periods it missed. Gives up after twice the stream's nominal time plus 5 s."""
    deadline = clock() + 2 * count / rate_hz + 5
    while True:
        sent = call("stream_bursts")
        if sent >= count:
            return call("stream_overruns")
        if clock() >= deadline:
            raise LoadError(f"stream stopped at {sent} of {count} bursts")
        heartbeat(call, period_s=poll_s, sleep=sleep)
