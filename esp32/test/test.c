// The agent on a PC, against a made-up switch chip. Run test/run.sh.
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/agent.h"
#include "../main/packet.h"
#include "cJSON.h"

static uint16_t regs[0x10000];
static int glitch, dead, unlocked, writes_elsewhere;
static struct { uint8_t mac[6]; int port, vlan, at; } fdb[200];
static int fdbs;

void random_bytes(void *o, size_t n) { for (uint8_t *p = o; n--;) *p++ = rand(); }
bool bus_init(int a, int b) { return true; }

static uint64_t count(int port, int off) { return port == 7 ? 0x100000000ULL + off * 1000 : 0; }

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
        assert(v == (3 << 4 | 4));     // a lookup, never a write to the table
        int best = -1;
        for (int i = 0; i < fdbs; i++) if (fdb[i].at >= regs[0x501] && (best < 0 || fdb[i].at < fdb[best].at)) best = i;
        regs[0x502] = 0;
        if (best < 0) break;
        const uint8_t *m = fdb[best].mac;
        int at = fdb[best].at;
        regs[0x502] = 0x1000 | (at & 0x7FF) | (at & 0x800) << 3 | (at & 0x1000) >> 1;
        regs[0x522] = m[0] << 8 | m[1], regs[0x521] = m[2] << 8 | m[3], regs[0x520] = m[4] << 8 | m[5];
        regs[0x523] = fdb[best].vlan, regs[0x524] = fdb[best].port << 8;
        break; }
    case 0x1F00: assert(v == 1); regs[0x1F04] = (regs[0x1F02] >> 5 & 7) == 2 ? 0x1940 : 0x1140; break;   // port 3 is off
    case 0x0501: case 0x1F02: case 0x1D15: regs[r] = v; break;
    default: writes_elsewhere++;
    }
    return true;
}

static void learn(int i, int port, int vlan, int at)
{
    memcpy(fdb[i].mac, (uint8_t[]){0x02, 0, 0, 0, i >> 8, i}, 6);
    fdb[i].port = port, fdb[i].vlan = vlan, fdb[i].at = at;
}

static int say(agent_t *a, const char *s) { return agent_handle(a, s); }

int main(void)
{
    static sw_state_t sw;
    static memory_t mem;
    static char out[24 * 1024 + 64];
    const uint8_t mac[6] = {0x02, 0x11, 0x22, 0x33, 0x44, 0xff};
    const char *K = "00112233445566778899aabbccddeeff", *K2 = "ffffffffffffffffffffffffffffffff";

    // the switch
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
        assert(payload(&j, &a, &d, &sw, &mem));
        printf("status %zu bytes, %d addresses\n", j.len, sw.macs);
        n = pkt_seal((uint8_t *)out, sizeof out, j.len, mac, K);
        FILE *f = fopen(big ? "big.bin" : "small.bin", "wb");
        fwrite(out, 1, n, f);
        fclose(f);
    }
    say(&a, "{\"_type\":\"setdefault\",\"server_time_in_utc\":\"6000\"}");
    assert(!a.s.adopted && !strcmp(a.s.key, DEFAULT_KEY) && strstr(a.s.url, "10.0.0.1") && a.s.last_answer == 0);
    puts("C tests passed");
}
