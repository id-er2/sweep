#!/usr/bin/env python3
"""Checks on sweep.bat and the note it shows when Python is missing."""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

BAT = os.path.join(ROOT, "sweep.bat")
NOTE = os.path.join(ROOT, "python-missing.txt")


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


class BatchFileTests(unittest.TestCase):
    def setUp(self):
        self.raw = read_bytes(BAT)
        self.text = self.raw.decode("ascii")

    def test_stays_ascii(self):
        self.assertTrue(all(byte < 128 for byte in self.raw))

    def test_uses_windows_line_endings(self):
        self.assertIn(b"\r\n", self.raw)

    def test_switches_console_to_utf8(self):
        self.assertIn("chcp 65001", self.text.lower())

    def test_never_changes_directory(self):
        lowered = self.text.lower()
        self.assertNotIn("cd /d", lowered)
        self.assertNotIn("pushd", lowered)

    def test_runs_the_script_by_full_path(self):
        self.assertIn("%~dp0sweep.py", self.text)
        self.assertIn('"%SWEEP%"', self.text)

    def test_tries_the_py_launcher_first(self):
        self.assertIn("py -3", self.text)

    def test_probes_python_before_using_it(self):
        self.assertIn("print(7*6)", self.text)
        self.assertIn("42", self.text)

    def test_skips_the_store_stub(self):
        self.assertIn("WindowsApps", self.text)

    def test_shows_the_note_when_python_is_missing(self):
        self.assertIn("python-missing.txt", self.text)

    def test_passes_arguments_through(self):
        self.assertIn("%*", self.text)


class NoteTests(unittest.TestCase):
    def setUp(self):
        self.text = read_bytes(NOTE).decode("utf-8")

    def test_has_arabic(self):
        self.assertTrue(any("\u0600" <= char <= "\u06ff" for char in self.text))

    def test_has_the_download_link(self):
        self.assertIn("python.org/downloads", self.text)


class VersionTests(unittest.TestCase):
    def test_version_is_bumped(self):
        import sweep

        self.assertEqual(sweep.VERSION, "1.0.2")


if __name__ == "__main__":
    unittest.main()
