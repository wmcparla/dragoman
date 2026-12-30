"""The scripts in tools/ that no other test runs."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.util import ROOT


class DecodePcap(unittest.TestCase):
    def test_it_starts(self):
        # Without a capture it stops at the missing argument or variable, after its imports.
        run = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "decode-pcap.py")], capture_output=True, text=True,
                             env={"PATH": os.environ["PATH"]})
        self.assertNotIn("ImportError", run.stderr)
        self.assertNotIn("ModuleNotFoundError", run.stderr)
        self.assertRegex(run.stderr, "KeyError|IndexError|[Uu]sage")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class CaptureJunos(unittest.TestCase):
    INTERFACES = """<rpc-reply xmlns:junos="http://xml.juniper.net/junos/20.4R0/junos">
    <configuration>
            <interfaces>
                <interface>
                    <name>irb</name>
                    <unit>
                        <name>20</name>
                        <family>
                            <inet>
                                <address>
                                    <name>192.0.2.2/24</name>
                                    <vrrp-group>
                                        <name>1</name>
                                        <virtual-address>192.0.2.1</virtual-address>
                                        <authentication-type>md5</authentication-type>
                                        <authentication-key>$9$vrrp-key-in-junos-form</authentication-key>
                                    </vrrp-group>
                                </address>
                            </inet>
                        </family>
                    </unit>
                </interface>
                <interface>
                    <name>pp0</name>
                    <unit>
                        <name>0</name>
                        <ppp-options>
                            <chap>
                                <default-chap-secret>$9$chap-secret</default-chap-secret>
                            </chap>
                            <pap>
                                <local-password junos:changed="changed">plain-pap-password</local-password>
                            </pap>
                        </ppp-options>
                    </unit>
                </interface>
                <interface>
                    <name>ge-0/0/0</name>
                    <description>keyboard room</description>
                    <unknown-option>$9$value-under-another-name</unknown-option>
                    <split-option>
                        $9$value-on-a-line-of-its-own
                    </split-option>
                </interface>
            </interfaces>
    </configuration>
</rpc-reply>
"""
    SSH = """#!/bin/bash
# Stands in for ssh: the connection commands do nothing, a command gets an answer.
case "$*" in
    *"-O exit"*|*-fN*) exit 0 ;;
    *"show configuration interfaces "*) cat "$(dirname "$0")/interfaces.xml" ;;
    *) echo "<rpc-reply><lacp-actor-key>7</lacp-actor-key></rpc-reply>" ;;
esac
"""

    def test_no_key_of_the_interfaces_part_is_saved(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake, out = os.path.join(tmp.name, "bin"), os.path.join(tmp.name, "out")
        os.mkdir(fake)
        with open(os.path.join(fake, "interfaces.xml"), "w") as fh:
            fh.write(self.INTERFACES)
        with open(os.path.join(fake, "ssh"), "w") as fh:
            fh.write(self.SSH)
        os.chmod(os.path.join(fake, "ssh"), 0o755)
        run = subprocess.run(["bash", os.path.join(ROOT, "tools", "capture-junos.sh"), "user@192.0.2.9", out], capture_output=True,
                             text=True, env={"PATH": fake + os.pathsep + os.environ["PATH"]})
        self.assertEqual((run.returncode, run.stderr), (0, ""), run.stdout)
        with open(os.path.join(out, "config-interfaces.xml")) as fh:
            saved = fh.read()
        for secret in ("vrrp-key-in-junos-form", "chap-secret<", "plain-pap-password", "value-under-another-name", "$9$"):
            self.assertNotIn(secret, saved)
        # Only the values went: the elements and everything else are as the switch sent them.
        removed = [line for line in self.INTERFACES.split("\n") if "$9$" in line or "plain-pap" in line]
        self.assertEqual(len(removed), 5)
        self.assertEqual([a for a, b in zip(self.INTERFACES.split("\n"), saved.split("\n")) if a != b], removed)
        self.assertEqual(saved.count("removed"), 5)
        self.assertIn("<authentication-key>removed</authentication-key>", saved)
        with open(os.path.join(out, "lacp.xml")) as fh:   # what is not configuration is saved as it came
            self.assertIn("<lacp-actor-key>7</lacp-actor-key>", fh.read())


if __name__ == "__main__":
    unittest.main()
