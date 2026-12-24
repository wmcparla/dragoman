"""The hardware identity a real switch of each UniFi model reports: bootloader, board revision, manufacturer and so on.

payload() reports fields(DEVICE_MODEL). Bootloader, kernel, CPU and required version were read from a real device or
from Ubiquiti's firmware, or are left out. Board revision and manufacturer are read (_UNITS) or, for the models in _GUESSED,
a guess: those of the closest relative that was read (docs/protocol.md, "Hardware identity").

board_rev and manufacturer_id belong to one unit, not to the model: two real USW Flex Minis report 12 and 13, and
makers 2, 61 and 86. Those below are one real unit's.
"""

# One firmware image serves a family of models: its bootloader (from the 7.6.11 image), kernel and CPU.
_FAMILIES = {
    "bcm5334x": ("usw-v1.1.6.122-gd2310f3e", "3.6.5", "armv7l"),
    "bcm5334x-2": ("usw-v1.1.5.121-gb3fb9624", "3.6.5", "armv7l"),
    "bcm5341x": ("usw-USXG_v1.0.2.20-g8c0da400", "3.6.5", "armv7l"),
    "bcm5616x": ("usw-USHR3_v1.0.14.66-g3d8dea0d", "3.6.5", "armv7l"),
    "bcm5617x": ("usw-USGH2_v1.0.9.57-ga106d4bc", "4.4.153", "armv7l"),
    "mscc7514": ("usw-v1.0.8.86-gb70b1311", "4.9.65", "mips"),
    "mvpj4b": ("usw-USAC3_v1.0.10.-1-g28de55b0-dirty", "4.4.52", "armv7l"),
    "rtl838x": ("usw-US_v1.0.38.92-gea489685", "3.18.24", "mips"),
    "rtl838x-um": ("usw-US_v1.0.40.94-g2af5a06a", "4.4.153", "mips"),
    "rtl930x": ("usw-US_v1.0.38.92-gea489685", "3.18.24", "mips"),
    "rtl93xx": ("usw-US_v1.1.3.19-g3998628d", "4.4.153", "mips"),
    "rtl93xx-3": ("usw-US2_v1.0.11.15-gdd3364e6", "4.4.153", "mips"),
    "rtl93xx-wrs": ("usw-WRS_v1.0.2.2-g6521083b", "4.4.153", "mips"),   # from the 7.3.109 image
}

# USWEDxx is the code Ubiquiti's firmware server uses for the model whose system ID is 0xedxx.
_MODELS = {
    "bcm5334x": "US8 US8P60 US8P150 US16P150 US24 US24P250 US24P500 US48 US48P500 US48P750 S28150 S216150 S224250 "
                "S224500 S248500 S248750",
    "bcm5334x-2": "US24PL2 US48PL2",
    "bcm5341x": "USXG",
    "bcm5616x": "US24PRO US24PRO2 US48PRO US48PRO2 US624P US6XG150",
    "bcm5617x": "US648P USAGGPRO USXG24",
    "mscc7514": "USC8 USC8P450",
    "mvpj4b": "US68P USFXG",
    "rtl838x": "USL8LP USL16LP USL16P USL24 USL24P USL48 USL48P",
    "rtl838x-um": "USL8LPB USL8MP USL16LPB USL16PB USL24B USL24PB USL48B USL48PB",
    "rtl930x": "USL8A",
    "rtl93xx": "USLP8P USPM16 USPM16P USPM24 USPM24P USPM48 USPM48P",
    "rtl93xx-3": "USWED72 USPH24P USWED73 USPH24 USWED76 USPXG8P USWED77 USPXG10P",
    "rtl93xx-wrs": "USWED74 WRS3F USWED75 WRS3",
}

# Read from one real unit each: (board_rev, manufacturer_id, required_version); None where the reading lacks it.
_UNITS = {
    "US8P60": (8, 4, "3.7.16"),
    "US16P150": (14, 71, "3.3.13"),
    "US24P250": (7, None, "3.3.1"),
    "US24PRO": (20, 61, "4.3.22"),
    "US24PRO2": (9, 4, "4.0.37"),
    "US68P": (18, 4, "5.46.0"),
    "USC8": (24, 61, "3.9.40"),
    "USFXG": (22, 2, "5.46.0"),
    "USL8A": (14, 86, "5.18.0"),
    "USLP8P": (11, 61, "6.6.18"),
    "USPM16P": (10, 52, "7.0.40"),
    "USXG": (4, 2, "3.7.19"),
}

# GUESSES, not readings: these models report the board revision and manufacturer of the read model on the left, the
# closest in hardware and age. Replace one by an entry in _UNITS when somebody reads the real thing.
_GUESSED = {
    "US8P60": "US8 US8P150 S28150",
    "US16P150": "US24 US24P250 US24P500 US48 US48P500 US48P750 US24PL2 US48PL2 S216150 S224250 S224500 S248500 S248750",
    "US24PRO": "US48PRO",
    "US24PRO2": "US48PRO2",
    "US68P": "US624P US648P US6XG150 USXG24 USAGGPRO",
    "USC8": "USC8P450",
    "USL8A": "USL8LP USL16LP USL16P USL24 USL24P USL48 USL48P USL8LPB USL8MP USL16LPB USL16PB USL24B USL24PB USL48B "
             "USL48PB",
    "USPM16P": "USPM16 USPM24 USPM24P USPM48 USPM48P USWED72 USPH24P USWED73 USPH24 USWED74 WRS3F USWED75 WRS3 "
               "USWED76 USPXG8P USWED77 USPXG10P USWPXG24P",
}

_RELATIVE_OF = {model: read for read, models in _GUESSED.items() for model in models.split()}
_FAMILY_OF = {model: family for family, models in _MODELS.items() for model in models.split()}


def fields(model):
    """The identity fields of the inform for a model code. A model whose firmware was not read reports its bootloader as
    "unknown", as some real UniFi switches do."""
    out = {"bootrom_version": "unknown"}
    if model in _FAMILY_OF:
        bootrom, kernel, machine = _FAMILIES[_FAMILY_OF[model]]
        out = {"bootrom_version": bootrom, "kernel_version": kernel, "architecture": machine}
    board, maker, required = _UNITS.get(model, (None, None, None))
    guess_board, guess_maker, _ = _UNITS.get(_RELATIVE_OF.get(model), (None, None, None))
    for key, value in (("board_rev", guess_board if board is None else board),
                       ("manufacturer_id", guess_maker if maker is None else maker)):
        if value is not None:
            out[key] = value
    if required is not None:
        out.update(required_version=required, required_versions=[required])
    return out
