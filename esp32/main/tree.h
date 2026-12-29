// Spanning tree on the switch: a task of its own that runs stp.c with the packets that carrier/carrier.c passes, inside the switch chip.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#include "rtl8370.h"

struct config;
typedef struct {
    bool on;                           // it runs
    uint8_t state[SW_PORTS], role[SW_PORTS];   // stp_state_t, stp_role_t
    bool edge[SW_PORTS];
    uint8_t shut[SW_PORTS];            // 1: hears itself, a loop; 2: BPDU guard; as the controller numbers them
    uint32_t cost[SW_PORTS];
    uint8_t root[8];
    uint8_t beyond[SW_PORTS][6];       // the switch at the other end, by its spanning tree packets
    uint16_t its_port[SW_PORTS];       // and its port's number; 0: none heard
} tree_t;

void tree_start(const uint8_t mac[6]);
void tree_config(const struct config *c);     // NULL: off
void tree_read(tree_t *out);
