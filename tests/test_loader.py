import pytest

from loader import (LoadError, check_counter, heartbeat, load_words, loopback_errors,
                    send_words, start_stream, wait_for_mcu, wait_stream)


class FakeMcu:
    """Behaves like sketch.ino's RPCs, with knobs for the failure cases."""

    def __init__(self, max_words=8192, not_ready_calls=0, not_ready_raises=True,
                 drop_word_at=None, corrupt_bytes=0, mangle=None, burst_us=120, clock=None,
                 counter_skew=0, stall_at=None):
        self.max_words = max_words
        self.not_ready_calls = not_ready_calls
        self.not_ready_raises = not_ready_raises
        self.drop_word_at = drop_word_at
        self.corrupt_bytes = corrupt_bytes
        self.mangle = mangle
        self.burst_us = burst_us
        self.clock = clock or FakeClock()
        self.counter_skew = counter_skew
        self.stall_at = stall_at
        self.start = None
        self.singles = 0
        self.rate = 0
        self.count = 0
        self.t0 = 0.0
        self.words = []
        self.sent = None
        self.calls = []

    def call(self, name, *args):
        self.calls.append(name)
        if self.not_ready_calls > 0:
            self.not_ready_calls -= 1
            if self.not_ready_raises:
                raise TimeoutError("no answer")
            return None
        return getattr(self, name)(*args)

    def clear_words(self):
        self.words, self.sent, self.start, self.singles, self.count = [], None, None, 0, 0
        return 0

    def word_count(self):
        return len(self.words)

    def read_word(self, i):
        return self.words[i] if 0 <= i < len(self.words) else -1

    def load_word(self, w):
        if len(self.words) >= self.max_words:
            return -1
        if self.mangle:
            w = self.mangle(w)
        if len(self.words) == self.drop_word_at:
            self.drop_word_at = None
        else:
            self.words.append(w)
        return len(self.words)

    def _first_burst(self):
        if self.start is None and len(self.words) > 1:
            self.start = (self.words[1] + self.counter_skew) & 0xFFFFFFFF
        self.sent = list(self.words)

    def send_words(self):
        self._first_burst()
        self.singles += 1
        if len(self.words) > 1:
            self.sent[1] = self.last_counter()
        return len(self.words)

    def last_counter(self):
        n = self.singles + self.stream_bursts()
        return -1 if n == 0 or self.start is None else (self.start + n - 1) & 0xFFFFFFFF

    def heartbeat(self):
        return 0

    def start_stream(self, rate_hz, count):
        period_us = 1_000_000 // rate_hz
        if self.burst_us >= period_us:
            return -self.burst_us
        self._first_burst()
        self.rate, self.count, self.t0 = rate_hz, count, self.clock.t
        return period_us

    def stream_bursts(self):
        if self.count == 0:
            return 0
        n = min(self.count, 1 + int(self.rate * (self.clock.t - self.t0)))
        return n if self.stall_at is None else min(n, self.stall_at)

    def stream_overruns(self):
        return 0

    def loopback_errors(self):
        return -1 if self.sent is None else self.corrupt_bytes


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


WORDS = [0xDEADBEEF, 0xFFFFFFFF, 0x80000000, 0]


def test_full_cycle_with_clean_loopback():
    mcu = FakeMcu()
    wait_for_mcu(mcu.call)
    load_words(mcu.call, WORDS)
    assert send_words(mcu.call) == len(WORDS)
    assert mcu.sent == WORDS
    assert loopback_errors(mcu.call) == 0


@pytest.mark.parametrize("raises", [True, False])
def test_wait_retries_until_mcu_answers(raises):
    mcu, clock = FakeMcu(not_ready_calls=4, not_ready_raises=raises), FakeClock()
    wait_for_mcu(mcu.call, clock=clock.now, sleep=clock.sleep)
    assert mcu.calls == ["clear_words"] * 5
    assert clock.t == pytest.approx(2.0)


def test_wait_gives_up_after_timeout():
    mcu, clock = FakeMcu(not_ready_calls=10**6), FakeClock()
    with pytest.raises(LoadError, match="MCU did not answer"):
        wait_for_mcu(mcu.call, timeout_s=15, clock=clock.now, sleep=clock.sleep)
    assert 15 <= clock.t <= 15.5


def test_buffer_full_names_max_words():
    mcu = FakeMcu(max_words=3)
    with pytest.raises(LoadError, match=r"buffer full at word 3 of 4.*MAX_WORDS"):
        load_words(mcu.call, WORDS)


def test_lost_word_is_caught_by_readback():
    mcu = FakeMcu(drop_word_at=2)
    with pytest.raises(LoadError, match="MCU holds 3 words, expected 4"):
        load_words(mcu.call, WORDS)


def test_load_starts_from_an_empty_buffer():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    load_words(mcu.call, WORDS[:2])
    assert mcu.words == WORDS[:2]


def test_loopback_reports_mismatches():
    mcu = FakeMcu(corrupt_bytes=5)
    load_words(mcu.call, WORDS)
    send_words(mcu.call)
    assert loopback_errors(mcu.call) == 5


def test_loopback_without_burst_is_an_error():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    with pytest.raises(LoadError, match="no burst"):
        loopback_errors(mcu.call)


def test_send_count_mismatch_is_an_error():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    mcu.words.pop()
    with pytest.raises(LoadError, match="MCU sent 3 words, expected 4"):
        send_words(mcu.call, expected=4)


def test_mangled_high_word_is_caught_by_readback():
    mcu = FakeMcu(mangle=lambda w: w & 0x7FFFFFFF)
    with pytest.raises(LoadError, match=r"word 3 reads back as 0x00000000, expected 0x80000000"):
        load_words(mcu.call, [0, 1, 2, 0x80000000])


def test_first_word_mismatch_is_caught():
    mcu = FakeMcu(mangle=lambda w: w ^ 1 if w == 0xDEADBEEF else w)
    with pytest.raises(LoadError, match=r"word 0 reads back as 0xDEADBEEE, expected 0xDEADBEEF"):
        load_words(mcu.call, WORDS)


def test_heartbeat_calls_the_mcu_then_waits_one_period():
    mcu, clock = FakeMcu(), FakeClock()
    heartbeat(mcu.call, period_s=1.0, sleep=clock.sleep)
    assert mcu.calls == ["heartbeat"]
    assert clock.t == pytest.approx(1.0)


def test_heartbeat_survives_a_bridge_error(capsys):
    mcu, clock = FakeMcu(not_ready_calls=1), FakeClock()
    heartbeat(mcu.call, period_s=1.0, sleep=clock.sleep)
    assert "heartbeat failed" in capsys.readouterr().out
    assert clock.t == pytest.approx(1.0)


def test_start_stream_returns_the_period():
    mcu = FakeMcu()
    assert start_stream(mcu.call, 5000, 100) == 200
    assert (mcu.rate, mcu.count) == (5000, 100)


def test_start_stream_refuses_a_rate_the_burst_cannot_meet():
    mcu = FakeMcu(burst_us=230)
    with pytest.raises(LoadError, match=r"5000 bursts/s needs a burst under 200 us; this one takes 230 us"):
        start_stream(mcu.call, 5000, 100)


@pytest.mark.parametrize("rate", [0, -1])
def test_start_stream_rejects_non_positive_rates(rate):
    with pytest.raises(LoadError, match="rate must be positive"):
        start_stream(FakeMcu().call, rate, 100)


@pytest.mark.parametrize("count", [0, -1])
def test_start_stream_rejects_non_positive_counts(count):
    with pytest.raises(LoadError, match="burst count must be positive"):
        start_stream(FakeMcu().call, 5000, count)


def test_stream_stops_after_the_requested_bursts():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock)
    start_stream(mcu.call, 5000, 100)
    assert wait_stream(mcu.call, 100, 5000, clock=clock.now, sleep=clock.sleep) == 0
    clock.sleep(10)
    assert mcu.stream_bursts() == 100


def test_wait_stream_beats_until_the_last_burst():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock)
    start_stream(mcu.call, 5000, 20000)   # 4 s of stream
    wait_stream(mcu.call, 20000, 5000, poll_s=0.2, clock=clock.now, sleep=clock.sleep)
    assert mcu.calls.count("heartbeat") == 20
    assert clock.t == pytest.approx(4.0)


def test_wait_stream_gives_up_on_a_stalled_stream():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock, stall_at=40)
    start_stream(mcu.call, 5000, 100)
    with pytest.raises(LoadError, match="stream stopped at 40 of 100 bursts"):
        wait_stream(mcu.call, 100, 5000, clock=clock.now, sleep=clock.sleep)
    assert 5 <= clock.t <= 5.5


def test_counter_after_a_stream_is_the_start_plus_the_bursts_sent():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock)
    load_words(mcu.call, WORDS)
    start_stream(mcu.call, 5000, 100)
    wait_stream(mcu.call, 100, 5000, clock=clock.now, sleep=clock.sleep)
    assert mcu.call("last_counter") == 98   # 0xFFFFFFFF + 99, wrapped
    assert check_counter(mcu.call, WORDS, bursts=100) == WORDS[1]


def test_counter_after_a_short_stream_is_an_error():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock, stall_at=40)
    load_words(mcu.call, [7, 41, 9])
    start_stream(mcu.call, 5000, 100)
    clock.sleep(1)
    with pytest.raises(LoadError, match=r"counter is 0x00000050 after 100 burst\(s\), "
                                        r"expected 0x0000008C \(word 2 of the file \+ 99\)"):
        check_counter(mcu.call, [7, 41, 9], bursts=100)


def test_first_burst_carries_the_counter_start_from_word_2():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    send_words(mcu.call)
    assert mcu.sent[1] == WORDS[1]
    assert check_counter(mcu.call, WORDS) == WORDS[1]


def test_counter_increments_by_one_per_burst_and_wraps():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    send_words(mcu.call)
    send_words(mcu.call)
    assert mcu.sent[1] == 0   # 0xFFFFFFFF + 1
    assert mcu.sent[0] == WORDS[0] and mcu.sent[2:] == WORDS[2:]


def test_counter_not_starting_at_word_2_is_an_error():
    mcu = FakeMcu(counter_skew=1)
    load_words(mcu.call, [7, 41, 9])
    send_words(mcu.call)
    with pytest.raises(LoadError, match=r"counter is 0x0000002A after 1 burst\(s\), expected 0x00000029 \(word 2"):
        check_counter(mcu.call, [7, 41, 9])


def test_counter_check_without_a_burst_is_an_error():
    mcu = FakeMcu()
    load_words(mcu.call, WORDS)
    with pytest.raises(LoadError, match="no burst"):
        check_counter(mcu.call, WORDS)


def test_single_word_payload_has_no_counter():
    mcu = FakeMcu()
    load_words(mcu.call, [5])
    send_words(mcu.call)
    assert check_counter(mcu.call, [5]) is None
    assert mcu.calls[-1] == "send_words"
