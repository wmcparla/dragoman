#include "agent.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
#include "door.h"
#include "esp_log.h"
#include "packet.h"

static const char *TAG = "agent";
enum { WAIT = 10, WAIT_MAX = 300 };

void agent_reset(agent_t *a)
{
    memset(&a->s, 0, sizeof a->s);
    a->s.layout = STATE_LAYOUT;
    strcpy(a->s.key, DEFAULT_KEY);
    strcpy(a->s.cfgversion, "?");
    snprintf(a->s.url, sizeof a->s.url, "%s", a->home_url);
    memset(&a->c, 0, sizeof a->c);
    a->c.layout = STORE_LAYOUT;
    a->c.applying = a->apply;
    a->owed[0] = 0;
    a->ready = false;
    a->error = NULL;
    a->locating = false;
    a->dirty = a->store_dirty = true;
}

void agent_start(agent_t *a)
{
    if (a->c.layout != STORE_LAYOUT || a->c.applying != a->apply) {
        // Told to apply, or not to any more: with another version reported the controller sends its config again, now with what is claimed.
        uint16_t table[2 * CFG_VLANS + 1] = {0};
        if (a->c.layout == STORE_LAYOUT) memcpy(table, a->c.table, sizeof table);
        else a->unknown = true;
        memset(&a->c, 0, sizeof a->c);
        memcpy(a->c.table, table, sizeof table);
        a->c.layout = STORE_LAYOUT;
        a->c.applying = a->apply;
        strcpy(a->s.cfgversion, "?");
        a->dirty = a->store_dirty = true;
    }
}

static void table_add(agent_store_t *c, uint16_t id)
{
    int i = 0;
    while (c->table[i] && c->table[i] != id) i++;
    if (i < 2 * CFG_VLANS) c->table[i] = id;
}

bool agent_apply(agent_t *a)
{
    agent_store_t *c = &a->c;
    if (!a->apply || !c->have) return true;
    // Every setting is read again once a minute; in between the chip is only asked whether it has started anew, as after a power cut.
    if (!a->ready && a->checks++ % 12 && sw_kept()) return true;
    int n = door_apply(&c->want, c->table);
    if (n < 0) {
        ESP_LOGW(TAG, "the switch did not take the config; trying again");
        if (a->ready) a->error = "the switch did not take it";
        return false;
    }
    if (n) ESP_LOGI(TAG, "%d settings written%s", n, a->ready ? "" : ": the switch had lost them");
    if (a->ready) {
        ESP_LOGI(TAG, "config %s is on the switch", a->owed);
        memset(c->table, 0, sizeof c->table);   // the VLANs of the config before are gone from the chip
        for (int i = 0; i < c->want.vlans; i++) table_add(c, c->want.vlan[i].id);
        strcpy(a->s.cfgversion, a->owed);
        a->owed[0] = 0;
        a->ready = false;
        a->error = NULL;
        a->dirty = a->store_dirty = true;
    }
    return true;
}

static void take_config(agent_t *a, const char *system, const char *version)
{
    static config_t next;
    const char *no = config_parse(&next, system, a->uplink);
    snprintf(a->owed, sizeof a->owed, "%s", version);
    a->ready = !no;
    if (no) {
        if (a->error != no) ESP_LOGW(TAG, "config %s refused: %s", version, no);
        a->error = no;                 // the switch stays on the one before
        return;
    }
    a->error = "not on the switch yet";
    a->c.want = next;
    a->c.have = true;
    for (int i = 0; i < next.vlans; i++) table_add(&a->c, next.vlan[i].id);
    a->store_dirty = true;
}

static bool ended(const char *s, size_t cap) { return memchr(s, 0, cap) != NULL; }

bool agent_state_ok(const agent_state_t *s)
{
    return s->layout == STATE_LAYOUT && ended(s->key, sizeof s->key) && key_ok(s->key) && ended(s->cfgversion, sizeof s->cfgversion) &&
           ended(s->url, sizeof s->url);
}

// The value of `name` in a text of name=value lines, as mgmt_cfg is. False: not there, or too long for `out`.
static bool kv(const char *text, const char *name, char *out, size_t cap)
{
    size_t n = strlen(name);
    for (const char *p = text; p && *p; p = strchr(p, '\n'), p += p != NULL) {
        if (strncmp(p, name, n) || p[n] != '=') continue;
        const char *v = p + n + 1;
        size_t len = strcspn(v, "\r\n");
        if (len >= cap) return false;
        memcpy(out, v, len);
        out[len] = 0;
        return true;
    }
    return false;
}

// http, an IPv4 address, a port if any, a path: what a controller hands over. A name would have to be looked up, and is refused.
static bool url_ok(const char *u)
{
    unsigned a, b, c, d, port = 80;
    int n = 0;
    if (strncmp(u, "http://", 7)) return false;
    for (const char *p = u; *p; p++)
        if (*p <= ' ' || *p > '~' || *p == '@' || *p == '?' || *p == '#' || *p == '"') return false;
    u += 7;
    if (!isdigit((unsigned char)*u) || sscanf(u, "%3u.%3u.%3u.%3u%n", &a, &b, &c, &d, &n) != 4 || a > 255 || b > 255 || c > 255 || d > 255) return false;
    u += n;
    if (*u == ':') {
        if (!isdigit((unsigned char)u[1]) || sscanf(u, ":%5u%n", &port, &n) != 1) return false;
        u += n;
    }
    return port > 0 && port < 65536 && (*u == '/' || !*u);
}

static int64_t number(const cJSON *v)  // the controller sends its clock as a string
{
    if (cJSON_IsString(v)) return strtoll(v->valuestring, NULL, 10);
    return cJSON_IsNumber(v) ? (int64_t)v->valuedouble : 0;
}

static const char *text(const cJSON *o, const char *name)
{
    const cJSON *v = cJSON_GetObjectItemCaseSensitive(o, name);
    return cJSON_IsString(v) ? v->valuestring : NULL;
}

static int setparam(agent_t *a, const cJSON *r)
{
    const char *mgmt = text(r, "mgmt_cfg"), *system = text(r, "system_cfg"), *top = text(r, "cfgversion");
    char key[33], url[URL_MAX], version[sizeof a->s.cfgversion] = "";
    if (!mgmt) mgmt = "";
    if (kv(mgmt, "authkey", key, sizeof key) && strcmp(key, a->s.key)) {
        if (!key_ok(key)) {
            ESP_LOGW(TAG, "authkey ignored: not 32 hex digits");
        } else if (a->s.adopted) {
            ESP_LOGW(TAG, "another authkey ignored: this device is adopted");   // taking it is the stuck-adopt bug
        } else if (a->apply) {
            // The key it answers to is public: whoever stood in for the controller could adopt the switch and change it at once.
            ESP_LOGW(TAG, "ADOPTION REFUSED while it applies configs: write the settings without --apply, adopt it, then turn it on");
        } else {
            strcpy(a->s.key, key);
            strcpy(a->s.cfgversion, "?");
            a->s.adopted = true;
            a->s.last_answer = 0;
            ESP_LOGI(TAG, "adopted: new key received");
        }
    }
    if (!a->s.adopted) return WAIT;    // sealed with the public default key and adopting nothing: anybody can send that
    if ((kv(mgmt, "mgmt.servers.1.url", url, sizeof url) || kv(mgmt, "servers.1.url", url, sizeof url)) && strcmp(url, a->s.url)) {
        if (url_ok(url)) strcpy(a->s.url, url);
        else ESP_LOGW(TAG, "inform URL ignored");
    }
    if (top) snprintf(version, sizeof version, "%s", top);
    else kv(mgmt, "cfgversion", version, sizeof version);
    if (system && a->apply) {
        take_config(a, system, version);
        a->dirty = true;
        return a->ready ? 1 : WAIT;
    }
    // Not told to apply: the config is read by nobody and reported as taken, as the container's read-only backends do; a device that never reports it stays in
    // Provisioning.
    if (system) ESP_LOGI(TAG, "config %s received (%u bytes), not applied", version, (unsigned)strlen(system));
    if (version[0] && strcmp(version, a->owed)) strcpy(a->s.cfgversion, version);
    a->dirty = true;
    return 2;
}

static bool version_ok(const char *v)  // three or four numbers with dots between them
{
    int numbers = 0;
    if (strlen(v) >= sizeof ((agent_t *)0)->version) return false;
    for (;; v++) {
        if (!isdigit((unsigned char)*v)) return false;
        while (isdigit((unsigned char)*v)) v++;
        numbers++;
        if (!*v) return numbers == 3 || numbers == 4;
        if (*v != '.') return false;
    }
}

static int act(agent_t *a, const cJSON *r)
{
    const char *kind = text(r, "_type");
    if (!kind) return WAIT;
    if (!strcmp(kind, "noop")) {
        int64_t s = number(cJSON_GetObjectItemCaseSensitive(r, "interval"));
        return s < 1 ? WAIT : s > WAIT_MAX ? WAIT_MAX : s;
    }
    if (!a->s.adopted && strcmp(kind, "setparam")) {
        ESP_LOGW(TAG, "%s ignored: not adopted", kind);
        return WAIT;
    }
    if (a->s.adopted) {
        int64_t sent = number(cJSON_GetObjectItemCaseSensitive(r, "server_time_in_utc"));
        if (sent <= a->s.last_answer) {
            ESP_LOGW(TAG, "%s ignored: not newer than the last answer", kind);
            return WAIT;
        }
        a->s.last_answer = sent;
        a->dirty = true;
    }
    if (!strcmp(kind, "setparam")) return setparam(a, r);
    if (!strcmp(kind, "setdefault")) {
        ESP_LOGI(TAG, "forgotten by the controller");
        agent_reset(a);
        return 5;
    }
    if (!strcmp(kind, "cmd")) {
        const char *cmd = text(r, "cmd");
        if (cmd && strstr(cmd, "set-locate")) a->locating = strncmp(cmd, "un", 2) != 0;
        ESP_LOGI(TAG, "command %s: %s", cmd ? cmd : "?", cmd && strstr(cmd, "set-locate") ? "noted" : "ignored");
        return 5;
    }
    if (!strcmp(kind, "reboot") && a->apply) {
        a->restart = true;
        return 1;
    }
    if (!strcmp(kind, "upgrade")) {    // nothing is downloaded: UniFi's firmware is not for this board. Told the version it wants, UniFi stops offering it.
        const char *v = text(r, "version");
        if (!v || !version_ok(v)) {
            ESP_LOGW(TAG, "upgrade ignored: no version");
        } else if (strcmp(v, a->version)) {
            strcpy(a->version, v);
            a->renew = true;
            ESP_LOGI(TAG, "upgrade: %s is reported from now on, nothing is installed", v);
            return 1;
        }
        return WAIT;
    }
    ESP_LOGI(TAG, "%s ignored", kind);
    return WAIT;
}

int agent_handle(agent_t *a, const char *json)
{
    cJSON *r = cJSON_Parse(json);
    int wait = WAIT;
    if (cJSON_IsObject(r)) wait = act(a, r);
    else ESP_LOGW(TAG, "answer is not JSON, or too large");
    cJSON_Delete(r);
    return wait;
}
