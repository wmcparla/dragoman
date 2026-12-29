#include "lldp.h"

#include <string.h>

void lldp_inside(uint8_t b[LLDP_SIZE], const uint8_t mac[6], int port)
{
    // As a UniFi switch: chassis ID the address UniFi knows it by, port ID and description "Port N", good for 120 seconds. The rest is the end, zeros.
    static const uint8_t all[] = {1 << 1, 7, 4, 0, 0, 0, 0, 0, 0, 2 << 1, 7, 5, 'P', 'o', 'r', 't', ' ', 0, 3 << 1, 2, 0, 120, 4 << 1, 6, 'P', 'o', 'r', 't', ' ', 0};
    memset(b, 0, LLDP_SIZE);
    memcpy(b, all, sizeof all);
    memcpy(b + 3, mac, 6);
    b[17] = b[29] = '0' + port;
}
