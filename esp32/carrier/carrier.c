// Runs in the switch chip's own 8051. Carries spanning tree packets between the ports and a mailbox of registers that the ESP32 reads and writes over its two
// wires. It decides nothing about the tree; only whose packet goes first when more come than the ESP32 can fetch.
#include <stdint.h>

__sfr __at(0xA0) R_GO;                 // 1 read, 3 write
__sfr __at(0xA1) R_BUSY;
__sfr __at(0xA2) R_AH;
__sfr __at(0xA3) R_AL;
__sfr __at(0xA4) R_WH;
__sfr __at(0xA5) R_WL;
__sfr __at(0xA6) R_RH;
__sfr __at(0xA7) R_RL;
__sfr __at(0xB3) D_XL;                 // copies between memory and the network port's buffer, in units of 8 bytes
__sfr __at(0xB4) D_XH;
__sfr __at(0xB5) D_NL;
__sfr __at(0xB6) D_NH;                 // bit 7: towards the network port
__sfr __at(0xB7) D_UNITS;              // starts it; 0 when done
__sfr __at(0xA8) IE_;

#define CPU_PORT 10
enum { BEAT, COUNTS, IN_SEQ, IN_ACK, IN, OUT_SEQ = IN + 18, OUT_ACK, OUT_PORTS, OUT_FLAGS, OUT = OUT_FLAGS + 4, CAME = OUT + 18, WORDS = CAME + 8 };   // CAME: spanning tree packets since the start, by port
#define MARK 0xA700                    // in BEAT. To be changed with this program, here and in tree.c: the ESP32 then replaces an older one that is still running

static uint16_t rd(uint16_t a)
{
    R_AH = a >> 8;
    R_AL = a;
    R_GO = 1;
    while (R_BUSY) {}
    return (uint16_t)R_RH << 8 | R_RL;
}

static void wr(uint16_t a, uint16_t v)
{
    R_AH = a >> 8;
    R_AL = a;
    R_WH = v >> 8;
    R_WL = v;
    R_GO = 3;
    while (R_BUSY) {}
}

// The mailbox: the address and count registers of the packet generators of ports 0 to 7, 7 each, which nothing else uses.
static uint16_t box(uint8_t i) { return ((uint16_t)(i / 7) << 5) + 3 + i % 7; }
static uint16_t get(uint8_t i) { return rd(box(i)); }
static void put(uint8_t i, uint16_t v) { wr(box(i), v); }

static __xdata __at(0x1008) uint8_t in[160];
static __xdata __at(0x1100) uint8_t out[8 + 72];      // 8 bytes for the network port, then the frame
static uint8_t sent, taken, frames, busy;
// The packet that goes into the mailbox next. One for each port would be simpler, but nobody has measured how much memory there is beyond what is used here.
#define NOBODY 0xFF
static uint8_t next[36], from, waited[8];   // waited: packets of other ports handed over since this port's last one
static uint16_t came[8];
static uint16_t last;

static void copy(uint16_t x, uint16_t n, uint8_t units)
{
    D_XL = x;
    D_XH = x >> 8;
    D_NL = n;
    D_NH = n >> 8;
    D_UNITS = units;
    while (D_UNITS) {}
}

static void nic_init(void)
{
    wr(0x1322, rd(0x1322) | 0x0020);
    wr(0x1322, rd(0x1322) & ~0x0020);
    wr(0x130C, rd(0x130C) | 0x0400);
    wr(0x1A46, 0xFF);
    wr(0x1A47, 0x02);
    wr(0x1A44, 0xFE);
    wr(0x1A45, 0x03);
    wr(0x1A48, 0x04);
    wr(0x1A17, 0x00);
    wr(0x1A5C, 0x01);
    wr(0x1A16, 0x01);
    wr(0x1A15, 0x03);
}

static void receive(void)
{
    uint16_t p;
    uint8_t i, port;
    if (!rd(0x1A04) && !rd(0x1A05)) return;
    p = (rd(0x1A51) << 8 | rd(0x1A50)) << 3;
    frames++;
    p += 8;
    if (p >= 0x1800) p -= 0x1800;
    copy((uint16_t)in, p, 9);          // 72 bytes: more than a packet of spanning tree has
    wr(0x1A0C, 1);
    // 01-80-C2-00-00-00, the chip's own tag with the port, a length, 42-42-03
    if (in[0] != 0x01 || in[1] != 0x80 || in[2] != 0xC2 || in[5] || in[12] != 0x88 || in[13] != 0x99 || in[22] != 0x42 || in[23] != 0x42) return;
    port = in[19] & 0x0F;
    if (port > 7) return;
    came[port]++;
    // The place goes to the port that has waited longest, so one that sends all the time cannot keep the others out. Of one port the newest packet counts.
    if (from != NOBODY && from != port && waited[port] <= waited[from]) return;
    for (i = 0; i < 36; i++) next[i] = in[25 + i];
    from = port;
}

static void hand_over(void)
{
    uint8_t i;
    if (from == NOBODY || (uint8_t)get(IN_ACK) != taken) return;   // the last one was not read yet
    for (i = 0; i < 18; i++) put(IN + i, (uint16_t)next[2 * i] << 8 | next[2 * i + 1]);
    for (i = 0; i < 8; i++) if (waited[i] < 255) waited[i]++;
    waited[from] = 0;
    taken++;
    put(IN_SEQ, (uint16_t)from << 8 | taken);
    from = NOBODY;
}

static void send(uint8_t port)
{
    uint16_t p;
    uint8_t i;
    out[8 + 18] = 0;
    out[8 + 19] = 1 << port;
    p = get(OUT_FLAGS + (port >> 1));
    out[8 + 25 + 4] = port & 1 ? p : p >> 8;          // the flags, and the port's own number, are all that differs between ports
    out[8 + 25 + 26] = port + 1;
    for (i = 0; busy && i < 255 && rd(0x1A56) == last; i++) {}
    p = (rd(0x1A53) << 8 | rd(0x1A52)) << 3;
    out[0] = sent++;
    out[1] = 0x07;
    out[2] = out[3] = out[4] = out[5] = out[6] = 0;
    out[7] = 68;
    copy((uint16_t)out, p | 0x8000, 10);
    last = rd(0x1A56);
    busy = 1;
    wr(0x1A0D, 1);
}

static void transmit(void)
{
    static __code const uint8_t start[] = {0x01, 0x80, 0xC2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x88, 0x99, 0x04, 0x00, 0x00, 0x20, 0, 0, 0, 39, 0x42, 0x42, 0x03};
    uint16_t want = get(OUT_SEQ), v;
    uint8_t i, ports;
    if (want == get(OUT_ACK)) return;
    for (i = 0; i < 80; i++) out[i] = 0;
    for (i = 0; i < sizeof start; i++) out[8 + i] = start[i];
    for (i = 0; i < 18; i++) {
        v = get(OUT + i);
        out[8 + 25 + 2 * i] = v >> 8;
        out[8 + 26 + 2 * i] = v;
    }
    for (i = 0; i < 6; i++) out[8 + 6 + i] = out[8 + 25 + 19 + i];   // from this bridge's own address, in its ID
    ports = get(OUT_PORTS);
    for (i = 0; i < 8; i++) if (ports >> i & 1) send(i);
    put(OUT_ACK, want);
}

void main(void)
{
    uint8_t i;
    uint16_t beat = 0;
    IE_ = 0;
    sent = taken = frames = busy = 0;
    from = NOBODY;
    for (i = 0; i < 8; i++) waited[i] = 0, came[i] = 0;
    for (i = 0; i < WORDS; i++) put(i, 0);
    nic_init();
    for (;;) {
        receive();
        hand_over();
        transmit();
        if (!(uint8_t)++beat) {
            put(BEAT, beat >> 8 | MARK);
            put(COUNTS, (uint16_t)frames << 8 | sent);
            for (i = 0; i < 8; i++) put(CAME + i, came[i]);   // not with every packet: the ESP32 reads until two readings agree
        }
    }
}
