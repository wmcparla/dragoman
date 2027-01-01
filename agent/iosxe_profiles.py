"""Finite, per-port IOS XE policies. UniFi expands port profiles into system_cfg.
Never use a controller's profile name as a command or as authority to add a VLAN.
"""

import re
from typing import NamedTuple

import portcfg
from iosxe_poe import require_model_ports
from iosxe_port_cli import Profile
from iosxe_power import PowerError


class InvalidProfile(ValueError):
    """Only locally generated explanations can reach the log."""


def _require(condition, reason):
    if not condition:
        raise InvalidProfile(reason)


def _number(text, maximum):
    _require(re.fullmatch(r"[1-9][0-9]{0,3}", text) and int(text) <= maximum, "invalid port or VLAN number")
    return int(text)


def _entries(text):
    for item in text.split(","):
        key, sep, value = item.partition(":")
        _require(key and sep and value, "expected name:values")
        yield key, value.split("+")


class Policy(NamedTuple):
    member: str
    indices: list
    rules: dict
    admin: frozenset

    def permit(self, n, profile):
        pair = profile.native, profile.tagged
        _require(pair in self.rules[n], f"port {n}: profile is not allowed")
        return self.rules[n][pair]


def from_env(env):
    """Check cross-setting invariants both at startup and when built directly."""
    protect = portcfg.port_numbers(env.get("IOSXE_PROTECT", ""))
    if env.get("IOSXE_PORT_PASSWORD"):
        _require(env["IOSXE_PORT_PASSWORD"] != env.get("SNMP_COMMUNITY"), "use a separate password for SSH")
    power = env.get("IOSXE_POE_CONTROL") == "1"
    poe = portcfg.port_numbers(env.get("IOSXE_POE_PORTS", "")) if power else set()
    if power and env.get("IOSXE_POE_APPLY") == "1":
        require_model_ports(env, poe, "IOSXE_POE_PORTS")
    _require(not protect & poe, "IOSXE_PROTECT overlaps IOSXE_POE_PORTS")
    _require(not protect or max(protect) <= len(env.get("SNMP_PORTS", "").split(",")),
             "IOSXE_PROTECT contains an unmapped port")
    apply = env.get("IOSXE_PORT_APPLY") == "1"
    if env.get("IOSXE_PORT_CONTROL") != "1":
        _require(not apply, "IOSXE_PORT_APPLY requires IOSXE_PORT_CONTROL=1")
        _require(not protect or power, "IOSXE_PROTECT requires an IOS XE control option")
        return None

    _require(env.get("FIRST_PUSH", "hold") == "hold", "IOSXE_PORT_CONTROL requires FIRST_PUSH=hold")
    for prefix in ("GS348T", "CATALYST", "ARUBA1930"):
        _require(env.get(prefix + "_CONTROL") != "1" and not env.get(prefix + "_WRITE_COMMUNITY"),
                 "IOSXE_PORT_CONTROL requires read-only SNMP and no other VLAN writer")
    _require(env.get("CISCO_REPIN") != "1", "IOSXE_PORT_CONTROL forbids repinning")
    indices = env.get("SNMP_PORTS", "").split(",")
    _require(2 <= len(indices) <= (52 if env.get("IOSXE_SFP_PORTS") else 48)
             and all(re.fullmatch("[1-9][0-9]{0,9}", i) and int(i) <= 2147483647 for i in indices)
             and len(set(indices)) == len(indices), "SNMP_PORTS must list distinct positive ifIndexes")
    _require(env.get("SNMP_UPLINK"), "set SNMP_UPLINK before enabling profile control")
    uplink = _number(env["SNMP_UPLINK"], len(indices))
    member = env.get("IOSXE_PORT_MEMBER", "")
    _require(re.fullmatch("[1-8]", member), "set IOSXE_PORT_MEMBER to the physical stack member")
    if power:
        _require(member == env.get("IOSXE_POE_MEMBER"), "IOSXE_PORT_MEMBER and IOSXE_POE_MEMBER must match")
        _require(apply == (env.get("IOSXE_POE_APPLY") == "1"), "preview both writers or enable both explicitly")
    if apply:
        for key in ("IOSXE_PORT_USER", "IOSXE_PORT_PASSWORD", "IOSXE_PORT_HOST_KEY"):
            _require(env.get(key), f"{key} required to apply port changes")
        if power:
            _require(env["IOSXE_PORT_HOST_KEY"] == env.get("IOSXE_POE_HOST_KEY"), "SSH fingerprints differ")
            _require(env["IOSXE_PORT_USER"] != env.get("IOSXE_POE_USER")
                     and env["IOSXE_PORT_PASSWORD"] != env.get("IOSXE_POE_PASSWORD"),
                     "use distinct SSH identities for ports and power")

    profiles = {}
    for name, values in _entries(env.get("IOSXE_PORT_PROFILES", "")):
        _require(re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,31}", name) and name not in profiles,
                 "expected unique IOSXE_PORT_PROFILES labels")
        ids = [_number(v, 4094) for v in values]
        _require(len(ids) == len(set(ids)), "duplicate VLAN in IOSXE_PORT_PROFILES")
        profile = Profile(True, ids[0], frozenset(ids[1:]))
        try:
            profile.validate()
        except PowerError as exc:
            raise ValueError("unsupported IOSXE_PORT_PROFILES VLAN list") from exc
        pair = profile.native, profile.tagged
        _require(pair not in profiles.values(), "ambiguous IOSXE_PORT_PROFILES")
        profiles[name] = pair

    rules = {}
    for key, names in _entries(env.get("IOSXE_PORT_RULES", "")):
        n = _number(key, len(indices))
        _require(n not in rules and n != uplink and n not in protect and n not in poe,
                 "IOSXE_PORT_RULES includes an uplink, duplicate, protected or PoE-managed port")
        _require(len(names) == len(set(names)) and set(names) <= profiles.keys(),
                 "IOSXE_PORT_RULES needs distinct known profiles")
        rules[n] = {profiles[name]: name for name in names}
    admin = portcfg.port_numbers(env.get("IOSXE_PORT_ADMIN", ""))
    _require(admin <= rules.keys(), "IOSXE_PORT_ADMIN needs a rule for each port")
    if apply:
        require_model_ports(env, rules, "IOSXE_PORT_RULES")
    return Policy(member, indices, rules, admin)


class Snapshot(NamedTuple):
    profiles: dict
    other: dict
    power: dict
    explicit: set

    def verify_transition(self, n, previous, admin):
        old, new = previous.profiles[n], self.profiles[n]
        if old.enabled != new.enabled:
            _require(n in admin and old[1:] == new[1:] and (n, "status") in self.explicit,
                     "admin changes need permission, an explicit status and a separate push")
        changed = old.tagged ^ new.tagged
        if old.native != new.native:
            changed = changed | {old.native, new.native}
        _require(all((n, vid) in self.explicit for vid in changed),
                 "each changed VLAN needs an explicit per-port mode")


def snapshot(text, policy, power_ports):
    """Translate only complete, unambiguous profiles. Keep the surrounding switch
    settings as a fence against an unrelated change arriving in the same push.
    """
    kv, other, power = {}, {}, {}
    slots, overrides, explicit = {}, set(), set()
    for line in text.split("\n"):
        key, sep, value = line.removesuffix("\r").partition("=")
        if not key.strip().lower().startswith("switch."):
            continue
        _require(sep and key == key.strip().lower() and key not in kv and value == value.strip(),
                 "duplicate or ambiguous port setting")
        kv[key] = value
        if not key.startswith(("switch.port.", "switch.vlan.")):
            other[key] = value
            continue
        match = re.fullmatch(r"switch\.port\.([0-9]+)\.([a-z0-9_.-]+)", key)
        if match:
            n, field = _number(match[1], 256), match[2]
            if n in power_ports and field == "poe":
                power[n] = value
                continue
            if n in policy.rules and field in ("status", "pvid"):
                continue
        else:
            match = re.fullmatch(r"switch\.vlan\.([0-9]+)\.([a-z0-9_.-]+)", key)
            _require(match, "unrecognised port or VLAN field")
            slot, field = _number(match[1], 4094), match[2]
            slots.setdefault(slot, {})
            if field in ("id", "status", "mode"):
                slots[slot][field] = value
            elif field.startswith("port."):
                m = re.fullmatch(r"port\.([0-9]+)\.mode", field)
                _require(m, "unknown per-port VLAN setting")
                n = _number(m[1], 256)
                if n in policy.rules:
                    overrides.add((slot, n))
                    continue
        other[key] = value

    vlans = {}
    for slot, fields in slots.items():
        vid = _number(fields.get("id", ""), 4094)
        _require(vid not in vlans and fields.get("status", "enabled") == "enabled",
                 "missing, duplicate or disabled VLAN")
        vlans[vid] = slot
    _require(vlans, "no VLAN definitions")
    # Match the project's translator, but reject contradictory native VLANs,
    # ambiguous modes and omitted fields before accepting its defaults.
    config, _ = portcfg.parse(text, len(policy.indices))
    profiles = {}
    for n in policy.rules:
        prefix = f"switch.port.{n}."
        status = kv.get(prefix + "status", "enabled")
        if prefix + "status" in kv:
            explicit.add((n, "status"))
        _require(kv.get(prefix + "opmode") == "switch" and status in ("enabled", "disabled"),
                 f"port {n}: expected a complete switch port profile")
        port = config.ports[n]
        _require(not (port.lag or port.mirror is not None or port.isolated or port.speed or port.egress),
                 f"port {n}: unsupported port policy")
        native = []
        for vid, slot in vlans.items():
            if (slot, n) in overrides:
                explicit.add((n, vid))
            mode = (kv[f"switch.vlan.{slot}.port.{n}.mode"] if (slot, n) in overrides
                    else slots[slot].get("mode"))
            _require(mode in ("untagged", "tagged", "exclude"), f"port {n}: unknown or missing VLAN mode")
            if mode == "untagged":
                native.append(vid)
        _require(native == [port.native] and kv.get(prefix + "pvid", str(port.native)) == str(port.native),
                 f"port {n}: expected one matching native VLAN")
        profile = Profile(port.enabled, port.native, port.tagged)
        policy.permit(n, profile)
        profiles[n] = profile
    return Snapshot(profiles, other, power, explicit)
