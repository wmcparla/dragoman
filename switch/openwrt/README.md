# Packaging dragoman-switch into an OpenWrt image

What goes on the switch (`docs/switch.md` has what the agent does):

| File on the switch | From |
|---|---|
| `/usr/bin/dragoman-switch` (mode 0755) | the build below |
| `/etc/init.d/dragoman` (mode 0755) | `etc/init.d/dragoman` here: a procd service, restarted 15 s after a crash, its output in the system log |
| `/etc/config/dragoman` | `etc/config/dragoman` here: dry run (`apply '0'`), with placeholders for the controller's address and the MAC |

Build, from `switch/` (Go 1.27; the RTL9302D is MIPS 34Kc, big-endian, without an FPU):

    CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath -ldflags="-s -w" -o dragoman-switch ./cmd/dragoman-switch

With the OpenWrt build system or the Image Builder, put the files under the build's `files/` directory, which is
copied onto the image's root as it is:

    files/usr/bin/dragoman-switch
    files/etc/init.d/dragoman
    files/etc/config/dragoman

and replace `CONTROLLER_IP` and `SWITCH_MAC` in `files/etc/config/dragoman` first, or on the switch afterwards. A
file under `files/etc/config/` replaces the image's default; `/etc/config/dragoman` is not one OpenWrt ships, so
nothing is lost. For a sysupgrade to keep the agent's state (`/etc/dragoman/`: losing it forgets the adoption), list
it in `files/etc/sysupgrade.conf`; check that `sysupgrade -l` on the switch lists `/etc/config/dragoman` as well, and
add it there too if not.

Add `ustp` to the image's packages too: with it the switch runs RSTP (OpenWrt's ustpd), without it the kernel's
slower STP. Storm control, port mirroring and egress rate limits need tc and its modules in the image: add `tc-tiny kmod-sched-core kmod-sched-flower
kmod-sched-act-police` to the image's packages (`DEVICE_PACKAGES`, or the Image Builder's `PACKAGES`). Without them
the agent logs each rule it could not add and the rest works.

The init system starts a service only once it is enabled, which is two links: `etc/rc.d/S99dragoman` and
`etc/rc.d/K10dragoman`, both to `../init.d/dragoman` (`START` and `STOP` in the script). Add them under `files/` to
have the image start the agent on first boot, or enable it on the switch:

    /etc/init.d/dragoman enable
    /etc/init.d/dragoman start
    logread -e dragoman

On a running switch the same three files can be copied in place (`scp -O`, as the switch runs dropbear without an SFTP
server) and the service enabled the same way.

The binary contains the Go standard library (BSD 3-Clause, https://go.dev/LICENSE), unifi-emu (MIT) and
golang/snappy (BSD 3-Clause), whose notices are in the repository's `NOTICE`.
