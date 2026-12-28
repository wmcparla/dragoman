#include <string.h>
#include <sys/socket.h>
#include <time.h>

#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "wifi.h"

static const char *TAG = "net";
enum { WAIT_MS = 10000, POST_MS = 20000 };   // for one step; for all of it, well under the watchdog's minute

static void hang_up(void *connection) { shutdown((intptr_t)connection, SHUT_RDWR); }   // whoever waits on it stops waiting

static esp_err_t on_http(esp_http_client_event_t *e)
{
    // The time for the status message comes from the controller's answers, so the board needs no time server.
    if (e->event_id == HTTP_EVENT_ON_HEADER && !strcasecmp(e->header_key, "Date")) {
        struct tm tm = {0};
        if (strptime(e->header_value, "%a, %d %b %Y %H:%M:%S", &tm)) *(int64_t *)e->user_data = mktime(&tm);   // the board's zone is UTC
    }
    return ESP_OK;
}

int wifi_post(const char *url, uint8_t *buf, size_t len, size_t cap, size_t *got, int64_t *now)
{
    esp_http_client_config_t c = {.url = url, .method = HTTP_METHOD_POST, .timeout_ms = WAIT_MS, .disable_auto_redirect = true, .event_handler = on_http,
                                  .user_data = now, .user_agent = "AirControl Agent v1.0"};
    esp_http_client_handle_t h = esp_http_client_init(&c);
    int64_t end = esp_timer_get_time() + POST_MS * 1000LL;
    esp_timer_handle_t limit = NULL;
    int status = 0;
    *got = 0;
    if (!h) return 0;
    esp_http_client_set_header(h, "Content-Type", "application/x-binary");
    esp_err_t e = esp_http_client_open(h, len);
    // The client's own limit is for each piece that comes in: an answer that drips would go on for ever, headers and all. So the connection itself is given an end.
    int64_t left = end - esp_timer_get_time();
    const esp_timer_create_args_t t = {.callback = hang_up, .arg = (void *)(intptr_t)esp_http_client_get_socket(h), .name = "post"};
    if (e == ESP_OK) e = left > 0 ? esp_timer_create(&t, &limit) : ESP_ERR_TIMEOUT;
    if (e == ESP_OK) e = esp_timer_start_once(limit, left);
    if (e == ESP_OK && esp_http_client_write(h, (char *)buf, len) == (int)len && esp_http_client_fetch_headers(h) >= 0) {
        int n = esp_http_client_read_response(h, (char *)buf, cap);
        if (n >= 0 && esp_http_client_is_complete_data_received(h)) {
            *got = n;
            status = esp_http_client_get_status_code(h);
        }
    }
    if (limit) {
        esp_timer_stop_blocking(limit, portMAX_DELAY);   // before the connection's number can be another one's
        esp_timer_delete(limit);
    }
    if (esp_timer_get_time() >= end) status = *got = 0, e = ESP_ERR_TIMEOUT;   // hung up on, which can look like the end of an answer
    if (!status) ESP_LOGW(TAG, "no answer from the controller (%s)", esp_err_to_name(e));
    esp_http_client_cleanup(h);
    return status;
}
