#include "watch.h"

#include <stdio.h>

#include "sdkconfig.h"
#include "stp.h"

void watch_line(char *to, size_t size, const tree_t *t, long seconds)
{
    static const char *const states[] = {"shut", "learning", "open"}, *const roles[] = {"disabled", "root", "designated", "alternate", "backup"}, *const why[] = {"", " LOOP", " TRIPPED"};
    int n = snprintf(to, size, "%ld s, tree %s, taken %u", seconds, t->on ? "on" : "off", t->taken);
    for (int p = 0; p < SW_PORTS && n < (int)size; p++)
        if (t->on && (t->role[p] != ROLE_DISABLED || t->shut[p] || t->heard[p] || t->came[p]))
            n += snprintf(to + n, size - n, " | port %d %s %s%s%s%s, came %u, heard %lu", p + 1, roles[t->role[p]], states[t->state[p]], t->edge[p] ? " edge" : "", t->guard[p] ? " guard" : "", why[t->shut[p]], t->came[p],
                          (unsigned long)t->heard[p]);
    if (n < (int)size) snprintf(to + n, size - n, "\n");
}

#if CONFIG_DRAGOMAN_WATCH
#include <string.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"

static void run(void *arg)
{
    struct sockaddr_in me = {.sin_family = AF_INET, .sin_port = htons(3233), .sin_addr.s_addr = htonl(INADDR_ANY)};
    int l = socket(AF_INET, SOCK_STREAM, 0);
    if (l < 0 || bind(l, (struct sockaddr *)&me, sizeof me) || listen(l, 1)) {
        ESP_LOGE("watch", "cannot listen");
        vTaskDelete(NULL);
    }
    for (;;) {
        int s = accept(l, NULL, NULL);
        static char line[1024];
        static tree_t t;
        do {
            vTaskDelay(pdMS_TO_TICKS(1000));
            tree_read(&t);
            watch_line(line, sizeof line, &t, esp_timer_get_time() / 1000000);
        } while (s >= 0 && send(s, line, strlen(line), 0) > 0);
        if (s >= 0) close(s);
    }
}

void watch_start(void) { ESP_ERROR_CHECK(xTaskCreate(run, "watch", 4096, NULL, 2, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM); }
#else
void watch_start(void) {}
#endif
