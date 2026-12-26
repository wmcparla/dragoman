// The inform packet (docs/protocol.md, "Packets"): a 40-byte header and an AES-128-GCM sealed body.
#pragma once
#include <stddef.h>
#include <stdint.h>

#define PKT_HEADER 40
#define PKT_TAG 16
#define DEFAULT_KEY "ba86f2bbe107c7c57eb5f2690775c712"

// Seals the `len` bytes at buf + PKT_HEADER where they are and writes the header before them. Returns the packet's length, 0 on failure.
size_t pkt_seal(uint8_t *buf, size_t cap, size_t len, const uint8_t mac[6], const char *key);
// Opens an answer where it is: the body starts at buf + PKT_HEADER and is ended with a 0. Returns its length, -1 if it is not a sealed answer for
// this device and key. Only GCM is taken: the other kinds do not prove who wrote them.
int pkt_open(uint8_t *buf, size_t cap, size_t len, const uint8_t mac[6], const char *key);
int key_ok(const char *key);           // 32 hex digits
