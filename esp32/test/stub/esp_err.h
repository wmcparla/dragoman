#pragma once
#include <stdio.h>
#include <stdlib.h>
typedef int esp_err_t;
enum { ESP_OK, ESP_FAIL = -1, ESP_ERR_NO_MEM = 0x101, ESP_ERR_INVALID_ARG, ESP_ERR_INVALID_STATE, ESP_ERR_NOT_FOUND = 0x105, ESP_ERR_NOT_SUPPORTED, ESP_ERR_TIMEOUT };
#define ESP_ERROR_CHECK(e) ((void)(e))
#define esp_err_to_name(e) ((void)(e), "")
