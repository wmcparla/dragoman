#include "update.h"

#include <string.h>

#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "mbedtls/sha256.h"
#include "rtl8370.h"

void random_bytes(void *out, size_t n);
void bus_lock(void);

static const char *TAG = "update";
#define TRIAL_S 300                    // new firmware that has not reported to the controller by then goes away again
enum { WAIT_MS = 10000, REQUEST_MS = 5000, IMAGE_MS = 180000 };   // for one piece; for all of the request, which comes by itself; for all of the image (840 KB took 9 s)
static uint8_t key[UPDATE_KEY];
static uint8_t block[4096];
static esp_timer_handle_t trial;

static bool get(int s, void *to, size_t n, int64_t end)   // end: only one sender is served at a time, so none may take as long as it likes
{
    for (size_t at = 0; at < n;) {
        int64_t left = (end - esp_timer_get_time()) / 1000;
        if (left <= 0) return false;
        if (left > WAIT_MS) left = WAIT_MS;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &(struct timeval){.tv_sec = left / 1000, .tv_usec = left % 1000 * 1000}, sizeof(struct timeval));
        int r = recv(s, (uint8_t *)to + at, n - at, 0);
        if (r <= 0) return false;
        at += r;
    }
    return true;
}

static bool take(int s, const esp_partition_t *to, size_t len, const uint8_t sha[32])
{
    esp_ota_handle_t h;
    mbedtls_sha256_context c;
    uint8_t is[32];
    if (esp_ota_begin(to, OTA_WITH_SEQUENTIAL_WRITES, &h) != ESP_OK) return false;   // erased as it comes: the other tasks wait for milliseconds, not seconds
    mbedtls_sha256_init(&c);
    bool ok = !mbedtls_sha256_starts(&c, 0);
    int64_t end = esp_timer_get_time() + IMAGE_MS * 1000LL;
    for (size_t left = len; ok && left;) {
        size_t n = left < sizeof block ? left : sizeof block;
        ok = get(s, block, n, end) && !mbedtls_sha256_update(&c, block, n) && esp_ota_write(h, block, n) == ESP_OK;
        left -= n;
        vTaskDelay(1);
    }
    ok = ok && !mbedtls_sha256_finish(&c, is) && !memcmp(is, sha, 32);
    mbedtls_sha256_free(&c);
    if (!ok) {
        esp_ota_abort(h);
        return false;
    }
    return esp_ota_end(h) == ESP_OK && esp_ota_set_boot_partition(to) == ESP_OK;
}

static void serve(int s)
{
    uint8_t hello[16 + UPDATE_NONCE], request[UPDATE_REQUEST];
    const esp_partition_t *to = esp_ota_get_next_update_partition(NULL);
    size_t len;
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &(struct timeval){.tv_sec = 10}, sizeof(struct timeval));
    memcpy(hello, UPDATE_HELLO, 16);
    random_bytes(hello + 16, UPDATE_NONCE);
    if (send(s, hello, sizeof hello, 0) != sizeof hello || !get(s, request, sizeof request, esp_timer_get_time() + REQUEST_MS * 1000LL)) return;
    if (!to || !update_allowed(key, hello + 16, request, to->size, &len)) {
        ESP_LOGW(TAG, "refused");
        send(s, "R", 1, 0);
        return;
    }
    ESP_LOGI(TAG, "%u bytes to %s", (unsigned)len, to->label);
    send(s, "K", 1, 0);
    bool ok = take(s, to, len, request + 4);
    send(s, ok ? "D" : "F", 1, 0);
    if (!ok) {
        ESP_LOGW(TAG, "not taken; the firmware stays as it is");
        return;
    }
    ESP_LOGI(TAG, "taken, restarting");
    shutdown(s, SHUT_WR);
    vTaskDelay(pdMS_TO_TICKS(1000));
    chip_lock();                       // not in the middle of a job on the switch
    bus_lock();
    esp_restart();
}

static void run(void *arg)
{
    struct sockaddr_in me = {.sin_family = AF_INET, .sin_port = htons(UPDATE_PORT), .sin_addr.s_addr = htonl(INADDR_ANY)};
    int l = socket(AF_INET, SOCK_STREAM, 0);
    if (l < 0 || bind(l, (struct sockaddr *)&me, sizeof me) || listen(l, 1)) {
        ESP_LOGE(TAG, "cannot listen");
        vTaskDelete(NULL);
    }
    for (;;) {
        int s = accept(l, NULL, NULL);
        if (s < 0) {
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        serve(s);
        close(s);
    }
}

static void failed(void *arg)
{
    ESP_LOGE(TAG, "no report got through: back to the firmware before");
    esp_ota_mark_app_invalid_rollback_and_reboot();
}

void update_start(const char *hex)
{
    esp_ota_img_states_t state;
    if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK && state == ESP_OTA_IMG_PENDING_VERIFY) {
        ESP_LOGI(TAG, "new firmware, on trial");
        ESP_ERROR_CHECK(esp_timer_create(&(esp_timer_create_args_t){.callback = failed, .name = "trial"}, &trial));
        ESP_ERROR_CHECK(esp_timer_start_once(trial, TRIAL_S * 1000000LL));
    }
    if (!update_key_ok(hex, key)) return;
    ESP_ERROR_CHECK(xTaskCreate(run, "update", 5120, NULL, 3, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}

void update_works(void)
{
    if (!trial) return;
    esp_timer_stop(trial);
    trial = NULL;
    ESP_LOGI(TAG, "new firmware works, kept");
    esp_ota_mark_app_valid_cancel_rollback();
}
