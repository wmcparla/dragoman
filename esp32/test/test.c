// The agent on a PC, against a made-up switch chip. Run test/run.sh.
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/agent.h"
#include "../main/door.h"
#include "../main/packet.h"
#include "../main/update.h"
#include "cJSON.h"

static uint16_t regs[0x10000];
static int glitch, dead, bad_ports, unlocked, writes_elsewhere, applying;
static uint16_t vlans[4096][3], phy[8][32];
static struct { uint8_t mac[6]; int port, vlan, at; bool in; } fdb[200];
static int fdbs, only_age = -1;

void random_bytes(void *o, size_t n) { for (uint8_t *p = o; n--;) *p++ = rand(); }
bool bus_init(int a, int b) { return true; }

static uint64_t count(int port, int off) { return port == 7 ? 0x100000000ULL + off * 1000 : 0; }

void pause_ms(int ms) {}
static int held;
void bus_quiet(void) { assert(held); }
void bus_lock(void) { held++; }
void bus_unlock(void) { assert(held-- > 0); }
void chip_lock(void) { assert(!held); }
void chip_unlock(void) { assert(!held); }
int door_apply(const config_t *c, const uint16_t *known) { return sw_apply(c, known); }

static void power_up(void)             // as the real switch starts (docs/esp32.md)
{
    memset(vlans, 0, sizeof vlans);
    for (int r = 0; r < 0x1000; r++) regs[r] = 0;
    memset(regs + 0x1200, 0, 0x90 * 2);
    memset(regs + 0x1400, 0, 0x50 * 2);
    memset(regs + 0x1B00, 0, 0x20 * 2);
    regs[0x12FB] = 0, regs[0x06D5] = 0x07FF, regs[0x1C15] = 0x0025;
    for (int p = 0; p < 8; p++) {
        regs[0x000E + 0x20 * p] = 0x48B0, regs[0x08A2 + p] = 0x07FF, regs[0x038C + 2 * p] = 0xFFFF, regs[0x038D + 2 * p] = 1;
        phy[p][0] = 0x1140, phy[p][4] = 0x0DE1, phy[p][9] = 0x0E00;
    }
}

bool bus_read(uint16_t r, uint16_t *v)
{
    if (dead) return false;
    if (glitch && rand() % glitch == 0) { *v = rand(); return rand() % 2; }   // refused, or accepted with a wrong value
    *v = r == 0x1300 && !unlocked ? 0 : regs[r];
    return true;
}

bool bus_write(uint16_t r, uint16_t v)
{
    if (dead || (glitch && rand() % glitch == 0)) return false;
    switch (r) {
    case 0x13C2: unlocked = v == 0x0249; break;
    case 0x1004:
        for (int i = 0; i < 4; i++) {
            int w = v * 4 + i, port = w / 0x7C, off = w % 0x7C, wide = off < 4 ? 0 : off >= 60 && off < 64 ? 60 : -1;
            int start = wide >= 0 ? wide : off & ~1;
            regs[0x1000 + i] = port < 8 ? (wide >= 0 ? count(port, start) : (uint32_t)count(port, start) ) >> 16 * (off - start) : 0;
        }
        break;
    case 0x0500: {
        if (v == 3) {                  // a VLAN is looked up
            regs[0x502] = 0;
            memcpy(regs + 0x520, vlans[regs[0x501]], 6);
            break;
        }
        if (v == (8 | 3) && applying) {
            memcpy(vlans[regs[0x501]], regs + 0x510, 6);
            break;
        }
        if (v == (8 | 4) && applying) {   // an address is written; it has its place by address and VLAN
            uint8_t m[6];
            for (int i = 0; i < 3; i++) m[2 * i] = regs[0x512 - i] >> 8, m[2 * i + 1] = regs[0x512 - i];
            int i = 0;
            while (i < fdbs && (memcmp(fdb[i].mac, m, 6) || fdb[i].vlan != (regs[0x513] & 0xFFF))) i++;
            if (i == fdbs) fdb[fdbs++].at = 3000 + i;
            memcpy(fdb[i].mac, m, 6);
            fdb[i].vlan = regs[0x513] & 0xFFF, fdb[i].port = regs[0x514] >> 8 & 7, fdb[i].in = regs[0x514] >> 14 & 1;
            assert(only_age < 0 || (regs[0x514] >> 11 & 7) == only_age);
            assert((regs[0x513] & 0xF000) == 0x2000 && (regs[0x514] & 0x3800) && !regs[0x515]);
            break;
        }
        int only = (v & 0xFF) == (7 << 4 | 4) ? v >> 8 : -1;   // one port's addresses
        assert(only >= 0 ? only < 8 : v == (3 << 4 | 4));      // an address is looked up; nothing else
        int best = -1;
        for (int i = 0; i < fdbs; i++) if ((only < 0 || fdb[i].port == only) && fdb[i].at >= regs[0x501] && (best < 0 || fdb[i].at < fdb[best].at)) best = i;
        regs[0x502] = 0;
        if (best < 0) break;
        const uint8_t *m = fdb[best].mac;
        int at = fdb[best].at;
        regs[0x502] = 0x1000 | (at & 0x7FF) | (at & 0x800) << 3 | (at & 0x1000) >> 1;
        regs[0x522] = m[0] << 8 | m[1], regs[0x521] = m[2] << 8 | m[3], regs[0x520] = m[4] << 8 | m[5];
        regs[0x523] = fdb[best].vlan, regs[0x524] = fdb[best].port << 8 | (fdb[best].in ? 0x4000 : 0);
        break; }
    case 0x1F00: {
        uint16_t *q = &phy[regs[0x1F02] >> 5 & 7][regs[0x1F02] & 31];
        assert(v == 1 || (v == 3 && applying));
        if (v == 1) regs[0x1F04] = bad_ports ? 0xBAD0 : *q;
        else *q = (regs[0x1F02] & 31) ? regs[0x1F03] : regs[0x1F03] & ~0x0200;
        break; }
    case 0x1106: regs[r] &= ~v; break; // ones clear it
    case 0x0501: case 0x1F02: case 0x1D15: regs[r] = v; break;
    case 0x1322: if (applying) { power_up(); bad_ports -= bad_ports > 0; break; } // fall through
    default:
        if (applying) regs[r] = v;
        else writes_elsewhere++;
    }
    return true;
}

static void learn(int i, int port, int vlan, int at)
{
    memcpy(fdb[i].mac, (uint8_t[]){0x02, 0, 0, 0, i >> 8, i}, 6);
    fdb[i].port = port, fdb[i].vlan = vlan, fdb[i].at = at;
}

static int say(agent_t *a, const char *s) { return agent_handle(a, s); }

// What the chip does with a frame that comes in on `in` with VLAN tag `tag` (0: none), from its registers alone: 0 not sent to `out`, 1 without a tag, 2 with one.
static int sent(int in, int tag, int out)
{
    if (in == out || phy[in][0] & 0x0800 || phy[out][0] & 0x0800 || !(regs[0x8A2 + in] >> out & 1)) return 0;
    int mode = regs[0x0E + 0x20 * out] >> 4 & 3;
    if (!(regs[0x7A8] & 1)) return tag ? 2 : 1;
    int entry = regs[0x700 + in / 2] >> 8 * (in & 1) & 0x1F, id = tag ? tag : regs[0x728 + 4 * entry + 3];
    if (!tag && (regs[0x7AA] >> 2 * in & 3) == 1) return 0;
    if (regs[0x7A9] >> in & 1 && !(vlans[id][0] >> in & 1)) return 0;
    if (!(vlans[id][0] >> out & 1)) return 0;
    if (mode == 3) return tag ? 2 : 1;
    return vlans[id][0] >> 8 >> out & 1 ? 1 : 2;
}

static bool in_list(const config_t *c, int id, int port, bool *untagged)
{
    for (int i = 0; i < c->vlans; i++)
        if (c->vlan[i].id == id) return *untagged = c->vlan[i].untagged >> port & 1, c->vlan[i].members >> port & 1;
    return false;
}

static void check_chip(const config_t *c)
{
    static const int tags[] = {0, 1, 2, 3, 20, 4000, 4094, 7};
    int monitor = -1;
    for (int p = 0; p < 8; p++) if (c->port[p].mirror >= 0) monitor = p;
    for (int in = 0; in < 8; in++) for (int out = 0; out < 8; out++) for (int t = 0; t < 8; t++) {
        int id = tags[t] ? tags[t] : c->port[in].native, want = 0;
        bool u = false, w;
        if (in == out || !c->port[in].enabled || !c->port[out].enabled) want = 0;
        else if (c->port[in].access == ACCESS_SHUT) want = 0;
        else if (c->port[in].isolated && c->port[out].isolated && out != monitor) want = 0;
        else if (!c->vlans) want = tags[t] ? 2 : 1;
        else if (id && in_list(c, id, in, &w) && in_list(c, id, out, &u)) want = u ? 1 : 2;
        assert(sent(in, tags[t], out) == want);
    }
    for (int p = 0; p < 8; p++) assert((regs[0x8A2 + p] >> 8 & 7) == (c->stp ? 3 : 7));   // the chip's own port gets trapped packets only
    for (int p = 0; p < 8; p++) assert((regs[0xA81] >> p & 1) == (c->port[p].access != ACCESS_OPEN));
    assert(!regs[0xA81] || !regs[0xA84]);
    assert((regs[0x121C] & 0x0FFF) == (monitor < 0 ? 0 : 0x0600 | monitor << 4 | c->port[monitor].mirror));
    assert(regs[0x12FB] == (monitor < 0 ? 0 : 1 << c->port[monitor].mirror));
    static const uint16_t on[] = {0xA40, 0xA41, 0xA42}, meter[] = {0xA44, 0xA4C, 0xA54};
    for (int p = 0; p < 8; p++) {
        const port_cfg_t *q = &c->port[p];
        uint32_t rate = regs[0x38C + 2 * p] | (regs[0x38D + 2 * p] & 7) << 16;
        assert(q->egress ? rate == q->egress / 8 || (q->egress < 8 && rate == 1) || rate == 0x1FFFF : rate == 0x1FFFF);
        for (int k = 0; k < 3; k++) {
            assert((regs[on[k]] >> p & 1) == (q->storm[k] != 0));
            if (k == 1) assert((regs[0xA43] >> p & 1) == (q->storm[k] != 0));
            if (!q->storm[k]) continue;
            int m = regs[meter[k] + p / 2] >> 8 * (p & 1) & 0x3F;
            assert((regs[0x1400 + 2 * m] | regs[0x1401 + 2 * m] << 16) == (int)q->storm[k] && regs[0x1440 + m / 16] >> m % 16 & 1);
            if (k == 1) assert((regs[0xA5C + p / 2] >> 8 * (p & 1) & 0x3F) == m);
        }
        int offer = (phy[p][4] & 0x1E0) | (phy[p][9] & 0x200) << 4;
        if (q->enabled) assert(offer == (!q->speed ? 0x21E0 : q->speed == 1000 ? 0x2000 : q->speed == 100 ? (q->half ? 0x80 : 0x100) : q->half ? 0x20 : 0x40));
        assert((phy[p][4] & ~0x1E0) == 0x0C01 && (phy[p][9] & ~0x300) == 0x0C00);
    }
}

static void random_config(config_t *c)
{
    static const int ids[] = {1, 2, 3, 20, 4000, 4094};
    memset(c, 0, sizeof *c);
    c->vlans = rand() % 7;
    c->stp = rand() % 2;
    for (int i = 0; i < c->vlans; i++) {
        c->vlan[i].id = ids[i];
        c->vlan[i].members = rand();
    }
    for (int p = 0; p < 8; p++) {
        port_cfg_t *q = &c->port[p];
        *q = (port_cfg_t){.enabled = rand() % 5, .tree = rand() % 2, .isolated = !(rand() % 3), .mirror = -1, .egress = rand() % 3 ? 0 : 1 + rand() % 2000000};
        q->speed = (int[]){0, 0, 0, 10, 100, 1000}[rand() % 6];
        q->half = q->speed && q->speed < 1000 && rand() % 2;
        for (int k = 0; k < 3; k++) q->storm[k] = rand() % 4 ? 0 : 1 + rand() % 400000;
        q->access = rand() % 4 ? ACCESS_OPEN : 1 + rand() % 2;
        if (c->vlans && rand() % 5) {
            int i = rand() % c->vlans;
            q->native = c->vlan[i].id;
            c->vlan[i].members |= 1 << p, c->vlan[i].untagged |= 1 << p;
        }
    }
    if (rand() % 3 == 0) {
        int p = rand() % 8;
        c->port[p].mirror = (p + 1 + rand() % 7) % 8;
        c->port[p].native = 0;
        for (int i = 0; i < c->vlans; i++) c->vlan[i].members &= ~(1 << p), c->vlan[i].untagged &= ~(1 << p);
    }
}

// Moving one port is as good as the whole, and touches nothing of another on the way.
static void test_move(void)
{
    static config_t c, was;
    static uint16_t before[0x1000];
    for (int i = 0; i < 3000; i++) {
        do random_config(&c); while (c.vlans < 2);
        memset(vlans, 0, sizeof vlans);
        assert(sw_apply(&c, NULL) >= 0);
        int p = rand() % 8, to = rand() % (c.vlans + 1), bit = 1 << p;
        if (c.port[p].mirror >= 0) continue;
        c.port[p].access = to < c.vlans ? ACCESS_BY_MAC : ACCESS_SHUT;
        assert(sw_apply(&c, NULL) >= 0);
        memcpy(before, regs, sizeof before);
        was = c;
        if (to < c.vlans) {
            c.port[p].native = c.vlan[to].id;
            for (int k = 0; k < c.vlans; k++) c.vlan[k].members &= ~bit, c.vlan[k].untagged &= ~bit;
            c.vlan[to].members |= bit, c.vlan[to].untagged |= bit;
        }
        glitch = i % 3 ? 0 : 60;
        if (!sw_move(&c, &was, p)) while (sw_apply(&c, NULL) < 0) {}
        glitch = 0;
        for (int o = 0; o < 8; o++) assert(o == p || regs[0x72B + 4 * o] == before[0x72B + 4 * o]);
        regs[0x0A36] = 0;
        check_chip(&c);
        assert(sw_apply(&c, NULL) == 0);
    }
    for (int i = 0; i < 4096; i++) memset(vlans[i], 0, 6);
}

static void test_apply(void)
{
    static config_t c, before;
    uint16_t known[2 * CFG_VLANS + 1];
    applying = 1;
    power_up();
    memset(&c, 0, sizeof c);
    for (int p = 0; p < 8; p++) c.port[p] = (port_cfg_t){.enabled = true, .mirror = -1};
    assert(!sw_kept() && sw_apply(&c, NULL) == 3 && sw_kept() && regs[0x06D5] == 0 && regs[0x1C15] == 0x0035);   // nothing asked for is the switch as it starts, less the rule that crosses VLANs, and marked
    assert(sw_apply(&c, NULL) == 0);
    check_chip(&c);
    before = c;
    int failures = 0;
    for (int i = 0; i < 20000; i++) {
        random_config(&c);
        int n = 0;
        for (int k = 0; k < before.vlans; k++) known[n++] = before.vlan[k].id;
        known[n] = 0;
        glitch = i % 4 == 3 ? 25 : 0;
        int r = sw_apply(&c, known);
        for (int tries = 0; r < 0 && tries < 50; tries++) failures++, r = sw_apply(&c, known);
        glitch = 0;
        assert(r >= 0);
        // Noise can make a write land wrong and its reading right only by two equal errors in a row; the next round, every few seconds, finds that.
        if (i % 4 == 3) assert(sw_apply(&c, known) >= 0);
        check_chip(&c);
        assert(sw_apply(&c, known) == 0);
        for (int id = 1; id < 4095; id++) {
            bool u;
            int members = 0;
            for (int p = 0; p < 8; p++) if (in_list(&c, id, p, &u)) members |= 1 << p;
            assert((vlans[id][0] & 0xFF) == members);
        }
        if (i % 7 == 0) {
            power_up();                // and all is put back after a power cut
            assert(sw_apply(&c, NULL) >= 0);
            check_chip(&c);
        }
        before = c;
    }
    for (int i = 0; i < 50; i++) {     // also when the chip does not hear it at first
        regs[0x7A8] = 1;
        glitch = 6;
        bool done = sw_restart();
        glitch = 0;
        assert(done == (regs[0x7A8] == 0) && (done || regs[0x7A8] == 1));
    }
    bad_ports = 3;                     // ports that come up stuck, twice
    assert(sw_apply(&c, NULL) < 0 && sw_restart() && !bad_ports && regs[0x7A8] == 0);
    assert(sw_apply(&c, NULL) >= 0);
    power_up();
    test_move();
    printf("20000 random configs, %d noisy tries repeated\n", failures);
    applying = 0;
}

static void test_doors(void)
{
    sw_seen_t s[8];
    applying = 1;
    fdbs = 3;
    learn(0, 2, 1, 10), learn(1, 3, 1, 11), learn(2, 2, 20, 4100);
    glitch = 40;
    for (int i = 0; i < 300; i++) {
        int n = sw_seen(2, s, 8);
        assert(n < 0 || (n == 2 && s[0].vlan == 1 && s[1].vlan == 20 && !memcmp(s[1].mac, fdb[2].mac, 6)));
    }
    glitch = 0;
    assert(sw_seen(2, s, 1) == 1 && sw_seen(5, s, 8) == 0 && !s[0].in);
    assert(sw_let(2, fdb[0].mac, 1, true, 6) && fdbs == 3 && fdb[0].in && sw_seen(2, s, 8) == 2 && s[0].in && !s[1].in);
    assert(sw_let(2, fdb[0].mac, 20, true, only_age = 4) && fdbs == 4 && sw_seen(2, s, 8) == 3);   // made for a network it was not heard in yet
    assert((only_age = -1, sw_let(2, fdb[0].mac, 1, false, 5)) && sw_seen(2, s, 8) == 3 && !s[0].in);
    regs[0x1352 + 2] = 0x0016, regs[0x1352 + 3] = 0x0006;
    bool lost;
    regs[0x1106] = 0x0C;
    assert(sw_link(2, &lost) == 1 && lost && regs[0x1106] == 0x08 && sw_link(2, &lost) == 1 && !lost && sw_link(3, &lost) == 0 && lost);
    dead = 1;
    assert(sw_link(2, &lost) < 0 && sw_seen(2, s, 8) < 0 && !sw_let(2, fdb[0].mac, 1, true, 6) && !sw_guarded(2));
    dead = 0;
    applying = 0;
}

static void test_dot1x_config(void)
{
    static config_t c;
    const char *vlans = "switch.vlan.1.id=1\nswitch.vlan.1.mode=untagged\nswitch.vlan.2.id=20\nswitch.vlan.2.mode=tagged\n";
    static char t[2000], secret[200];
    memset(secret, 's', RADIUS_SECRET);
    snprintf(t, sizeof t, "%sswitch.dot1x.status=enabled\nswitch.dot1x.dynvlan=enabled\nswitch.dot1x.guest_vlan=20\nswitch.radius.auth.1.ip=10.0.0.1\n"
             "switch.radius.auth.1.port=1812\nswitch.radius.auth.1.secret=a=b c\nswitch.radius.auth.2.ip=10.0.0.256\nswitch.radius.auth.2.port=1812\nswitch.radius.auth.2.secret=x\n"
             "switch.radius.auth.3.ip=10.0.0.3\nswitch.radius.auth.3.port=1645\nswitch.radius.auth.3.secret=%s\n"
             "switch.port.1.dot1x.mode=mac_based\nswitch.port.1.dot1x.idle_timeout=600\nswitch.port.2.dot1x.mode=force_unauthorized\nswitch.port.3.dot1x.mode=force_authorized\n"
             "switch.port.4.dot1x.mode=new\nswitch.port.8.dot1x.mode=mac_based\nswitch.port.5.dot1x.mode=mac_based\nswitch.port.5.opmode=mirror\nswitch.port.5.mirror_port=1\n", vlans, secret);
    assert(!config_parse(&c, t, 8) && c.dot1x && c.assigned && c.fallback == 20 && c.servers == 2);
    assert(!memcmp(c.server[0].ip, "\x0a\0\0\1", 4) && !strcmp(c.server[0].secret, "a=b c") && c.server[1].port == 1645 && !strcmp(c.server[1].secret, secret));
    assert(c.port[0].access == ACCESS_BY_MAC && c.port[0].idle == 600 && c.port[1].access == ACCESS_SHUT && !c.port[2].access && c.port[3].access == ACCESS_SHUT);
    assert(!c.port[7].access && !c.port[4].access);   // never the uplink or a mirror
    strcat(t, "switch.port.6.dot1x.mode=auto\n");
    assert(strstr(config_parse(&c, t, 8), "login"));
    snprintf(t, sizeof t, "%sswitch.dot1x.status=disabled\nswitch.port.1.dot1x.mode=mac_based\nswitch.port.6.dot1x.mode=auto\nswitch.dot1x.guest_vlan=20\n", vlans);
    assert(!config_parse(&c, t, 8) && !c.dot1x && !c.port[0].access && !c.fallback);
    snprintf(t, sizeof t, "%sswitch.dot1x.status=enabled\nswitch.port.1.dot1x.mode=mac_based\nswitch.dot1x.guest_vlan=30\nswitch.radius.auth.1.ip=1.2.3.4\n"
             "switch.radius.auth.1.port=1812\nswitch.radius.auth.1.secret=%ss\n", vlans, secret);
    assert(!config_parse(&c, t, 8) && c.port[0].access == ACCESS_BY_MAC && !c.fallback && !c.servers);   // a secret cut short would be a wrong one
}

static void test_agent_applies(void)
{
    static agent_t a;
    char m[900];
    const char *K = "00112233445566778899aabbccddeeff";
    a = (agent_t){.home_url = "http://10.0.0.1:8080/inform", .uplink = 8, .apply = true};
    applying = 1;
    power_up();
    agent_reset(&a);
    agent_start(&a);
    snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"1000\",\"mgmt_cfg\":\"authkey=%s\\ncfgversion=a\\n\"}", K);
    say(&a, m);
    assert(!a.s.adopted);              // not while it applies
    a.apply = false;
    agent_start(&a);
    say(&a, m);
    assert(a.s.adopted && !strcmp(a.s.cfgversion, "a"));
    say(&a, "{\"_type\":\"reboot\",\"server_time_in_utc\":\"1001\"}");
    assert(!a.restart);
    a.apply = true;
    agent_start(&a);
    assert(a.s.adopted && !strcmp(a.s.cfgversion, "?") && !a.c.have);
    const char *cfg = "switch.vlan.1.id=1\\nswitch.vlan.1.mode=untagged\\nswitch.vlan.2.id=20\\nswitch.vlan.2.mode=tagged\\nswitch.port.2.pvid=20\\n"
                      "switch.vlan.1.port.2.mode=exclude\\nswitch.vlan.2.port.2.mode=untagged\\n";
    snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"1002\",\"cfgversion\":\"b\",\"system_cfg\":\"%s\"}", cfg);
    say(&a, m);
    assert(!strcmp(a.s.cfgversion, "?") && !strcmp(a.owed, "b") && a.error);   // not reported before it is on the switch
    dead = 1;
    assert(!agent_apply(&a) && !strcmp(a.s.cfgversion, "?"));
    dead = 0;
    assert(agent_apply(&a) && !strcmp(a.s.cfgversion, "b") && !a.owed[0] && !a.error);
    assert(sent(1, 0, 7) == 2 && sent(0, 0, 7) == 1 && sent(1, 0, 0) == 2 && !sent(1, 1, 7));
    snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"1003\",\"cfgversion\":\"c\",\"system_cfg\":\"%sswitch.port.8.status=disabled\\n\"}", cfg);
    say(&a, m);
    assert(agent_apply(&a) && !strcmp(a.s.cfgversion, "b") && strstr(a.error, "uplink"));
    say(&a, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"1004\",\"mgmt_cfg\":\"cfgversion=c\\n\"}");
    assert(!strcmp(a.s.cfgversion, "b"));   // naming it again does not make it true
    power_up();
    assert(agent_apply(&a) && sent(1, 0, 7) == 2);   // the last good config, after a power cut
    say(&a, "{\"_type\":\"reboot\",\"server_time_in_utc\":\"1005\"}");
    assert(a.restart);
    agent_store_t kept = a.c;          // a restart of the board: what was saved is all there is
    agent_state_t state = a.s;
    a = (agent_t){.home_url = "http://10.0.0.1:8080/inform", .uplink = 8, .apply = true, .c = kept, .s = state};
    agent_start(&a);
    power_up();
    assert(!strcmp(a.s.cfgversion, "b") && agent_apply(&a) && sent(1, 0, 7) == 2);
    say(&a, "{\"_type\":\"setdefault\",\"server_time_in_utc\":\"1006\"}");
    assert(!a.s.adopted && !a.c.have && agent_apply(&a) && sent(1, 0, 7) == 2);   // forgotten: left as it is
    applying = 0;
}

static int dump(const char *path)      // a config as check.py compares it
{
    static char text[200000];
    static config_t c;
    FILE *f = fopen(path, "rb");
    text[fread(text, 1, sizeof text - 1, f)] = 0;
    fclose(f);
    const char *no = config_parse(&c, text, 8);
    if (no) return printf("{\"no\": \"%s\"}\n", no), 0;
    printf("{\"vlans\": [");
    for (int i = 0; i < c.vlans; i++) printf("%s[%d, %d, %d]", i ? ", " : "", c.vlan[i].id, c.vlan[i].members, c.vlan[i].untagged);
    printf("], \"stp\": %d, \"priority\": %d, \"ports\": [", c.stp, c.priority);
    for (int p = 0; p < 8; p++) {
        const port_cfg_t *q = &c.port[p];
        printf("%s{\"enabled\": %d, \"isolated\": %d, \"native\": %d, \"speed\": %d, \"half\": %d, \"mirror\": %d, \"egress\": %u, \"storm\": [%u, %u, %u], \"tree\": %d, \"edge\": %d, \"guard\": %d}", p ? ", " : "", q->enabled,
               q->isolated, q->native, q->speed, q->half, q->mirror, q->egress, q->storm[0], q->storm[1], q->storm[2], q->tree, q->edge, q->guard);
    }
    puts("]}");
    return 0;
}

int main(int argc, char **argv)
{
    if (argc > 1) return dump(argv[1]);
    static sw_state_t sw;
    static memory_t mem;
    static char out[24 * 1024 + 64];
    const uint8_t mac[6] = {0x02, 0x11, 0x22, 0x33, 0x44, 0xff};
    const char *K = "00112233445566778899aabbccddeeff", *K2 = "ffffffffffffffffffffffffffffffff";

    // the switch
    power_up();
    phy[2][0] = 0x1940;
    regs[0x1300] = 0x6368, regs[0x1352 + 7] = 0x01F6, regs[0x1352 + 1] = 0x0015;
    fdbs = 3, learn(0, 7, 0, 5), learn(1, 7, 20, 2100), learn(2, 1, 0, 4500);
    glitch = 40;
    assert(sw_init(0, 0) && !unlocked);
    for (int i = 0; i < 200; i++) {    // a noisy bus: a reading is right or refused
        if (!sw_read(&sw)) continue;
        assert(sw.port[7].up && sw.port[7].speed == 1000 && sw.port[7].full_duplex && sw.port[1].speed == 100 && !sw.port[0].up);
        assert(!sw.port[2].enabled && sw.port[3].enabled && sw.port[7].rx_bytes == 0x100000000ULL && sw.port[7].tx_bytes == 0x100000000ULL + 60000);
        assert(sw.port[7].rx_unicast == 16000 && sw.port[7].tx_broadcast == 86000 && sw.port[0].rx_bytes == 0);
        assert(sw.macs == 3 && sw.mac[1].vlan == 20 && sw.mac[1].port == 7 && sw.mac[2].port == 1);
    }
    glitch = 0;
    assert(sw_retries() > 0 && writes_elsewhere == 0);
    dead = 1;
    assert(!sw_read(&sw) && !sw_init(0, 0));
    dead = 0;
    regs[0x1300] = 0x6367;
    assert(!sw_init(0, 0));            // another chip is left alone
    regs[0x1300] = 0x6368;
    assert(sw_read(&sw));

    // adoption over inform
    agent_t a = {.home_url = "http://10.0.0.1:8080/inform"};
    char m[600];
    agent_reset(&a);
    assert(agent_state_ok(&a.s) && !a.s.adopted);
    assert(say(&a, "{\"_type\":\"noop\",\"interval\":28}") == 28 && say(&a, "{\"_type\":\"noop\",\"interval\":99999}") == 300);
    assert(say(&a, "nonsense") == 10 && say(&a, "[]") == 10 && say(&a, "{}") == 10);
    say(&a, "{\"_type\":\"setparam\",\"mgmt_cfg\":\"authkey=short\\ncfgversion=1\\nmgmt.servers.1.url=http://6.6.6.6/x\\n\"}");
    assert(!a.s.adopted && !strcmp(a.s.cfgversion, "?") && strstr(a.s.url, "10.0.0.1"));
    snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"1000\",\"mgmt_cfg\":\"x=1\\nauthkey=%s\\ncfgversion=abc\\n\"}", K);
    assert(say(&a, m) == 2 && a.s.adopted && !strcmp(a.s.key, K) && !strcmp(a.s.cfgversion, "abc"));
    say(&a, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"2000\",\"system_cfg\":\"a=b\\n\",\"cfgversion\":\"def\"}");
    assert(!strcmp(a.s.cfgversion, "def"));
    snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"3000\",\"mgmt_cfg\":\"authkey=%s\\ncfgversion=ghi\\n\"}", K2);
    say(&a, m);
    assert(!strcmp(a.s.key, K) && !strcmp(a.s.cfgversion, "ghi"));
    say(&a, "{\"_type\":\"setdefault\",\"server_time_in_utc\":\"2500\"}");   // a recording
    say(&a, "{\"_type\":\"setdefault\"}");
    assert(a.s.adopted);
    static const char *const bad[] = {"https://1.2.3.4/inform", "http://unifi/inform", "http://1.2.3.4:0/x", "http://1.2.3.4:99999/x", "http://1.2.3.4@5.6.7.8/x",
                                      "http://1.2.3.400/x", "http://1.2.3.4/x?y", "http://1.2.3.4.evil/x", "http://-1.2.3.4/x"};
    int t = 4000;
    for (unsigned i = 0; i < sizeof bad / sizeof *bad; i++) {
        snprintf(m, sizeof m, "{\"_type\":\"setparam\",\"server_time_in_utc\":%d,\"mgmt_cfg\":\"mgmt.servers.1.url=%s\"}", t++, bad[i]);
        say(&a, m);
        assert(strstr(a.s.url, "10.0.0.1"));
    }
    say(&a, "{\"_type\":\"setparam\",\"server_time_in_utc\":\"4999\",\"mgmt_cfg\":\"mgmt.servers.1.url=http://10.9.9.9:8080/inform\"}");
    assert(strstr(a.s.url, "10.9.9.9"));
    say(&a, "{\"_type\":\"cmd\",\"cmd\":\"set-locate\",\"server_time_in_utc\":\"5000\"}");
    assert(a.locating);
    say(&a, "{\"_type\":\"cmd\",\"cmd\":\"unset-locate\",\"server_time_in_utc\":\"5001\"}");
    assert(!a.locating);

    // an update UniFi asks for: its version is reported, once, and nothing else changes
    static const char *const no[] = {"", "8", "8.0", "8.0.10.", ".8.0.10", "8..0.10", "8.0.10.1.2", "8.0.x", "8.0.10-rc1", "111111.111111.111111.111111"};
    for (unsigned i = 0; i < sizeof no / sizeof *no; i++) {
        snprintf(m, sizeof m, "{\"_type\":\"upgrade\",\"server_time_in_utc\":\"%u\",\"version\":\"%s\"}", 5002 + i, no[i]);
        assert(say(&a, m) == 10 && !a.version[0] && !a.renew);
    }
    say(&a, "{\"_type\":\"upgrade\",\"version\":\"8.0.10.17910\",\"server_time_in_utc\":\"5001\"}");   // a recording
    assert(!a.version[0]);
    assert(say(&a, "{\"_type\":\"upgrade\",\"version\":\"8.0.10.17910\",\"url\":\"http://x/y.bin\",\"server_time_in_utc\":\"5100\"}") == 1);
    assert(a.renew && !strcmp(a.version, "8.0.10.17910") && a.s.adopted && !strcmp(a.s.cfgversion, "ghi"));
    a.renew = false;
    assert(say(&a, "{\"_type\":\"upgrade\",\"version\":\"8.0.10.17910\",\"server_time_in_utc\":\"5101\"}") == 10 && !a.renew);   // no endless restarts

    // an answer nested deeper than the board's stack bears is refused, and nothing in it is done
    char deep[2048] = "{\"_type\":\"noop\",\"interval\":\"3\",\"x\":";
    size_t start = strlen(deep);
    memset(deep + start, '[', 200), memset(deep + start + 200, ']', 200), strcpy(deep + start + 400, "}");
    assert(say(&a, deep) == 10);
    strcpy(deep + start, "[[[[[[[[]]]]]]]]}");
    assert(say(&a, deep) == 3);

    // new firmware over Wi-Fi: only with the key, for this connection, and as large as fits. run.sh makes request.bin with tools/update.py
    uint8_t key[UPDATE_KEY], nonce[UPDATE_NONCE], req[UPDATE_REQUEST];
    size_t room = 0;
    assert(update_key_ok("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f", key) && key[31] == 31);
    assert(!update_key_ok("", key) && !update_key_ok("00", key) && !update_key_ok("zz0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f", key));
    for (int i = 0; i < UPDATE_NONCE; i++) nonce[i] = 200 - i;
    FILE *rq = fopen("request.bin", "rb");
    if (rq) {
        assert(fread(req, 1, sizeof req, rq) == sizeof req);
        fclose(rq);
        assert(update_allowed(key, nonce, req, 5000, &room) && room == 5000 && !update_allowed(key, nonce, req, 4999, &room));
        for (unsigned i = 0; i < sizeof req; i++) {
            req[i] ^= 1;
            assert(!update_allowed(key, nonce, req, SIZE_MAX, &room));
            req[i] ^= 1;
        }
        nonce[0] ^= 1;
        assert(!update_allowed(key, nonce, req, 5000, &room));
        nonce[0] ^= 1;
        key[0] ^= 1;
        assert(!update_allowed(key, nonce, req, 5000, &room));
        puts("update request of tools/update.py read");
    } else {
        assert(!"no request.bin: run test/run.sh");
    }

    // packets
    static uint8_t p[4096];
    strcpy((char *)p + PKT_HEADER, "{\"_type\":\"noop\"}");
    size_t n = pkt_seal(p, sizeof p, 16, mac, K);
    static uint8_t q[4096];
    memcpy(q, p, n);
    assert(pkt_open(q, sizeof q, n, mac, K) == 16 && !strcmp((char *)q + PKT_HEADER, "{\"_type\":\"noop\"}"));
    assert(pkt_open(memcpy(q, p, n), sizeof q, n, mac, K2) < 0);
    for (size_t i = 0; i < n; i++) {   // any changed byte is noticed
        memcpy(q, p, n);
        q[i] ^= 1;
        assert(pkt_open(q, sizeof q, n, mac, K) < 0);
    }
    for (size_t i = 0; i < n; i++) assert(pkt_open(memcpy(q, p, n), sizeof q, i, mac, K) < 0);
    assert(pkt_seal(p, 60, 16, mac, K) == 0);

    // the status, with as many addresses as fit, for run.sh to check with dragoman's own decoder
    device_t d = {.hostname = "tl-\"sg\"108", .ip = "192.0.2.98", .netmask = "255.255.255.0", .gateway = "", .boot_id = "b", .guest_token = "t", .uplink = 8,
                  .uptime = 90061, .now = 1798243200, .mem_total = 300000, .mem_used = 100000};
    memcpy(d.mac, mac, 6);
    memory_update(&mem, &sw, 100);
    sw.port[7].up = false;
    memory_update(&mem, &sw, 200);
    sw.port[7].up = true;
    assert(mem.link_downs[7] == 1 && mem.learned[0].since == 100);
    for (int big = 0; big < 2; big++) {
        if (big) {
            sw.macs = SW_MACS;
            for (int i = 0; i < SW_MACS; i++) sw.mac[i] = (sw_mac_t){.mac = {2, 0, 0, 0, 1, i}, .port = i % 8, .vlan = 4000};
            memory_update(&mem, &sw, 300);
        }
        json_t j;
        js_init(&j, out + PKT_HEADER, 24 * 1024);
        static tree_t tree = {.on = true, .state = {2, 2, 0, 1, 2, 2, 2, 2}, .role = {2, 2, 3, 2, 2, 2, 2, 1}, .cost = {20000, 200000, 20000, 20000, 20000, 20000, 20000, 20000}, .root = {0x10, 0, 2, 9, 9, 9, 9, 9},
                              .beyond = {[7] = {2, 9, 9, 9, 9, 8}}, .its_port = {[7] = 24}};
        if (big) tree.its_port[7] = 0; // none heard
        assert(payload(&j, &a, &d, &sw, &mem, &tree, 0xFF));
        printf("status %zu bytes, %d addresses\n", j.len, sw.macs);
        n = pkt_seal((uint8_t *)out, sizeof out, j.len, mac, K);
        FILE *f = fopen(big ? "big.bin" : "small.bin", "wb");
        fwrite(out, 1, n, f);
        fclose(f);
    }
    say(&a, "{\"_type\":\"setdefault\",\"server_time_in_utc\":\"6000\"}");
    assert(!a.s.adopted && !strcmp(a.s.key, DEFAULT_KEY) && strstr(a.s.url, "10.0.0.1") && a.s.last_answer == 0);
    test_apply();
    test_doors();
    test_dot1x_config();
    test_agent_applies();
    puts("C tests passed");
}
