#include "door.h"

#include <errno.h>
#include <stdio.h>
#include <string.h>

#include "access.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "wifi.h"

static const char *TAG = "door";
enum { STEP_MS = 250, LOOK_MS = 500 };

static SemaphoreHandle_t lock;         // over all of this
static access_t a;
static config_t base;                  // as the controller sent it
static bool have;
static config_t there;                 // as it is on the chip, with the ports in the networks their devices belong in
static int placed[SW_PORTS];           // where that has them: access_vlan()
static int sock[ACCESS_ASKS];
static uint8_t was_in[SW_PORTS][ACCESS_HOSTS][6];    // who was let in when the port was looked at last
enum { LIST = 2 * ACCESS_HOSTS };      // addresses read from a port at most, twice its devices: one can stand there once for each network

static int64_t clock_ms(void) { return esp_timer_get_time() / 1000 + 1; }

static void send_ask(void *arg, int slot, int server, const uint8_t *b, size_t len)
{
    if (sock[slot] >= 0) close(sock[slot]);   // each question from a port of its own: one more thing a forger has to guess
    sock[slot] = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock[slot] < 0) return;               // as if nobody answered
    struct sockaddr_in to = {.sin_family = AF_INET, .sin_port = htons(a.c.server[server].port)};
    memcpy(&to.sin_addr, a.c.server[server].ip, 4);
    if (connect(sock[slot], (struct sockaddr *)&to, sizeof to) || send(sock[slot], b, len, 0) < 0) ESP_LOGW(TAG, "question not sent: %s", strerror(errno));
}

static uint8_t receive(int64_t now)     // the ports that the servers have said something about
{
    uint8_t ports = 0;
    static uint8_t b[RADIUS_MAX + 1];
    for (int i = 0; i < ACCESS_ASKS; i++) {
        for (int turns = 0; turns < 8 && sock[i] >= 0; turns++) {
            int n = recv(sock[i], b, sizeof b, MSG_DONTWAIT);
            if (n <= 0) break;
            access_packet(&a, i, b, n, now);
        }
        if (sock[i] >= 0 && !a.ask[i].busy) {
            close(sock[i]);
            sock[i] = -1;
            ports |= 1 << a.ask[i].port;
        }
    }
    return ports;
}

static int put(const uint16_t *known)  // the config and the ports' places on the chip
{
    static config_t c;
    c = base;
    access_place(&a, &c);
    int n = sw_apply(&c, known);
    for (int p = 0; p < SW_PORTS && n >= 0; p++) placed[p] = access_vlan(&a, p);
    if (n >= 0) there = c;
    return n;
}

static bool move(int port)
{
    static config_t c;
    c = base;
    access_place(&a, &c);
    for (int p = 0; p < SW_PORTS; p++) {      // this port alone; the others have their turn
        int bit = 1 << p;
        if (p == port) continue;
        c.port[p].native = there.port[p].native, c.port[p].access = there.port[p].access;
        for (int i = 0; i < c.vlans; i++) {
            c.vlan[i].members = (c.vlan[i].members & ~bit) | (there.vlan[i].members & bit);
            c.vlan[i].untagged = (c.vlan[i].untagged & ~bit) | (there.vlan[i].untagged & bit);
        }
    }
    if (!sw_move(&c, &there, port)) {
        put(NULL);                            // half done: nobody knows what is there
        return false;
    }
    there = c;
    placed[port] = access_vlan(&a, port);
    return true;
}

// Who was let in before this board restarted still is, in the chip. A port that hears such a device stays as it is until the server has been asked.
static void adopt(void)
{
    static sw_seen_t seen[LIST];
    for (int p = 0; p < SW_PORTS; p++) {
        if (base.port[p].access != ACCESS_BY_MAC || !sw_guarded(p)) continue;
        int n = sw_seen(p, seen, LIST);
        for (int i = 0; i < n; i++) {
            if (!seen[i].in) continue;
            int vlan = base.vlans ? seen[i].vlan : 0;
            for (int k = 0; k < base.vlans; k++) if (base.vlan[k].id == vlan && base.vlan[k].members >> p & 1) vlan = 0;   // one of the port's own
            access_adopt(&a, p, seen[i].mac, vlan, clock_ms());
        }
        if (n == LIST) sw_forget(p);          // there may be more who are marked; keep() puts back those who stay
    }
}

int door_apply(const config_t *c, const uint16_t *known)
{
    xSemaphoreTake(lock, portMAX_DELAY);
    bool first = !have;
    base = *c;
    have = true;
    access_config(&a, c, clock_ms());
    if (first) adopt();
    int n = put(known);
    xSemaphoreGive(lock);
    return n;
}

uint8_t door_open(void)
{
    uint8_t v = 0;
    xSemaphoreTake(lock, portMAX_DELAY);
    for (int p = 0; p < SW_PORTS; p++) if (!have || access_authorized(&a, p)) v |= 1 << p;
    xSemaphoreGive(lock);
    return v;
}

// Marks the addresses on the port as access.c has them. First with `in` false: who has to go goes before the port changes its network.
static bool marks(int port, const sw_seen_t *seen, int n, bool in)
{
    bool done = true;
    for (int i = 0; i < n; i++) if (seen[i].in != in && access_in(&a, port, seen[i].mac) == in) done &= sw_let(port, seen[i].mac, seen[i].vlan, in, seen[i].age);
    return done;
}

// Whoever was in and no longer is loses the mark, also where the list was too short to show it: a device can fill the list with made-up addresses. The port's addresses are
// all forgotten then, and keep() puts back those who are in.
static bool put_out(int port, sw_seen_t *seen, int *n)
{
    static const uint8_t nobody[6];
    bool gone = false;
    if (!marks(port, seen, *n, false)) return false;
    for (int i = 0; i < ACCESS_HOSTS; i++) gone |= memcmp(was_in[port][i], nobody, 6) && !access_in(&a, port, was_in[port][i]);
    if (gone && *n == LIST) {
        if (!sw_forget(port)) return false;
        *n = 0;
    }
    for (int i = 0; i < ACCESS_HOSTS; i++) memcpy(was_in[port][i], access_in(&a, port, a.host[port][i].mac) ? a.host[port][i].mac : nobody, 6);
    return true;
}

// The chip forgets a device that is silent for five minutes, and with it the mark: the first it says after that would be lost. So its entry is kept, at an age that does not
// count as heard.
static void keep(int port, const sw_seen_t *seen, int n)
{
    int vlan = placed[port] ? placed[port] : base.vlans ? base.port[port].native : 1;
    for (int i = 0; i < ACCESS_HOSTS && vlan > 0; i++) {
        const host_t *h = &a.host[port][i];
        bool good = !access_in(&a, port, h->mac);
        for (int k = 0; k < n; k++) if (seen[k].vlan == vlan && seen[k].age >= AGE_KEPT && !memcmp(seen[k].mac, h->mac, 6)) good = true;
        if (!good) sw_let(port, h->mac, vlan, true, AGE_KEPT);
    }
}

static void look(int p, int64_t now)
{
    static sw_seen_t seen[LIST];
    bool lost;
    if (base.port[p].access != ACCESS_BY_MAC) return;
    int up = sw_link(p, &lost), n = 0;
    if (up < 0) return;                               // not read; nothing changes
    if ((lost || !up) && a.up[p]) {                   // whoever is there now need not be who was let in
        sw_forget(p);
        access_link(&a, p, false);
    }
    access_link(&a, p, up);
    if (up && (n = sw_seen(p, seen, LIST)) < 0) return;
    for (int i = 0; i < n; i++) if (seen[i].age >= AGE_LATELY) access_seen(&a, p, seen[i].mac, now);
    if (!put_out(p, seen, &n)) return;                // the next look tries again
    if (access_vlan(&a, p) == placed[p]) {
        marks(p, seen, n, true);
        if (up) keep(p, seen, n);
    } else if (move(p) && placed[p] >= 0) {           // or else the port is not where it should be: nobody is let in, and the next look tries again
        // In its new network the chip has not heard the port's devices yet. The port's own network, unless it is in another one.
        int vlan = placed[p] ? placed[p] : base.vlans ? base.port[p].native : 1;
        for (int i = 0; i < n && vlan; i++) if (access_in(&a, p, seen[i].mac)) sw_let(p, seen[i].mac, vlan, true, AGE_HEARD);
    }
}

static void run(void *arg)
{
    int64_t next = 0;
    for (;; vTaskDelay(pdMS_TO_TICKS(STEP_MS))) {
        xSemaphoreTake(lock, portMAX_DELAY);
        int64_t now = clock_ms();
        if (have && base.dot1x) {
            uint8_t ip[4];
            uint8_t said = receive(now);
            access_run(&a, now, wifi_ip(ip) ? ip : NULL);
            for (int p = 0; p < SW_PORTS; p++) if (said >> p & 1 || now >= next) look(p, now);
            if (now >= next) {
                int64_t took = clock_ms() - now;
                next = now + took + (took > LOOK_MS ? took : LOOK_MS);   // half the time at most: others need the wires too
            }
        }
        xSemaphoreGive(lock);
    }
}

void door_start(const uint8_t mac[6], const char *name)
{
    memcpy(a.own, mac, 6);
    snprintf(a.name, sizeof a.name, "%s", name);
    a.send = send_ask;
    a.random = esp_fill_random;
    for (int i = 0; i < ACCESS_ASKS; i++) sock[i] = -1;
    lock = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(lock && xTaskCreate(run, "door", 6144, NULL, 4, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}
