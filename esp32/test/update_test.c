// The board's end of an update over Wi-Fi, with made-up senders: one is served at a time, so none may hold the place for as long as it likes.
#include <assert.h>
#include <stdio.h>

#include "../main/update.c"
#include "mbedtls/md.h"

static int64_t now;                    // us
static struct { int every_ms, chunk; bool right; } sender;   // sends `chunk` bytes every so often; 0: nothing at all. right: it has the key
static uint8_t says[UPDATE_REQUEST + 9000];
static size_t said, wrote;
static int limit_ms;
static bool booted, restarted;
static const esp_partition_t half = {.size = 100000, .label = "ota_1"};

int64_t esp_timer_get_time(void) { return now; }
void vTaskDelay(int ms) { now += ms * 1000; }
void random_bytes(void *to, size_t n) { memset(to, 7, n); }
int net_setsockopt(int s, int level, int option, const void *v, socklen_t size)
{
    const struct timeval *t = v;
    if (option == SO_RCVTIMEO) limit_ms = t->tv_sec * 1000 + t->tv_usec / 1000;
    assert(t->tv_sec || t->tv_usec);   // that would be no limit
    return 0;
}
ssize_t net_send(int s, const void *b, size_t n, int flags) { return n; }
ssize_t net_recv(int s, void *b, size_t n, int flags)
{
    bool nothing = !sender.chunk || sender.every_ms > limit_ms;
    now += (nothing ? limit_ms : sender.every_ms) * 1000LL;
    assert(now < 3600 * 1000000LL);
    if (nothing || said == sizeof says) return -1;
    if (n > (size_t)sender.chunk) n = sender.chunk;
    if (n > sizeof says - said) n = sizeof says - said;
    memcpy(b, says + said, n);
    said += n;
    return n;
}
int net_shutdown(int s, int how) { return 0; }
void chip_lock(void) {}
void bus_lock(void) {}
void esp_restart(void) { restarted = true; }

const esp_partition_t *esp_ota_get_next_update_partition(const esp_partition_t *from) { return &half; }
esp_err_t esp_ota_begin(const esp_partition_t *p, size_t size, esp_ota_handle_t *h) { wrote = 0; return ESP_OK; }
esp_err_t esp_ota_write(esp_ota_handle_t h, const void *b, size_t n) { wrote += n; return ESP_OK; }
esp_err_t esp_ota_end(esp_ota_handle_t h) { return ESP_OK; }
esp_err_t esp_ota_abort(esp_ota_handle_t h) { return ESP_OK; }
esp_err_t esp_ota_set_boot_partition(const esp_partition_t *p) { booted = true; return ESP_OK; }
// Not reached by serve()
const esp_partition_t *esp_ota_get_running_partition(void) { return &half; }
esp_err_t esp_ota_get_state_partition(const esp_partition_t *p, esp_ota_img_states_t *state) { return ESP_FAIL; }
esp_err_t esp_ota_mark_app_valid_cancel_rollback(void) { return ESP_OK; }
esp_err_t esp_ota_mark_app_invalid_rollback_and_reboot(void) { return ESP_OK; }
esp_err_t esp_timer_create(const esp_timer_create_args_t *a, esp_timer_handle_t *t) { return ESP_OK; }
esp_err_t esp_timer_start_once(esp_timer_handle_t t, uint64_t us) { return ESP_OK; }
esp_err_t esp_timer_stop(esp_timer_handle_t t) { return ESP_OK; }
int xTaskCreate(void (*f)(void *), const char *name, int stack, void *arg, int priority, void *handle) { return pdPASS; }
void vTaskDelete(void *t) {}
int net_close(int s) { return 0; }
int net_socket(int family, int type, int protocol) { return -1; }

static void try(const char *what, bool right, int chunk, int every_ms, int most_s, bool taken)
{
    size_t len = sizeof says - UPDATE_REQUEST;
    uint8_t text[16 + UPDATE_NONCE + 36];
    memset(says + UPDATE_REQUEST, 0xE9, len);
    says[0] = says[1] = 0, says[2] = len >> 8, says[3] = len;
    mbedtls_sha256(says + UPDATE_REQUEST, len, says + 4, 0);
    memcpy(text, UPDATE_HELLO, 16), memset(text + 16, 7, UPDATE_NONCE), memcpy(text + 16 + UPDATE_NONCE, says, 36);
    mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), key, UPDATE_KEY, text, sizeof text, says + 36);
    says[36] ^= !right;
    sender.chunk = chunk, sender.every_ms = every_ms;
    now = said = wrote = booted = restarted = 0;
    serve(3);
    printf("update, %-36s %s after %5.1f s\n", what, booted ? "taken" : "not taken", now / 1e6);
    assert(booted == taken && restarted == taken && now <= most_s * 1000000LL && (taken ? wrote == len : 1));
}

int main(void)
{
    setlinebuf(stdout);
    try("with the key", true, 1460, 20, 10, true);
    try("slow, with the key", true, 1460, 4000, 120, true);
    try("without the key", false, 1460, 20, 1, false);
    try("a connection that says nothing", false, 0, 0, 5, false);
    try("a request that drips", false, 1, 4000, 5, false);
    try("an image that drips", true, 80, 4000, 190, false);
}
