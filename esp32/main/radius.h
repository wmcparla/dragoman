// RADIUS (RFC 2865, 2868, 3579): one question, whether a device may use a port, known by its address alone (MAC authentication).
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define RADIUS_MAX 4096                // of an answer
#define RADIUS_ASK 400                 // room for a question
#define RADIUS_SECRET 128

typedef struct {
    const uint8_t *host, *own;         // the device's address and the switch's
    const char *name;                  // the switch's
    const char *secret;
    uint8_t ip[4];                     // the switch's
    int port;                          // front port, 1 to 8
} radius_ask_t;

typedef struct {
    bool accept;
    int vlan;                          // that the server puts it in; 0: none said, -1: said in a way that cannot be read
    uint32_t session;                  // seconds until it is to be asked again; 0: never
} radius_answer_t;

// The question into b, which has room for RADIUS_ASK bytes, and `auth`, which its answer is checked against. `fresh` are 16 random bytes. Returns the length.
size_t radius_ask(uint8_t *b, uint8_t auth[16], uint8_t id, const uint8_t fresh[16], const radius_ask_t *q);
// False: not a right answer to that question; to be ignored, as anybody can send one. b is changed.
bool radius_answer(radius_answer_t *a, uint8_t *b, size_t len, uint8_t id, const uint8_t auth[16], const char *secret);
