#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>

#include "agent.h"
#include "driver/gpio.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "esp_rom_sys.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#include "packet.h"
#include "sdkconfig.h"
#include "wifi.h"

static const char *TAG = "main";
#define BUF_SIZE (44 * 1024)           // one packet: ours is up to about 20 KB, the controller's config the larger one
#define OUT_SIZE (24 * 1024)

static int pin_sda, pin_scl;
static sw_state_t sw;
static memory_t memory;
static agent_t agent;
static struct { char ssid[33], password[65], url[URL_MAX]; uint8_t uplink, apply; } settings;

void random_bytes(void *out, size_t n) { esp_fill_random(out, n); }
void pause_ms(int ms) { vTaskDelay(pdMS_TO_TICKS(ms)); }

// The bus: open-drain, about 20 kHz (at 50 kHz a read failed over the clip).
static void half(void) { esp_rom_delay_us(25); }
static void sda(int v) { gpio_set_level(pin_sda, v); }
static void scl(int v) { gpio_set_level(pin_scl, v); half(); }

static int clock_bit(int v)
{
    sda(v);
    half();
    scl(1);
    int in = gpio_get_level(pin_sda);
    scl(0);
    return in;
}

static bool send(uint8_t b)            // true: acknowledged
{
    for (int i = 7; i >= 0; i--) clock_bit(b >> i & 1);
    return !clock_bit(1);
}

static uint8_t receive(bool more)
{
    uint8_t b = 0;
    for (int i = 0; i < 8; i++) b = b << 1 | clock_bit(1);
    clock_bit(!more);
    return b;
}

static void begin(void) { sda(1); scl(1); sda(0); half(); scl(0); }
static void end(void) { sda(0); half(); scl(1); sda(1); half(); }

bool bus_init(int data, int clk)
{
    pin_sda = data, pin_scl = clk;
    gpio_config_t c = {.pin_bit_mask = 1ULL << data | 1ULL << clk, .mode = GPIO_MODE_INPUT_OUTPUT_OD, .pull_up_en = GPIO_PULLUP_ENABLE};
    gpio_set_level(data, 1);
    gpio_set_level(clk, 1);
    if (gpio_config(&c) != ESP_OK) return false;
    vTaskDelay(pdMS_TO_TICKS(10));
    return gpio_get_level(data) && gpio_get_level(clk);   // both rest high while the switch has power
}

bool bus_read(uint16_t reg, uint16_t *v)
{
    begin();
    bool ok = send(0xB9) & send(reg) & send(reg >> 8);
    uint8_t lo = receive(true), hi = receive(false);
    end();
    *v = lo | hi << 8;
    return ok;
}

bool bus_write(uint16_t reg, uint16_t v)
{
    begin();
    bool ok = send(0xB8) & send(reg) & send(reg >> 8) & send(v) & send(v >> 8);
    end();
    return ok;
}

static bool settings_load(void)        // what tools/setup.py wrote
{
    nvs_handle_t h;
    size_t a = sizeof settings.ssid, b = sizeof settings.password, c = sizeof settings.url;
    if (nvs_flash_init_partition("settings") != ESP_OK || nvs_open_from_partition("settings", "settings", NVS_READONLY, &h) != ESP_OK) return false;
    bool ok = nvs_get_str(h, "ssid", settings.ssid, &a) == ESP_OK && nvs_get_str(h, "password", settings.password, &b) == ESP_OK &&
              nvs_get_str(h, "url", settings.url, &c) == ESP_OK && nvs_get_u8(h, "uplink", &settings.uplink) == ESP_OK;
    if (nvs_get_u8(h, "apply", &settings.apply) != ESP_OK) settings.apply = 0;
    nvs_close(h);
    return ok && settings.ssid[0] && settings.uplink >= 1 && settings.uplink <= SW_PORTS;
}

static bool load(const char *name, void *to, size_t size)
{
    nvs_handle_t h;
    size_t n = size;
    if (nvs_open("dragoman", NVS_READONLY, &h) != ESP_OK) return false;
    bool ok = nvs_get_blob(h, name, to, &n) == ESP_OK && n == size;
    nvs_close(h);
    return ok;
}

static bool save(const char *name, const void *from, size_t size)
{
    nvs_handle_t h;
    esp_err_t e = nvs_open("dragoman", NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_set_blob(h, name, from, size);
        if (e == ESP_OK) e = nvs_commit(h);
        nvs_close(h);
    }
    if (e != ESP_OK) ESP_LOGE(TAG, "%s not saved: %s", name, esp_err_to_name(e));
    return e == ESP_OK;
}

static void state_load(void)
{
    if (!load("state", &agent.s, sizeof agent.s) || !agent_state_ok(&agent.s)) agent_reset(&agent);
    else if (!load("config", &agent.c, sizeof agent.c)) memset(&agent.c, 0, sizeof agent.c);
    agent_start(&agent);
}

static void state_save(void)           // the config first: a state that names a version must not be older than the config it names
{
    if (agent.store_dirty && save("config", &agent.c, sizeof agent.c)) agent.store_dirty = false;
    if (agent.dirty && save("state", &agent.s, sizeof agent.s)) agent.dirty = false;
}

static int inform(uint8_t *buf, device_t *d)
{
    json_t j;
    js_init(&j, (char *)buf + PKT_HEADER, OUT_SIZE);
    if (!payload(&j, &agent, d, &sw, &memory)) {
        ESP_LOGE(TAG, "status does not fit");
        return 10;
    }
    char key[33];
    strcpy(key, agent.s.key);
    size_t len = pkt_seal(buf, BUF_SIZE, j.len, d->mac, key), got = 0;
    int64_t now = 0;
    int status = len ? wifi_post(agent.s.url, buf, len, BUF_SIZE - 1, &got, &now) : 0;
    if (now) settimeofday(&(struct timeval){.tv_sec = now}, NULL);
    ESP_LOGI(TAG, "inform %u bytes, HTTP %d, %u back, adopted %d, cfgversion %s, bus retries %u, heap %u", (unsigned)len, status, (unsigned)got,
             agent.s.adopted, agent.s.cfgversion, sw_retries(), (unsigned)esp_get_minimum_free_heap_size());
    if (status != 200 || !got) return 10;   // 404: waiting to be adopted
    if (pkt_open(buf, BUF_SIZE, got, d->mac, key) < 0) {
        ESP_LOGW(TAG, "answer refused: not sealed with this device's key");
        return 10;
    }
    int wait = agent_handle(&agent, (char *)buf + PKT_HEADER);
    state_save();
    if (agent.restart) {
        ESP_LOGI(TAG, "restart asked for");
        sw_restart();
        esp_restart();
    }
    return wait;
}

void app_main(void)
{
    static char boot_id[37], token[33];
    uint8_t r[32];
    esp_err_t e = nvs_flash_init();
    if (e == ESP_ERR_NVS_NO_FREE_PAGES || e == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        e = nvs_flash_init();
    }
    ESP_ERROR_CHECK(e);
    while (!settings_load()) {
        ESP_LOGE(TAG, "no settings: run tools/setup.py");
        vTaskDelay(pdMS_TO_TICKS(10000));
    }
    agent.home_url = settings.url;
    agent.apply = settings.apply;
    agent.uplink = settings.uplink;
    wifi_start(settings.ssid, settings.password);
    state_load();
    uint8_t *buf = heap_caps_malloc(BUF_SIZE, MALLOC_CAP_8BIT);
    ESP_ERROR_CHECK(buf ? ESP_OK : ESP_ERR_NO_MEM);
    random_bytes(r, sizeof r);
    snprintf(boot_id, sizeof boot_id, "%02x%02x%02x%02x-%02x%02x-4%x%02x-8%x%02x-%02x%02x%02x%02x%02x%02x", r[0], r[1], r[2], r[3], r[4], r[5], r[6] & 15, r[7],
             r[8] & 15, r[9], r[10], r[11], r[12], r[13], r[14], r[15]);
    for (int i = 0; i < 16; i++) snprintf(token + 2 * i, 3, "%02X", r[16 + i]);
    static char ip[16], mask[16], gateway[16];
    device_t d = {.hostname = CONFIG_DRAGOMAN_HOSTNAME, .netmask = mask, .gateway = gateway,
                  .boot_id = boot_id, .guest_token = token, .uplink = settings.uplink};
    ESP_ERROR_CHECK(esp_read_mac(d.mac, ESP_MAC_WIFI_STA));
    ESP_ERROR_CHECK(esp_task_wdt_add(NULL));   // a hang of a minute restarts the board; the switch carries on by itself
    bool found = false, blinking = false;
    for (;;) {
        // A switch that does not answer is not reported at all: the controller then shows it as disconnected, which is right.
        int wait = 10;
        if (!found && !(found = sw_init(CONFIG_DRAGOMAN_SDA, CONFIG_DRAGOMAN_SCL))) {
            ESP_LOGW(TAG, "no RTL8370B answers: is the switch powered and the clip on?");
        } else if (!agent_apply(&agent)) { // before anything else: a switch that lost power runs open until it has its config back
            found = false;
            wait = 2;
        } else if (!sw_read(&sw)) {
            ESP_LOGW(TAG, "switch not read");
            found = false;
            wait = 2;
        } else if (!wifi_address(ip, mask, gateway)) {
            ESP_LOGW(TAG, "no network yet");
            wait = 2;
        } else {
            d.ip = agent.s.adopted ? ip : CONFIG_DRAGOMAN_STANDIN_IP;
            struct timeval tv;
            gettimeofday(&tv, NULL);
            d.uptime = esp_timer_get_time() / 1000000;
            d.now = tv.tv_sec > 1700000000 ? tv.tv_sec : 0;
            d.mem_total = heap_caps_get_total_size(MALLOC_CAP_8BIT);
            d.mem_used = d.mem_total - heap_caps_get_free_size(MALLOC_CAP_8BIT);
            memory_update(&memory, &sw, d.uptime);
            state_save();
            if (agent.apply && agent.locating != blinking) sw_blink(blinking = agent.locating);
            wait = inform(buf, &d);
        }
        for (; wait > 0; wait--) {
            esp_task_wdt_reset();
            if (agent.apply && wait % 5 == 0 && found && !agent_apply(&agent)) found = false;   // so a power cut is made good in seconds
            vTaskDelay(pdMS_TO_TICKS(1000));
        }
    }
}
