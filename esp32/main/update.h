// New firmware over Wi-Fi, sent by tools/update.py to whoever has the board's update key. Without a key in the settings nothing listens.
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define UPDATE_PORT 3232
#define UPDATE_HELLO "dragoman-update1"     // 16 bytes, then the nonce
enum { UPDATE_KEY = 32, UPDATE_NONCE = 32, UPDATE_REQUEST = 4 + 32 + 32 };   // a request: the image's length, its SHA-256, and the HMAC over hello, nonce and both

bool update_key_ok(const char *hex, uint8_t key[UPDATE_KEY]);     // 64 hex digits
bool update_allowed(const uint8_t key[UPDATE_KEY], const uint8_t nonce[UPDATE_NONCE], const uint8_t request[UPDATE_REQUEST], size_t room, size_t *len);

void update_start(const char *hex);    // once Wi-Fi is started
void update_works(void);               // the switch was read and the controller's sealed answer dealt with: this firmware stays
