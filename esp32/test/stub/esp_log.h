#pragma once
#define ESP_LOGI(t, ...) ((void)t)
#define ESP_LOGW(t, ...) ((void)t)
#define ESP_LOGE(t, ...) ((void)t)
#define ESP_LOGD(t, ...) ((void)t)
#define ESP_LOG_LEVEL(l, t, ...) ((void)l, (void)t)
typedef enum { ESP_LOG_WARN = 2, ESP_LOG_DEBUG = 4 } esp_log_level_t;
