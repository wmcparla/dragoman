// wifi_post() with ESP-IDF's own HTTP client over a made-up connection and clock: an answer is taken whole, and one that drips ends in time, wherever it drips.
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/wifi.h"
#include "esp_http_client.h"
#include "esp_timer.h"
#include "esp_transport.h"
#include "esp_transport_ssl.h"
#include "esp_transport_tcp.h"
#include "http_auth.h"

enum { MS = 1000, SOCKET = 54 };
static struct { const char *text, *drip; int connect_ms, first_ms; } peer;   // the answer: `text` at once, then `drip` over and over, a byte every seven seconds
static size_t at;
static int64_t now, fires;             // us
static void (*fire)(void *);
static void *fire_arg;
static bool hung_up;

static void pass(int64_t us)
{
    int64_t end = now + us;
    if (fire && fires <= end) {
        void (*f)(void *) = fire;
        now = fires, fire = NULL;
        f(fire_arg);
        if (hung_up) return;
    }
    now = end;
    assert(now < 45000 * MS);          // the watchdog restarts the board after 60 s, and reading the switch comes before
}

int64_t esp_timer_get_time(void) { return now; }
esp_err_t esp_timer_create(const esp_timer_create_args_t *a, esp_timer_handle_t *t) { fire_arg = a->arg; *t = (void *)a->callback; return ESP_OK; }
esp_err_t esp_timer_start_once(esp_timer_handle_t t, uint64_t us) { fire = (void (*)(void *))t; fires = now + us; return ESP_OK; }
esp_err_t esp_timer_stop_blocking(esp_timer_handle_t t, uint32_t ticks) { fire = NULL; return ESP_OK; }
esp_err_t esp_timer_delete(esp_timer_handle_t t) { return ESP_OK; }
int shutdown(int s, int how) { assert(s == SOCKET); hung_up = true; return 0; }

// The connection, with the meaning of the limits as in ESP-IDF's transport_ssl.c: each wait has its own.
static struct esp_transport_item_t { int none; } tcp;
int esp_transport_connect(esp_transport_handle_t t, const char *host, int port, int limit) { pass((peer.connect_ms < limit ? peer.connect_ms : limit) * (int64_t)MS); return peer.connect_ms < limit ? 0 : -1; }
int esp_transport_write(esp_transport_handle_t t, const char *b, int len, int limit) { return len; }
int esp_transport_read(esp_transport_handle_t t, char *b, int len, int limit)
{
    int whole = strlen(peer.text), n = 1, wait = at ? 0 : peer.first_ms;
    if (at >= (size_t)whole) wait = peer.drip ? 7000 : limit + 1;
    if (hung_up) return ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN;
    pass((wait < limit ? wait : limit) * (int64_t)MS);
    if (hung_up) return ERR_TCP_TRANSPORT_CONNECTION_CLOSED_BY_FIN;
    if (wait > limit) return ERR_TCP_TRANSPORT_CONNECTION_TIMEOUT;
    if (at >= (size_t)whole) *b = peer.drip[(at - whole) % strlen(peer.drip)];
    else memcpy(b, peer.text + at, n = whole - (int)at < len ? whole - (int)at : len);
    at += n;
    return n;
}
int esp_transport_close(esp_transport_handle_t t) { return 0; }
int esp_transport_get_socket(esp_transport_handle_t t) { return SOCKET; }
int esp_transport_get_errno(esp_transport_handle_t t) { return 0; }
esp_tls_error_handle_t esp_transport_get_error_handle(esp_transport_handle_t t) { return NULL; }
esp_err_t esp_transport_translate_error(enum esp_tcp_transport_err_t e) { return ESP_FAIL; }
esp_transport_handle_t esp_transport_tcp_init(void) { return &tcp; }
esp_err_t esp_transport_set_default_port(esp_transport_handle_t t, int port) { return ESP_OK; }
esp_transport_list_handle_t esp_transport_list_init(void) { return (void *)&tcp; }
esp_err_t esp_transport_list_add(esp_transport_list_handle_t l, esp_transport_handle_t t, const char *scheme) { return ESP_OK; }
esp_err_t esp_transport_list_destroy(esp_transport_list_handle_t l) { return ESP_OK; }
esp_transport_handle_t esp_transport_list_get_transport(esp_transport_list_handle_t l, const char *scheme) { return &tcp; }
// Not used by a plain HTTP request without a login, but asked for by the linker.
int esp_transport_connect_async(esp_transport_handle_t t, const char *host, int port, int limit) { return -1; }
void esp_transport_ssl_set_addr_family(esp_transport_handle_t t, esp_tls_addr_family_t f) {}
esp_err_t esp_tls_get_and_clear_last_error(esp_tls_error_handle_t h, int *code, int *flags) { return ESP_OK; }
void esp_transport_tcp_set_keep_alive(esp_transport_handle_t t, esp_transport_keep_alive_t *k) {}
void esp_transport_tcp_set_interface_name(esp_transport_handle_t t, struct ifreq *i) {}
char *http_auth_basic(const char *user, const char *password) { return NULL; }

static void post(const char *what, int status, const char *body)
{
    uint8_t buf[256] = "ours";
    size_t got = 99;
    int64_t clock = 0;
    now = at = hung_up = 0, fire = NULL;
    int is = wifi_post("http://192.0.2.1:8080/inform", buf, 4, sizeof buf - 1, &got, &clock);
    printf("%-34s HTTP %3d, %2zu bytes, after %4.1f s\n", what, is, got, now / 1e6);
    assert(is == status && got == strlen(body) && !memcmp(buf, body, got) && !fire && now <= 20000 * MS);
    if (status == 200) assert(clock == 1798243200);
    memset(&peer, 0, sizeof peer);
}

#define OK "HTTP/1.1 200 OK\r\nDate: Sat, 26 Dec 2026 00:00:00 GMT\r\n"
int main(void)
{
    setlinebuf(stdout);
    setenv("TZ", "UTC", 1);
    peer.text = OK "Content-Length: 5\r\n\r\nhello";
    post("an answer", 200, "hello");
    peer.text = OK "Transfer-Encoding: chunked\r\n\r\n3\r\nhel\r\n2\r\nlo\r\n0\r\n\r\n";
    post("in chunks", 200, "hello");
    peer.text = "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n";
    post("not adopted yet", 404, "");
    peer.text = OK "Content-Length: 5\r\n\r\nhello", peer.connect_ms = 8000, peer.first_ms = 9000;
    post("slow, but whole", 200, "hello");
    peer.text = "";
    post("silence", 0, "");
    peer.text = "HTTP/1.1 200 OK\r\nX: ", peer.drip = "x";
    post("headers that drip", 0, "");
    peer.text = OK "Content-Length: 200\r\n\r\n", peer.drip = "x";
    post("a body that drips", 0, "");
    peer.text = OK "\r\n", peer.drip = "x";
    post("one without a length that drips", 0, "");
    peer.text = OK "Transfer-Encoding: chunked\r\n\r\n", peer.drip = "1\r\nx\r\n";
    post("chunks that drip", 0, "");
    peer.text = "", peer.drip = "x", peer.connect_ms = 9900;
    post("a slow connection, then drips", 0, "");
    puts("post: ok");
}
