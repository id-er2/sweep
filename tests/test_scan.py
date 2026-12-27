#!/usr/bin/env python3
"""The scan walks the tree once, keeps one honest counter, and stays bounded."""

import argparse
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import sweep


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def options(**overrides):
    base = dict(
        no_large=False,
        no_duplicates=False,
        no_old=False,
        no_cache=False,
        include_appdata=False,
        min_size=1 * sweep.MB,
        top=40,
        dup_min_size=1 * sweep.MB,
        dup_timeout=60.0,
        old_days=90,
        old_min_size=1 * sweep.MB,
        cache_min_size=50 * sweep.MB,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


class Tree(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sweep-scan-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def make(self, relative, size=100, mtime=None):
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x" * size)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path


class WalkCountTests(Tree):
    def test_one_walk_for_all_sections(self):
        for index in range(12):
            self.make("folder/file-%02d.bin" % index, size=2 * sweep.MB)
        calls = []
        real = sweep._walk_files

        def counting(*args, **kwargs):
            calls.append(args[0])
            return real(*args, **kwargs)

        with mock.patch.object(sweep, "_walk_files", counting):
            sweep.scan([self.root], options())

        self.assertEqual(len(calls), 1, "the tree should be walked once, not once per section")


class ProgressTests(Tree):
    def test_counter_never_goes_backwards(self):
        for index in range(30):
            self.make("a/file-%02d.bin" % index, size=2 * sweep.MB)
        stream = FakeTTY()
        sweep.scan([self.root], options(), progress=sweep.Progress(stream=stream, every=0))
        numbers = [int(match) for match in __import__("re").findall(r": (\d+) files,", stream.getvalue())]
        self.assertTrue(numbers)
        self.assertEqual(numbers, sorted(numbers), "the counter jumped back to zero")

    def test_phases_are_named(self):
        self.make("a/file.bin", size=2 * sweep.MB)
        stream = FakeTTY()
        sweep.scan([self.root], options(), progress=sweep.Progress(stream=stream, every=0))
        text = stream.getvalue()
        self.assertIn("reading folders", text)
        self.assertIn("checking duplicates", text)

    def test_progress_is_quiet_when_not_a_terminal(self):
        self.make("a/file.bin", size=2 * sweep.MB)
        stream = io.StringIO()
        sweep.scan([self.root], options(), progress=sweep.Progress(stream=stream, every=0))
        self.assertEqual(stream.getvalue(), "")

    def test_keyboard_interrupt_escapes_the_scan(self):
        with mock.patch.object(sweep, "index_files", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sweep.scan([self.root], options())


class DuplicateBudgetTests(Tree):
    def test_cloud_files_are_left_alone(self):
        index = [
            ("C:\\Users\\m\\OneDrive\\a.bin", 5 * sweep.MB, 0.0, sweep.CLOUD_ATTRS),
            ("C:\\Users\\m\\OneDrive\\b.bin", 5 * sweep.MB, 0.0, sweep.CLOUD_ATTRS),
        ]
        stats = {}
        found = sweep.find_duplicates([], sweep.MB, index=index, stats=stats)
        self.assertEqual(found, [])
        self.assertEqual(stats["skipped"], 2)

    def test_budget_stops_the_comparison(self):
        left = self.make("one/big.bin", size=2 * sweep.MB)
        right = self.make("two/big.bin", size=2 * sweep.MB)
        index = sweep.index_files([self.root])
        stats = {}
        found = sweep.find_duplicates(
            [self.root], sweep.MB, index=index, budget_seconds=0.0001, stats=stats
        )
        self.assertEqual(found, [])
        self.assertTrue(stats["stopped"])

    def test_budget_zero_means_no_limit(self):
        self.make("one/big.bin", size=2 * sweep.MB)
        self.make("two/big.bin", size=2 * sweep.MB)
        index = sweep.index_files([self.root])
        stats = {}
        found = sweep.find_duplicates(
            [self.root], sweep.MB, index=index, budget_seconds=0, budget_bytes=0, stats=stats
        )
        self.assertEqual(len(found), 1)
        self.assertFalse(stats["stopped"])


class SkipTests(Tree):
    def test_appdata_is_skipped_by_default(self):
        self.make("AppData/Local/Temp/huge.bin", size=20 * sweep.MB)
        self.make("Documents/keep.bin", size=20 * sweep.MB)
        items = sweep.scan([self.root], options())
        paths = [item.path for item in items]
        self.assertTrue(any("keep.bin" in path for path in paths))
        self.assertFalse(any("huge.bin" in path for path in paths))

    def test_include_appdata_walks_it(self):
        self.make("AppData/Local/Temp/huge.bin", size=20 * sweep.MB)
        items = sweep.scan([self.root], options(include_appdata=True))
        self.assertTrue(any("huge.bin" in item.path for item in items))

    def test_node_modules_is_skipped(self):
        self.make("project/node_modules/pkg/big.bin", size=20 * sweep.MB)
        self.assertEqual(sweep.scan([self.root], options()), [])


class IndexReuseTests(Tree):
    def test_large_files_from_index_match_a_direct_call(self):
        self.make("a/big.bin", size=5 * sweep.MB)
        self.make("b/small.bin", size=1000)
        direct = sweep.find_large_files([self.root], sweep.MB, 10)
        index = sweep.index_files([self.root])
        reused = sweep.find_large_files([self.root], sweep.MB, 10, index=index)
        self.assertEqual([item.path for item in direct], [item.path for item in reused])

    def test_old_downloads_from_index_match_a_direct_call(self):
        old = self.make("Downloads/old.zip", size=3 * sweep.MB, mtime=1000)
        self.make("Downloads/new.zip", size=3 * sweep.MB)
        roots = [os.path.join(self.root, "Downloads")]
        now = 1000 + 400 * 86400
        direct = sweep.find_old_downloads(roots, 90, sweep.MB, now=now)
        index = sweep.index_files([self.root])
        reused = sweep.find_old_downloads(roots, 90, sweep.MB, now=now, index=index)
        self.assertEqual([item.path for item in direct], [item.path for item in reused])
        self.assertEqual([item.path for item in reused], [old])

    def test_scan_finds_the_same_large_file(self):
        self.make("a/big.bin", size=5 * sweep.MB)
        items = sweep.scan([self.root], options())
        self.assertEqual([os.path.basename(item.path) for item in items], ["big.bin"])


if __name__ == "__main__":
    unittest.main()
