// sketch.ino - STM32U585 (MCU) side of the Arduino UNO Q
// Receives 32-bit words from Linux over Bridge and clocks them out to an FPGA
// on the header SPI (SPI2): D10 = CS, D11 = MOSI, D12 = MISO, D13 = SCK, 3.3 V logic.
// The burst is then sent a requested number of times at a fixed rate; word 2
// of each burst is a frame counter that goes up by one every burst.

#include <Arduino_RouterBridge.h>
#include <zephyr/kernel.h>
#include <zephyr/devicetree.h>
#include <zephyr/dt-bindings/pinctrl/stm32-pinctrl.h>

constexpr int      CS_PIN      = 10;       // D10
constexpr bool     CS_PER_WORD = false;    // false: one CS frame for the whole array
                                           // true:  CS toggles around each 32-bit word
constexpr size_t   MAX_WORDS   = 8192;     // 32 KB payload, twice (data + xfer);
                                           // the build reports ~511 KiB of sketch RAM
constexpr size_t   COUNTER_WORD = 1;       // word 2 of the file: frame counter, +1 every burst

// SCK = SPI2 kernel clock / 2^(SPI_MBR + 1). The kernel clock is PCLK1, which
// equals SYSCLK on this board (AHB and APB1 prescalers are 1).
constexpr uint32_t SPI_KERNEL_HZ = DT_PROP(DT_NODELABEL(rcc), clock_frequency);
constexpr uint32_t SPI_MBR       = 4;
constexpr uint32_t SPI_HZ        = SPI_KERNEL_HZ >> (SPI_MBR + 1);
static_assert(DT_PROP(DT_NODELABEL(rcc), ahb_prescaler) == 1 &&
              DT_PROP(DT_NODELABEL(rcc), apb1_prescaler) == 1, "SPI_HZ assumes PCLK1 == SYSCLK");
static_assert(SPI_HZ == 5000000, "SCK is expected to be 5 MHz");

// GPIO output speed of SCK, MOSI and CS (OSPEEDR field: 0 = low, 1 = medium,
// 2 = high, 3 = very high). It sets the edge rate on the wire.
constexpr uint32_t SPI_PIN_SPEED = 0;

constexpr uint32_t POLLS_PER_WORD = 10000;  // abandon a burst after this many FIFO polls per word

constexpr int      HEARTBEAT_LED   = LED3_G;  // green of RGB LED 3 (MCU side), active low
constexpr uint32_t BEAT_TIMEOUT_MS = 3000;    // LED off and stream stopped this long after the last beat
constexpr uint32_t BLINK_HALF_MS   = 500;     // 1 Hz blink while beats arrive
constexpr size_t   STREAM_STACK    = 1024;

alignas(4) static uint8_t data_buf[MAX_WORDS * 4];  // payload, big-endian (MSB first)
alignas(4) static uint8_t xfer_buf[MAX_WORDS * 4];  // each burst overwrites this copy with MISO data
static size_t  n_words = 0;
static size_t  sent_bytes = 0;             // size of the last burst; 0 = none since clear_words
static uint32_t burst_us = 0;              // duration of the last burst
static uint32_t burst_timeouts = 0;

// Counter value for the next burst; taken from the payload by the first burst
// after a load. Guarded by spi_lock, like everything burst() touches.
static uint32_t counter_next = 0;
static bool     counter_started = false;
static int64_t  last_counter = -1;         // value sent in the last burst; -1 = none since load

static volatile uint32_t last_beat_ms = 0;
static volatile bool     beat_seen    = false;

static volatile uint32_t stream_period_us = 0;  // 0 = not streaming
static volatile uint32_t stream_left = 0;       // bursts the stream still has to send
static int64_t next_burst_us = 0;          // deadline on the kernel uptime clock
static volatile uint32_t stream_bursts = 0;
static volatile uint32_t stream_overruns = 0;   // periods missed because a burst started late

// One burst at a time: the stream thread and the RPCs that touch the SPI or
// the transfer buffer all take this lock.
static struct k_mutex spi_lock;
static struct k_thread stream_thread_data;

// ---- SPI2 driven through its registers ----------------------------------
// Zephyr's driver handles one 8-bit frame per interrupt, leaving ~2.4 us of
// dead time after every byte; feeding the FIFO by polling keeps SCK continuous.
// Each 32-bit FIFO access moves four 8-bit frames, lowest address first, so the
// bytes leave in buffer order.

struct Spi {
  volatile uint32_t CR1, CR2, CFG1, CFG2, IER, SR, IFCR, AUTOCR, TXDR, res0[3], RXDR;
};
static Spi *const SPI2_REGS = (Spi *)DT_REG_ADDR(DT_NODELABEL(spi2));

constexpr uint32_t CR1_SPE = 1u << 0, CR1_CSTART = 1u << 9, CR1_SSI = 1u << 12;
constexpr uint32_t CFG1_DSIZE = 0x1Fu, CFG1_FTHLV = 0xFu << 5, CFG1_MBR = 7u << 28, CFG1_BPASS = 1u << 31;
constexpr uint32_t CFG2_COMM = 3u << 17, CFG2_MASTER = 1u << 22, CFG2_LSBFRST = 1u << 23,
                   CFG2_CPHA = 1u << 24, CFG2_CPOL = 1u << 25, CFG2_SSM = 1u << 26,
                   CFG2_SSIOP = 1u << 28, CFG2_SSOE = 1u << 29, CFG2_AFCNTR = 1u << 31;
constexpr uint32_t SR_RXP = 1u << 0, SR_TXP = 1u << 1, SR_EOT = 1u << 3;
constexpr uint32_t IFCR_ALL = 0xFF8u;

static void spi_init() {
  // Enable SPI2's bus clock, as named by the devicetree clocks cell.
  volatile uint32_t *rcc_enr = (volatile uint32_t *)(DT_REG_ADDR(DT_NODELABEL(rcc)) +
                                                     DT_CLOCKS_CELL(DT_NODELABEL(spi2), bus));
  *rcc_enr |= DT_CLOCKS_CELL(DT_NODELABEL(spi2), bits);

  Spi &s = *SPI2_REGS;
  s.CR1 &= ~CR1_SPE;
  s.CR1 = CR1_SSI;  // software NSS held inactive: CS is the D10 GPIO
  s.CFG1 = (s.CFG1 & ~(CFG1_DSIZE | CFG1_FTHLV | CFG1_MBR | CFG1_BPASS)) |
           (7u /* 8-bit frames */) | (3u << 5 /* FIFO threshold: 4 frames */) | (SPI_MBR << 28);
  // Master, mode 0, MSB first, full duplex; AFCNTR keeps SCK/MOSI driven low
  // between bursts instead of floating while the peripheral is disabled.
  s.CFG2 = (s.CFG2 & ~(CFG2_COMM | CFG2_LSBFRST | CFG2_CPHA | CFG2_CPOL | CFG2_SSIOP | CFG2_SSOE)) |
           CFG2_MASTER | CFG2_SSM | CFG2_AFCNTR;
}

// Full duplex in place: buf is sent and overwritten with what MISO returned.
// len must be a multiple of 4 (whole words).
static bool spi_transfer(uint8_t *buf, size_t len) {
  Spi &s = *SPI2_REGS;
  uint32_t *w = (uint32_t *)buf;
  const size_t n = len / 4;
  s.CR2 = len;  // TSIZE: 8-bit frames in this transfer
  s.CR1 |= CR1_SPE;
  s.CR1 |= CR1_CSTART;
  size_t tx = 0, rx = 0;
  uint32_t polls = 0;
  const uint32_t max_polls = (n + 1) * POLLS_PER_WORD;
  bool ok = true;
  while (rx < n) {
    const uint32_t sr = s.SR;
    if (tx < n && (sr & SR_TXP)) s.TXDR = w[tx++];
    if (sr & SR_RXP) w[rx++] = s.RXDR;
    if (++polls > max_polls) { ok = false; break; }
  }
  while (ok && !(s.SR & SR_EOT)) {
    if (++polls > max_polls) ok = false;
  }
  s.IFCR = IFCR_ALL;
  s.CR1 &= ~CR1_SPE;
  return ok;
}

static uint32_t get_be(const uint8_t *p) {
  return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

static void put_be(uint8_t *p, uint32_t w) {
  p[0] = (uint8_t)(w >> 24);
  p[1] = (uint8_t)(w >> 16);
  p[2] = (uint8_t)(w >> 8);
  p[3] = (uint8_t)(w);
}

static bool has_counter() {
  return n_words > COUNTER_WORD;
}

static void burst() {
  const size_t len = n_words * 4;
  memcpy(xfer_buf, data_buf, len);
  if (has_counter()) {
    if (!counter_started) {
      counter_next = get_be(&data_buf[COUNTER_WORD * 4]);
      counter_started = true;
    }
    put_be(&xfer_buf[COUNTER_WORD * 4], counter_next);
    last_counter = counter_next++;
  }
  const uint32_t t0 = micros();
  bool ok = true;
  if (CS_PER_WORD) {
    for (size_t i = 0; i < n_words; i++) {
      digitalWrite(CS_PIN, LOW);
      ok &= spi_transfer(&xfer_buf[i * 4], 4);
      digitalWrite(CS_PIN, HIGH);
    }
  } else {
    digitalWrite(CS_PIN, LOW);
    ok = spi_transfer(xfer_buf, len);
    digitalWrite(CS_PIN, HIGH);
  }
  burst_us = micros() - t0;
  if (!ok) burst_timeouts++;
  sent_bytes = len;
}

static int64_t uptime_us() {
  return k_ticks_to_us_floor64(k_uptime_ticks());
}

static bool alive() {
  return beat_seen && (millis() - last_beat_ms < BEAT_TIMEOUT_MS);
}

// ---- RPCs -----------------------------------------------------------------

// Called once a second by the Python side while the app runs.
int heartbeat() {
  last_beat_ms = millis();
  beat_seen = true;
  return 0;
}

// Also stops the stream, so the payload is never rewritten under a burst.
int clear_words() {
  stream_period_us = 0;
  k_mutex_lock(&spi_lock, K_FOREVER);
  n_words = 0;
  sent_bytes = 0;
  counter_started = false;
  last_counter = -1;
  k_mutex_unlock(&spi_lock);
  return 0;
}

int word_count() {
  return (int)n_words;
}

// Word i as stored in the payload buffer, or -1 if i is out of range.
int64_t read_word(uint32_t i) {
  if (i >= n_words) return -1;
  return get_be(&data_buf[i * 4]);
}

// Returns the new word count, or -1 if the buffer is full.
int load_word(uint32_t w) {
  if (n_words >= MAX_WORDS) return -1;
  put_be(&data_buf[n_words * 4], w);
  return (int)(++n_words);
}

// One burst of everything loaded so far.
int send_words() {
  k_mutex_lock(&spi_lock, K_FOREVER);
  burst();
  k_mutex_unlock(&spi_lock);
  return (int)n_words;
}

// Sends count bursts, rate_hz per second: the first one now, the rest from the
// stream thread while heartbeats keep arriving. Returns the period in us, or
// minus the measured burst time in us when one burst does not fit in a period
// (only that first burst is sent then).
int start_stream(uint32_t rate_hz, uint32_t count) {
  if (rate_hz == 0 || count == 0 || n_words == 0) return -1;
  const uint32_t period = 1000000 / rate_hz;
  stream_period_us = 0;
  k_mutex_lock(&spi_lock, K_FOREVER);
  burst();
  k_mutex_unlock(&spi_lock);
  if (burst_us >= period) return -(int)burst_us;
  stream_bursts = 1;
  stream_overruns = 0;
  stream_left = count - 1;
  heartbeat();
  next_burst_us = uptime_us() + period;
  if (stream_left != 0) {
    stream_period_us = period;
    // Out of its 1 ms idle sleep now, or it wakes after the first deadline.
    k_wakeup(&stream_thread_data);
  }
  return (int)period;
}

int burst_time_us() {
  return (int)burst_us;
}

int stream_bursts_rpc() {
  return (int)stream_bursts;
}

int stream_overruns_rpc() {
  return (int)stream_overruns;
}

// Counter value sent in the last burst, or -1 if no burst since clear_words.
int64_t last_counter_rpc() {
  k_mutex_lock(&spi_lock, K_FOREVER);
  const int64_t c = last_counter;
  k_mutex_unlock(&spi_lock);
  return c;
}

int spi_hz() {
  return (int)SPI_HZ;
}

// Bytes where MISO differed from what the last burst sent, or -1 if no burst
// was sent since clear_words. Meaningful only with D11 jumpered to D12.
int loopback_errors() {
  k_mutex_lock(&spi_lock, K_FOREVER);
  int errors = sent_bytes == 0 ? -1 : 0;
  uint8_t counter_be[4];
  put_be(counter_be, (uint32_t)last_counter);
  for (size_t i = 0; i < sent_bytes; i++) {
    const bool in_counter = has_counter() && i / 4 == COUNTER_WORD;
    const uint8_t sent = in_counter ? counter_be[i % 4] : data_buf[i];
    if (xfer_buf[i] != sent) errors++;
  }
  k_mutex_unlock(&spi_lock);
  return errors;
}

// Zephyr core 0.51.0 muxes D11 (PB15) to TIM1_CH3N for PWM after SPI2 has
// claimed it, so MOSI never reaches the pin. Restore SPI2's MOSI alternate
// function, decoded from spi2's devicetree pinctrl-0 (index 2 = MOSI).
// Sketches cannot link the pinctrl API, hence the GPIO register write.
static void claim_mosi_pin() {
  constexpr uint32_t pinmux = DT_PROP(DT_PHANDLE_BY_IDX(DT_NODELABEL(spi2), pinctrl_0, 2), pinmux);
  constexpr uint32_t af   = (pinmux >> STM32_MODE_SHIFT) & STM32_MODE_MASK;
  constexpr uint32_t line = (pinmux >> STM32_LINE_SHIFT) & STM32_LINE_MASK;
  constexpr uint32_t port = (pinmux >> STM32_PORT_SHIFT) & STM32_PORT_MASK;
  constexpr uintptr_t gpio_base = DT_REG_ADDR(DT_NODELABEL(gpioa)) + port * 0x400;  // ports 1 KiB apart

  volatile uint32_t *moder = (volatile uint32_t *)(gpio_base + 0x00);
  volatile uint32_t *afr   = (volatile uint32_t *)(gpio_base + (line < 8 ? 0x20 : 0x24));
  const uint32_t af_shift = (line % 8) * 4;
  *afr   = (*afr & ~(0xFu << af_shift)) | (af << af_shift);
  *moder = (*moder & ~(0x3u << (line * 2))) | (0x2u << (line * 2));  // alternate function mode
}

// After the pins are configured: configuring a pin writes its speed too.
static void set_spi_pin_speed() {
  constexpr uint32_t LINES[] = {13, 15, 9};  // PB13 = SCK (D13), PB15 = MOSI (D11), PB9 = CS (D10)
  volatile uint32_t *ospeedr = (volatile uint32_t *)(DT_REG_ADDR(DT_NODELABEL(gpiob)) + 0x08);
  uint32_t v = *ospeedr;
  for (const uint32_t line : LINES) {
    v = (v & ~(0x3u << (line * 2))) | (SPI_PIN_SPEED << (line * 2));
  }
  *ospeedr = v;
}

void setup() {
  claim_mosi_pin();
  pinMode(CS_PIN, OUTPUT);
  digitalWrite(CS_PIN, HIGH);
  set_spi_pin_speed();
  pinMode(HEARTBEAT_LED, OUTPUT);
  digitalWrite(HEARTBEAT_LED, HIGH);
  spi_init();
  k_mutex_init(&spi_lock);

  Bridge.begin();
  Bridge.provide("clear_words", clear_words);
  Bridge.provide("word_count", word_count);
  Bridge.provide("read_word", read_word);
  Bridge.provide("load_word", load_word);
  Bridge.provide("heartbeat", heartbeat);
  Bridge.provide("burst_time_us", burst_time_us);
  Bridge.provide("stream_bursts", stream_bursts_rpc);
  Bridge.provide("stream_overruns", stream_overruns_rpc);
  Bridge.provide("last_counter", last_counter_rpc);
  Bridge.provide("spi_hz", spi_hz);
  // These touch the SPI or the transfer buffer, so they run in loop() context,
  // between bursts.
  Bridge.provide_safe("send_words", send_words);
  Bridge.provide_safe("start_stream", start_stream);
  Bridge.provide_safe("loopback_errors", loopback_errors);
  start_stream_thread();
}

// Paces the stream. loop() cannot: the Bridge library sleeps 1 ms after every
// loop() call, and its two RPC pollers keep the CPU ~90 % busy, so a thread
// below them hardly runs. This cooperative thread outranks them: it sleeps to
// each deadline (kernel tick 100 us, so bursts start on a tick), sends, and
// sleeps again, leaving the rest of every period to the RPC threads.
static void stream_thread(void *, void *, void *) {
  for (;;) {
    const uint32_t period = stream_period_us;
    if (period == 0 || !alive()) {
      k_msleep(1);
      continue;
    }
    k_sleep(K_TIMEOUT_ABS_US(next_burst_us));
    const int64_t late = uptime_us() - next_burst_us;
    if (late >= period) {
      stream_overruns += late / period;
      next_burst_us += (late / period) * period;
    }
    k_mutex_lock(&spi_lock, K_FOREVER);
    if (stream_period_us != 0) {
      burst();
      stream_bursts++;
      if (--stream_left == 0) stream_period_us = 0;
    }
    k_mutex_unlock(&spi_lock);
    next_burst_us += period;
  }
}

static void start_stream_thread() {
  constexpr int STREAM_PRIORITY = -1;  // cooperative: above every preemptible thread
  k_thread_stack_t *stack = k_thread_stack_alloc(STREAM_STACK, 0);
  k_thread_create(&stream_thread_data, stack, STREAM_STACK, stream_thread,
                  NULL, NULL, NULL, STREAM_PRIORITY, 0, K_NO_WAIT);
}

void loop() {
  digitalWrite(HEARTBEAT_LED, alive() && ((millis() / BLINK_HALF_MS) & 1) ? LOW : HIGH);
}
