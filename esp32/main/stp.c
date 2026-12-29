#include "stp.h"

#include <string.h>

enum { INFO_DISABLED, INFO_AGED, INFO_MINE, INFO_RECEIVED };
enum { PPM_CHECKING, PPM_SELECTING, PPM_SENSING };
enum { TCM_INACTIVE, TCM_LEARNING, TCM_ACTIVE };
enum { TYPE_CONFIG = 0x00, TYPE_RSTP = 0x02, TYPE_TCN = 0x80 };
enum { F_TC = 0x01, F_PROPOSAL = 0x02, F_LEARNING = 0x10, F_FORWARDING = 0x20, F_AGREEMENT = 0x40, F_TC_ACK = 0x80 };
enum { MIGRATE = 3, TX_HOLD = 6, HELLO = 2, MAX_AGE = 20, FWD_DELAY = 15, OWN_HOLD = 7 };
static const times_t BRIDGE_TIMES = {0, MAX_AGE, HELLO, FWD_DELAY};

#define EACH(s, p) for (stp_port_t *p = (s)->port; p < (s)->port + STP_PORTS; p++)

static int cmp(const vec_t *a, const vec_t *b) { return memcmp(a->v, b->v, sizeof a->v); }
static bool same_times(times_t a, times_t b) { return a.age == b.age && a.max == b.max && a.hello == b.hello && a.fwd == b.fwd; }
static bool enabled(const stp_port_t *p) { return p->on && p->link && !p->tripped; }

static uint32_t get32(const uint8_t *b) { return (uint32_t)b[0] << 24 | b[1] << 16 | b[2] << 8 | b[3]; }
static void put32(uint8_t *b, uint32_t v) { b[0] = v >> 24, b[1] = v >> 16, b[2] = v >> 8, b[3] = v; }

static vec_t own(const stp_t *s, const vec_t *root, int port)   // what this bridge says on a port
{
    vec_t v;
    memcpy(v.v, root->v, 12);
    memcpy(v.v + 12, s->id, 8);
    v.v[20] = 0x80;
    v.v[21] = port + 1;
    return v;
}

static uint8_t forward_delay(const stp_port_t *p) { return p->send_rstp ? p->desg_times.hello : p->desg_times.fwd; }

static void new_tc_while(stp_port_t *p)
{
    if (p->tc_while) return;
    if (p->send_rstp) p->tc_while = p->desg_times.hello + 1, p->new_info = true;
    else p->tc_while = MAX_AGE + FWD_DELAY;
}

static void tc_propagate(stp_t *s, const stp_port_t *from)
{
    EACH(s, p) if (p != from) p->tc_prop = true;
}

static bool all_synced(const stp_t *s, const stp_port_t *me)
{
    for (const stp_port_t *p = s->port; p < s->port + STP_PORTS; p++)
        if (p != me && !(p->selected && p->role == p->selected_role && (p->synced || p->role == ROLE_ROOT))) return false;
    return true;
}

static bool re_rooted(const stp_t *s, const stp_port_t *me)
{
    for (const stp_port_t *p = s->port; p < s->port + STP_PORTS; p++) if (p != me && p->rr_while) return false;
    return true;
}

// --- Port Protocol Migration, Bridge Detection -------------------------------------------------------------------------------------------------------------

static bool migrate(stp_port_t *p)
{
    int before = p->ppm;
    if (p->ppm == PPM_CHECKING) {
        if (!enabled(p)) p->mdelay_while = MIGRATE;
        else if (!p->mdelay_while) p->ppm = PPM_SENSING;
    } else if (p->ppm == PPM_SELECTING) {
        if (!p->mdelay_while || !enabled(p)) p->ppm = PPM_SENSING;
    } else if (!enabled(p) || (!p->send_rstp && p->rcvd_rstp)) {
        p->ppm = PPM_CHECKING;
        p->send_rstp = true;
        p->mdelay_while = MIGRATE;
    } else if (p->send_rstp && p->rcvd_stp) {
        p->ppm = PPM_SELECTING;
        p->send_rstp = false;
        p->mdelay_while = MIGRATE;
    }
    if (p->ppm == PPM_SENSING && before != PPM_SENSING) p->rcvd_rstp = p->rcvd_stp = false;
    return p->ppm != before;
}

static bool detect_edge(stp_port_t *p)
{
    bool was = p->oper_edge;
    if (!enabled(p)) p->oper_edge = p->edge == EDGE_YES;
    else if (!was && !p->edge_while && p->edge == EDGE_AUTO && p->send_rstp && p->proposing) p->oper_edge = true;
    return p->oper_edge != was;
}

// --- Port Information ---------------------------------------------------------------------------------------------------------------------------------------

static void heard_for(stp_port_t *p) { p->info_while = p->times.age + 1 <= p->times.max ? 3 * p->times.hello : 0; }

static void take_tc(stp_port_t *p)
{
    if (p->msg_flags & F_TC) p->rcvd_tc = true;
    if (p->msg_type == TYPE_CONFIG && p->msg_flags & F_TC_ACK) p->rcvd_tc_ack = true;
}

static void take_message(stp_port_t *p)
{
    int role = p->msg_type == TYPE_RSTP ? p->msg_flags >> 2 & 3 : 3;   // 3 designated, 2 root, 1 alternate or backup
    int c = cmp(&p->msg, &p->prio);
    p->rcvd_msg = false;
    if (p->msg_type == TYPE_TCN) {
        p->rcvd_tcn = true;
        return;
    }
    if (role == 3) {
        // Better, or from the same port of the same bridge as before and changed for the worse
        bool same_source = !memcmp(p->msg.v + 14, p->prio.v + 14, 6) && !memcmp(p->msg.v + 21, p->prio.v + 21, 1) && p->info_is == INFO_RECEIVED;
        if (c < 0 || (c && same_source) || (!c && p->info_is == INFO_RECEIVED && !same_times(p->msg_times, p->times))) {
            p->agreed = p->proposing = false;
            if (p->msg_flags & F_PROPOSAL && p->msg_type == TYPE_RSTP) p->proposed = true;
            take_tc(p);
            p->agree = p->agree && p->info_is == INFO_RECEIVED && c <= 0;
            p->prio = p->msg;
            p->times = p->msg_times;
            heard_for(p);
            p->info_is = INFO_RECEIVED;
            p->reselect = true;
            p->selected = false;
        } else if (!c && p->info_is == INFO_RECEIVED) {
            if (p->msg_flags & F_PROPOSAL && p->msg_type == TYPE_RSTP) p->proposed = true;
            take_tc(p);
            heard_for(p);
        } else if (p->msg_type == TYPE_RSTP && p->msg_flags & F_LEARNING) {
            p->disputed = true;        // the other end thinks it is the better one, so it does not hear us
            p->agreed = false;
        }
        return;
    }
    if ((role == 2 || role == 1) && c >= 0) {
        // An answer that names another root was given to an older proposal and still under way. The standard takes it; a loop can follow (test/stp_test.c).
        if (p->p2p && p->msg_flags & F_AGREEMENT && !memcmp(p->msg.v, p->prio.v, 8)) p->agreed = true, p->proposing = false;
        else p->agreed = false;
        take_tc(p);
    }
}

static bool information(stp_port_t *p)
{
    if (!enabled(p)) {
        p->rcvd_msg = false;
        if (p->info_is == INFO_DISABLED) return false;
        p->proposing = p->proposed = p->agree = p->agreed = p->disputed = false;
        p->info_while = 0;
        p->info_is = INFO_DISABLED;
        p->reselect = true;
        p->selected = false;
        return true;
    }
    if (p->info_is == INFO_DISABLED) {
        p->info_is = INFO_AGED;
        p->reselect = true;
        p->selected = false;
        return true;
    }
    if (p->selected && p->updt_info) {
        p->proposing = p->proposed = false;
        p->agreed = p->agreed && p->info_is == INFO_MINE && cmp(&p->desg, &p->prio) <= 0;
        p->synced = p->synced && p->agreed;
        p->prio = p->desg;
        p->times = p->desg_times;
        p->updt_info = false;
        p->info_is = INFO_MINE;
        p->new_info = true;
        return true;
    }
    if (p->info_is == INFO_RECEIVED && !p->info_while && !p->updt_info && !p->rcvd_msg) {
        p->info_is = INFO_AGED;
        p->reselect = true;
        p->selected = false;
        return true;
    }
    if (p->rcvd_msg && !p->updt_info && p->info_is != INFO_AGED) {
        take_message(p);
        return true;
    }
    return false;
}

// --- Port Role Selection -----------------------------------------------------------------------------------------------------------------------------------

static bool select_roles(stp_t *s)
{
    bool any = false;
    EACH(s, p) any |= p->reselect;
    if (!any) return false;
    vec_t best = {0};
    memcpy(best.v, s->id, 8);
    memcpy(best.v + 12, s->id, 8);
    s->root_port = -1;
    s->root_times = BRIDGE_TIMES;
    for (int i = 0; i < STP_PORTS; i++) {
        stp_port_t *p = &s->port[i];
        if (p->info_is != INFO_RECEIVED || !memcmp(p->prio.v + 14, s->id + 2, 6)) continue;
        vec_t v = p->prio;
        put32(v.v + 8, get32(v.v + 8) + p->cost);
        if (cmp(&v, &best) >= 0) continue;   // equal: the lower of our own ports stays
        best = v;
        s->root_port = i;
        s->root_times = p->times;
        s->root_times.age++;
    }
    s->root = best;
    for (int i = 0; i < STP_PORTS; i++) {
        stp_port_t *p = &s->port[i];
        p->reselect = false;
        p->selected = true;
        p->desg = own(s, &best, i);
        p->desg_times = s->root_times;
        p->desg_times.hello = HELLO;
        p->updt_info = false;
        if (p->info_is == INFO_DISABLED) {
            p->selected_role = ROLE_DISABLED;
        } else if (p->info_is == INFO_AGED) {
            p->selected_role = ROLE_DESIGNATED;
            p->updt_info = true;
        } else if (p->info_is == INFO_MINE) {
            p->selected_role = ROLE_DESIGNATED;
            p->updt_info = cmp(&p->prio, &p->desg) || !same_times(p->times, p->desg_times);
        } else if (i == s->root_port) {
            p->selected_role = ROLE_ROOT;
        } else if (cmp(&p->desg, &p->prio) >= 0) {
            p->selected_role = memcmp(p->prio.v + 14, s->id + 2, 6) ? ROLE_ALTERNATE : ROLE_BACKUP;
        } else {
            p->selected_role = ROLE_DESIGNATED;
            p->updt_info = true;
        }
    }
    return true;
}

// --- Port Role Transitions ---------------------------------------------------------------------------------------------------------------------------------

static void shut(stp_port_t *p) { p->learn = p->forward = false; }

static bool learn_then_forward(stp_port_t *p, bool ok)
{
    if (!ok || p->forward) return false;
    if (!p->learn) {
        p->learn = true;
        p->fd_while = forward_delay(p);
    } else {
        p->forward = true;
        p->fd_while = 0;
        if (p->role == ROLE_DESIGNATED) p->agreed = p->send_rstp;
    }
    return true;
}

static bool answer(stp_t *s, stp_port_t *p)   // to a proposal, on a root, alternate or backup port
{
    if (p->proposed && !p->agree) {
        EACH(s, q) q->sync = true;
        p->proposed = false;
        return true;
    }
    if ((all_synced(s, p) && !p->agree) || (p->proposed && p->agree)) {
        p->proposed = p->sync = false;
        p->agree = p->new_info = true;
        return true;
    }
    return false;
}

static bool transition(stp_t *s, stp_port_t *p)
{
    if (!p->selected || p->updt_info) return false;
    if (p->role != p->selected_role) {
        // A root port that is to be the better end from now on was opened on the other end's word. The standard leaves it open; until the other end has heard, both can be
        // open the wrong way round. So it asks first, which takes one packet each way.
        if (p->role == ROLE_ROOT && p->selected_role == ROLE_DESIGNATED && !p->oper_edge) p->sync = true, p->synced = false;
        p->role = p->selected_role;
        if (p->role == ROLE_ROOT) p->rr_while = p->desg_times.fwd;
        else if (p->role != ROLE_DESIGNATED) {
            shut(p);
            p->fd_while = p->role == ROLE_DISABLED ? p->desg_times.max : forward_delay(p);
            p->synced = true;
            p->rr_while = 0;
            p->sync = p->re_root = false;
        }
        return true;
    }
    switch (p->role) {
    case ROLE_DISABLED:
        if (p->fd_while == p->desg_times.max && !p->sync && !p->re_root && p->synced && !p->learn) return false;
        shut(p);
        p->fd_while = p->desg_times.max;
        p->synced = true;
        p->rr_while = 0;
        p->sync = p->re_root = false;
        return true;
    case ROLE_ROOT:
        p->rr_while = p->desg_times.fwd;
        if (answer(s, p)) return true;
        if (!p->forward && !p->re_root) {
            EACH(s, q) q->re_root = true;
            return true;
        }
        if (p->re_root && p->forward) {
            p->re_root = false;
            return true;
        }
        return learn_then_forward(p, !p->fd_while || (re_rooted(s, p) && !p->rb_while && p->send_rstp));
    case ROLE_DESIGNATED:
        if (!p->forward && !p->agreed && !p->proposing && !p->oper_edge) {
            p->proposing = p->new_info = true;
            p->edge_while = p->p2p ? MIGRATE : p->desg_times.max;
            return true;
        }
        if ((!p->learn && !p->forward && !p->synced) || (p->agreed && !p->synced) || (p->oper_edge && !p->synced) || (p->sync && p->synced)) {
            p->rr_while = 0;
            p->synced = true;
            p->sync = false;
            return true;
        }
        if (!p->rr_while && p->re_root) {
            p->re_root = false;
            return true;
        }
        if (((p->sync && !p->synced) || (p->re_root && p->rr_while) || p->disputed) && !p->oper_edge && (p->learn || p->forward)) {
            shut(p);
            p->disputed = false;
            p->fd_while = forward_delay(p);
            return true;
        }
        if (p->disputed) {
            p->disputed = false;
            p->fd_while = forward_delay(p);
            return true;
        }
        return learn_then_forward(p, (!p->fd_while || p->agreed || p->oper_edge) && (!p->rr_while || !p->re_root) && !p->sync);
    default:
        if (p->role == ROLE_BACKUP) p->rb_while = 2 * p->desg_times.hello;
        p->fd_while = forward_delay(p);
        p->rr_while = 0;
        if (p->sync || p->re_root || !p->synced) {
            p->synced = true;
            p->sync = p->re_root = false;
            return true;
        }
        return answer(s, p);
    }
}

// --- Topology Change ----------------------------------------------------------------------------------------------------------------------------------------

static bool topology(stp_t *s, stp_port_t *p)
{
    bool active = p->role == ROLE_ROOT || p->role == ROLE_DESIGNATED;
    switch (p->tcm) {
    case TCM_INACTIVE:
        p->rcvd_tc = p->rcvd_tcn = p->rcvd_tc_ack = p->tc_prop = false;
        if (!p->learn) return false;
        p->tcm = TCM_LEARNING;
        return true;
    case TCM_LEARNING:
        if (active && p->forward && !p->oper_edge) {
            new_tc_while(p);
            tc_propagate(s, p);
            p->new_info = true;
            p->tcm = TCM_ACTIVE;
            return true;
        }
        if (!active && !p->learn) {
            p->tcm = TCM_INACTIVE;
            p->flush = true;
            p->tc_while = 0;
            p->tc_ack = false;
            return true;
        }
        p->rcvd_tc = p->rcvd_tcn = p->rcvd_tc_ack = p->tc_prop = false;
        return false;
    default:
        if (!active || p->oper_edge) {
            p->tcm = TCM_LEARNING;
            return true;
        }
        if (p->rcvd_tcn || p->rcvd_tc) {
            if (p->rcvd_tcn) new_tc_while(p);
            if (p->role == ROLE_DESIGNATED && p->rcvd_tcn) p->tc_ack = true;
            p->rcvd_tcn = p->rcvd_tc = false;
            tc_propagate(s, p);
            return true;
        }
        if (p->tc_prop) {
            new_tc_while(p);
            p->flush = true;
            p->tc_prop = false;
            return true;
        }
        if (p->rcvd_tc_ack) {
            p->tc_while = 0;
            p->rcvd_tc_ack = false;
            return true;
        }
        return false;
    }
}

// --- Port Transmit ------------------------------------------------------------------------------------------------------------------------------------------

static void transmit(stp_t *s, int i)
{
    stp_port_t *p = &s->port[i];
    uint8_t b[BPDU_SIZE] = {0};
    bool designated = p->role == ROLE_DESIGNATED;
    if (!enabled(p) || !p->selected || p->updt_info) return;
    if (!p->hello_when) {
        p->hello_when = HELLO;
        p->new_info |= designated || (p->role == ROLE_ROOT && p->tc_while);
    }
    if (!p->new_info || p->tx_count >= TX_HOLD) return;
    p->new_info = false;
    if (!p->send_rstp && !designated) {
        if (p->role != ROLE_ROOT) return;
        b[3] = TYPE_TCN;
        p->tx_count++;
        s->send(s->arg, i, b, 4);
        return;
    }
    if (p->send_rstp) {
        static const uint8_t roles[] = {0, 2, 3, 1, 1};
        b[2] = 2;
        b[3] = TYPE_RSTP;
        b[4] = roles[p->role] << 2 | (p->tc_while ? F_TC : 0) | (p->proposing && designated ? F_PROPOSAL : 0) | (p->learn ? F_LEARNING : 0) | (p->forward ? F_FORWARDING : 0) |
               (p->agree && !designated ? F_AGREEMENT : 0);
    } else {
        b[4] = (p->tc_while ? F_TC : 0) | (p->tc_ack ? F_TC_ACK : 0);
    }
    p->tc_ack = false;
    memcpy(b + 5, p->desg.v, 12);
    memcpy(b + 17, p->desg.v + 12, 10);
    b[27] = p->desg_times.age;
    b[29] = p->desg_times.max;
    b[31] = p->desg_times.hello;
    b[33] = p->desg_times.fwd;
    p->tx_count++;
    s->send(s->arg, i, b, p->send_rstp ? 36 : 35);
}

static void run(stp_t *s)
{
    bool more = true;
    for (int turn = 0; more && turn < 1000; turn++) {
        more = false;
        EACH(s, p) more |= migrate(p) | detect_edge(p) | information(p);
        more |= select_roles(s);
        EACH(s, p) more |= transition(s, p);
        EACH(s, p) more |= topology(s, p);
    }
    for (int i = 0; i < STP_PORTS; i++) transmit(s, i);
}

// --- For the caller -----------------------------------------------------------------------------------------------------------------------------------------

void stp_init(stp_t *s, const uint8_t mac[6], uint16_t priority, void (*send)(void *, int, const uint8_t *, int), void *arg)
{
    memset(s, 0, sizeof *s);
    s->send = send;
    s->arg = arg;
    s->root_port = -1;
    memcpy(s->id + 2, mac, 6);
    s->id[0] = priority >> 8;
    EACH(s, p) {
        p->on = p->send_rstp = p->reselect = p->synced = true;
        p->cost = 20000;
        p->mdelay_while = MIGRATE;
        p->desg_times = BRIDGE_TIMES;
    }
    run(s);
}

void stp_priority(stp_t *s, uint16_t priority)
{
    if (s->id[0] == priority >> 8) return;
    s->id[0] = priority >> 8;
    EACH(s, p) p->reselect = true, p->selected = false;
    run(s);
}

void stp_port(stp_t *s, int port, bool on, stp_edge_t edge, bool guard)
{
    stp_port_t *p = &s->port[port];
    if (p->on == on && p->edge == edge && p->guard == guard) return;
    if (p->edge != edge && edge == EDGE_NO) p->oper_edge = false;
    if (edge == EDGE_YES && p->edge != edge && p->info_is != INFO_RECEIVED) p->oper_edge = true;
    p->on = on;
    p->edge = edge;
    p->guard = guard;
    p->tripped = false;
    run(s);
}

void stp_link(stp_t *s, int port, bool up, int speed, bool full_duplex)
{
    stp_port_t *p = &s->port[port];
    uint32_t cost = speed >= 1000 ? 20000 : speed >= 100 ? 200000 : 2000000;
    if (p->link == up && (!up || (p->cost == cost && p->p2p == full_duplex))) return;
    if (!up) p->tripped = false, p->own_while = 0;
    p->link = up;
    if (up) p->cost = cost, p->p2p = full_duplex, p->reselect = true, p->selected = false;
    run(s);
}

void stp_receive(stp_t *s, int port, const uint8_t *b, int len)
{
    stp_port_t *p = &s->port[port];
    if (len < 4 || b[0] || b[1] || !enabled(p)) return;
    int type = b[3];
    if (type == TYPE_RSTP ? len < 35 || b[2] < 2 : type == TYPE_CONFIG ? len < 35 : type != TYPE_TCN) return;
    if (p->guard) {
        p->tripped = true;             // whoever sends these is not what is to be plugged in here
        run(s);
        return;
    }
    if (type != TYPE_TCN && !memcmp(b + 19, s->id + 2, 6) && b[26] == port + 1) {
        p->own_while = OWN_HOLD;       // the standard has no answer to a port that hears itself
        p->oper_edge = false;
        return;
    }
    p->msg_type = type;
    p->msg_flags = type == TYPE_TCN ? 0 : b[4];
    if (type != TYPE_TCN) {
        if (b[27] >= b[29]) return;    // too old to be true
        memcpy(p->msg.v, b + 5, 12);
        memcpy(p->msg.v + 12, b + 17, 10);
        p->msg_times = (times_t){b[27], b[29], b[31] ? b[31] : 1, b[33]};
    }
    if (type == TYPE_RSTP) p->rcvd_rstp = true;
    else p->rcvd_stp = true;
    p->oper_edge = false;
    p->edge_while = MIGRATE;
    p->rcvd_msg = true;
    run(s);
}

void stp_second(stp_t *s)
{
    EACH(s, p) {
        uint8_t *const timers[] = {&p->rr_while, &p->fd_while, &p->info_while, &p->rb_while, &p->tc_while, &p->edge_while, &p->mdelay_while, &p->hello_when, &p->tx_count, &p->own_while};
        for (unsigned i = 0; i < sizeof timers / sizeof *timers; i++) if (*timers[i]) --*timers[i];
    }
    run(s);
}

stp_state_t stp_state(const stp_t *s, int port)
{
    const stp_port_t *p = &s->port[port];
    if (!p->on) return STP_FORWARDING;
    if (!enabled(p) || p->own_while) return STP_DISCARDING;
    return p->forward ? STP_FORWARDING : p->learn ? STP_LEARNING : STP_DISCARDING;
}

int stp_neighbour(const stp_t *s, int port, uint8_t mac[6])
{
    const stp_port_t *p = &s->port[port];
    if (p->info_is != INFO_RECEIVED || !memcmp(p->prio.v + 14, s->id + 2, 6)) return 0;
    memcpy(mac, p->prio.v + 14, 6);
    return (p->prio.v[20] & 15) << 8 | p->prio.v[21];   // the upper four bits are its priority
}
