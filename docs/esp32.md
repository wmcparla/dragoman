# An unmanaged switch: TP-Link TL-SG108 with an ESP32

> **An experiment.** One TL-SG108 (hardware 4.20) runs this way in a lab with UniFi Network 10.6.109: shown, and with `--apply` changed from UniFi. It means opening the
> switch and connecting wires to its board. Don't put it on a network you need.

The TL-SG108 has no web page, no address and no login, so there is nothing for the container to talk to. Its switch chip can still do most of what a managed
one can: an ESP32 on two of its wires reads it, and is itself the UniFi device. No other computer is involved.

It appears as a UniFi Switch 8 (`US8`) with its ports, link speeds, traffic, errors and learned addresses. With `--apply` UniFi also sets:

| In UniFi | On the switch |
|---|---|
| Networks: native and tagged, per port | VLANs in the chip. A frame of a network the port is not in is dropped. U9 loads a packet rule that breaks this for one address, 239.255.255.250 (SSDP, how devices announce themselves); with `--apply` the firmware turns the rule off |
| Port off | the port's own circuitry is switched off |
| Speed held to 10, 100 or 1000 Mbit/s | only that speed is offered to the other end, so both settle on the same duplex |
| Isolation | isolated ports do not reach each other |
| Egress rate limit | in steps of 8 kbit/s |
| Storm control for broadcast, multicast and unknown unicast | in frames a second; limits in percent are not offered |
| Spanning tree | rapid spanning tree, with the switch's priority, and per port: edge port, BPDU guard, or no part in it ("Spanning tree", below) |
| 802.1X: MAC Address, or closed (Force Unauthorized) | each device is asked about at a RADIUS server, which may name its network ("802.1X", below). Not the ways in which a device logs in |
| Mirroring | one, both directions. The port that shows the copy carries nothing else |
| Locate, Restart | all port lights go on and off, a second each; the chip starts anew and the links drop for about three seconds |

Not there: link aggregation, loop protection by keepalive, IGMP snooping, 802.1X with a login and ACL rules.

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

**Read U9 before anything else and keep the copy.** This firmware never means to write to U9, but U9 is not protected: whoever speaks on the wires while the chip loads from it can damage
it. An earlier version did, 57 bytes of it, and the switch could not start any more until they had been put back from the copy. Since then the firmware listens before it speaks. MicroPython can read U9:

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

The switch then waits in UniFi to be adopted. **Adopt it without `--apply` first.** Then run `setup.py` again with `--apply`: the controller sends its config and the switch takes it at
once. While it applies, a new adoption is refused, because the key a device answers to before its adoption is public.
 Until it is, it reports an address that nothing uses, because a controller that can reach the reported one tries to adopt over
SSH, which this agent does not have.

**Security:** the Wi-Fi password, the key from the controller and the RADIUS secrets are on the board unencrypted, and the board is inside a box anybody can carry off. Use a network for such devices,
and let the ESP32 reach only the controller's port 8080. If it has an update key, let only the machine that sends updates reach its port 3232.

## New firmware over Wi-Fi

The first load goes over USB. After that the board takes new firmware over Wi-Fi, if it was given a key:

    export UPDATE_KEY=$(openssl rand -hex 32)     # keep it: the board does not show it again
    python tools/setup.py ... --port /dev/ttyUSB0
    python tools/update.py 192.0.2.98 build/dragoman-esp32.bin

- **Without a key nothing listens.** With one, the board listens on TCP port 3232. Before it writes anything the sender has to prove that it has the key, for this connection and this very image
  (HMAC-SHA256 over a number the board draws, the length and the SHA-256). The image is sent in the clear; it holds no secrets.
- It goes to the half of the flash that is not in use. An image that breaks off or arrives changed is dropped, and the board goes on as it is.
- One sender is served at a time. It has 5 seconds to prove itself and three minutes for the image; then the next one has its turn. Somebody who connects over and over can still keep
  updates out, which is one more reason to let only your own machine reach the port.
- **New firmware is on trial** until it has read the switch and the controller has answered, sealed with the board's key. If it crashes before that, or five minutes pass, the board goes back to the
  firmware before. So does a board that is not adopted, unless it is adopted within those five minutes: until then the controller answers `404`, which has no seal.
- The settings, the adoption and the config stay. The switch goes on by itself while the board restarts; with spanning tree on, the ports are shut for some seconds as after every start of the board,
  and some ten seconds longer if the new firmware brings another program for the switch chip ("Spanning tree", below).
- **From a version without this** (one `factory` partition): one more load over USB, with `idf.py flash`. It leaves the settings and the adoption as they are; `setup.py` adds the key.

## What it does

- Reads the whole switch in about 5 seconds before every message to the controller. A value that holds still is read until two readings agree.
- Stops reporting while the switch does not answer, so UniFi shows it as disconnected.
- Gives an exchange with the controller 20 seconds in all. An answer that is not whole by then is dropped, and the board asks again.
- Keeps the rules of the container agent: the key is taken only while it has none, answers must be sealed with it, and an old answer played back is ignored (`docs/protocol.md`, "Adoption").
- **Without `--apply` it changes nothing in the switch**: the only registers it writes are those that unlock the ID and say what to look up. It claims no feature, and reports a
  pushed config as taken without applying it.
- When UniFi asks for a firmware update, nothing is downloaded or installed: the board reports the version it was asked for from then on and starts again once, so UniFi
  stops offering it. The version is kept over restarts and a Forget. It says nothing about the firmware on the board.

With `--apply`:

- It works out what the chip should hold for the whole config, writes what differs and reads it back. Only then is the config reported as applied; until then UniFi shows the switch as
  provisioning, with the reason.
- It looks again every 5 seconds or so. **The chip forgets everything when it loses power**, and the board then puts the config back. Until it has (3.5 seconds after the board started, in
  the one try) the switch passes everything to every port, as an unmanaged one does. The config is kept on the board, so this needs no controller.
- A config is refused, and the last good one kept, if it would switch the uplink port off, make it a mirror or leave it without a network. Taking one network off the uplink is not
  refused. The ESP32 has its own way to the controller over Wi-Fi, so a mistake can be put right in UniFi, unless its access point hangs on this switch.
- An unmanaged switch passes every VLAN. With `--apply` it passes those UniFi has.
- To go back to an unmanaged switch: run `setup.py` without `--apply` and take the switch's power away for a moment. A Forget leaves the settings until then.

Its messages are sealed but not compressed (flags `0x09`), about 7 KB with a few addresses learned; Network 10.6.109 takes that. At most 128 addresses are reported.

## Spanning tree

The ESP32 cannot send a packet through the switch: it has two control wires. But the chip has a processor of its own, an 8051 with a network port, which the TL-SG108 leaves switched
off. The ESP32 loads a program of 1604 bytes into it over the same two wires (`carrier/carrier.c`, by `main/tree.c`) and starts it. It passes spanning tree packets between the ports and
a mailbox of registers, and decides nothing. The decisions are made on the ESP32 (`main/stp.c`, IEEE 802.1D-2004). U9 is not written: without power the program is gone and is loaded again.

- When spanning tree comes on, after a power cut too, all ports in it are shut until the program is loaded and the tree stands: some ten seconds, and for a device
  without spanning tree three more. **Before that, from the moment the switch has power until the board has started and put its config back, every port is open.**
- If the board stops, the ports stay as they are.
- A port that hears its own packets, because of a loop behind it in a switch without spanning tree, is kept shut while it does. UniFi shows that as a loop. The standard has no answer to it.
- BPDU guard shuts a port to all traffic when a spanning tree packet comes in, until its link goes down or its setting changes. The chip still passes the port's spanning tree packets to its
  processor, and from there to the board, which drops them: which register would stop them for one port alone is not known.
- **A device that sends many spanning tree packets does not crowd out those of the other switches**, with BPDU guard on its port or without: the board can fetch about three a second, and the port
  that has waited longest goes first. There is an end to it, which has not been measured: every packet takes the chip's processor some time, and when more come than it can look at, its buffer
  fills up and packets of all ports are lost. BPDU guard does not help against that.
- A device without BPDU guard on its port that claims to be a switch with an open port and a worse way to the root has its own port shut while it goes on, as the standard has it.
- **The other switch may have BPDU guard on the port that leads to this one, and will then shut it**, because a switch that speaks spanning tree has appeared there. Switch it off for that port
  first. If UniFi manages the other switch and its automatic edge detection is on, that takes two settings on the port: BPDU guard off and edge off. With edge on auto, UniFi takes the ESP32 for
  a device at the end of the line and turns both back on in the config it sends, though the port's own setting still says off.
- Two gaps in the standard are closed: an agreement that names another root than ours is not taken, and a root port that becomes designated asks before it stays open. Both led to loops of some
  tenths of a second in `test/stp_test.c`. One is left, as in every switch that follows the standard: when the root is lost, old news of it can go round for some seconds and close a
  loop meanwhile.

## 802.1X

By address only (MAC authentication): the setting **MAC Address** of a port. A config with a port on Credentials or Multiple Credentials is refused, because those need the device's own packets
carried to the server, and what passes through the switch's processor is too small for them. **An address can be copied, so this is order, not security.**

The chip does the keeping out (`main/door.c`): on a guarded port it drops the frames of every address that is not marked in its table, notes the address, and takes the mark off when the address
turns up on another port. The board reads who knocked, asks (`main/radius.c`) and marks who may in (`main/access.c`). The rules are those of [dragoman on OpenWrt](switch.md):

- The server is asked with the address as name and password, twelve upper-case digits, as UniFi's own RADIUS server has it. An answer without a right Message-Authenticator is ignored.
- A network the server names takes the place of the port's own ones, untagged. **A port is in one network at a time:** a device that belongs in another one than who is there already stays out.
- A refused device goes to the fallback network, if there is one, and gives way to one that is let in. It is asked about again every minute, or every five in the fallback network.
- No server answers: a new device waits, and who is in stays in, also over a restart of the board. Only a session the server gave an end is over then.
- Unplugging ends it, however short.
- Where nobody is let in the port passes nothing at all, but it can still be sent broadcasts.
- The uplink is never guarded, and spanning tree works on a guarded port.

**What to expect:** a device usually gets in some four seconds after its first packet, at times nine, and what it sends until then is lost. The server is asked over Wi-Fi. At most 16 devices on a port are remembered.

**Known gaps:** after a power cut every port is open until the board has put its config back, guarded ones too. On a port where somebody is in, one frame of an address let in on *another* guarded
port passes before the chip takes the mark off. Somebody on a guarded port can send with the address of a device elsewhere, and the switch then looks for that device on his port until it speaks
again, as with any switch that learns addresses.

## Proven, and not

On a TL-SG108 4.20 with an ESP32-D0WD-V3, against Network 10.6.109: adopted over inform, Connected over Wi-Fi with no other computer, the link and counters of the port in use, Forget and
a new adoption, still adopted after a restart, Restart from UniFi, and the config put back after a reset of the chip. It has run for six hours at a time, not days.

**Changes, with one cable plugged in.** The chip has a packet generator, and an empty port can be told that it has a link. So the settings were made in UniFi, and then 121,600 broadcasts a second
of 1000 bytes were sent in at front port 1 and counted at the others:

| Port | Set in UniFi | Came out |
|---|---|---|
| 1 | network A, broadcasts limited to 1000 a second | |
| 2 | network A tagged, limited to 5 Mbit/s | 5.04 Mbit/s |
| 3 | network B | nothing |
| 5, 7 | network A | 1000 a second |
| 6 | mirror of port 1 | all of it, 973 Mbit/s |
| 8, the uplink | neither network | nothing |

**Spanning tree:** a switch with ustpd at the other end of the cable proposed, was answered and took the answer, and this switch took its port to it as the root port half a second after
spanning tree came on. UniFi shows the right root and port 8 as the root port. After a Restart from UniFi the port forwarded again within 25 seconds. Packets were sent and received on a port
that is shut. In made-up networks of 7 switches with cables coming and going, 400 of them, there was no loop but the one kind above. With a cable from port 4 to port 6 this switch kept 4
open and shut 6 as a backup port, and traffic to the network stayed at a few packets a second.

The program in the chip has changed since then and has **not run on a switch yet**: whose packet goes first. That a newer program replaces one that still runs was seen on the switch, twice.
In `test/tree_test.c`, a simulation with the time each transfer over the two wires takes, a port sends 2, 50, 200 and 1000 spanning tree packets a second for two minutes, with BPDU guard and
without. The way to the root stays open, the port is heard, and BPDU guard shuts it. Before, the way was shut for 10 seconds at 2 a second and for nearly all of the time at 50.

To see it on a switch: build with "Say on TCP port 3233 what spanning tree sees" (`idf.py menuconfig`, "dragoman") and connect with `nc <the board's address> 3233`. A line each second says for each
port its part in the tree, how many spanning tree packets the chip's program saw (`came`, starts again at 65,536) and how many of them the board looked at (`heard`).
`taken` counts frames of any kind, to 255. The port has no key: only for tests.

**802.1X**, set in UniFi, with the packet generator as the devices and a small RADIUS server on the board itself, 34 steps, 50 broadcasts each: none of a device's came out before it was let
in, all 50 after, in the network the server named and in no other. Refused, belonging elsewhere, on a closed port, after 50 ms without a link: none. Without a server, and right after a
restart of the board, who was in stayed in. The questions were also put to FreeRADIUS 3.2.7, which took them and whose answers were read right; `test/access_test.c` plays 400 made-up
mornings with forged answers and silent servers.

The other two storm limits, isolation, a limit of 100 Mbit/s (100.4 measured) and whether frames leave with a tag were tested the same way with MicroPython. The switch at the other end of the
cable saw a port go off and on and settle on 100 Mbit/s.

**A power cut** of the switch for some ten seconds, with the board still on USB: the port to the network forwarded again 12 seconds after its link was back, and U9 had not changed.

**Two real devices**, one alone in a network of its own: of the other's packets, 60 in 110 seconds, none came out of its port, and none of the 517 multicast packets from the network. Before
the packet rule was off, the device's SSDP announcements did come out, six every 50 seconds. No ping to the other device was lost while the setting changed. Between isolated ports none came
out either.

**Updates over Wi-Fi and the version UniFi asks for**, on the same switch with Network 11.2.51: loaded over USB from the version with one `factory` partition, adoption and config kept. An image of 840 KB
went over in 9 seconds and another key was refused; a device behind the switch missed one ping in 50. An update started in UniFi brought the version it asked for within 90 seconds, and the offer went away.
Tried in Espressif's QEMU only: an image that arrives changed, breaks off, crashes, or never reports to the controller. Each time the firmware before went on. There too: an answer that
comes one byte every seven seconds is hung up on, and the board goes on without a restart.

Not tried: 802.1X with a real device on the port and with the server on another machine, throughput between real devices, a power cut that takes the board along, whether the lights blink since the chip's own blinking turned out to light them steadily, other hardware
versions, Network 11, and the ESP32 inside the case on the switch's own power.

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
| `0x07A8`, `0x07A9`, `0x07AA` | VLANs on; ports that drop frames of a VLAN they are not in; ports that take tagged frames only |
| `0x0728` on, `0x0700` on | nine sets of members and VLAN ID, and which of them is a port's native VLAN |
| `0x000E` + `0x20` × port | bits 4 and 5: 3, as the switch starts, leaves every tag as it came, whatever the VLAN says. 0 lets the VLAN decide |
| `0x08A2` + port | the ports it may send to |
| `0x038C` + 2 × port | egress limit in 8 kbit/s, `0x1FFFF` for none |
| `0x0A40` to `0x0A43` | storm limits on, by port: broadcast, multicast, unknown unicast, unknown multicast. Which meter: `0x0A44`, `0x0A4C`, `0x0A54`, `0x0A5C`. The meters: `0x1400`, and `0x1440` for frames instead of bits |
| `0x121C`, `0x12FB` | mirror: from, to, both directions; the same port as a bit |
| `0x1322` | write 1 to start the chip anew, which loads U9 again; bit 4 holds its processor |
| `0xE000` on | the processor's program memory, a byte each, while bit 1 of `0x1336` is set; bit 5 of `0x130C` turns the processor on |
| `0x0A81`, `0x0A84` | 802.1X by address: ports it is on; what happens to strangers, two bits each, 0 drops them. An entry of table 4 lets its address in with bit 14 of its fifth word |
| `0x1106` | ports that lost their link, kept until a one is written |
| `0x0A00` | port states, two bits each: 1 shut, 2 learning, 3 open |
| `0x0800`, `0x1219`, `0x121A`, `0x131C` | spanning tree packets to the processor, which is port 10; the tag that says the port; its link |
| `0x0001` to `0x000D` + `0x20` × port, `0x1312` + port | packet generator (it stops only with a restart of the chip) and a link by force, for tests |
| `0x06D5` | ports that the packet rules work on; U9 loads one rule, for 239.255.255.250 |
| `0x1C15` | bit 4: flood 239.255.255.0/24 inside the VLAN |
| `0x1B08`, `0x1B0A`, `0x1B0C` | port lights by force, two bits each: 2 off, 3 on. 1 should blink and lights them steadily |
| `0x0A36`, `0x0A39` | write a port's bit to forget its learned addresses; 1 to forget all |

`main/rtl8370.c` has the details. An isolated port gets no mirror copy either, so the firmware leaves the port with the copy out of the isolation.
