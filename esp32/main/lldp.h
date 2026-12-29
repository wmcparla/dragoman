// What an LLDP frame of ours says (IEEE 802.1AB), without its Ethernet header: carrier/carrier.c adds that.
#pragma once
#include <stdint.h>

#define LLDP_SIZE 36

void lldp_inside(uint8_t b[LLDP_SIZE], const uint8_t mac[6], int port);   // port from 1 to 8
