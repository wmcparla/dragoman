// carrier.c on a PC: what it sends for a packet of spanning tree and for the LLDP frame of lldp.c.
#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "../main/lldp.h"

#define __sfr static uint8_t
#define __xdata
#define __code
#define __at(address)
#define R_BUSY transfer()
#define D_UNITS *move()
#define main carrier
#include "../carrier/carrier.c"
#undef main

static uint16_t regs[65536];
static uint8_t tx[80], got[8][80];
static int sends;

static uint8_t transfer(void)
{
    uint16_t a = R_AH << 8 | R_AL, v = R_WH << 8 | R_WL;
    if (R_GO == 3) {
        regs[a] = v;
        if (a == 0x1A0D) memcpy(got[sends++], tx, 80);
    } else {
        v = a == 0x1A56 ? sends : a >= 0x1A00 && a < 0x1B00 ? 0 : regs[a];
        R_RH = v >> 8, R_RL = v;
    }
    return 0;
}

static uint8_t *move(void)
{
    static uint8_t units;
    if (units) memcpy(tx, out, 8 * units), units = 0;
    return &units;
}

static void order(const uint8_t *b, uint16_t ports)
{
    sends = 0;
    for (int i = 0; i < 18; i++) put(OUT + i, b[2 * i] << 8 | b[2 * i + 1]);
    put(OUT_PORTS, ports);
    put(OUT_SEQ, get(OUT_ACK) + 1);
    transmit();
    assert(get(OUT_ACK) == get(OUT_SEQ));
}

static void spanning_tree(void)
{
    uint8_t b[36];
    for (int i = 0; i < 36; i++) b[i] = 100 + i;
    for (int i = 0; i < 4; i++) put(OUT_FLAGS + i, (0x10 + 2 * i) << 8 | (0x11 + 2 * i));
    order(b, 1 << 0 | 1 << 5);
    assert(sends == 2);
    for (int k = 0; k < 2; k++) {
        int port = k ? 5 : 0;
        uint8_t want[60] = {0x01, 0x80, 0xC2, 0, 0, 0, 119, 120, 121, 122, 123, 124, 0x88, 0x99, 0x04, 0, 0, 0x20, 0, 1 << port, 0, 39, 0x42, 0x42, 3};
        memcpy(want + 25, b, 35);
        want[29] = 0x10 + port, want[51] = port + 1;
        assert(!memcmp(got[k] + 8, want, 60) && got[k][7] == 68);
    }
}

static void lldp_frame(const uint8_t mac[6], const uint8_t from[6], int port)
{
    uint8_t b[LLDP_SIZE], *f = got[0] + 8;
    lldp_inside(b, mac, port);
    order(b, LLDP << 8 | 1 << (port - 1));
    assert(sends == 1 && f[19] == 1 << (port - 1));
    assert(!memcmp(f, (uint8_t[]){0x01, 0x80, 0xC2, 0, 0, 0x0E}, 6) && !memcmp(f + 6, from, 6));
    assert(!memcmp(f + 12, (uint8_t[]){0x88, 0x99, 0x04, 0, 0, 0x20, 0}, 7) && f[20] == 0x88 && f[21] == 0xCC);
    assert(!memcmp(f + 22, b, LLDP_SIZE));
    for (int i = 22 + LLDP_SIZE; i < 68; i++) assert(!f[i]);
    // the frame as it leaves, without the chip's tag, for another reader
    for (int i = 0; i < 68; i++) if (i < 12 || i >= 20) printf("%02x", f[i]);
    puts("");
}

int main(void)
{
    spanning_tree();
    lldp_frame((uint8_t[]){2, 0, 0, 0, 0, 9}, (uint8_t[]){2, 0, 0, 0, 0, 10}, 1);
    lldp_frame((uint8_t[]){2, 0, 0, 0, 0xFF, 0xFF}, (uint8_t[]){2, 0, 0, 1, 0, 0}, 8);
    spanning_tree();                   // and it is as before after an LLDP frame
    puts("carrier tests passed");
}
