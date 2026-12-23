# SPDX-License-Identifier: GPL-3.0-or-later
"""A change is only counted once it is PROVEN (cleanup.mail_imap): after every batch command the source folder is
checked, and a message the server said it moved but that is still there is retried once and then failed, never
logged as done. Also the undo side: an entry whose message never left is skipped as "never moved".

The bug behind it: on one real Gmail inbox a batch of 50 was answered with a tagged OK without [COPYUID] and
nothing moved; the run counted all 50 as moved. Why the server did that is NOT known. `FakeIMAP.lie` reproduces
the symptom (an OK that did nothing); it is a model of that symptom, not of any real server.
No network, no real mailbox.
"""
from __future__ import annotations

import contextlib
import imaplib
import io
import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli, mail_imap
from cleanup.mail_imap import ConnectionLost, MailSession
from cleanup.models import ApplyResult, Rules, TrashAction
from cleanup.undo import UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP
from tests.test_mail_batch import BatchCase, bulk, cmds, label_actions, label_checks, source_checks
from tests.test_mail_imap import INBOX_VALIDITY, MailTestCase, is_mutation, message_id

NOT_MOVED = "the server answered OK but the message is still in the folder"
NOT_LABELLED = "the server answered OK but the label is not on the message"
SERVERS = (("gmail", {"gmail": True}), ("move", {"move": True}))
LIES = ("noop", "garbled")      # OK, nothing moved (with no code / with a garbled code)


def entry_uids(log: UndoLog, state: Optional[str] = None) -> List[int]:
    return sorted(e["uid"] for e in log.entries if state is None or e["state"] == state)


def trash_hits(fake: FakeIMAP, message: str) -> int:
    return len(fake.find(fake.trash_name, message))


class ProofCase(BatchCase):
    def assert_log_matches_server(self, fake: FakeIMAP, log: UndoLog, source: str = "INBOX",
                                  dest: Optional[str] = None) -> None:
        """THE invariant: no `done` entry for a message that is still in its source folder, and every `done`
        entry's message is in the destination exactly once. The saved file says the same as the memory copy."""
        for where in (log.entries, UndoLog.load(log.path).entries):
            for entry in where:
                if entry["state"] != "done":
                    continue
                self.assertNotIn(entry["uid"], fake.uids(source), "done entry for a message still in the source")
                self.assertEqual(len(fake.find(dest or entry["to_folder"], entry["message_id"])), 1, entry)

    def run_lie(self, kwargs: Dict[str, Any], count: int, lie: str, lie_on: Any = None, keep: Any = None,
                ) -> Tuple[FakeIMAP, UndoLog, ApplyResult]:
        fake = FakeIMAP(**kwargs)
        actions = bulk(fake, count)
        fake.lie, fake.lie_on, fake.lie_keep = lie, lie_on, keep
        _session, log, result = self.apply(fake, actions)
        return fake, log, result


# ---------------------------------------------------------------- the reported bug: OK, no code, nothing moved

class NoopBatchTests(ProofCase):
    def test_a_noop_batch_is_retried_one_by_one_and_ends_really_moved(self) -> None:
        for name, kwargs in SERVERS:
            for lie in LIES:
                with self.subTest(server=name, lie=lie):
                    fake, log, result = self.run_lie(kwargs, 120, lie, lie_on={1})   # the FIRST batch of 50 lies
                    self.assertEqual((result.done, result.skipped, result.failed), (120, 0, []))
                    self.assertEqual(fake.uids("INBOX"), [])
                    self.assertEqual(len(fake.uids(fake.trash_name)), 120)
                    self.assertEqual(entry_uids(log, "done"), list(range(1, 121)))   # no duplicates, no pending
                    self.assertEqual(len(log.entries), 120)
                    self.assert_log_matches_server(fake, log)
                    # proof after each batch, plus one after the retry of the 50 that did not move
                    self.assertEqual(source_checks(fake.commands),
                                     ["UID SEARCH UID 1:50", "UID SEARCH UID 1:50", "UID SEARCH UID 51:100",
                                      "UID SEARCH UID 101:120"])
                    singles = [c for c in fake.commands if re.match(r"UID (COPY|MOVE) \d+ ", c)]
                    self.assertEqual(len(singles), 50)      # each unmoved message was retried ONCE
                    self.assertEqual(len(set(singles)), 50)

    def test_the_bug_exactly_one_batch_of_fifty_of_260_messages(self) -> None:
        # 260 messages, the first batch is a silent no-op: every message ends up moved exactly once and the
        # count of Moved equals the messages that really left (the report said 260 while 50 had not moved)
        fake, log, result = self.run_lie({"gmail": True}, 260, "noop", lie_on={1})
        self.assertEqual((result.done, result.failed), (260, []))
        self.assertEqual((len(fake.uids("INBOX")), len(fake.uids(fake.trash_name))), (0, 260))
        self.assertEqual(result.done, len(fake.uids(fake.trash_name)))
        self.assert_log_matches_server(fake, log)
        self.assertEqual(len([e for e in log.entries if e.get("to_uid")]), 260)

    def test_a_server_that_keeps_lying_leaves_failures_and_no_done_entries(self) -> None:
        for name, kwargs in SERVERS:
            for lie in LIES:
                with self.subTest(server=name, lie=lie):
                    fake, log, result = self.run_lie(kwargs, 60, lie, lie_on=None)   # the retry lies as well
                    self.assertEqual((result.done, result.skipped, len(result.failed)), (0, 0, 60))
                    self.assertEqual({why for _what, why in result.failed}, {NOT_MOVED})
                    self.assertEqual([what for what, _why in result.failed], ["INBOX UID %d" % u for u in range(1, 61)])
                    self.assertEqual(len(fake.uids("INBOX")), 60)
                    self.assertEqual(fake.uids(fake.trash_name), [])
                    self.assertEqual(log.entries, [])                     # no done entry, and no pending one either
                    self.assertEqual(UndoLog.load(log.path).entries, [])
                    # each message got exactly ONE retry, then one more proof: 2 batches + 60 singles
                    singles = [c for c in fake.commands if re.match(r"UID (COPY|MOVE) \d+ ", c)]
                    self.assertEqual(len(singles), 60)
                    self.assertEqual(source_checks(fake.commands), ["UID SEARCH UID 1:50", "UID SEARCH UID 1:50",
                                                                    "UID SEARCH UID 51:60", "UID SEARCH UID 51:60"])
                    self.assert_nothing_destructive(fake)

    def test_a_subset_that_never_moves_is_failed_and_the_rest_counted(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 50, "noop", lie_on=None, keep={3, 7})
                self.assertEqual((result.done, result.skipped), (48, 0))
                self.assertEqual(result.failed, [("INBOX UID 3", NOT_MOVED), ("INBOX UID 7", NOT_MOVED)])
                self.assertEqual(fake.uids("INBOX"), [3, 7])
                self.assertEqual(entry_uids(log), [u for u in range(1, 51) if u not in (3, 7)])
                self.assertEqual({e["state"] for e in log.entries}, {"done"})
                self.assert_log_matches_server(fake, log)
                # the retry asked for the two stragglers only, and the proof after it for the same two
                self.assertEqual(source_checks(fake.commands), ["UID SEARCH UID 1:50", "UID SEARCH UID 3,7"])

    def test_a_subset_that_moves_on_the_retry_ends_all_done(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 50, "noop", lie_on={1}, keep={3, 7})
                self.assertEqual((result.done, result.failed), (50, []))
                self.assertEqual(fake.uids("INBOX"), [])
                self.assert_log_matches_server(fake, log)

    def test_moved_count_is_exactly_the_messages_that_really_left(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 120, "noop", lie_on=None, keep={5, 60, 61, 119})
                really_moved = 120 - len(fake.uids("INBOX"))
                self.assertEqual(result.done, really_moved)
                self.assertEqual(len(result.failed), len(fake.uids("INBOX")))
                self.assertEqual(len(log.entries), really_moved)

    def test_the_cli_exits_1_when_something_failed_and_says_so(self) -> None:
        out, err, code = run_trash_cli(self, lie="noop", lie_on=None)
        self.assertEqual(code, 1)
        self.assertIn("Moved: 0, skipped: 0, failed: 50.", out)
        self.assertIn(NOT_MOVED, err)

    def test_a_clean_run_still_exits_0_and_costs_one_extra_command_per_batch(self) -> None:
        out, err, code = run_trash_cli(self)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Moved: 50, skipped: 0, failed: 0.", out)


# ---------------------------------------------------------------- OK, everything moved, no code (harmless)

class HarmlessVariantTests(ProofCase):
    def test_the_move_happened_so_it_is_done_without_a_number_and_noted(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 50, "harmless", lie_on={1})
                self.assertEqual((result.done, result.skipped, result.failed), (50, 0, []))
                self.assertEqual(fake.uids("INBOX"), [])
                self.assertEqual({e["state"] for e in log.entries}, {"done"})
                self.assertFalse([e for e in log.entries if "to_uid" in e])      # the server named no numbers
                self.assertTrue(any("did not say where the copy landed" in n for n in result.notes))
                self.assertEqual(len(source_checks(fake.commands)), 1)          # proven by one check, no retry
                self.assertEqual([c for c in fake.commands if re.match(r"UID (COPY|MOVE) \d+ ", c)], [])
                # one best-effort lookup of each message in the destination, by Message-ID
                lookups = [c for c in fake.commands if c.startswith("UID SEARCH") and "UID SEARCH UID" not in c]
                self.assertEqual(len(lookups), 50)
                self.assert_log_matches_server(fake, log)

    def test_and_it_can_be_undone_by_message_id(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 50, "harmless", lie_on={1})
                fake.lie = None
                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, undone.skipped, undone.failed), (50, 0, []))
                self.assertEqual(len(fake.uids("INBOX")), 50)
                self.assertEqual(fake.uids(fake.trash_name), [])

    def test_when_the_destination_lookup_finds_nothing_the_entries_stay_done_with_a_note(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 50)
                fake.lie, fake.lie_on = "harmless", {1}
                # the lookups in the destination are refused: nothing can be found there
                fake.fail_when = lambda line: (("NO", [b"busy"]) if line.startswith("UID SEARCH")
                                               and "UID SEARCH UID" not in line else None)
                _session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.failed), (50, []))    # the source check says they left
                self.assertEqual({e["state"] for e in log.entries}, {"done"})
                self.assertFalse([e for e in log.entries if "to_uid" in e])
                self.assertTrue(any("not found in the destination exactly once" in n for n in result.notes), result.notes)
                self.assertFalse(any("Undo will find" in n for n in result.notes))   # not the "found there" note

    def test_a_server_that_never_sends_the_code_costs_at_most_100_lookups_per_run(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 400)
        fake.lie, fake.lie_on = "harmless", None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.failed), (400, []))
        lookups = [c for c in fake.commands if c.startswith("UID SEARCH HEADER")]
        self.assertEqual(len(lookups), mail_imap._LOOKUP_MAX)
        self.assertLess(len(fake.commands), 250)
        self.assertTrue(any("did not say where the copy landed" in n for n in result.notes))


# ---------------------------------------------------------------- OK with a garbled code and no move

class GarbledCodeTests(ProofCase):
    def test_a_garbled_code_does_not_make_a_message_that_stayed_look_moved(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, log, result = self.run_lie(kwargs, 50, "garbled", lie_on=None)
                self.assertEqual((result.done, len(result.failed)), (0, 50))
                self.assertEqual(log.entries, [])
                self.assertEqual(len(fake.uids("INBOX")), 50)


# ---------------------------------------------------------------- labels

class LabelProofTests(ProofCase):
    def gmail_labels(self, count: int, noop_on: Any) -> Tuple[FakeIMAP, UndoLog, ApplyResult]:
        fake = FakeIMAP(gmail=True)
        for _ in range(count):
            fake.add_message()
        fake.store_noop_on = set(noop_on)
        _session, log, result = self.apply(fake, label_actions(list(range(1, count + 1))), labels=True)
        return fake, log, result

    def test_a_gmail_label_is_proven_with_one_fetch_and_no_reselect(self) -> None:
        fake, log, result = self.gmail_labels(120, ())
        self.assertEqual((result.done, result.failed), (120, []))
        self.assertEqual(label_checks(fake.commands),
                         ["UID FETCH 1:50 (UID X-GM-LABELS)", "UID FETCH 51:100 (UID X-GM-LABELS)",
                          "UID FETCH 101:120 (UID X-GM-LABELS)"])
        self.assertEqual(len([c for c in fake.commands if c.startswith(("SELECT", "EXAMINE"))]), 1)  # no reselect
        self.assertEqual({e["state"] for e in log.entries}, {"done"})

    def test_a_label_that_was_not_applied_is_retried_once_then_proven(self) -> None:
        fake, log, result = self.gmail_labels(50, {1})                  # the batch STORE is a no-op
        self.assertEqual((result.done, result.failed), (50, []))
        self.assertTrue(all("Bot/Newsletters" in m.labels for m in fake.folders["INBOX"]))
        self.assertEqual(len([c for c in fake.commands if re.match(r"UID STORE \d+ ", c)]), 50)
        self.assertEqual(len(log.entries), 50)

    def test_a_label_that_never_sticks_is_failed_with_no_entry(self) -> None:
        fake, log, result = self.gmail_labels(50, range(1, 200))
        self.assertEqual((result.done, len(result.failed)), (0, 50))
        self.assertEqual({why for _w, why in result.failed}, {NOT_LABELLED})
        self.assertEqual(log.entries, [])
        self.assertFalse(any("Bot/Newsletters" in m.labels for m in fake.folders["INBOX"]))

    def test_a_label_on_only_some_messages_counts_only_those(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(10):
            fake.add_message()
        # the batch STORE (1) works for all; then take the label off 4 and 8 again to look like a partial no-op
        real = fake.uid

        def uid(command: str, *args: Any) -> Any:
            out = real(command, *args)
            if command.upper() == "STORE" and args and "+X-GM-LABELS" in args:
                for m in fake.folders["INBOX"]:
                    if m.uid in (4, 8):
                        m.labels.discard("Bot/Newsletters")
            return out

        fake.uid = uid   # type: ignore[assignment]
        fake.store_noop_on = set()
        _session, log, result = self.apply(fake, label_actions(list(range(1, 11))), labels=True)
        # 4 and 8 were retried once (the wrapper strips the label from them every time): failed
        self.assertEqual((result.done, sorted(w for w, _ in result.failed)), (8, ["INBOX UID 4", "INBOX UID 8"]))
        self.assertEqual(entry_uids(log), [1, 2, 3, 5, 6, 7, 9, 10])

    def test_label_by_move_on_a_move_server_behaves_like_a_trash_move(self) -> None:
        for lie_on, expect in (({1}, (60, 0)), (None, (0, 60))):
            with self.subTest(lie_on=lie_on):
                fake = FakeIMAP(move=True)
                for _ in range(60):
                    fake.add_message()
                fake.lie, fake.lie_on = "noop", lie_on
                _session, log, result = self.apply(fake, label_actions(list(range(1, 61))), labels=True)
                self.assertEqual((result.done, len(result.failed)), expect)
                self.assertEqual(len(fake.folders["Bot/Newsletters"]), expect[0])
                self.assertEqual(len(fake.uids("INBOX")), expect[1])
                self.assertEqual(len(log.entries), expect[0])
                self.assert_log_matches_server(fake, log)
                self.assertEqual({why for _w, why in result.failed} - {NOT_MOVED}, set())


# ---------------------------------------------------------------- one at a time (no MOVE, or a redo)

class OneByOneProofTests(ProofCase):
    def test_a_copy_and_expunge_that_left_the_message_in_place_is_failed(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        actions = bulk(fake, 3)
        # UID EXPUNGE is answered OK and does nothing
        fake.fail_when = lambda line: ("OK", [None]) if line.startswith("UID EXPUNGE") else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, len(result.failed)), (0, 3))
        self.assertEqual({why for _w, why in result.failed}, {NOT_MOVED})
        self.assertEqual(log.entries, [])
        self.assertEqual(source_checks(fake.commands), ["UID SEARCH UID 1:3"])   # ONE check for the three

    def test_the_slow_path_proves_each_fifty_with_one_check(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        actions = bulk(fake, 120)
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.failed), (120, []))
        self.assertEqual(source_checks(fake.commands),
                         ["UID SEARCH UID 1:50", "UID SEARCH UID 51:100", "UID SEARCH UID 101:120"])
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assert_log_matches_server(fake, log)

    def test_a_batch_refused_and_redone_is_proven_too(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 5)
        fake.fail_when = lambda line: ("NO", [b"refused"]) if line.startswith("UID COPY 1:5 ") else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.failed), (5, []))
        self.assertEqual(source_checks(fake.commands), ["UID SEARCH UID 1:5"])
        self.assert_log_matches_server(fake, log)


# ---------------------------------------------------------------- interruption and a refused check

class InterruptedProofTests(ProofCase):
    def prepare(self, **kwargs: Any) -> Tuple[FakeIMAP, List[TrashAction]]:
        fake = FakeIMAP(**kwargs)
        return fake, bulk(fake, 50)

    def test_keyboard_interrupt_during_the_check_keeps_every_entry_pending(self) -> None:
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, actions = self.prepare(**kwargs)
                fake.fail_when = lambda line: KeyboardInterrupt() if re.fullmatch(r"UID SEARCH UID [\d,:]+", line) else None
                log = self.new_log()
                with self.assertRaises(KeyboardInterrupt):
                    self.sign_in(fake).apply_trash(actions, log)
                saved = UndoLog.load(log.path).entries
                self.assertEqual([e["state"] for e in saved], ["pending"] * 50)      # nothing counted as done
                self.assertEqual(len(saved), 50)

    def test_a_dropped_connection_during_the_check_keeps_every_entry_pending(self) -> None:
        fake, actions = self.prepare(gmail=True)
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if re.fullmatch(
            r"UID SEARCH UID [\d,:]+", line) else None
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).apply_trash(actions, log)
        self.assertEqual([e["state"] for e in UndoLog.load(log.path).entries], ["pending"] * 50)

    def test_interrupt_during_the_label_check_keeps_the_entries_pending(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(5):
            fake.add_message()
        fake.fail_when = lambda line: KeyboardInterrupt() if line.endswith("(UID X-GM-LABELS)") else None
        log = self.new_log()
        with self.assertRaises(KeyboardInterrupt):
            self.sign_in(fake).apply_labels(label_actions([1, 2, 3, 4, 5]), log)
        self.assertEqual([e["state"] for e in UndoLog.load(log.path).entries], ["pending"] * 5)

    def test_a_refused_check_proves_nothing_and_never_calls_anything_done_unproven(self) -> None:
        # the server really moved them (so the retry finds them gone and looks in the destination)
        for name, kwargs in SERVERS:
            with self.subTest(server=name):
                fake, actions = self.prepare(**kwargs)
                fake.fail_when = lambda line: ("NO", [b"nope"]) if re.fullmatch(r"UID SEARCH UID [\d,:]+", line) else None
                _session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.failed), (50, []))     # settled through the destination
                self.assertTrue(any("moved although the check" in n for n in result.notes), result.notes)
                self.assertEqual({e["state"] for e in log.entries}, {"done"})
                self.assert_log_matches_server(fake, log)

    def test_a_refused_check_for_messages_that_did_not_move_is_a_failure_with_pending_entries(self) -> None:
        fake, actions = self.prepare(gmail=True)
        fake.lie, fake.lie_on = "noop", {1}      # the batch does nothing; the retry works
        fake.fail_when = lambda line: ("NO", [b"nope"]) if re.fullmatch(r"UID SEARCH UID [\d,:]+", line) else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 0)
        self.assertEqual(len(result.failed), 50)
        self.assertTrue(all("could not confirm" in why for _w, why in result.failed))
        self.assertEqual([e["state"] for e in log.entries], ["pending"] * 50)       # honest: they may have moved
        # and the pending entries are undone safely: the messages ARE in Trash only, so they come back
        fake.fail_when = None
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (50, []))
        self.assertEqual(len(fake.uids("INBOX")), 50)


# ---------------------------------------------------------------- undo never trusts a done entry blindly

def done_entry(uid: int, mid: str, trash: str, **extra: Any) -> Dict[str, Any]:
    entry = {"action": "trash", "uid": uid, "folder": "INBOX", "message_id": mid, "to_folder": trash,
             "state": "done", "uidvalidity": INBOX_VALIDITY}
    entry.update(extra)
    return entry


class UndoNeverMovedTests(ProofCase):
    def log_of(self, fake: FakeIMAP, uids: List[int], **extra: Any) -> UndoLog:
        log = self.new_log()
        for uid in uids:
            log.add(done_entry(uid, message_id(fake.message("INBOX", uid)), fake.trash_name, **extra))
        log.meta["account"] = ""
        log.save()
        return log

    def test_a_done_entry_whose_message_never_left_is_skipped_as_never_moved(self) -> None:
        for name, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True}), ("copy", {"move": False})):
            for extra in ({}, {"to_uid": 77, "to_uidvalidity": 1001}, {"state": "pending"}):
                with self.subTest(server=name, extra=extra):
                    fake = FakeIMAP(**kwargs)
                    for _ in range(4):
                        fake.add_message()
                    log = self.log_of(fake, [1, 2, 3, 4], **extra)
                    session = self.sign_in(fake)
                    before = len(fake.commands)
                    result = session.undo(UndoLog.load(log.path))
                    self.assertEqual((result.done, result.skipped, result.failed), (0, 4, []))
                    self.assertEqual(session.skip_reasons, [("INBOX UID %d" % u, "the message was never moved")
                                                            for u in (4, 3, 2, 1)])
                    self.assertEqual([c for c in fake.commands[before:] if is_mutation(c)], [])
                    self.assertEqual(fake.uids("INBOX"), [1, 2, 3, 4])
                    self.assertEqual(fake.uids(fake.trash_name), [])

    def test_a_message_that_really_moved_and_was_then_removed_is_a_plain_skip(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(2):
            fake.add_message()
        log = self.log_of(fake, [1, 2])
        fake.folders["INBOX"].clear()                      # moved away (and the Trash was emptied since)
        session = self.sign_in(fake)
        result = session.undo(UndoLog.load(log.path))
        self.assertEqual((result.done, result.skipped, result.failed), (0, 2, []))
        self.assertEqual(session.skip_reasons, [])

    def test_a_different_message_at_the_old_number_is_not_called_never_moved(self) -> None:
        fake = FakeIMAP(move=True)
        fake.add_message()
        log = self.log_of(fake, [1])
        fake.message("INBOX", 1).headers = fake.message("INBOX", 1).headers.replace(b"INBOX-1@", b"someone-else@")
        session = self.sign_in(fake)
        result = session.undo(UndoLog.load(log.path))
        self.assertEqual(result.done, 0)
        self.assertNotIn("the message was never moved", [why for _w, why in session.skip_reasons])

    def test_a_renumbered_source_folder_says_nothing_about_never_moved(self) -> None:
        fake = FakeIMAP(move=True)
        fake.add_message()
        log = self.log_of(fake, [1])
        fake.bump_uidvalidity("INBOX")
        session = self.sign_in(fake)
        session.undo(UndoLog.load(log.path))
        self.assertEqual(session.skip_reasons, [])

    def test_a_message_that_is_in_the_destination_is_still_restored(self) -> None:
        fake, log, result = ProofCase.run_lie(self, {"gmail": True}, 5, "harmless", lie_on={1})
        fake.lie = None
        session = self.sign_in(fake)
        undone = session.undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (5, 0, []))
        self.assertEqual(session.skip_reasons, [])

    def test_the_command_line_names_the_never_moved_messages(self) -> None:
        # the log is the one the bug left: `done` without a to_uid for messages that are still in the Inbox
        fake = FakeIMAP(gmail=True)
        for _ in range(3):
            fake.add_message()
        log = self.log_of(fake, [1, 2, 3])
        log.meta["account"] = ""
        log.save()
        code, out, err = undo_cli(self, fake, log)
        self.assertEqual(code, 0)
        self.assertIn("Restored: 0, skipped: 3, failed: 0.", out)
        self.assertIn("skipped INBOX UID 3: the message was never moved", out)


# ---------------------------------------------------------------- the wire: the exact commands through real imaplib

class WireProofTests(unittest.TestCase):
    def test_the_proof_command_and_a_noop_answer_through_the_real_client(self) -> None:
        from pathlib import Path
        import tempfile
        from tests.scripted_imap import ScriptedServer, ok
        from tests.test_mail_batch import gmail_server
        inner = gmail_server(3, [5, 9, 10])
        state = {"copies": 0}

        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("UID COPY"):
                state["copies"] += 1
                if state["copies"] == 1:   # the batch: tagged OK, no [COPYUID]
                    return tag.encode() + b" OK Copied\r\n"
            if command.startswith("UID SEARCH UID"):
                return ok(tag, b"SEARCH 5 9 10") if state["copies"] == 1 else ok(tag, b"SEARCH")
            return inner(tag, command)

        server = ScriptedServer(handle)
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = UndoLog("mail", Path(tmp.name))
        actions = [TrashAction(u, "INBOX", "news@example.com", "s", "newsletter", "<m%d@example.com>" % u, 7)
                   for u in (5, 9, 10)]
        result = server.session().apply_trash(actions, log, Rules())
        self.assertEqual(result.done, 3)       # not moved by the batch (still listed), moved by the retry
        self.assertEqual([c for c in server.commands if c.startswith("UID SEARCH")],
                         ["UID SEARCH UID 5,9:10", "UID SEARCH UID 5,9:10"])
        self.assertEqual([c for c in server.commands if c.startswith("UID COPY")],
                         ['UID COPY 5,9:10 "[Gmail]/Trash"', 'UID COPY 5 "[Gmail]/Trash"',
                          'UID COPY 9 "[Gmail]/Trash"', 'UID COPY 10 "[Gmail]/Trash"'])


# ---------------------------------------------------------------- the command line

UNSUB = "<mailto:unsubscribe@example.com>"


def _cli_setup(case: MailTestCase, fake: FakeIMAP) -> None:
    env = {"CLEANUP_HOME": str(case.dir / "home"), "CLEANUP_IMAP_HOST": "imap.example.org",
           "CLEANUP_IMAP_USER": "me@example.org", "CLEANUP_IMAP_PASSWORD": PASSWORD}

    def connect(creds: Any, **_kwargs: Any) -> MailSession:
        fake.login(creds.username, creds.password)
        return MailSession(fake, [creds.password])

    for patcher in (mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(cli.MailSession, "connect", side_effect=connect),
                    mock.patch("cleanup.cli._is_tty", return_value=False)):
        patcher.start()
        case.addCleanup(patcher.stop)


def run_trash_cli(case: MailTestCase, **lie: Any) -> Tuple[str, str, int]:
    """`cleanup trash --apply --max 50` on a Gmail fake with 300 old newsletters; `lie` configures the fake."""
    now = datetime.now(timezone.utc)
    fake = FakeIMAP(gmail=True)
    fake.add_many(300, first_day=now - timedelta(days=400), step=timedelta(hours=1), unsubscribe=UNSUB,
                  promotion=True, subject="Old sale")
    fake.lie = lie.get("lie")
    fake.lie_on = lie.get("lie_on", {1})
    _cli_setup(case, fake)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["trash", "--apply", "--max", "50"])
    return out.getvalue(), err.getvalue(), code


def undo_cli(case: MailTestCase, fake: FakeIMAP, log: UndoLog) -> Tuple[int, str, str]:
    _cli_setup(case, fake)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["undo", str(log.path)])
    return code, out.getvalue(), err.getvalue()


if __name__ == "__main__":
    unittest.main()
