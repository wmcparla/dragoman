#include "tree.h"

#include <string.h>

#include "carrier_code.h"
#include "config.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "lldp.h"
#include "stp.h"

bool bus_read(uint16_t reg, uint16_t *value);
bool bus_write(uint16_t reg, uint16_t value);
void bus_lock(void);                   // this task's transfers are short and have to be in time: it does not queue again for each of them
void bus_unlock(void);

static const char *TAG = "tree";
enum {
    R_RMA = 0x0800, R_STATES = 0x0A00, R_FORGET = 0x0A36, R_CPU_PORTS = 0x1219, R_CPU = 0x121A, R_POWER = 0x130C, R_PORT10_LINK = 0x131C, R_RESET = 0x1322, R_CODE = 0x1336,
    R_LINK = 0x1352, R_CODE_AT = 0xE000,
};
// The mailbox, as in carrier.c
enum { BEAT, COUNTS, IN_SEQ, IN_ACK, IN, OUT_SEQ = IN + 18, OUT_ACK, OUT_PORTS, OUT_FLAGS, OUT = OUT_FLAGS + 4 };
enum { MARK = 0xA6, LLDP = 0x8000 };   // the program that is loaded here; one that the firmware before left running has another mark and is replaced
enum { STEP_MS = 100, SILENT_MS = 3000, LLDP_MS = 30000 };

static SemaphoreHandle_t lock;         // over want, wanted and shown
static struct { bool stp; uint16_t priority; struct { bool on, guard; uint8_t edge; } port[SW_PORTS]; } want, have;
static tree_t shown;
static uint8_t mac[6];
static stp_t stp;
static bool failed;

// --- the chip: single registers only, so that this task and the main one can share the bus (main.c locks each transfer) ----------------------------------------

static void wr(uint16_t reg, uint16_t v)
{
    for (int i = 0; i < 6; i++) if (bus_write(reg, v)) return;
    failed = true;
}

static uint16_t rd(uint16_t reg)       // until two readings agree
{
    uint16_t a = 0, b = 0;
    bool had = false;
    for (int i = 0; i < 8; i++) {
        if (!bus_read(reg, &b)) continue;
        if (had && a == b) return a;
        a = b, had = true;
    }
    failed = true;
    return 0;
}

static void bits(uint16_t reg, uint16_t mask, uint16_t v) { wr(reg, (rd(reg) & ~mask) | v); }
static uint16_t box(int i) { return (i / 7 << 5) + 3 + i % 7; }

static bool load(void)
{
    ESP_LOGI(TAG, "loading %u bytes into the switch chip", (unsigned)sizeof CARRIER);
    failed = false;
    bits(R_RESET, 0x0010, 0x0010);     // its processor held, on, and its memory open to us
    bits(R_POWER, 0x0020, 0x0020);
    bits(R_CODE, 0x000E, 0x0002);
    for (unsigned i = 0; i < sizeof CARRIER && !failed; i++) wr(R_CODE_AT + i, CARRIER[i]);
    for (unsigned i = 0; i < sizeof CARRIER && !failed; i++) {
        uint16_t v;                    // one reading is enough while it is the right one
        if (bus_read(R_CODE_AT + i, &v) && (v & 0xFF) == CARRIER[i]) continue;
        if ((rd(R_CODE_AT + i) & 0xFF) == CARRIER[i]) continue;
        ESP_LOGW(TAG, "byte %u came out wrong", i);
        return false;
    }
    bits(R_CODE, 0x0002, 0);
    bits(R_RESET, 0x0010, 0);
    return !failed;
}

static bool alive(void)
{
    uint16_t a = rd(box(BEAT));
    if (a >> 8 != MARK) return false;
    for (int i = 0; i < 20; i++) {
        vTaskDelay(pdMS_TO_TICKS(50));
        uint16_t b = rd(box(BEAT));
        if (b >> 8 != MARK) return false;
        if (a != b) return true;
    }
    return false;
}

static void trap(void)
{
    wr(R_CPU_PORTS, 1 << 10);          // its processor is port 10
    wr(R_CPU, 1 << 10 | 2 << 3 | 1);   // what goes there says where it came from
    wr(R_PORT10_LINK, 0x1076);
    bits(R_RMA, 0x0183, 0x0083);       // spanning tree packets go there and nowhere else, whatever VLAN and isolation say
}

// --- packets ------------------------------------------------------------------------------------------------------------------------------------------------

static struct { uint8_t b[BPDU_SIZE]; int len; } out[SW_PORTS];   // the last packet for each port that is still to go
static uint8_t due;

static void send(void *arg, int port, const uint8_t *b, int len)
{
    memcpy(out[port].b, b, BPDU_SIZE);
    out[port].len = len;
    due |= 1 << port;
}

static void post(void)                 // one send for all ports whose packets differ in flags and port number only
{
    while (due && !failed) {
        int first = __builtin_ctz(due);
        uint8_t ports = 0, *f = out[first].b;
        for (int p = first; p < SW_PORTS; p++) {
            const uint8_t *b = out[p].b;
            if (due >> p & 1 && !memcmp(b, f, 4) && !memcmp(b + 5, f + 5, 20) && !memcmp(b + 27, f + 27, BPDU_SIZE - 27)) ports |= 1 << p;
        }
        for (int i = 0; i < 18; i++) wr(box(OUT + i), f[2 * i] << 8 | f[2 * i + 1]);
        for (int i = 0; i < 4; i++) wr(box(OUT_FLAGS + i), out[2 * i].b[4] << 8 | out[2 * i + 1].b[4]);
        wr(box(OUT_PORTS), ports);
        uint16_t n = rd(box(OUT_ACK)) + 1;
        wr(box(OUT_SEQ), n);
        due &= ~ports;
        for (int i = 0; i < 20 && rd(box(OUT_ACK)) != n; i++) vTaskDelay(pdMS_TO_TICKS(5));
    }
}

// UniFi believes the switch at the other end most, and that one knows us by LLDP only.
static void announce(int port)
{
    uint8_t b[LLDP_SIZE];
    lldp_inside(b, mac, port + 1);
    for (int i = 0; i < LLDP_SIZE / 2; i++) wr(box(OUT + i), b[2 * i] << 8 | b[2 * i + 1]);
    wr(box(OUT_PORTS), LLDP | 1 << port);
    uint16_t n = rd(box(OUT_ACK)) + 1;
    wr(box(OUT_SEQ), n);
    for (int i = 0; i < 20 && rd(box(OUT_ACK)) != n; i++) vTaskDelay(pdMS_TO_TICKS(5));
}

static void fetch(uint8_t *seen)
{
    uint16_t s = rd(box(IN_SEQ));
    if (failed || (uint8_t)s == *seen) return;
    uint8_t b[BPDU_SIZE];
    for (int i = 0; i < 18; i++) {
        uint16_t v = rd(box(IN + i));
        b[2 * i] = v >> 8, b[2 * i + 1] = v;
    }
    if (failed) return;
    *seen = s;
    wr(box(IN_ACK), (uint8_t)s);
    if (s >> 8 < SW_PORTS) stp_receive(&stp, s >> 8, b, BPDU_SIZE);
}

// --- the task -----------------------------------------------------------------------------------------------------------------------------------------------

static uint16_t states(void)           // two bits for each port: 1 shut, 2 learning, 3 open
{
    uint16_t v = 0;
    for (int p = 0; p < SW_PORTS; p++) v |= (stp_state(&stp, p) + 1) << 2 * p;
    return v;
}

static void take_ports(void)
{
    stp_priority(&stp, have.priority);
    for (int p = 0; p < SW_PORTS; p++) stp_port(&stp, p, have.port[p].on, have.port[p].edge, have.port[p].guard);
}

static void show(bool on)
{
    tree_t t = {.on = on};
    if (on) {
        for (int p = 0; p < SW_PORTS; p++) {
            const stp_port_t *q = &stp.port[p];
            t.state[p] = stp_state(&stp, p), t.role[p] = q->role, t.edge[p] = q->oper_edge, t.shut[p] = q->tripped ? 2 : q->own_while ? 1 : 0, t.cost[p] = q->cost;
            t.its_port[p] = stp_neighbour(&stp, p, t.beyond[p]);
        }
        memcpy(t.root, stp.root.v, 8);
    }
    xSemaphoreTake(lock, portMAX_DELAY);
    shown = t;
    xSemaphoreGive(lock);
}

static void run(void *arg)
{
    bool on = false;
    uint8_t seen = 0, linked = 0, tell = 0;   // tell: ports whose LLDP frame is to go
    uint16_t set = 0xFFFF, beat = 0;
    int64_t second = 0, beat_at = 0, told = 0;
    for (;; vTaskDelay(pdMS_TO_TICKS(on ? STEP_MS : 500))) {
        xSemaphoreTake(lock, portMAX_DELAY);
        have = want;
        xSemaphoreGive(lock);
        failed = false;
        if (!have.stp) {
            if (on) {
                bits(R_RMA, 0x0180, 0);
                wr(R_STATES, 0xFFFF);
                on = failed;           // again if it did not get through
                if (!on) {
                    ESP_LOGI(TAG, "off");
                    show(false);
                }
            }
            continue;
        }
        int64_t now = esp_timer_get_time() / 1000;
        if (!on) {
            // Shut first: with a loop of cables there, the seconds until the tree stands are the dangerous ones.
            stp_init(&stp, mac, have.priority, send, NULL);
            take_ports();
            due = 0;
            set = states();
            wr(R_STATES, set);
            if (failed) continue;
            chip_lock();
            bool ready = alive() || load();
            chip_unlock();
            if (!ready) continue;
            trap();
            wr(box(IN_ACK), seen = rd(box(IN_SEQ)));
            if (failed) continue;
            on = true;
            linked = tell = 0;
            beat_at = second = now = esp_timer_get_time() / 1000;
            ESP_LOGI(TAG, "on, priority %u", have.priority);
        }
        take_ports();
        bus_lock();
        for (int p = 0; p < SW_PORTS && !failed; p++) {
            uint16_t s = rd(R_LINK + p);
            if (failed) break;
            stp_link(&stp, p, s & 0x10, (const int[]){10, 100, 1000, 0}[s & 3], s & 4);
            if (s & 0x10 && !(linked >> p & 1)) tell |= 1 << p;
            linked = (linked & ~(1 << p)) | (s >> 4 & 1) << p;
        }
        if (now - told >= LLDP_MS) told = now, tell = linked;
        if (!failed) fetch(&seen);
        bus_unlock();
        while (now - second >= 1000) {
            stp_second(&stp);
            second += 1000;
        }
        // The states before the packets: a packet may say that a port is shut.
        bus_lock();
        uint16_t next = states();
        if (next != set || rd(R_STATES) != next) {
            uint16_t both = 0;         // shut what is to be shut before anything is opened
            for (int p = 0; p < 16; p += 2) both |= ((next >> p & 3) < (set >> p & 3) ? next : set) & 3 << p;
            wr(R_STATES, both);
            wr(R_STATES, next);
            if (next != set) ESP_LOGI(TAG, "ports %04x -> %04x, root port %d", set, next, stp.root_port + 1);
            set = next;
        }
        uint8_t forget = 0;
        for (int p = 0; p < SW_PORTS; p++) if (stp.port[p].flush) forget |= 1 << p, stp.port[p].flush = false;
        if (forget) wr(R_FORGET, forget);
        post();
        tell &= linked;
        if (tell && !due && !failed) { // one a turn, and never before spanning tree
            announce(__builtin_ctz(tell));
            if (!failed) tell &= tell - 1;
        }
        uint16_t b = rd(box(BEAT));
        bus_unlock();
        if (b != beat && b >> 8 == MARK) beat = b, beat_at = now;
        if (now - beat_at > SILENT_MS) {
            ESP_LOGW(TAG, "the program in the switch chip is gone; starting again");
            on = false;
        }
        show(on);
    }
}

void tree_start(const uint8_t address[6])
{
    memcpy(mac, address, 6);
    lock = xSemaphoreCreateMutex();
    ESP_ERROR_CHECK(lock && xTaskCreate(run, "tree", 6144, NULL, 6, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM);
}

void tree_config(const config_t *c)
{
    xSemaphoreTake(lock, portMAX_DELAY);
    memset(&want, 0, sizeof want);
    if (c) {
        want.stp = c->stp;
        want.priority = c->priority;
        for (int p = 0; p < SW_PORTS; p++) want.port[p].on = c->port[p].tree, want.port[p].guard = c->port[p].guard, want.port[p].edge = c->port[p].edge;
    }
    xSemaphoreGive(lock);
}

void tree_read(tree_t *t)
{
    xSemaphoreTake(lock, portMAX_DELAY);
    *t = shown;
    xSemaphoreGive(lock);
}
