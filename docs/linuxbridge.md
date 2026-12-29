# Linux bridges

**Read-only, a starting point.** The container reports the physical ports of a transparent Linux bridge as one
switch. UniFi Network showed a [Firewalla Gold SE](#firewalla-gold-se) in bridge mode between a UDM Pro
and a USW Pro Aggregation. The gateway keeps routing. Each read runs one command over SSH. The backend cannot
apply a configuration or restart the bridge and does not seed the controller.

## What fits

- One Linux bridge with two or more physical Ethernet members. The collector reads existing LLDP information from
  `lldpd`. Each mapped port must report the same MAC as the local LLDP chassis ID. The ID may have subtype `local`.
- Optionally, more bridges whose members are 802.1Q interfaces over those physical ports, one tag per bridge.
  All these bridges must have `vlan_filtering` off. The collector follows each VLAN interface's lower link and tag,
  so a renamed interface works too.
- No bonds, virtual switch ports, VLAN-aware bridges, router mode or firewall management. Only the base bridge's
  physical interfaces contribute link state and traffic counters.
- Every live port must report its speed and duplex in sysfs. If either is unknown, the agent logs the port name
  and rejects the whole reading.
- Every port is reported as copper, an SFP port too. A link faster than 2.5 Gb/s keeps its real speed but has the
  port type of a gigabit port. How UniFi draws these has not been tested.

## Prepare the bridge host

The [collector](../tools/linuxbridge-snapshot.py) uses Python 3, `ip` and `bridge` from iproute2, sysfs and
`lldpcli` with `json0` output. It needs no Python packages. Run it once on the bridge host as the dedicated
reader, replacing `br0` with the base bridge.

    /usr/bin/python3 -I /usr/local/libexec/linuxbridge-snapshot.py br0

The output is one JSON document. Keep it private. It contains learned addresses, neighbours and the local
chassis MAC. The account needs the two LLDP reads below. If the socket requires extra privileges, use
`--sudo-lldp --lldpcli /usr/sbin/lldpcli` on the collector command and allow the reader to run only these
exact commands without a password, with the actual absolute path of `lldpcli` on your host.

    /usr/bin/timeout 4 /usr/sbin/lldpcli -f json0 show interfaces
    /usr/bin/timeout 4 /usr/sbin/lldpcli -f json0 show neighbors

`timeout` runs as root so it can end a stalled LLDP query after four seconds. The collector gives each command
five seconds to reply. If `sudo` stalls before it starts the timer, the collector stops waiting. The reader may
lack permission to stop `sudo` itself, so check the host for stuck processes if these failures repeat.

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
3. List every physical member in `LINUXBRIDGE_PORTS`, in the order you want in UniFi. In the example `eth0` is
   fourth, so `LINUXBRIDGE_UPLINK=4`. Check the cabling. On an inline bridge the port with the most learned
   addresses often leads away from the gateway.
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
It waits for a complete first reading with the expected ports and chassis. On later failures it can repeat the
last good reading for up to ten minutes, then stops informing until a read succeeds.

## What was tested

### Firewalla Gold SE

Network 11.1.65 on a UDM Pro adopted the agent as a USW Flex XG (`USFXG`). Both neighbours already reported
the Gold SE's chassis MAC over LLDP. With **Labels → Wired** on, the map showed both port pairs.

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
Four physical ports served a base bridge and eight VLAN bridges. Both queries to its bundled `lldpcli`
worked with `sudo -n -- /usr/bin/timeout 4`. A temporary SSH server supplied fresh readings to the agent
after removing all learned addresses. This left client placement from the forwarding table untested on
the UDM Pro. No collector, forced key or sudoers rule was installed on the Gold SE.

### Isolated tests

A separate Ubuntu container gave an unprivileged reader the two exact sudo rules above. A simulated `lldpcli`
that slept for 20 seconds stopped after four. The untimed command was refused and the next timed query worked.

In an earlier isolated lab, before the collector used `timeout`, a forced SSH command returned a
[scrubbed reading](../tests/fixtures/linuxbridge-gold-se.json).
Self-hosted Network 10.6.109 adopted the agent as a USW Flex XG (`USFXG`). Port Manager showed four ports.
Two were down, port 4 was the 1 Gb/s uplink and port 1 ran at 2.5 Gb/s. The agent kept its adoption across a restart.
When a simulated port was administratively down, asking Network to enable it left it down.

Two simulated neighbours reported the bridge's chassis MAC and gave MAC addresses as LLDP port IDs. With
reports from both ends, the map labelled both port pairs correctly. A separate client for the chassis MAC
disappeared from the map after about five minutes. Its record kept the fixed IP. The lab had no DHCP server.

See [#205](https://github.com/wmcparla/dragoman/issues/205).
