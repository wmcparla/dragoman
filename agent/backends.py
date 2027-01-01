"""DEVICE_BACKEND -> the backend's class. A module is imported only when its backend is used."""
import importlib
import os

CLASSES = {"cisco": ("cisco", "CiscoBackend"), "routeros": ("routeros", "RouterOSBackend"), "swos": ("swos", "SwosBackend"),
           "swos_full": ("swos_full", "SwosFullBackend"), "tplink": ("tplink", "create_backend"), "zyxel": ("zyxel", "ZyxelBackend"),
           "netgear_web": ("netgear_web", "NetgearWebBackend"), "netgear_nsdp": ("netgear_nsdp", "NetgearNsdpBackend"),
           "horaco": ("horaco", "HoracoBackend"), "rtlplayground": ("rtlplayground", "RtlPlaygroundBackend"), "junos": ("junos", "JunosBackend"),
           "fastiron": ("fastiron", "FastIronBackend"), "sg200": ("sg200", "SG200Backend"), "linuxbridge": ("linuxbridge", "LinuxBridgeBackend"),
           "sg350": ("sg350", "SG350Backend"), "edgeswitch": ("edgeswitch", "EdgeSwitchBackend"), "dellos6": ("dellos6", "DellOs6Backend"), "engenius": ("engenius", "EnGeniusBackend"),
           "mobilityexpress": ("mobilityexpress", "MobilityExpressBackend"),
           "sg300": ("sg300", "Sg300Backend"),
           "edgeos": ("edgeos", "EdgeOSBackend"),
           "cisco12": ("cisco12", "Cisco12Backend")}


def make(kind, state_dir, mac=None):
    """The backend `kind`, from the settings in the environment; None for a kind that is not here."""
    if kind == "homeplug":
        from homeplug import HomePlugBackend
        return HomePlugBackend(os.environ["PLC_SNAPSHOT"], os.environ["PLC_FIRST"], os.environ["PLC_SECOND"])
    where = CLASSES.get(kind)
    if kind == "snmp":
        power = os.environ.get("IOSXE_POE_CONTROL") == "1"
        where = ("gs348t", "GS348TBackend") if os.environ.get("GS348T_CONTROL", "0") == "1" else \
            ("iosxe_ports", "IosXePortsWithPower" if power else "IosXePortsBackend") if os.environ.get("IOSXE_PORT_CONTROL") == "1" else \
            ("iosxe_poe", "IosXePoeBackend") if power else \
            ("catalyst", "CatalystBackend") if os.environ.get("CATALYST_CONTROL", "0") == "1" else \
            ("aruba1930", "Aruba1930Backend") if os.environ.get("ARUBA1930_CONTROL", "0") == "1" else ("snmp", "SnmpBackend")
    return getattr(importlib.import_module(where[0]), where[1])(state_dir, mac=mac) if where else None
