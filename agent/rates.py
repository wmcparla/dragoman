"""Per-port byte rates for the inform: `rx_bytes-r`, `tx_bytes-r` and `bytes-r`, in bytes per second.

Real switches send them on every port in some firmware (captured informs from a USW-XG-16 and an ECS Aggregation on
Network 10.6.106; not every model or release has them). They are the change in the port's byte counters since the
previous inform, divided by the time between the two readings: 0.0 on the first reading, for a port whose counters
went backwards (cleared, or the switch restarted) and for a port without counters, as a backend may report one
that has no link. They only match a real switch: the lab controller (10.6.109) ignores them and shows its own, the change
in the counters between two informs. An inform that
repeats an old reading therefore shows as 0 there, and the next one as too much: a backend that reads its switch less
often than it informs shows wrong rates, whatever `stale` does here.

No `rx_rate` / `tx_rate`: none of the real switch informs we have carries them (the controller derives the
uplink's rates from the port counters).
"""

import time


class Rates:
    def __init__(self):
        self.last = {}    # port_idx -> (time, rx_bytes, tx_bytes)
        self.rates = {}   # port_idx -> (rx/s, tx/s)

    def apply(self, rows, now=None, stale=False):
        """A copy of the port table with the rate fields. `stale`: the backend handed back its previous reading
        (its read failed), so the previous rates are repeated and the baseline is kept."""
        now = time.time() if now is None else now
        out = []
        for row in rows:
            idx = row.get("port_idx")
            rx, tx = row.get("rx_bytes"), row.get("tx_bytes")
            if not stale and isinstance(rx, int) and isinstance(tx, int):
                prev = self.last.get(idx)
                rate = (0.0, 0.0)
                if prev and now > prev[0] and rx >= prev[1] and tx >= prev[2]:
                    dt = now - prev[0]
                    rate = ((rx - prev[1]) / dt, (tx - prev[2]) / dt)
                self.last[idx] = (now, rx, tx)
                self.rates[idx] = rate
            elif not stale and not row.get("up", True):   # a backend may leave out the counters of a port without a link
                self.last.pop(idx, None)
                self.rates.pop(idx, None)
            rx_r, tx_r = self.rates.get(idx, (0.0, 0.0))
            row = dict(row)
            row.update({"rx_bytes-r": round(rx_r, 3), "tx_bytes-r": round(tx_r, 3), "bytes-r": round(rx_r + tx_r, 3)})
            out.append(row)
        return out
