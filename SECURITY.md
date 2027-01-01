# Security

Report a vulnerability privately through "Report a vulnerability" on this repository's Security tab, not in a
public issue. Expect an answer within a week; this is a spare-time project.

## Who the agent trusts

Whoever adopts dragoman runs the switch, as far as the backend can change it. What protects that:

- **Before adoption, almost nothing.** The key a new device informs with is public, and so is the `ubnt` / `ubnt`
  login of the container's SSH server. Someone who can answer in the controller's place, or reach that SSH port, can
  adopt the agent first, and someone who can read an adoption over inform learns the new key. A real UniFi device has
  the same weakness. Adopt over a network you trust, with applying off.
- **While applying is on**, the container refuses a new adoption, unless the first push is held (`FIRST_PUSH=hold`,
  `docs/seed.md`) and the adoption keeps it on the controller in `INFORM_URL`. The on-switch agent refuses every
  adoption while `apply` is `1` (since 0.16.0; earlier versions take one): adopt it with `apply '0'`, and set it back to
  `0` to adopt it again after a Forget.
- **After adoption**, answers sealed with the public key are ignored, and the public SSH login cannot move the agent
  to another controller or key. The controller itself is trusted: whoever runs it runs the switch.
- **The host is trusted.** Whoever controls the container's host can read the switch's login, the inform key and, if
  you set one, the controller API key.
- **The path to the switch** depends on the backend. The Catalyst, RouterOS, Juniper, ICX, EdgeSwitch, Dell and SG350 backends pin the switch's
  identity on first use, so the first connection is the one to make on a network you trust. TP-Link Easy Smart,
  Horaco and RTLPlayground switches take their password in clear text, and SNMPv2c sends its community the same way: keep those on a
  management network. A Cisco SG200 belongs there too: its login crosses plain HTTP in a form that anyone who reads it can send
  again, for full access, and nothing proves which switch answers. Its login file (`docs/sg200.md`) is as secret as the password.
- **The web page** (`docs/web.md`, the next release) is there only with `WEB_PORT`. Until a switch is set up, whoever reaches it can set one up. Afterwards it shows
  anybody on the network the state, the ports and the log, without secrets; changing something takes its password (kept as a salted scrypt hash in `web.json`), or the
  switch's own to set a new one. Requests from other websites and by foreign names are refused. It is plain HTTP: for a network you trust, never for the internet.
- **Linux bridges** use a dedicated SSH key restricted to one collector command on the host. Use `restrict` to disable
  terminals and forwarding, and give the reader only the two LLDP queries it needs (`docs/linuxbridge.md`). The
  container pins the host key on first use. Keep the private key and snapshots containing client addresses private.

`docs/protocol.md` ("Adoption", "Lifecycle", "Device SSH") has the details.

## What counts

The agent sits between a controller and a switch and holds credentials for both, so the reports that matter
most are about:

- adoption: anyone other than your controller getting the agent to accept them (`docs/protocol.md`, "Adoption");
- anything the controller sends making the agent run commands on the switch beyond what the setting means, such
  as a crafted port name or VLAN name reaching the IOS CLI;
- secrets (the switch login, the controller API key, the inform key) reaching a log, the state directory or
  the inform;
- the pinned switch identity (`agent/pin.py`) being bypassed;
- the web page (`agent/web.py`) changing something, or giving away a secret, without its password.

Problems in the UniFi controller or in a switch's own firmware should go to their makers.
