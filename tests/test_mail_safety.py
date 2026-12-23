# SPDX-License-Identifier: GPL-3.0-or-later
"""Safety tests for cleanup.mail_imap: each class pins down one way a change could go wrong.

Most run against FakeIMAP (a model of a server, not any real one). The classes marked "real imaplib"
use tests/scripted_imap.py, where the real imaplib client reads bytes the test chose.
No network, no real mailbox.
"""
from __future__ import annotations

import imaplib
import re
import unittest
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple

from cleanup import mail_imap
from cleanup.mail_imap import MailError, MailSession, _parse_fetch
from cleanup.mail_plan import plan_labels, plan_trash
from cleanup.models import Credentials, LabelAction, Rules, TrashAction
from cleanup.safety import account_fingerprint
from cleanup.undo import UndoError, UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP
from tests.scripted_imap import ScriptedServer, ok
from tests.test_mail_imap import (INBOX_VALIDITY, MailTestCase, creds, is_mutation, label_action, message_id,
                                  trash_action)

NOW = datetime(2025, 1, 1, tzinfo=timezone.utc)
OLD = "Mon, 01 Jan 2024 10:00:00 +0000"
UNSUB = "<mailto:unsubscribe@example.com>"
RULES = Rules(older_than_days=30)

# (name, FakeIMAP arguments): Gmail, a server with MOVE, a server with only COPY + UID EXPUNGE
KINDS = [("gmail", {"gmail": True}), ("move", {}), ("copy", {"move": False})]


def newsletter(fake: FakeIMAP, **kwargs: Any) -> Any:
    kwargs.setdefault("unsubscribe", UNSUB)
    kwargs.setdefault("date", OLD)
    return fake.add_message(**kwargs)


def mutations(fake: FakeIMAP) -> List[str]:
    return [c for c in fake.commands if is_mutation(c)]


class _Planned(MailTestCase):
    """Scan + plan the way the command line and the window do, then let a test change the server."""

    def plan(self, fake: FakeIMAP, rules: Rules = RULES) -> Tuple[MailSession, List[TrashAction]]:
        session = self.sign_in(fake)
        actions, _total = plan_trash(session.scan(rules), rules, NOW)
        return session, actions


# ---------------------------------------------------------------- 1. UIDVALIDITY and the re-check

class UidValidityTests(_Planned):
    def test_scan_records_uidvalidity_and_the_plan_carries_it(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                newsletter(fake)
                session, actions = self.plan(fake)
                self.assertEqual(session.scan(RULES)[0].uidvalidity, fake.uidvalidity["INBOX"])
                self.assertEqual(actions[0].uidvalidity, fake.uidvalidity["INBOX"])
                labels = plan_labels(session.scan(RULES), RULES)
                self.assertEqual(labels[0].uidvalidity, fake.uidvalidity["INBOX"])

    def test_apply_refuses_when_the_folder_was_renumbered_after_the_preview(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                newsletter(fake)
                session, actions = self.plan(fake)
                fake.bump_uidvalidity("INBOX")   # the server renumbered: UID 1 may be another message now
                log = self.new_log()
                with self.assertRaises(MailError) as caught:
                    session.apply_trash(actions, log)
                self.assertIn("Preview again", str(caught.exception))
                self.assertEqual(fake.uids("INBOX"), [1])
                self.assertEqual(mutations(fake), [])
                self.assertFalse(log.path.exists())
                self.assertEqual(log.entries, [])

    def test_labels_are_refused_too(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                newsletter(fake)
                session = self.sign_in(fake)
                actions = plan_labels(session.scan(RULES), RULES)
                fake.bump_uidvalidity("INBOX")
                with self.assertRaises(MailError):
                    session.apply_labels(actions, self.new_log())
                self.assertEqual(mutations(fake), [])

    def test_an_action_that_never_saw_a_uidvalidity_is_refused_when_the_server_reports_one(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake)
        with self.assertRaises(MailError):
            self.sign_in(fake).apply_trash([trash_action(target, uidvalidity=0)], self.new_log())
        self.assertEqual(mutations(fake), [])

    def test_zero_is_accepted_only_when_the_server_reports_nothing(self) -> None:
        fake = FakeIMAP(gmail=True, report_uidvalidity=False)
        target = newsletter(fake)
        result = self.sign_in(fake).apply_trash([trash_action(target, uidvalidity=0)], self.new_log())
        self.assertEqual(result.done, 1)

    def test_log_remembers_the_folder_version(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        self.assertEqual(log.meta["uidvalidity"], {"INBOX": fake.uidvalidity["INBOX"]})
        self.assertEqual(log.entries[0]["uidvalidity"], fake.uidvalidity["INBOX"])


class RecheckBeforeChangeTests(_Planned):
    """A message changed on a phone after the preview must be left alone."""

    def apply_after(self, fake: FakeIMAP, change: Any, rules: Rules = RULES) -> Tuple[Any, UndoLog, Any]:
        session, actions = self.plan(fake, rules)
        self.assertEqual(len(actions), 1)
        change()
        log = self.new_log()
        return session.apply_trash(actions, log, rules), log, session

    def test_starred_after_the_preview_is_not_trashed(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                target = newsletter(fake)
                result, log, session = self.apply_after(fake, lambda: target.flags.add("\\Flagged"))
                self.assertEqual((result.done, result.skipped, result.failed), (0, 1, []))
                self.assertIn("protected", session.skip_reasons[0][1])
                self.assertEqual(fake.uids("INBOX"), [1])
                self.assertEqual(log.entries, [])
                self.assertEqual(mutations(fake), [])

    def test_important_label_added_after_the_preview(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake)
        result, _log, _session = self.apply_after(fake, lambda: target.labels.add("\\Important"))
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_a_user_label_added_after_the_preview_protects_on_gmail(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake)
        result, _log, _session = self.apply_after(fake, lambda: target.labels.add("Taxes 2024"))
        self.assertEqual((result.done, result.skipped), (0, 1))

    def test_our_own_label_does_not_protect(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake, labels=["Bot/Newsletters", "\\Inbox"])
        result, _log, _session = self.apply_after(fake, lambda: None)
        self.assertEqual(result.done, 1)
        self.assertEqual(fake.uids("INBOX"), [])
        del target

    def test_protected_label_from_the_rules_is_checked_again(self) -> None:
        rules = Rules(older_than_days=30, protected_labels=["Keep"])
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake)
        result, _log, _session = self.apply_after(fake, lambda: target.labels.add("keep"), rules)
        self.assertEqual((result.done, result.skipped), (0, 1))

    def test_draft_and_deleted_flags_are_left_alone(self) -> None:
        for flag in ("\\Draft", "\\Deleted"):
            with self.subTest(flag):
                fake = FakeIMAP(move=False)
                target = newsletter(fake)
                result, _log, _session = self.apply_after(fake, lambda: target.flags.add(flag))
                self.assertEqual((result.done, result.skipped), (0, 1))
                self.assertEqual(fake.uids("INBOX"), [1])

    def test_a_different_message_at_the_same_number_is_skipped(self) -> None:
        fake = FakeIMAP(move=False)
        target = newsletter(fake, message_id="<scanned@example.com>")

        def replace() -> None:
            target.headers = target.headers.replace(b"<scanned@example.com>", b"<someone-else@example.com>")

        result, _log, session = self.apply_after(fake, replace)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertIn("different message", session.skip_reasons[0][1])
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_message_gone_since_the_preview_is_skipped(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        result, _log, session = self.apply_after(fake, lambda: fake.folders["INBOX"].clear())
        self.assertEqual((result.done, result.skipped, result.failed), (0, 1, []))
        self.assertIn("no longer", session.skip_reasons[0][1])

    def test_flags_that_cannot_be_read_now_count_as_protected(self) -> None:
        fake = FakeIMAP(move=False)
        newsletter(fake)

        def break_flags() -> None:
            fake.omit_flags = True

        result, _log, _session = self.apply_after(fake, break_flags)
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_label_by_move_skips_mail_starred_after_the_preview(self) -> None:
        fake = FakeIMAP()
        target = newsletter(fake)
        session = self.sign_in(fake)
        actions = plan_labels(session.scan(RULES), RULES, move_mode=True)
        target.flags.add("\\Flagged")
        result = session.apply_labels(actions, self.new_log())
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual(fake.uids("INBOX"), [1])
        self.assertEqual(session.created_folders, [])

    def test_gmail_label_is_only_a_label_and_goes_on_starred_mail(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake)
        session = self.sign_in(fake)
        actions = plan_labels(session.scan(RULES), RULES)
        target.flags.add("\\Flagged")
        result = session.apply_labels(actions, self.new_log())
        self.assertEqual(result.done, 1)
        self.assertEqual(fake.uids("INBOX"), [1])  # labelled, not moved

    def test_recheck_reads_headers_and_flags_only(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        session.apply_trash(actions, self.new_log())
        self.assertEqual(fake.body_fetches, [])
        recheck = [c for c in fake.commands if c.startswith("UID FETCH 1 (UID FLAGS X-GM-LABELS BODY")]
        self.assertEqual(recheck, ["UID FETCH 1 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])"])
        # the only other fetch is the Message-ID check of where the copy landed: header field only, PEEK
        others = [c for c in fake.commands if c.startswith("UID FETCH") and c not in recheck
                  and "INTERNALDATE" not in c]   # (the scan's own fetch)
        self.assertEqual(others, ["UID FETCH 1 (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"])


# ---------------------------------------------------------------- 2. write-ahead undo log

class WriteAheadTests(MailTestCase):
    def test_the_log_on_disk_has_the_entries_before_each_batch_moves(self) -> None:
        # Kill the process at the first move of a batch: every entry of that batch must already be on disk
        # as pending, and everything of the earlier batches as done. 60 messages = a batch of 50 and one of 10.
        fake = FakeIMAP()
        for _ in range(60):
            newsletter(fake)
        log = self.new_log()
        snapshots: List[List[Tuple[int, str]]] = []

        def hook(line: str) -> Any:
            if line.startswith("UID MOVE"):
                snapshots.append([(e["uid"], e["state"]) for e in UndoLog.load(log.path).entries])
            return None

        fake.fail_when = hook
        session = self.sign_in(fake)
        actions, _ = plan_trash(session.scan(RULES), RULES, NOW)
        session.apply_trash(actions, log)
        self.assertEqual(len(snapshots), 2)
        first, second = snapshots
        self.assertEqual(first, [(uid, "pending") for uid in range(1, 51)])
        self.assertEqual(second, [(uid, "done") for uid in range(1, 51)] + [(uid, "pending") for uid in range(51, 61)])
        final = UndoLog.load(log.path).entries
        self.assertEqual(len(final), 60)
        self.assertTrue(all(e["state"] == "done" for e in final))

    def test_an_interrupted_run_leaves_the_current_batch_pending(self) -> None:
        # 60 messages: Ctrl-C arrives while the second batch (51..60) is being moved.
        fake = FakeIMAP()
        for _ in range(60):
            newsletter(fake)
        log = self.new_log()

        def hook(line: str) -> Any:
            if line.startswith("UID MOVE 51:60 "):
                raise KeyboardInterrupt()
            return None

        fake.fail_when = hook
        session = self.sign_in(fake)
        actions, _ = plan_trash(session.scan(RULES), RULES, NOW)
        with self.assertRaises(KeyboardInterrupt):
            session.apply_trash(actions, log)
        saved = [(e["uid"], e["state"]) for e in UndoLog.load(log.path).entries]
        self.assertEqual(saved, [(u, "done") for u in range(1, 51)] + [(u, "pending") for u in range(51, 61)])

    def test_an_interrupted_single_batch_leaves_all_of_it_pending(self) -> None:
        fake = FakeIMAP()
        for _ in range(5):
            newsletter(fake)
        log = self.new_log()
        fake.fail_when = lambda line: (_ for _ in ()).throw(KeyboardInterrupt()) if line.startswith("UID MOVE") else None
        session = self.sign_in(fake)
        actions, _ = plan_trash(session.scan(RULES), RULES, NOW)
        with self.assertRaises(KeyboardInterrupt):
            session.apply_trash(actions, log)
        saved = [(e["uid"], e["state"]) for e in UndoLog.load(log.path).entries]
        self.assertEqual(saved, [(u, "pending") for u in range(1, 6)])

    def test_a_refused_change_leaves_no_entry(self) -> None:
        fake = FakeIMAP()
        target = newsletter(fake)
        fake.fail_when = lambda line: ("NO", [b"[OVERQUOTA] full"]) if line.startswith("UID MOVE") else None
        log = self.new_log()
        result = self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_a_disk_error_before_the_change_stops_that_change(self) -> None:
        fake = FakeIMAP()
        target = newsletter(fake)
        log = self.new_log()

        def broken_save() -> None:
            raise UndoError("disk full")

        log.save = broken_save  # type: ignore[assignment]
        with self.assertRaises(UndoError):
            self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual(fake.uids("INBOX"), [1])
        self.assertEqual(mutations(fake), [])


class UndoOfInterruptedChangesTests(MailTestCase):
    """A pending entry means "may or may not have happened": look before moving anything."""

    def pending_log(self, message_id_: str = "<p@example.com>") -> UndoLog:
        log = self.new_log()
        log.add({"action": "trash", "uid": 1, "folder": "INBOX", "message_id": message_id_,
                 "to_folder": "Trash", "state": "pending", "uidvalidity": INBOX_VALIDITY})
        return log

    def test_it_did_move_so_it_is_restored(self) -> None:
        fake = FakeIMAP()
        fake.add_message("Trash", message_id="<p@example.com>")
        result = self.sign_in(fake).undo(self.pending_log())
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertEqual(len(fake.find("INBOX", "<p@example.com>")), 1)
        self.assertEqual(fake.folders["Trash"], [])

    def test_it_did_not_move_so_nothing_is_done(self) -> None:
        fake = FakeIMAP()
        fake.add_message("INBOX", message_id="<p@example.com>")
        result = self.sign_in(fake).undo(self.pending_log())
        self.assertEqual((result.done, result.skipped, result.failed), (0, 1, []))
        self.assertEqual(mutations(fake), [])

    def test_in_both_places_is_reported_and_left_alone(self) -> None:
        fake = FakeIMAP()
        fake.add_message("INBOX", message_id="<p@example.com>")
        fake.add_message("Trash", message_id="<p@example.com>")
        result = self.sign_in(fake).undo(self.pending_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertIn("ambiguous", result.failed[0][1])
        self.assertEqual(mutations(fake), [])

    def test_two_copies_in_trash_are_ambiguous(self) -> None:
        fake = FakeIMAP()
        fake.add_message("Trash", message_id="<p@example.com>")
        fake.add_message("Trash", message_id="<p@example.com>")
        result = self.sign_in(fake).undo(self.pending_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(len(fake.folders["Trash"]), 2)

    def test_without_a_message_id_it_cannot_be_checked(self) -> None:
        fake = FakeIMAP()
        fake.add_message("Trash")
        result = self.sign_in(fake).undo(self.pending_log(""))
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(mutations(fake), [])


# ---------------------------------------------------------------- 3. undo by number, not by newest match

class UndoByNumberTests(_Planned):
    def test_the_entry_records_where_the_message_landed(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                newsletter(fake)
                session, actions = self.plan(fake)
                log = self.new_log()
                session.apply_trash(actions, log)
                entry = log.entries[0]
                self.assertEqual(entry["to_uidvalidity"], fake.uidvalidity[fake.trash_name])
                self.assertEqual(entry["to_uid"], fake.uids(fake.trash_name)[0])

    def test_undo_restores_our_message_not_the_newest_one_with_the_same_id(self) -> None:
        # With two matches the highest number must not be taken silently.
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                newsletter(fake, message_id="<dup@example.com>", subject="ours")
                session, actions = self.plan(fake)
                log = self.new_log()
                session.apply_trash(actions, log)
                other = fake.add_message(fake.trash_name, message_id="<dup@example.com>", subject="theirs")
                result = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((result.done, result.failed), (1, []))
                self.assertEqual([m.uid for m in fake.folders[fake.trash_name]], [other.uid])
                self.assertEqual(len(fake.find("INBOX", "<dup@example.com>")), 1)

    def test_without_a_recorded_number_two_matches_are_ambiguous(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                fake.report_copyuid = False   # a server without UIDPLUS answers
                newsletter(fake, message_id="<dup@example.com>")
                session, actions = self.plan(fake)
                log = self.new_log()
                session.apply_trash(actions, log)
                self.assertNotIn("to_uid", log.entries[0])
                fake.add_message(fake.trash_name, message_id="<dup@example.com>")
                before = len(fake.commands)
                result = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((result.done, len(result.failed)), (0, 1))
                self.assertIn("ambiguous", result.failed[0][1])
                self.assertEqual(len(fake.folders[fake.trash_name]), 2)
                self.assertEqual([c for c in fake.commands[before:] if is_mutation(c)], [])

    def test_without_a_recorded_number_one_match_is_enough(self) -> None:
        for name, kwargs in KINDS:
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                fake.report_copyuid = False
                newsletter(fake, message_id="<one@example.com>")
                session, actions = self.plan(fake)
                log = self.new_log()
                session.apply_trash(actions, log)
                result = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((result.done, result.failed), (1, []))
                self.assertEqual(len(fake.find("INBOX", "<one@example.com>")), 1)

    def test_when_the_trash_was_renumbered_the_message_id_search_must_be_unique(self) -> None:
        fake = FakeIMAP()
        newsletter(fake, message_id="<dup@example.com>")
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        fake.bump_uidvalidity("Trash")
        fake.add_message("Trash", message_id="<dup@example.com>")
        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertIn("ambiguous", result.failed[0][1])

    def test_when_the_trash_was_renumbered_a_single_match_is_restored(self) -> None:
        fake = FakeIMAP()
        newsletter(fake, message_id="<solo@example.com>")
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        fake.bump_uidvalidity("Trash")
        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((result.done, result.failed), (1, []))

    def test_the_number_now_holds_a_different_message_so_it_is_left_alone(self) -> None:
        fake = FakeIMAP()
        newsletter(fake, message_id="<mine@example.com>")
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        trash_uid = log.entries[0]["to_uid"]
        fake.message("Trash", trash_uid).headers = fake.message("Trash", trash_uid).headers.replace(
            b"<mine@example.com>", b"<stranger@example.com>")
        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertEqual(len(fake.folders["Trash"]), 1)

    def test_label_undo_checks_the_message_id_too(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = newsletter(fake, message_id="<lab@example.com>")
        session = self.sign_in(fake)
        log = self.new_log()
        session.apply_labels(plan_labels(session.scan(RULES), RULES), log)
        target.headers = target.headers.replace(b"<lab@example.com>", b"<other@example.com>")
        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertIn("Bot/Newsletters", fake.message("INBOX", 1).labels)


class CopyUidParsingTests(unittest.TestCase):
    """Real imaplib: where does it put [COPYUID ...] and does the session read it?"""

    def handler(self, tagged_code: bool) -> Any:
        header = b"Message-ID: <c1@example.com>\r\nFrom: news@example.com\r\n\r\n"

        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("CAPABILITY"):
                return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS")
            if command.startswith("LIST"):
                return ok(tag, b'LIST (\\HasNoChildren \\Trash) "/" "Trash"')
            if command.startswith("SELECT"):
                return ok(tag, b"1 EXISTS", b"OK [UIDVALIDITY 5] ok", code="[READ-WRITE]")
            if command.startswith("EXAMINE"):  # the read-only look at Trash that checks where the copy landed
                return ok(tag, b"1 EXISTS", b"OK [UIDVALIDITY 77] ok", code="[READ-ONLY]")
            if command.startswith("UID FETCH 3 "):  # the re-check of the source message
                body = (b"* 1 FETCH (UID 3 FLAGS (\\Seen) BODY[HEADER.FIELDS (MESSAGE-ID FROM)] {%d}\r\n"
                        % len(header) + header + b")\r\n")
                return body + tag.encode() + b" OK done\r\n"
            if command.startswith("UID FETCH 9 "):  # the Message-ID at the number the server said the copy has
                body = (b"* 1 FETCH (UID 9 BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}\r\n" % len(header)
                        + header + b")\r\n")
                return body + tag.encode() + b" OK done\r\n"
            if command.startswith("UID MOVE"):
                if tagged_code:
                    return b"* 1 EXPUNGE\r\n" + tag.encode() + b" OK [COPYUID 77 3 9] Moved\r\n"
                return b"* OK [COPYUID 77 3 9] Moved\r\n* 1 EXPUNGE\r\n" + tag.encode() + b" OK Moved\r\n"
            return None

        return handle

    def run_apply(self, tagged_code: bool) -> Tuple[UndoLog, List[str]]:
        import tempfile
        from pathlib import Path
        server = ScriptedServer(self.handler(tagged_code))
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = UndoLog("mail", Path(tmp.name))
        action = TrashAction(3, "INBOX", "news@example.com", "s", "newsletter", "<c1@example.com>", 5)
        result = server.session().apply_trash([action], log, Rules())
        self.assertEqual((result.done, result.failed), (1, []))
        return log, server.commands

    def test_untagged_copyuid_from_move(self) -> None:
        log, _commands = self.run_apply(tagged_code=False)
        self.assertEqual((log.entries[0]["to_uidvalidity"], log.entries[0]["to_uid"]), (77, 9))

    def test_tagged_copyuid_from_move(self) -> None:
        log, _commands = self.run_apply(tagged_code=True)
        self.assertEqual((log.entries[0]["to_uidvalidity"], log.entries[0]["to_uid"]), (77, 9))


# ---------------------------------------------------------------- 4. FETCH parsing with literals

HDR = (b"From: Promo <promo@example.com>\r\nSubject: Sale\r\nDate: Mon, 01 Jan 2024 00:00:00 +0000\r\n"
       b"List-Unsubscribe: <mailto:u@example.com>\r\nMessage-ID: <a1@example.com>\r\n\r\n")


class FetchParsingTests(unittest.TestCase):
    def test_a_label_sent_as_a_literal_stays_with_its_message(self) -> None:
        label = "Wörld".encode("utf-8")
        data = [
            (b'1 (UID 5 FLAGS (\\Seen) RFC822.SIZE 99 BODY[HEADER.FIELDS (FROM)] {%d}' % len(HDR), HDR),
            (b' X-GM-LABELS ("Keep" {%d}' % len(label), label),
            b' \\Important))',
        ]
        parsed = _parse_fetch(data)
        self.assertEqual(len(parsed), 1)
        fields, header = parsed[0]
        self.assertEqual(header, HDR)
        self.assertEqual([str(x) for x in fields["X-GM-LABELS"]], ['"Keep"', "Wörld", "\\Important"])
        self.assertEqual(fields["UID"], "5")

    def test_two_messages_with_literals_stay_two(self) -> None:
        data = [
            (b'1 (UID 5 FLAGS () BODY[HEADER.FIELDS (FROM)] {%d}' % len(HDR), HDR), b")",
            (b'2 (UID 6 FLAGS () BODY[HEADER.FIELDS (FROM)] {%d}' % len(HDR), HDR), b")",
        ]
        self.assertEqual([f["UID"] for f, _h in _parse_fetch(data)], ["5", "6"])

    def test_a_literal_that_looks_like_a_response_start_is_still_a_literal(self) -> None:
        tricky = b"1 (UID 99 FLAGS ())"
        data = [(b'1 (UID 5 FLAGS () X-GM-LABELS ({%d}' % len(tricky), tricky), b"))"]
        parsed = _parse_fetch(data)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][0]["UID"], "5")

    def test_none_and_junk_items_are_ignored(self) -> None:
        self.assertEqual(_parse_fetch([None, b"", b")"]), [])
        self.assertEqual(_parse_fetch(None), [])


class RealImaplibScanTests(unittest.TestCase):
    """Important arrives after a label sent as an IMAP literal: the message must still count as protected."""

    def handler(self, flags: Optional[str], labels: Optional[bytes]) -> Any:
        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith("CAPABILITY"):
                return ok(tag, b"CAPABILITY IMAP4rev1 X-GM-EXT-1")
            if command.startswith(("SELECT", "EXAMINE")):
                return b"* 1 EXISTS\r\n* OK [UIDVALIDITY 7] x\r\n" + tag.encode() + b" OK [READ-ONLY] done\r\n"
            if command.startswith("UID SEARCH"):
                return ok(tag, b"SEARCH 5")
            if command.startswith("UID FETCH"):
                head = b"* 1 FETCH (UID 5"
                if flags is not None:
                    head += b" FLAGS (%s)" % flags.encode()
                head += b' INTERNALDATE "01-Jan-2024 00:00:00 +0000" RFC822.SIZE 99'
                head += b" BODY[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)] {%d}\r\n" % len(HDR)
                tail = HDR + (labels if labels is not None else b"") + b")\r\n"
                return head + tail + tag.encode() + b" OK done\r\n"
            return None
        return handle

    def scan(self, flags: Optional[str], labels: Optional[bytes]) -> Any:
        server = ScriptedServer(self.handler(flags, labels))
        self.addCleanup(server.shutdown)
        return server.session().scan(Rules())

    def test_important_after_a_literal_label_is_seen(self) -> None:
        literal = "Wörld".encode("utf-8")
        found = self.scan("\\Seen", b' X-GM-LABELS ("Keep" {%d}\r\n' % len(literal) + literal + b" \\Important)")
        self.assertEqual(found[0].labels, {"Keep", "Wörld", "\\Important"})
        self.assertEqual(found[0].uidvalidity, 7)
        self.assertEqual(plan_trash(found, Rules(), NOW)[0], [])

    def test_missing_flags_fail_closed(self) -> None:
        found = self.scan(None, b" X-GM-LABELS (\\Inbox)")
        self.assertTrue(found[0].protected_unknown)
        self.assertEqual(plan_trash(found, Rules(), NOW), ([], 0))

    def test_missing_gmail_labels_fail_closed(self) -> None:
        found = self.scan("\\Seen", None)
        self.assertTrue(found[0].protected_unknown)
        self.assertEqual(plan_trash(found, Rules(), NOW), ([], 0))

    def test_complete_answer_is_not_unknown(self) -> None:
        found = self.scan("\\Seen", b" X-GM-LABELS (\\Inbox)")
        self.assertFalse(found[0].protected_unknown)
        self.assertEqual(plan_trash(found, Rules(), NOW)[1], 1)

    def test_real_imaplib_without_uidvalidity_is_refused(self) -> None:
        def handle(tag: str, command: str) -> Optional[bytes]:
            if command.startswith(("SELECT", "EXAMINE")):
                return ok(tag, b"1 EXISTS")
            return None

        server = ScriptedServer(handle)
        self.addCleanup(server.shutdown)
        with self.assertRaises(MailError) as caught:
            server.session().scan(Rules())
        self.assertIn("UIDVALIDITY", str(caught.exception))


class FakeFetchTests(MailTestCase):
    def test_labels_as_literals_through_the_fake(self) -> None:
        fake = FakeIMAP(gmail=True, label_literals=True)
        fake.add_message(labels=["Keep", "\\Important"], unsubscribe=UNSUB, date=OLD)
        found = self.sign_in(fake).scan(Rules())
        self.assertEqual(found[0].labels, {"Keep", "\\Important"})
        self.assertEqual(plan_trash(found, RULES, NOW)[0], [])

    def test_fake_without_flags_or_labels_fails_closed(self) -> None:
        for attribute in ("omit_flags", "omit_labels"):
            with self.subTest(attribute):
                fake = FakeIMAP(gmail=True)
                fake.add_message(unsubscribe=UNSUB, date=OLD)
                setattr(fake, attribute, True)
                found = self.sign_in(fake).scan(Rules())
                self.assertTrue(found[0].protected_unknown)
                self.assertEqual(plan_trash(found, RULES, NOW), ([], 0))

    def test_internaldate_is_read(self) -> None:
        fake = FakeIMAP()
        fake.add_message(internal_date="05-Mar-2024 10:30:00 +0100")
        found = self.sign_in(fake).scan(Rules())
        self.assertEqual(found[0].internal_date, datetime(2024, 3, 5, 9, 30, tzinfo=timezone.utc))


# ---------------------------------------------------------------- 6. folders created for labels

class LabelFolderTests(MailTestCase):
    def test_created_folders_are_listed_and_subscribed(self) -> None:
        fake = FakeIMAP()
        newsletter(fake)
        session = self.sign_in(fake)
        result = session.apply_labels(plan_labels(session.scan(RULES), RULES, move_mode=True), self.new_log())
        self.assertEqual(result.done, 1)
        self.assertEqual(session.created_folders, ["Bot/Newsletters"])
        self.assertEqual(fake.subscribed, ["Bot/Newsletters"])
        self.assertLess(fake.commands.index('CREATE "Bot/Newsletters"'),
                        fake.commands.index('SUBSCRIBE "Bot/Newsletters"'))

    def test_an_existing_folder_is_not_listed_or_subscribed_again(self) -> None:
        fake = FakeIMAP()
        fake.add_folder("Bot/Newsletters")
        newsletter(fake)
        session = self.sign_in(fake)
        session.apply_labels(plan_labels(session.scan(RULES), RULES, move_mode=True), self.new_log())
        self.assertEqual(session.created_folders, [])
        self.assertEqual(fake.subscribed, [])

    def test_a_failing_subscribe_is_ignored(self) -> None:
        fake = FakeIMAP()
        newsletter(fake)
        fake.fail_when = lambda line: ("NO", [b"not supported"]) if line.startswith("SUBSCRIBE") else None
        session = self.sign_in(fake)
        result = session.apply_labels(plan_labels(session.scan(RULES), RULES, move_mode=True), self.new_log())
        self.assertEqual(result.done, 1)
        self.assertEqual(session.created_folders, ["Bot/Newsletters"])

    def test_a_message_without_a_message_id_is_not_moved_for_a_label(self) -> None:
        fake = FakeIMAP()
        fake.add_message(message_id="", unsubscribe=UNSUB, date=OLD)
        session = self.sign_in(fake)
        result = session.apply_labels(plan_labels(session.scan(RULES), RULES, move_mode=True), self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertIn("Message-ID", result.failed[0][1])
        self.assertEqual(fake.uids("INBOX"), [1])
        self.assertEqual([c for c in fake.commands if c.startswith(("CREATE", "UID MOVE"))], [])

    def test_gmail_labels_do_not_need_a_message_id(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message(message_id="", unsubscribe=UNSUB, date=OLD)
        session = self.sign_in(fake)
        result = session.apply_labels(plan_labels(session.scan(RULES), RULES), self.new_log())
        self.assertEqual(result.done, 1)


# ---------------------------------------------------------------- 8. the Gmail \Trash label

class GmailTrashLabelTests(_Planned):
    def test_trash_undo_sends_the_system_label_as_a_bare_atom(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual(result.done, 1)
        stores = [c for c in fake.commands if "-X-GM-LABELS" in c]
        self.assertEqual(len(stores), 1)
        self.assertTrue(stores[0].endswith("-X-GM-LABELS (\\Trash)"), stores[0])
        self.assertEqual(fake.folders["[Gmail]/Trash"], [])   # the model removes the message only for the bare form

    def test_the_fake_tells_the_quoted_form_apart(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message("[Gmail]/Trash", labels=["\\Trash"])
        fake.login("u", PASSWORD)
        fake.select('"[Gmail]/Trash"')
        fake.uid("STORE", "1", "-X-GM-LABELS", '("\\\\Trash")')
        self.assertEqual(len(fake.folders["[Gmail]/Trash"]), 1)
        fake.uid("STORE", "1", "-X-GM-LABELS", "(\\Trash)")
        self.assertEqual(len(fake.folders["[Gmail]/Trash"]), 0)

    def test_label_atom_helper(self) -> None:
        self.assertEqual(mail_imap._label_atom("\\Trash"), "\\Trash")
        self.assertEqual(mail_imap._label_atom("Bot/X"), '"Bot/X"')
        with self.assertRaises(MailError):   # never a bare atom with a line break in it
            mail_imap._label_atom("\\Trash\r\nA1 DELETE x")


# ---------------------------------------------------------------- 9. sign-in text

class SignInTextTests(MailTestCase):
    def refused(self, user: str, password: str) -> MailError:
        called = []
        with self.assertRaises(MailError) as caught:
            MailSession.connect(Credentials("imap.example.com", user, password),
                                factory=lambda h, p, timeout: called.append(1))
        self.assertEqual(called, [])   # nothing was even opened
        return caught.exception

    def test_control_characters_are_refused(self) -> None:
        for user, password in (("a@example.com\r\nA1 DELETE x", "pw"), ("a@example.com", "pw\r\nA1 NOOP"),
                               ("a@example.com", "pw\x00"), ("a\t@example.com", "pw")):
            with self.subTest(repr((user, password))):
                error = self.refused(user, password)
                self.assertNotIn("pw", str(error).replace("password", ""))
                self.assertNotIn("DELETE", str(error))

    def test_non_ascii_password_is_a_clear_error_without_any_fragment(self) -> None:
        secret = "Pässwörd-Zq7Xk"
        error = self.refused("a@example.com", secret)
        self.assertEqual(str(error), "App passwords must be plain ASCII.")
        for fragment in ("Pässwörd", "Zq7Xk", "ä", "ö", "P"):
            self.assertNotIn(fragment, str(error) + repr(error))
        self.assertIsNone(error.__cause__)

    def test_non_ascii_user_is_refused(self) -> None:
        self.assertIn("ASCII", str(self.refused("büro@example.com", "pw")))

    def test_the_user_name_is_quoted_on_the_wire(self) -> None:
        # real imaplib quotes the password but sends the user name as it is
        seen: List[str] = []

        def handle(tag: str, command: str) -> Optional[bytes]:
            seen.append(command)
            return ok(tag) if command.startswith("LOGIN") else None

        for user in ("user@example.com", "first last@example.com", 'odd"name@example.com', "back\\slash@example.com"):
            with self.subTest(user):
                server = ScriptedServer(handle, signed_in=False)
                self.addCleanup(server.shutdown)
                MailSession.connect(Credentials("imap.example.com", user, "pw"), factory=lambda h, p, timeout: server.conn)
                login = [c for c in server.commands if c.startswith("LOGIN")][0]
                quoted = '"' + user.replace("\\", "\\\\").replace('"', '\\"') + '"'
                self.assertEqual(login, "LOGIN %s %s" % (quoted, '"pw"'))

    def test_fake_server_rejects_an_unquoted_user_with_a_space(self) -> None:
        fake = FakeIMAP()
        with self.assertRaises(imaplib.IMAP4.error):
            fake.login("first last@example.com", PASSWORD)


# ---------------------------------------------------------------- 10. the COPY + EXPUNGE fallback

class FallbackMoveTests(_Planned):
    def fail_expunge_once(self, fake: FakeIMAP) -> None:
        state = {"failed": False}

        def hook(line: str) -> Any:
            if line.startswith("UID EXPUNGE") and not state["failed"]:
                state["failed"] = True
                return imaplib.IMAP4.error("expunge refused")
            return None

        fake.fail_when = hook

    def test_a_rerun_does_not_copy_the_message_to_trash_twice(self) -> None:
        fake = FakeIMAP(move=False)
        newsletter(fake)
        self.fail_expunge_once(fake)
        session, actions = self.plan(fake)
        first = session.apply_trash(actions, self.new_log())
        self.assertEqual((first.done, len(first.failed)), (0, 1))
        self.assertEqual(len(fake.folders["Trash"]), 1)
        second = session.apply_trash(actions, self.new_log())
        self.assertEqual((second.done, second.failed), (1, []))
        self.assertEqual((fake.uids("INBOX"), len(fake.folders["Trash"])), ([], 1))

    def test_a_deleted_flag_that_was_not_ours_is_not_cleared(self) -> None:
        fake = FakeIMAP(move=False)
        fake.add_message(flags=["\\Deleted"])
        self.fail_expunge_once(fake)
        session = self.sign_in(fake)
        session._select("INBOX", False)
        with self.assertRaises(mail_imap._CopiedNotRemoved):
            session._move(1, "Trash", flags=["\\Deleted"])
        self.assertFalse([c for c in fake.commands if "-FLAGS" in c])
        self.assertIn("\\Deleted", fake.message("INBOX", 1).flags)

    def test_a_deleted_flag_that_was_ours_is_cleared(self) -> None:
        fake = FakeIMAP(move=False)
        fake.add_message()
        self.fail_expunge_once(fake)
        session = self.sign_in(fake)
        session._select("INBOX", False)
        with self.assertRaises(mail_imap._CopiedNotRemoved):
            session._move(1, "Trash", flags=[])
        self.assertTrue([c for c in fake.commands if "-FLAGS" in c])
        self.assertNotIn("\\Deleted", fake.message("INBOX", 1).flags)

    def test_the_copy_is_recorded_in_the_log(self) -> None:
        fake = FakeIMAP(move=False)
        newsletter(fake)
        self.fail_expunge_once(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        saved = UndoLog.load(log.path).entries[0]
        self.assertEqual((saved["state"], saved["to_uid"]), ("pending", fake.uids("Trash")[0]))


# ---------------------------------------------------------------- 11. account binding, scan limit

class AccountTests(_Planned):
    def test_connect_binds_the_log_to_the_account(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        self.assertEqual(log.meta["account"], account_fingerprint("imap.example.com", "user@example.com"))

    def test_undo_refuses_a_log_from_another_account(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        log.meta["account"] = account_fingerprint("imap.example.com", "someone-else@example.com")
        other = self.sign_in(fake)
        before = len(fake.commands)
        with self.assertRaises(MailError) as caught:
            other.undo(log)
        self.assertIn("different mail account", str(caught.exception))
        self.assertEqual(fake.commands[before:], [])

    def test_undo_works_for_the_same_account(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        self.assertEqual(self.sign_in(fake).undo(log).done, 1)

    def test_no_fingerprint_on_either_side_skips_the_check(self) -> None:
        fake = FakeIMAP()
        fake.login("u", PASSWORD)
        bare = MailSession(fake)   # not made by connect(): no account known
        newsletter(fake)
        actions, _ = plan_trash(bare.scan(RULES), RULES, NOW)
        log = self.new_log()
        bare.apply_trash(actions, log)
        self.assertNotIn("account", log.meta)
        log.meta["account"] = "abcdef0123456789"
        self.assertEqual(bare.undo(log).done, 1)

    def test_a_log_already_undone_is_refused(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        log.mark_undone()
        with self.assertRaises(UndoError):
            self.sign_in(fake).undo(UndoLog.load(log.path))

    def test_a_fully_undone_log_is_marked_used(self) -> None:
        fake = FakeIMAP(gmail=True)
        newsletter(fake)
        session, actions = self.plan(fake)
        log = self.new_log()
        session.apply_trash(actions, log)
        self.assertEqual(self.sign_in(fake).undo(log).done, 1)
        self.assertTrue(UndoLog.load(log.path).undone)

    def test_an_undo_with_a_failure_can_be_run_again(self) -> None:
        fake = FakeIMAP()
        log = self.new_log()
        log.add({"action": "trash", "uid": 1, "folder": "INBOX", "message_id": "<x@example.com>",
                 "to_folder": "Trash", "state": "pending", "uidvalidity": INBOX_VALIDITY})
        fake.add_message("INBOX", message_id="<x@example.com>")
        fake.add_message("Trash", message_id="<x@example.com>")
        result = self.sign_in(fake).undo(log)
        self.assertEqual(len(result.failed), 1)
        self.assertFalse(log.undone)

    def test_error_types_the_window_relies_on(self) -> None:
        self.assertTrue(issubclass(mail_imap.ConnectionLost, MailError))
        self.assertTrue(issubclass(mail_imap.FolderChanged, MailError))
        fake = FakeIMAP()
        newsletter(fake)
        session, actions = self.plan(fake)
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID MOVE") else None
        with self.assertRaises(mail_imap.ConnectionLost):
            session.apply_trash(actions, self.new_log())

    def test_scan_limit_zero_or_less_returns_nothing(self) -> None:
        for limit in (0, -1, -500):
            with self.subTest(limit):
                fake = FakeIMAP()
                fake.add_message()
                self.assertEqual(self.sign_in(fake).scan(Rules(scan_limit=limit)), [])
                self.assertFalse([c for c in fake.commands if c.startswith(("UID", "EXAMINE", "SELECT"))])


if __name__ == "__main__":
    unittest.main()
