#!/usr/bin/env python3
"""Tests for sweep. Run with: python -m unittest discover -s tests -v"""

import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import sweep


def write_file(path, size, mtime=None):
    with open(path, "wb") as handle:
        handle.write(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class TempTree(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="sweep-test-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def make(self, relative, size=10, mtime=None):
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return write_file(path, size, mtime)


class SizeTests(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(sweep.human_size(0), "0 B")
        self.assertEqual(sweep.human_size(900), "900 B")
        self.assertEqual(sweep.human_size(2048), "2.0 KB")
        self.assertEqual(sweep.human_size(5 * sweep.MB), "5.0 MB")
        self.assertEqual(sweep.human_size(3 * sweep.GB), "3.0 GB")

    def test_parse_size(self):
        self.assertEqual(sweep.parse_size("10MB"), 10 * sweep.MB)
        self.assertEqual(sweep.parse_size("1.5 gb"), int(1.5 * sweep.GB))
        self.assertEqual(sweep.parse_size("512"), 512)
        self.assertEqual(sweep.parse_size("700K"), 700 * sweep.KB)
        with self.assertRaises(ValueError):
            sweep.parse_size("lots")

    def test_shorten_path_keeps_the_filename(self):
        path = "C:\\Users\\someone\\Downloads\\" + "a" * 120 + "\\file.iso"
        short = sweep.shorten_path(path, 60)
        self.assertLessEqual(len(short), 62)
        self.assertTrue(short.endswith("file.iso"))

    def test_short_path_is_untouched(self):
        self.assertEqual(sweep.shorten_path("C:\\Temp\\a.log", 60), "C:\\Temp\\a.log")


class PathTests(unittest.TestCase):
    def test_path_under(self):
        self.assertTrue(sweep.path_under("/data/a/b.txt", "/data"))
        self.assertTrue(sweep.path_under("/data", "/data"))
        self.assertFalse(sweep.path_under("/data2/b.txt", "/data"))
        self.assertFalse(sweep.path_under("/other", "/data"))


class ProtectionTests(TempTree):
    def setUp(self):
        super().setUp()
        self.system = os.path.join(self.root, "Windows")
        self.personal = os.path.join(self.root, "Documents")
        os.makedirs(self.system, exist_ok=True)
        os.makedirs(self.personal, exist_ok=True)
        self.file_in_system = self.make("Windows/system32.dll", 100)
        self.file_in_personal = self.make("Documents/thesis.docx", 100)
        self.free_file = self.make("Downloads/old.iso", 100)

    def reason(self, path, allow_personal=False):
        return sweep.protection_reason(
            path,
            protected=[self.system],
            personal=[self.personal],
            allow_personal=allow_personal,
        )

    def test_system_folder_is_blocked(self):
        self.assertEqual(self.reason(self.file_in_system), "a system folder")

    def test_personal_folder_is_blocked(self):
        self.assertIn("personal folder", self.reason(self.file_in_personal))

    def test_personal_folder_can_be_opened_on_request(self):
        self.assertIsNone(self.reason(self.file_in_personal, allow_personal=True))

    def test_ordinary_downloads_are_allowed(self):
        self.assertIsNone(self.reason(self.free_file))

    def test_folder_holding_a_protected_folder_is_blocked(self):
        self.assertIsNotNone(self.reason(self.root))

    def test_drive_root_is_blocked(self):
        self.assertEqual(self.reason(os.sep), "a whole drive")


class ScanTests(TempTree):
    def test_biggest_files_sorted_and_limited(self):
        self.make("a.bin", 5 * sweep.MB)
        self.make("sub/b.bin", 9 * sweep.MB)
        self.make("sub/c.bin", 2 * sweep.MB)
        items = sweep.find_large_files([self.root], sweep.MB, 2)
        self.assertEqual([os.path.basename(i.path) for i in items], ["b.bin", "a.bin"])
        self.assertEqual(items[0].category, sweep.CAT_LARGE)

    def test_min_size_filters_small_files(self):
        self.make("small.bin", 1000)
        self.make("big.bin", 3 * sweep.MB)
        items = sweep.find_large_files([self.root], sweep.MB, 10)
        self.assertEqual([os.path.basename(i.path) for i in items], ["big.bin"])

    def test_skipped_folders_are_not_walked(self):
        self.make("keep/a.bin", 3 * sweep.MB)
        self.make("skip/b.bin", 4 * sweep.MB)
        items = sweep.find_large_files(
            [self.root], sweep.MB, 10, skip=[os.path.join(self.root, "skip")]
        )
        self.assertEqual([os.path.basename(i.path) for i in items], ["a.bin"])

    def test_duplicates_flag_the_newer_copy_only(self):
        old = self.make("one.bin", 2 * sweep.MB, mtime=1000)
        new = self.make("two.bin", 2 * sweep.MB, mtime=2000)
        items = sweep.find_duplicates([self.root], sweep.MB)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].path, new)
        self.assertIn(old, items[0].note)

    def test_same_size_different_content_is_not_a_duplicate(self):
        self.make("a.bin", 2 * sweep.MB)
        path = os.path.join(self.root, "b.bin")
        with open(path, "wb") as handle:
            handle.write(b"y" * (2 * sweep.MB))
        self.assertEqual(sweep.find_duplicates([self.root], sweep.MB), [])

    def test_duplicates_respect_min_size(self):
        self.make("a.bin", 1000)
        self.make("b.bin", 1000)
        self.assertEqual(sweep.find_duplicates([self.root], sweep.MB), [])

    def test_old_downloads_uses_age(self):
        now = time.time()
        self.make("Downloads/ancient.iso", 6 * sweep.MB, mtime=now - 200 * 86400)
        self.make("Downloads/fresh.iso", 6 * sweep.MB, mtime=now - 2 * 86400)
        items = sweep.find_old_downloads([os.path.join(self.root, "Downloads")], 90, sweep.MB, now=now)
        self.assertEqual([os.path.basename(i.path) for i in items], ["ancient.iso"])
        self.assertIn("200 days", items[0].note)

    def test_measure_tree(self):
        self.make("cache/a.tmp", 100)
        self.make("cache/deep/b.tmp", 200)
        size, files = sweep.measure_tree(os.path.join(self.root, "cache"))
        self.assertEqual((size, files), (300, 2))

    def test_dedupe_items_keeps_the_more_specific_category(self):
        big = sweep.Item("/x/a.bin", 10, sweep.CAT_LARGE)
        copy = sweep.Item("/x/a.bin", 10, sweep.CAT_DUP, note="same as /x/b.bin")
        kept = sweep.dedupe_items([big, copy])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].category, sweep.CAT_DUP)

    def test_dedupe_items_keeps_order(self):
        first = sweep.Item("/x/one.bin", 10, sweep.CAT_LARGE)
        second = sweep.Item("/x/two.bin", 20, sweep.CAT_LARGE)
        self.assertEqual([i.path for i in sweep.dedupe_items([first, second])],
                         ["/x/one.bin", "/x/two.bin"])

    def test_numbering_follows_category_order(self):
        items = [
            sweep.Item("/x/cache", 10, sweep.CAT_CACHE),
            sweep.Item("/x/big", 10, sweep.CAT_LARGE),
        ]
        numbered = sweep.number_items(items)
        self.assertEqual([i.category for i in numbered], [sweep.CAT_LARGE, sweep.CAT_CACHE])
        self.assertEqual([i.index for i in numbered], [1, 2])


class SelectionTests(unittest.TestCase):
    def test_simple_list(self):
        self.assertEqual(sweep.parse_selection("3,1,2", 5), [1, 2, 3])

    def test_ranges(self):
        self.assertEqual(sweep.parse_selection("9-12", 20), [9, 10, 11, 12])
        self.assertEqual(sweep.parse_selection("1, 4-5", 10), [1, 4, 5])

    def test_reversed_range_is_read_backwards(self):
        self.assertEqual(sweep.parse_selection("12-9", 20), [9, 10, 11, 12])

    def test_all(self):
        self.assertEqual(sweep.parse_selection("all", 3), [1, 2, 3])
        self.assertEqual(sweep.parse_selection("*", 2), [1, 2])

    def test_repeats_collapse(self):
        self.assertEqual(sweep.parse_selection("2,2,2-3", 5), [2, 3])

    def test_bad_input(self):
        for text in ("", "x", "1-x", "0", "9", "1,,x"):
            with self.assertRaises(ValueError):
                sweep.parse_selection(text, 5)


class CleanTests(TempTree):
    def setUp(self):
        super().setUp()
        self.personal = os.path.join(self.root, "Documents")
        os.makedirs(self.personal, exist_ok=True)

    def item(self, relative, size=100):
        path = self.make(relative, size)
        return sweep.Item(path, size, sweep.CAT_LARGE)

    def test_dry_run_moves_nothing(self):
        item = self.item("a.bin")
        results = sweep.clean_items([item], [self.root], dry_run=True)
        self.assertEqual(results[0].status, "would-move")
        self.assertTrue(os.path.exists(item.path))

    def test_stub_remover_is_used(self):
        item = self.item("a.bin")
        seen = []

        def remover(path):
            seen.append(path)
            os.remove(path)

        results = sweep.clean_items([item], [self.root], remover=remover)
        self.assertEqual(results[0].status, "moved")
        self.assertEqual(seen, [item.path])
        self.assertFalse(os.path.exists(item.path))

    def test_protected_paths_are_skipped(self):
        item = self.item("Documents/thesis.docx")
        results = sweep.clean_items(
            [item], [self.root], remover=lambda path: self.fail("must not touch it"),
            personal=[self.personal],
        )
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("personal folder", results[0].message)
        self.assertTrue(os.path.exists(item.path))

    def test_paths_outside_the_roots_are_skipped(self):
        item = self.item("a.bin")
        results = sweep.clean_items([item], [self.personal], remover=lambda p: self.fail("no"))
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("outside", results[0].message)

    def test_file_that_changed_after_the_scan_is_skipped(self):
        item = self.item("a.bin", 100)
        with open(item.path, "wb") as handle:
            handle.write(b"x" * 500)
        results = sweep.clean_items([item], [self.root], remover=lambda p: self.fail("no"))
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("changed", results[0].message)

    def test_file_that_is_already_gone_is_skipped(self):
        item = self.item("a.bin")
        os.remove(item.path)
        results = sweep.clean_items([item], [self.root], remover=lambda p: self.fail("no"))
        self.assertEqual(results[0].status, "skipped")
        self.assertIn("already gone", results[0].message)

    def test_remover_errors_are_reported_not_raised(self):
        item = self.item("a.bin")

        def remover(path):
            raise OSError("locked by another program")

        results = sweep.clean_items([item], [self.root], remover=remover)
        self.assertEqual(results[0].status, "failed")
        self.assertIn("locked", results[0].message)

    def test_recycle_bin_refuses_on_this_platform(self):
        if os.name == "nt":
            self.skipTest("this test is for the non-Windows guard")
        with self.assertRaises(sweep.RecycleBinUnavailable):
            sweep.send_to_recycle_bin(self.make("a.bin"))

    def test_cache_folder_is_not_size_checked(self):
        folder = os.path.join(self.root, "Temp")
        os.makedirs(folder)
        write_file(os.path.join(folder, "x.tmp"), 50)
        item = sweep.Item(folder, 50, sweep.CAT_CACHE)
        write_file(os.path.join(folder, "y.tmp"), 70)
        results = sweep.clean_items([item], [self.root], remover=lambda p: None)
        self.assertEqual(results[0].status, "moved")


class ReportTests(TempTree):
    def test_report_lists_every_item_with_its_number(self):
        items = [
            sweep.Item(os.path.join(self.root, "big.iso"), 3 * sweep.GB, sweep.CAT_LARGE),
            sweep.Item(os.path.join(self.root, "copy.iso"), 3 * sweep.GB, sweep.CAT_DUP,
                       note="same as big.iso"),
        ]
        sweep.number_items(items)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            sweep.print_report(items, [self.root], 1.5)
        text = buffer.getvalue()
        self.assertIn("BIGGEST FILES", text)
        self.assertIn("DUPLICATE FILES", text)
        self.assertIn("Total: 2 items", text)
        self.assertIn("nothing has been touched", text.lower())
        for item in items:
            self.assertIn(str(item.index), text)

    def test_empty_report_says_so(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            sweep.print_report([], [self.root], 0.2)
        self.assertIn("disk is fine", buffer.getvalue())

    def test_saved_report_round_trip(self):
        items = [sweep.Item(self.make("a.bin", 200), 200, sweep.CAT_LARGE, note="x")]
        sweep.number_items(items)
        path = os.path.join(self.root, "report.json")
        sweep.save_report(path, items, [self.root])
        loaded, roots = sweep.load_report(path)
        self.assertEqual(roots, [self.root])
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].path, items[0].path)
        self.assertEqual(loaded[0].index, 1)

    def test_bad_report_file_raises(self):
        path = os.path.join(self.root, "bad.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError):
            sweep.load_report(path)


if __name__ == "__main__":
    unittest.main()
