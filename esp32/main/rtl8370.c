#include "rtl8370.h"

#include <string.h>

#include "config.h"

// Raw transfers; the tests bring their own.
bool bus_init(int sda, int scl);
bool bus_read(uint16_t reg, uint16_t *value);
bool bus_write(uint16_t reg, uint16_t value);
void pause_ms(int ms);
void bus_lock(void);                   // nobody else on the wires between the steps of one lookup: what another register gives would end up in its answer
void bus_unlock(void);
void bus_quiet(void);                  // from now on nobody speaks for the time the chip needs to start

enum {
    R_TABLE_CTRL = 0x0500, R_TABLE_ADDR = 0x0501, R_TABLE_STATUS = 0x0502, R_TABLE_DATA = 0x0520,
    R_MIB_DATA = 0x1000, R_MIB_ADDR = 0x1004, R_MIB_CTRL = 0x1005, R_LINK_LOST = 0x1106,
    R_MISC = 0x000E, R_EGRESS = 0x038C, R_PORT_VLAN = 0x0700, R_MEMBERS = 0x0728, R_VLAN_ON = 0x07A8, R_VLAN_INGRESS = 0x07A9, R_VLAN_ACCEPT = 0x07AA,
    R_ISOLATION = 0x08A2, R_STORM_ON = 0x0A40, R_STORM_METER = 0x0A44, R_MIRROR = 0x121C, R_MIRROR_FROM = 0x12FB, R_RESET = 0x1322, R_METER = 0x1400,
    R_METER_FRAMES = 0x1440, R_RULES = 0x06D5, R_FORGET = 0x0A36, R_GUARD = 0x0A81, R_STRANGERS = 0x0A84, R_FLOODED = 0x1C15, R_LIGHTS = 0x1B08, R_TABLE_WRITE = 0x0510,
    R_CHIP_ID = 0x1300, R_PORT_STATUS = 0x1352, R_MAGIC = 0x13C2,
    R_OCP_PAGE = 0x1D15, R_PHY_CMD = 0x1F00, R_PHY_BUSY = 0x1F01, R_PHY_ADDR = 0x1F02, R_PHY_WRITE = 0x1F03, R_PHY_DATA = 0x1F04,
};
#define TRIES 4
#define R_KEPT (R_MEMBERS + 4 * 21 + 3)   // a set of members that nothing uses: what is written there is gone after a restart, with everything else
#define KEPT 0x0AAA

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

// The port's own circuitry (PHY), register 0 to 31.
static void phy_address(int port, int reg)
{
    const uint16_t ocp = 0xA400 + 2 * reg;
    wait_clear(R_PHY_BUSY, 0xFFFF);
    uint16_t page = rd_sure(R_OCP_PAGE);
    wr(R_OCP_PAGE, (page & ~0x0FC0) | (ocp >> 10) << 6);
    wr(R_PHY_ADDR, 0x2000 | ((ocp >> 6) & 15) << 8 | port << 5 | ((ocp >> 1) & 31));
}

static uint16_t phy_rd(int port, int reg)
{
    bus_lock();
    phy_address(port, reg);
    wr(R_PHY_CMD, 1);
    wait_clear(R_PHY_BUSY, 0xFFFF);
    uint16_t v = rd_sure(R_PHY_DATA);
    bus_unlock();
    if (v == 0xBAD0) failed = true;    // the chip's own word for a port that does not answer. Seen after a restart of the chip; another one helps (main.c)
    return v;
}

static void phy_wr(int port, int reg, uint16_t v)
{
    bus_lock();
    phy_address(port, reg);
    wr(R_PHY_WRITE, v);
    wr(R_PHY_CMD, 3);
    wait_clear(R_PHY_BUSY, 0xFFFF);
    bus_unlock();
}

// A counter: `off` is its place in the port's block, `words` its length, both in 16-bit words. Writing the address latches the values.
static uint64_t counter(int port, int off, int words)
{
    off += 0x7C * port;
    bus_lock();
    wr(R_MIB_ADDR, (off >> 2) + 1);    // an address written twice is not read again, so go by way of another
    wr(R_MIB_ADDR, off >> 2);
    wait_clear(R_MIB_CTRL, 1);
    uint16_t reg = R_MIB_DATA + (words == 4 ? 3 : (off + 1) % 4);
    uint64_t v = 0;
    while (words--) v = v << 16 | rd_sure(reg--);
    bus_unlock();
    return v;
}

static void read_port(int n, sw_port_t *p)
{
    static const int speeds[] = {10, 100, 1000, 0};
    uint16_t s = rd_sure(R_PORT_STATUS + n);
    p->up = s & 0x10;
    p->full_duplex = p->up && (s & 4);
    p->speed = p->up ? speeds[s & 3] : 0;
    p->enabled = !(phy_rd(n, 0) & 0x0800);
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

// The next learned address from place `addr` on: where it stands, -1 for none.
static int next_address(int addr, uint16_t how, uint16_t d[5])
{
    bus_lock();
    wait_clear(R_TABLE_STATUS, 0x2000);
    wr(R_TABLE_ADDR, addr);
    wr(R_TABLE_CTRL, how);
    wait_clear(R_TABLE_STATUS, 0x2000);
    uint16_t s = rd_sure(R_TABLE_STATUS);
    for (int i = 0; i < 5; i++) d[i] = rd_sure(R_TABLE_DATA + i);
    bus_unlock();
    return s & 0x1000 ? (s & 0x7FF) | (s & 0x4000) >> 3 | (s & 0x800) << 1 : -1;
}

static void read_macs(sw_state_t *out)
{
    out->macs = 0;
    for (int addr = 0; out->macs < SW_MACS;) {
        uint16_t d[5];
        chip_lock();
        failed = false;
        int at = next_address(addr, 3 << 4 | 4, d);
        out->read = !failed;
        chip_unlock();
        if (!out->read || at < addr) return;       // none, or back at the start
        sw_mac_t *m = &out->mac[out->macs];
        for (int i = 0; i < 3; i++) m->mac[2 * i] = d[2 - i] >> 8, m->mac[2 * i + 1] = d[2 - i];
        int port = ((d[4] >> 8) & 7) | (d[3] >> 15) << 3;
        m->port = port;
        m->vlan = d[3] & 0xFFF;
        if (port < SW_PORTS && !(m->mac[0] & 1)) out->macs++;
        addr = at + 1;
    }
}

static bool init(int sda, int scl)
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

static int changed;                    // settings written by this sw_apply()

static void hold(uint16_t reg, uint16_t mask, uint16_t v)
{
    uint16_t now = rd_sure(reg);
    if ((now & mask) == v || failed) return;
    now = (now & ~mask) | v;
    wr(reg, now);
    changed++;
    if (rd_sure(reg) != now) failed = true;
}

static void table_ready(void) { wait_clear(R_TABLE_STATUS, 0x2000); }

static void vlan_hold(int id, uint8_t members, uint8_t untagged)
{
    const uint16_t want[3] = {members | untagged << 8, members ? 0x4000 : 0, 0};   // 0x4000: the VLAN learns addresses of its own
    uint16_t have[3];
    for (int turn = 0; turn < 2 && !failed; turn++) {
        bus_lock();
        table_ready();
        wr(R_TABLE_ADDR, id);
        wr(R_TABLE_CTRL, 3);
        table_ready();
        for (int i = 0; i < 3; i++) have[i] = rd_sure(R_TABLE_DATA + i);
        bus_unlock();
        if (!memcmp(have, want, sizeof want)) return;
        if (turn) break;
        bus_lock();
        for (int i = 0; i < 3; i++) wr(R_TABLE_WRITE + i, want[i]);
        wr(R_TABLE_ADDR, id);
        wr(R_TABLE_CTRL, 8 | 3);
        bus_unlock();
        changed++;
    }
    failed = true;
}

static void phy_hold(int port, const port_cfg_t *p)
{
    // A speed is held to by offering no other: the far end then settles on the same duplex, which it does not when a side is forced.
    uint16_t slow = p->speed == 0 ? 0x01E0 : p->speed == 1000 ? 0 : (p->speed == 100 ? 0x0080 : 0x0020) << !p->half;
    uint16_t giga = p->speed == 0 || p->speed == 1000 ? 0x0200 : 0;
    uint16_t offer = phy_rd(port, 4), offer_giga = phy_rd(port, 9), control = phy_rd(port, 0);
    bool renew = (offer & 0x01E0) != slow || (offer_giga & 0x0300) != giga;
    if (renew) {
        phy_wr(port, 4, (offer & ~0x01E0) | slow);
        phy_wr(port, 9, (offer_giga & ~0x0300) | giga);
    }
    uint16_t want = (control & ~0x0800) | (p->enabled ? 0 : 0x0800);
    if (renew && p->enabled) want |= 0x0200;   // negotiate again; the bit clears itself
    if (want == control && !renew) return;
    phy_wr(port, 0, want);
    changed++;
    if ((phy_rd(port, 0) & 0x0800) != (want & 0x0800) || (phy_rd(port, 4) & 0x01E0) != slow || (phy_rd(port, 9) & 0x0300) != giga) failed = true;
}

static uint16_t members_of(const config_t *c, uint16_t id)
{
    for (int k = 0; k < c->vlans; k++) if (id && c->vlan[k].id == id) return c->vlan[k].members;
    return 0;
}

// Which ports are in which VLAN. Each port has a set of members of its own, so that moving one port (sw_move()) does not touch another. `was`, if not NULL, is the
// config on the chip, with the same VLANs: only what differs from it is looked at.
static void networks(const config_t *c, const config_t *was)
{
    uint16_t accept = 0;
    if (!c->vlans) return;
    for (int i = 0; i < c->vlans && !failed; i++)
        if (!was || c->vlan[i].members != was->vlan[i].members || c->vlan[i].untagged != was->vlan[i].untagged)
            vlan_hold(c->vlan[i].id, c->vlan[i].members, c->vlan[i].untagged);
    for (int p = 0; p <= SW_PORTS && !failed; p++) {      // the last one is for ports without a network of their own: it has no members
        uint16_t id = p < SW_PORTS ? c->port[p].native : 0;
        if (p < SW_PORTS && !id) accept |= 1 << 2 * p;    // tagged frames only
        if (was && (p == SW_PORTS || (id == was->port[p].native && members_of(c, id) == members_of(was, id)))) continue;
        hold(R_MEMBERS + 4 * p, 0x07FF, members_of(c, id));
        hold(R_MEMBERS + 4 * p + 3, 0x1FFF, id);
        if (p < SW_PORTS) hold(R_PORT_VLAN + p / 2, 0x1F << 8 * (p & 1), (id ? p : SW_PORTS) << 8 * (p & 1));
    }
    hold(R_VLAN_ACCEPT, 0xFFFF, accept);
    if (!was) hold(R_VLAN_INGRESS, 0x00FF, 0x00FF);
}

// The ports that frames from port p may go to.
static void reach(const config_t *c, int p)
{
    uint16_t away = 0;
    for (int o = 0; o < SW_PORTS; o++) if (o != p && c->port[p].isolated && c->port[o].isolated) away |= 1 << o;   // isolated ports do not reach each other
    // The chip would not copy to a port that is kept away.
    for (int o = 0; o < SW_PORTS; o++) if (c->port[o].mirror >= 0 && c->port[p].mirror < 0) away &= ~(1 << o);
    if (c->port[p].access == ACCESS_SHUT) away = 0xFF;    // the guard alone lets one frame through from an address that is let in on another port
    hold(R_ISOLATION + p, 0x07FF, (c->stp ? 0x03FF : 0x07FF) & ~away);   // with spanning tree, port 10 is the chip's own processor (tree.c)
}

static int apply(const config_t *c, const uint16_t *known)
{
    uint8_t guarded = 0, limited[STORM_KINDS] = {0};
    uint16_t mirror = 0, from = 0;
    failed = false;
    changed = 0;
    // U9 loads a packet rule that sends 239.255.255.250, how devices announce themselves (SSDP), to every port, whatever the VLAN. Without the rule
    // the chip still floods 239.255.255.0/24, but inside the VLAN.
    hold(R_FLOODED, 0x0010, 0x0010);
    hold(R_RULES, 0x07FF, 0);
    for (int p = 0; p < SW_PORTS; p++) {
        const port_cfg_t *q = &c->port[p];
        if (q->access != ACCESS_OPEN) guarded |= 1 << p;
        if (q->mirror >= 0) mirror = 0x0600 | p << 4 | q->mirror, from = 1 << q->mirror;
        for (int k = 0; k < STORM_KINDS; k++) if (q->storm[k]) limited[k] |= 1 << p;
    }
    // Ports that are to be off go off first, and what lets frames through comes last.
    for (int p = 0; p < SW_PORTS && !failed; p++) if (!c->port[p].enabled) phy_hold(p, &c->port[p]);
    if (guarded) hold(R_STRANGERS, 0xFFFF, 0);   // dropped
    hold(R_GUARD, guarded, guarded);
    for (int p = 0; p < SW_PORTS && !failed; p++) {
        const port_cfg_t *q = &c->port[p];
        reach(c, p);
        uint32_t rate = q->egress ? q->egress >> 3 : 0x1FFFF;     // in steps of 8 kbit/s
        if (q->egress && !rate) rate = 1;
        if (rate > 0x1FFFF) rate = 0x1FFFF;
        hold(R_EGRESS + 2 * p, 0xFFFF, rate);
        hold(R_EGRESS + 2 * p + 1, 0x0007, rate >> 16);
        for (int k = 0; k < STORM_KINDS; k++) {
            if (!q->storm[k]) continue;
            int m = STORM_KINDS * p + k, high = 8 * (p & 1);
            uint32_t frames = q->storm[k] > 0x7FFFF ? 0x7FFFF : q->storm[k];
            static const uint16_t at[] = {0x00, 0x08, 0x10};      // broadcast, multicast, unknown unicast
            hold(R_METER + 2 * m, 0xFFFF, frames);
            hold(R_METER + 2 * m + 1, 0x0007, frames >> 16);
            hold(R_METER_FRAMES + m / 16, 1 << m % 16, 1 << m % 16);
            hold(R_STORM_METER + at[k] + p / 2, 0x3F << high, m << high);
            if (k == STORM_MULTICAST) hold(R_STORM_METER + 0x18 + p / 2, 0x3F << high, m << high);   // multicast that nobody asked for is counted apart
        }
    }
    hold(R_STORM_ON, 0xFF, limited[STORM_BROADCAST]);
    hold(R_STORM_ON + 1, 0xFF, limited[STORM_MULTICAST]);
    hold(R_STORM_ON + 2, 0xFF, limited[STORM_UNICAST]);
    hold(R_STORM_ON + 3, 0xFF, limited[STORM_MULTICAST]);
    networks(c, NULL);
    // The switch starts in a mode that leaves every frame's tag as it came (3); in mode 0 the VLAN decides.
    for (int p = 0; p < SW_PORTS && !failed; p++) hold(R_MISC + 0x20 * p, 0x0030, c->vlans ? 0 : 0x0030);
    hold(R_VLAN_ON, 1, c->vlans ? 1 : 0);
    for (; known && *known && !failed; known++) {
        bool kept = false;
        for (int i = 0; i < c->vlans; i++) if (c->vlan[i].id == *known) kept = true;
        if (!kept) vlan_hold(*known, 0, 0);
    }
    hold(R_MIRROR_FROM, 0x07FF, from);
    hold(R_MIRROR, 0x0FFF, mirror);
    hold(R_GUARD, 0x07FF, guarded);
    if (!failed) hold(R_KEPT, 0x1FFF, KEPT);
    for (int p = 0; p < SW_PORTS && !failed; p++) if (c->port[p].enabled) phy_hold(p, &c->port[p]);
    return failed ? -1 : changed;
}

bool sw_kept(void)
{
    chip_lock();
    failed = false;
    bool kept = rd_sure(R_KEPT) == KEPT && !failed;
    chip_unlock();
    return kept;
}

bool sw_move(const config_t *c, const config_t *was, int port)
{
    chip_lock();
    failed = false;
    if (c->port[port].access == ACCESS_SHUT) reach(c, port);
    networks(c, was);
    wr(R_FORGET, 1 << port);           // where it was heard before says nothing about where it is now
    pause_ms(5);
    reach(c, port);
    bool done = !failed;
    chip_unlock();
    return done;
}

bool sw_forget(int port)
{
    chip_lock();
    failed = false;
    wr(R_FORGET, 1 << port);
    bool done = !failed;
    chip_unlock();
    return done;
}

int sw_link(int port, bool *lost)
{
    chip_lock();
    failed = false;
    uint16_t bit = 1 << port;
    *lost = rd_sure(R_LINK_LOST) & bit;
    if (*lost) wr(R_LINK_LOST, bit);   // cleared before the link is read, so that a loss after that shows the next time
    int up = rd_sure(R_PORT_STATUS + port) >> 4 & 1;
    if (failed) up = -1;
    chip_unlock();
    return up;
}

bool sw_guarded(int port)
{
    chip_lock();
    failed = false;
    bool on = rd_sure(R_GUARD) >> port & 1;
    if (failed) on = false;
    chip_unlock();
    return on;
}

int sw_seen(int port, sw_seen_t *out, int cap)
{
    int n = 0;
    chip_lock();
    failed = false;
    for (int addr = 0; n < cap;) {
        uint16_t d[5];
        int at = next_address(addr, port << 8 | 7 << 4 | 4, d);   // the next one of this port
        if (at < addr || failed) break;
        sw_seen_t *s = &out[n];
        for (int i = 0; i < 3; i++) s->mac[2 * i] = d[2 - i] >> 8, s->mac[2 * i + 1] = d[2 - i];
        s->vlan = d[3] & 0xFFF;
        s->in = d[4] & 0x4000;
        s->age = d[4] >> 11 & 7;
        if (!(s->mac[0] & 1) && (d[4] >> 8 & 7) == port && !(d[3] >> 15)) n++;
        addr = at + 1;
    }
    if (failed) n = -1;
    chip_unlock();
    return n;
}

bool sw_let(int port, const uint8_t mac[6], int vlan, bool in, int age)
{
    // As the chip writes it when it hears a device: its VLAN (0x2000: each VLAN has its own), an age, the port.
    const uint16_t d[6] = {mac[4] << 8 | mac[5], mac[2] << 8 | mac[3], mac[0] << 8 | mac[1], 0x2000 | vlan, age << 11 | port << 8 | (in ? 0x4000 : 0), 0};
    chip_lock();
    failed = false;
    bus_lock();
    table_ready();
    for (int i = 0; i < 6; i++) wr(R_TABLE_WRITE + i, d[i]);
    wr(R_TABLE_CTRL, 8 | 4);
    table_ready();
    bus_unlock();
    bool done = !failed;
    chip_unlock();
    return done;
}

bool sw_lights(lights_t how)
{
    chip_lock();
    failed = false;
    for (int group = 0; group < 3; group++) hold(R_LIGHTS + 2 * group, 0xFFFF, how * 0x5555);
    bool done = !failed;
    chip_unlock();
    return done;
}

bool sw_restart(void)
{
    enum { MARK = R_MEMBERS + 4 * 20 + 3 };   // a set of members that nothing uses: a restart clears it
    bool done = false;
    chip_lock();
    for (int tries = 0; tries < 5 && !done; tries++) {
        failed = false;
        wr(MARK, 0x0155);
        if (failed || rd_sure(MARK) != 0x0155) continue;
        bus_lock();
        bus_write(R_RESET, 1);         // the chip may be gone before it acknowledges, so whether it heard shows in the mark
        bus_quiet();
        bus_unlock();
        pause_ms(2100);
        for (int i = 0; i < 20 && !done; i++) {
            failed = false;
            done = rd_sure(MARK) == 0 && !failed;
            for (int p = 0; p < SW_PORTS && done; p++) {
                phy_rd(p, 0);          // and the ports are to answer
                done = !failed;
            }
            if (!done) pause_ms(100);
        }
    }
    chip_unlock();
    failed = false;
    return done;
}

bool sw_init(int sda, int scl)
{
    chip_lock();
    bool ok = init(sda, scl);
    chip_unlock();
    return ok;
}

// This takes seconds, so whoever waits for the chip gets it in between.
bool sw_read(sw_state_t *out)
{
    memset(out, 0, sizeof *out);
    out->read = true;
    for (int n = 0; n < SW_PORTS && out->read; n++) {
        chip_lock();
        failed = false;
        read_port(n, &out->port[n]);
        out->read = !failed;
        chip_unlock();
    }
    if (out->read) read_macs(out);
    return out->read;
}

int sw_apply(const config_t *c, const uint16_t *known)
{
    chip_lock();
    int n = apply(c, known);
    chip_unlock();
    return n;
}
