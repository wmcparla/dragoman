#include "json_out.h"

#include <inttypes.h>
#include <stdio.h>
#include <string.h>

static void put(json_t *j, const char *s, size_t n)
{
    if (j->full || j->len + n + 1 > j->cap) {
        j->full = true;
        return;
    }
    memcpy(j->buf + j->len, s, n);
    j->len += n;
    j->buf[j->len] = 0;
}

static void quoted(json_t *j, const char *s)
{
    put(j, "\"", 1);
    for (; *s; s++) {
        unsigned char c = *s;
        char esc[8];
        if (c == '"' || c == '\\') put(j, (char[]){'\\', c}, 2);
        else if (c < 32) put(j, esc, snprintf(esc, sizeof esc, "\\u%04x", c));
        else put(j, s, 1);
    }
    put(j, "\"", 1);
}

static void name(json_t *j, const char *key)
{
    if (j->comma) put(j, ",", 1);
    if (key) {
        quoted(j, key);
        put(j, ":", 1);
    }
    j->comma = true;
}

void js_init(json_t *j, char *buf, size_t cap) { *j = (json_t){.buf = buf, .cap = cap}; }
size_t js_room(const json_t *j) { return j->full ? 0 : j->cap - j->len; }

void js_open(json_t *j, const char *key, char bracket)
{
    name(j, key);
    put(j, &bracket, 1);
    j->comma = false;
}

void js_close(json_t *j, char bracket)
{
    put(j, &bracket, 1);
    j->comma = true;
}

void js_str(json_t *j, const char *key, const char *v)
{
    name(j, key);
    quoted(j, v);
}

void js_int(json_t *j, const char *key, int64_t v)
{
    char s[24];
    name(j, key);
    put(j, s, snprintf(s, sizeof s, "%" PRId64, v));
}

void js_bool(json_t *j, const char *key, bool v)
{
    name(j, key);
    put(j, v ? "true" : "false", v ? 4 : 5);
}
