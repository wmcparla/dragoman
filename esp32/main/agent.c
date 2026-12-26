#include "agent.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cJSON.h"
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
    a->locating = false;
    a->dirty = true;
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
    // This version only shows the switch. The config is read by nobody and reported as taken, as the container's read-only backends do;
    // a device that never reports it stays in Provisioning.
    if (system) ESP_LOGI(TAG, "config %s received (%u bytes), not applied: read-only", version, (unsigned)strlen(system));
    if (version[0]) strcpy(a->s.cfgversion, version);
    a->dirty = true;
    return 2;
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
        ESP_LOGI(TAG, "command %s: %s", cmd ? cmd : "?", cmd && strstr(cmd, "set-locate") ? "noted" : "ignored, read-only");
        return 5;
    }
    ESP_LOGI(TAG, "%s ignored", kind); // upgrade, reboot: there is nothing here they could mean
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
