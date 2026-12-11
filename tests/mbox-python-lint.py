#!/usr/bin/env python3
"""Static lint gate over the guest programs shipped into the box.

A use-before-assignment or undefined name in a guest program does not fail
at build time -- it fails when a box starts and the program crashes in
front of the user (the camera guest once died exactly this way on an
unbound 'loop').  pyflakes catches that class cheaply; keep the guest
programs free of it.

Usage: python3 tests/mbox-python-lint.py
"""
import subprocess
import unittest
from pathlib import Path

from mbox_test_tools import tool

REPO = Path(__file__).resolve().parents[1]
FALLBACK = '/nix/store/0fxa7gdp0awjvf7kv808048lp358h6wc-python3.14-pyflakes-3.4.0/bin/pyflakes'


class PyflakesTests(unittest.TestCase):
    def test_guest_programs_are_clean(self):
        pyflakes = tool('pyflakes', 'bin/pyflakes', FALLBACK)
        targets = sorted((REPO / 'programs/mbox').glob('*.py'))
        self.assertTrue(targets, 'no guest programs found to lint')
        proc = subprocess.run([pyflakes, *map(str, targets)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0,
                         'pyflakes findings:\n' + proc.stdout + proc.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
