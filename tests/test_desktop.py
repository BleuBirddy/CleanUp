# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for desktop_cleaner. Everything happens inside temporary folders."""
from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cleanup import desktop_cleaner
from cleanup.desktop_cleaner import (
    apply_moves,
    categorize,
    default_desktop_path,
    plan_desktop,
    undo_run,
)
from cleanup.models import Move, Rules
from cleanup.safety import SafetyError
from cleanup.undo import UndoError, UndoLog

NOW = 1_800_000_000.0  # fixed clock so the "recently modified" rule is deterministic


def snapshot(root: Path) -> dict:
    """Every folder and file under root: relative path -> bytes (None for folders)."""
    tree = {}
    for dirpath, dirnames, filenames in os.walk(str(root)):
        for name in dirnames:
            tree[os.path.relpath(os.path.join(dirpath, name), str(root))] = None
        for name in filenames:
            full = os.path.join(dirpath, name)
            with open(full, "rb") as handle:
                tree[os.path.relpath(full, str(root))] = handle.read()
    return tree


class TempCase(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        base = Path(holder.name).resolve()  # macOS temp dirs are symlinked
        self.folder = base / "desk"
        self.undo_dir = base / "undo"
        self.folder.mkdir()
        self.rules = Rules()

    def make(self, name, content=b"x", age=3600.0, folder=None):
        path = (folder or self.folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(str(path), (NOW - age, NOW - age))
        return path

    def plan(self):
        return plan_desktop(self.folder, self.rules, now=NOW)

    def new_log(self):
        return desktop_cleaner.new_desktop_log(self.folder, self.undo_dir)

    def dsts(self, moves):
        return [str(m.dst.relative_to(self.folder)) for m in moves]


class DefaultPathTests(unittest.TestCase):
    def test_xdg_wins(self):
        with mock.patch.dict(os.environ, {"XDG_DESKTOP_DIR": "/example/desk"}):
            self.assertEqual(default_desktop_path(), Path("/example/desk"))

    def test_falls_back_to_home_desktop(self):
        env = {k: v for k, v in os.environ.items() if k != "XDG_DESKTOP_DIR"}
        with tempfile.TemporaryDirectory() as fake_home:
            env["HOME"] = fake_home
            env["USERPROFILE"] = fake_home
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(default_desktop_path(), Path(fake_home) / "Desktop")


class CategorizeTests(unittest.TestCase):
    def setUp(self):
        self.rules = Rules()

    def test_known_extensions(self):
        self.assertEqual(categorize("photo.png", self.rules), "Images")
        self.assertEqual(categorize("report.pdf", self.rules), "Documents")
        self.assertEqual(categorize("data.csv", self.rules), "Spreadsheets")

    def test_upper_case_extension(self):
        self.assertEqual(categorize("PHOTO.JPG", self.rules), "Images")
        self.assertEqual(categorize("Report.PdF", self.rules), "Documents")

    def test_double_extension_uses_last_suffix(self):
        self.assertEqual(categorize("archive.tar.gz", self.rules), "Archives")
        self.assertEqual(categorize("notes.txt.zip", self.rules), "Archives")
        self.assertEqual(categorize("backup.zip.txt", self.rules), "Documents")

    def test_no_extension_is_other(self):
        self.assertEqual(categorize("README", self.rules), "Other")

    def test_dotfile_without_extension_is_other(self):
        self.assertEqual(categorize(".bashrc", self.rules), "Other")

    def test_unknown_extension_is_other(self):
        self.assertEqual(categorize("thing.qqqq", self.rules), "Other")

    def test_custom_categories(self):
        self.rules.desktop_categories = {"Fonts": ["ttf"]}
        self.assertEqual(categorize("a.TTF", self.rules), "Fonts")
        self.assertEqual(categorize("a.png", self.rules), "Other")


class PlanTests(TempCase):
    def test_basic_destinations_and_order(self):
        self.make("b.png")
        self.make("A.pdf")
        self.make("c")
        moves = self.plan()
        self.assertEqual(
            self.dsts(moves),
            [os.path.join("Sorted", "Documents", "A.pdf"),
             os.path.join("Sorted", "Images", "b.png"),
             os.path.join("Sorted", "Other", "c")],
        )
        self.assertEqual([m.category for m in moves], ["Documents", "Images", "Other"])
        self.assertEqual(moves[0].src, self.folder.resolve() / "A.pdf")

    def test_sort_is_case_insensitive_and_stable(self):
        for name in ["b.txt", "B2.txt", "a.txt", "C.txt"]:
            self.make(name)
        names = [m.src.name for m in self.plan()]
        self.assertEqual(names, ["a.txt", "b.txt", "B2.txt", "C.txt"])
        self.assertEqual(names, [m.src.name for m in self.plan()])

    def test_custom_sorted_dir_name(self):
        self.rules.sorted_dir_name = "Tidy"
        self.make("a.png")
        self.assertEqual(self.dsts(self.plan()), [os.path.join("Tidy", "Images", "a.png")])

    def test_planning_changes_nothing(self):
        self.make("a.png")
        self.make("b.pdf")
        before = snapshot(self.folder)
        self.plan()
        self.assertEqual(snapshot(self.folder), before)

    def test_only_top_level_is_looked_at(self):
        self.make("sub/inner.png")
        self.make("top.png")
        self.assertEqual([m.src.name for m in self.plan()], ["top.png"])

    def test_skips_directories(self):
        (self.folder / "Some Folder").mkdir()
        (self.folder / "Sorted").mkdir()
        self.assertEqual(self.plan(), [])

    def test_skips_symlinks(self):
        target = self.make("real.png")
        folder_target = self.folder / "dir"
        folder_target.mkdir()
        try:
            os.symlink(str(target), str(self.folder / "link.png"))
            os.symlink(str(folder_target), str(self.folder / "dirlink"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available here")
        self.assertEqual([m.src.name for m in self.plan()], ["real.png"])

    def test_skips_dangling_symlink(self):
        try:
            os.symlink(str(self.folder / "missing.png"), str(self.folder / "dangling.png"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available here")
        self.assertEqual(self.plan(), [])

    def test_skips_hidden_and_system_files(self):
        for name in [".hidden.png", ".DS_Store", "desktop.ini", "Thumbs.db", "THUMBS.DB", "Desktop.INI"]:
            self.make(name)
        self.make("visible.png")
        self.assertEqual([m.src.name for m in self.plan()], ["visible.png"])

    def test_windows_hidden_attribute_is_recognised(self):
        hidden = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_HIDDEN)
        plain = SimpleNamespace(st_file_attributes=0)
        self.assertTrue(desktop_cleaner._is_hidden("a.png", hidden))
        self.assertFalse(desktop_cleaner._is_hidden("a.png", plain))

    def test_skips_launchers(self):
        for name in ["App.lnk", "Thing.desktop", "Link.url", "Site.webloc", "Shortcut.LNK"]:
            self.make(name)
        (self.folder / "Tool.app").mkdir()
        self.assertEqual(self.plan(), [])

    def test_skips_unfinished_downloads(self):
        for name in ["a.crdownload", "b.part", "c.download", "d.tmp", "e.partial", "F.CRDOWNLOAD"]:
            self.make(name)
        self.assertEqual(self.plan(), [])

    def test_skips_office_lock_files(self):
        self.make("~$report.docx")
        self.make("report.docx")
        self.assertEqual([m.src.name for m in self.plan()], ["report.docx"])

    def test_skips_recently_modified(self):
        self.rules.recent_minutes = 10
        self.make("fresh.png", age=60)
        self.make("old.png", age=11 * 60)
        self.assertEqual([m.src.name for m in self.plan()], ["old.png"])

    def test_recent_boundary_is_inclusive_of_old_enough(self):
        self.rules.recent_minutes = 10
        self.make("edge.png", age=600)
        self.make("just_inside.png", age=599)
        self.assertEqual([m.src.name for m in self.plan()], ["edge.png"])

    def test_recent_minutes_zero_moves_everything_not_in_the_future(self):
        self.rules.recent_minutes = 0
        self.make("now.png", age=0)
        self.make("future.png", age=-5)
        self.assertEqual([m.src.name for m in self.plan()], ["now.png"])

    def test_default_now_uses_the_real_clock(self):
        self.rules.recent_minutes = 10
        path = self.folder / "new.png"
        path.write_bytes(b"x")  # modified just now
        self.assertEqual(plan_desktop(self.folder, self.rules), [])

    def test_collision_with_existing_destination(self):
        self.make("a.txt", folder=self.folder / "Sorted" / "Documents")
        self.make("a.txt")
        self.assertEqual(self.dsts(self.plan()), [os.path.join("Sorted", "Documents", "a (1).txt")])

    def test_collision_numbering_skips_taken_numbers(self):
        docs = self.folder / "Sorted" / "Documents"
        self.make("a.txt", folder=docs)
        self.make("a (1).txt", folder=docs)
        self.make("a.txt")
        self.assertEqual(self.dsts(self.plan()), [os.path.join("Sorted", "Documents", "a (2).txt")])

    def test_collision_without_extension(self):
        self.make("notes", folder=self.folder / "Sorted" / "Other")
        self.make("notes")
        self.assertEqual(self.dsts(self.plan()), [os.path.join("Sorted", "Other", "notes (1)")])

    def test_two_planned_files_never_share_a_destination(self):
        docs = self.folder / "Sorted" / "Documents"
        self.make("a.txt", folder=docs)           # occupies the plain name
        self.make("a (1).txt", content=b"one")    # sorts first and claims "a (1).txt"
        self.make("a.txt", content=b"two")        # would also pick "a (1).txt"
        moves = self.plan()
        dsts = [str(m.dst) for m in moves]
        self.assertEqual(len(dsts), len(set(dsts)))
        self.assertEqual(
            self.dsts(moves),
            [os.path.join("Sorted", "Documents", "a (1).txt"),
             os.path.join("Sorted", "Documents", "a (2).txt")],
        )

    def test_refuses_missing_folder(self):
        with self.assertRaises(SafetyError):
            plan_desktop(self.folder / "nope", self.rules, now=NOW)

    def test_refuses_a_file(self):
        path = self.make("a.txt")
        with self.assertRaises(SafetyError):
            plan_desktop(path, self.rules, now=NOW)

    def test_refuses_filesystem_root(self):
        with self.assertRaises(SafetyError):
            plan_desktop(Path(os.path.abspath(os.sep)), self.rules, now=NOW)

    def test_refuses_home_folder(self):
        fake_home = self.folder / "home"
        fake_home.mkdir()
        self.make("a.png", folder=fake_home)
        with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
            with self.assertRaises(SafetyError):
                plan_desktop(fake_home, self.rules, now=NOW)
        self.assertTrue((fake_home / "a.png").exists())

    def test_desktop_inside_home_is_allowed(self):
        fake_home = self.folder / "home"
        desktop = fake_home / "Desktop"
        self.make("a.png", folder=desktop)
        with mock.patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
            moves = plan_desktop(desktop, self.rules, now=NOW)
        self.assertEqual([m.src.name for m in moves], ["a.png"])


class ApplyTests(TempCase):
    def test_moves_files_and_creates_folders(self):
        self.make("a.png", b"image")
        self.make("b.pdf", b"doc")
        self.make("c", b"other")
        result = apply_moves(self.plan(), self.new_log())
        self.assertEqual((result.done, result.skipped, result.failed), (3, 0, []))
        sorted_dir = self.folder / "Sorted"
        self.assertEqual((sorted_dir / "Images" / "a.png").read_bytes(), b"image")
        self.assertEqual((sorted_dir / "Documents" / "b.pdf").read_bytes(), b"doc")
        self.assertEqual((sorted_dir / "Other" / "c").read_bytes(), b"other")
        self.assertFalse((self.folder / "a.png").exists())

    def test_log_is_saved_with_every_move(self):
        self.make("a.png")
        self.make("b.pdf")
        moves = self.plan()
        log = self.new_log()
        apply_moves(moves, log)
        saved = json.loads(log.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["kind"], "desktop")
        self.assertEqual([(e["from"], e["to"]) for e in saved["entries"]], [(str(m.src), str(m.dst)) for m in moves])
        for entry in saved["entries"]:
            moved = Path(entry["to"]).stat()
            self.assertEqual((entry["size"], entry["mtime_ns"]), (moved.st_size, moved.st_mtime_ns))
        self.assertEqual(saved["meta"], {"folder": str(self.folder)})

    def test_log_is_on_disk_before_the_first_move(self):
        self.make("a.png")
        self.make("b.pdf")
        moves = self.plan()
        log = self.new_log()
        seen = []
        real_move = desktop_cleaner._exclusive_move

        def spy(src, dst, expected):
            if not seen:  # look at the first call only
                seen.append(json.loads(log.path.read_text(encoding="utf-8"))["entries"])
                self.assertTrue(os.path.exists(src))
            return real_move(src, dst, expected)

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=spy):
            apply_moves(moves, log)
        self.assertEqual(len(seen), 1)
        self.assertEqual([e["from"] for e in seen[0]], [str(m.src) for m in moves])

    def test_interrupt_in_the_middle_keeps_only_the_files_that_moved(self):
        # The saved log must not list files that were never moved.
        self.make("a.png", b"1")
        self.make("b.pdf", b"2")
        moves = self.plan()
        log = self.new_log()
        calls = []
        real_move = desktop_cleaner._exclusive_move

        def interrupt_on_second(src, dst, expected):
            calls.append(src)
            if len(calls) == 2:
                raise KeyboardInterrupt()
            return real_move(src, dst, expected)

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=interrupt_on_second):
            with self.assertRaises(KeyboardInterrupt):
                apply_moves(moves, log)
        reloaded = UndoLog.load(log.path)
        self.assertEqual([os.path.basename(e["from"]) for e in reloaded.entries], ["a.png"])
        self.assertEqual([os.path.basename(e["from"]) for e in log.entries], ["a.png"])
        self.assertTrue((self.folder / "b.pdf").exists())
        result = undo_run(reloaded)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertEqual((self.folder / "a.png").read_bytes(), b"1")
        self.assertEqual((self.folder / "b.pdf").read_bytes(), b"2")

    def test_interrupt_after_a_file_arrived_keeps_that_file_in_the_log(self):
        self.make("a.png", b"1")
        self.make("b.pdf", b"2")
        moves = self.plan()
        log = self.new_log()
        calls = []
        real_move = desktop_cleaner._exclusive_move

        def interrupt_after_second(src, dst, expected):
            calls.append(src)
            real_move(src, dst, expected)
            if len(calls) == 2:
                raise KeyboardInterrupt()

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=interrupt_after_second):
            with self.assertRaises(KeyboardInterrupt):
                apply_moves(moves, log)
        self.assertEqual(sorted(os.path.basename(e["from"]) for e in UndoLog.load(log.path).entries),
                         ["a.png", "b.pdf"])
        self.assertEqual(undo_run(UndoLog.load(log.path)).done, 2)

    def test_nothing_moves_if_the_log_cannot_be_saved(self):
        self.make("a.png")
        moves = self.plan()
        log = self.new_log()
        with mock.patch.object(log, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                apply_moves(moves, log)
        self.assertTrue((self.folder / "a.png").exists())
        self.assertFalse((self.folder / "Sorted").exists())

    def test_one_failure_does_not_stop_the_rest(self):
        for name in ["a.png", "b.pdf", "c.zip"]:
            self.make(name, name.encode())
        moves = self.plan()
        real_move = desktop_cleaner._exclusive_move

        def flaky(src, dst, expected):
            if os.path.basename(src) == "b.pdf":
                raise PermissionError(13, "Permission denied")
            return real_move(src, dst, expected)

        log = self.new_log()
        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            result = apply_moves(moves, log)
        self.assertEqual(result.done, 2)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(len(result.failed), 1)
        what, why = result.failed[0]
        self.assertTrue(what.endswith("b.pdf"))
        self.assertIn("Permission denied", why)
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertTrue((self.folder / "Sorted" / "Images" / "a.png").exists())
        self.assertTrue((self.folder / "Sorted" / "Archives" / "c.zip").exists())

    def test_failed_files_are_removed_from_the_saved_log(self):
        for name in ["a.png", "b.pdf", "c.zip"]:
            self.make(name)
        moves = self.plan()
        real_move = desktop_cleaner._exclusive_move

        def flaky(src, dst, expected):
            if os.path.basename(src) == "b.pdf":
                raise OSError("boom")
            return real_move(src, dst, expected)

        log = self.new_log()
        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            apply_moves(moves, log)
        on_disk = UndoLog.load(log.path)
        self.assertEqual(
            sorted(os.path.basename(e["from"]) for e in on_disk.entries), ["a.png", "c.zip"]
        )
        self.assertEqual(
            sorted(os.path.basename(e["from"]) for e in log.entries), ["a.png", "c.zip"]
        )

    def test_vanished_source_is_skipped_and_not_logged(self):
        keep = self.make("keep.png")
        gone = self.make("gone.png")
        moves = self.plan()
        gone.unlink()
        log = self.new_log()
        result = apply_moves(moves, log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertFalse(keep.exists())
        self.assertEqual([os.path.basename(e["from"]) for e in UndoLog.load(log.path).entries], ["keep.png"])

    def test_existing_destination_is_never_overwritten(self):
        self.make("a.png", b"new")
        moves = self.plan()
        blocker = self.make("a.png", b"precious", folder=self.folder / "Sorted" / "Images")
        log = self.new_log()
        result = apply_moves(moves, log)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 1, []))
        self.assertEqual(blocker.read_bytes(), b"precious")
        self.assertEqual((self.folder / "a.png").read_bytes(), b"new")
        self.assertEqual(UndoLog.load(log.path).entries, [])
        # Undo of this empty log must not touch the blocker.
        undo_run(UndoLog.load(log.path))
        self.assertEqual(blocker.read_bytes(), b"precious")

    def test_apply_with_no_moves(self):
        log = self.new_log()
        result = apply_moves([], log)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 0, []))

    def test_works_when_sorted_folder_already_exists(self):
        self.make("old.png", b"old", folder=self.folder / "Sorted" / "Images")
        self.make("a.png", b"new")
        result = apply_moves(self.plan(), self.new_log())
        self.assertEqual(result.done, 1)
        self.assertEqual((self.folder / "Sorted" / "Images" / "old.png").read_bytes(), b"old")


class UndoTests(TempCase):
    def apply(self, *names):
        for name in names:
            self.make(name, ("content of " + name).encode())
        log = self.new_log()
        result = apply_moves(self.plan(), log)
        self.assertEqual(result.failed, [])
        return log

    def test_undo_restores_files(self):
        log = self.apply("a.png", "b.pdf")
        result = undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (2, 0, []))
        self.assertEqual((self.folder / "a.png").read_bytes(), b"content of a.png")
        self.assertEqual((self.folder / "b.pdf").read_bytes(), b"content of b.pdf")

    def test_undo_from_a_log_loaded_from_disk(self):
        log = self.apply("a.png")
        result = undo_run(UndoLog.load(log.path))
        self.assertEqual(result.done, 1)
        self.assertTrue((self.folder / "a.png").exists())

    def test_undo_removes_the_folders_it_created(self):
        log = self.apply("a.png", "b.pdf")
        undo_run(log)
        self.assertFalse((self.folder / "Sorted").exists())

    def test_undo_skips_files_that_are_gone(self):
        log = self.apply("a.png", "b.pdf")
        (self.folder / "Sorted" / "Images" / "a.png").unlink()
        result = undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertFalse((self.folder / "a.png").exists())

    def test_undo_next_to_an_occupied_original(self):
        log = self.apply("a.png")
        (self.folder / "a.png").write_bytes(b"someone else's file")
        result = undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertEqual((self.folder / "a.png").read_bytes(), b"someone else's file")
        self.assertEqual((self.folder / "a (restored).png").read_bytes(), b"content of a.png")

    def test_undo_numbers_restored_copies(self):
        log = self.apply("a.png")
        (self.folder / "a.png").write_bytes(b"1")
        (self.folder / "a (restored).png").write_bytes(b"2")
        undo_run(log)
        self.assertEqual((self.folder / "a (restored 2).png").read_bytes(), b"content of a.png")
        self.assertEqual((self.folder / "a.png").read_bytes(), b"1")
        self.assertEqual((self.folder / "a (restored).png").read_bytes(), b"2")

    def test_undo_restored_name_without_extension(self):
        log = self.apply("notes")
        (self.folder / "notes").write_bytes(b"other")
        undo_run(log)
        self.assertEqual((self.folder / "notes (restored)").read_bytes(), b"content of notes")

    def test_undo_never_removes_a_folder_that_still_has_files(self):
        log = self.apply("a.png")
        extra = self.make("keep.png", b"keep", folder=self.folder / "Sorted" / "Images")
        undo_run(log)
        self.assertEqual(extra.read_bytes(), b"keep")
        self.assertTrue((self.folder / "Sorted" / "Images").is_dir())
        self.assertTrue((self.folder / "a.png").exists())

    def test_undo_keeps_sorted_folder_while_other_categories_remain(self):
        log = self.apply("a.png")
        other = self.make("z.zip", b"zip", folder=self.folder / "Sorted" / "Archives")
        undo_run(log)
        self.assertFalse((self.folder / "Sorted" / "Images").exists())
        self.assertEqual(other.read_bytes(), b"zip")

    def test_undo_keeps_unrelated_empty_folders_inside_sorted(self):
        log = self.apply("a.png")
        (self.folder / "Sorted" / "Mine").mkdir()
        undo_run(log)
        self.assertTrue((self.folder / "Sorted" / "Mine").is_dir())
        self.assertFalse((self.folder / "Sorted" / "Images").exists())

    def test_undo_refuses_entries_outside_the_expected_layout(self):
        elsewhere = self.folder / "elsewhere"
        target = self.make("moved.png", b"data", folder=elsewhere)
        original = self.folder / "moved.png"
        log = self.new_log()
        log.add({"from": str(original), "to": str(target), "size": 4, "mtime_ns": target.stat().st_mtime_ns})
        with self.assertRaisesRegex(UndoError, "outside the sorted folder"):
            undo_run(log)
        self.assertEqual(target.read_bytes(), b"data")
        self.assertFalse(original.exists())
        self.assertTrue(elsewhere.is_dir())

    def test_undo_refuses_a_whole_log_with_a_damaged_entry_and_moves_nothing(self):
        log = self.apply("a.png")
        log.entries.insert(0, {"nope": 1})
        with self.assertRaises(UndoError):
            undo_run(log)
        self.assertTrue((self.folder / "Sorted" / "Images" / "a.png").exists())
        self.assertFalse((self.folder / "a.png").exists())

    def test_undo_failure_is_recorded_and_others_continue(self):
        log = self.apply("a.png", "b.pdf")
        real_move = desktop_cleaner._exclusive_move

        def flaky(src, dst, expected):
            if os.path.basename(src) == "a.png":
                raise PermissionError(13, "Permission denied")
            return real_move(src, dst, expected)

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            result = undo_run(log)
        self.assertEqual((result.done, len(result.failed)), (1, 1))
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertTrue((self.folder / "Sorted" / "Images" / "a.png").exists())

    def test_apply_then_undo_leaves_the_tree_identical(self):
        self.make("photo.JPG", b"\x00\x01\x02")
        self.make("report.pdf", b"%PDF")
        self.make("archive.tar.gz", b"\x1f\x8b")
        self.make("README", b"hello")
        self.make("data.csv", b"a,b\n1,2\n")
        self.make("fresh.png", b"too new", age=30)
        self.make(".hidden", b"h")
        self.make("~$lock.docx", b"l")
        self.make("download.crdownload", b"d")
        self.make("sub/inner.txt", b"inner")
        (self.folder / "Empty Dir").mkdir()
        before = snapshot(self.folder)
        log = self.new_log()
        result = apply_moves(self.plan(), log)
        self.assertEqual((result.done, result.skipped, result.failed), (5, 0, []))
        self.assertNotEqual(snapshot(self.folder), before)
        undone = undo_run(log)
        self.assertEqual((undone.done, undone.skipped, undone.failed), (5, 0, []))
        self.assertEqual(snapshot(self.folder), before)

    def test_roundtrip_with_collisions_and_existing_sorted_folder(self):
        self.make("a.txt", b"already sorted", folder=self.folder / "Sorted" / "Documents")
        self.make("a.txt", b"new one")
        self.make("a (1).txt", b"second")
        before = snapshot(self.folder)
        log = self.new_log()
        result = apply_moves(self.plan(), log)
        self.assertEqual((result.done, result.failed), (2, []))
        undone = undo_run(log)
        self.assertEqual((undone.done, undone.failed), (2, []))
        self.assertEqual(snapshot(self.folder), before)

    def test_roundtrip_after_a_partial_failure(self):
        for name in ["a.png", "b.pdf", "c.zip"]:
            self.make(name, name.encode())
        before = snapshot(self.folder)
        real_move = desktop_cleaner._exclusive_move

        def flaky(src, dst, expected):
            if os.path.basename(src) == "b.pdf":
                raise OSError("boom")
            return real_move(src, dst, expected)

        log = self.new_log()
        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            apply_moves(self.plan(), log)
        # Documents/ was created for the failing file and may be left empty; undo still restores everything.
        undone = undo_run(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (2, 0, []))
        after = snapshot(self.folder)
        for path, content in before.items():
            self.assertEqual(after.get(path), content)


def symlink_or_skip(testcase, link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        testcase.skipTest("symlinks are not available here")


class HostileUndoLogTests(TempCase):
    """A log is only a file. It may be old, damaged or written by someone else: undo must not trust it."""

    def setUp(self):
        super().setUp()
        self.base = self.folder.parent
        self.secret_dir = self.base / "keys"
        self.secret_dir.mkdir()
        self.secret = self.secret_dir / "id_rsa"
        self.secret.write_bytes(b"PRIVATE KEY")
        self.sharing = self.base / "shared"
        self.sharing.mkdir()

    def log_with(self, entries, meta="default", kind="desktop"):
        if meta == "default":
            meta = {"folder": str(self.folder)}
        log = UndoLog(kind, self.undo_dir, meta=meta)
        for entry in entries:
            log.add(entry)
        log.save()
        return UndoLog.load(log.path)

    def entry(self, original, current, size=None, mtime_ns=None):
        stat_result = Path(current).stat() if os.path.lexists(current) else None
        return {"from": str(original), "to": str(current),
                "size": size if size is not None else (stat_result.st_size if stat_result else 0),
                "mtime_ns": mtime_ns if mtime_ns is not None else (stat_result.st_mtime_ns if stat_result else 0)}

    def assertRefused(self, log, pattern=None):
        before = snapshot(self.base)
        with self.assertRaises(UndoError) as caught:
            undo_run(log)
        if pattern:
            self.assertRegex(str(caught.exception), pattern)
        self.assertEqual(snapshot(self.base), before, "a refused log must change nothing")
        self.assertEqual(self.secret.read_bytes(), b"PRIVATE KEY")

    def sorted_file(self, name="a.png", content=b"data"):
        return self.make(name, content, folder=self.folder / "Sorted" / "Images")

    def test_reproduction_private_key_cannot_be_moved_into_a_shared_folder(self):
        # The original bug: from=<shared>/id_rsa, to=<keys>/id_rsa moved the key out of its folder.
        log = self.log_with([self.entry(self.sharing / "id_rsa", self.secret)])
        self.assertRefused(log, "outside the sorted folder")
        self.assertFalse((self.sharing / "id_rsa").exists())

    def test_reproduction_whole_folder_cannot_be_moved(self):
        documents = self.base / "Documents"
        (documents / "inner").mkdir(parents=True)
        log = self.log_with([self.entry(self.folder / "Documents", documents)])
        self.assertRefused(log)
        self.assertTrue((documents / "inner").is_dir())

    def test_dotdot_in_a_path_is_refused(self):
        self.sorted_file()
        sneaky = str(self.folder / "Sorted" / "Images" / ".." / ".." / ".." / "keys" / "id_rsa")
        log = self.log_with([{"from": str(self.folder / "id_rsa"), "to": sneaky, "size": 11,
                              "mtime_ns": self.secret.stat().st_mtime_ns}])
        self.assertRefused(log, "plain full path")
        log = self.log_with([{"from": str(self.folder / ".." / "x"), "to": str(self.folder / "Sorted" / "Images" / "a.png"),
                              "size": 1, "mtime_ns": 1}])
        self.assertRefused(log, "plain full path")

    def test_relative_paths_are_refused(self):
        log = self.log_with([{"from": "a.png", "to": "Sorted/Images/a.png", "size": 1, "mtime_ns": 1}])
        self.assertRefused(log, "plain full path")

    def test_a_directory_as_target_is_refused(self):
        target = self.folder / "Sorted" / "Images" / "Stuff"
        (target / "keep").mkdir(parents=True)
        log = self.log_with([self.entry(self.folder / "Stuff", target)])
        self.assertRefused(log, "not a plain file")
        self.assertTrue((target / "keep").is_dir())

    def test_a_symlink_as_target_is_refused(self):
        (self.folder / "Sorted" / "Images").mkdir(parents=True)
        link = self.folder / "Sorted" / "Images" / "pointer.png"
        symlink_or_skip(self, link, self.secret)
        log = self.log_with([self.entry(self.folder / "pointer.png", link, size=11,
                                        mtime_ns=self.secret.stat().st_mtime_ns)])
        self.assertRefused(log, "not a plain file")
        self.assertTrue(link.is_symlink())

    def test_a_symlinked_sorted_folder_is_refused(self):
        (self.secret_dir / "Images").mkdir()
        (self.secret_dir / "Images" / "id_rsa").write_bytes(b"PRIVATE KEY")
        self.folder.joinpath("Sorted").symlink_to(self.secret_dir, target_is_directory=True) if hasattr(os, "symlink") else None
        target = self.folder / "Sorted" / "Images" / "id_rsa"
        log = self.log_with([self.entry(self.folder / "id_rsa", target)])
        self.assertRefused(log, "link")
        self.assertTrue((self.secret_dir / "Images" / "id_rsa").exists())

    def test_a_symlinked_category_folder_is_refused(self):
        (self.folder / "Sorted").mkdir()
        symlink_or_skip(self, self.folder / "Sorted" / "Images", self.secret_dir)
        target = self.folder / "Sorted" / "Images" / "id_rsa"
        log = self.log_with([self.entry(self.folder / "id_rsa", target)])
        self.assertRefused(log, "link")
        self.assertTrue(self.secret.exists())

    def test_entries_must_sit_directly_in_the_folder(self):
        target = self.sorted_file()
        deeper = self.folder / "inner" / "a.png"
        log = self.log_with([self.entry(deeper, target)])
        self.assertRefused(log, "outside the sorted folder")

    def test_target_must_be_two_levels_below_the_folder(self):
        shallow = self.make("a.png", b"d", folder=self.folder / "Sorted")
        log = self.log_with([self.entry(self.folder / "a.png", shallow)])
        self.assertRefused(log, "outside the sorted folder")
        deep = self.make("a.png", b"d", folder=self.folder / "Sorted" / "Images" / "More")
        log = self.log_with([self.entry(self.folder / "a.png", deep)])
        self.assertRefused(log, "outside the sorted folder")

    def test_missing_or_bad_folder_in_meta_is_refused(self):
        target = self.sorted_file()
        entry = self.entry(self.folder / "a.png", target)
        for meta in ({}, {"folder": 5}, {"folder": ""}, {"folder": "relative/folder"}, {"folder": None},
                     {"folder": [str(self.folder)]}):
            with self.subTest(meta=meta):
                self.assertRefused(self.log_with([entry], meta=meta), "folder")

    def test_an_unsafe_folder_in_meta_is_refused(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.folder), "USERPROFILE": str(self.folder)}):
            target = self.sorted_file()
            self.assertRefused(self.log_with([self.entry(self.folder / "a.png", target)]), "not safe")

    def test_a_folder_that_became_a_link_is_refused(self):
        real = self.base / "real-desk"
        real.mkdir()
        link = self.base / "link-desk"
        symlink_or_skip(self, link, real)
        target = self.make("a.png", b"d", folder=real / "Sorted" / "Images")
        log = self.log_with([self.entry(link / "a.png", link / "Sorted" / "Images" / "a.png")],
                            meta={"folder": str(link)})
        self.assertRefused(log, "link or has moved")
        self.assertTrue(target.exists())

    def test_wrong_fields_and_types_are_refused(self):
        target = self.sorted_file()
        good = self.entry(self.folder / "a.png", target)
        variants = [
            dict(good, extra="field"),
            {k: v for k, v in good.items() if k != "size"},
            dict(good, size="4"), dict(good, size=True), dict(good, size=1.5), dict(good, mtime_ns=None),
            dict(good, mtime_ns=1.0), dict(good, **{"from": 5}), dict(good, to=["x"]),
            dict(good, to=good["to"] + "\0"),
        ]
        for entry in variants:
            with self.subTest(entry=entry):
                self.assertRefused(self.log_with([entry]))

    def test_one_bad_entry_refuses_the_whole_log_before_anything_moves(self):
        target = self.sorted_file()
        bad = self.entry(self.sharing / "id_rsa", self.secret)
        log = self.log_with([self.entry(self.folder / "a.png", target), bad])
        self.assertRefused(log)
        self.assertTrue(target.exists())
        self.assertFalse((self.folder / "a.png").exists())

    def test_a_mail_log_is_not_a_desktop_log(self):
        self.assertRefused(self.log_with([], kind="mail", meta={"account": "x"}), "not a desktop")

    def test_a_log_that_was_already_undone_is_refused(self):
        self.make("a.png", b"data")
        log = self.new_log()
        apply_moves(self.plan(), log)
        self.assertEqual(undo_run(log).done, 1)
        self.assertTrue(log.undone)
        self.assertTrue(UndoLog.load(log.path).undone)
        for again in (log, UndoLog.load(log.path)):
            with self.assertRaisesRegex(UndoError, "already used"):
                undo_run(again)

    def test_replaying_an_old_log_does_not_move_a_newer_unrelated_file(self):
        # Reproduction: apply, undo, then the user sorts a different a.png; the old log must not touch it.
        self.make("a.png", b"first version")
        log = self.new_log()
        apply_moves(self.plan(), log)
        old = UndoLog.load(log.path)
        undo_run(log)
        self.make("a.png", b"second", folder=self.folder / "Sorted" / "Images")
        self.assertFalse(old.undone)  # a copy made before the undo does not know
        result = undo_run(old)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual((self.folder / "Sorted" / "Images" / "a.png").read_bytes(), b"second")
        self.assertEqual((self.folder / "a.png").read_bytes(), b"first version")

    def test_a_changed_file_is_skipped_and_the_log_stays_usable(self):
        self.make("a.png", b"data")
        self.make("b.pdf", b"other")
        log = self.new_log()
        apply_moves(self.plan(), log)
        changed = self.folder / "Sorted" / "Images" / "a.png"
        changed.write_bytes(b"different size now")
        result = undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertEqual(changed.read_bytes(), b"different size now")
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertFalse(log.undone)

    def test_same_size_but_different_modification_time_is_skipped(self):
        self.make("a.png", b"data")
        log = self.new_log()
        apply_moves(self.plan(), log)
        target = self.folder / "Sorted" / "Images" / "a.png"
        os.utime(str(target), (NOW, NOW))
        result = undo_run(log)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertTrue(target.exists())

    def test_a_valid_log_still_works(self):
        self.make("a.png", b"data")
        log = self.new_log()
        apply_moves(self.plan(), log)
        self.assertEqual(undo_run(UndoLog.load(log.path)).done, 1)


class ExclusiveMoveTests(TempCase):
    """apply_moves must never overwrite a file that shows up between the check and the move."""

    def apply_with(self, patcher=None):
        moves = self.plan()
        log = self.new_log()
        if patcher is None:
            return apply_moves(moves, log), log
        with patcher:
            return apply_moves(moves, log), log

    def appear_before_link(self, target_name, content=b"PRECIOUS"):
        """os.link that first creates the destination, as another program could at that very moment."""
        real_link = os.link

        def link(src, dst, *args, **kwargs):
            if str(dst).endswith(target_name) and not os.path.lexists(dst):
                Path(dst).parent.mkdir(parents=True, exist_ok=True)
                Path(dst).write_bytes(content)
            return real_link(src, dst, *args, **kwargs)

        return mock.patch("cleanup.desktop_cleaner.os.link", side_effect=link)

    def test_reproduction_destination_appearing_in_the_gap_is_not_overwritten(self):
        self.make("a.png", b"mine")
        result, log = self.apply_with(self.appear_before_link(os.path.join("Images", "a.png")))
        dst = self.folder / "Sorted" / "Images" / "a.png"
        self.assertEqual(dst.read_bytes(), b"PRECIOUS")
        self.assertEqual((self.folder / "a.png").read_bytes(), b"mine")
        self.assertEqual((result.done, result.skipped, result.failed), (0, 1, []))
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_the_old_check_then_move_would_have_lost_the_file(self):
        # Documents why shutil.move is not used: it replaces an existing file silently.
        self.make("a.png", b"mine")
        victim = self.folder / "Sorted" / "Images"
        victim.mkdir(parents=True)
        (victim / "a.png").write_bytes(b"PRECIOUS")
        shutil.move(str(self.folder / "a.png"), str(victim / "a.png"))
        self.assertEqual((victim / "a.png").read_bytes(), b"mine")  # overwritten: the bug being avoided

    def test_copy_fallback_moves_the_file_and_keeps_time_and_content(self):
        path = self.make("a.png", b"content", age=7200)
        before = path.stat()
        no_links = mock.patch("cleanup.desktop_cleaner.os.link", side_effect=OSError(errno.EXDEV, "cross-device"))
        result, log = self.apply_with(no_links)
        dst = self.folder / "Sorted" / "Images" / "a.png"
        self.assertEqual((result.done, result.failed), (1, []))
        self.assertFalse(path.exists())
        self.assertEqual(dst.read_bytes(), b"content")
        self.assertEqual(dst.stat().st_mtime_ns, before.st_mtime_ns)
        entry = UndoLog.load(log.path).entries[0]
        self.assertEqual((entry["size"], entry["mtime_ns"]), (dst.stat().st_size, dst.stat().st_mtime_ns))
        self.assertEqual(undo_run(UndoLog.load(log.path)).done, 1)
        self.assertEqual(path.read_bytes(), b"content")

    def test_copy_fallback_also_for_other_drives_that_cannot_link(self):
        for number in (errno.EPERM, errno.ENOTSUP, errno.EMLINK):
            with self.subTest(errno=number):
                holder = tempfile.TemporaryDirectory()
                self.addCleanup(holder.cleanup)
                self.folder = Path(holder.name).resolve() / "desk"
                self.folder.mkdir()
                self.undo_dir = self.folder.parent / "undo"
                self.make("a.png", b"x")
                result, _log = self.apply_with(mock.patch("cleanup.desktop_cleaner.os.link",
                                                          side_effect=OSError(number, "no")))
                self.assertEqual((result.done, result.failed), (1, []))

    def test_copy_fallback_does_not_overwrite_either(self):
        self.make("a.png", b"mine")
        real_link = os.link

        def late_arrival(src, dst, *args, **kwargs):
            if "Sorted" not in str(dst):
                return real_link(src, dst, *args, **kwargs)  # the undo log's own file
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(b"PRECIOUS")
            raise OSError(errno.EXDEV, "cross-device")

        result, _log = self.apply_with(mock.patch("cleanup.desktop_cleaner.os.link", side_effect=late_arrival))
        self.assertEqual((self.folder / "Sorted" / "Images" / "a.png").read_bytes(), b"PRECIOUS")
        self.assertEqual((self.folder / "a.png").read_bytes(), b"mine")
        self.assertEqual((result.done, result.skipped), (0, 1))

    def test_failed_copy_removes_the_partial_file_and_keeps_the_original(self):
        self.make("a.png", b"content")

        def half_then_fail(fin, fout, *args):
            fout.write(b"con")
            raise OSError(errno.ENOSPC, "No space left on device")

        patches = mock.patch("cleanup.desktop_cleaner.os.link", side_effect=OSError(errno.EXDEV, "x"))
        copy = mock.patch("cleanup.desktop_cleaner.shutil.copyfileobj", side_effect=half_then_fail)
        with copy:
            result, log = self.apply_with(patches)
        self.assertEqual(result.done, 0)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual((self.folder / "a.png").read_bytes(), b"content")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.png").exists())
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_interrupted_copy_removes_the_partial_file(self):
        self.make("a.png", b"content")

        def interrupted(fin, fout, *args):
            fout.write(b"con")
            raise KeyboardInterrupt()

        patches = mock.patch("cleanup.desktop_cleaner.os.link", side_effect=OSError(errno.EXDEV, "x"))
        with mock.patch("cleanup.desktop_cleaner.shutil.copyfileobj", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.apply_with(patches)
        self.assertEqual((self.folder / "a.png").read_bytes(), b"content")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.png").exists())

    def test_file_changing_while_it_is_copied_keeps_the_original_and_drops_the_copy(self):
        source = self.make("a.png", b"content")
        real_copy = shutil.copyfileobj

        def copy_then_edit(fin, fout, *args):
            real_copy(fin, fout, *args)
            with open(str(source), "ab") as handle:
                handle.write(b" and more")

        patches = mock.patch("cleanup.desktop_cleaner.os.link", side_effect=OSError(errno.EXDEV, "x"))
        with mock.patch("cleanup.desktop_cleaner.shutil.copyfileobj", side_effect=copy_then_edit):
            result, _log = self.apply_with(patches)
        self.assertEqual(len(result.failed), 1)
        self.assertEqual(source.read_bytes(), b"content and more")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.png").exists())

    def test_a_source_that_cannot_be_removed_is_not_duplicated(self):
        source = self.make("a.png", b"content")
        real_unlink = os.unlink

        def refuse_source(path, *args, **kwargs):
            if str(path) == str(source):
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_unlink(path, *args, **kwargs)

        result, _log = self.apply_with(mock.patch("cleanup.desktop_cleaner.os.unlink", side_effect=refuse_source))
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(source.read_bytes(), b"content")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.png").exists())

    def test_a_source_swapped_for_a_link_is_left_alone(self):
        outside = self.folder.parent / "outside.png"
        outside.write_bytes(b"outside")
        source = self.make("a.png", b"content")
        moves = self.plan()
        source.unlink()
        symlink_or_skip(self, source, outside)
        log = self.new_log()
        result = apply_moves(moves, log)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertTrue(source.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.png").exists())

    def test_a_file_edited_after_the_log_was_written_is_skipped(self):
        source = self.make("a.png", b"content")
        moves = self.plan()
        log = self.new_log()
        real_save = log.save

        def edit_then_save():
            path = real_save()
            if not getattr(edit_then_save, "done", False):
                edit_then_save.done = True
                source.write_bytes(b"content, still being written")
            return path

        with mock.patch.object(log, "save", side_effect=edit_then_save):
            result = apply_moves(moves, log)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertTrue(source.exists())

    def test_files_touched_recently_at_apply_time_are_skipped_when_asked(self):
        old = self.make("old.png", b"o", age=7200)
        fresh = self.make("fresh.png", b"f", age=30)
        # Planned with recent_minutes=0 so both are in the plan, like a file saved after the preview.
        moves = plan_desktop(self.folder, Rules(recent_minutes=0), now=NOW)
        result = apply_moves(moves, self.new_log(), recent_minutes=10, now=NOW)
        self.assertEqual((result.done, result.skipped), (1, 1))
        self.assertTrue(fresh.exists())
        self.assertFalse(old.exists())

    def test_old_modification_time_but_new_inode_change_time_is_skipped_at_apply(self):
        # cp -p / curl -R keep the old mtime on a brand-new file.
        copied = self.make("a.png", b"x", age=86400 * 30)
        moves = plan_desktop(self.folder, Rules(recent_minutes=0), now=NOW)
        result = apply_moves(moves, self.new_log(), recent_minutes=10)  # now = the real time
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertTrue(copied.exists())

    def test_without_recent_minutes_apply_does_not_apply_the_recency_rule(self):
        self.make("a.png", b"x", age=1)
        moves = plan_desktop(self.folder, Rules(recent_minutes=0), now=NOW)
        self.assertEqual(apply_moves(moves, self.new_log()).done, 1)


class SymlinkedTargetFolderTests(TempCase):
    def setUp(self):
        super().setUp()
        self.elsewhere = self.folder.parent / "elsewhere"
        self.elsewhere.mkdir()

    def test_reproduction_symlinked_sorted_folder_is_refused_when_planning(self):
        self.make("a.png", b"x")
        symlink_or_skip(self, self.folder / "Sorted", self.elsewhere)
        with self.assertRaisesRegex(SafetyError, "link or a file"):
            self.plan()
        self.assertEqual(list(self.elsewhere.iterdir()), [])

    def test_symlinked_category_folder_is_refused_when_planning(self):
        self.make("a.png", b"x")
        (self.folder / "Sorted").mkdir()
        symlink_or_skip(self, self.folder / "Sorted" / "Images", self.elsewhere)
        with self.assertRaisesRegex(SafetyError, "link or a file"):
            self.plan()
        self.assertEqual(list(self.elsewhere.iterdir()), [])

    def test_a_dangling_link_named_sorted_is_refused(self):
        self.make("a.png", b"x")
        symlink_or_skip(self, self.folder / "Sorted", self.folder.parent / "does-not-exist")
        with self.assertRaises(SafetyError):
            self.plan()

    def test_a_file_named_sorted_is_refused(self):
        self.make("a.png", b"x")
        (self.folder / "Sorted").write_bytes(b"not a folder")
        with self.assertRaises(SafetyError):
            self.plan()

    def test_sorted_swapped_for_a_link_after_planning_is_caught_when_applying(self):
        self.make("a.png", b"x")
        moves = self.plan()
        symlink_or_skip(self, self.folder / "Sorted", self.elsewhere)
        result = apply_moves(moves, self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(list(self.elsewhere.iterdir()), [])
        self.assertTrue((self.folder / "a.png").exists())

    def test_category_swapped_for_a_link_after_planning_is_caught_when_applying(self):
        self.make("a.png", b"x")
        moves = self.plan()
        (self.folder / "Sorted").mkdir()
        symlink_or_skip(self, self.folder / "Sorted" / "Images", self.elsewhere)
        result = apply_moves(moves, self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(list(self.elsewhere.iterdir()), [])

    def test_real_sorted_folders_still_work(self):
        self.make("a.png", b"x")
        (self.folder / "Sorted" / "Images").mkdir(parents=True)
        self.assertEqual(apply_moves(self.plan(), self.new_log()).done, 1)


class ApplyGuardTests(TempCase):
    def test_new_desktop_log_records_the_resolved_folder(self):
        log = desktop_cleaner.new_desktop_log(self.folder / ".." / "desk", self.undo_dir)
        self.assertEqual(log.kind, "desktop")
        self.assertEqual(log.meta, {"folder": str(self.folder)})

    def test_new_desktop_log_refuses_an_unsafe_folder(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.folder), "USERPROFILE": str(self.folder)}):
            with self.assertRaises(SafetyError):
                desktop_cleaner.new_desktop_log(self.folder, self.undo_dir)

    def test_apply_refuses_a_log_without_a_folder(self):
        self.make("a.png")
        log = UndoLog("desktop", self.undo_dir)
        with self.assertRaises(UndoError):
            apply_moves(self.plan(), log)
        self.assertTrue((self.folder / "a.png").exists())

    def test_apply_refuses_moves_outside_the_logged_folder(self):
        self.make("a.png")
        other = self.folder.parent / "other"
        other.mkdir()
        log = desktop_cleaner.new_desktop_log(other, self.undo_dir)
        with self.assertRaises(SafetyError):
            apply_moves(self.plan(), log)
        self.assertTrue((self.folder / "a.png").exists())
        self.assertFalse((self.folder / "Sorted").exists())

    def test_apply_refuses_a_move_that_leaves_the_sorted_layout(self):
        source = self.make("a.png")
        log = self.new_log()
        for dst in (self.folder / "a2.png", self.folder / "Sorted" / "a.png",
                    self.folder / "Sorted" / ".." / ".." / "x" / "a.png",
                    self.folder / "Sorted" / "Images" / "More" / "a.png"):
            with self.subTest(dst=str(dst)), self.assertRaises(SafetyError):
                apply_moves([Move(source, dst, "Images")], log)
        self.assertTrue(source.exists())


class PlanFlagsTests(TempCase):
    def test_reproduction_old_mtime_but_new_ctime_counts_as_recent(self):
        # `cp -p` and `curl -R` give a brand-new file an old modification time.
        self.make("copied.png", b"x", age=86400 * 365)
        self.assertEqual(plan_desktop(self.folder, Rules()), [])  # real clock: ctime is "now"

    def test_such_a_file_is_planned_once_the_ctime_is_old_enough(self):
        self.make("copied.png", b"x", age=86400 * 365)
        far_future = time_now_plus(3600 * 24)
        self.assertEqual(len(plan_desktop(self.folder, Rules(), now=far_future)), 1)

    def test_recent_minutes_zero_ignores_both_times(self):
        self.make("copied.png", b"x", age=86400)
        self.assertEqual(len(plan_desktop(self.folder, Rules(recent_minutes=0), now=NOW)), 1)

    def test_macos_alias_file_is_never_moved(self):
        # A Finder alias: no extension, starts with the bookmark header. Found on a real Desktop.
        header = b"book\x00\x00\x00\x00mark\x00\x00\x00\x00" + b"\x38\x00\x00\x00" * 6
        self.make("Voice Memos", header)
        self.make("keep.png", b"x")
        self.assertEqual([m.src.name for m in self.plan()], ["keep.png"])

    def test_files_that_only_look_a_little_like_an_alias_are_still_planned(self):
        self.make("book notes", b"book notes about mark twain")   # starts with "book", not the full header
        self.make("book.txt", b"book\x00\x00\x00\x00mark\x00\x00\x00\x00 and more")  # has an extension
        self.assertEqual(sorted(m.src.name for m in self.plan()), ["book notes", "book.txt"])

    def test_finder_icon_file_is_never_moved(self):
        if os.name == "nt":
            self.skipTest("Windows cannot create this name")
        self.make("Icon\r", b"")
        self.make("keep.png", b"x")
        self.assertEqual([m.src.name for m in self.plan()], ["keep.png"])

    def test_macos_hidden_flag_is_respected(self):
        flag = getattr(stat, "UF_HIDDEN", 0x8000)
        path = self.make("flagged.png", b"x")
        self.make("plain.png", b"x")
        real_stat = os.stat_result

        if hasattr(os, "chflags") and sys.platform == "darwin":
            os.chflags(str(path), flag)
            self.addCleanup(lambda: os.chflags(str(path), 0))
            self.assertEqual([m.src.name for m in self.plan()], ["plain.png"])
        else:
            fake = SimpleNamespace(st_flags=flag, st_file_attributes=0)
            self.assertTrue(desktop_cleaner._is_hidden("flagged.png", fake))
            self.assertFalse(desktop_cleaner._is_hidden("plain.png", SimpleNamespace(st_flags=0, st_file_attributes=0)))


def time_now_plus(seconds: float) -> float:
    import time
    return time.time() + seconds


class DefaultDesktopPathTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name).resolve() / "home"
        self.home.mkdir()
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home)}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_xdg_environment_variable_comes_first_everywhere(self):
        with mock.patch.dict(os.environ, {"XDG_DESKTOP_DIR": "/example/desk"}):
            for platform in ("linux", "darwin", "win32"):
                with self.subTest(platform=platform), mock.patch("cleanup.desktop_cleaner.sys.platform", platform):
                    self.assertEqual(default_desktop_path(), Path("/example/desk"))

    def test_linux_reads_user_dirs_file(self):
        config = self.home / ".config"
        config.mkdir()
        (config / "user-dirs.dirs").write_text(
            '# comment\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\nXDG_DESKTOP_DIR="$HOME/Schreibtisch"\n', encoding="utf-8")
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "linux"):
            self.assertEqual(default_desktop_path(), self.home / "Schreibtisch")

    @unittest.skipIf(sys.platform.startswith("win"), "Linux-only lookup: /data/desk is not absolute on Windows")
    def test_linux_honours_xdg_config_home(self):
        elsewhere = self.home / "cfg"
        elsewhere.mkdir()
        (elsewhere / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="/data/desk"\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(elsewhere)}), \
                mock.patch("cleanup.desktop_cleaner.sys.platform", "linux"):
            self.assertEqual(default_desktop_path(), Path("/data/desk"))

    def test_linux_falls_back_without_a_usable_file(self):
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "linux"):
            self.assertEqual(default_desktop_path(), self.home / "Desktop")
            config = self.home / ".config"
            config.mkdir()
            (config / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="relative/path"\n', encoding="utf-8")
            self.assertEqual(default_desktop_path(), self.home / "Desktop")

    def test_macos_uses_home_desktop(self):
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "darwin"):
            self.assertEqual(default_desktop_path(), self.home / "Desktop")

    def test_windows_reads_the_registry_and_expands_variables(self):
        class FakeKey:
            pass

        fake = SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            OpenKey=lambda root, path: FakeKey(),
            QueryValueEx=lambda key, name: ("%USERPROFILE%\\OneDrive\\Desktop", 2) if name == "Desktop" else None,
            CloseKey=lambda key: None,
        )
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "win32"), \
                mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertEqual(str(default_desktop_path()), str(self.home) + "\\OneDrive\\Desktop")

    def test_windows_falls_back_when_the_registry_is_unavailable(self):
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "win32"), \
                mock.patch.dict(sys.modules, {"winreg": None}):
            self.assertEqual(default_desktop_path(), self.home / "Desktop")

        def broken(root, path):
            raise OSError("no such key")

        fake = SimpleNamespace(HKEY_CURRENT_USER=object(), OpenKey=broken)
        with mock.patch("cleanup.desktop_cleaner.sys.platform", "win32"), \
                mock.patch.dict(sys.modules, {"winreg": fake}):
            self.assertEqual(default_desktop_path(), self.home / "Desktop")


if __name__ == "__main__":
    unittest.main()
