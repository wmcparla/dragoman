"""The scripts in tools/ that no other test runs."""
import os
import subprocess
import sys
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


if __name__ == "__main__":
    unittest.main()
