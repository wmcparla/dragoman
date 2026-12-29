#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "agent.h"
#include "mbedtls/sha256.h"

#define MODEL "US8"                    // UniFi Switch 8: eight gigabit ports. No PoE is claimed, so none is offered.
#define MODEL_DISPLAY "UniFi Switch 8"
#define VERSION "7.4.1.16850"
#define GE_CAPS 1048623                // 10, 100 and 1000 Mbit/s, autonegotiation

static void mac_text(char out[18], const uint8_t m[6])
{
    snprintf(out, 18, "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
}

// Real switches count on: the time an address was first seen here is kept for as long as it stays on its port.
void memory_update(memory_t *m, const sw_state_t *sw, int64_t uptime)
{
    static memory_t next;
    next = *m;
    for (int i = 0; i < SW_PORTS; i++) {
        if (m->seen && m->was_up[i] && !sw->port[i].up) next.link_downs[i]++;
        next.was_up[i] = sw->port[i].up;
    }
    next.seen = true;
    next.n = sw->macs;
    for (int i = 0; i < sw->macs; i++) {
        next.learned[i].id = sw->mac[i];
        next.learned[i].since = uptime;
        for (int k = 0; k < m->n; k++) {
            const sw_mac_t *o = &m->learned[k].id, *w = &sw->mac[i];
            if (o->port == w->port && o->vlan == w->vlan && !memcmp(o->mac, w->mac, 6)) next.learned[i].since = m->learned[k].since;
        }
    }
    *m = next;
}

// As a UniFi switch scores a port: 100, less 10 (reason bit 1) for drops, less 15 (bit 2) for errors.
static int score(const sw_port_t *p, int *reason)
{
    int dropped = p->rx_dropped || p->tx_dropped, errors = p->rx_errors != 0;
    *reason = dropped | errors << 1;
    return 100 - 10 * dropped - 15 * errors;
}

static void port_row(json_t *j, int n, const agent_t *a, const device_t *d, const sw_state_t *sw, const memory_t *m, const tree_t *t, uint8_t open)
{
    const sw_port_t *p = &sw->port[n];
    int reason, points = score(p, &reason), macs = 0;
    js_open(j, NULL, '{');
    js_int(j, "port_idx", n + 1);
    js_str(j, "media", "GE");
    js_int(j, "speed_caps", GE_CAPS);
    js_bool(j, "is_uplink", n + 1 == d->uplink);
    js_bool(j, "enable", p->enabled);
    js_bool(j, "up", p->up);
    js_int(j, "speed", p->speed);
    js_bool(j, "full_duplex", p->full_duplex);
    js_bool(j, "autoneg", true);
    js_int(j, "rx_bytes", p->rx_bytes);
    js_int(j, "tx_bytes", p->tx_bytes);
    js_int(j, "rx_packets", (int64_t)p->rx_unicast + p->rx_multicast + p->rx_broadcast);
    js_int(j, "tx_packets", (int64_t)p->tx_unicast + p->tx_multicast + p->tx_broadcast);
    js_int(j, "rx_multicast", p->rx_multicast);
    js_int(j, "tx_multicast", p->tx_multicast);
    js_int(j, "rx_broadcast", p->rx_broadcast);
    js_int(j, "tx_broadcast", p->tx_broadcast);
    js_int(j, "rx_errors", p->rx_errors);
    js_int(j, "tx_errors", 0);
    js_int(j, "rx_dropped", p->rx_dropped);
    js_int(j, "tx_dropped", p->tx_dropped);
    static const char *const states[] = {"discarding", "learning", "forwarding"}, *const roles[] = {"disabled", "root", "designated", "alternate", "backup"};
    js_str(j, "stp_state", !p->up ? "disabled" : t->on ? states[t->state[n]] : "forwarding");
    if (t->on) {
        js_str(j, "stp_role", roles[t->role[n]]);
        js_int(j, "stp_pathcost", p->up ? t->cost[n] : 0);
        js_bool(j, "stp_edge_port", t->edge[n]);
        if (t->shut[n]) {
            js_bool(j, "error_disabled", true);
            js_int(j, "error_disabled_reason", t->shut[n]);
        }
    }
    js_bool(j, "port_poe", false);
    js_int(j, "poe_caps", 0);
    const config_t *c = &a->c.want;    // all zero without --apply or a config
    uint8_t access = c->port[n].access;
    js_str(j, "dot1x_mode", !c->dot1x ? "unknown" : access == ACCESS_OPEN ? "force_auth" : access == ACCESS_BY_MAC ? "mac_based" : "force_unauth");
    js_str(j, "dot1x_status", !c->dot1x ? "disabled" : open >> n & 1 ? "authorized" : "unauthorized");
    js_int(j, "anomalies", 0);
    js_bool(j, "jumbo", false);
    js_int(j, "link_down_count", m->link_downs[n]);
    js_int(j, "satisfaction", points);
    js_int(j, "satisfaction_reason", reason);
    js_open(j, "mac_table", '[');
    for (int i = 0; i < m->n; i++) {
        const sw_mac_t *e = &m->learned[i].id;
        if (e->port != n) continue;
        if (js_room(j) < 1024 + 1100 * (size_t)(SW_PORTS - n)) break;   // leave the ports after this one, and the rest, their place
        char mac[18];
        mac_text(mac, e->mac);
        js_open(j, NULL, '{');
        js_str(j, "mac", mac);
        js_int(j, "vlan", e->vlan ? e->vlan : 1);
        js_bool(j, "static", false);
        js_int(j, "age", 0);
        js_int(j, "uptime", d->uptime - m->learned[i].since);
        js_close(j, '}');
        macs++;
    }
    js_close(j, ']');
    js_int(j, "mac_table_count", macs);
    js_close(j, '}');
}

static void uptime_text(char out[32], int64_t s)
{
    int n = 0;
    if (s >= 86400) n += snprintf(out + n, 32 - n, "%" PRId64 "d", s / 86400);
    if (s >= 3600) n += snprintf(out + n, 32 - n, "%dh", (int)(s / 3600 % 24));
    if (s >= 60) n += snprintf(out + n, 32 - n, "%dm", (int)(s / 60 % 60));
    snprintf(out + n, 32 - n, "%ds", (int)(s % 60));
}

// The fields every captured UniFi switch sends whatever its model (agent/identity.py). The ids are made from the MAC.
static void common(json_t *j, const char *mac, const device_t *d)
{
    char in[64], id[37], next[18], s[32];
    uint8_t h[32], m[6];
    int n = snprintf(in, sizeof in, "dragoman anon_id %s", mac);
    mbedtls_sha256((uint8_t *)in, n, h, 0);
    h[6] = (h[6] & 0x0F) | 0x40;
    h[8] = (h[8] & 0x3F) | 0x80;
    snprintf(id, sizeof id, "%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x", h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7],
             h[8], h[9], h[10], h[11], h[12], h[13], h[14], h[15]);
    js_str(j, "anon_id", id);
    snprintf(in, sizeof in, "%.4s%s", id + 19, id + 24);
    js_str(j, "hash_id", in);
    js_open(j, "boot", '{');
    js_str(j, "id", d->boot_id);
    js_close(j, '}');
    js_int(j, "bootid", 0);
    js_str(j, "guest_token", d->guest_token);
    js_int(j, "guest_kicks", 0);
    js_int(j, "ble_caps", 0);
    js_bool(j, "ever_crash", false);
    js_bool(j, "tm_ready", true);
    js_bool(j, "selfrun_beacon", true);
    static const char *const none[] = {"ssh_session_table", "dhcp_server_table", "last_error_conns"};
    for (int i = 0; i < 3; i++) {
        js_open(j, none[i], '[');
        js_close(j, ']');
    }
    memcpy(m, d->mac, 6);
    for (int i = 5; i >= 0 && !++m[i]; i--) {}
    mac_text(next, m);
    js_str(j, "service_mac", next);
    js_int(j, "total_mac_in_used", 6);
    js_str(j, "connect_request_ip", d->ip);
    n = snprintf(in, sizeof in, "dragoman port %s", mac);
    mbedtls_sha256((uint8_t *)in, n, h, 0);
    snprintf(s, sizeof s, "%d", 32768 + (h[0] << 8 | h[1]) % 28232);
    js_str(j, "connect_request_port", s);
    uptime_text(s, d->uptime);
    js_str(j, "uptime_str", s);
    if (d->now) {
        time_t t = d->now;
        struct tm tm;
        gmtime_r(&t, &tm);
        strftime(s, sizeof s, "%Y-%m-%dT%H:%M:%S", &tm);
        js_str(j, "timestamp", s);
        js_int(j, "time", d->now);
        js_int(j, "time_ms", 0);
    }
}

bool payload(json_t *j, const agent_t *a, const device_t *d, const sw_state_t *sw, const memory_t *m, const tree_t *t, uint8_t open)
{
    char mac[18], serial[13], s[32];
    const agent_state_t *st = &a->s;
    int sum = 0, up = 0, reason;
    mac_text(mac, d->mac);
    snprintf(serial, sizeof serial, "%02X%02X%02X%02X%02X%02X", d->mac[0], d->mac[1], d->mac[2], d->mac[3], d->mac[4], d->mac[5]);
    for (int i = 0; i < SW_PORTS; i++)
        if (sw->port[i].up) sum += score(&sw->port[i], &reason), up++;
    js_open(j, NULL, '{');
    js_str(j, "mac", mac);
    js_str(j, "serial", serial);
    js_str(j, "model", MODEL);
    js_str(j, "model_display", MODEL_DISPLAY);
    js_str(j, "version", a->version[0] ? a->version : VERSION);
    js_str(j, "hostname", d->hostname);
    js_str(j, "ip", d->ip);
    js_str(j, "netmask", d->netmask);
    if (d->gateway[0]) js_str(j, "gateway_ip", d->gateway);
    js_str(j, "inform_url", st->url);
    js_bool(j, "default", !st->adopted);
    js_int(j, "state", st->adopted ? 2 : 1);
    js_bool(j, "discovery_response", false);
    js_str(j, "cfgversion", st->cfgversion);
    js_str(j, "cfgversion_effective", st->cfgversion);
    js_str(j, "cfgversion_saved", st->cfgversion);
    if (a->owed[0] && a->error) js_str(j, "commit_errors", a->error);
    // agent/identity.py's for this model
    js_str(j, "architecture", "armv7l");
    js_int(j, "board_rev", 8);
    js_str(j, "bootrom_version", "usw-v1.1.6.122-gd2310f3e");
    js_str(j, "kernel_version", "3.6.5");
    js_int(j, "manufacturer_id", 4);
    js_int(j, "reboot_duration", 90);
    js_int(j, "upgrade_duration", 230);
    common(j, mac, d);
    js_int(j, "satisfaction", up ? (sum + up / 2) / up : 100);
    js_int(j, "satisfaction_reason", 0);
    js_int(j, "uptime", d->uptime);
    js_int(j, "inform_min_interval", 15);
    js_str(j, "uplink", "eth0");
    js_bool(j, "isolated", false);
    js_bool(j, "internet", true);
    js_bool(j, "has_fan", false);
    js_bool(j, "has_temperature", false);
    js_bool(j, "has_speaker", false);
    js_bool(j, "has_eth1", false);
    js_bool(j, "overheating", false);
    js_bool(j, "locating", a->locating);
    js_bool(j, "dualboot", true);
    js_int(j, "total_max_power", 0);
    if (t->on) {
        char root[18];
        mac_text(root, t->root + 2);
        js_int(j, "stp_priority", a->c.want.priority);
        js_str(j, "root_switch", root);
    }
    js_int(j, "hw_caps", 0);
    js_int(j, "fw_caps", 2);
    js_int(j, "fw2_caps", 0);
    js_int(j, "fw3_caps", 0);
    // What the controller offers for this switch, with --apply: 802.1X (2), isolation (4), storm control in frames a second (8), egress limits (32) and spanning tree
    // (64), with BPDU guard (1) and edge ports (2); networks as access (2) and tagged (4); one mirror. Without it, nothing. Port off and forced speeds are offered for every switch.
    const struct { const char *name; int with; } caps[] = {
        {"feature_caps", 2 | 4 | 8 | 32 | 64}, {"vlan_caps", 2 | 4}, {"max_mirror_sessions", 1}, {"feature_caps2", 0}, {"stp_caps", 1 | 2}, {"storm_control_caps", 0},
        {"igmp_snoop_caps", 0}, {"etherlight_caps", 0}, {"max_class_maps", 0}, {"max_l3_intf", 0}, {"max_qos_profiles", 0}, {"max_reserved_routes", 0},
        {"max_static_routes", 0}};
    js_open(j, "switch_caps", '{');
    for (unsigned i = 0; i < sizeof caps / sizeof *caps; i++) js_int(j, caps[i].name, a->apply ? caps[i].with : 0);
    js_close(j, '}');
    js_open(j, "sys_stats", '{');
    js_int(j, "mem_total", d->mem_total);
    js_int(j, "mem_used", d->mem_used);
    js_int(j, "mem_buffer", 0);
    js_close(j, '}');
    js_open(j, "system-stats", '{');
    snprintf(s, sizeof s, "%.1f", d->mem_total ? 100.0 * d->mem_used / d->mem_total : 0);
    js_str(j, "mem", s);
    snprintf(s, sizeof s, "%" PRId64, d->uptime);
    js_str(j, "uptime", s);
    js_close(j, '}');
    js_open(j, "if_table", '[');
    js_open(j, NULL, '{');
    js_str(j, "name", "eth0");
    js_str(j, "mac", mac);
    js_str(j, "ip", d->ip);
    js_str(j, "netmask", d->netmask);
    js_bool(j, "up", true);
    js_bool(j, "full_duplex", true);
    js_int(j, "num_port", SW_PORTS);
    js_int(j, "speed", sw->port[d->uplink - 1].speed);
    int up_port = t->on && sw->port[d->uplink - 1].up ? t->its_port[d->uplink - 1] : 0;
    if (up_port) js_int(j, "uplink_remote_port", up_port);
    js_close(j, '}');
    js_close(j, ']');
    // Without this the controller goes by where it sees the board's own address, which is behind its access point. LLDP is not heard here; spanning tree says the same.
    js_open(j, "lldp_table", '[');
    if (up_port) {
        char at[18];
        mac_text(at, t->beyond[d->uplink - 1]);
        js_open(j, NULL, '{');
        js_str(j, "chassis_id", at);
        js_bool(j, "is_wired", true);
        js_int(j, "local_port_idx", d->uplink);
        snprintf(s, sizeof s, "Port %d", d->uplink);
        js_str(j, "local_port_name", s);
        snprintf(s, sizeof s, "Port %d", up_port);
        js_str(j, "port_id", s);
        js_str(j, "port_descr", s);
        js_close(j, '}');
    }
    js_close(j, ']');
    js_open(j, "port_table", '[');
    for (int n = 0; n < SW_PORTS; n++) port_row(j, n, a, d, sw, m, t, open);
    js_close(j, ']');
    js_close(j, '}');
    return !j->full;
}
