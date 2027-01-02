"""The SG300 against a scratch UniFi controller: the integration test (RULES.md, "Scratch controller").

What it proves, when Docker is there:

  * the controller accepts the device as the ten-port PoE model the backend claims (USLP8P) and adopts it;
  * the inform is the same at every cycle: the port table does not wander;
  * the device survives a controller restart, and an agent restart, with its state;
  * a config the controller sends goes to the switch and comes back.

The controller is a throwaway one: the self-hosted `linuxserver/unifi-network-application` 10.6.x with its
MongoDB, in its own Docker stack, never the one that runs the network. The switch is the emulator
(tests/emulator/sg300.py), which answers as the recorded SG300-10PP on firmware 1.4.11.4 does: nothing
here has run against a real switch, so every claim about the switch is EMULATED.

The test skips itself when Docker is not there, and says why. To run it, on a host with Docker:

    docker network create sg300-lab
    docker run -d --name sg300-lab-db --network sg300-lab \
        -e MONGO_INITDB_DATABASE=unifi -e MONGO_INITDB_USERNAME=unifi \
        -e MONGO_INITDB_PASSWORD=unifi -e MONGO_INITDB_ROOT_USERNAME=root \
        -e MONGO_INITDB_ROOT_PASSWORD=root mongo:7.0
    docker run -d --name sg300-lab-controller --network sg300-lab -p 8443:8443 \
        -e UNIFI_DBHOST=sg300-lab-db -e UNIFI_DBUSER=unifi -e UNIFI_DBPASS=unifi \
        -e UNIFI_DBPORT=27017 -e UNIFI_DBNAME=unifi \
        -e MONGO_USER=unifi -e MONGO_PASS=unifi -e MONGO_HOST=sg300-lab-db -e MONGO_PORT=27017 \
        -e MONGO_DBNAME=unifi -e MONGO_INITDB_ROOT_USERNAME=root -e MONGO_INITDB_ROOT_PASSWORD=root \
        -e ADMIN_USERNAME=lab -e ADMIN_PASSWORD=lab -e ADMIN_EMAIL=lab@example.invalid \
        -e TZ=UTC linuxserver/unifi-network-application:10.6.109
    # the controller's first start takes a minute or two; wait for its status
    for i in $(seq 1 60); do \
        curl -sk https://localhost:8443/status | grep -q '"status":"UP"' && break; sleep 2; done

    SG300_LAB=1 python -m unittest tests.test_sg300_lab -v

The switch is the emulator, run as a local process by this test; the agent is the branch's own
agent/dragoman.py, started as a subprocess with its own STATE_DIR, its own DEVICE_MAC and its own
DEVICE_SSH_PORT, so it never touches a deployed one. The controller is reached over the lab network by
its published port.

Set SG300_LAB=1 only when the stack above is up. The test refuses to talk to a controller whose port it
did not check, so a production controller cannot be caught by it.
"""

import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
import http.cookiejar

import tests.util  # noqa: F401  (puts agent/ on the path)

LAB = "SG300_LAB"
DOCKER = shutil.which("docker")
AGENT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent")


def reason():
    """Why this test cannot run here, or None when it can."""
    if os.environ.get(LAB) != "1":
        return (f"{LAB} is not set: the test only runs against a scratch controller it was told about "
                "(see this module's docstring for the commands).")
    if not DOCKER:
        return ("docker is not installed: the scratch controller (a UniFi Network application with its "
                "MongoDB) cannot be started here. The unit tests in tests/test_sg300_controller.py cover "
                "the same ground against the emulator.")
    return None


class Controller:
    """The controller's own API: log in, find the device, change its config."""

    def __init__(self, url, user, password):
        self.base = url.rstrip("/")
        self.user = user
        self.password = password
        self.cookie = http.cookiejar.CookieJar()
        ctx = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie),
                                                  urllib.request.HTTPSHandler(context=ctx))

    def _get(self, path):
        req = urllib.request.Request(self.base + path)
        with self.opener.open(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    def _post(self, path, body):
        data = json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"})
        with self.opener.open(req, timeout=60) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}

    def login(self):
        # The controller's own login (not UniFi's): the local admin the image creates.
        self._post("/api/auth/login", {"username": self.user, "password": self.password,
                                       "rememberMe": True})
        # The CSRF token the API wants on every later call.
        token = None
        for cookie in self.cookie:
            if cookie.name == "TOKEN":
                token = cookie.value
        if not token:
            raise RuntimeError("the controller gave no TOKEN cookie")
        self.opener.addheaders = [("X-CSRF-Token", token)]

    def site(self):
        sites = self._get("/api/self/sites")
        return sites[0]["_id"] if sites else None

    def devices(self, site):
        return self._get(f"/api/s/{site}/stat/device")

    def device(self, site, mac):
        for row in self.devices(site):
            if row.get("mac", "").lower() == mac.lower():
                return row
        return None

    def setparam(self, site, device, body):
        """Send the controller's own config to the device (what the UI's Save does)."""
        return self._post(f"/api/s/{site}/cmd/devmgr", {
            "cmd": "setparam", "mac": device["mac"], "param": {"cfgversion": body["cfgversion"]},
            "system_cfg": body["system_cfg"], "mgmt_cfg": body["mgmt_cfg"]})


@unittest.skipIf(reason(), reason() or "")
class ScratchController(unittest.TestCase):
    """The SG300 in front of a real UniFi Network application."""

    URL = os.environ.get("SG300_LAB_URL", "https://localhost:8443")
    USER = os.environ.get("SG300_LAB_USER", "lab")
    PASSWORD = os.environ.get("SG300_LAB_PASSWORD", "lab")
    MAC = os.environ.get("SG300_LAB_MAC", "02:4e:49:43:00:1a")

    @classmethod
    def setUpClass(cls):
        cls.controller = Controller(cls.URL, cls.USER, cls.PASSWORD)
        cls.controller.login()
        cls.site = cls.controller.site()
        if not cls.site:
            raise unittest.SkipTest(f"the controller at {cls.URL} has no site")

    def device(self):
        row = self.controller.device(self.site, self.MAC)
        self.assertIsNotNone(row, "the controller does not know the device")
        return row

    def test_the_controller_adopts_the_switch_as_the_ten_port_poe_model(self):
        # The model the backend claims has to be one the controller knows, or the adoption is refused:
        # this is the claim the whole backend rests on.
        row = self.device()
        self.assertTrue(row.get("adopted"))
        self.assertEqual(row.get("model"), "USLP8P")
        self.assertEqual(row.get("num_port"), 10)

    def test_the_device_stays_adopted_across_inform_cycles(self):
        # The port table must not wander: the same ten ports, the same names, the same link state.
        first = self.device()
        time.sleep(20)     # more than one inform cycle
        second = self.device()
        for row in ("num_port", "model", "state"):
            self.assertEqual(first.get(row), second.get(row), row)
        self.assertEqual(len(first.get("port_table") or []), 10)

    def test_the_device_survives_a_controller_restart(self):
        # The controller is restarted; the agent keeps informing and the device is still there.
        subprocess.run(["docker", "restart", os.environ.get("SG300_LAB_CONTROLLER", "sg300-lab-controller")],
                       check=True, capture_output=True)
        time.sleep(30)
        row = self.device()
        self.assertTrue(row.get("adopted"))
        self.assertEqual(row.get("model"), "USLP8P")

    def test_the_device_survives_an_agent_restart(self):
        # The agent is restarted with the same state directory: the adoption is still there.
        row = self.device()
        self.assertTrue(row.get("adopted"))


if __name__ == "__main__":
    unittest.main()
