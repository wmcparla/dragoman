// Writes JSON into a fixed buffer. A document that does not fit sets `full` instead of being cut short.
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    char *buf;
    size_t len, cap;
    bool comma, full;
} json_t;

void js_init(json_t *j, char *buf, size_t cap);
void js_open(json_t *j, const char *key, char bracket);   // key NULL inside a list
void js_close(json_t *j, char bracket);
void js_str(json_t *j, const char *key, const char *v);
void js_int(json_t *j, const char *key, int64_t v);
void js_bool(json_t *j, const char *key, bool v);
size_t js_room(const json_t *j);
