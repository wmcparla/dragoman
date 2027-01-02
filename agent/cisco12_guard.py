"""The lock-out guard for the Catalyst on classic IOS 12.2: what the agent must never change.

The switch is managed in band: its address is on an SVI, and it is reachable only through the VLAN that SVI is
on, carried by one or more trunks. A config that takes that VLAN off a trunk, that moves a trunk's native VLAN
away from it, that changes the SVI's address, that removes the VLAN the agent connects through, or that shuts a
port a neighbour is behind takes the agent off the switch and needs a console.

Everything here is found by reading the switch, not written down in the code:

  * the management SVI and its address come from `show running-config` (the SVI blocks and their `ip address`
    lines): the SVI that holds the address the agent logs in to is the one to keep;
  * the management VLAN is that SVI's VLAN id;
  * the trunks that carry it come from `show interfaces trunk` (the trunks whose allowed VLANs include the
    management VLAN);
  * the ports with a neighbour behind them come from `show cdp neighbors detail` (LLDP is off on this switch,
    so CDP is the only source).

So a switch with another management VLAN, another trunk or another neighbour is protected the same way, without
the code naming a single interface of this one.

The guard answers in words, and every refusal has a test.
"""

import re

# The lines that carry an address. A line that changes one is refused wherever it is.
ADDRESS_RE = re.compile(r"^(no )?ip address .*")
# The switchport lines of a trunk that say which VLANs it carries.
NATIVE_RE = re.compile(r"switchport trunk native vlan (\d+)")
ALLOWED_RE = re.compile(r"switchport trunk allowed vlan ([\d,\-]+)")
# The lines that shut a port.
SHUT_RE = re.compile(r"^(no )?shutdown$")
# The lines that change a trunk's mode.
MODE_RE = re.compile(r"switchport mode (access|trunk|dot1q-tunnel|private-vlan)")


class Discovery:
    """What the switch says about its own management path, read from it.

    `svis` is {SVI name: {"address", "mask"}} (parse.running_svis), `trunks` is {interface: {"native", "allowed",
    "tagged"}} (parse.trunks), `neighbours` is {interface: [neighbour names]} (parse.cdp_neighbours), and
    `agent_vlan` is the VLAN id the agent's own session uses, when the backend knows it (the address it logs in
    to). `agent_address` is that address, when the backend knows it.
    """

    def __init__(self, svis=None, trunks=None, neighbours=None, agent_vlan=None, agent_address=None):
        self.svis = dict(svis or {})
        self.trunks = dict(trunks or {})
        self.neighbours = {k: list(v) for k, v in (neighbours or {}).items()}
        self.agent_vlan = agent_vlan
        self.agent_address = agent_address

    # --- what is protected ------------------------------------------------------------------------------------

    def management_svis(self):
        """[SVI names]: the interfaces whose address the agent must never change.

        The SVI that holds the agent's own address is always protected. When the address is not known, every SVI
        that has an address is protected: the switch is managed in band, so every address on it is a way in.
        """
        out = set()
        for name, addr in self.svis.items():
            if self.agent_address and addr.get("address") == self.agent_address:
                out.add(name)
        if not out:
            out = {name for name, addr in self.svis.items() if addr.get("address")}
        return sorted(out)

    def management_vlan(self):
        """The VLAN id the agent reaches the switch through, or None when it is not known.

        It is the VLAN of the SVI that holds the agent's own address. When the agent's address is known and is
        not the address of any SVI, the VLAN is **not** known: every SVI with an address is protected, but none
        of them is *the* way in, and guessing one would protect the wrong trunk and let the real one change.
        """
        if self.agent_vlan:
            return self.agent_vlan
        if self.agent_address:
            for name, addr in self.svis.items():
                if addr.get("address") == self.agent_address:
                    m = re.fullmatch(r"Vlan(\d+)", name)
                    if m:
                        return int(m.group(1))
            return None    # the agent's address is not on this switch: the way in is not known
        for name in self.management_svis():
            m = re.fullmatch(r"Vlan(\d+)", name)
            if m:
                return int(m.group(1))
        return None

    def protected_trunks(self):
        """[interface names]: the trunks that carry the management VLAN out of the switch.

        A trunk is protected when it carries the management VLAN: its native VLAN, its allowed list and its mode
        are the agent's own way back in. When the management VLAN is not known, every trunk is protected: a trunk
        that is left alone cannot lock the agent out.
        """
        vlan = self.management_vlan()
        out = []
        for name, t in self.trunks.items():
            if vlan is None:
                out.append(name)
                continue
            allowed = t.get("allowed")
            native = t.get("native")
            if allowed is None or native is None:
                # The trunk's own lines are not known: protect it, so the guard cannot be fooled by a missing
                # reading.
                out.append(name)
                continue
            if vlan in allowed or vlan == native:
                out.append(name)
        return sorted(out)

    def protected_vlans(self):
        """[VLAN ids]: the VLANs the agent must never remove.

        The management VLAN is one. A VLAN an SVI has an address on is another: removing it takes the switch's
        own address away with it.
        """
        out = set()
        vlan = self.management_vlan()
        if vlan:
            out.add(vlan)
        for name in self.management_svis():
            m = re.fullmatch(r"Vlan(\d+)", name)
            if m:
                out.add(int(m.group(1)))
        return sorted(out)

    def ports_with_neighbours(self):
        """{interface: [neighbour names]}: the ports a device is seen behind."""
        return dict(self.neighbours)

    def last_management_trunk(self, shutting):
        """True when `shutting` is the only trunk left that carries the management VLAN.

        The switch is managed in band, so the agent reaches it through a trunk that carries its VLAN. Shutting
        one of two such trunks leaves the other: the agent still has a way in, and the operator has decided
        what is behind the shut port. Shutting the **last** one takes the agent off the switch, and that is
        the lock-out this guard exists for: it needs a console, and no override lifts it.
        """
        vlan = self.management_vlan()
        if vlan is None:
            return False
        left = [name for name in self.trunks
                if name != shutting and self._carries(name, vlan)]
        return not left

    def _carries(self, name, vlan):
        """True when the trunk `name` carries the VLAN `vlan`."""
        t = self.trunks.get(name) or {}
        allowed, native = t.get("allowed"), t.get("native")
        if allowed is None or native is None:
            # The trunk's own lines are not known: assume it carries it, so it counts as a way in.
            return True
        return vlan in allowed or vlan == native

    # --- the guard itself ------------------------------------------------------------------------------------

    def refusals(self, blocks, override=False, wishes=None):
        """What a push of `blocks` would break, in words. Empty when it would break nothing.

        `blocks` is {interface name: [IOS lines]} (cisco12_cfg.render). `override` is the operator's explicit
        "do it anyway": it only lifts the refusal for a port that has a neighbour, which is a thing a person can
        know and the agent cannot. It never lifts the management-path refusals: those are the lock-out itself.

        `wishes` is {interface name: [IOS lines]}: the blocks for the interfaces the guard protects. They are
        never sent (the render keeps them out of the push), but the controller's wish for a protected port is
        exactly what the guard has to refuse, so they are looked at here as well.
        """
        out = []
        mgmt_vlan = self.management_vlan()
        trunks = set(self.protected_trunks())
        svis = set(self.management_svis())
        neighbours = self.port_neighbours()
        # The protected interfaces' own blocks are looked at with the rest: the push never sends them, but the
        # controller's wish for them is what has to be refused.
        seen = dict(blocks)
        for name, lines in (wishes or {}).items():
            seen.setdefault(name, lines)

        for name in sorted(seen):
            lines = seen[name]
            if name in svis:
                out.append(f"{name}: the management interface would be changed")
                continue
            if name in trunks:
                # The trunk's own lines are checked here: the native VLAN, the allowed list and the mode.
                out += self._trunk_refusals(name, lines, mgmt_vlan)
            if name not in svis and any(ADDRESS_RE.match(l.strip()) for l in lines):
                out.append(f"{name}: an address would be changed on a protected path")
            # A port a neighbour is behind must not be shut without the operator saying so.
            if not override and name in neighbours:
                shut = [l.strip() for l in lines if SHUT_RE.match(l.strip()) and not l.strip().startswith("no ")]
                if shut:
                    who = ", ".join(neighbours[name]) or "a device"
                    out.append(f"{name}: {who} is behind this port; shutting it needs the override")
            # A trunk that carries the management VLAN must not be shut while it is the last one that does:
            # shutting it takes the agent off the switch, which is the lock-out this guard exists for. The
            # override does not lift this one: it is the management path, not a thing a person can know. While
            # another trunk still carries the management VLAN, the agent keeps its way in, so shutting this
            # one is the neighbour's business and the override above is the one that decides it.
            if name in trunks:
                shut = [l.strip() for l in lines if SHUT_RE.match(l.strip()) and not l.strip().startswith("no ")]
                if shut and self.last_management_trunk(name):
                    out.append(f"{name}: the last trunk that carries the management VLAN would be shut")
        # A VLAN the agent connects through must not be removed from the switch.
        wanted = blocks.get("global") or []
        for line in wanted:
            m = re.fullmatch(r"no vlan (\d+)", line.strip())
            if m and int(m.group(1)) in set(self.protected_vlans()):
                out.append(f"VLAN {m.group(1)}: the VLAN the agent connects through would be removed")
        return out

    def _trunk_refusals(self, name, lines, mgmt_vlan):
        """What a trunk's own lines would break: its native VLAN, its allowed list and its mode."""
        out = []
        native, allowed = None, None
        for line in lines:
            m = NATIVE_RE.match(line.strip())
            if m:
                native = int(m.group(1))
            m = ALLOWED_RE.match(line.strip())
            if m:
                allowed = _vlan_set(m.group(1))
        if mgmt_vlan is not None:
            if native is not None and native != mgmt_vlan:
                out.append(f"{name}: native VLAN {native} would not carry the management VLAN {mgmt_vlan}")
            if allowed is not None and mgmt_vlan not in allowed:
                out.append(f"{name}: the management VLAN {mgmt_vlan} would be taken off the trunk")
        # The trunk's mode is the agent's way back in, so it is not changed either.
        if any(MODE_RE.match(l.strip()) and "trunk" not in l for l in lines):
            out.append(f"{name}: the trunk's mode would be changed")
        return out

    def port_neighbours(self):
        """{interface: [neighbour names]}: the ports a device is seen behind."""
        return {k: v for k, v in self.neighbours.items() if v}


def _vlan_set(text):
    """'1,20-22' -> {1, 20, 21, 22}. """
    out = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        try:
            lo, hi = int(a), int(b or a)
        except ValueError:
            continue
        if lo <= hi:
            out.update(range(lo, hi + 1))
    return out


def from_answers(svis, trunks, neighbours, agent_vlan=None, agent_address=None):
    """A Discovery from what the read path saw.

    `neighbours` is the inform's lldp_table (a list of dicts with "local_port_idx" and "system_name"), or
    {interface: [names]}. `trunks` is parse.trunks()'s answer.
    """
    nb = {}
    if isinstance(neighbours, dict):
        nb = {k: list(v) for k, v in neighbours.items()}
    else:
        for n in neighbours or ():
            name = n.get("local_port_name") if "local_port_name" in n else None
            if not name:
                continue
            nb.setdefault(name, []).append(n.get("system_name") or "a device")
    return Discovery(svis, trunks, nb, agent_vlan, agent_address)
