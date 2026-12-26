// 802.1X by address on a PC: access.c with made-up ports, devices, RADIUS servers and time. The server here is written from the RFCs, not with main/radius.c.
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/access.h"
#include "mbedtls/md.h"
#include "mbedtls/md5.h"

static access_t a;
static config_t c;
static int64_t now;
static const uint8_t ip[4] = {192, 0, 2, 9};
static const uint8_t own[6] = {2, 0, 0, 0, 0, 0xff};

static struct { bool dead; int asked; } server[3];
static struct { bool accept; int vlan, session; } book[256];   // what a server says about the device ...:nn
static struct { uint8_t b[400]; size_t n; int slot, server; } wire[64];
static int wires;

static void rnd(void *to, size_t n) { for (uint8_t *p = to; n--;) *p++ = rand(); }

static void hmac(uint8_t out[16], const uint8_t *b, size_t n, const char *secret)
{
    mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_MD5), (const uint8_t *)secret, strlen(secret), b, n, out);
}

static const uint8_t *attribute(const uint8_t *b, size_t n, int type, int *len)
{
    for (size_t at = 20; at < n; at += b[at + 1]) {
        assert(at + 2 <= n && b[at + 1] >= 2 && at + b[at + 1] <= n);
        if (b[at] == type) return *len = b[at + 1] - 2, b + at + 2;
    }
    return NULL;
}

static void on_send(void *arg, int slot, int s, const uint8_t *b, size_t n)
{
    server[s].asked++;
    assert(wires < 64 && n <= sizeof wire[0].b);
    memcpy(wire[wires].b, b, n);
    wire[wires].n = n, wire[wires].slot = slot, wire[wires].server = s;
    wires++;
}

// A server's answer to a question; how: 0 right, 1 wrong secret, 2 without the second mark, 3 a byte changed, 4 VLAN by name
static size_t answer(uint8_t *out, const uint8_t *q, size_t n, const char *secret, int how)
{
    uint8_t copy[400], m[16], plain[16], pad[16], key[200];
    int len;
    memcpy(copy, q, n);
    assert(q[0] == 1 && (size_t)(q[2] << 8 | q[3]) == n && q[20] == 80);   // the mark comes first
    memset(copy + 22, 0, 16);
    hmac(m, copy, n, secret);
    assert(!memcmp(m, q + 22, 16));
    const uint8_t *user = attribute(q, n, 1, &len);
    assert(len == 12);
    const uint8_t *hidden = attribute(q, n, 2, &len);
    assert(len == 16);
    size_t sl = strlen(secret);
    memcpy(key, secret, sl);
    memcpy(key + sl, q + 4, 16);
    mbedtls_md5(key, sl + 16, pad);
    for (int i = 0; i < 16; i++) plain[i] = hidden[i] ^ pad[i];
    assert(!memcmp(plain, user, 12) && !plain[12] && !plain[15]);
    char last[3] = {user[10], user[11], 0};
    int id = strtol(last, NULL, 16);
    if (how == 1) secret = "another";
    uint8_t *p = out + 20;
    out[0] = book[id].accept ? 2 : 3, out[1] = q[1];
    memcpy(out + 4, q + 4, 16);
    if (book[id].vlan || how == 4) {
        char v[8];
        int k = how == 4 ? sprintf(v, "guest") : sprintf(v, "%d", book[id].vlan);
        memcpy(p, (uint8_t[]){64, 6, 0, 0, 0, 13, 65, 6, 0, 0, 0, 6, 81, k + 2}, 14);
        memcpy(p + 14, v, k);
        p += 14 + k;
    }
    if (book[id].session) memcpy(p, (uint8_t[]){27, 6, 0, 0, book[id].session >> 8, book[id].session}, 6), p += 6;
    uint8_t *mark = NULL;
    if (how != 2) *p++ = 80, *p++ = 18, mark = p, memset(p, 0, 16), p += 16;
    size_t k = p - out;
    out[2] = k >> 8, out[3] = k;
    if (mark) hmac(m, out, k, secret), memcpy(mark, m, 16);
    static uint8_t all[1000];
    memcpy(all, out, k);
    memcpy(all + k, secret, strlen(secret));
    mbedtls_md5(all, k + strlen(secret), out + 4);
    if (how == 3) out[rand() % k] ^= 1 << rand() % 8;
    return k;
}

static void deliver(int how)
{
    int n = wires;
    wires = 0;
    for (int i = 0; i < n; i++) {
        uint8_t b[400];
        if (server[wire[i].server].dead) continue;
        size_t k = answer(b, wire[i].b, wire[i].n, c.server[wire[i].server].secret, how);
        access_packet(&a, wire[i].slot, b, k, now);
    }
}

static const uint8_t *dev(int n)
{
    static uint8_t m[8][6];
    static int k;
    k = (k + 1) % 8;
    memcpy(m[k], (uint8_t[]){2, 0xAB, 0, 0, n >> 8, n}, 6);
    return m[k];
}

static void pass(int ms, int how)      // time goes by, the servers answer
{
    for (int64_t end = now + ms; now < end; now += 250) access_run(&a, now, ip), deliver(how);
}

static void fresh(int servers)
{
    memset(&a, 0, sizeof a), memset(&c, 0, sizeof c), memset(server, 0, sizeof server), memset(book, 0, sizeof book);
    wires = 0;
    now = 1000;
    memcpy(a.own, own, 6);
    strcpy(a.name, "switch");
    a.send = on_send, a.random = rnd;
    c.dot1x = c.assigned = true;
    c.vlans = 3;
    c.vlan[0].id = 1, c.vlan[0].members = c.vlan[0].untagged = 0xFF, c.vlan[1].id = 20, c.vlan[1].members = 0x80, c.vlan[2].id = 50, c.vlan[2].members = 0xFF;
    c.servers = servers;
    for (int i = 0; i < servers; i++) c.server[i].port = 1812, c.server[i].ip[3] = i + 1, sprintf(c.server[i].secret, "secret %d", i);
    for (int p = 0; p < 4; p++) c.port[p].access = ACCESS_BY_MAC, c.port[p].native = 1;
    c.port[4].access = ACCESS_SHUT;
    access_config(&a, &c, now);
    for (int p = 0; p < 8; p++) access_link(&a, p, true);
}

static void test_one_by_one(void)
{
    fresh(2);
    book[1].accept = book[2].accept = book[3].accept = true;
    book[2].vlan = book[3].vlan = 20;
    access_seen(&a, 0, dev(1), now);
    assert(!access_in(&a, 0, dev(1)) && !access_authorized(&a, 0) && access_in(&a, 7, dev(1)) && access_authorized(&a, 7));
    pass(500, 0);
    assert(access_in(&a, 0, dev(1)) && access_authorized(&a, 0) && access_vlan(&a, 0) == 0 && !access_in(&a, 1, dev(1)) && !access_in(&a, 0, dev(2)));
    access_seen(&a, 0, dev(2), now);   // belongs in another network than the one there
    access_seen(&a, 1, dev(2), now);   // who is refused on one port may be let in on another
    pass(500, 0);
    assert(!access_in(&a, 0, dev(2)) && access_in(&a, 1, dev(2)) && access_vlan(&a, 1) == 20);
    config_t d = c;
    access_place(&a, &d);
    assert(d.port[1].native == 20 && d.vlan[1].members == 0x82 && d.vlan[1].untagged == 2 && d.vlan[0].members == 0xFD && d.vlan[2].members == 0xFD && d.port[0].native == 1);
    assert(d.port[1].access == ACCESS_BY_MAC && d.port[0].access == ACCESS_BY_MAC && d.port[2].access == ACCESS_SHUT);
    access_seen(&a, 1, dev(3), now), access_seen(&a, 1, dev(9), now), access_seen(&a, 4, dev(1), now);
    pass(500, 0);
    assert(access_in(&a, 1, dev(3)) && !access_in(&a, 1, dev(9)) && !access_in(&a, 4, dev(1)) && !access_authorized(&a, 4));
    // Its address on another port: not while it is here, then there.
    access_seen(&a, 0, dev(1), now), access_seen(&a, 2, dev(1), now);
    pass(500, 0);
    assert(access_in(&a, 0, dev(1)) && !access_in(&a, 2, dev(1)));
    pass(11000, 0);
    access_seen(&a, 2, dev(1), now);
    pass(500, 0);
    assert(!access_in(&a, 0, dev(1)) && access_in(&a, 2, dev(1)));
    access_link(&a, 2, false);
    assert(!access_in(&a, 2, dev(1)) && !access_authorized(&a, 2) && access_vlan(&a, 2) < 0);
    access_seen(&a, 2, dev(1), now);   // no link, nobody
    assert(!access_in(&a, 2, dev(1)));
    // The same config again changes nothing; another server ends every session.
    access_config(&a, &c, now);
    assert(access_in(&a, 1, dev(2)));
    c.port[1].egress = 1000;
    access_config(&a, &c, now);
    assert(access_in(&a, 1, dev(2)));
    strcpy(c.server[0].secret, "new");
    access_config(&a, &c, now);
    assert(!access_in(&a, 1, dev(2)) && access_vlan(&a, 1) < 0);
    c.port[1].access = ACCESS_OPEN;
    access_config(&a, &c, now);
    assert(access_in(&a, 1, dev(77)) && access_authorized(&a, 1));
}

static void test_fallback(void)
{
    fresh(1);
    c.fallback = 50;
    access_config(&a, &c, now);
    book[2].accept = true, book[2].vlan = 20;
    book[4].accept = true, book[4].vlan = 99;
    access_seen(&a, 0, dev(1), now);
    pass(500, 0);
    assert(access_in(&a, 0, dev(1)) && access_vlan(&a, 0) == 50 && !access_authorized(&a, 0));
    access_seen(&a, 0, dev(2), now);
    pass(500, 0);
    assert(access_in(&a, 0, dev(2)) && !access_in(&a, 0, dev(1)) && access_vlan(&a, 0) == 20);   // a stranger gives way
    access_seen(&a, 1, dev(4), now);
    pass(500, 0);
    assert(!access_in(&a, 1, dev(4)) && access_vlan(&a, 1) < 0);   // a network that is not here: not the fallback one either
    book[1].accept = true;             // registered meanwhile
    access_link(&a, 0, false), access_link(&a, 0, true);
    access_seen(&a, 0, dev(1), now);
    pass(500, 0);
    assert(access_in(&a, 0, dev(1)) && access_authorized(&a, 0) && !access_vlan(&a, 0));
    // By a name: not read as a number, not let in.
    access_seen(&a, 2, dev(2), now);
    book[7].accept = true;
    access_seen(&a, 3, dev(7), now);
    pass(500, 4);
    assert(!access_in(&a, 3, dev(7)));
    c.assigned = false;                // and where the server has no say about networks, it lets in as the port is
    access_config(&a, &c, now);
    access_seen(&a, 3, dev(2), now);
    pass(500, 0);
    assert(access_in(&a, 3, dev(2)) && !access_vlan(&a, 3));
}

static void test_forged(void)
{
    static const int how[] = {1, 2, 3};
    for (int round = 0; round < 3000; round++) {
        fresh(1);
        book[1].accept = true;
        book[1].vlan = 20;
        access_seen(&a, 0, dev(1), now);
        int h = how[round % 3];
        access_run(&a, now, ip);
        uint8_t last[400];
        size_t n = wire[0].n;
        memcpy(last, wire[0].b, n);
        deliver(h);
        assert(!access_in(&a, 0, dev(1)));
        uint8_t b[400];
        for (size_t cut = 0; cut < 50; cut += 7) {
            size_t k = answer(b, last, n, c.server[0].secret, 0);
            access_packet(&a, 0, b, cut, now);
            assert(!access_in(&a, 0, dev(1)) && k > 50);
        }
        for (int i = 0; i < 20; i++) rnd(b, sizeof b), b[0] = 2, access_packet(&a, 0, b, sizeof b, now);
        access_packet(&a, 1, b, answer(b, last, n, c.server[0].secret, 0), now);   // a right one, to a question nobody asked
        assert(!access_in(&a, 0, dev(1)));
        access_packet(&a, 0, b, answer(b, last, n, c.server[0].secret, 0), now);
        assert(access_in(&a, 0, dev(1)));       // the right one still counts
        access_link(&a, 0, false), access_link(&a, 0, true);
        access_packet(&a, 0, b, answer(b, last, n, c.server[0].secret, 0), now);   // and only once
        assert(!access_in(&a, 0, dev(1)));
    }
}

static void test_silence(void)
{
    fresh(2);
    book[1].accept = book[2].accept = true, book[2].session = 60;
    server[0].dead = true;
    access_seen(&a, 0, dev(1), now);
    pass(5500, 0);
    assert(!access_in(&a, 0, dev(1)) && server[0].asked == 3);
    pass(1000, 0);
    assert(access_in(&a, 0, dev(1)) && server[1].asked == 1);
    access_seen(&a, 1, dev(2), now);
    pass(500, 0);
    assert(access_in(&a, 1, dev(2)) && server[0].asked == 3);   // the one that answered is asked first
    server[1].dead = true;
    for (int s = 0; s < 58; s++) access_seen(&a, 0, dev(1), now), access_seen(&a, 1, dev(2), now), pass(1000, 0);
    assert(access_in(&a, 1, dev(2)));
    for (int s = 0; s < 16; s++) access_seen(&a, 0, dev(1), now), access_seen(&a, 1, dev(2), now), pass(1000, 0);
    assert(access_in(&a, 0, dev(1)) && !access_in(&a, 1, dev(2)));   // no server: who is in stays, unless its time is up
    access_seen(&a, 2, dev(3), now), book[3].accept = true;
    pass(13000, 0);
    assert(!access_in(&a, 2, dev(3)));
    server[0].dead = false;
    pass(30000, 0);
    assert(access_in(&a, 2, dev(3)) && access_in(&a, 1, dev(2)));
    // No network: nothing is sent and nobody let in; it is made good later.
    fresh(1);
    book[1].accept = true;
    access_seen(&a, 0, dev(1), now);
    for (int i = 0; i < 100; i++) access_run(&a, now += 250, NULL);
    assert(!wires && !access_in(&a, 0, dev(1)));
    pass(500, 0);
    assert(access_in(&a, 0, dev(1)));
    // After a restart of the board
    fresh(1);
    server[0].dead = true;
    memset(a.up, 0, sizeof a.up);
    access_adopt(&a, 0, dev(1), 20, now), access_adopt(&a, 0, dev(5), 50, now), access_adopt(&a, 4, dev(1), 0, now), access_adopt(&a, 7, dev(1), 0, now);
    access_link(&a, 0, true);
    assert(access_in(&a, 0, dev(1)) && access_vlan(&a, 0) == 20 && !access_in(&a, 0, dev(5)) && !access_in(&a, 4, dev(1)));
    pass(60000, 0);
    assert(access_in(&a, 0, dev(1)));
    server[0].dead = false;
    pass(30000, 0);
    assert(!access_in(&a, 0, dev(1)) && access_vlan(&a, 0) < 0);     // the server says no
}

static void test_idle_and_floods(void)
{
    fresh(1);
    for (int i = 0; i < 256; i++) book[i].accept = i < 4;
    c.port[0].idle = 120;
    access_config(&a, &c, now);
    access_seen(&a, 0, dev(1), now), access_seen(&a, 1, dev(2), now);
    pass(119000, 0);
    assert(access_in(&a, 0, dev(1)));
    pass(2000, 0);
    assert(!access_in(&a, 0, dev(1)) && access_in(&a, 1, dev(2)));
    // Somebody makes up addresses on one port: the server is not flooded, who is in stays in, and another port is served.
    server[0].asked = 0;
    for (int s = 0; s < 60; s++) {
        for (int i = 0; i < 50; i++) access_seen(&a, 1, dev(256 + rand() % 60000), now);
        access_seen(&a, 1, dev(2), now);
        if (s == 30) access_seen(&a, 2, dev(3), now);
        pass(1000, 0);
        assert(access_in(&a, 1, dev(2)));
        if (s == 31) assert(access_in(&a, 2, dev(3)));
    }
    assert(server[0].asked <= 10 + 60 + 2);
    access_seen(&a, 1, own, now), access_seen(&a, 1, (uint8_t[]){0xFF, 1, 2, 3, 4, 5}, now);
    assert(!access_in(&a, 1, own));
}

// Anything at all happens, in any order. Whoever is in was let in by the server for that very port's network, or is in the fallback network.
static void test_anything(void)
{
    int let = 0, fell = 0;
    for (int round = 0; round < 400; round++) {
        srand(round);
        fresh(1 + rand() % 3);
        c.fallback = rand() % 2 ? 50 : 0;
        for (int i = 0; i < 12; i++) book[i].accept = rand() % 3, book[i].vlan = (int[]){0, 0, 1, 20, 50, 99}[rand() % 6], book[i].session = rand() % 4 ? 0 : 30 + rand() % 100;
        access_config(&a, &c, now);
        for (int step = 0; step < 400; step++) {
            int p = rand() % 8;
            switch (rand() % 12) {
            case 0: access_link(&a, p, rand() % 2); break;
            case 1: server[rand() % c.servers].dead = !(rand() % 3); break;
            case 2: if (!(rand() % 10)) c.port[p % 4].access = rand() % 3, access_config(&a, &c, now); break;
            case 3: now += rand() % 20000; break;
            default: access_seen(&a, p, dev(rand() % 12), now);
            }
            pass(rand() % 1500, rand() % 5 ? 0 : 1 + rand() % 3);
            for (int q = 0; q < 8; q++) {
                int in = 0, vlan = access_vlan(&a, q);
                for (int i = 0; i < 12; i++) {
                    if (c.port[q].access == ACCESS_OPEN) continue;
                    if (!access_in(&a, q, dev(i))) continue;
                    in++;
                    assert(c.port[q].access == ACCESS_BY_MAC && a.up[q]);
                    if (access_authorized(&a, q)) {
                        assert(book[i].accept && book[i].vlan == vlan && vlan != 99);
                        let++;
                    } else {
                        assert(c.fallback && vlan == c.fallback && !book[i].accept);
                        fell++;
                    }
                }
                assert(in || vlan <= 0 || c.port[q].access == ACCESS_OPEN);
            }
        }
    }
    printf("802.1X: 400 made-up mornings, %d times somebody in, %d in the fallback network\n", let, fell);
}

int main(void)
{
    test_one_by_one();
    test_fallback();
    test_forged();
    test_silence();
    test_idle_and_floods();
    test_anything();
    puts("802.1X tests passed");
}
