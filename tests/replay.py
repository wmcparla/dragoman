"""Replay recorded controller replies through the agent's own inform loop (docs/testing.md, "Replay tests").

A sequence (tests/fixtures/replay/*.jsonl) is what a controller answered, inform by inform. Its first line is
{"meta": {...}}: where the replies come from and the agent's state at the start ("start": adopted, authkey,
cfgversion, and the system_cfg it last received). Each further line is one step:

    {"inform": 404}                 the answer to one inform: an HTTP status with an empty body,
    {"inform": {"_type": ...}}      or a reply (encrypted with the device's current key, as the controller does);
                                    "system_cfg": "@file.txt" stands for that file's text
    {"ssh": "<command>"}            the controller's adoption command over SSH, run through the agent's parser
                                    right after the previous answer

`replay()` runs dragoman.main() unchanged against a fake controller: post() is answered from the sequence, the
adoption SSH server is replaced by a hook that hands over main()'s own callback, waits return at once, and the
backend is a recording simulated switch. The fake controller decrypts every inform with the key a controller would
expect at that point (the default key until the set-adopt, the new key after it, the default key again after a
setdefault), so an inform under the wrong key fails the test. The loop stops when the sequence ends.

The approach (replaying a controller's recorded replies through the real loop) follows disunified's replay tests
(NOTICE).
"""

import io
import json
import os
import tempfile
import threading
import types
import urllib.error
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import dragoman
import inform
import oneoff
import sshd
from devauth import DeviceAuth

REPLAY_DIR = os.path.join(tests.util.FIXTURES, "replay")
DEVICE_IP = "192.0.2.50"


class End(BaseException):
    """The sequence is used up; a BaseException, so no handler in the agent's loop catches it."""


class InstantEvent(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


def load(name):
    with open(os.path.join(REPLAY_DIR, name)) as fh:
        lines = [json.loads(l) for l in fh if l.strip()]
    return lines[0]["meta"], lines[1:]


def text(ref):
    """A "@file" reference, or the value itself."""
    if isinstance(ref, str) and ref.startswith("@"):
        with open(os.path.join(REPLAY_DIR, ref[1:])) as fh:
            return fh.read()
    return ref


class Backend(dragoman.Ports):
    """The simulated switch, recording what the loop asks of it."""

    def __init__(self):
        super().__init__()
        self.applied, self.commands = [], []

    def apply(self, system_cfg):
        self.applied.append(system_cfg)
        return super().apply(system_cfg)

    def command(self, reply):
        self.commands.append(reply.get("cmd"))


class Controller:
    def __init__(self, steps, key, mac):
        self.steps, self.key, self.mac = list(steps), key, mac
        self.informs = []   # (key the inform decrypted with, inform as a dict), in order
        self.on_adopt = None

    def post(self, url, packet):
        if not self.steps:
            raise End()
        try:
            header, body = inform.decode(packet, self.key)
        except inform.InformError as exc:
            raise AssertionError(f"inform {len(self.informs) + 1} is not encrypted with the key the controller "
                                 f"expects ({'default' if self.key == inform.DEFAULT_KEY else 'adopted'}): {exc}")
        report = json.loads(body)
        assert header["mac"] == self.mac == report["mac"], (header["mac"], report["mac"])
        self.informs.append((self.key, report))
        step = self.steps.pop(0)
        answer = step["inform"]
        if isinstance(answer, dict):
            reply = {k: text(v) for k, v in answer.items()}
            # "sealed": "default" seals this answer with the public default key whatever the device holds: a forged
            # answer from someone on the path, not the controller.
            # "sealed": "none" sends it unencrypted and says so in the flags, "cbc" with the right key but no proof.
            sealed = step.get("sealed")
            seal = inform.DEFAULT_KEY if sealed == "default" else self.key
            flags = {"none": 0, "cbc": inform.ENCRYPTED}.get(sealed, inform.ENCRYPTED | inform.GCM)
            packet = inform.encode(json.dumps(reply).encode(), self.mac, seal, flags)
            # "refused": the agent is expected to turn this down, so the controller's key stays as it was.
            keep = step.get("refused") or sealed
            if reply.get("_type") == "setdefault" and not keep:
                self.key = inform.DEFAULT_KEY
            mgmt = dragoman.kv(reply.get("mgmt_cfg") or "")
            if mgmt.get("authkey") and not keep:
                self.key = mgmt["authkey"]
        while self.steps and "ssh" in self.steps[0]:
            ssh = self.steps.pop(0)
            cmd = ssh["ssh"]
            sshd.parse(cmd, self.on_adopt)
            words = cmd.split()
            if "set-adopt" in words and len(words) > words.index("set-adopt") + 2 and not ssh.get("refused"):
                self.key = words[words.index("set-adopt") + 2]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "replayed", {}, io.BytesIO(b""))
        return 200, packet


class Result:
    def __init__(self, controller, backend, state_dir, auth, logs):
        self.informs = [r for _, r in controller.informs]
        self.keys = [k for k, _ in controller.informs]
        self.backend, self.auth, self.logs = backend, auth, logs
        try:
            with open(os.path.join(state_dir, "state.json")) as fh:
                self.state = json.load(fh)
        except FileNotFoundError:   # nothing changed that the agent saves
            self.state = {}


def replay(name, testcase, sequence=None):
    """Run the sequence `name` through dragoman.main() (or `sequence`, (meta, steps) given inline); returns a Result.
    `testcase` captures the logs."""
    meta, steps = sequence or load(name)
    start = meta.get("start", {})
    with tempfile.TemporaryDirectory() as state_dir:
        if start.get("adopted"):
            with open(os.path.join(state_dir, "state.json"), "w") as fh:
                json.dump({"authkey": start["authkey"], "cfgversion": start["cfgversion"], "adopted": True,
                           "inform_url": dragoman.INFORM_URL}, fh)
            if start.get("system_cfg"):
                with open(os.path.join(state_dir, "system_cfg.txt"), "w") as fh:
                    fh.write(text(start["system_cfg"]))
        key = start.get("authkey", inform.DEFAULT_KEY) if start.get("adopted") else inform.DEFAULT_KEY
        ctl = Controller(steps, key, dragoman.MAC)
        backend = Backend()
        auth = DeviceAuth()

        def start_sshd(on_adopt, *args, **kwargs):
            ctl.on_adopt = on_adopt

        clock = types.SimpleNamespace(**{k: getattr(threading, k) for k in ("Lock", "Thread")}, Event=InstantEvent)
        with mock.patch.multiple(dragoman, STATE_DIR=state_dir, STATE_FILE=os.path.join(state_dir, "state.json"),
                                 AUTH=auth, DEVICE=oneoff.Device(dragoman.VERSION), post=ctl.post,
                                 local_ip=lambda: DEVICE_IP, Ports=lambda: backend, threading=clock), \
                mock.patch.object(dragoman.sshd, "start", start_sshd), \
                mock.patch.object(dragoman.logging, "basicConfig"), \
                mock.patch.dict(os.environ, {"DEVICE_BACKEND": "sim"}), \
                testcase.assertLogs("dragoman", "INFO") as logs:
            try:
                dragoman.main()
            except End:
                pass
        testcase.assertEqual(ctl.steps, [], "the agent stopped informing before the sequence ended")
        return Result(ctl, backend, state_dir, auth, "\n".join(logs.output))
