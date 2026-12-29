// The spanning tree engine in made-up networks: random switches and cables that come and go. No loop may exist at any moment, and once it is quiet there is one tree
// over everything that is connected, from the best switch.
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/stp.h"

#define N 7
#define CABLES 40
#define MAIL 4096

typedef struct { int a, pa, b, pb; bool in; } cable_t;
static stp_t br[N];
static cable_t cable[CABLES];
static struct { int bridge, port, len, cable; long at; uint8_t b[BPDU_SIZE]; } mail[MAIL];
static int cables, mails, lost, sent;
static long now;                       // ms
static int hosts[N];                   // a port with nothing that speaks spanning tree, -1 none

static int find(int *up, int x) { while (up[x] != x) x = up[x] = up[up[x]]; return x; }

static bool passes(const cable_t *c) { return c->in && stp_state(&br[c->a], c->pa) == STP_FORWARDING && stp_state(&br[c->b], c->pb) == STP_FORWARDING; }

// Whether old news is going round: somebody believes in a root that is gone, or in a way to it that is shorter than any there is. While it does, the standard itself can
// close a loop for a moment (the "count to infinity"), so such loops are timed and not forbidden.
static int news(void)                 // -1 too good to be true, 1 worse than it is, 0 right
{
    int all = 0;
    for (int i = 0; i < N; i++) {
        long cost[N];                  // of the way from the root that i believes in
        for (int k = 0; k < N; k++) cost[k] = memcmp(br[i].root.v, br[k].id, 8) ? 1L << 40 : 0;
        for (int turn = 0; turn < N; turn++)
            for (int c = 0; c < cables; c++) {
                const cable_t *w = &cable[c];
                if (!w->in) continue;
                long to_b = cost[w->a] + br[w->b].port[w->pb].cost, to_a = cost[w->b] + br[w->a].port[w->pa].cost;
                if (to_b < cost[w->b]) cost[w->b] = to_b;
                if (to_a < cost[w->a]) cost[w->a] = to_a;
            }
        const uint8_t *v = br[i].root.v;
        long says = (long)v[8] << 24 | v[9] << 16 | v[10] << 8 | v[11];
        if (says < cost[i]) return -1;
        if (says > cost[i]) all = 1;
    }
    return all;
}

static long loop_since = -1, loop_worst, loop_total, quiet_since;
static int loops;

static void no_loop(void)
{
    int up[N];
    bool loop = false;
    for (int i = 0; i < N; i++) up[i] = i;
    for (int i = 0; i < cables; i++) {
        if (!passes(&cable[i])) continue;
        int a = find(up, cable[i].a), b = find(up, cable[i].b);
        loop |= a == b;
        up[a] = b;
    }
    if (now > quiet_since && news() < 0) quiet_since = now;
    if (loop && loop_since < 0) {
        loop_since = now, loops++;
        if (now - quiet_since > 1000) assert(!"a loop without an excuse");
    } else if (!loop && loop_since >= 0) {
        if (now - loop_since > loop_worst) loop_worst = now - loop_since;
        loop_total += now - loop_since;
        loop_since = -1;
    }
}

static void send_to(void *arg, int port, const uint8_t *b, int len)
{
    int me = (int)(long)arg;
    sent++;
    for (int i = 0; i < cables; i++) {
        const cable_t *c = &cable[i];
        bool at_a = c->a == me && c->pa == port;
        if (!c->in || !(at_a || (c->b == me && c->pb == port))) continue;
        assert(mails < MAIL);
        mail[mails].bridge = at_a ? c->b : c->a;
        mail[mails].port = at_a ? c->pb : c->pa;
        mail[mails].len = len;
        mail[mails].cable = i;
        mail[mails].at = now + 5 + rand() % 200;   // packets of one cable keep their order
        for (int k = 0; k < mails; k++)
            if (mail[k].cable == i && mail[k].bridge == mail[mails].bridge && mail[k].at >= mail[mails].at) mail[mails].at = mail[k].at + 1;
        memcpy(mail[mails++].b, b, BPDU_SIZE);
    }
}

static void pass_time(long ms)
{
    static long tick[N];
    for (long end = now + ms; now < end; now++) {
        for (int i = 0; i < N; i++) {
            if (now < tick[i]) continue;
            tick[i] = now + 1000;
            stp_second(&br[i]);
            no_loop();
        }
        for (int i = 0; i < mails; i++) {
            if (mail[i].at > now) continue;
            int b = mail[i].bridge, p = mail[i].port, len = mail[i].len;
            uint8_t copy[BPDU_SIZE];
            memcpy(copy, mail[i].b, sizeof copy);
            memmove(&mail[i], &mail[i + 1], sizeof *mail * (--mails - i));
            i--;
            if (lost && rand() % 1000 < lost) continue;
            stp_receive(&br[b], p, copy, len);
            no_loop();
        }
    }
}

static void plug(int i, bool in)
{
    cable_t *c = &cable[i];
    c->in = in;
    for (int k = 0; k < mails; k++) if (mail[k].cable == i) memmove(&mail[k], &mail[k + 1], sizeof *mail * (--mails - k)), k--;
    static const int speeds[] = {10, 100, 1000, 1000};
    int speed = speeds[(i * 7) % 4];
    stp_link(&br[c->a], c->pa, in, speed, true);
    no_loop();
    stp_link(&br[c->b], c->pb, in, speed, true);
    no_loop();
}

static bool settled_now(void)          // one tree, over all that is connected, from the best
{
    int phys[N], tree[N];
    for (int i = 0; i < N; i++) phys[i] = tree[i] = i;
    for (int i = 0; i < cables; i++) {
        if (cable[i].in) phys[find(phys, cable[i].a)] = find(phys, cable[i].b);
        if (passes(&cable[i])) tree[find(tree, cable[i].a)] = find(tree, cable[i].b);
    }
    for (int i = 0; i < N; i++) {
        int best = i;
        for (int k = 0; k < N; k++) if (find(phys, i) == find(phys, k)) {
            if (find(tree, i) != find(tree, k)) return false;
            if (memcmp(br[k].id, br[best].id, 8) < 0) best = k;
        }
        if (memcmp(br[i].root.v, br[best].id, 8) || (br[i].root_port < 0) != (best == i)) return false;
        if (hosts[i] >= 0 && stp_state(&br[i], hosts[i]) != STP_FORWARDING) return false;
    }
    return true;
}

static void neighbours(void)           // in a settled network, who a port says is at the other end of its cable
{
    for (int i = 0; i < cables; i++) {
        const cable_t *c = &cable[i];
        uint8_t mac[6];
        int heard = 0, n;
        if (c->a == c->b) continue;
        if (!c->in) {
            assert(!stp_neighbour(&br[c->a], c->pa, mac) && !stp_neighbour(&br[c->b], c->pb, mac));
            continue;
        }
        if ((n = stp_neighbour(&br[c->a], c->pa, mac))) heard++, assert(n == c->pb + 1 && !memcmp(mac, br[c->b].id + 2, 6));
        if ((n = stp_neighbour(&br[c->b], c->pb, mac))) heard++, assert(n == c->pa + 1 && !memcmp(mac, br[c->a].id + 2, 6));
        assert(heard);                 // one end speaks and the other listens; for a moment before old news runs out, both may
    }
}

static bool settled(void) { return !news() && settled_now(); }

static void network(void)
{
    int next[N] = {0};
    cables = mails = 0;
    for (int i = 0; i < N; i++) {
        uint8_t mac[6] = {2, 0, 0, 0, rand(), i};
        stp_init(&br[i], mac, (rand() % 16) << 12, send_to, (void *)(long)i);
        hosts[i] = rand() % 2 ? next[i]++ : -1;
    }
    for (int i = 0; i < CABLES; i++) {
        int a = rand() % N, b = rand() % N;
        if (next[a] >= STP_PORTS || next[b] >= STP_PORTS || (a == b && next[a] + 1 >= STP_PORTS) || cables >= CABLES) continue;
        cable[cables].a = a, cable[cables].pa = next[a]++;
        cable[cables].b = b, cable[cables].pb = next[b]++;
        cable[cables++].in = false;
    }
    for (int i = 0; i < N; i++) if (hosts[i] >= 0) stp_link(&br[i], hosts[i], true, 1000, true);
}

static void random_networks(int count, int loss)
{
    long worst = 0, sum = 0, begun = now;
    int events = 0;
    loops = 0, loop_worst = loop_total = 0;
    for (int n = 0; n < count; n++) {
        lost = 0;
        network();
        loop_since = -1;
        quiet_since = now;
        for (int i = 0; i < cables; i++) {
            plug(i, true);
            if (rand() % 3 == 0) pass_time(rand() % 3000);
        }
        for (int e = 0; e < 12; e++) {
            lost = loss;
            for (int k = 1 + rand() % 3; k--;) {
                if (rand() % 6 == 0) stp_priority(&br[rand() % N], (rand() % 16) << 12), no_loop();
                else {
                    int i = rand() % cables;
                    plug(i, !cable[i].in);
                }
                pass_time(rand() % 400);
            }
            if (rand() % 3) {
                long start = now;
                lost = 0;
                for (long good = now; now - good < 3000 && now - start < 120000; pass_time(50)) if (!settled()) good = now + 50;
                assert(settled());
                start += 3000;                 // the time it was watched
                if (now - start > worst) worst = now - start;
                sum += now - start, events++;
                pass_time(1000 + rand() % 8000);
                assert(settled());
                neighbours();
            } else {
                pass_time(rand() % 5000);
            }
        }
    }
    printf("loops from news of a lost root: %d in %ld minutes, %.2f s at worst\n", loops, (now - begun) / 60000, loop_worst / 1000.0);
    printf("%d networks with %d packets in 1000 lost: settled %d times, %.1f s on average, %.1f s at worst\n", count, loss, events, sum / 1000.0 / events, worst / 1000.0);
    (void)loop_total;
}

// One switch by hand, for what the networks above do not have
static uint8_t last[STP_PORTS][BPDU_SIZE];
static int count[STP_PORTS];
static void keep(void *arg, int port, const uint8_t *b, int len) { memcpy(last[port], b, BPDU_SIZE), count[port]++; }

static void packet(uint8_t b[BPDU_SIZE], int version, int type, int flags, int priority, uint32_t cost)
{
    static const uint8_t root[] = {0, 0, 2, 9, 9, 9, 9, 9};
    memset(b, 0, BPDU_SIZE);
    b[2] = version, b[3] = type, b[4] = flags;
    memcpy(b + 5, root, 8);
    b[5] = priority >> 8;
    b[15] = cost >> 8, b[16] = cost;
    memcpy(b + 17, b + 5, 8);
    b[25] = 0x80, b[26] = 3, b[29] = 20, b[31] = 2, b[33] = 15;
}

static void seconds(stp_t *s, int n) { while (n--) stp_second(s); }

static void by_hand(void)
{
    static stp_t s;
    const uint8_t mac[] = {2, 1, 1, 1, 1, 1};
    uint8_t b[BPDU_SIZE];
    stp_init(&s, mac, 0x8000, keep, NULL);
    // a device without spanning tree: three seconds to be sure
    stp_link(&s, 0, true, 1000, true);
    assert(stp_state(&s, 0) == STP_DISCARDING && last[0][3] == 2 && last[0][4] & 2);
    seconds(&s, 2);
    assert(stp_state(&s, 0) == STP_DISCARDING);
    seconds(&s, 2);
    assert(stp_state(&s, 0) == STP_FORWARDING && s.port[0].oper_edge && !s.port[0].tc_while);
    // told to be an edge: at once. Told not to: the slow way
    stp_port(&s, 1, true, EDGE_YES, false);
    stp_link(&s, 1, true, 1000, true);
    assert(stp_state(&s, 1) == STP_FORWARDING);
    stp_port(&s, 2, true, EDGE_NO, false);
    stp_link(&s, 2, true, 1000, true);
    seconds(&s, 1);
    assert(stp_state(&s, 2) == STP_DISCARDING);
    seconds(&s, 31);
    assert(stp_state(&s, 2) == STP_FORWARDING && !s.port[2].oper_edge);
    // an older switch that speaks the first spanning tree: answered in it, and after its delays
    stp_link(&s, 3, true, 100, true);
    seconds(&s, 4);
    packet(b, 0, 0, 0, 0x1000, 0);
    int before = count[3];
    for (int i = 0; i < 40; i++) stp_receive(&s, 3, b, 35), stp_second(&s);
    uint8_t who[6];
    assert(stp_neighbour(&s, 3, who) == 3 && !memcmp(who, (uint8_t[]){2, 9, 9, 9, 9, 9}, 6) && !stp_neighbour(&s, 2, who));
    assert(s.root_port == 3 && stp_state(&s, 3) == STP_FORWARDING && !s.port[3].send_rstp && count[3] > before && last[3][3] == 0x80);
    assert(last[2][3] == 2 && last[2][5] == 0x10 && last[2][27] == 1);   // and passed on to the others in the new one
    // it falls silent: after its time this switch is the root again
    seconds(&s, 7);
    assert(s.root_port == -1 && !stp_neighbour(&s, 3, who));
    // the port hears itself: a loop behind it, in a switch without spanning tree
    stp_link(&s, 4, true, 1000, true);
    seconds(&s, 4);
    assert(stp_state(&s, 4) == STP_FORWARDING);
    seconds(&s, 1);
    for (int i = 0; i < 20; i++) stp_receive(&s, 4, last[4], 36), assert(stp_state(&s, 4) == STP_DISCARDING), stp_second(&s);
    seconds(&s, 9);
    assert(stp_state(&s, 4) == STP_FORWARDING);
    // BPDU guard
    stp_port(&s, 5, true, EDGE_YES, true);
    stp_link(&s, 5, true, 1000, true);
    assert(stp_state(&s, 5) == STP_FORWARDING);
    packet(b, 2, 2, 0x3C, 0x1000, 0);
    stp_receive(&s, 5, b, 36);
    assert(stp_state(&s, 5) == STP_DISCARDING && s.port[5].tripped && s.root_port == -1);
    seconds(&s, 60);
    assert(stp_state(&s, 5) == STP_DISCARDING);
    stp_link(&s, 5, false, 0, false);
    stp_link(&s, 5, true, 1000, true);
    assert(stp_state(&s, 5) == STP_FORWARDING);
    // spanning tree off on a port: always open, and silent
    stp_port(&s, 6, false, EDGE_AUTO, false);
    before = count[6];
    stp_link(&s, 6, true, 1000, true);
    seconds(&s, 5);
    assert(stp_state(&s, 6) == STP_FORWARDING && count[6] == before);
    // nonsense
    for (int i = 0; i < 200000; i++) {
        for (int k = 0; k < BPDU_SIZE; k++) b[k] = rand() % 3 ? b[k] : rand();
        if (rand() % 2) b[0] = b[1] = 0, b[3] = (int[]){0, 2, 0x80}[rand() % 3], b[2] = rand() % 4;
        stp_receive(&s, rand() % 5, b, rand() % 37);
        if (rand() % 50 == 0) stp_second(&s);
    }
}

int main(void)
{
    by_hand();
    random_networks(300, 0);
    random_networks(100, 50);
    puts("spanning tree tests passed");
}
