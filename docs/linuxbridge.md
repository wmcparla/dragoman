# Linux bridges

**Read-only, a starting point.** The container reports the physical ports of a transparent Linux bridge as one
switch. The gateway keeps routing. A separate collector supplies a file. The backend has no login on the bridge
host, cannot apply a configuration or restart it, and does not seed the controller. Placement on the map still
needs a controller test.

## What fits

- One Linux bridge with two or more physical Ethernet members. The collector reads existing LLDP information from
  `lldpd`. Each mapped port must report the same MAC as the local LLDP chassis ID. The ID may have subtype `local`.
- Optionally, more bridges whose members are 802.1Q interfaces over those physical ports, one tag per bridge.
  All these bridges must have `vlan_filtering` off. The collector follows each VLAN interface's lower link and tag,
  so a renamed interface works too.
- No bonds, virtual switch ports, VLAN-aware bridges, router mode or firewall management. Only the base bridge's
  physical interfaces contribute link state and traffic counters.

## Collect a reading

On the bridge host, with Python 3, `ip` and `bridge` from iproute2, sysfs and permission to run the two
`lldpcli -f json0 show` queries (`interfaces` and `neighbors`), run the standalone
[collector](../tools/linuxbridge-snapshot.py) from a private directory outside the repository.
Replace `br0` with the base bridge. Use `--lldpcli /path/to/lldpcli` if needed.

```sh
umask 077
mkdir -p readings
python3 /path/to/dragoman/tools/linuxbridge-snapshot.py br0 >readings/next && mv readings/next readings/snapshot.json
```

The file contains client and neighbour MACs. Keep it private. Have one writer refresh it
about every 10 seconds. Replace it by rename on the same filesystem so the container always sees a complete file.
Keep the clocks in sync. If a different machine runs the container, supply the file there over an authenticated
connection. Check the remote host's identity and restrict the collector to the reads it needs. Do not give the
container a login on the bridge or access to the LLDP socket.

## Show it in a lab

Copy [linuxbridge.env](../examples/linuxbridge.env) to `switch.env` outside the repository.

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
[disposable controller](testing.md#lab-controller). The following assumes
the current directory holds `switch.env` and the private `readings` directory. The container's uid 1000 must be able
to read it. Mount the **directory** so an atomic replacement reaches the container. Substitute the lab controller's IP.

```sh
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
    --env-file switch.env -e INFORM_URL=http://192.0.2.1:8080/inform -e DEVICE_SSH_PORT=2222 \
    -v linuxbridge-lab:/state -v "$PWD/readings:/run/linuxbridge:ro" dragoman:test
```

The agent waits for a complete first reading with the expected ports and chassis. On a later failure the last good
reading is usable only until it is 60 seconds old. A reading more than 15 seconds in the future or larger than
4 MiB is refused. The agent resumes on the next good reading. Repeated readings can give uneven rates in UniFi.

## What was tested

The collector read a Firewalla Gold SE in bridge mode (image 2.0311, Linux 5.10.110). Its bundled `lldpcli` needed
privileged access for the two reads. It reported a common chassis ID and both LLDP neighbours. Four physical ports
served a base bridge and eight VLAN bridges. The two live links ran at 1 and 2.5 Gb/s. Network 11.1.65 on a UDM Pro
already saw that chassis on both neighbouring devices before any adoption.

A reading with addresses and VLAN numbers replaced went through the agent with recorded adoption, configuration
and forget replies. The unit tests simulate the Linux commands and sysfs. **No controller has adopted the bridge
in these tests.** Check whether the map draws it once, shows the correct port labels with MAC-valued LLDP port IDs
and leaves the management client's fixed address intact. See [#205](https://github.com/wmcparla/dragoman/issues/205).
