# SG300: the staged rollout

**No push in this runbook has been run against the real switch through the agent.** The read path has run against it
since 2026-12-30, and the watchdog's own commands (`reload in`, `reload cancel`, `show reload`) and the comparison of
the running config with the startup config were run on it the same day. Every other command the agent would send has
only been checked against the captured output of an SG300-10PP (the captures of 2026-12-24, firmware 1.4.11.4) and
against the project's own emulator, and no real 10.6.x controller has sent this agent a config to apply. Read every step
below as "this is the order to do it in", not as "what happens".

The switch this is written for is in service: it carries the network's access point on gi2 and the trunk to the
switch above on gi7, and the agent reaches the switch **in band**, through that trunk. So a mistake does not take a
bench switch down, it takes the **Wi-Fi down**, and a lock-out cannot be fixed from outside the network it manages.

The order is therefore staged: read-only first, then one spare port, then one VLAN, then the rest, with the access
point's port the last thing to touch. Every stage has a verify command and a rollback.

What the write path does and does not do is in **[sg300.md](sg300.md)**; this page is the order to do it in.

## The settings that decide everything

| Setting | What it is | Default |
|---|---|---|
| `SG300_APPLY` | the master switch: without it the agent reads, whatever the other flags say | `0` |
| `SG300_SAVE` | the agent writes the startup config after a change it confirmed | `0` |
| `SG300_OVERRIDE` | the agent pushes over a change that was made on the switch by hand | `0` |
| `SG300_ALLOW_RELOAD` | the controller's Restart may reload the switch | `0` |
| `SG300_ROLLBACK` | the **watchdog**, in **minutes**: the switch reloads itself if a push cuts the agent off | `30` |
| `SG300_GUARD_NATIVE` | the ports whose untagged VLAN must never change | unset |
| `SG300_GUARD_PORTS` | the ports whose VLAN membership must never change | unset |
| `SG300_WRITE_PORTS` | the **only** ports a push may change: a config that changes any other port is refused whole, and no VLAN is deleted | unset (any port the guard does not protect) |

**All the write flags are off by default.** The table with every setting is in **[deploy.md](deploy.md)**. The
flags are edited in `examples/sg300.env` (or the file your compose stack points at), and the agent is restarted
after each change: `docker compose up -d` again, or `docker compose restart sg300`.

**The rule of the runbook: one flag at a time, and only after the dry run has said what it would do.** With
`SG300_APPLY=0` the agent still parses the controller's config, makes the plan, shows it in the log and sends
nothing. Read that plan before the next stage.

**What the agent says, and where.** The agent's log line is the report:

    translator: port 3: tagged {20, 30, 40} -> {20, 30}; the switch would be told:
      interface gigabitethernet3
      switchport trunk allowed vlan remove 40
    translator: REFUSED on 192.0.2.10: port 2 is the access point's port and its PoE would be turned off
    translator: DRIFT on 192.0.2.10: port 5: name 'Desk' , wanted 'Desk 2'; nothing is sent (SG300_OVERRIDE=1 to push over it)
    translator: 2 change(s) on 192.0.2.10, not saved until they are confirmed
    translator: NOT CONFIRMED on 192.0.2.10 (port 3: tagged {20,30,40} -> {20,30}); the startup config was not written
    translator: watchdog armed on 192.0.2.10: it reloads itself in 120 minutes if nothing disarms it
    translator: watchdog off on 192.0.2.10

`docker compose logs -f sg300` shows them. **`REFUSED` and `DRIFT` are the two lines that stop everything**, and
neither sends a command.

## Stage 0: the console, before anything else

**Before stage 1, and before stage 3 in particular: put a console on the switch.** The SG300-10PP has a **console
port on the front** — a **9-pin D-Sub (DB-9) serial port**, the switch's own terminal — and it works with no network
at all: no IP address, no SSH, no uplink. It takes a serial cable at **115200 bits per second** (from release
1.2.5 of the firmware the switch's autobaud detects the speed when you press Enter). What matters is that there is a
way in that does not go through the network the agent is about to change.

| Way in | What it is | When it is the only way |
|---|---|---|
| **The console port on the front** (DB-9 serial) | the switch's own terminal, independent of the network | after a change that broke the management address, or that broke the trunk the address runs over |
| **A laptop on a switch port, with the management address typed in by hand** | the switch's own SSH, if the LAN still carries | after a change that broke the uplink but not the LAN |
| **The switch's own reset button** (front panel, a pin or a paper clip into the opening) | held for less than 10 seconds it reboots the switch; held for **more than 10 seconds** it resets it to the defaults | the last resort: the reset **erases the configuration**, including the management address, the VLANs and the access point's port settings |

**The reset button is a last resort and it erases the configuration.** After a reset the switch comes back as a
fresh switch with no management address, and the agent cannot log in, because the address it knows is the one that
was just erased. The console is what makes the reset unnecessary.

**Take a copy of the startup config before stage 1**, over the console or over SSH, and keep it off the switch:

    switch000007# show running-config
    switch000007# show startup-config
    # (the startup config is what the switch boots from: the copy from stage 0 is the way back if a
    #  confirmed change is a bad one. "show startup-config" is documented in Cisco's 300 Series CLI
    #  Guide but was not measured on this firmware: ASSUMED-SYNTAX.)

    # and off the switch, from your own machine:
    ssh reader@192.0.2.10 'show running-config' > sg300-startup-config-2026-12-24.txt

**Keep that copy off the switch, and somewhere that is not the switch's own flash.** The copy is the way back
when a confirmed change turns out to be a bad one (see "Step 4" of the recovery below).

**After a recovery.** The controller's view of the switch and the switch's own no longer agree, because the agent's
record of what it applied is gone with the state volume. The drift check will say so, and the next push will make
them agree again.

**The rollback of this stage** is to put the switch back the way it was: this stage changed nothing on the switch,
so there is nothing to undo on it. What it *did* change is the operator's own setup — the serial cable, the copy of
the startup config, the settings file. Undo those the same way they were made:

    # the settings file: put the flags back to what they were before (all off by default)
    SG300_APPLY=0
    docker compose restart sg300

    # the copy of the startup config: it is a file on the operator's own machine, so it is simply deleted
    # (keep it: it is the way back from a later stage)

    # the serial cable: leave it plugged in. It costs nothing and it is the only way in if a later stage
    # takes the management path away.

## Stage 1: the read-only seed

**This stage needs no flag.** The read path runs with every flag off, and it is the stage everything else stands on.

Start the agent and let it read:

    docker compose up -d
    docker compose logs -f sg300

**What to look for.** The agent logs the port map it made, and it has to be the switch's own ten ports:

    sg300: UniFi ports 1 to 10 are gi1, gi2, gi3, gi4, gi5, gi6, gi7, gi8, gi9, gi10

**The verify commands** (read-only, over SSH to the switch itself, not through the agent):

    show running-config             # the descriptions, the VLAN membership, the management address
    show interfaces status          # the ten ports, their link state and their speed
    show interfaces counters        # the counters of all ten ports
    show mac address-table          # the clients: gi2 (the access point) and gi7 (the uplink)
    show lldp neighbors             # the access point on gi2, with its capabilities B, W
    show power inline               # the eight PoE ports, the 62 W budget
    show vlan                       # the VLAN table

Every one of these was run on the switch on 2026-12-24 and is in the captures. **The 300 series has no `|`
pipe on this firmware**: `show running-config | include description` is not a command that was measured, so read
the whole `show running-config` and look at the port's block.

**And in the controller.** The device should appear as **USW Pro 8 PoE**, with ten ports, the link state of each, the
clients on gi2 and gi7, the access point as a neighbour on gi2, and the PoE budget of 62 W. The switch's own name
and address should be right: **192.0.2.10**, and it should be in the **default** site.

**The rollback of this stage** is to stop the agent:

    docker compose stop sg300

Nothing was changed on the switch, so there is nothing to undo.

## Stage 2: the dry run, one spare port

**This stage still sends nothing.** It is here because the first real change is the one that must be right, and the
dry run is the only way to see what the agent would do.

Pick a **spare port**: one that carries nothing, that no client is on, and that is neither the access point's port
(gi2) nor the uplink's (gi7). On the measured switch, `show interfaces status` and `show mac address-table` say
this:

| Port | What it is | Spare? |
|---|---|---|
| gi1, gi5, gi6, gi8 | down, no description, no learned address | **yes** |
| gi2 | up, `AP A`, the access point | no |
| gi3, gi4 | down, but described `SBC` and `SBC IoT`: there is a device behind them | no |
| gi7 | up, `Uplink to SW3750 Gi1/0/23` | no |
| gi9, gi10 | down and empty, but they are the switch's **combo mini-GBIC** cages: an SFP may be fitted later | not for the first stages |

Look at `show mac address-table` yourself and pick a port with no addresses on it.

Set the two guard variables first. **They are not a substitute for the guard the agent reads from the switch, they
are a belt and braces on top of it**, and the settings check warns when `SG300_APPLY=1` and `SG300_GUARD_NATIVE` is
unset:

    SG300_GUARD_NATIVE=7      # the uplink: its untagged VLAN must not change
    SG300_GUARD_PORTS=2       # the access point: its VLAN membership must not change
    SG300_WRITE_PORTS=5       # the spare port, and no other: anything else in a config is refused whole

Now turn on the dry run and make one change in the controller: **rename the spare port**, and nothing else. A
name is the smallest change there is, and it does not move a VLAN.

    SG300_APPLY=0              # still the default: the agent logs and sends nothing
    docker compose restart sg300
    # change the name of the spare port in the controller, then:
    docker compose logs -f sg300

**What to look for.** The plan is in the log, with the commands the agent would send:

    translator: port 5: name None -> 'Spare desk'
    translator: 1 change(s) on 192.0.2.10, not saved until they are confirmed

**The rollback of this stage** is to change the name back in the controller. Nothing reached the switch.

## Stage 3: the first real change, on one spare port

This is the first stage in which the agent writes to the switch, and the first one where a lock-out is possible.
**The console from stage 0 must be within reach before you start it.**

    SG300_APPLY=1              # the agent may send
    SG300_SAVE=0               # the startup config is NOT written yet: a bad change disappears at the next reload
    SG300_ROLLBACK=30          # the watchdog: the switch reloads itself in 30 minutes if this cuts the agent off
    docker compose restart sg300

**The watchdog is mandatory.** With `SG300_ROLLBACK=0` the agent refuses to start with `SG300_APPLY=1`, and a push is
never sent unless the switch took the watchdog. The agent says so in the log when the switch refuses to arm it:

    translator: 192.0.2.10 did not take the watchdog (...); a lock-out would need a console

**The saved-config check.** Before it arms the watchdog, the agent compares the running config with the startup
config. A change made **by hand** and not saved blocks the push (the log says `the running config is not saved`),
because the watchdog and the undo would throw it away: keep it with `write memory`, or drop it with `copy
startup-config running-config`. The agent's **own** unsaved pushes of stages 3 to 5 (`SG300_SAVE=0`) do not block
the next one (`docs/sg300.md`, "The saved-config check").

**What to do in the controller:** change the **name** of the spare port again (or a second spare port's name), and
nothing else. One change, one port, nothing that carries a VLAN.

**The verify commands**, right after the push:

    show running-config             # the port's block: the description is the new name
    show interfaces status          # the link state is unchanged: the port is still up
    show mac address-table          # the clients have not moved

**And in the log**, the four lines of a good push, in this order:

    translator: 1 change(s) on 192.0.2.10, not saved until they are confirmed
    translator: watchdog armed on 192.0.2.10: it reloads itself in 120 minutes if nothing disarms it
    translator: watchdog off on 192.0.2.10

**The rollback of this stage.** The startup config was **not** written (`SG300_SAVE=0`), so the change is in the
running config only. Two ways back:

- **In the controller**: change the name back, and let the agent push it. The plan is a change like any other.
- **At the console or over SSH, by hand**: `copy startup-config running-config`. The startup config is what the
  switch booted from, and it was not written, so this puts back exactly the settings that worked.

    switch000007# copy startup-config running-config

**What if it goes wrong here?** The change is a name. Nothing can go wrong that takes the network down. That is
exactly why this is the first real change.

## Stage 4: one VLAN, on the spare port

Now the agent changes something that carries traffic. **One VLAN, on the spare port only**, and the spare port must
carry nothing that matters.

    # in the controller: put the spare port on a test VLAN (say VLAN 99), and nothing else
    docker compose logs -f sg300

**The verify commands:**

    show running-config            # the spare port's block: the switchport lines of that VLAN
    show vlan                      # the VLAN 99 row is there
    show interfaces status         # the other nine ports are unchanged
    show mac address-table         # the clients on gi2 and gi7 have not moved

**The rollback of this stage** is the same two ways: change the VLAN back in the controller, or
`copy startup-config running-config` at the console.

**Watch the guard while you do it.** The agent refuses a plan that would touch the access point's port or the
uplink's untagged VLAN, and refuses it **whole**:

    translator: REFUSED on 192.0.2.10: port 2 is the access point's port and its tagged VLANs would change ({20,30,40} -> {20,30})
    translator: REFUSED on 192.0.2.10: VLAN 1 carries the switch's own address (192.0.2.10) and would be deleted

**If the agent refuses, that is the guard working.** Do not reach for `SG300_OVERRIDE=1` to get past it: that flag
is for a hand-made change, not for the guard.

## Stage 5: the rest, one thing at a time, in this order

Only when stages 3 and 4 have been quiet for a while. **One setting per change**, and between each one, the
verify commands and the log.

| Order | What | Why this order |
|---|---|---|
| 1 | The **port names** of the other spare ports | a name cannot move traffic |
| 2 | The **descriptions** of the ports that have none | the same |
| 3 | The **VLAN membership** of the spare ports, one port at a time | the VLAN list, not the native VLAN |
| 4 | The **admin state** of a spare port (`shutdown` / `no shutdown`) | the controller's "Disable Port". Only a port nothing is on |
| 5 | The **PoE mode** of a spare PoE port (`power inline never`) | **only a port with nothing powered on it.** The access point is on gi2 and is guarded, but the guard finds the access point by its LLDP neighbour: a second powered device that does not announce itself over LLDP is **not** found, and turning its PoE off takes it down |
| 6 | The **speed and duplex** of a spare port | the commands are ASSUMED-SYNTAX, so the change may not be confirmed; see below |
| 7 | The **storm control** and the **isolation** | **not offered**: the capability bits are not claimed, so the controller does not send them. See the matrix in [sg300.md](sg300.md) |
| 8 | The **spanning tree** settings | the commands are ASSUMED-SYNTAX and the read side does not report the tree's state, so a change here cannot be confirmed |
| 9 | The **aggregation** (a port-channel) | the commands are ASSUMED-SYNTAX, and a channel takes two ports out of service at once |
| **LAST** | **The access point's port (gi2)** and **the uplink's port (gi7)** | see below |

**The verify commands**, after every one of them:

    show running-config       # the port's own block
    show interfaces status    # the link state of all ten ports
    show mac address-table    # the clients
    show power inline         # the PoE state, if PoE was the change
    show lldp neighbors       # the access point is still there

**The rollback of each of them**: change it back in the controller, or `copy startup-config running-config` at the
console. The startup config is still the one the switch booted with, as long as `SG300_SAVE=0`.

### The last thing to touch: the access point's port and the uplink's port

**The access point's port (gi2) is the LAST thing to touch, and it may not need to be touched at all.** The guard
already refuses, whole and without sending anything:

- a change of the port's untagged VLAN;
- a change of the port's tagged VLANs;
- a change of the port's mode;
- a **shutdown** of the port;
- **`power inline never`** on the port — the switch's PoE is what powers the access point.

**The reason to put it last is not the guard, it is that the guard finds the access point by its LLDP
neighbour.** `show lldp neighbors` says which port has a neighbour whose capability legend says `W`. If the access
point is moved to another port, or if it stops answering over LLDP (some firmware versions stop advertising when
the link flaps), the agent no longer knows which port is the access point's — and a config that turns the PoE off
on **that** port is no longer refused.

So before stage 5's last item:

    show lldp neighbors

and check that the access point is still listed, on the port you think it is. If it is not, the guard is not
guarding it: set `SG300_GUARD_PORTS` to that port by hand for the duration, or do not touch the PoE at all.

**The uplink's port (gi7) is the last thing to touch too, for the same reason, with a different consequence.** The
agent reaches the switch in band, through gi7: the management address hangs on that trunk. The guard refuses a
change of the uplink's untagged VLAN, and `SG300_GUARD_NATIVE=7` refuses it by name as well.

**A note about this switch's own configuration, which the agent must not "fix".** The management address is on
**VLAN 1**, but the trunk to the switch above sends **VLAN 10 untagged**, while the SG300 calls VLAN 1 its native
VLAN. That mismatch works. The agent must not change it: the change would cut the management session and, with it,
the agent's way back in. It is written down here so that a well-meaning operator does not "correct" it.

## Stage 6: saving the startup config

**Only after a stage has been quiet for days.** Until then the startup config is the thing that saves you: a change
that was not confirmed disappears at the next reload.

    SG300_SAVE=1
    docker compose restart sg300

From now on a **confirmed** change is written to the startup config (`copy running-config startup-config`, with the
switch's own question answered), so it survives a reload and a power cut. A change that was **not** confirmed is
still not written.

**The verify commands.** The save happens on a push, so make one small change in the controller and then read the
switch, over SSH, not through the agent:

    show running-config          # the change is in the running config
    show startup-config          # and now it is in the startup config too: the two agree
    show vlan                    # the VLAN table the change made

The two configs agreeing is the proof that the save landed. **The startup config was not captured on 2026-12-24**,
so `show startup-config` is ASSUMED-SYNTAX on this firmware (Cisco's *300 Series Command Line Interface Guide*,
section "show startup-config"): if the switch refuses it, the proof is that the switch answers `show running-config`
after a reload — that is, that the change survived the reload.

To see it survive for real, reload the switch (the console's `reload`, or the controller's Restart with
`SG300_ALLOW_RELOAD=1`) and read the port's block again with `show running-config`. The change is still there if
the save landed, and gone if it did not.

**The rollback of this stage**: `SG300_SAVE=0` again. The startup config now holds the confirmed changes, and that
is the point: from here on, `copy startup-config running-config` at the console puts back the last **confirmed**
state, not the state the switch booted with. The stage-0 copy is what puts back the state the switch booted with.

**Before turning it on, take a copy of the startup config** (stage 0) and keep it off the switch.

## The drift check, at every stage

A change made **by hand** on the switch, since the agent's last push, is drift. The agent compares the switch with
its own record of what it applied (`sg300-applied.json` in the state volume), not with the controller.

    translator: DRIFT on 192.0.2.10: port 5: name 'Desk' , wanted 'Desk 2'; nothing is sent (SG300_OVERRIDE=1 to push over it)

**Drift stops the push.** Nothing is sent until the operator decides. Two ways to go on:

- **Change it back by hand** (at the console or over SSH), and the next push finds nothing to do.
- **`SG300_OVERRIDE=1`**: the agent pushes the controller's value over the hand-made one.

**A field the agent never wrote is not drift.** The switch may have settings of its own that the controller knows
nothing about (a storm-control level set by hand, a description the agent does not manage), and those are not
reported and not touched.

**The drift check needs the agent to have applied something.** Before the first push there is no record, so there is
nothing to compare against and nothing is reported.

## If the switch stops answering: the recovery

**This is the case the whole runbook is built around.** A change that took the management access away cannot be
fixed from outside, because the agent reaches the switch through the very network it changed.

**Step 1: wait for the watchdog.** The push arms `reload in <minutes>` (`SG300_ROLLBACK`, default 30 minutes)
before it sends anything, and takes it off (`reload cancel`) only after a confirmed change. If the push cut the
agent off, the watchdog is still armed, and the switch will reload itself when the timer runs out. It comes back with
the **startup config**, which was not written, so the management address is on it again and the agent logs in.

**Nothing has to be done at all: wait for the timer.** This is why the watchdog is armed before the commands and not
after.

**Step 2: the console.** If the change *was* confirmed (so the startup config holds it) or the watchdog was off, the
way in is the console port on the front:

    switch000007# show running-config          # what the switch runs now
    switch000007# show startup-config          # what it boots from
    switch000007# copy startup-config running-config
    # the running config is the startup config again: the last state the switch booted from

`show startup-config` was **not** captured on 2026-12-24, so it is ASSUMED-SYNTAX on this firmware: Cisco's own
*300 Series Command Line Interface Guide* (sections "show startup-config" and "copy", releases 1.2.5, 1.3.5 and
1.4) documents it. The `copy startup-config running-config` above is the command the agent itself sends when it
undoes a change, and that one is EMULATED.

**Step 3: a power cycle.** If the switch is not answering at all and the console is not there yet, a power cycle
does the same thing as the watchdog: the switch boots from the startup config.

    # at the switch's front panel: pull the power, wait ten seconds, put it back
    # (or the reset button, held for LESS than 10 seconds: that reboots the switch without erasing the
    #  configuration. Held for more than 10 seconds it erases the configuration instead: step 5.)

**The controller's Restart is not a power cycle.** It sends the switch's own `reload` (`SG300_ALLOW_RELOAD=1` is
needed for that), which needs the switch to answer, and which does not save the running config first: the switch
comes back with the startup config, and the drift check then pushes the controller's config again.

**Step 4: the saved startup config.** If the startup config itself is wrong (it was written with `SG300_SAVE=1`
and holds a bad change), the copy from stage 0 is the way back. The 300 series' flash is addressed with a
`flash://` URL, so put the file on the switch's own flash and load it:

    switch000007# copy scp://<user>@<host>/sg300-startup-config-2026-12-24.txt flash://sg300-backup.txt
    switch000007# copy flash://sg300-backup.txt startup-config
    switch000007# copy startup-config running-config

`copy <source-url> startup-config` is documented in Cisco's *300 Series Command Line Interface Guide* (section
"copy") but was **not** measured on this firmware: it is ASSUMED-SYNTAX.

**Step 5: the reset button, only if there is no other way.** It erases the configuration: the switch comes back as a
fresh switch, with no management address, no VLANs and no port settings. The agent cannot log in (the address it
knows is the one that was erased), and the switch has to be set up again from the console.

**What the agent does during all of this.** The read path is bounded by `SG300_TIMEOUT` (default 60 s): a switch
that stops answering costs the agent the session, not a hang. The poll loop marks the table stale and keeps
reporting the last good reading rather than emptying the controller's view of the switch. And `cut_off()` stops the
informs when the uplink port is down, so the controller shows the switch as disconnected, as a real switch with its
uplink unplugged would go silent.

**The Wi-Fi.** **If this switch is down, the access point on gi2 loses its uplink and the Wi-Fi goes with it.** The
switch's PoE is what powers the access point, and the access point's traffic goes up the trunk on gi7 to the switch
above. So a switch that is down takes the network's wireless off, whatever the reason. That is the cost of every
stage in this runbook, and the reason the access point's port is the last thing to touch.

**After the recovery**, the controller's view of the switch and the switch's own no longer agree. The drift check
will say so, and the next push will make them agree again. If the agent's state volume was lost, the agent has to be
adopted again.

## The honest state of this runbook

- **Nothing here has been run against the real switch.** Every command has been checked against the recorded output
  of an SG300-10PP on firmware 1.4.11.4 and against the project's emulator, and nothing else.
- **The watchdog arms and cancels on the real switch** (2026-12-30, `tools/sg300-reload-test.py arm`; see
  `docs/sg300.md`, "The watchdog on the real switch"). **Not yet run: the reload itself.** `reload` (the bare form,
  the controller's Restart) is still ASSUMED-SYNTAX.
- **The commands of stages 5's items 6 to 9 are ASSUMED-SYNTAX** (speed, duplex, storm control, isolation,
  spanning tree, aggregation). A change the switch refuses stops the push, and a change the switch takes but the
  agent cannot confirm is undone. Both are safe; neither is a change you can rely on.
- **The scratch-controller integration test has never been run** (`tests/test_sg300_lab.py` skips: no Docker in the
  sandbox it was written in). No real 10.6.x controller has ever sent this agent a config.
- **The access point's guard is proven at the emulator level and by unit tests, not on hardware.** It is the one
  thing in this runbook that must not fail, and it is the one thing that has not been tried on the real switch.
- **The `SG300_ROLLBACK` unit is minutes.** `120` is two hours, not two minutes. A shorter watchdog is safer against
  a lock-out and riskier against a slow push; the 300 series' `reload in` takes `mmm` (minutes) or `hh:mm`.
