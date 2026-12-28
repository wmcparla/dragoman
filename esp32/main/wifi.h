#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

void wifi_start(const char *ssid, const char *password);   // goes on trying for as long as it takes
bool wifi_address(char ip[16], char mask[16], char gateway[16]);   // false: not on the network
bool wifi_ip(uint8_t ip[4]);            // the same, as numbers
// Posts the `len` bytes in buf and puts the answer's body in the same buffer. Returns the HTTP status, 0 if there was no whole answer within 20
// seconds. *now is set to the controller's clock if it says it.
int wifi_post(const char *url, uint8_t *buf, size_t len, size_t cap, size_t *got, int64_t *now);
