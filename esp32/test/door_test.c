// door.c with access.c and radius.c, over a made-up table of addresses: a device the server no longer lets in loses its mark, also when it fills the table with other
// addresses first. Who shares the port with it stays in.
#include <assert.h>
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/access.h"
#include "../main/door.h"
#include "../main/wifi.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "mbedtls/md.h"
#include "mbedtls/md5.h"

enum { PORT = 2, TABLE = 200, REFUSED_AT = 120, END = 600 };   // s
static const uint8_t good[6] = {2, 0, 0, 0, 0, 0xA1}, bad[6] = {2, 0, 0, 0, 0, 0xB1};
static struct { sw_seen_t s; bool there; } table[TABLE];
static int64_t now;                    // us
static int others, passed, kept_out, noise;   // looks after the refusal at which `bad` was marked, and `good` was not
static uint8_t answer[8][44];
static int answers[8], sockets;
static jmp_buf over;
static void (*task)(void *);

static sw_seen_t *hear(const uint8_t mac[6])   // `bad` sits behind all the others
{
    int i = mac[5] == 0xA1 ? 0 : mac[5] == 0xB1 ? TABLE - 1 : 1 + mac[5];
    if (!table[i].there) table[i].s = (sw_seen_t){.vlan = 1}, table[i].there = true;
    memcpy(table[i].s.mac, mac, 6);
    table[i].s.age = AGE_HEARD;
    return &table[i].s;
}

int64_t esp_timer_get_time(void) { return now; }
void vTaskDelay(int ms)
{
    now += ms * 1000LL;
    hear(good), hear(bad);
    for (int i = 0; i < others && now > 40000000; i++) hear((const uint8_t[]){2, 0, 0, 0, 0, i});
    if (now > (REFUSED_AT + 65) * 1000000LL) passed += table[TABLE - 1].s.in, kept_out += !table[0].s.in;   // it is asked about once a minute
    if (now > END * 1000000LL) longjmp(over, 1);
}
int xTaskCreate(void (*f)(void *), const char *name, int stack, void *arg, int priority, void *handle) { task = f; return 1; }
void esp_fill_random(void *to, size_t n) { for (uint8_t *p = to; n--;) *p++ = rand(); }
bool wifi_ip(uint8_t ip[4]) { return memset(ip, 1, 4); }

static bool fails(void) { return noise && rand() % 100 < noise; }
int sw_apply(const config_t *c, const uint16_t *known) { return 0; }
bool sw_forget(int port) { if (fails()) return false; if (port == PORT) memset(table, 0, sizeof table); return true; }
bool sw_move(const config_t *c, const config_t *was, int port) { return sw_forget(port); }
int sw_link(int port, bool *lost) { *lost = false; return fails() ? -1 : port == PORT; }
bool sw_guarded(int port) { return port == PORT && table[0].there; }
int sw_seen(int port, sw_seen_t *out, int cap)
{
    int n = 0;
    if (fails()) return -1;
    for (int i = 0; i < TABLE && n < cap && port == PORT; i++) if (table[i].there) out[n++] = table[i].s;
    return n;
}
bool sw_let(int port, const uint8_t mac[6], int vlan, bool in, int age) { if (fails()) return false; hear(mac)->in = in; return true; }

// The RADIUS server: lets both in for a minute at a time, and `bad` no longer once it is refused.
int net_socket(int family, int type, int protocol) { answers[sockets % 8] = 0; return sockets++ % 8; }
int net_connect(int s, const struct sockaddr *to, socklen_t size) { return 0; }
int net_close(int s) { return 0; }
ssize_t net_recv(int s, void *b, size_t n, int flags) { int len = answers[s]; memcpy(b, answer[s], len); answers[s] = 0; return len; }
ssize_t net_send(int s, const void *q, size_t n, int flags)
{
    const uint8_t *b = q, *user = NULL;
    uint8_t *a = answer[s], signedby[45];
    for (size_t i = 20; i < n; i += b[i + 1]) if (b[i] == 1) user = b + i + 2;
    bool ok = !memcmp(user + 10, "A1", 2) || (!memcmp(user + 10, "B1", 2) && now < REFUSED_AT * 1000000LL);
    int len = answers[s] = ok ? 44 : 38;
    memset(a, 0, 44);
    a[0] = ok ? 2 : 3, a[1] = b[1], a[3] = len;
    memcpy(a + 4, b + 4, 16);
    a[20] = 80, a[21] = 18;
    if (ok) a[38] = 27, a[39] = 6, a[43] = 60;   // Session-Timeout
    mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_MD5), (const uint8_t *)"k", 1, a, len, a + 22);
    memcpy(signedby, a, len);
    signedby[len] = 'k';
    mbedtls_md5(signedby, len + 1, a + 4);
    return n;
}

int main(int argc, char **argv)        // <other addresses> <restarted: both are marked already> <bus faults, percent>: once for each case, as a board starts
{
    static config_t c = {.dot1x = true, .servers = 1, .server[0] = {.port = 1812, .secret = "k"}, .port[PORT].access = ACCESS_BY_MAC};
    others = atoi(argv[1]);
    if (atoi(argv[2])) {
        for (int i = 0; i < others; i++) hear((const uint8_t[]){2, 0, 0, 0, 0, i});
        hear(good)->in = hear(bad)->in = true;
        now = REFUSED_AT * 1000000LL;
    }
    noise = atoi(argv[3]);
    door_start((const uint8_t[]){2, 9, 9, 9, 9, 9}, "sw");
    door_apply(&c, NULL);
    if (!setjmp(over)) task(NULL);
    printf("802.1X, %2d other addresses%s, %d%% faults: refused and still in %d times, in and kept out %d times\n", others, argv[2][0] == '1' ? ", board restarted" : "", noise, passed, kept_out);
    assert(!passed && kept_out <= noise * 4);
}
