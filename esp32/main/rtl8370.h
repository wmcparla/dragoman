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
    bool read;                         // everything in here is a reading
} sw_state_t;

void chip_lock(void);                  // around whole jobs. Single registers may be read and written without it, as tree.c does, but not while a program is loaded
void chip_unlock(void);
bool sw_init(int sda, int scl);        // false: no such chip answers
bool sw_read(sw_state_t *out);         // false: a reading failed; *out is then not to be used
unsigned sw_retries(void);

// 802.1X by address. On a guarded port the chip drops what comes from an address that is not marked in its table, and what is sent to it; it still notes such an
// address, unmarked, and takes the mark off when an address turns up on another port.
enum { AGE_HEARD = 6, AGE_LATELY = 5, AGE_KEPT = 4 };   // an address starts at 6 when it is heard and goes down by one every 50 s or so; at 0 it is gone
typedef struct { uint8_t mac[6]; uint16_t vlan; bool in; uint8_t age; } sw_seen_t;   // vlan: 1 while the chip's VLANs are off
int sw_link(int port, bool *lost);     // 1, 0; -1: not read. lost: it was gone since the last time, however short
bool sw_guarded(int port);
int sw_seen(int port, sw_seen_t *out, int cap);   // the addresses on one port; -1: not read
bool sw_forget(int port);              // all addresses heard on it
bool sw_let(int port, const uint8_t mac[6], int vlan, bool in, int age);   // writes the address, marked or not

struct config;
// Makes the chip hold `c`: writes what differs and reads it back. Returns how many settings it wrote, -1 if it failed. `known` are the VLANs that may be in its
// table from before (0 ends the list), to be removed if they are not in `c`.
int sw_apply(const struct config *c, const uint16_t *known);
bool sw_kept(void);                    // the chip has not started anew since sw_apply(): everything is as that left it
bool sw_move(const struct config *c, const struct config *was, int port);   // the part of sw_apply() that puts one port into its VLAN; `was` is what the chip has
typedef enum { LIGHTS_NORMAL = 0, LIGHTS_OFF = 2, LIGHTS_ON = 3 } lights_t;   // 1 should blink, but lights them steadily
bool sw_lights(lights_t how);          // all port lights, for Locate
bool sw_restart(void);                 // as if the power had been cut; links drop for a few seconds
