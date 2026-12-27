// 802.1X by address (MAC authentication): which devices on the guarded ports are let in. The RADIUS server decides; nothing but its verified answer lets a
// device in. No chip and no network in here: door.c has those, test/access_test.c plays them.
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "config.h"

#define ACCESS_HOSTS 16                // remembered on a port, let in or not
#define ACCESS_ASKS 4                  // questions on their way

typedef enum { HOST_NONE, HOST_NEW, HOST_REFUSED, HOST_FALLBACK, HOST_IN } host_state_t;

typedef struct {
    uint8_t mac[6], state;
    bool asked;                        // a question about it is on its way
    bool over;                         // its session has run out: without an answer it is put out
    uint16_t vlan;                     // let in: the one the server named; 0: the port's own
    int64_t seen, ask_at;              // last heard; when to ask (again), 0: not
} host_t;

typedef struct {
    bool busy;
    uint8_t mac[6], port, id, auth[16], server, servers, tries;   // servers: how many have been tried
    int64_t next;
} ask_t;

typedef struct access {
    config_t c;
    bool set;
    uint8_t own[6];
    char name[64];
    bool up[SW_PORTS];
    host_t host[SW_PORTS][ACCESS_HOSTS];
    ask_t ask[ACCESS_ASKS];
    int tokens[SW_PORTS];              // questions about new devices a port may still cause; one more each second
    int64_t token_at;
    uint8_t server;                    // the one that answered last
    void (*send)(void *arg, int slot, int server, const uint8_t *b, size_t len);
    void (*random)(void *to, size_t n);
    void *arg;
} access_t;

// All times are in milliseconds, of a clock that starts above 0.
void access_config(access_t *a, const config_t *c, int64_t now);   // sessions end where the rules they were let in by have changed
void access_link(access_t *a, int port, bool up);                  // without a link everybody on the port is out
void access_seen(access_t *a, int port, const uint8_t mac[6], int64_t now);
void access_adopt(access_t *a, int port, const uint8_t mac[6], int vlan, int64_t now);   // was in before this board restarted: stays until the server says no
void access_run(access_t *a, int64_t now, const uint8_t ip[4]);    // ip: this board's; NULL: no network
void access_packet(access_t *a, int slot, uint8_t *b, size_t len, int64_t now);

bool access_in(const access_t *a, int port, const uint8_t mac[6]);
bool access_authorized(const access_t *a, int port);               // the server let somebody in
int access_vlan(const access_t *a, int port);                      // the one VLAN the port is in now, in place of its own ones; 0: its own; -1: closed, as nobody is let in
void access_place(const access_t *a, config_t *c);                 // puts that into a config
