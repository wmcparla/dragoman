#pragma once
void vTaskDelay(int ticks);
int xTaskCreate(void (*f)(void *), const char *name, int stack, void *arg, int priority, void *handle);
void vTaskDelete(void *task);
