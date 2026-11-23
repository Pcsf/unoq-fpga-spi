import pytest

from loader import (LoadError, check_counter, heartbeat, load_words, loopback_errors,
                    measure_stream, send_words, start_stream, wait_for_mcu)


class FakeMcu:
    """Behaves like sketch.ino's RPCs, with knobs for the failure cases."""

    def __init__(self, max_words=8192, not_ready_calls=0, not_ready_raises=True,
                 drop_word_at=None, corrupt_bytes=0, mangle=None, burst_us=120, clock=None,
                 counter_skew=0):
        self.max_words = max_words
        self.not_ready_calls = not_ready_calls
        self.not_ready_raises = not_ready_raises
        self.drop_word_at = drop_word_at
        self.corrupt_bytes = corrupt_bytes
        self.mangle = mangle
        self.burst_us = burst_us
        self.clock = clock
        self.counter_skew = counter_skew
        self.counter = None
        self.rate = 0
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
        self.words, self.sent, self.counter = [], None, None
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

    def send_words(self):
        self.sent = list(self.words)
        if len(self.words) > 1:
            if self.counter is None:
                self.counter = (self.words[1] + self.counter_skew) & 0xFFFFFFFF
            self.sent[1] = self.counter
            self.last = self.counter
            self.counter = (self.counter + 1) & 0xFFFFFFFF
        return len(self.words)

    def last_counter(self):
        return -1 if self.sent is None or len(self.words) < 2 else self.last

    def heartbeat(self):
        return 0

    def start_stream(self, rate_hz):
        period_us = 1_000_000 // rate_hz
        if self.burst_us >= period_us:
            return -self.burst_us
        self.rate = rate_hz
        return period_us

    def stream_bursts(self):
        return int(self.rate * self.clock.t)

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
    assert start_stream(mcu.call, 5000) == 200
    assert mcu.rate == 5000


def test_start_stream_refuses_a_rate_the_burst_cannot_meet():
    mcu = FakeMcu(burst_us=230)
    with pytest.raises(LoadError, match=r"5000 bursts/s needs a burst under 200 us; this one takes 230 us"):
        start_stream(mcu.call, 5000)


@pytest.mark.parametrize("rate", [0, -1])
def test_start_stream_rejects_non_positive_rates(rate):
    with pytest.raises(LoadError, match="rate must be positive"):
        start_stream(FakeMcu().call, rate)


def test_measure_stream_reports_the_achieved_rate():
    clock = FakeClock()
    mcu = FakeMcu(clock=clock)
    start_stream(mcu.call, 5000)
    rate, overruns = measure_stream(mcu.call, window_s=2.0, clock=clock.now, sleep=clock.sleep)
    assert rate == pytest.approx(5000)
    assert overruns == 0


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
    with pytest.raises(LoadError, match=r"counter started at 0x0000002A, expected 0x00000029 \(word 2"):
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
