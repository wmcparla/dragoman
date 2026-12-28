#pragma once
#include "esp_err.h"
#define unlikely(x) (x)
#define ESP_RETURN_ON_FALSE(a, e, ...) do { if (!(a)) return e; } while (0)
#define ESP_GOTO_ON_FALSE(a, e, to, ...) do { if (!(a)) { ret = e; goto to; } } while (0)
#define ESP_GOTO_ON_ERROR(a, to, ...) do { if ((ret = (a)) != ESP_OK) goto to; } while (0)
