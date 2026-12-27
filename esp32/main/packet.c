#include "packet.h"

#include <ctype.h>
#include <string.h>

#include "mbedtls/gcm.h"

void random_bytes(void *out, size_t n);   // main.c; the tests bring their own

enum { ENCRYPTED = 1, ZLIB = 2, SNAPPY = 4, GCM = 8 };

static uint32_t get(const uint8_t *p, int n)
{
    uint32_t v = 0;
    while (n--) v = v << 8 | *p++;
    return v;
}

static void put(uint8_t *p, uint32_t v, int n)
{
    while (n--) p[n] = v, v >>= 8;
}

int key_ok(const char *key)
{
    int n = 0;
    while (n < 33 && isxdigit((unsigned char)key[n])) n++;
    return n == 32 && !key[32];
}

static int hex(char c) { return isdigit((unsigned char)c) ? c - '0' : tolower((unsigned char)c) - 'a' + 10; }

static int start(mbedtls_gcm_context *ctx, const char *key)
{
    uint8_t raw[16];
    mbedtls_gcm_init(ctx);
    if (!key_ok(key)) return -1;
    for (int i = 0; i < 16; i++) raw[i] = hex(key[2 * i]) << 4 | hex(key[2 * i + 1]);
    return mbedtls_gcm_setkey(ctx, MBEDTLS_CIPHER_ID_AES, raw, 128);
}

size_t pkt_seal(uint8_t *buf, size_t cap, size_t len, const uint8_t mac[6], const char *key)
{
    if (PKT_HEADER + len + PKT_TAG > cap) return 0;
    uint8_t *body = buf + PKT_HEADER;
    memcpy(buf, "TNBU", 4);
    put(buf + 4, 0, 4);
    memcpy(buf + 8, mac, 6);
    put(buf + 14, ENCRYPTED | GCM, 2);
    random_bytes(buf + 16, 16);
    put(buf + 32, 1, 4);
    put(buf + 36, len + PKT_TAG, 4);
    mbedtls_gcm_context ctx;
    int bad = start(&ctx, key) ||
              mbedtls_gcm_crypt_and_tag(&ctx, MBEDTLS_GCM_ENCRYPT, len, buf + 16, 16, buf, PKT_HEADER, body, body, PKT_TAG, body + len);
    mbedtls_gcm_free(&ctx);
    return bad ? 0 : PKT_HEADER + len + PKT_TAG;
}

int pkt_open(uint8_t *buf, size_t cap, size_t len, const uint8_t mac[6], const char *key)
{
    if (len < PKT_HEADER + PKT_TAG || len > cap || memcmp(buf, "TNBU", 4) || memcmp(buf + 8, mac, 6)) return -1;
    if (get(buf + 14, 2) != (ENCRYPTED | GCM)) return -1;   // no controller seen compresses its answers
    size_t n = get(buf + 36, 4);
    if (n < PKT_TAG || n > len - PKT_HEADER) return -1;
    n -= PKT_TAG;
    uint8_t *body = buf + PKT_HEADER;
    mbedtls_gcm_context ctx;
    int bad = start(&ctx, key) || mbedtls_gcm_auth_decrypt(&ctx, n, buf + 16, 16, buf, PKT_HEADER, body + n, PKT_TAG, body, body);
    mbedtls_gcm_free(&ctx);
    if (bad) return -1;
    body[n] = 0;                       // over the tag, which is done with
    return n;
}
