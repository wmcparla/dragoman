#pragma once
typedef void *SemaphoreHandle_t;
#define xSemaphoreCreateMutex() ((void *)1)
#define xSemaphoreTake(s, t) ((void)(s))
#define xSemaphoreGive(s) ((void)(s))
