#include "radius.h"

#include <stdio.h>
#include <string.h>

#include "mbedtls/md.h"
#include "mbedtls/md5.h"

enum {
    ACCESS_REQUEST = 1, ACCESS_ACCEPT, ACCESS_REJECT,
    USER_NAME = 1, USER_PASSWORD, NAS_IP = 4, NAS_PORT, SERVICE_TYPE, SESSION_TIMEOUT = 27, CALLED = 30, CALLING, NAS_NAME, NAS_PORT_TYPE = 61, TUNNEL_TYPE = 64,
    TUNNEL_MEDIUM, MESSAGE_AUTH = 80, TUNNEL_GROUP, NAS_PORT_ID = 87,
    HEADER = 20,
};

static void md5(uint8_t out[16], const void *const *part, const size_t *len, int n)
{
    mbedtls_md5_context c;
    mbedtls_md5_init(&c);
    mbedtls_md5_starts(&c);
    for (int i = 0; i < n; i++) mbedtls_md5_update(&c, part[i], len[i]);
    mbedtls_md5_finish(&c, out);
    mbedtls_md5_free(&c);
}

static void mark(uint8_t out[16], const uint8_t *b, size_t len, const char *secret)
{
    mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_MD5), (const uint8_t *)secret, strlen(secret), b, len, out);
}

static bool same(const uint8_t *a, const uint8_t *b)   // takes as long whatever differs
{
    uint8_t d = 0;
    for (int i = 0; i < 16; i++) d |= a[i] ^ b[i];
    return !d;
}

static uint8_t *add(uint8_t *at, uint8_t type, const void *v, size_t n)
{
    *at++ = type;
    *at++ = n + 2;
    memcpy(at, v, n);
    return at + n;
}

static uint8_t *number(uint8_t *at, uint8_t type, uint8_t n) { return add(at, type, (uint8_t[]){0, 0, 0, n}, 4); }

static void dashed(char out[18], const uint8_t *m) { snprintf(out, 18, "%02X-%02X-%02X-%02X-%02X-%02X", m[0], m[1], m[2], m[3], m[4], m[5]); }

size_t radius_ask(uint8_t *b, uint8_t auth[16], uint8_t id, const uint8_t fresh[16], const radius_ask_t *q)
{
    char user[18], text[18];
    uint8_t hidden[16] = {0}, pad[16];
    size_t name = strlen(q->name);
    memcpy(auth, fresh, 16);
    b[0] = ACCESS_REQUEST, b[1] = id;
    memcpy(b + 4, auth, 16);
    // First, where a forged answer cannot use what follows it (Blast-RADIUS, CVE-2024-3596).
    uint8_t *at = add(b + HEADER, MESSAGE_AUTH, (uint8_t[16]){0}, 16);
    // User name and password are both the address in twelve upper-case digits, as UniFi's RADIUS server keeps them.
    snprintf(user, sizeof user, "%02X%02X%02X%02X%02X%02X", q->host[0], q->host[1], q->host[2], q->host[3], q->host[4], q->host[5]);
    at = add(at, USER_NAME, user, 12);
    memcpy(hidden, user, 12);
    md5(pad, (const void *[]){q->secret, auth}, (size_t[]){strlen(q->secret), 16}, 2);
    for (int i = 0; i < 16; i++) hidden[i] ^= pad[i];
    at = add(at, USER_PASSWORD, hidden, 16);
    at = add(at, NAS_IP, q->ip, 4);
    if (name) at = add(at, NAS_NAME, q->name, name > 63 ? 63 : name);
    at = number(at, NAS_PORT, q->port);
    at = number(at, NAS_PORT_TYPE, 15);   // Ethernet
    at = add(at, NAS_PORT_ID, text, snprintf(text, sizeof text, "Port %d", q->port));
    dashed(text, q->host);
    at = add(at, CALLING, text, 17);
    dashed(text, q->own);
    at = add(at, CALLED, text, 17);
    at = number(at, SERVICE_TYPE, 10);    // Call-Check, which says MAC authentication
    size_t len = at - b;
    b[2] = len >> 8, b[3] = len;
    mark(pad, b, len, q->secret);
    memcpy(b + HEADER + 2, pad, 16);
    return len;
}

bool radius_answer(radius_answer_t *a, uint8_t *b, size_t got, uint8_t id, const uint8_t auth[16], const char *secret)
{
    if (got < HEADER || got > RADIUS_MAX) return false;
    size_t len = b[2] << 8 | b[3];
    if (len < HEADER || len > got || b[1] != id || (b[0] != ACCESS_ACCEPT && b[0] != ACCESS_REJECT)) return false;
    uint8_t want[16], given[16], *marked = NULL;
    md5(want, (const void *[]){b, auth, b + HEADER, secret}, (size_t[]){4, 16, len - HEADER, strlen(secret)}, 4);
    if (!same(want, b + 4)) return false;
    *a = (radius_answer_t){.accept = b[0] == ACCESS_ACCEPT};
    struct { int kind, medium, vlan; } tunnel[32] = {0};   // by tag
    for (size_t at = HEADER; at < len;) {
        if (len - at < 2 || b[at + 1] < 2 || b[at + 1] > len - at) return false;
        uint8_t type = b[at], *v = b + at + 2;
        int n = b[at + 1] - 2;
        at += n + 2;
        if (type == MESSAGE_AUTH) {
            if (marked || n != 16) return false;
            marked = v;
        } else if (type == SESSION_TIMEOUT && n == 4) {
            a->session = (uint32_t)v[0] << 24 | v[1] << 16 | v[2] << 8 | v[3];
        } else if ((type == TUNNEL_TYPE || type == TUNNEL_MEDIUM) && n == 4 && v[0] < 32) {
            *(type == TUNNEL_TYPE ? &tunnel[v[0]].kind : &tunnel[v[0]].medium) = v[1] << 16 | v[2] << 8 | v[3];
        } else if (type == TUNNEL_GROUP) {
            int tag = 0, id = 0;
            if (n && *v < 32) tag = *v++, n--;
            for (int i = 0; i < n && id >= 0; i++) id = v[i] < '0' || v[i] > '9' || id > 4094 ? -1 : id * 10 + v[i] - '0';
            tunnel[tag].vlan = id < 1 || id > 4094 ? -1 : id;
        }
    }
    // Without this second mark an answer counts for nothing: the first one can be forged on the way (Blast-RADIUS).
    if (!marked) return false;
    memcpy(given, marked, 16);
    memset(marked, 0, 16);
    memcpy(b + 4, auth, 16);
    mark(want, b, len, secret);
    if (!same(want, given)) return false;
    for (int i = 0; i < 32; i++) {
        bool vlan = tunnel[i].kind == 13 && tunnel[i].medium == 6 && tunnel[i].vlan > 0;
        if (vlan && (!a->vlan || a->vlan == tunnel[i].vlan)) a->vlan = tunnel[i].vlan;
        else if (tunnel[i].vlan || tunnel[i].kind == 13) a->vlan = -1;
    }
    return true;
}
