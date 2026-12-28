// What keeps the switch adopted (docs/protocol.md, "Adoption" and "Lifecycle"), and the status it sends.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#include "config.h"
#include "json_out.h"
#include "rtl8370.h"
#include "tree.h"

#define URL_MAX 128

typedef struct {                       // kept over a restart
    uint32_t layout;                   // STATE_LAYOUT
    bool adopted;
    char key[33], cfgversion[40], url[URL_MAX];
    int64_t last_answer;               // the controller's clock in the newest answer taken: an older one is a recording
} agent_state_t;
#define STATE_LAYOUT 1

// The config the switch is kept on, over a restart as well.
typedef struct {
    uint32_t layout;                   // STORE_LAYOUT
    bool applying;                     // what the setting was when the last config came
    bool have;                         // `want` is there
    config_t want;
    uint16_t table[2 * CFG_VLANS + 1]; // the VLANs that may be in the chip's table, 0 at the end
} agent_store_t;
#define STORE_LAYOUT 3             // another one: the config is asked for again, with what has come to be offered since

typedef struct {
    agent_state_t s;
    agent_store_t c;
    bool dirty, store_dirty;           // s or c has changed and is to be saved
    bool apply;                        // the setting: configs are applied. Without it nothing is claimed and nothing changed.
    int uplink;                        // front port, 1 to 8
    char owed[40];                     // the cfgversion of a config that is not on the switch (yet); empty: none
    bool ready;                        // that config is c.want: once it is on the switch, it is reported
    const char *error;                 // why it is not on the switch, for the controller
    unsigned checks;
    bool unknown;                      // what the chip holds is not known: it is to start anew before the first config
    bool restart;                      // the controller asked for one
    char version[24];                  // the firmware version UniFi is told: the last one it asked to install. Empty: the one built in
    bool renew;                        // it has just changed: to be saved, and the board starts again, as after an update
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

void agent_reset(agent_t *a);          // not adopted, default key, no config
void agent_start(agent_t *a);          // once the setting and what was saved are in
bool agent_apply(agent_t *a);          // puts the config on the switch, or back on it. False: it did not take it; to be tried again.
bool agent_state_ok(const agent_state_t *s);
int agent_handle(agent_t *a, const char *json);   // acts on one answer; returns the seconds to the next inform
void memory_update(memory_t *m, const sw_state_t *sw, int64_t uptime);
bool payload(json_t *j, const agent_t *a, const device_t *d, const sw_state_t *sw, const memory_t *m, const tree_t *t, uint8_t open);   // open: door_open()
