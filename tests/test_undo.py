# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cleanup.undo."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from cleanup.undo import UndoError, UndoLog

WHEN = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


class UndoLogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "deep" / "undo"

    def test_unknown_kind_is_refused(self):
        with self.assertRaises(UndoError):
            UndoLog("other", self.dir)

    def test_creates_directory_but_writes_no_file(self):
        log = UndoLog("desktop", self.dir, WHEN)
        self.assertTrue(self.dir.is_dir())
        self.assertEqual(list(self.dir.iterdir()), [])
        self.assertEqual(log.kind, "desktop")
        self.assertEqual(log.entries, [])

    def test_file_name_uses_kind_time_and_random_part(self):
        # <kind>-<YYYYmmdd-HHMMSS>-<4 hex>.json
        self.assertRegex(UndoLog("desktop", self.dir, WHEN).path.name, r"^desktop-20260304-050607-[0-9a-f]{4}\.json$")
        self.assertRegex(UndoLog("mail", self.dir, WHEN).path.name, r"^mail-20260304-050607-[0-9a-f]{4}\.json$")

    def test_default_time_is_now(self):
        log = UndoLog("mail", self.dir)
        self.assertRegex(log.path.name, r"^mail-\d{8}-\d{6}-[0-9a-f]{4}\.json$")

    def test_a_name_that_exists_is_never_chosen(self):
        names = iter(["aaaa", "aaaa", "bbbb"])
        (self.dir).mkdir(parents=True)
        (self.dir / "mail-20260304-050607-aaaa.json").write_text("{}")
        with mock.patch("cleanup.undo.secrets.token_hex", side_effect=lambda n: next(names)):
            self.assertEqual(UndoLog("mail", self.dir, WHEN).path.name, "mail-20260304-050607-bbbb.json")

    def test_two_unsaved_logs_in_the_same_second_do_not_share_a_file(self):
        first = UndoLog("mail", self.dir, WHEN)
        second = UndoLog("mail", self.dir, WHEN)
        self.assertNotEqual(first.path, second.path)

    def test_unusable_directory_is_an_undo_error(self):
        blocker = self.dir.parent
        blocker.mkdir(parents=True)
        (blocker / "undo").write_text("a file, not a folder")
        with self.assertRaises(UndoError):
            UndoLog("mail", self.dir, WHEN)

    def test_add_rejects_non_dict_and_non_json(self):
        log = UndoLog("mail", self.dir, WHEN)
        with self.assertRaises(UndoError):
            log.add(["not", "a dict"])
        with self.assertRaises(UndoError):
            log.add({"path": Path("x")})
        self.assertEqual(log.entries, [])

    def test_add_keeps_its_own_copy(self):
        log = UndoLog("desktop", self.dir, WHEN)
        entry = {"from": "a", "to": "b"}
        log.add(entry)
        entry["to"] = "changed"
        self.assertEqual(log.entries, [{"from": "a", "to": "b"}])

    def test_save_and_load_round_trip(self):
        log = UndoLog("mail", self.dir, WHEN)
        log.add({"action": "trash", "uid": 7, "folder": "INBOX", "message_id": "<a@example.com>",
                 "to_folder": "Trash"})
        log.add({"action": "label", "uid": 8, "folder": "INBOX", "label": "Bot/Receipts",
                 "message_id": "<b@example.com>"})
        saved = log.save()
        self.assertEqual(saved, log.path)
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["kind"], "mail")
        self.assertEqual(data["created"], WHEN.isoformat())
        loaded = UndoLog.load(saved)
        self.assertEqual(loaded.kind, "mail")
        self.assertEqual(loaded.entries, log.entries)
        self.assertEqual(loaded.path, saved)
        self.assertEqual(loaded.created, WHEN)

    def test_save_twice_overwrites_with_latest_entries(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "a", "to": "b"})
        log.save()
        log.entries.clear()
        log.save()
        self.assertEqual(UndoLog.load(log.path).entries, [])
        self.assertEqual([p.name for p in self.dir.iterdir()], [log.path.name])

    def test_unicode_entries_survive(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "/x/caf\u00e9 \u2603.txt", "to": "/y/caf\u00e9 \u2603.txt"})
        log.save()
        self.assertEqual(UndoLog.load(log.path).entries, log.entries)

    def test_saved_log_is_readable_after_load_and_can_grow(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "a", "to": "b"})
        log.save()
        loaded = UndoLog.load(log.path)
        loaded.add({"from": "c", "to": "d"})
        loaded.save()
        self.assertEqual(len(UndoLog.load(log.path).entries), 2)

    def test_failed_replace_keeps_old_file_and_leaves_no_temp_file(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "a", "to": "b"})
        log.save()
        before = log.path.read_bytes()
        log.add({"from": "c", "to": "d"})
        with mock.patch("cleanup.undo.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(UndoError):
                log.save()
        self.assertEqual(log.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.dir.iterdir()], [log.path.name])

    def test_failure_while_writing_keeps_old_file_and_leaves_no_temp_file(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "a", "to": "b"})
        log.save()
        before = log.path.read_bytes()
        with mock.patch("cleanup.undo.json.dump", side_effect=OSError("write failed")):
            with self.assertRaises(UndoError):
                log.save()
        self.assertEqual(log.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.dir.iterdir()], [log.path.name])

    def test_temp_file_is_written_next_to_the_target(self):
        log = UndoLog("desktop", self.dir, WHEN)
        seen = []
        real_replace = os.replace

        def spy(src, dst):
            seen.append((Path(src).parent, Path(dst)))
            real_replace(src, dst)

        with mock.patch("cleanup.undo.os.replace", side_effect=spy):
            log.save()
        self.assertEqual(seen, [(self.dir, log.path)])

    def test_first_save_never_replaces_a_log_that_appeared_meanwhile(self):
        # Two programs picked the same name; the second to save must move to a new name, not overwrite.
        first = UndoLog("desktop", self.dir, WHEN)
        with mock.patch("cleanup.undo.secrets.token_hex", return_value="abcd"):
            second = UndoLog("desktop", self.dir, WHEN)
            first.path = second.path  # same name, as if picked by another process
        first.add({"from": "a", "to": "b"})
        second.add({"from": "c", "to": "d"})
        first.save()
        second.save()
        self.assertNotEqual(first.path, second.path)
        self.assertEqual(UndoLog.load(first.path).entries, [{"from": "a", "to": "b"}])
        self.assertEqual(UndoLog.load(second.path).entries, [{"from": "c", "to": "d"}])

    def test_log_names_do_not_collide_across_processes(self):
        # Reproduces the original bug: every process picked "<kind>-<same second>.json" and the
        # last one to save silently replaced the others.
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "from datetime import datetime, timezone\n"
            "from pathlib import Path\n"
            "from cleanup.undo import UndoLog\n"
            "log = UndoLog('desktop', Path(sys.argv[1]), datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc))\n"
            "log.add({'from': sys.argv[2], 'to': 'x'})\n"
            "log.save()\n" % str(Path(__file__).resolve().parent.parent / "src")
        )
        procs = [subprocess.Popen([sys.executable, "-c", code, str(self.dir), str(n)]) for n in range(8)]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=60), 0)
        saved = sorted(UndoLog.load(p).entries[0]["from"] for p in self.dir.glob("desktop-*.json"))
        self.assertEqual(saved, [str(n) for n in range(8)])

    def test_meta_is_saved_loaded_and_defaults_to_empty(self):
        self.assertEqual(UndoLog("desktop", self.dir, WHEN).meta, {})
        log = UndoLog("mail", self.dir, WHEN, meta={"account": "abc", "uidvalidity": {"INBOX": 7}})
        log.save()
        self.assertEqual(json.loads(log.path.read_text(encoding="utf-8"))["meta"],
                         {"account": "abc", "uidvalidity": {"INBOX": 7}})
        self.assertEqual(UndoLog.load(log.path).meta, {"account": "abc", "uidvalidity": {"INBOX": 7}})

    def test_meta_is_copied_not_shared(self):
        meta = {"folder": "/x"}
        log = UndoLog("desktop", self.dir, WHEN, meta=meta)
        meta["folder"] = "/changed"
        self.assertEqual(log.meta, {"folder": "/x"})

    def test_mark_undone_rewrites_the_file_and_survives_load(self):
        log = UndoLog("desktop", self.dir, WHEN)
        log.add({"from": "a", "to": "b"})
        log.save()
        self.assertFalse(UndoLog.load(log.path).undone)
        log.mark_undone()
        self.assertTrue(json.loads(log.path.read_text(encoding="utf-8"))["undone"])
        loaded = UndoLog.load(log.path)
        self.assertTrue(loaded.undone)
        self.assertEqual(loaded.entries, [{"from": "a", "to": "b"}])
        self.assertEqual([p.name for p in self.dir.iterdir()], [log.path.name])

    def test_saved_log_is_private_to_the_user(self):
        if os.name != "posix":
            self.skipTest("POSIX permissions")
        log = UndoLog("desktop", self.dir, WHEN)
        log.save()
        self.assertEqual(log.path.stat().st_mode & 0o077, 0)
        log.save()
        self.assertEqual(log.path.stat().st_mode & 0o077, 0)


class UndoLoadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, content, name="log.json"):
        path = self.dir / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def good(self, **changes):
        data = {"version": 1, "kind": "desktop", "created": WHEN.isoformat(), "entries": []}
        data.update(changes)
        return data

    def test_missing_file(self):
        with self.assertRaises(UndoError):
            UndoLog.load(self.dir / "absent.json")

    def test_directory_instead_of_file(self):
        with self.assertRaises(UndoError):
            UndoLog.load(self.dir)

    def test_malformed_json(self):
        for text in ("", "{not json", '{"version": 1,', "\x00\x01"):
            with self.subTest(text=text), self.assertRaisesRegex(UndoError, "not valid JSON"):
                UndoLog.load(self.write(text))

    def test_binary_garbage(self):
        path = self.dir / "bin.json"
        path.write_bytes(b"\xff\xfe\x00\x01")
        with self.assertRaises(UndoError):
            UndoLog.load(path)

    def test_not_an_object(self):
        for value in ([], "text", 5, None):
            with self.subTest(value=value), self.assertRaisesRegex(UndoError, "not an undo log"):
                UndoLog.load(self.write(json.dumps(value)))

    def test_unknown_or_missing_version(self):
        for version in (2, 0, "1", 1.5, True, None):
            with self.subTest(version=version), self.assertRaisesRegex(UndoError, "version"):
                UndoLog.load(self.write(self.good(version=version)))
        data = self.good()
        del data["version"]
        with self.assertRaisesRegex(UndoError, "version"):
            UndoLog.load(self.write(data))

    def test_unknown_kind(self):
        for kind in ("other", "", None, 3, ["mail"]):
            with self.subTest(kind=kind), self.assertRaisesRegex(UndoError, "kind"):
                UndoLog.load(self.write(self.good(kind=kind)))

    def test_bad_entries(self):
        for entries in (None, "x", {"a": 1}, [1], [{"from": "a"}, "b"]):
            with self.subTest(entries=entries), self.assertRaisesRegex(UndoError, "entries"):
                UndoLog.load(self.write(self.good(entries=entries)))

    def test_bad_created(self):
        for created in (None, 5, "yesterday"):
            with self.subTest(created=created), self.assertRaisesRegex(UndoError, "creation time"):
                UndoLog.load(self.write(self.good(created=created)))

    def test_bad_meta_or_undone_marker(self):
        for meta in ([], "x", 5):
            with self.subTest(meta=meta), self.assertRaisesRegex(UndoError, "meta"):
                UndoLog.load(self.write(self.good(meta=meta)))
        for undone in ("yes", 1, None):
            with self.subTest(undone=undone), self.assertRaisesRegex(UndoError, "undone"):
                UndoLog.load(self.write(self.good(undone=undone)))

    def test_old_files_without_meta_still_load(self):
        log = UndoLog.load(self.write(self.good()))
        self.assertEqual((log.meta, log.undone), ({}, False))

    def test_valid_empty_log_loads(self):
        log = UndoLog.load(self.write(self.good(kind="mail")))
        self.assertEqual((log.kind, log.entries), ("mail", []))


if __name__ == "__main__":
    unittest.main()
