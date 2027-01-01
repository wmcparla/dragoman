# Reporting your switch

*Next release:* [the web page](web.md#the-report) writes the same report, and can [take you through a change](web.md#trying-a-change) whose result goes into it.

A report from somebody's own network is how a switch in the [README's table](../README.md#does-it-work-with-my-switch) becomes a "Yes". One that says
"it just works" helps as much as one with a problem. dragoman writes it for you:

```sh
docker exec -it dragoman python report.py
```

Use your container's name in place of `dragoman`. On Unraid, click the container, choose **Console** and type `python report.py`.

It asks what only you can know: UniFi's version, whether it looks right there, and anything else. Then it shows the report, and a link that opens it on GitHub
as a new issue, filled in. **Nothing is sent until you press Create there.** You need a GitHub account, and the report is public.

## What is in it

| In the report | Where it comes from |
|---|---|
| Model and firmware | the switch; you are asked when it does not say |
| dragoman's version, backend, the UniFi model it shows, and the names of the settings that are on | the agent |
| How many ports of which kind and speed, with and without a link | the last reading |
| Which readings the switch gives: speeds, traffic, clients, neighbours, spanning tree, PoE, temperature | the last reading |
| How long it has run without a problem | the agent |
| How the guided test went, if you did one on this firmware: name, VLANs, put back | [the web page](web.md#trying-a-change) |
| Which kinds of change from UniFi worked, and how often | counted when the switch, read again after the change, was as UniFi wants it |

**Never in it:** addresses, MACs, serial numbers, passwords, and the names of ports, VLANs, networks or devices. The report is made from this fixed list, not by taking secrets
out of a log. What you type yourself goes in as you type it.

The agent keeps these facts in `report.json` in its state folder. It sends them nowhere, and there is no automatic reporting. A new switch model or new firmware starts the
counts again, so that a report says what was seen on that firmware.

A Catalyst on the `cisco` backend, an access point and a HomePlug pair do not count changes: say in your answer what you changed.

Once, after a week without a problem or after the first change that worked, the log has one line that asks for a report.

## A problem

For something that does not work, add what the switch and the log say to the issue, after you have taken out addresses, names and serial numbers.
On an OpenWrt switch, send the output of `dragoman-switch -probe` ([how](switch.md)); `report.py` is part of the container only.
