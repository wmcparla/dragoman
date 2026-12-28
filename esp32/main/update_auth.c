#include <string.h>

#include "mbedtls/md.h"
#include "update.h"

static int digit(char c) { return c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : -1; }

bool update_key_ok(const char *hex, uint8_t key[UPDATE_KEY])
{
    if (strlen(hex) != 2 * UPDATE_KEY) return false;
    for (int i = 0; i < UPDATE_KEY; i++) {
        int hi = digit(hex[2 * i]), lo = digit(hex[2 * i + 1]);
        if (hi < 0 || lo < 0) return false;
        key[i] = hi << 4 | lo;
    }
    return true;
}

bool update_allowed(const uint8_t key[UPDATE_KEY], const uint8_t nonce[UPDATE_NONCE], const uint8_t request[UPDATE_REQUEST], size_t room, size_t *len)
{
    uint8_t text[16 + UPDATE_NONCE + 36], want[32], differs = 0;
    memcpy(text, UPDATE_HELLO, 16);
    memcpy(text + 16, nonce, UPDATE_NONCE);
    memcpy(text + 16 + UPDATE_NONCE, request, 36);
    if (mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), key, UPDATE_KEY, text, sizeof text, want)) return false;
    for (int i = 0; i < 32; i++) differs |= want[i] ^ request[36 + i];
    *len = (size_t)request[0] << 24 | request[1] << 16 | request[2] << 8 | request[3];
    return !differs && *len && *len <= room;
}
