# Linux bridges

**Read-only, a starting point.** The container reports the physical ports of a transparent Linux bridge as one
switch. The gateway keeps routing. Each read runs one command over SSH. The backend cannot apply a configuration or
restart the bridge and does not seed the controller. Placement on the map still needs a controller test.

## What fits

- One Linux bridge with two or more physical Ethernet members. The collector reads existing LLDP information from
  `lldpd`. Each mapped port must report the same MAC as the local LLDP chassis ID. The ID may have subtype `local`.
- Optionally, more bridges whose members are 802.1Q interfaces over those physical ports, one tag per bridge.
  All these bridges must have `vlan_filtering` off. The collector follows each VLAN interface's lower link and tag,
  so a renamed interface works too.
- No bonds, virtual switch ports, VLAN-aware bridges, router mode or firewall management. Only the base bridge's
  physical interfaces contribute link state and traffic counters.

## Prepare the bridge host

The [collector](../tools/linuxbridge-snapshot.py) uses Python 3, `ip` and `bridge` from iproute2, sysfs and
`lldpcli` with `json0` output. It needs no Python packages. Run it once on the bridge host as the dedicated
reader, replacing `br0` with the base bridge.

    /usr/bin/python3 -I /usr/local/libexec/linuxbridge-snapshot.py br0

The output is one JSON document. Keep it private. It contains learned addresses, neighbours and the local
chassis MAC. The account needs the two LLDP reads below. If the socket requires extra privileges, use
`--sudo-lldp --lldpcli /usr/sbin/lldpcli` on the collector command and allow the reader to run only these
exact commands without a password, with the actual absolute path on your host.

    /usr/sbin/lldpcli -f json0 show interfaces
    /usr/sbin/lldpcli -f json0 show neighbors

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
4. Set `LINUXBRIDGE_NATIVE_VLAN` only when you know which VLAN the base bridge's learned addresses belong to.
   Otherwise these addresses are omitted. Tagged addresses come from the VLAN bridges. The agent leaves out
   local, permanent, multicast and uplink entries, and reports a MAC learned on two VLANs on both.
   A VLAN missing from the reading can still pass through the bridge.

Build with `docker build -t dragoman:test agent/` from the repository root and use a
[disposable controller](testing.md#lab-controller). From the private directory with `switch.env` and the
dedicated key `reader.key`, substitute the lab controller's IP and start the container.

```sh
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
    --env-file switch.env -e INFORM_URL=http://192.0.2.1:8080/inform -e DEVICE_SSH_PORT=2222 \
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

The collector read a Firewalla Gold SE in bridge mode (image 2.0311, Linux 5.10.110). Its bundled `lldpcli` needed
privileged access for the two reads. It reported a common chassis ID and both LLDP neighbours. Four physical ports
served a base bridge and eight VLAN bridges. The two live links ran at 1 and 2.5 Gb/s. Network 11.1.65 on a UDM Pro
already saw that chassis on both neighbouring devices before any adoption.

A loopback SSH server returned a [scrubbed reading](../tests/fixtures/linuxbridge-gold-se.json) to the
backend. The controller replies were replayed. Other tests simulate the Linux commands and sysfs. The forced
key was not installed on the appliance. **No live adoption was tested.** The map may lack port numbers when
a peer gives a MAC as its LLDP port ID. Placement between the real neighbours and the management client's
fixed address after adoption remain unverified. See [#205](https://github.com/wmcparla/dragoman/issues/205).
