// The settings a controller pushes (system_cfg), as far as this switch has them. docs/protocol.md, "Config".
#pragma once
#include <stdbool.h>
#include <stdint.h>

#include "rtl8370.h"
#include "stp.h"

#define CFG_VLANS 32

enum { STORM_BROADCAST, STORM_MULTICAST, STORM_UNICAST, STORM_KINDS };

typedef struct {
    bool enabled, isolated;
    uint16_t native;                   // the VLAN of untagged frames; 0: they are dropped
    uint16_t speed;                    // Mbit/s it is held to; 0: negotiated
    bool half;                         // with `speed`: half duplex
    int8_t mirror;                     // the port whose traffic is copied to this one, from 0; -1: none
    uint32_t egress;                   // kbit/s; 0: no limit
    uint32_t storm[STORM_KINDS];       // frames a second; 0: no limit
    bool tree, guard;                  // takes part in spanning tree; BPDU guard
    uint8_t edge;                      // stp_edge_t
} port_cfg_t;

typedef struct config {
    port_cfg_t port[SW_PORTS];
    struct { uint16_t id; uint8_t members, untagged; } vlan[CFG_VLANS];   // a bit for each port
    bool stp;                          // spanning tree
    uint16_t priority;                 // and this switch's in it
    uint8_t vlans;                     // 0: the switch does not look at VLANs
} config_t;

// NULL, or why the config is not taken. `uplink` is the front port that leads to the network: a config that would cut it off is refused.
const char *config_parse(config_t *c, const char *text, int uplink);
