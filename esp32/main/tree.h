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
    uint32_t heard[SW_PORTS];          // packets that stp.c was given
    bool guard[SW_PORTS];              // BPDU guard is set
    uint16_t came[SW_PORTS];           // packets that the chip's program saw; this and the next only with CONFIG_DRAGOMAN_WATCH
    uint8_t taken;                     // frames of any kind that it took from its network port, from 0 again after 255
} tree_t;

void tree_start(const uint8_t mac[6]);
void tree_config(const struct config *c);     // NULL: off
void tree_read(tree_t *out);
