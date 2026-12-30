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

    def test_the_container_can_be_created_without_a_file(self):
        self.assertNotIn("--env-file", self.template.findtext("ExtraParams"))
        state = self.config[settings.BY_NAME["STATE_DIR"].default].get("Default")
        with open(os.path.join(tests.util.ROOT, "docs", "unraid.md")) as fh:
            self.assertIn(f"cd {state}", fh.read())

    def test_the_switch_types_are_those_the_general_names_work_for(self):
        """Unraid passes the whole list for a blank choice, or for none, so the first choice is a word and the value is given."""
        kind = self.config["SWITCH_TYPE"]
        self.assertEqual(kind.get("Default").split("|"), ["file", *envfile.PREFIX])
        self.assertEqual(kind.text, "file")

    def test_an_untouched_form_asks_for_the_switch_and_the_password_is_masked(self):
        env = {t: c.text or c.get("Default") for t, c in self.config.items() if t.startswith("SWITCH_")}
        self.assertEqual(set(env), {n for n in settings.BY_NAME if n.startswith("SWITCH_")})
        errors = envfile.general(env, settings.BY_NAME.__contains__)
        self.assertEqual((len(errors), env), (1, {}))
        self.assertIn("choose your switch", errors[0])
        self.assertEqual({t for t, c in self.config.items() if c.get("Mask") == "true"}, {"SWITCH_PASSWORD"})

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
