// Rapid spanning tree (IEEE 802.1D-2004, clause 17) for one bridge: the decisions alone. The caller brings packets, links and seconds, and carries out the port states.
#pragma once
#include <stdbool.h>
#include <stdint.h>

#define STP_PORTS 8
#define BPDU_SIZE 36

typedef enum { STP_DISCARDING, STP_LEARNING, STP_FORWARDING } stp_state_t;
typedef enum { ROLE_DISABLED, ROLE_ROOT, ROLE_DESIGNATED, ROLE_ALTERNATE, ROLE_BACKUP } stp_role_t;
typedef enum { EDGE_AUTO, EDGE_YES, EDGE_NO } stp_edge_t;

typedef struct { uint8_t v[22]; } vec_t;   // root 8, cost 4, bridge 8, port 2: the smaller, compared as bytes, is the better
typedef struct { uint8_t age, max, hello, fwd; } times_t;

typedef struct {
    // set by the caller through the functions below
    bool on, link, p2p, guard;         // on: takes part in the tree
    stp_edge_t edge;
    uint32_t cost;
    // the standard's variables, by its names
    bool oper_edge, reselect, selected, updt_info, agree, agreed, proposing, proposed, sync, synced, re_root, new_info, learn, forward, disputed;
    bool send_rstp, rcvd_rstp, rcvd_stp, rcvd_msg, rcvd_tc, rcvd_tcn, rcvd_tc_ack, tc_prop, tc_ack;
    uint8_t info_is, role, selected_role, ppm, tcm, tx_count;
    uint8_t rr_while, fd_while, info_while, rb_while, tc_while, edge_while, mdelay_while, hello_when;
    vec_t prio, desg, msg;
    times_t times, desg_times, msg_times;
    uint8_t msg_type, msg_flags;
    // more
    bool flush, tripped;               // flush: addresses learned here are to be forgotten; tripped: BPDU guard saw a packet
    uint8_t own_while;                 // the port's own packets come back: a loop behind it. Seconds it is still kept shut
} stp_port_t;

typedef struct {
    uint8_t id[8];                     // priority 2, address 6
    stp_port_t port[STP_PORTS];
    vec_t root;                        // the root as this bridge sees it
    times_t root_times;
    int root_port;                     // -1: this bridge is the root
    void (*send)(void *arg, int port, const uint8_t bpdu[BPDU_SIZE], int len);
    void *arg;
} stp_t;

void stp_init(stp_t *s, const uint8_t mac[6], uint16_t priority, void (*send)(void *, int, const uint8_t *, int), void *arg);
void stp_priority(stp_t *s, uint16_t priority);
void stp_port(stp_t *s, int port, bool on, stp_edge_t edge, bool guard);
void stp_link(stp_t *s, int port, bool up, int speed, bool full_duplex);
void stp_receive(stp_t *s, int port, const uint8_t *bpdu, int len);
void stp_second(stp_t *s);
stp_state_t stp_state(const stp_t *s, int port);
int stp_neighbour(const stp_t *s, int port, uint8_t mac[6]);   // the bridge whose word holds on the port, and which of its ports: 0, none heard
