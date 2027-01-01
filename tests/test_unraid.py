"""The Unraid template (docs/unraid.md): it parses, and what it sets is what the agent and Community Applications accept."""
import os
import unittest
import xml.etree.ElementTree as ET

import tests.util
import envfile
import settings

RAW = "https://raw.githubusercontent.com/wmcparla/dragoman/main/"


def parse(*path):
    return ET.parse(os.path.join(tests.util.ROOT, *path)).getroot()


class Unraid(unittest.TestCase):
    def setUp(self):
        self.template = parse("unraid", "dragoman.xml")
        self.config = {c.get("Target"): c for c in self.template.findall("Config")}

    def test_variables_are_settings_with_good_defaults(self):
        for target, c in self.config.items():
            if c.get("Type") == "Variable":
                self.assertIn(target, settings.BY_NAME)
                if c.get("Default") and settings.BY_NAME[target].check:
                    settings.BY_NAME[target].check(c.get("Default"))

    def test_every_config_has_the_nine_attributes(self):
        want = {"Name", "Target", "Default", "Mode", "Description", "Type", "Display", "Required", "Mask"}
        for c in self.template.findall("Config"):
            self.assertEqual(set(c.attrib), want)

    def test_a_container_as_installed_waits_for_setup_on_its_page(self):
        self.assertNotIn("--env-file", self.template.findtext("ExtraParams"))
        env = {t: c.text or c.get("Default") for t, c in self.config.items() if c.get("Type") == "Variable"}
        self.assertEqual(set(env), {"WEB_PORT"})
        port = self.config[env["WEB_PORT"]]
        self.assertEqual((port.get("Type"), port.get("Mode")), ("Port", "tcp"))
        self.assertEqual(self.template.findtext("WebUI"), f"http://[IP]:[PORT:{env['WEB_PORT']}]/")
        self.assertFalse(envfile.chosen({**env, "STATE_DIR": "/nowhere"}))

    def test_the_controller_can_adopt_over_ssh(self):
        """A controller in a container on the same server logs in on port 22, so the agent has to listen there."""
        ssh = self.config.get("DEVICE_SSH_PORT")
        self.assertEqual(ssh.get("Default") if ssh is not None else settings.BY_NAME["DEVICE_SSH_PORT"].default, "22")
        self.assertIn("--sysctl=net.ipv4.ip_unprivileged_port_start=0", self.template.findtext("ExtraParams"))

    def test_links_into_this_repository_exist(self):
        profile = parse("ca_profile.xml")
        self.assertTrue(profile.findtext("Profile").strip())
        for icon in (self.template.findtext("Icon"), profile.findtext("Icon")):
            self.assertTrue(icon.startswith(RAW))
            self.assertTrue(os.path.isfile(os.path.join(tests.util.ROOT, icon[len(RAW):])))


if __name__ == "__main__":
    unittest.main()
