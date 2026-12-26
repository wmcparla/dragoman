# An unmanaged switch: TP-Link TL-SG108 with an ESP32

> **An experiment, show only.** One TL-SG108 (hardware 4.20) has been shown in UniFi Network 10.6.109 this way. Nothing set in UniFi reaches the switch,
> although UniFi shows the setting as applied. It means opening the switch and connecting wires to its board.

The TL-SG108 has no web page, no address and no login, so there is nothing for the container to talk to. Its switch chip can still do most of what a managed
one can: an ESP32 on two of its wires reads it, and is itself the UniFi device. No other computer is involved.

It appears as a UniFi Switch 8 (`US8`) with its ports, link speeds, traffic, errors and learned addresses.

## What is in the switch

- **The chip** reports ID `0x6368`, which Realtek's driver calls the RTL8370B family (RTL8370N, RTL8370MB). It is under a glued heatsink, so its
  exact name was not read. Other versions of the TL-SG108 may have another chip: the firmware checks the ID and leaves any other alone.
- **U9**, a 24C16 memory of 2 KB, holds the settings that the chip loads when it gets power: two bytes of length, then pairs of register and value, all low byte
  first (here 299 pairs, and the top bit of the length is set). The published copy of [another TL-SG108](https://github.com/tomazas/RTL8XXX-Switch) has 284 and shares only
  37 registers with this one, so one board's settings are not for another.
- The chip answers on the same two wires, at `0x5C`. Front port 8 is the chip's port 7 (the only one checked).

## What you need

- A TL-SG108 of hardware version 4.x (on the label) that you can do without.
- An ESP32 board with 4 MB of flash. Only the original ESP32 was tried.
- A SOIC-8 test clip, or thin wire and a steady hand.
- A multimeter.

**Not a CH341A programmer:** the common ones put 5 V on the data lines, and this board runs on 3.3 V.

## Wiring

The switch keeps its own power supply, the ESP32 has USB. Pin 1 of U9 is at the white dot.

| U9 pin | ESP32 |
|---|---|
| 4, ground | GND |
| 5, SDA | GPIO 21 |
| 6, SCL | GPIO 22 |
| 1, 2, 3, 7, 8 | nothing |

1. With everything unplugged, put the clip on and check that pin 4 is connected to the metal of the network ports.
2. Power the switch. Pin 8 against pin 4 must read about 3.3 V. **If it reads 5 V, stop.** Unplug it.
3. Connect the three wires, keep both boards off metal, power the switch, then plug in the ESP32. A board lying on metal shorted a USB port here.

**Read U9 before anything else** and keep the copy: with it, the switch's settings can be put back. This firmware never writes to U9. MicroPython can read it:

    from machine import Pin, SoftI2C
    i2c = SoftI2C(scl=Pin(22, Pin.OPEN_DRAIN, Pin.PULL_UP), sda=Pin(21, Pin.OPEN_DRAIN, Pin.PULL_UP), freq=20000)
    copy = b"".join(i2c.readfrom_mem(0x50 + block, at, 32) for block in range(8) for at in range(0, 256, 32))

Do it twice and compare. The wires have no error check, and at 50 kHz a read failed over the clip.

## Building and loading

With [ESP-IDF](https://docs.espressif.com/projects/esp-idf/en/v5.5.7/esp32/get-started/) 5.5, from `esp32/`:

    idf.py set-target esp32
    idf.py build
    idf.py -p /dev/ttyUSB0 flash
    python tools/setup.py --port /dev/ttyUSB0 --ssid my-network --url http://192.0.2.10:8080/inform --uplink 8

`--url` is the controller, by its address; `--uplink` the front port that leads to your network, which the ESP32 cannot find out by itself. The network is WPA2 or WPA3
on 2.4 GHz. `idf.py menuconfig`, "dragoman", has the pins, the host name and the Wi-Fi power. `idf.py monitor` shows its log. If the board does not answer at the default
speed, add `-b 115200`: only that worked with the one used here.

The switch then waits in UniFi to be adopted. Until it is, it reports an address that nothing uses, because a controller that can reach the reported one tries to adopt over
SSH, which this agent does not have.

**Security:** the Wi-Fi password and the key from the controller are on the board unencrypted, and the board is inside a box anybody can carry off. Use a network for such devices,
and let the ESP32 reach only the controller's port 8080.

## What it does

- Reads the whole switch in about 5 seconds before every message to the controller. A value that holds still is read until two readings agree.
- Stops reporting while the switch does not answer, so UniFi shows it as disconnected.
- Keeps the rules of the container agent: the key is taken only while it has none, answers must be sealed with it, and an old answer played back is ignored (`docs/protocol.md`, "Adoption").
- Claims no feature, and takes a pushed config without applying it. The firmware update that UniFi offers is ignored.
- **It changes nothing in the switch**: the only registers it writes are those that unlock the ID and say what to look up.

Its messages are sealed but not compressed (flags `0x09`), about 7 KB with a few addresses learned; Network 10.6.109 takes that. At most 128 addresses are reported.

## Proven, and not

On a TL-SG108 4.20 with an ESP32-D0WD-V3, against Network 10.6.109: adopted over inform, Connected over Wi-Fi with no other computer, the link and counters of the port in use, Forget and
a new adoption, and still adopted after a restart. It has run for minutes, not days.

With MicroPython on the same wires, seen from the switch at the other end of the cable: a port turned off and on, and held to 100 Mbit/s. A port taken out of its VLAN stopped
learning addresses. So changing the switch from UniFi looks possible; it is not written yet.

Not tried: more than one port in use, traffic between two ports in VLANs, other hardware versions, Network 11, and the ESP32 inside the case on the switch's own power.

## Registers

From Realtek's published driver, checked on this switch. All are 16 bits wide. A transfer looks like I2C but is not quite: start, `0xB8` to write or `0xB9` to read, the register's low byte
and high byte, then the value's low byte and high byte. When reading, the direction turns without a second start.

| Register | What |
|---|---|
| `0x13C2` | write `0x0249`, and `0x1300` reads the ID; before that it reads 0 |
| `0x1352` + port | link state: speed in bits 0 and 1 (10, 100, 1000), duplex bit 2, link bit 4 |
| `0x1004`, `0x1005`, `0x1000` to `0x1003` | counters: address, busy, value. Each port has `0x7C` words |
| `0x0500` to `0x0502`, `0x0520` on | tables: command, address, status, data. Table 3 is VLANs, 4 the learned addresses |
| `0x1F00` to `0x1F04`, `0x1D15` | the ports' own registers. Register 0 at `0xA400`: bit 11 turns a port off |
| `0x07A8`, `0x07A9` | VLANs on; ports that drop frames of a VLAN they are not in |
| `0x0A39` | write 1 to forget all learned addresses |

`main/rtl8370.c` has the details.
