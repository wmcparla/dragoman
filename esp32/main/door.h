// 802.1X by address on the switch: a task that shows access.c who is on the guarded ports, carries its questions to the RADIUS servers and has the switch chip let
// in those it names. The chip keeps everybody else out by itself: a guarded port drops the frames of every address that is not marked in its table.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#include "rtl8370.h"

struct config;
void door_start(const uint8_t mac[6], const char *name);
int door_apply(const struct config *c, const uint16_t *known);   // sw_apply(), with each guarded port in the network its device belongs in
uint8_t door_open(void);               // a bit for each port that is not guarded or has somebody let in
