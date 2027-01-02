# `?` help probes for the SG300 write path
#
# THIS IS A REQUEST, NOT A RECORDING. No probe in this file has been run: the safety rules of this
# project forbid the agent from touching the real switch (docs/sg300.md, RULES.md safety rule 1).
#
# Every probe below is READ-ONLY. The 300 series CLI answers `?` with the list of the commands or
# keywords that are valid at that point (Cisco's "300 Series Command Line Interface Guide", chapter 2
# "User Interface Commands"): a keyword lookup, which changes nothing on the switch.
#
# Run them over SSH the way the captures of 2026-12-24 were taken, and drop each answer into
# tests/fixtures/sg300/help/<name>.txt. Then change the matching entry of syntax.json from
# ASSUMED-SYNTAX to PROVEN-IN-LAB and the emulator's answer for it (tests/emulator/sg300.py).
#
# The `?` is sent as the last word of the command, so `switchport trunk native vlan ?` lists the
# valid values of the VLAN number. `?` on its own lists the commands of the current mode.

## The mode itself
probe  mode-show
  send   configure terminal
  send   ?
  ask    Does the switch enter a "(config)" prompt after `configure terminal`?

probe  mode-interface
  send   configure terminal
  send   interface gigabitethernet2
  send   ?
  ask    Does the switch enter a "(config-if)" prompt? What is its exact text?

probe  mode-vlan-database
  send   configure terminal
  send   vlan database
  send   ?
  ask    Does the switch enter a "(config-vlan)" prompt? What is its exact text?

## The port mode and its VLANs
probe  switchport-mode
  send   configure terminal
  send   interface gigabitethernet3
  send   switchport mode ?
  ask    Which modes are listed? (access, trunk, general, customer)

probe  switchport-access-vlan
  send   configure terminal
  send   interface gigabitethernet3
  send   switchport access vlan ?
  ask    What does it say about the range of VLAN numbers?

probe  switchport-general-pvid
  send   configure terminal
  send   interface gigabitethernet3
  send   switchport general pvid ?
  ask    Is the command there, and what does it say about the range?

probe  switchport-general-allowed
  send   configure terminal
  send   interface gigabitethernet3
  send   switchport general allowed vlan ?
  ask    Is the command there, and what keywords does it list?

probe  switchport-protected-port
  send   configure terminal
  send   interface gigabitethernet3
  send   switchport protected-port ?
  ask    Is the command there? (this is the port isolation of this firmware)

## The port's own settings
probe  speed
  send   configure terminal
  send   interface gigabitethernet3
  send   speed ?
  ask    Which speeds are listed? (10, 100, 1000, auto)

probe  duplex
  send   configure terminal
  send   interface gigabitethernet3
  send   duplex ?
  ask    Which duplexes are listed? (full, half, auto)

probe  negotiation
  send   configure terminal
  send   interface gigabitethernet3
  send   negotiation ?
  ask    Is the command there, and what does it list?

probe  storm-control
  send   configure terminal
  send   interface gigabitethernet3
  send   storm-control ?
  ask    Which storm-control commands are listed? (broadcast, include-multicast, and their levels)

probe  storm-control-level
  send   configure terminal
  send   interface gigabitethernet3
  send   storm-control broadcast level ?
  ask    Is `kbps` listed, and what range does it take? (the agent sends `level kbps N`)

probe  storm-control-included
  send   show storm-control
  ask    After `storm-control broadcast enable` and `storm-control include-multicast` on a spare port: what does the
         Included column say? (the agent reads BC and MC; another word is not confirmed)

probe  spanning-tree-configured
  send   show spanning-tree detail
  ask    After `spanning-tree portfast` and `no spanning-tree portfast` on a spare port: what does "configured:" say?
         (the agent reads Auto, Enabled/Yes and Disabled/No; another word is not confirmed)

probe  channel-group
  send   configure terminal
  send   interface gigabitethernet3
  send   channel-group ?
  ask    Is the command there, and what does it say about the port-channel number?

probe  spanning-tree-portfast
  send   configure terminal
  send   interface gigabitethernet3
  send   spanning-tree portfast ?
  ask    Is `auto` offered?

probe  spanning-tree-bpduguard
  send   configure terminal
  send   interface gigabitethernet3
  send   spanning-tree bpduguard ?
  ask    Which keywords are listed? (enable, disable)

probe  spanning-tree-guard-root
  send   configure terminal
  send   interface gigabitethernet3
  send   spanning-tree guard root ?
  ask    Is the command there?

probe  power-inline-priority
  send   configure terminal
  send   interface gigabitethernet3
  send   power inline priority ?
  ask    Which priorities are listed? (critical, high, low)

## The switch's own settings
probe  spanning-tree-mode
  send   configure terminal
  send   spanning-tree mode ?
  ask    Which modes are listed? (rstp, stp, mst, pvst)

probe  spanning-tree-priority
  send   configure terminal
  send   spanning-tree priority ?
  ask    What does it say about the range?

probe  port-jumbo-frame
  send   configure terminal
  send   port jumbo-frame ?
  ask    Is the command there, and does it say it takes effect only after a reset?

probe  vlan-delete
  send   configure terminal
  send   vlan database
  send   no vlan ?
  ask    Is the `no` form there? Can VLAN 1 be deleted?

## The save and the recovery
probe  write-memory
  send   write ?
  ask    Is `write` there, and does it take `memory`? What exactly does it print, and does it ask Y/N?

probe  reload
  send   reload ?
  ask    Does it list `in`? What does `reload in <minutes>` print, and does it ask Y/N?

probe  reload-cancel
  send   reload cancel ?
  ask    Is `cancel` there? (the way to disarm the watchdog)

probe  show-reload
  send   show reload ?
  ask    Is the command there? (how a pending reload is seen)
