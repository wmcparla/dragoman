// For tests: what spanning tree sees, a line each second to whoever connects to TCP port 3233. Does nothing without CONFIG_DRAGOMAN_WATCH.
#pragma once
#include <stddef.h>

#include "tree.h"

void watch_start(void);
void watch_line(char *to, size_t size, const tree_t *t, long seconds);
