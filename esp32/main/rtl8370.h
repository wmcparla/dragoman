// The switch chip (Realtek RTL8370B family, ID 0x6368) over the two wires of its settings memory. sw_apply() and the two below it change the running
// chip; the rest writes only the registers that say what to look up. The settings memory itself is never written: without power the changes are gone.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#define SW_PORTS 8
#define SW_MACS 128

typedef struct {
    bool up, full_duplex, enabled;
    int speed;                         // Mbit/s, 0 without a link
    uint64_t rx_bytes, tx_bytes;
    uint32_t rx_unicast, rx_multicast, rx_broadcast, tx_unicast, tx_multicast, tx_broadcast;
    uint32_t rx_errors, rx_dropped, tx_dropped;
} sw_port_t;

typedef struct {
    uint8_t mac[6], port;              // port: 0 to 7
    uint16_t vlan;                     // 0 while the chip's VLANs are off
} sw_mac_t;

typedef struct {
    sw_port_t port[SW_PORTS];
    sw_mac_t mac[SW_MACS];
    int macs;
} sw_state_t;

void chip_lock(void);                  // around whole jobs. Single registers may be read and written without it, as tree.c does, but not while a program is loaded
void chip_unlock(void);
bool sw_init(int sda, int scl);        // false: no such chip answers
bool sw_read(sw_state_t *out);         // false: a reading failed; *out is then not to be used
unsigned sw_retries(void);

struct config;
// Makes the chip hold `c`: writes what differs and reads it back. Returns how many settings it wrote, -1 if it failed. `known` are the VLANs that may be in its
// table from before (0 ends the list), to be removed if they are not in `c`.
int sw_apply(const struct config *c, const uint16_t *known);
typedef enum { LIGHTS_NORMAL = 0, LIGHTS_OFF = 2, LIGHTS_ON = 3 } lights_t;   // 1 should blink, but lights them steadily
bool sw_lights(lights_t how);          // all port lights, for Locate
bool sw_restart(void);                 // as if the power had been cut; links drop for a few seconds
