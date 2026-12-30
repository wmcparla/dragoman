---
name: Hardware report
about: You ran dragoman on a switch (what worked counts as much as what did not)
---

<!-- With the container, `docker exec -it <container> python report.py` writes this for you (from the release after 0.25.1): docs/report.md.
Or fill it in by hand. Scrub addresses, MACs, serials and names from anything you paste. -->

Switch model and firmware:

Backend (`DEVICE_BACKEND`, or "on the switch" for `dragoman-switch`) and dragoman version:

On the switch only: the output of `dragoman-switch -probe` (it changes nothing and prints no MAC, serial number or address).
Are the ports, copper or SFP, and speeds right? If you can, `-probe -test-features` as well: it adds and removes test rules
on ports without a link.

```
```

Controller (version; self-hosted or which UniFi OS console):

Dry run only, or applied changes:

What the controller showed (ports, speeds, features, traffic, clients, neighbours), and what was wrong or missing:

What you changed in the controller, and what the switch did:

The agent's log, from its start:

```
```
