#include "config.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { int id, mode; bool on; } slot_t;   // switch.vlan.<slot>
enum { NONE, UNTAGGED, TAGGED };
#define SLOTS 64

// A whole number and nothing else, within lo to hi; -1 for anything else.
static long whole(const char *s, long lo, long hi)
{
    char *end;
    if (*s < '0' || *s > '9') return -1;
    long v = strtol(s, &end, 10);
    return *end || v < lo || v > hi ? -1 : v;
}

// Matches a line's name against a pattern in which each '#' stands for a number, put into n[].
static bool match(const char *name, const char *pattern, int *n)
{
    for (; *pattern; pattern++) {
        if (*pattern != '#') {
            if (*name++ != *pattern) return false;
            continue;
        }
        if (*name < '0' || *name > '9') return false;
        char *end;
        long v = strtol(name, &end, 10);
        *n++ = v > 100000 ? 100000 : v;
        name = end;
    }
    return !*name;
}

static void address(uint8_t ip[4], const char *v)   // stays 0.0.0.0 if it is none
{
    unsigned b[4];
    int n = 0;
    if (sscanf(v, "%3u.%3u.%3u.%3u%n", &b[0], &b[1], &b[2], &b[3], &n) != 4 || v[n]) return;
    if (b[0] < 256 && b[1] < 256 && b[2] < 256 && b[3] < 256) for (int i = 0; i < 4; i++) ip[i] = b[i];
}

static int mode_of(const char *v) { return !strcmp(v, "untagged") ? UNTAGGED : !strcmp(v, "tagged") ? TAGGED : NONE; }

// One "name=value" line of `text` into name and value; the rest of the text, or NULL at its end.
static const char *next(const char *text, char *name, size_t ncap, char *value, size_t vcap)
{
    while (*text) {
        size_t len = strcspn(text, "\n"), eq = 0;
        const char *line = text;
        text += len + (text[len] == '\n');
        while (eq < len && line[eq] != '=') eq++;
        if (eq == len || eq >= ncap) continue;
        size_t n = len - eq - 1;
        if (n && line[len - 1] == '\r') n--;
        if (n >= vcap) n = vcap - 1;   // only names are that long, and they are not used here
        memcpy(name, line, eq);
        name[eq] = 0;
        memcpy(value, line + eq + 1, n);
        value[n] = 0;
        return text;
    }
    return NULL;
}

const char *config_parse(config_t *c, const char *text, int uplink)
{
    static slot_t slot[SLOTS + 1];
    static uint8_t said[SLOTS + 1][SW_PORTS];   // mode + 1 where a port has a mode of its own
    static struct { bool mirror, storm, rate; int pvid; } raw[SW_PORTS];
    char name[64], v[RADIUS_SECRET + 8];
    int n[2];
    memset(c, 0, sizeof *c);
    memset(slot, 0, sizeof slot);
    memset(said, 0, sizeof said);
    memset(raw, 0, sizeof raw);
    for (int i = 0; i <= SLOTS; i++) slot[i].on = true;
    for (int p = 0; p < SW_PORTS; p++) c->port[p] = (port_cfg_t){.enabled = true, .mirror = -1, .tree = true};
    c->priority = 0x8000;
    bool fixed[SW_PORTS] = {0};
    int speed[SW_PORTS] = {0}, source[SW_PORTS] = {0};
    bool login[SW_PORTS] = {0};
    typeof(c->server[0]) server[8] = {0};   // as numbered in the text
    int guest = 0;

    for (const char *t = text; (t = next(t, name, sizeof name, v, sizeof v));) {
        if (strncmp(name, "switch.", 7)) continue;
        if (match(name, "switch.vlan.#.id", n) || match(name, "switch.vlan.#.mode", n) || match(name, "switch.vlan.#.status", n) ||
            match(name, "switch.vlan.#.port.#.mode", n)) {
            if (n[0] < 1 || n[0] > SLOTS) return "more networks than this switch takes";
            slot_t *s = &slot[n[0]];
            const char *last = strrchr(name, '.') + 1;
            if (!strcmp(last, "id")) {
                if ((s->id = whole(v, 1, 4094)) < 0) return "a VLAN id is not a number from 1 to 4094";
            } else if (!strcmp(last, "status")) {
                s->on = !strcmp(v, "enabled");
            } else if (match(name, "switch.vlan.#.mode", n)) {
                s->mode = mode_of(v);
            } else if (match(name, "switch.vlan.#.port.#.mode", n) && n[1] >= 1 && n[1] <= SW_PORTS) {
                said[n[0]][n[1] - 1] = mode_of(v) + 1;
            }
            continue;
        }
        if (!strcmp(name, "switch.stp.status")) c->stp = !strcmp(v, "enabled");
        if (!strcmp(name, "switch.stp.priority")) {
            long x = whole(v, 0, 61440);
            if (x >= 0 && x % 4096 == 0) c->priority = x;
        }
        if (!strcmp(name, "switch.dot1x.status")) c->dot1x = !strcmp(v, "enabled");
        if (!strcmp(name, "switch.dot1x.dynvlan")) c->assigned = !strcmp(v, "enabled");
        if (!strcmp(name, "switch.dot1x.guest_vlan")) guest = whole(v, 1, 4094);
        if (match(name, "switch.radius.auth.#.ip", n) && n[0] < 8) address(server[n[0]].ip, v);
        if (match(name, "switch.radius.auth.#.port", n) && n[0] < 8) server[n[0]].port = *v ? (n[1] = whole(v, 1, 65535)) < 0 ? 0 : n[1] : 1812;
        if (match(name, "switch.radius.auth.#.secret", n) && n[0] < 8 && strlen(v) <= RADIUS_SECRET) strcpy(server[n[0]].secret, v);
        if (strncmp(name, "switch.port.", 12)) continue;
        char *rest;
        long p = strtol(name + 12, &rest, 10) - 1;
        if (p < 0 || p >= SW_PORTS || *rest++ != '.') continue;
        port_cfg_t *q = &c->port[p];
        long x;
        if (!strcmp(rest, "status")) q->enabled = strcmp(v, "disabled") != 0;
        else if (!strcmp(rest, "isolation")) q->isolated = !strcmp(v, "enabled");
        else if (!strcmp(rest, "pvid")) raw[p].pvid = (x = whole(v, 1, 4094)) < 0 ? 0 : x;
        else if (!strcmp(rest, "stp.port_mode")) q->tree = strcmp(v, "disabled") != 0;
        else if (!strcmp(rest, "stp.edge")) q->edge = !strcmp(v, "enabled") ? EDGE_YES : !strcmp(v, "disabled") ? EDGE_NO : EDGE_AUTO;
        else if (!strcmp(rest, "stp.bpdu_guard")) q->guard = !strcmp(v, "enabled");
        else if (!strcmp(rest, "dot1x.mode")) {
            login[p] = !strcmp(v, "auto") || !strcmp(v, "multi_host");
            q->access = !strcmp(v, "mac_based") ? ACCESS_BY_MAC : !*v || !strcmp(v, "force_authorized") ? ACCESS_OPEN : ACCESS_SHUT;   // a mode not known: nobody
        } else if (!strcmp(rest, "dot1x.idle_timeout")) q->idle = (x = whole(v, 1, 65535)) < 0 ? 0 : x < 60 ? 60 : x;
        else if (!strcmp(rest, "autoneg")) fixed[p] = !strcmp(v, "disabled");
        else if (!strcmp(rest, "speed")) speed[p] = whole(v, 1, 1000000);
        else if (!strcmp(rest, "duplex")) q->half = !strcmp(v, "disabled");
        else if (!strcmp(rest, "egress_rate_limit_kbps")) q->egress = (x = whole(v, 1, 100000000)) < 0 ? 0 : x;
        else if (!strcmp(rest, "opmode")) raw[p].mirror = !strcmp(v, "mirror");
        else if (!strcmp(rest, "mirror_port")) source[p] = whole(v, 1, SW_PORTS);
        else if (!strcmp(rest, "stormctrl.status")) raw[p].storm = !strcmp(v, "enabled");
        else if (!strcmp(rest, "stormctrl.type")) raw[p].rate = !strcmp(v, "rate");
        else if (!strncmp(rest, "stormctrl.", 10)) {
            int kind = !strcmp(rest + 10, "bcast") ? STORM_BROADCAST : !strcmp(rest + 10, "mcast") ? STORM_MULTICAST : !strcmp(rest + 10, "ucast") ? STORM_UNICAST : -1;
            if (kind >= 0) q->storm[kind] = (x = whole(v, 1, 100000000)) < 0 ? 0 : x;
        }
    }

    int mirrors = 0;
    uint8_t monitors = 0;
    for (int p = 0; p < SW_PORTS; p++) {
        port_cfg_t *q = &c->port[p];
        if (fixed[p] && speed[p] != 10 && speed[p] != 100 && speed[p] != 1000) return "a port is set to a speed it does not have";
        q->speed = fixed[p] ? speed[p] : 0;
        q->half = q->half && q->speed && q->speed < 1000;
        if (raw[p].storm && !raw[p].rate) return "storm control in percent: this switch counts frames a second";
        if (!raw[p].storm) memset(q->storm, 0, sizeof q->storm);
        if (!raw[p].mirror) continue;
        if (source[p] < 1 || source[p] == p + 1) return "a mirror names no other port";
        if (mirrors++) return "more than one mirror";
        q->mirror = source[p] - 1;
        monitors |= 1 << p;
    }
    for (int i = 1; i <= SLOTS; i++) {
        if (!slot[i].id || !slot[i].on) continue;
        if (c->vlans == CFG_VLANS) return "more networks than this switch takes";
        int at = c->vlans++;
        c->vlan[at].id = slot[i].id;
        for (int p = 0; p < SW_PORTS; p++) {
            int mode = said[i][p] ? said[i][p] - 1 : slot[i].mode;
            if (mode == UNTAGGED && c->port[p].native && !raw[p].pvid) return "two networks without a tag on one port";
            if (mode == UNTAGGED) c->port[p].native = slot[i].id;
            if (mode == TAGGED) c->vlan[at].members |= 1 << p;
        }
    }
    if (c->vlans) {
        for (int p = 0; p < SW_PORTS; p++) {
            if (raw[p].pvid) c->port[p].native = raw[p].pvid;
            if (monitors >> p & 1) c->port[p].native = 0;
            bool found = !c->port[p].native;
            for (int i = 0; i < c->vlans; i++) {
                if (c->vlan[i].id != c->port[p].native) continue;
                c->vlan[i].members |= 1 << p;
                c->vlan[i].untagged |= 1 << p;
                found = true;
            }
            if (!found) return "a port's own network is not among the networks";
        }
        for (int i = 0; i < c->vlans; i++) c->vlan[i].members &= ~monitors;   // it shows the copy and nothing else
    }
    for (int p = 0; p < SW_PORTS; p++) {
        port_cfg_t *q = &c->port[p];
        if (!c->dot1x || p == uplink - 1 || q->mirror >= 0) q->access = ACCESS_OPEN;
        else if (login[p]) return "802.1X with a login: this switch knows devices by their address only (MAC Address)";
        if (q->access != ACCESS_BY_MAC) q->idle = 0;
    }
    for (int i = 0; i < c->vlans; i++) if (c->dot1x && c->vlan[i].id == guest) c->fallback = guest;
    for (int i = 0; i < 8 && c->dot1x; i++) {
        static const uint8_t none[4];
        if (c->servers < CFG_SERVERS && memcmp(server[i].ip, none, 4) && server[i].port && *server[i].secret) c->server[c->servers++] = server[i];
    }
    uint8_t up = 0, bit = 1 << (uplink - 1);
    for (int i = 0; i < c->vlans; i++) up |= c->vlan[i].members;
    if (!c->port[uplink - 1].enabled) return "it would switch the uplink port off";
    if (monitors & bit) return "it would make the uplink port a mirror";
    if (c->vlans && !(up & bit)) return "it would leave the uplink port without a network";
    return NULL;
}
