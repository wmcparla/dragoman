// What keeps the switch adopted (docs/protocol.md, "Adoption" and "Lifecycle"), and the status it sends.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#include "json_out.h"
#include "rtl8370.h"

#define URL_MAX 128

typedef struct {                       // kept over a restart
    uint32_t layout;                   // STATE_LAYOUT
    bool adopted;
    char key[33], cfgversion[40], url[URL_MAX];
    int64_t last_answer;               // the controller's clock in the newest answer taken: an older one is a recording
} agent_state_t;
#define STATE_LAYOUT 1

typedef struct {
    agent_state_t s;
    bool dirty;                        // s has changed and is to be saved
    bool locating;
    const char *home_url;              // where a forgotten device goes back to
} agent_t;

typedef struct {
    uint8_t mac[6];
    const char *hostname, *ip, *netmask, *gateway, *boot_id, *guest_token;
    int uplink;                        // front port, 1 to 8
    int64_t uptime, now;               // seconds; now is 0 while the time is not known
    uint32_t mem_total, mem_used;
} device_t;

typedef struct {                       // what the switch does not keep itself
    bool was_up[SW_PORTS], seen;
    uint32_t link_downs[SW_PORTS];
    struct { sw_mac_t id; int64_t since; } learned[SW_MACS];
    int n;
} memory_t;

void agent_reset(agent_t *a);          // not adopted, default key
bool agent_state_ok(const agent_state_t *s);
int agent_handle(agent_t *a, const char *json);   // acts on one answer; returns the seconds to the next inform
void memory_update(memory_t *m, const sw_state_t *sw, int64_t uptime);
bool payload(json_t *j, const agent_t *a, const device_t *d, const sw_state_t *sw, const memory_t *m);
