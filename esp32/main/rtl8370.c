#include "rtl8370.h"

#include <string.h>

// Raw transfers; the tests bring their own.
bool bus_init(int sda, int scl);
bool bus_read(uint16_t reg, uint16_t *value);
bool bus_write(uint16_t reg, uint16_t value);

enum {
    R_TABLE_CTRL = 0x0500, R_TABLE_ADDR = 0x0501, R_TABLE_STATUS = 0x0502, R_TABLE_DATA = 0x0520,
    R_MIB_DATA = 0x1000, R_MIB_ADDR = 0x1004, R_MIB_CTRL = 0x1005,
    R_CHIP_ID = 0x1300, R_PORT_STATUS = 0x1352, R_MAGIC = 0x13C2,
    R_OCP_PAGE = 0x1D15, R_PHY_CMD = 0x1F00, R_PHY_BUSY = 0x1F01, R_PHY_ADDR = 0x1F02, R_PHY_DATA = 0x1F04,
};
#define TRIES 4

static unsigned retries;
static bool failed;                    // set by any transfer that did not work; checked once per reading

unsigned sw_retries(void) { return retries; }

static void wr(uint16_t reg, uint16_t v)
{
    for (int i = 0; i < TRIES && !failed; i++) {
        if (bus_write(reg, v)) return;
        retries++;
    }
    failed = true;
}

static uint16_t rd(uint16_t reg)
{
    uint16_t v = 0;
    for (int i = 0; i < TRIES && !failed; i++) {
        if (bus_read(reg, &v)) return v;
        retries++;
    }
    failed = true;
    return 0;
}

// The bus has no checksum: a value that holds still is read until two readings in a row agree.
static uint16_t rd_sure(uint16_t reg)
{
    uint16_t a = rd(reg);
    for (int i = 0; i < TRIES && !failed; i++) {
        uint16_t b = rd(reg);
        if (a == b) return a;
        retries++;
        a = b;
    }
    failed = true;
    return 0;
}

static void wait_clear(uint16_t reg, uint16_t mask)
{
    for (int i = 0; i < 100 && !failed; i++)
        if (!(rd(reg) & mask)) return;
    failed = true;
}

static uint16_t phy_control(int port)
{
    const uint16_t ocp = 0xA400;       // the port's register 0
    wait_clear(R_PHY_BUSY, 0xFFFF);
    uint16_t page = rd_sure(R_OCP_PAGE);
    wr(R_OCP_PAGE, (page & ~0x0FC0) | (ocp >> 10) << 6);
    wr(R_PHY_ADDR, 0x2000 | ((ocp >> 6) & 15) << 8 | port << 5 | ((ocp >> 1) & 31));
    wr(R_PHY_CMD, 1);
    wait_clear(R_PHY_BUSY, 0xFFFF);
    return rd_sure(R_PHY_DATA);
}

// A counter: `off` is its place in the port's block, `words` its length, both in 16-bit words. Writing the address latches the values.
static uint64_t counter(int port, int off, int words)
{
    off += 0x7C * port;
    wr(R_MIB_ADDR, (off >> 2) + 1);    // an address written twice is not read again, so go by way of another
    wr(R_MIB_ADDR, off >> 2);
    wait_clear(R_MIB_CTRL, 1);
    uint16_t reg = R_MIB_DATA + (words == 4 ? 3 : (off + 1) % 4);
    uint64_t v = 0;
    while (words--) v = v << 16 | rd_sure(reg--);
    return v;
}

static void read_port(int n, sw_port_t *p)
{
    static const int speeds[] = {10, 100, 1000, 0};
    uint16_t s = rd_sure(R_PORT_STATUS + n);
    p->up = s & 0x10;
    p->full_duplex = p->up && (s & 4);
    p->speed = p->up ? speeds[s & 3] : 0;
    p->enabled = !(phy_control(n) & 0x0800);
    p->rx_bytes = counter(n, 0, 4);
    p->rx_errors = counter(n, 4, 2) + counter(n, 6, 2) + counter(n, 12, 2) + counter(n, 14, 2);   // FCS, symbol, fragments, jabbers
    p->rx_unicast = counter(n, 16, 2);
    p->rx_dropped = counter(n, 18, 2); // for want of room. Frames without a port to go to (word 80) are no fault and not counted.
    p->rx_multicast = counter(n, 20, 2);
    p->rx_broadcast = counter(n, 22, 2);
    p->tx_bytes = counter(n, 60, 4);
    p->tx_dropped = counter(n, 78, 2);
    p->tx_unicast = counter(n, 82, 2);
    p->tx_multicast = counter(n, 84, 2);
    p->tx_broadcast = counter(n, 86, 2);
}

static void read_macs(sw_state_t *out)
{
    out->macs = 0;
    for (int addr = 0; out->macs < SW_MACS && !failed;) {
        wait_clear(R_TABLE_STATUS, 0x2000);
        wr(R_TABLE_ADDR, addr);
        wr(R_TABLE_CTRL, 3 << 4 | 4);  // the next learned address from here on
        wait_clear(R_TABLE_STATUS, 0x2000);
        uint16_t s = rd_sure(R_TABLE_STATUS), d[5];
        if (!(s & 0x1000)) return;     // none
        int at = (s & 0x7FF) | (s & 0x4000) >> 3 | (s & 0x800) << 1;
        if (at < addr) return;         // back at the start
        for (int i = 0; i < 5; i++) d[i] = rd_sure(R_TABLE_DATA + i);
        sw_mac_t *m = &out->mac[out->macs];
        for (int i = 0; i < 3; i++) m->mac[2 * i] = d[2 - i] >> 8, m->mac[2 * i + 1] = d[2 - i];
        int port = ((d[4] >> 8) & 7) | (d[3] >> 15) << 3;
        m->port = port;
        m->vlan = d[3] & 0xFFF;
        if (port < SW_PORTS && !(m->mac[0] & 1)) out->macs++;
        addr = at + 1;
    }
}

bool sw_init(int sda, int scl)
{
    if (!bus_init(sda, scl)) return false;
    failed = false;
    wr(R_MAGIC, 0x0249);               // the ID reads 0 until this is written
    uint16_t id = rd_sure(R_CHIP_ID);
    bool ok = !failed && id == 0x6368;
    failed = false;
    wr(R_MAGIC, 0);
    return ok && !failed;
}

bool sw_read(sw_state_t *out)
{
    failed = false;
    memset(out, 0, sizeof *out);
    for (int n = 0; n < SW_PORTS && !failed; n++) read_port(n, &out->port[n]);
    if (!failed) read_macs(out);
    return !failed;
}
