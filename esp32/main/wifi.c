#include <string.h>
#include <time.h>

#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "sdkconfig.h"
#include "wifi.h"

static const char *TAG = "net";
static esp_netif_t *netif;
static volatile bool up;
static esp_timer_handle_t again;

static void reconnect(void *arg) { esp_wifi_connect(); }

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        wifi_ap_record_t ap;
        int rssi = esp_wifi_sta_get_ap_info(&ap) == ESP_OK ? ap.rssi : 0;
        ESP_LOGI(TAG, "connected, " IPSTR ", signal %d dBm", IP2STR(&((ip_event_got_ip_t *)data)->ip_info.ip), rssi);
        up = true;
    } else if (id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (id == WIFI_EVENT_STA_DISCONNECTED) {
        ESP_LOGW(TAG, "not connected (reason %d), trying again in 5 s", ((wifi_event_sta_disconnected_t *)data)->reason);
        up = false;
        esp_timer_stop(again);
        esp_timer_start_once(again, 5000000);
    }
}

bool wifi_address(char ip[16], char mask[16], char gateway[16])
{
    esp_netif_ip_info_t i;
    if (!up || esp_netif_get_ip_info(netif, &i) != ESP_OK || !i.ip.addr) return false;
    esp_ip4addr_ntoa(&i.ip, ip, 16);
    esp_ip4addr_ntoa(&i.netmask, mask, 16);
    esp_ip4addr_ntoa(&i.gw, gateway, 16);
    return true;
}

bool wifi_ip(uint8_t ip[4])
{
    esp_netif_ip_info_t i;
    if (!up || esp_netif_get_ip_info(netif, &i) != ESP_OK || !i.ip.addr) return false;
    memcpy(ip, &i.ip.addr, 4);
    return true;
}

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
    esp_http_client_config_t c = {.url = url, .method = HTTP_METHOD_POST, .timeout_ms = 10000, .disable_auto_redirect = true, .event_handler = on_http,
                                  .user_data = now, .user_agent = "AirControl Agent v1.0"};
    esp_http_client_handle_t h = esp_http_client_init(&c);
    int status = 0;
    *got = 0;
    if (!h) return 0;
    esp_http_client_set_header(h, "Content-Type", "application/x-binary");
    esp_err_t e = esp_http_client_open(h, len);
    if (e == ESP_OK && esp_http_client_write(h, (char *)buf, len) == (int)len && esp_http_client_fetch_headers(h) >= 0) {
        int n = esp_http_client_read_response(h, (char *)buf, cap);
        if (n >= 0 && esp_http_client_is_complete_data_received(h)) {
            *got = n;
            status = esp_http_client_get_status_code(h);
        }
    }
    if (!status) ESP_LOGW(TAG, "no answer from the controller (%s)", esp_err_to_name(e));
    esp_http_client_cleanup(h);
    return status;
}

void wifi_start(const char *ssid, const char *password)
{
    wifi_config_t w = {.sta = {.threshold.authmode = WIFI_AUTH_WPA2_PSK, .pmf_cfg.capable = true, .sae_pwe_h2e = WPA3_SAE_PWE_BOTH}};
    memcpy(w.sta.ssid, ssid, strnlen(ssid, sizeof w.sta.ssid));
    memcpy(w.sta.password, password, strnlen(password, sizeof w.sta.password));
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    netif = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(netif, CONFIG_DRAGOMAN_HOSTNAME);
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_timer_create(&(esp_timer_create_args_t){.callback = reconnect, .name = "wifi"}, &again));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_event, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &w));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_MIN_MODEM));   // the radio sleeps between beacons
    ESP_ERROR_CHECK(esp_wifi_set_max_tx_power(CONFIG_DRAGOMAN_TX_DBM * 4));
    ESP_LOGI(TAG, "network \"%s\"", ssid);
}
