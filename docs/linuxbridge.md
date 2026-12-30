# Linux bridges

**Read-only, a starting point.** A Linux host can bridge Ethernet ports to act as a software switch or an
inline firewall. UniFi Network can leave the bridge out of the topology map even when the devices on both
sides see it over LLDP.

The `linuxbridge` backend shows the bridge as one switch in UniFi. It reports physical ports, link speeds,
traffic counters and LLDP neighbours. By default it reports clients learned on VLAN interfaces. Network
can use the bridge's LLDP chassis ID to place it between its neighbours. The gateway keeps routing.

Each poll runs one restricted SSH command on the host. The collector reads bridge membership and learned
addresses with `ip` and `bridge`, link details from sysfs and LLDP data from `lldpd`. It needs no vendor
API. The backend cannot configure or restart the bridge and does not seed the controller.

## What fits

- One Linux bridge with two or more physical Ethernet members. The collector reads existing LLDP information from
  `lldpd`. Each mapped port must report the same MAC as the local LLDP chassis ID. The ID may have subtype `local`.
- Optionally, more bridges whose members are 802.1Q interfaces over those physical ports, one tag per bridge.
  All these bridges must have `vlan_filtering` off. The collector follows each VLAN interface's lower link and tag,
  so a renamed interface works too. It leaves out a VLAN interface that has no master or whose master is a VRF. On
  that port the host takes the tag before the bridge sees it. One in a bond, a team or a virtual switch fails the
  whole reading.
- No bonds, virtual switch ports, VLAN-aware bridges, router mode or firewall management. Only the base bridge's
  physical interfaces contribute link state and traffic counters.
- Every live port must report its speed and duplex in sysfs. If either is unknown, the agent logs the port name
  and rejects the whole reading.
- Every port is reported as copper, an SFP port too. A link faster than 2.5 Gb/s keeps its real speed but has the
  port type of a gigabit port. How UniFi draws these has not been tested.

## A two-port bridge

Suppose `br0` joins two Ethernet ports on a Linux host. The gateway connects to `enp1s0` and a downstream
switch connects to `enp2s0`. Set the port order and uplink in your copy of
[linuxbridge.env](../examples/linuxbridge.env) to match the cabling.

```dotenv
LINUXBRIDGE_PORTS=enp1s0,enp2s0
LINUXBRIDGE_UPLINK=1
```

UniFi port 1 now faces the gateway and port 2 faces the switch. List the physical members once, even if
VLAN interfaces such as `enp1s0.20` and `enp2s0.20` form a second bridge. An address learned on
`enp2s0.20` appears on port 2 with VLAN 20. The agent counts traffic only on the physical ports and
leaves out clients learned on the uplink.

## Prepare the bridge host

The [collector](../tools/linuxbridge-snapshot.py) uses Python 3, `ip` and `bridge` from iproute2, sysfs and
`lldpcli` with `json0` output. It needs no Python packages. Run it once on the bridge host as the dedicated
reader, replacing `br0` with the base bridge.

    /usr/bin/python3 -I /usr/local/libexec/linuxbridge-snapshot.py br0

The output is one JSON document. Keep it private. It contains learned addresses, neighbours and the local
chassis MAC.

The agent's log does not show the collector's error. If the collector fails, run it by hand like this to see why,
for example which interface does not fit.

The account needs the two LLDP reads below. If the socket requires extra privileges, use
`--sudo-lldp --lldpcli /usr/sbin/lldpcli` on the collector command and allow the reader to run only these
exact commands without a password, with the actual absolute path of `lldpcli` on your host.

    /usr/bin/timeout 4 /usr/sbin/lldpcli -f json0 show interfaces
    /usr/bin/timeout 4 /usr/sbin/lldpcli -f json0 show neighbors

`timeout` runs as root so it can end a stalled LLDP query after four seconds. The collector gives each command
five seconds to reply. If `sudo` stalls before it starts the timer, the collector stops waiting. The reader may
lack permission to stop `sudo` itself, so check the host for stuck processes if these failures repeat.

The agent reads the bridge before every inform, about every 15 to 35 seconds as the controller asks, over a new
SSH login each time. With `--sudo-lldp` a complete reading also makes two `sudo` calls. A host that logs these, as
most do, finds its login log filling up. On Debian 13 that is the system journal, and `/var/log/auth.log` where
`rsyslog` runs.

Keep the executable and its parent directories outside the reader's control. [Include the arguments in the
sudoers rules](https://man7.org/linux/man-pages/man5/sudoers.5.html) so the reader cannot use `lldpcli` to
make changes. Do not run the whole collector as root or grant unrestricted access to the control socket.

Use a dedicated SSH key with no passphrase. In the reader's `authorized_keys` give the public key an
[OpenSSH forced command with `restrict`](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT).
For `br0` and direct read access, put this on one line with your public key in place of the placeholder.

```text
restrict,command="/usr/bin/env PATH=/usr/sbin:/usr/bin:/sbin:/bin /usr/bin/python3 -I /usr/local/libexec/linuxbridge-snapshot.py br0" ssh-ed25519 REPLACE_WITH_PUBLIC_KEY
```

If needed, put the two LLDP options after `br0` inside the quotes. The reader must not be able to replace the
collector or the key restrictions. The agent requests `dragoman-linuxbridge` without a terminal. The server runs
the fixed command above, ignoring the request text. No interactive shell, forwarding or controller-supplied arguments are needed.

## Show it in a lab

Copy [linuxbridge.env](../examples/linuxbridge.env) to `switch.env` outside the repository.
Set `LINUXBRIDGE_HOST` and `LINUXBRIDGE_USER` to the bridge host and reader. SSH defaults to port 22.
Mount the dedicated private key as `LINUXBRIDGE_KEY_FILE` (default `/run/secrets/linuxbridge`), readable
by uid 1000 with mode `0400` or `0600`. Keep the key outside the checkout.

1. Set `DEVICE_MAC` to a unique, stable agent identity. Use the container's own address for adoption. Keep the
   bridge's management address and DHCP reservation separate. The example poses as a USW Flex XG. Choose a model
   with at least as many ports as the bridge.
2. Set `LINUXBRIDGE_CHASSIS` to the local chassis MAC from `ports` in the reading. Verify it against the LLDP
   neighbour that the adjacent switch sees. The agent reports this as `service_mac`, as on
   [RouterOS](routeros.md#neighbours).
3. List every physical member in `LINUXBRIDGE_PORTS`, in the order you want in UniFi. Set `LINUXBRIDGE_UPLINK`
   to the position of the gateway-facing port, counting from 1. The [two-port bridge](#a-two-port-bridge)
   uses port 1. In the four-port example file `eth0` is fourth, so `LINUXBRIDGE_UPLINK=4`. Check the cabling.
   On an inline bridge the port with the most learned addresses often leads away from the gateway.
4. By default the agent reports clients learned on VLAN interfaces and omits those learned on the base bridge.
   Set `LINUXBRIDGE_NATIVE_VLAN` only when you know the untagged VLAN and every tagged VLAN that crosses the bridge
   has a VLAN interface on each port. A tagged VLAN without one still passes, but the base bridge learns its
   addresses without the tag. The agent would show those clients on the native VLAN. It leaves out local,
   permanent, multicast and uplink entries, and reports a MAC learned on two VLANs on both.

Build with `docker build -t dragoman:test agent/` from the repository root and use a
[disposable controller](testing.md#lab-controller). In this example the agent, controller and SSH server
providing the test reading share an isolated Docker network. The controller connects to the agent on port 22
for adoption. The sysctl below lets the unprivileged agent listen there inside its container. No host
port is published. For other setups see [Networking](deploy.md#networking).

From the private directory with `switch.env` and the dedicated key `reader.key`, substitute the lab
network's name and controller's IP and start the container.

```sh
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
    --network lab-net --sysctl net.ipv4.ip_unprivileged_port_start=0 \
    --env-file switch.env -e INFORM_URL=http://192.0.2.10:8080/inform \
    -v linuxbridge-lab:/state -v "$PWD/reader.key:/run/secrets/linuxbridge:ro" dragoman:test
```

## Identity pinning

The container pins the SSH host key in its state volume on first use. Make that connection on a trusted network
and check the logged fingerprint against the host's key. A different key stops the read before the command runs.
After a verified key change set `LINUXBRIDGE_REPIN=1` for one start, then unset it.

The read timeout is 30 seconds. The agent accepts at most 4 MiB of output with a successful exit status.
The collector lists at most 1024 learned addresses for a port, counting those on its VLAN interfaces. A port with
more is shown without clients and the agent logs its name. The other ports, the counters and the neighbours are
reported as before. Any device on a port can make the bridge learn that many addresses, so the limit keeps one
port from pushing the reading past 4 MiB, which would fail it as a whole. The agent applies the same limit to the
output of a collector that has none, as long as that output stays under 4 MiB. When `bridge` cannot print the table
within the collector's five seconds, no port has its clients listed; a bridge on Linux 6.12 in a virtual machine
needed that long for about 300,000 addresses. On Linux 6.7 and later the bridge can limit what it learns in the
first place: `ip link set br0 type bridge fdb_max_learned 4096`.
It waits for a complete first reading with the expected ports and chassis. On later failures it can repeat the
last good reading for up to ten minutes, then stops informing until a read succeeds.

## What was tested

### Firewalla Gold SE

The first hardware tested was a Firewalla Gold SE, a Linux firewall appliance. In
[transparent bridge mode](https://help.firewalla.com/hc/en-us/articles/1500012304202-Firewalla-Transparent-Bridge-Mode)
it filters traffic between a gateway and a switch while the gateway keeps its routing and DHCP roles.

This was the setup that prompted [#205](https://github.com/wmcparla/dragoman/issues/205). Both neighbours
reported the Gold SE's chassis MAC over LLDP, yet the bridge was missing from the map. Its four physical
ports served a base bridge and eight more bridges over VLAN interfaces. That made it possible to check
how the collector maps several VLANs back to the same physical ports.

Network 11.1.65 on a UDM Pro adopted the agent as a USW Flex XG (`USFXG`). With **Labels → Wired** on,
the map showed both port pairs.

| Link | Map label | Speed on the Gold SE |
|---|---|---|
| UDM Pro port 2 to bridge port 4 | GbE | 1 Gb/s |
| Bridge port 1 to USW Pro Aggregation port 1 | 10 GbE | 2.5 Gb/s |

The second label matched the aggregation switch's SFP+ port. The device panel showed the bridge's copper
port at 2.5 Gb/s. Traffic counters advanced at both ends of both links. Bridge ports 2 and 3 were down.

The agent used its own `DEVICE_MAC` and the bridge's chassis MAC as `service_mac`. After about five minutes
the bridge's management client disappeared from Network's active client list. Its saved record kept the
fixed IP. While the agent was adopted, the UDM Pro acknowledged one natural DHCP renewal for that same
address. The Gold SE and the UDM Pro agreed on the new lease expiry. The client reappeared after Network
forgot the agent.

The collector ran in memory on the Gold SE (image 2.0311, Linux 5.10.110) under an existing account.
Both queries to its bundled `lldpcli` worked with `sudo -n -- /usr/bin/timeout 4`. A temporary SSH server
supplied fresh readings to the agent after removing all learned addresses. This left client placement from
the forwarding table untested on the UDM Pro. No collector, forced key or sudoers rule was installed on
the Gold SE.

The collector has since learned to leave out VLAN interfaces in a VRF. The versions before and after that change ran
in memory on the same Gold SE (Python 3.10), without the agent or a controller. From the same command output they made
the same reading, learned addresses included. The Gold SE has no VRF.

### Simulation and lab tests

In adoption replay with the [two-port example](#a-two-port-bridge), the agent reported two simulated
Ethernet ports and two LLDP neighbours. Adding a bridge over `enp1s0.20` and `enp2s0.20` put the downstream
client on port 2, VLAN 20. The port count and physical traffic counters stayed the same.

A separate Ubuntu container gave an unprivileged reader the two exact sudo rules above. A simulated `lldpcli`
that slept for 20 seconds stopped after four. The untimed command was refused and the next timed query worked.

A Debian 13 virtual machine (Linux 6.12.122) bridged two emulated Intel network cards, which pass the collector's
check for physical ports. The LLDP neighbours were simulated. Frames with the tag of a VLAN interface in a VRF reached
that interface when it was up, and never the bridge from that port. The collector read the rest. With the interface on
one port only, the base bridge learned senders on the other port without the tag. A VLAN interface in a bond, a team,
an Open vSwitch datapath or a VLAN-aware bridge failed the reading, and the error named the interface and its master.

In an earlier isolated lab, before the collector used `timeout`, a forced SSH command returned a
[scrubbed reading from the Gold SE](../tests/fixtures/linuxbridge-gold-se.json).
Self-hosted Network 10.6.109 adopted the agent as a USW Flex XG (`USFXG`). Port Manager showed four ports.
Two were down, port 4 was the 1 Gb/s uplink and port 1 ran at 2.5 Gb/s. The agent kept its adoption across a restart.
When a simulated port was administratively down, asking Network to enable it left it down.

Two simulated neighbours reported the bridge's chassis MAC and gave MAC addresses as LLDP port IDs. With
reports from both ends, the map labelled both port pairs correctly. A separate client for the chassis MAC
disappeared from the map after about five minutes. Its record kept the fixed IP. The lab had no DHCP server.

## Possible extensions

Reports from other Linux hosts would help check how Network places the bridge and its clients. A plain
two-port bridge is a useful case. Include the Linux and Network versions, which ports face which devices
and what the map showed. Keep raw snapshots private. They contain client and neighbour addresses.

For layouts the backend cannot read yet, describe how you would expect the ports to appear in UniFi.

- **[VLAN-aware bridges](https://docs.kernel.org/networking/bridge.html)** — With `vlan_filtering=1`, how
  should the agent match learned addresses to each port's tagged and untagged VLANs?
- **[Bonds](https://docs.kernel.org/networking/bonding.html)** — How should UniFi show a bonded link and
  its physical members without counting the same traffic twice?
- **Virtual ports** — Which `veth` or TAP interfaces belong on the map, and what should UniFi show
  when there is no physical link speed?
