#include "access.h"

#include <string.h>

#include "esp_log.h"

static const char *TAG = "access";
enum {
    ANSWER_MS = 2000, TRIES = 3,       // how long to wait for an answer, how often to ask one server
    SILENT_MS = 15 * 1000,             // no server answered: again after this
    REFUSED_MS = 60 * 1000, FALLBACK_MS = 300 * 1000,   // refused: asked about again after this
    FORGET_MS = 600 * 1000,            // not let in and not heard
    MOVE_MS = 10 * 1000,               // silent this long on one port, a device may be on another
    BURST = 10,
};

static bool guarded(const access_t *a, int port) { return a->c.port[port].access != ACCESS_OPEN; }

static host_t *find(const access_t *a, int port, const uint8_t mac[6])
{
    for (int i = 0; i < ACCESS_HOSTS; i++) {
        const host_t *h = &a->host[port][i];
        if (h->state != HOST_NONE && !memcmp(h->mac, mac, 6)) return (host_t *)h;
    }
    return NULL;
}

static void say(int port, const host_t *h, const char *what)
{
    ESP_LOGI(TAG, "port %d: %02x:%02x:%02x:%02x:%02x:%02x %s", port + 1, h->mac[0], h->mac[1], h->mac[2], h->mac[3], h->mac[4], h->mac[5], what);
}

static void drop(access_t *a, int port, host_t *h)
{
    for (int i = 0; i < ACCESS_ASKS; i++) if (a->ask[i].busy && a->ask[i].port == port && !memcmp(a->ask[i].mac, h->mac, 6)) a->ask[i].busy = false;
    memset(h, 0, sizeof *h);
}

static void clear(access_t *a, int port)
{
    for (int i = 0; i < ACCESS_HOSTS; i++) if (a->host[port][i].state != HOST_NONE) drop(a, port, &a->host[port][i]);
}

static const host_t *let_in(const access_t *a, int port)
{
    for (int i = 0; i < ACCESS_HOSTS; i++) if (a->host[port][i].state == HOST_IN) return &a->host[port][i];
    return NULL;
}

void access_config(access_t *a, const config_t *c, int64_t now)
{
    bool all = !a->set || a->c.dot1x != c->dot1x || a->c.assigned != c->assigned || a->c.fallback != c->fallback || a->c.servers != c->servers ||
               memcmp(a->c.server, c->server, sizeof c->server);
    for (int i = 0; i < c->vlans && !all; i++) if (c->vlans != a->c.vlans || c->vlan[i].id != a->c.vlan[i].id) all = true;
    if (c->vlans != a->c.vlans) all = true;
    for (int p = 0; p < SW_PORTS; p++) {
        if (all || a->c.port[p].access != c->port[p].access) clear(a, p);
        if (all) a->tokens[p] = BURST;
    }
    if (all) a->server = 0, a->token_at = now;
    a->c = *c;
    a->set = true;
}

void access_link(access_t *a, int port, bool up)
{
    if (!up && a->up[port]) clear(a, port);
    a->up[port] = up;
}

static host_t *make(access_t *a, int port, const uint8_t mac[6], int64_t now)
{
    host_t *h = NULL;
    for (int i = 0; i < ACCESS_HOSTS; i++) {   // a free place, or that of whoever is not in and was heard longest ago
        host_t *x = &a->host[port][i];
        if (x->state == HOST_NONE) {
            h = x;
            break;
        }
        if (x->state != HOST_IN && !x->asked && (!h || x->seen < h->seen)) h = x;
    }
    if (!h) return NULL;
    drop(a, port, h);
    memcpy(h->mac, mac, 6);
    h->state = HOST_NEW;
    h->seen = h->ask_at = now;
    return h;
}

void access_seen(access_t *a, int port, const uint8_t mac[6], int64_t now)
{
    if (a->c.port[port].access != ACCESS_BY_MAC || !a->up[port] || mac[0] & 1 || !memcmp(mac, a->own, 6)) return;
    host_t *h = find(a, port, mac);
    if (h) {
        h->seen = now;
        return;
    }
    for (int p = 0; p < SW_PORTS; p++) {       // an address alone does not take a device's place on another port while that is there
        host_t *x = p == port ? NULL : find(a, p, mac);
        if (!x || x->state != HOST_IN) continue;
        if (now - x->seen < MOVE_MS) return;
        drop(a, p, x);
    }
    make(a, port, mac, now);
}

void access_adopt(access_t *a, int port, const uint8_t mac[6], int vlan, int64_t now)
{
    if (a->c.port[port].access != ACCESS_BY_MAC || find(a, port, mac)) return;
    const host_t *other = let_in(a, port);
    host_t *h = other && other->vlan != vlan ? NULL : make(a, port, mac, now);
    if (!h) return;
    a->up[port] = true;
    h->state = HOST_IN;
    h->vlan = vlan;
    say(port, h, "was in before the restart and stays until the server is asked");
}

static void refuse(access_t *a, int port, host_t *h, bool fallback, const char *why, int64_t now)
{
    uint8_t next = fallback && a->c.fallback ? HOST_FALLBACK : HOST_REFUSED;
    if (h->state != next) say(port, h, next == HOST_FALLBACK ? "refused by the server: fallback network" : why);
    h->state = next;
    h->vlan = 0;
    h->over = false;
    h->ask_at = now + (next == HOST_FALLBACK ? FALLBACK_MS : REFUSED_MS);
}

static void verdict(access_t *a, int port, host_t *h, const radius_answer_t *r, int64_t now)
{
    if (!r->accept) {
        refuse(a, port, h, true, "refused by the server", now);
        return;
    }
    int vlan = a->c.assigned ? r->vlan : 0;
    bool have = !vlan;
    for (int i = 0; i < a->c.vlans; i++) if (a->c.vlan[i].id == vlan) have = true;
    if (!have) {
        refuse(a, port, h, false, "let in by the server, but into a network this switch does not have: kept out", now);
        return;
    }
    for (int p = 0; p < SW_PORTS; p++) {
        const host_t *x = p == port ? NULL : find(a, p, h->mac);
        if (!x || x->state != HOST_IN) continue;
        refuse(a, port, h, false, "is let in on another port: kept out", now);
        return;
    }
    for (int i = 0; i < ACCESS_HOSTS; i++) {
        const host_t *x = &a->host[port][i];
        if (x == h || x->state != HOST_IN || x->vlan == vlan) continue;
        refuse(a, port, h, false, "belongs in another network than who is on this port already: kept out", now);
        return;
    }
    if (h->state != HOST_IN || h->vlan != vlan) {
        say(port, h, "let in");
        if (vlan) ESP_LOGI(TAG, "port %d: network %d", port + 1, vlan);
    }
    h->state = HOST_IN;
    h->vlan = vlan;
    h->over = false;
    h->ask_at = r->session ? now + (r->session < 30 ? 30 : (int64_t)r->session) * 1000 : 0;
    if (h->ask_at) h->over = true;             // from then on only a new answer keeps it in
}

static void post(access_t *a, int slot, const uint8_t ip[4], int64_t now)
{
    ask_t *q = &a->ask[slot];
    uint8_t b[RADIUS_ASK], fresh[16];
    a->random(fresh, sizeof fresh);
    // The same question again would do; a new one makes an answer to the old one worthless, which costs a slow server one more try.
    a->random(&q->id, 1);
    size_t n = radius_ask(b, q->auth, q->id, fresh, &(radius_ask_t){.host = q->mac, .own = a->own, .name = a->name, .secret = a->c.server[q->server].secret,
                                                                    .ip = {ip[0], ip[1], ip[2], ip[3]}, .port = q->port + 1});
    q->tries++;
    q->next = now + ANSWER_MS;
    a->send(a->arg, slot, q->server, b, n);
}

static void ask(access_t *a, int port, host_t *h, const uint8_t ip[4], int64_t now)
{
    for (int i = 0; i < ACCESS_ASKS; i++) {
        ask_t *q = &a->ask[i];
        if (q->busy) continue;
        *q = (ask_t){.busy = true, .port = port, .server = a->server};
        memcpy(q->mac, h->mac, 6);
        h->asked = true;
        post(a, i, ip, now);
        return;
    }
}

static void unanswered(access_t *a, ask_t *q, int64_t now)
{
    host_t *h = find(a, q->port, q->mac);
    q->busy = false;
    if (!h) return;
    h->asked = false;
    if (h->state == HOST_IN && h->over) {
        say(q->port, h, "its time is up and no server answers: out");
        h->state = HOST_NEW, h->over = false, h->vlan = 0;
    } else {
        say(q->port, h, h->state == HOST_IN ? "no server answers; it stays in" : "no server answers; it waits");
    }
    h->ask_at = now + SILENT_MS;
}

void access_run(access_t *a, int64_t now, const uint8_t ip[4])
{
    if (!a->set || !a->c.dot1x) return;
    for (; now - a->token_at >= 1000; a->token_at += 1000)
        for (int p = 0; p < SW_PORTS; p++) if (a->tokens[p] < BURST) a->tokens[p]++;
    for (int i = 0; i < ACCESS_ASKS; i++) {
        ask_t *q = &a->ask[i];
        if (!q->busy || now < q->next) continue;
        if (q->tries >= TRIES) {
            q->tries = 0;
            q->server = (q->server + 1) % a->c.servers;
            q->servers++;
        }
        if (!ip || q->servers >= a->c.servers) unanswered(a, q, now);
        else post(a, i, ip, now);
    }
    for (int p = 0; p < SW_PORTS; p++) {
        if (a->c.port[p].access != ACCESS_BY_MAC) continue;
        int64_t idle = (int64_t)a->c.port[p].idle * 1000;
        for (int i = 0; i < ACCESS_HOSTS; i++) {
            host_t *h = &a->host[p][i];
            if (h->state == HOST_NONE || h->asked) continue;
            bool in = h->state == HOST_IN;
            if (in ? idle && now - h->seen > idle : now - h->seen > FORGET_MS) {
                if (in) say(p, h, "silent too long: out");
                drop(a, p, h);
            } else if (h->ask_at && now >= h->ask_at) {
                if (!ip || !a->c.servers) {
                    if (in && h->over) h->state = HOST_NEW, h->over = false, h->vlan = 0;   // its time is up, and there is nobody to ask
                } else if (in || a->tokens[p] > 0) {
                    if (!in) a->tokens[p]--;
                    ask(a, p, h, ip, now);
                }
            }
        }
    }
}

void access_packet(access_t *a, int slot, uint8_t *b, size_t len, int64_t now)
{
    radius_answer_t r;
    ask_t *q = &a->ask[slot];
    if (!q->busy || !radius_answer(&r, b, len, q->id, q->auth, a->c.server[q->server].secret)) return;
    q->busy = false;
    a->server = q->server;
    host_t *h = find(a, q->port, q->mac);
    if (!h) return;
    h->asked = false;
    verdict(a, q->port, h, &r, now);
}

bool access_authorized(const access_t *a, int port) { return !guarded(a, port) || let_in(a, port); }

bool access_in(const access_t *a, int port, const uint8_t mac[6])
{
    if (!guarded(a, port)) return true;
    const host_t *h = find(a, port, mac);
    return h && (h->state == HOST_IN || (h->state == HOST_FALLBACK && !let_in(a, port)));   // who was refused gives way to who was let in
}

int access_vlan(const access_t *a, int port)
{
    if (!guarded(a, port)) return 0;
    const host_t *h = let_in(a, port);
    if (h) return h->vlan;
    for (int i = 0; i < ACCESS_HOSTS; i++) if (a->host[port][i].state == HOST_FALLBACK) return a->c.fallback;
    return -1;
}

void access_place(const access_t *a, config_t *c)
{
    for (int p = 0; p < SW_PORTS; p++) {
        int vlan = access_vlan(a, p), bit = 1 << p;
        if (vlan < 0) c->port[p].access = ACCESS_SHUT;
        if (vlan <= 0) continue;
        c->port[p].native = vlan;
        for (int i = 0; i < c->vlans; i++) {
            bool here = c->vlan[i].id == vlan;
            c->vlan[i].members = (c->vlan[i].members & ~bit) | (here ? bit : 0);
            c->vlan[i].untagged = (c->vlan[i].untagged & ~bit) | (here ? bit : 0);
        }
    }
}
