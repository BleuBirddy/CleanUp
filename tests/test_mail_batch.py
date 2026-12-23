# SPDX-License-Identifier: GPL-3.0-or-later
"""Batched apply and undo (cleanup.mail_imap): up to 50 messages per re-check FETCH and per COPY / MOVE / STORE,
with the same safety properties as the one-message-at-a-time path.

Against FakeIMAP (a model of a server, not any real one) and, for the exact lines on the wire, against the real
imaplib client talking to a scripted server (tests/scripted_imap.py). No network, no real mailbox.
"""
from __future__ import annotations

import contextlib
import imaplib
import io
import re
import unittest
from typing import Any, Dict, List, Optional, Tuple

import tests  # noqa: F401  (puts src on sys.path)
from cleanup import cli, mail_imap
from cleanup.mail_imap import ConnectionLost, FolderChanged, MailSession, _compress_uids, _expand_uid_set
from cleanup.models import ApplyResult, LabelAction, Rules, TrashAction
from cleanup.undo import UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP
from tests.scripted_imap import ScriptedServer, ok
from tests.test_mail_imap import INBOX_VALIDITY, MailTestCase, is_mutation, label_action, message_id

TRASH = "[Gmail]/Trash"


def bulk(fake: FakeIMAP, count: int, folder: str = "INBOX", **kwargs: Any) -> List[TrashAction]:
    """`count` messages, each with its own Message-ID, and a TrashAction for each (as a scan + plan would make)."""
    actions = []
    for _ in range(count):
        message = fake.add_message(folder, **kwargs)
        actions.append(TrashAction(message.uid, folder, "news@example.com", "Hello", "newsletter",
                                   message_id(message), fake.uidvalidity[folder]))
    return actions


def label_actions(uids: List[int], label: str = "Bot/Newsletters", validity: int = INBOX_VALIDITY) -> List[LabelAction]:
    return [label_action(uid, label, uidvalidity=validity) for uid in uids]


def cmds(fake: FakeIMAP, prefix: str, after: int = 0) -> List[str]:
    return [c for c in fake.commands[after:] if c.startswith(prefix)]


def recheck(commands: List[str]) -> List[str]:
    return [c for c in commands if c.startswith("UID FETCH") and "UID FLAGS" in c]


def source_checks(commands: List[str]) -> List[str]:
    """The proof that a move happened: `UID SEARCH UID <set>` and nothing else on that line."""
    return [c for c in commands if re.fullmatch(r"UID SEARCH UID [\d,:]+", c)]


def label_checks(commands: List[str]) -> List[str]:
    """The proof that a Gmail label was applied: `UID FETCH <set> (UID X-GM-LABELS)`."""
    return [c for c in commands if re.fullmatch(r"UID FETCH [\d,:]+ \(UID X-GM-LABELS\)", c)]


def check_fetches(commands: List[str]) -> List[str]:
    return [c for c in commands if c.startswith("UID FETCH") and "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])" in c]


class BatchCase(MailTestCase):
    def apply(self, fake: FakeIMAP, actions: List[Any], *, labels: bool = False, rules: Optional[Rules] = None,
              log: Optional[UndoLog] = None) -> Tuple[MailSession, UndoLog, ApplyResult]:
        session = self.sign_in(fake)
        log = log or self.new_log()
        run = session.apply_labels if labels else session.apply_trash
        return session, log, run(actions, log, rules or Rules())


# ---------------------------------------------------------------- helpers and the fake

class UidSetTests(unittest.TestCase):
    def test_sets_are_sorted_deduplicated_and_compressed(self) -> None:
        self.assertEqual(_compress_uids([5, 9, 10, 11, 12]), "5,9:12")
        self.assertEqual(_compress_uids([12, 5, 11, 9, 10, 10, 5]), "5,9:12")
        self.assertEqual(_compress_uids([7]), "7")
        self.assertEqual(_compress_uids(range(1, 51)), "1:50")
        self.assertEqual(_compress_uids([1, 3, 5]), "1,3,5")
        self.assertEqual(_compress_uids([1, 2, 4, 5, 6, 8]), "1:2,4:6,8")
        self.assertEqual(_compress_uids([]), "")

    def test_expanding_follows_the_order_written(self) -> None:
        self.assertEqual(_expand_uid_set("304,319:320"), [304, 319, 320])
        self.assertEqual(_expand_uid_set("3956:3958"), [3956, 3957, 3958])
        self.assertEqual(_expand_uid_set("9,5:3"), [9, 5, 4, 3])   # a range may be written either way round
        self.assertEqual(_expand_uid_set("7"), [7])

    def test_anything_odd_is_not_a_set(self) -> None:
        for bad in ("", "1:*", "*", "a", "1,,2", "1:2:3", "0", "0:3", "-1", "1:", ":3", "1 2", "١٢",
                    "1:%d" % 10 ** 7):
            with self.subTest(bad):
                self.assertIsNone(_expand_uid_set(bad))


class FakeSetTests(unittest.TestCase):
    """The fake itself must be as strict as a server for sets, or the tests below prove nothing."""

    def ready(self, **kwargs: Any) -> FakeIMAP:
        fake = FakeIMAP(**kwargs)
        fake.login("user@example.com", PASSWORD)
        for _ in range(9):
            fake.add_message()
        fake.select('"INBOX"')
        return fake

    def test_copy_takes_a_set_and_answers_with_one_copyuid(self) -> None:
        fake = self.ready(gmail=True)
        fake._next_uid[fake.trash_name] = 3955
        status, _data = fake.uid("COPY", "1,3:5", '"[Gmail]/Trash"')
        self.assertEqual(status, "OK")
        self.assertEqual(fake.response("COPYUID")[1], [b"%d 1,3:5 3956:3959" % fake.uidvalidity[TRASH]])
        self.assertEqual(fake.uids(TRASH), [3956, 3957, 3958, 3959])
        self.assertEqual(fake.uids("INBOX"), [2, 6, 7, 8, 9])   # the model: COPY into Gmail's Trash moves it

    def test_numbers_are_handed_out_in_the_order_of_the_command(self) -> None:
        fake = self.ready(move=True)
        fake.uid("MOVE", "5,1:2", '"Trash"')
        self.assertEqual(fake.response("COPYUID")[1], [b"%d 5,1:2 1:3" % fake.uidvalidity["Trash"]])
        self.assertEqual([m.headers.split(b"Message-ID: ")[1].split(b"\r\n")[0] for m in fake.folders["Trash"]],
                         [b"<INBOX-5@example.com>", b"<INBOX-1@example.com>", b"<INBOX-2@example.com>"])

    def test_missing_and_repeated_numbers_are_ignored_and_a_hostile_answer_can_be_made(self) -> None:
        fake = self.ready(move=True)
        fake.uid("COPY", "2,2,40", '"Trash"')
        self.assertEqual(fake.response("COPYUID")[1], [b"%d 2 1" % fake.uidvalidity["Trash"]])
        fake.copyuid_filter = lambda validity, src, dst: "%d %s %s" % (validity, ",".join(map(str, src)), "99")
        fake.uid("COPY", "3", '"Trash"')
        self.assertEqual(fake.response("COPYUID")[1], [b"%d 3 99" % fake.uidvalidity["Trash"]])
        fake.copyuid_filter = lambda validity, src, dst: None
        fake.uid("COPY", "4", '"Trash"')
        self.assertEqual(fake.response("COPYUID")[1], [None])

    def test_fetch_and_store_take_sets(self) -> None:
        fake = self.ready(gmail=True)
        _status, data = fake.uid("FETCH", "2,4:5", "(UID FLAGS)")
        self.assertEqual([int(re.search(rb"UID (\d+)", d).group(1)) for d in data], [2, 4, 5])
        fake.uid("STORE", "1:3,9", "+X-GM-LABELS", "(Bot/X)")
        self.assertEqual([m.uid for m in fake.folders["INBOX"] if "Bot/X" in m.labels], [1, 2, 3, 9])

    def test_a_bad_set_is_a_bad_command(self) -> None:
        fake = self.ready(gmail=True)
        for bad in ("1,,2", "a", "1:*"):
            with self.assertRaises(imaplib.IMAP4.error):
                fake.uid("COPY", bad, '"[Gmail]/Trash"')


# ---------------------------------------------------------------- the wire: real imaplib, scripted server

def gmail_server(count: int, uids: Optional[List[int]] = None, wrong_destinations: bool = False) -> Any:
    """A scripted Gmail: knows `count` messages (UIDs `uids`, Message-ID <m<uid>@example.com>). COPY into Trash
    answers with a tagged [COPYUID 9 source destination] (destination = source + 1000, or reversed if asked to)."""
    known = uids or list(range(1, count + 1))

    def expand(text: str) -> List[int]:
        out: List[int] = []
        for part in text.split(","):
            low, _c, high = part.partition(":")
            out.extend(range(int(low), int(high or low) + 1))
        return out

    def header(uid: int) -> bytes:
        return b"Message-ID: <m%d@example.com>\r\nFrom: news@example.com\r\n\r\n" % uid

    def handle(tag: str, command: str) -> Optional[bytes]:
        if command.startswith("CAPABILITY"):
            return ok(tag, b"CAPABILITY IMAP4rev1 MOVE UIDPLUS X-GM-EXT-1")
        if command.startswith("LIST"):
            return ok(tag, b'LIST (\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"')
        if command.startswith("SELECT"):
            return ok(tag, b"%d EXISTS" % len(known), b"OK [UIDVALIDITY 7] ok", code="[READ-WRITE]")
        if command.startswith("EXAMINE"):
            return ok(tag, b"0 EXISTS", b"OK [UIDVALIDITY 9] ok", code="[READ-ONLY]")
        if command.startswith("UID FETCH"):
            parts = command.split(" ")
            wanted = expand(parts[2])
            recheck_ = "FLAGS" in command
            out = b""
            for number, uid in enumerate(wanted, 1):
                real = uid - 1000 if uid > 1000 else uid   # a Trash number maps back to its source
                if recheck_:
                    out += (b"* %d FETCH (UID %d FLAGS (\\Seen) X-GM-LABELS (\\Inbox) "
                            b"BODY[HEADER.FIELDS (MESSAGE-ID FROM)] {%d}\r\n" % (number, uid, len(header(real)))
                            + header(real) + b")\r\n")
                else:
                    out += (b"* %d FETCH (UID %d BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}\r\n"
                            % (number, uid, len(header(real))) + header(real) + b")\r\n")
            return out + tag.encode() + b" OK done\r\n"
        if command.startswith("UID COPY"):
            source = expand(command.split(" ")[2])
            target = [uid + 1000 for uid in source]
            if wrong_destinations:   # right numbers, wrong order
                return (tag.encode() + b" OK [COPYUID 9 %s %s] Copied\r\n"
                        % (",".join(map(str, source)).encode(), ",".join(map(str, reversed(target))).encode()))
            return (tag.encode() + b" OK [COPYUID 9 %s %s] Copied\r\n"
                    % (_compress_uids(source).encode(), _compress_uids(target).encode()))
        return None

    return handle


class WireTests(unittest.TestCase):
    """The exact command lines the real imaplib client puts on the wire."""

    def run_trash(self, uids: List[int], **kwargs: Any) -> Tuple[ScriptedServer, UndoLog, ApplyResult]:
        import tempfile
        from pathlib import Path
        server = ScriptedServer(gmail_server(len(uids), uids, **kwargs))
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = UndoLog("mail", Path(tmp.name))
        actions = [TrashAction(u, "INBOX", "news@example.com", "s", "newsletter", "<m%d@example.com>" % u, 7)
                   for u in uids]
        result = server.session().apply_trash(actions, log, Rules())
        return server, log, result

    def test_120_trash_actions_on_gmail_send_three_copies_and_three_rechecks(self) -> None:
        server, log, result = self.run_trash(list(range(1, 121)))
        self.assertEqual((result.done, result.skipped, result.failed), (120, 0, []))
        copies = [c for c in server.commands if c.startswith("UID COPY")]
        self.assertEqual(copies, ['UID COPY 1:50 "[Gmail]/Trash"', 'UID COPY 51:100 "[Gmail]/Trash"',
                                  'UID COPY 101:120 "[Gmail]/Trash"'])
        rechecks = recheck(server.commands)
        self.assertEqual(rechecks, ["UID FETCH 1:50 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])",
                                    "UID FETCH 51:100 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])",
                                    "UID FETCH 101:120 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])"])
        # no per-message commands at all, and nothing that could delete
        self.assertEqual([c for c in server.commands if re.match(r"UID (COPY|FETCH) \d+ ", c)], [])
        for line in server.commands:
            self.assertFalse(line.startswith(("EXPUNGE", "UID EXPUNGE", "CLOSE", "UID STORE")), line)
            self.assertNotIn("Deleted", line)
        # the destination numbers were checked read-only in Trash, in one FETCH, then recorded
        self.assertEqual(check_fetches(server.commands), ["UID FETCH 1001:1120 (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"])
        self.assertIn('EXAMINE "[Gmail]/Trash"', server.commands)
        self.assertFalse([c for c in server.commands if c.startswith("SELECT") and "Trash" in c])
        self.assertEqual([(e["to_uidvalidity"], e["to_uid"]) for e in log.entries],
                         [(9, uid + 1000) for uid in range(1, 121)])
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        # the proof that each batch left the folder: ONE read-only search per batch, in the folder already selected
        self.assertEqual(source_checks(server.commands),
                         ["UID SEARCH UID 1:50", "UID SEARCH UID 51:100", "UID SEARCH UID 101:120"])
        self.assertEqual(len([c for c in server.commands if c.startswith("SELECT")]), 1)   # (no reselect for it)
        self.assertLess(len(server.commands), 20)   # (before: 2 commands per message, 240 and up; 11 before the proof)

    def test_sets_with_gaps_are_written_as_ranges(self) -> None:
        server, log, result = self.run_trash([5, 9, 10, 11, 12])
        self.assertEqual(result.done, 5)
        self.assertIn('UID COPY 5,9:12 "[Gmail]/Trash"', server.commands)
        self.assertIn("UID FETCH 5,9:12 (UID FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)])",
                      server.commands)
        self.assertIn("UID FETCH 1005,1009:1012 (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])", server.commands)
        self.assertEqual([e["to_uid"] for e in log.entries], [1005, 1009, 1010, 1011, 1012])

    def test_a_wrong_mapping_from_the_server_is_not_recorded_through_real_imaplib(self) -> None:
        server, log, result = self.run_trash([5, 9, 10, 12], wrong_destinations=True)   # reversed: none is right
        self.assertEqual((result.done, result.failed), (4, []))
        self.assertFalse([e for e in log.entries if "to_uid" in e])
        self.assertTrue(result.notes)


# ---------------------------------------------------------------- command counts

class CommandCountTests(BatchCase):
    def test_120_gmail_trash_actions_use_a_handful_of_commands(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 120)
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 120)
        self.assertEqual(len(cmds(fake, "UID COPY")), 3)
        self.assertEqual(len(recheck(fake.commands)), 3)
        self.assertEqual(len(check_fetches(fake.commands)), 1)
        self.assertEqual(len(source_checks(fake.commands)), 3)   # one proof per batch
        self.assertLess(len(fake.commands), 20)                  # (14 now; 11 before the proof)
        self.assertEqual(len(fake.uids(TRASH)), 120)
        self.assertEqual(fake.uids("INBOX"), [])
        self.assertEqual(len([e for e in log.entries if e.get("to_uid")]), 120)

    def test_120_trash_actions_with_move_use_three_moves(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 120)
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 120)
        self.assertEqual([c.split(" ")[2] for c in cmds(fake, "UID MOVE")], ["1:50", "51:100", "101:120"])
        self.assertEqual(len(recheck(fake.commands)), 3)
        self.assertEqual(len(source_checks(fake.commands)), 3)
        self.assertLess(len(fake.commands), 20)

    def test_2000_actions_take_fewer_than_150_commands(self) -> None:
        for name, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True})):
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 2000)
                _session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.skipped, result.failed), (2000, 0, []))
                self.assertEqual(len(source_checks(fake.commands)), 40)   # one proof per batch of 50
                self.assertLess(len(fake.commands), 150)                  # (134 now; 94 before the proof)
                self.assertEqual(len(fake.uids(fake.trash_name)), 2000)
                self.assertEqual(len([e for e in log.entries if e.get("to_uid")]), 2000)

    def test_2000_label_actions_take_fewer_than_150_commands(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(2000):
            fake.add_message()
        _session, log, result = self.apply(fake, label_actions(list(range(1, 2001))), labels=True)
        self.assertEqual(result.done, 2000)
        self.assertEqual(len(label_checks(fake.commands)), 40)   # one label check per batch of 50
        self.assertLess(len(fake.commands), 150)                 # (122 now; 82 before the proof)

    def test_the_batch_size_is_a_module_constant(self) -> None:
        self.assertEqual(mail_imap._APPLY_BATCH, 50)
        old = mail_imap._APPLY_BATCH
        mail_imap._APPLY_BATCH = 7
        self.addCleanup(setattr, mail_imap, "_APPLY_BATCH", old)
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 20)
        self.apply(fake, actions)
        self.assertEqual([c.split(" ")[2] for c in cmds(fake, "UID COPY")], ["1:7", "8:14", "15:20"])

    def test_labels_with_different_names_get_one_store_each(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(6):
            fake.add_message()
        actions = label_actions([1, 2, 3], "Bot/A") + label_actions([4, 5, 6], "Bot/B")
        _session, log, result = self.apply(fake, actions, labels=True)
        self.assertEqual(result.done, 6)
        self.assertEqual(cmds(fake, "UID STORE"), ['UID STORE 1:3 +X-GM-LABELS ("Bot/A")',
                                                   'UID STORE 4:6 +X-GM-LABELS ("Bot/B")'])
        self.assertEqual(len(recheck(fake.commands)), 1)   # one re-check for the whole batch
        self.assertEqual(len(log.entries), 6)

    def test_labels_moved_into_folders_get_one_move_per_folder(self) -> None:
        fake = FakeIMAP(move=True)
        for _ in range(4):
            fake.add_message()
        actions = label_actions([1, 2], "Bot/A") + label_actions([3, 4], "Bot/B")
        _session, log, result = self.apply(fake, actions, labels=True)
        self.assertEqual(result.done, 4)
        self.assertEqual(cmds(fake, "UID MOVE"), ['UID MOVE 1:2 "Bot/A"', 'UID MOVE 3:4 "Bot/B"'])
        self.assertEqual([(e["to_folder"], e.get("to_uid")) for e in log.entries],
                         [("Bot/A", 1), ("Bot/A", 2), ("Bot/B", 1), ("Bot/B", 2)])


# ---------------------------------------------------------------- the safety properties, in batches

class BatchSafetyTests(BatchCase):
    def test_log_has_the_whole_batch_pending_before_the_first_change_of_each_batch(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 120)
                log = self.new_log()
                seen: List[Tuple[str, List[str]]] = []

                def hook(line: str) -> Any:
                    if is_mutation(line):
                        seen.append((line.split(" ")[2], [e["state"] for e in UndoLog.load(log.path).entries]))
                    return None

                fake.fail_when = hook
                self.apply(fake, actions, log=log)
                self.assertEqual([(s, len(st), st.count("pending")) for s, st in seen],
                                 [("1:50", 50, 50), ("51:100", 100, 50), ("101:120", 120, 20)])
                self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"done"})

    def test_the_first_mutating_command_of_the_run_finds_the_file(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 60)
        log = self.new_log()
        seen: Dict[str, Any] = {}

        def hook(line: str) -> Any:
            if is_mutation(line) and "first" not in seen:
                seen["first"] = line
                seen["entries"] = len(UndoLog.load(log.path).entries) if log.path.exists() else None
            return None

        fake.fail_when = hook
        self.apply(fake, actions, log=log)
        self.assertEqual((seen["first"].split(" ")[:3], seen["entries"]), (["UID", "COPY", "1:50"], 50))

    def test_a_message_starred_after_the_scan_is_skipped_while_its_batch_mates_move(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 60)
                fake.message("INBOX", 7).flags.add("\\Flagged")
                fake.message("INBOX", 55).flags.add("\\Flagged")
                session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.skipped, result.failed), (58, 2, []))
                self.assertEqual(fake.uids("INBOX"), [7, 55])
                self.assertEqual([where for where, _why in session.skip_reasons], ["INBOX UID 7", "INBOX UID 55"])
                self.assertTrue(all("protected" in why for _where, why in session.skip_reasons))
                self.assertEqual([c.split(" ")[2] for c in cmds(fake, "UID COPY") + cmds(fake, "UID MOVE")],
                                 ["1:6,8:50", "51:54,56:60"])
                self.assertNotIn(7, [e["uid"] for e in log.entries])

    def test_a_different_message_id_is_skipped(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 10)
        target = fake.message("INBOX", 4)
        target.headers = target.headers.replace(b"<INBOX-4@", b"<someone-else@")
        session, _log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped), (9, 1))
        self.assertIn("different message", session.skip_reasons[0][1])
        self.assertEqual(fake.uids("INBOX"), [4])

    def test_a_message_gone_since_the_scan_is_skipped(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 10)
        fake.folders["INBOX"].remove(fake.message("INBOX", 3))
        session, _log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped, result.failed), (9, 1, []))
        self.assertIn("no longer", session.skip_reasons[0][1])

    def test_unreadable_flags_in_the_batch_recheck_count_as_protected(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 5)
        fake.omit_flags = True
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped), (0, 5))
        self.assertEqual(log.entries, [])
        self.assertEqual([c for c in fake.commands if is_mutation(c)], [])

    def test_a_changed_uidvalidity_refuses_everything_and_writes_nothing(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 120)
                fake.bump_uidvalidity("INBOX")
                log = self.new_log()
                with self.assertRaises(FolderChanged):
                    self.sign_in(fake).apply_trash(actions, log)
                self.assertEqual([c for c in fake.commands if is_mutation(c) or c.startswith("UID")], [])
                self.assertFalse(log.path.exists())
                self.assertEqual((log.entries, len(fake.uids("INBOX"))), ([], 120))
                labels_log = self.new_log()
                with self.assertRaises(FolderChanged):
                    self.sign_in(fake).apply_labels(label_actions(list(range(1, 121))), labels_log)
                self.assertFalse(labels_log.path.exists())

    def test_a_poisoned_message_makes_the_batch_fall_back_and_only_that_one_fails(self) -> None:
        for name, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True})):
            with self.subTest(name):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 120)
                fake.fail_when = lambda line: imaplib.IMAP4.error("message too big") \
                    if re.match(r"UID (COPY|MOVE) (\S+) ", line) and _names(line, 77) else None
                session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.skipped), (119, 0))
                self.assertEqual(result.failed, [("INBOX UID 77", "Moving%s failed: message too big"
                                                  % (" to Trash" if name == "gmail" else ""))])
                self.assertEqual(fake.uids("INBOX"), [77])
                self.assertEqual(len(log.entries), 119)
                self.assertNotIn(77, [e["uid"] for e in log.entries])
                self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"done"})
                # batches 1 and 3 went out whole; batch 2 (51..100) was refused and redone message by message
                whole = [c.split(" ")[2] for c in cmds(fake, "UID COPY") + cmds(fake, "UID MOVE") if ":" in c.split(" ")[2]]
                self.assertEqual(whole, ["1:50", "51:100", "101:120"])
                self.assertEqual(len([c for c in fake.commands if re.match(r"UID (COPY|MOVE) \d+ ", c)]), 50)

    def test_a_refused_batch_leaves_no_entry_for_the_failed_message(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 3)
        fake.fail_when = lambda line: ("NO", [b"[OVERQUOTA] full"]) if line.startswith("UID COPY") else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, len(result.failed)), (0, 3))
        self.assertEqual(UndoLog.load(log.path).entries, [])
        self.assertEqual(len(fake.uids("INBOX")), 3)

    def test_a_batch_refused_after_the_messages_vanished_keeps_a_pending_entry_for_each(self) -> None:
        # A server that makes the messages disappear from the folder (somewhere that is not Trash) and then
        # answers NO: the redo finds them gone and cannot show where they went. They are skipped, and the log
        # must still say that they may have been moved. (If they ARE in Trash, they count as moved: see
        # RefusedAfterMovingTests. This test used to put them in Trash and expect "skipped"; that was the bug.)
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 4)

        def hook(line: str) -> Any:
            if line.startswith("UID MOVE 1:4 "):
                fake.folders["INBOX"] = []   # it happened, somewhere else...
                return "NO", [b"[SERVERBUG] but I say it did not"]
            return None

        fake.fail_when = hook
        session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 4, []))
        self.assertTrue(all("no longer" in why for _w, why in session.skip_reasons))
        saved = UndoLog.load(log.path).entries
        self.assertEqual([(e["uid"], e["state"]) for e in saved], [(u, "pending") for u in range(1, 5)])
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))   # Undo finds nothing to put back
        self.assertEqual((undone.done, undone.failed), (0, []))

    def test_a_refused_batch_recheck_is_redone_message_by_message(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 4)
        fake.fail_when = lambda line: ("NO", [b"busy"]) if re.match(r"UID FETCH 1:4 \(UID FLAGS", line) else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.failed), (4, []))
        self.assertEqual(len(recheck(fake.commands)), 5)   # the refused one, then four single ones

    def test_a_dropped_connection_mid_batch_keeps_the_pending_entries_and_raises(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 120)
                fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") \
                    if line.startswith(("UID COPY 51:100", "UID MOVE 51:100")) else None
                log = self.new_log()
                with self.assertRaises(ConnectionLost):
                    self.sign_in(fake).apply_trash(actions, log)
                saved = UndoLog.load(log.path).entries
                self.assertEqual([e["state"] for e in saved], ["done"] * 50 + ["pending"] * 50)
                self.assertEqual([e["uid"] for e in saved], list(range(1, 101)))

    def test_a_dropped_connection_in_the_recheck_changes_nothing(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 10)
        fake.fail_when = lambda line: OSError("reset") if line.startswith("UID FETCH 1:10 ") else None
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).apply_trash(actions, log)
        self.assertEqual((UndoLog.load(log.path).entries, len(fake.uids("INBOX"))), ([], 10))

    def test_a_dropped_connection_while_checking_the_copies_keeps_the_moves_as_done(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 10)
        fake.fail_when = lambda line: imaplib.IMAP4.abort("eof") if "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])" in line else None
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).apply_trash(actions, log)
        saved = UndoLog.load(log.path).entries
        self.assertEqual([e["state"] for e in saved], ["done"] * 10)   # the COPY was answered OK
        self.assertFalse([e for e in saved if "to_uid" in e])           # nothing unverified was written

    def test_keyboard_interrupt_saves_and_reraises(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 75)

                def hook(line: str) -> Any:
                    if line.startswith(("UID COPY 51:", "UID MOVE 51:")):
                        raise KeyboardInterrupt()
                    return None

                fake.fail_when = hook
                log = self.new_log()
                with self.assertRaises(KeyboardInterrupt):
                    self.sign_in(fake).apply_trash(actions, log)
                saved = UndoLog.load(log.path).entries
                self.assertEqual([e["state"] for e in saved], ["done"] * 50 + ["pending"] * 25)

    def test_gmail_never_sends_deleted_expunge_or_close(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 120)
        bystander = fake.add_message(flags=["\\Deleted"])   # flagged by some other program
        session, log, result = self.apply(fake, actions)
        session.close()
        self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual(result.done, 120)
        self.assert_nothing_destructive(fake)
        self.assertIn(bystander.uid, fake.uids("INBOX"))
        for line in fake.commands:
            self.assertFalse(line.startswith(("EXPUNGE", "UID EXPUNGE", "CLOSE")), line)
            self.assertNotIn("Deleted", line)

    def test_without_move_and_uidplus_the_whole_batch_is_refused(self) -> None:
        fake = FakeIMAP(move=False, uidplus=False)
        actions = bulk(fake, 60)
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped, len(result.failed)), (0, 0, 60))
        self.assertTrue(all("cannot expunge a single message safely" in why for _w, why in result.failed))
        self.assertEqual([c for c in fake.commands if is_mutation(c)], [])
        self.assertEqual((len(fake.uids("INBOX")), log.entries), (60, []))

    def test_without_move_but_with_uidplus_each_message_is_still_copied_then_expunged_alone(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        actions = bulk(fake, 4)
        bystander = fake.add_message(flags=["\\Deleted"])
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 4)
        self.assertEqual(cmds(fake, "UID COPY"), ['UID COPY %d "Trash"' % u for u in range(1, 5)])
        self.assertEqual(cmds(fake, "UID EXPUNGE"), ["UID EXPUNGE %d" % u for u in range(1, 5)])
        self.assertEqual([c for c in fake.commands if c.startswith("EXPUNGE") or c == "CLOSE"], [])
        self.assertEqual(fake.uids("INBOX"), [bystander.uid])
        copy_at = fake.commands.index('UID COPY 1 "Trash"')
        self.assertLess(copy_at, fake.commands.index("UID STORE 1 +FLAGS (\\Deleted)"))
        self.assertLess(fake.commands.index("UID STORE 1 +FLAGS (\\Deleted)"), fake.commands.index("UID EXPUNGE 1"))

    def test_invalid_numbers_and_trash_messages_are_dealt_with_one_by_one_inside_a_batch(self) -> None:
        fake = FakeIMAP(gmail=True)
        good = bulk(fake, 3)
        inside = bulk(fake, 1, TRASH)
        bad = TrashAction(0, "INBOX", "a@example.com", "s", "newsletter", "<x@example.com>", INBOX_VALIDITY)
        session, log, result = self.apply(fake, [good[0], bad, good[1], inside[0], good[2]])
        self.assertEqual((result.done, result.skipped, len(result.failed)), (3, 1, 1))
        self.assertEqual(result.failed[0][0], "INBOX UID 0")
        self.assertIn("already in the Trash", session.skip_reasons[0][1])
        self.assertEqual(cmds(fake, "UID COPY"), ['UID COPY 1:3 "[Gmail]/Trash"'])

    def test_two_folders_in_one_run_are_changed_with_their_own_commands(self) -> None:
        fake = FakeIMAP(move=True)
        mine = bulk(fake, 3)
        other = bulk(fake, 2, "Archive")
        _session, log, result = self.apply(fake, mine + other)
        self.assertEqual(result.done, 5)
        self.assertEqual(cmds(fake, "UID MOVE"), ['UID MOVE 1:3 "Trash"', 'UID MOVE 1:2 "Trash"'])
        self.assertEqual(log.meta["uidvalidity"], {"INBOX": fake.uidvalidity["INBOX"],
                                                   "Archive": fake.uidvalidity["Archive"]})
        self.assertEqual({(e["folder"], e["uid"]): e["to_uid"] for e in log.entries},
                         {("INBOX", 1): 1, ("INBOX", 2): 2, ("INBOX", 3): 3, ("Archive", 1): 4, ("Archive", 2): 5})

    def test_the_account_is_bound_and_created_folders_are_reported(self) -> None:
        fake = FakeIMAP(move=True)
        for _ in range(3):
            fake.add_message()
        session, log, result = self.apply(fake, label_actions([1, 2, 3]), labels=True)
        self.assertEqual(session.created_folders, ["Bot/Newsletters"])
        self.assertEqual(len(cmds(fake, "CREATE")), 1)
        self.assertIn("account", log.meta)


def _names(line: str, uid: int) -> bool:
    for part in line.split(" ")[2].split(","):
        low, _c, high = part.partition(":")
        if int(low) <= uid <= int(high or low):
            return True
    return False


# ---------------------------------------------------------------- the COPYUID answer

def ids_in(fake: FakeIMAP, folder: str) -> List[str]:
    return [re.search(rb"Message-ID: (\S+)", m.headers).group(1).decode() for m in fake.folders[folder]]


class RefusedAfterMovingTests(BatchCase):
    """A real Gmail run (46 runs of --max 1000) showed 3 batches where the CLI said "skipped 49" and left 49
    entries `pending`, while every one of those messages was in Trash exactly once. Suspected cause, NOT
    confirmed because nobody saw the reply: the server carried out the batch COPY and then answered NO. The
    redo then found the messages gone and called them skipped. `FakeIMAP.copy_then_no` models that."""

    def run_it(self, fake: FakeIMAP, count: int, mode: str, **kwargs: Any) -> Tuple[MailSession, UndoLog, ApplyResult, List[Any]]:
        actions = bulk(fake, count)
        fake.copy_then_no = mode
        session, log, result = self.apply(fake, actions, **kwargs)
        return session, log, result, actions

    def assert_each_in_trash_once(self, fake: FakeIMAP, count: int) -> None:
        trash = fake.trash_name
        self.assertEqual(sorted(ids_in(fake, trash)), sorted("<INBOX-%d@example.com>" % u for u in range(1, count + 1)))
        self.assertEqual(fake.uids("INBOX"), [])

    def test_a_batch_that_was_carried_out_and_answered_no_counts_as_moved(self) -> None:
        for name, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True})):
            for mode, recovered in (("all", 50), ("all_but_first", 49)):
                with self.subTest(server=name, mode=mode):
                    fake = FakeIMAP(**kwargs)
                    session, log, result, _actions = self.run_it(fake, 120, mode)
                    self.assertEqual((result.done, result.skipped, result.failed), (120, 0, []))
                    self.assertEqual(session.skip_reasons, [])
                    self.assert_each_in_trash_once(fake, 120)   # nothing lost, nothing twice
                    saved = UndoLog.load(log.path).entries
                    self.assertEqual(len(saved), 120)
                    self.assertEqual({e["state"] for e in saved}, {"done"})
                    trash = fake.trash_name
                    for entry in saved:   # every entry has a number that was checked against the Message-ID
                        self.assertEqual(entry["to_uidvalidity"], fake.uidvalidity[trash])
                        landed = fake.message(trash, entry["to_uid"])
                        self.assertIn(entry["message_id"].encode(), landed.headers)
                    self.assertEqual(len(result.notes), 1)
                    self.assertEqual(result.notes[0].split(" had already been moved")[0], "%d messages" % recovered)
                    self.assertIn("had already been moved when the server reported an error for their batch", result.notes[0])
                    self.assert_nothing_destructive(fake)
                    undone = self.sign_in(fake).undo(UndoLog.load(log.path))   # and Undo puts all of them back
                    self.assertEqual((undone.done, undone.failed), (120, []))
                    self.assertEqual(len(fake.uids("INBOX")), 120)

    def test_the_search_is_read_only_one_per_message_and_exactly_as_specified(self) -> None:
        fake = FakeIMAP(gmail=True)
        self.run_it(fake, 50, "all")
        searches = cmds(fake, "UID SEARCH")
        self.assertEqual(len(searches), 50)
        self.assertEqual(searches[0], 'UID SEARCH X-GM-RAW "rfc822msgid:INBOX-1@example.com"')
        self.assertTrue(all(c.startswith('UID SEARCH X-GM-RAW "rfc822msgid:') for c in searches))
        self.assertEqual([c for c in fake.commands if c.startswith("SELECT") and "Trash" in c], [])   # never writable
        self.assertEqual(len(self.trash_selected(fake)), 1)   # one EXAMINE for all 50
        other = FakeIMAP(move=True)
        self.run_it(other, 3, "all")
        self.assertEqual(cmds(other, "UID SEARCH")[0], 'UID SEARCH HEADER Message-ID "<INBOX-1@example.com>"')

    def test_a_server_that_did_not_move_the_first_message_moves_it_one_at_a_time(self) -> None:
        fake = FakeIMAP(gmail=True)
        _session, log, result, _a = self.run_it(fake, 50, "all_but_first")
        self.assertEqual((result.done, result.skipped), (50, 0))
        self.assertEqual(len(cmds(fake, "UID COPY 1 ")), 1)   # only message 1 was copied by itself
        self.assertEqual(log.entries[0]["uid"], 1)

    def test_when_the_first_message_is_still_listed_it_is_not_copied_twice(self) -> None:
        # the first message of the batch still shows in the Inbox afterwards (a late view); the one-by-one
        # redo copies it once more, which adds nothing. Its entry is done but, like the real log, has no number.
        fake = FakeIMAP(gmail=True)
        _session, log, result, _a = self.run_it(fake, 50, "all_first_stale")
        self.assertEqual((result.done, result.skipped, result.failed), (50, 0, []))
        self.assert_each_in_trash_once(fake, 50)
        entries = UndoLog.load(log.path).entries
        self.assertEqual({e["state"] for e in entries}, {"done"})
        self.assertEqual([e["uid"] for e in entries if "to_uid" not in e], [1])
        self.assertEqual(len([e for e in entries if "to_uid" in e]), 49)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (50, []))

    def test_a_message_that_is_truly_gone_is_still_skipped_and_stays_pending(self) -> None:
        fake = FakeIMAP(gmail=True)
        removed = []

        def hook(line: str) -> Any:
            if line.startswith("EXAMINE") and "Trash" in line and not removed:   # message 5 vanished everywhere
                fake.folders[fake.trash_name] = [m for m in fake.folders[fake.trash_name]
                                                 if b"<INBOX-5@example.com>" not in m.headers]
                removed.append(True)
            return None

        fake.fail_when = hook
        session, log, result, _a = self.run_it(fake, 50, "all")
        self.assertEqual((result.done, result.skipped, result.failed), (49, 1, []))
        self.assertEqual(session.skip_reasons, [("INBOX UID 5", "the message is no longer in the folder")])
        saved = UndoLog.load(log.path).entries
        pending = [e for e in saved if e["state"] == "pending"]
        self.assertEqual([e["uid"] for e in pending], [5])
        self.assertNotIn("to_uid", pending[0])
        self.assertEqual(len([e for e in saved if e["state"] == "done" and "to_uid" in e]), 49)
        self.assertEqual(result.notes[0].split(" ")[0], "49")

    def test_a_message_found_twice_in_trash_is_not_claimed(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message(fake.trash_name, message_id="<INBOX-7@example.com>")   # an older copy is already there
        session, log, result, _a = self.run_it(fake, 50, "all")
        self.assertEqual((result.done, result.skipped), (49, 1))
        self.assertEqual(session.skip_reasons, [("INBOX UID 7", "the message is no longer in the folder")])
        self.assertEqual([e["uid"] for e in log.entries if e["state"] == "pending"], [7])
        self.assertEqual(len(fake.find(fake.trash_name, "<INBOX-7@example.com>")), 2)   # nothing was added or removed

    def test_a_search_hit_whose_message_id_does_not_read_back_is_not_claimed(self) -> None:
        fake = FakeIMAP(gmail=True)
        original = fake._uid_fetch

        def lying(rest: str) -> Any:
            status, data = original(rest)
            return status, [d.replace(b"INBOX-", b"STRANGER-") if isinstance(d, bytes) else
                            (d[0], d[1].replace(b"INBOX-", b"STRANGER-")) for d in data]

        fake._uid_fetch = lambda rest: lying(rest) if "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])" in rest \
            else original(rest)   # type: ignore[assignment]
        _session, log, result, _a = self.run_it(fake, 5, "all")
        self.assertEqual((result.done, result.skipped), (0, 5))
        self.assertEqual({e["state"] for e in log.entries}, {"pending"})
        self.assertFalse([e for e in log.entries if "to_uid" in e])

    def test_an_unreadable_trash_leaves_everything_as_it_was(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.fail_when = lambda line: ("NO", [b"nope"]) if line.startswith("EXAMINE") and "Trash" in line else None
        _session, log, result, _a = self.run_it(fake, 5, "all")
        self.assertEqual((result.done, result.skipped), (0, 5))
        self.assertEqual({e["state"] for e in log.entries}, {"pending"})
        self.assertEqual(cmds(fake, "UID SEARCH"), [])

    def test_messages_without_a_message_id_are_never_searched_for(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 2)
        blank = fake.add_message(message_id="")
        actions.append(TrashAction(blank.uid, "INBOX", "news@example.com", "Hello", "newsletter", "", INBOX_VALIDITY))
        fake.copy_then_no = "all"
        session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped), (2, 1))
        self.assertEqual(len(cmds(fake, "UID SEARCH")), 2)
        self.assertEqual([e["uid"] for e in log.entries if e["state"] == "pending"], [3])
        self.assertEqual(session.skip_reasons[0][0], "INBOX UID 3")

    def test_a_message_that_became_protected_is_skipped_without_a_search(self) -> None:
        fake = FakeIMAP(gmail=True)

        def hook(line: str) -> Any:
            if line.startswith("UID COPY 1:50"):
                fake.message("INBOX", 1).flags.add("\\Flagged")   # starred just before the server acts
            return None

        fake.fail_when = hook
        session, log, result, _a = self.run_it(fake, 50, "all_but_first")
        self.assertEqual((result.done, result.skipped), (49, 1))
        self.assertIn("protected", session.skip_reasons[0][1])
        searches = cmds(fake, "UID SEARCH")
        self.assertEqual(len(searches), 49)
        self.assertFalse([c for c in searches if "INBOX-1@" in c])
        self.assertEqual(fake.uids("INBOX"), [1])   # still where it was, starred
        self.assertEqual(ids_in(fake, fake.trash_name).count("<INBOX-1@example.com>"), 0)
        self.assertEqual([e["uid"] for e in log.entries], list(range(2, 51)))   # no entry for the protected one

    def test_a_message_gone_before_any_command_is_never_searched_for(self) -> None:
        # nothing of ours was sent for it, so it cannot have been moved by us (the user may have trashed it)
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 10)
        fake.folders["INBOX"].remove(fake.message("INBOX", 3))
        fake.add_message(fake.trash_name, message_id="<INBOX-3@example.com>")   # the user trashed it themselves
        session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.skipped), (9, 1))
        # (the only search is the one proof that the nine moved messages left the folder, not one for message 3)
        self.assertEqual(cmds(fake, "UID SEARCH"), ["UID SEARCH UID 1:2,4:10"])
        self.assertNotIn(3, [e["uid"] for e in log.entries])
        self.assertEqual(result.notes, [])

    def test_a_dropped_connection_during_the_search_keeps_the_pending_entries_and_raises(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID SEARCH") else None
        actions = bulk(fake, 5)
        fake.copy_then_no = "all"
        log = self.new_log()
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).apply_trash(actions, log)
        self.assertEqual([e["state"] for e in UndoLog.load(log.path).entries], ["pending"] * 5)

    def test_labels_moved_into_folders_are_recognised_the_same_way(self) -> None:
        fake = FakeIMAP(move=True)
        uids = [fake.add_message().uid for _ in range(60)]
        fake.copy_then_no = "all_but_first"
        session, log, result = self.apply(fake, label_actions(uids), labels=True)
        self.assertEqual((result.done, result.skipped, result.failed), (60, 0, []))
        self.assertEqual(len(fake.folders["Bot/Newsletters"]), 60)
        self.assertEqual(fake.uids("INBOX"), [])
        saved = UndoLog.load(log.path).entries
        self.assertEqual({e["state"] for e in saved}, {"done"})
        self.assertTrue(all(e["to_folder"] == "Bot/Newsletters" and "to_uid" in e for e in saved))
        self.assertIn("had already been moved", result.notes[0])
        # every search is either a destination lookup by Message-ID or the proof search in the source folder
        self.assertTrue(all(c.startswith('UID SEARCH HEADER Message-ID') or c in source_checks(fake.commands)
                            for c in cmds(fake, "UID SEARCH")))
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (60, []))
        self.assertEqual(len(fake.uids("INBOX")), 60)

    def test_gmail_labels_applied_before_the_error_are_simply_applied_again(self) -> None:
        # a label does not move the message, so it is still found and the redo is harmless: no search needed
        fake = FakeIMAP(gmail=True)
        uids = [fake.add_message().uid for _ in range(5)]

        def hook(line: str) -> Any:
            if line.startswith("UID STORE 1:5 "):
                fake._uid_store(line[len("UID STORE "):])
                return "NO", [b"[SERVERBUG] done, but I say it was not"]
            return None

        fake.fail_when = hook
        _session, log, result = self.apply(fake, label_actions(uids), labels=True)
        self.assertEqual((result.done, result.skipped, result.failed), (5, 0, []))
        self.assertEqual(cmds(fake, "UID SEARCH"), [])
        self.assertEqual({e["state"] for e in log.entries}, {"done"})
        self.assertTrue(all("Bot/Newsletters" in m.labels for m in fake.folders["INBOX"]))
        self.assertEqual(result.notes, [])


class CopyUidTests(BatchCase):
    def test_pairing_follows_the_sets_position_by_position(self) -> None:
        fake = FakeIMAP(move=True)
        session = self.sign_in(fake)
        fake._untagged["COPYUID"] = [b"1 304,319:320 3956:3958"]
        self.assertEqual(session._copyuid_map(), {304: (1, 3956), 319: (1, 3957), 320: (1, 3958)})
        self.assertEqual(session._copyuid_map(), {})   # read once: imaplib forgets it, so does the fake

    def test_end_to_end_pairing_with_gaps(self) -> None:
        fake = FakeIMAP(move=True)
        for _ in range(320):
            fake.add_message()
        fake._next_uid["Trash"] = 3955
        actions = [TrashAction(u, "INBOX", "n@example.com", "s", "newsletter",
                               message_id(fake.message("INBOX", u)), fake.uidvalidity["INBOX"]) for u in (304, 319, 320)]
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 3)
        self.assertIn('UID MOVE 304,319:320 "Trash"', fake.commands)
        self.assertEqual([(e["uid"], e["to_uid"]) for e in log.entries], [(304, 3956), (319, 3957), (320, 3958)])
        self.assertEqual(result.notes, [])
        for entry in log.entries:   # and what was recorded really is the same message
            self.assertEqual(message_id(fake.message("Trash", entry["to_uid"])), entry["message_id"])

    def test_several_copyuid_answers_are_combined(self) -> None:
        fake = FakeIMAP(move=True)
        session = self.sign_in(fake)
        fake._untagged["COPYUID"] = [b"1 1:2 11:12", b"1 5 15"]
        self.assertEqual(session._copyuid_map(), {1: (1, 11), 2: (1, 12), 5: (1, 15)})

    def test_garbled_answers_are_ignored(self) -> None:
        fake = FakeIMAP(move=True)
        session = self.sign_in(fake)
        for text in (b"", b"1", b"1 1,2", b"x 1 2", b"1 1:* 2:3", b"1 1,2 5", b"1 a b", b"1 1 2 3", b"\xff\xfe"):
            with self.subTest(text):
                fake._untagged["COPYUID"] = [text]
                self.assertEqual(session._copyuid_map(), {})

    def test_a_source_answered_two_different_ways_is_not_trusted(self) -> None:
        fake = FakeIMAP(move=True)
        session = self.sign_in(fake)
        fake._untagged["COPYUID"] = [b"1 1:2 11:12", b"1 2 99"]
        self.assertEqual(session._copyuid_map(), {1: (1, 11)})

    def test_a_deliberately_wrong_mapping_is_detected_and_nothing_is_recorded(self) -> None:
        for kind, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True})):
            with self.subTest(kind):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 6)
                fake.copyuid_filter = lambda v, src, dst: "%d %s %s" % (
                    v, ",".join(map(str, src)), ",".join(map(str, reversed(dst))))   # right numbers, wrong order
                _session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.failed), (6, []))   # the move itself is not a failure
                self.assertEqual({e["state"] for e in log.entries}, {"done"})
                self.assertFalse([e for e in log.entries if "to_uid" in e or "to_uidvalidity" in e])
                self.assertEqual(len(result.notes), 1)
                self.assertIn("did not check out", result.notes[0])
                # Undo falls back to the Message-ID search (each is unique in Trash) and restores everything
                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, undone.skipped, undone.failed), (6, 0, []))
                self.assertEqual(len(fake.uids("INBOX")), 6)
                self.assertEqual(fake.uids(fake.trash_name), [])

    def test_a_mapping_that_is_only_partly_wrong_records_only_the_right_ones(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 4)
        fake.copyuid_filter = lambda v, src, dst: "%d %s %s" % (v, ",".join(map(str, src)),
                                                                ",".join(map(str, [dst[0], dst[2], dst[1], dst[3]])))
        _session, log, result = self.apply(fake, actions)
        self.assertEqual([e.get("to_uid") for e in log.entries], [1, None, None, 4])
        self.assertEqual(len(result.notes), 1)

    def test_a_missing_copyuid_is_a_note_not_a_failure(self) -> None:
        for kind, kwargs in (("gmail", {"gmail": True}), ("move", {"move": True})):
            for how in ("no uidplus code", "filter returns none"):
                with self.subTest(kind=kind, how=how):
                    fake = FakeIMAP(**kwargs)
                    actions = bulk(fake, 3)
                    if how == "no uidplus code":
                        fake.report_copyuid = False
                    else:
                        fake.copyuid_filter = lambda v, src, dst: None
                    _session, log, result = self.apply(fake, actions)
                    self.assertEqual((result.done, result.failed), (3, []))
                    self.assertFalse([e for e in log.entries if "to_uid" in e])
                    self.assertEqual(len(result.notes), 1)
                    self.assertIn("did not say where", result.notes[0])
                    undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                    self.assertEqual((undone.done, undone.failed), (3, []))

    def test_garbled_codes_from_the_fake_server_record_nothing(self) -> None:
        for text in ("garbage", "1 1:3 11:12", "x 1,2,3 11,12,13", "1 1:* 11:13"):
            with self.subTest(text):
                fake = FakeIMAP(move=True)
                actions = bulk(fake, 3)
                fake.copyuid_filter = lambda v, src, dst, text=text: text
                _session, log, result = self.apply(fake, actions)
                self.assertEqual((result.done, result.failed), (3, []))
                self.assertFalse([e for e in log.entries if "to_uid" in e])

    def test_a_destination_uidvalidity_that_differs_from_trash_is_not_trusted(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 3)
        fake.copyuid_filter = lambda v, src, dst: "%d %s %s" % (v + 5, ",".join(map(str, src)), ",".join(map(str, dst)))
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 3)
        self.assertFalse([e for e in log.entries if "to_uid" in e])
        self.assertEqual(len(result.notes), 1)

    def test_messages_that_cannot_be_told_apart_are_not_mapped(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = [TrashAction(u, "INBOX", "n@example.com", "s", "newsletter", "<same@example.com>", INBOX_VALIDITY)
                   for u in (1, 2)]
        for _ in range(2):
            fake.add_message(message_id="<same@example.com>")
        fake.add_message(message_id="")
        actions.append(TrashAction(3, "INBOX", "n@example.com", "s", "newsletter", "", INBOX_VALIDITY))
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 3)
        self.assertFalse([e for e in log.entries if "to_uid" in e])   # same Message-ID twice, and none at all

    def test_when_the_trash_cannot_be_read_the_moves_still_count_and_nothing_is_recorded(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 5)
        fake.fail_when = lambda line: ("NO", [b"nope"]) if line.startswith("EXAMINE") and "Trash" in line else None
        _session, log, result = self.apply(fake, actions)
        self.assertEqual((result.done, result.failed), (5, []))
        self.assertFalse([e for e in log.entries if "to_uid" in e])
        self.assertEqual(len(result.notes), 1)

    def test_only_a_matching_message_id_is_ever_recorded(self) -> None:
        # a hostile server whose Trash holds different messages at the numbers it names
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 3)
        original = fake._uid_fetch

        def lying(rest: str) -> Any:
            status, data = original(rest)
            return status, [d.replace(b"INBOX-", b"STRANGER-") if isinstance(d, bytes) else
                            (d[0], d[1].replace(b"INBOX-", b"STRANGER-")) for d in data]

        fake._uid_fetch = lambda rest: lying(rest) if "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])" in rest \
            else original(rest)   # type: ignore[assignment]
        _session, log, result = self.apply(fake, actions)
        self.assertEqual(result.done, 3)
        self.assertFalse([e for e in log.entries if "to_uid" in e])


# ---------------------------------------------------------------- undo in batches

class BatchedUndoTests(BatchCase):
    def test_120_gmail_trash_entries_come_back_with_a_handful_of_commands(self) -> None:
        fake = FakeIMAP(gmail=True)
        actions = bulk(fake, 120)
        _session, log, _result = self.apply(fake, actions)
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (120, 0, []))
        after = fake.commands[before:]
        self.assertEqual(len(cmds(fake, "UID COPY", before)), 3)
        self.assertEqual(len(cmds(fake, "UID STORE", before)), 3)
        self.assertEqual(len(check_fetches(after)), 3)
        self.assertFalse([c for c in after if c.startswith("UID SEARCH")])
        self.assertLess(len(after), 20)
        self.assertTrue(all(c.endswith("-X-GM-LABELS (\\Trash)") for c in cmds(fake, "UID STORE", before)))
        self.assertTrue(all(c.endswith('"INBOX"') for c in cmds(fake, "UID COPY", before)))
        self.assertEqual((len(fake.uids("INBOX")), fake.uids(TRASH)), (120, []))
        self.assert_nothing_destructive(fake)
        self.assertTrue(UndoLog.load(log.path).undone)

    def test_trash_undo_on_a_move_server_uses_three_moves(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 120)
        _session, log, _result = self.apply(fake, actions)
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (120, []))
        # newest entries first, so the batches of 50 are counted from the end: 71..120, 21..70, 1..20
        self.assertEqual([c.split(" ")[2] for c in cmds(fake, "UID MOVE", before)], ["71:120", "21:70", "1:20"])
        self.assertLess(len(fake.commands) - before, 20)
        self.assertEqual((len(fake.uids("INBOX")), fake.uids("Trash")), (120, []))

    def test_gmail_label_undo_is_one_store_per_label_and_batch(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(120):
            fake.add_message(labels=["\\Inbox"])
        _session, log, _result = self.apply(fake, label_actions(list(range(1, 121))), labels=True)
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (120, []))
        # newest entries first, so the batches of 50 are counted from the end
        self.assertEqual(cmds(fake, "UID STORE", before), ['UID STORE 71:120 -X-GM-LABELS ("Bot/Newsletters")',
                                                           'UID STORE 21:70 -X-GM-LABELS ("Bot/Newsletters")',
                                                           'UID STORE 1:20 -X-GM-LABELS ("Bot/Newsletters")'])
        self.assertTrue(all(m.labels == {"\\Inbox"} for m in fake.folders["INBOX"]))
        self.assertLess(len(fake.commands) - before, 20)

    def test_label_undo_with_two_labels_makes_a_store_for_each(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(4):
            fake.add_message()
        _session, log, _result = self.apply(fake, label_actions([1, 2], "Bot/A") + label_actions([3, 4], "Bot/B"),
                                            labels=True)
        before = len(fake.commands)
        self.assertEqual(self.sign_in(fake).undo(UndoLog.load(log.path)).done, 4)
        self.assertEqual(sorted(cmds(fake, "UID STORE", before)),
                         ['UID STORE 1:2 -X-GM-LABELS ("Bot/A")', 'UID STORE 3:4 -X-GM-LABELS ("Bot/B")'])

    def test_label_by_move_is_moved_back_in_batches(self) -> None:
        fake = FakeIMAP(move=True)
        for _ in range(60):
            fake.add_message()
        _session, log, _result = self.apply(fake, label_actions(list(range(1, 61)), "Bot/Receipts"), labels=True)
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (60, []))
        self.assertEqual(len(cmds(fake, "UID MOVE", before)), 2)
        self.assertEqual((len(fake.uids("INBOX")), fake.folders["Bot/Receipts"]), (60, []))

    def test_undo_after_a_run_whose_mapping_was_not_trusted_still_works_and_is_reported_as_ambiguous_if_it_is(self) -> None:
        fake = FakeIMAP(move=True)
        actions = bulk(fake, 5)
        fake.report_copyuid = False
        _session, log, _result = self.apply(fake, actions)
        fake.add_message("Trash", message_id=message_id(fake.message("Trash", 2)))   # a second copy of #2's id
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, len(undone.failed)), (4, 1))
        self.assertIn("ambiguous", undone.failed[0][1])
        self.assertEqual(len(fake.uids("INBOX")), 4)
        self.assertEqual(len(fake.uids("Trash")), 2)   # the ambiguous pair was left alone
        self.assertFalse(UndoLog.load(log.path).undone)

    def test_a_number_that_now_holds_a_different_message_is_left_alone_while_its_batch_mates_return(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 5)
                _session, log, _result = self.apply(fake, actions)
                trash = fake.trash_name
                stranger = fake.message(trash, 3)
                stranger.headers = stranger.headers.replace(b"<INBOX-3@", b"<stranger@")
                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, len(undone.failed)), (4, 1))
                self.assertIn("ambiguous", undone.failed[0][1])
                self.assertEqual(fake.uids(trash), [3])
                self.assertEqual(len(fake.uids("INBOX")), 4)

    def test_a_message_that_left_trash_is_skipped_and_the_rest_return(self) -> None:
        fake = FakeIMAP(move=True)
        _session, log, _result = self.apply(fake, bulk(fake, 5))
        fake.folders["Trash"].remove(fake.message("Trash", 2))   # emptied by hand
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.skipped, undone.failed), (4, 1, []))

    def test_a_renumbered_trash_falls_back_to_the_message_id_search(self) -> None:
        fake = FakeIMAP(move=True)
        _session, log, _result = self.apply(fake, bulk(fake, 5))
        fake.bump_uidvalidity("Trash")
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (5, []))
        self.assertEqual(len(cmds(fake, "UID SEARCH", before)), 5)   # the old, careful way: one search each

    def test_entries_of_different_trash_versions_are_not_mixed(self) -> None:
        fake = FakeIMAP(move=True)
        _session, log, _result = self.apply(fake, bulk(fake, 4))
        for entry in log.entries[:2]:
            entry["to_uidvalidity"] += 1   # as if the first two were made before a renumbering
        before = len(fake.commands)
        undone = self.sign_in(fake).undo(log)
        self.assertEqual((undone.done, undone.failed), (4, []))
        moves = cmds(fake, "UID MOVE", before)
        self.assertEqual(moves[0], 'UID MOVE 3:4 "INBOX"')   # the two whose version still matches go together
        self.assertEqual(len(moves), 3)                      # the other two one at a time, found by Message-ID

    def test_undo_of_a_killed_run_with_pending_entries(self) -> None:
        for kwargs in ({"gmail": True}, {"move": True}):
            with self.subTest(kwargs):
                fake = FakeIMAP(**kwargs)
                actions = bulk(fake, 8)
                fake.fail_when = lambda line: imaplib.IMAP4.abort("killed") \
                    if line.startswith(("UID COPY", "UID MOVE")) else None
                log = self.new_log()
                with self.assertRaises(ConnectionLost):
                    self.sign_in(fake).apply_trash(actions, log)
                self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"pending"})
                # first case: the command never reached the server, so nothing moved
                fake.fail_when = None
                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, undone.skipped, undone.failed), (0, 8, []))
                self.assertEqual(len(fake.uids("INBOX")), 8)
                # second case: it did reach the server and moved them, only the answer was lost
                fake2 = FakeIMAP(**kwargs)
                actions = bulk(fake2, 8)
                fake2.fail_when = lambda line: imaplib.IMAP4.abort("killed") \
                    if line.startswith(("UID COPY", "UID MOVE")) else None
                log2 = self.new_log()
                with self.assertRaises(ConnectionLost):
                    self.sign_in(fake2).apply_trash(actions, log2)
                fake2.fail_when = None
                fake2.select('"INBOX"')
                # what the server did before the line died
                fake2.uid("COPY" if fake2.gmail else "MOVE", "1:8", '"%s"' % fake2.trash_name)
                self.assertEqual(fake2.uids("INBOX"), [])
                undone = self.sign_in(fake2).undo(UndoLog.load(log2.path))
                self.assertEqual((undone.done, undone.failed), (8, []))
                self.assertEqual((len(fake2.uids("INBOX")), len(fake2.find("INBOX", "<INBOX-5@example.com>"))), (8, 1))

    def test_a_refused_batch_copy_in_undo_falls_back_message_by_message(self) -> None:
        fake = FakeIMAP(gmail=True)
        _session, log, _result = self.apply(fake, bulk(fake, 4))
        fake.fail_when = lambda line: ("NO", [b"busy"]) if re.match(r"UID COPY [^ ]*[,:][^ ]* ", line) else None
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (4, []))
        self.assertEqual(len(fake.uids("INBOX")), 4)

    def test_a_refused_label_removal_after_the_copies_does_not_copy_twice(self) -> None:
        fake = FakeIMAP(gmail=True)
        _session, log, _result = self.apply(fake, bulk(fake, 4))
        fake.fail_when = lambda line: ("NO", [b"busy"]) if re.match(r"UID STORE [^ ]*[,:][^ ]* -X-GM", line) else None
        undone = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((undone.done, undone.failed), (4, []))
        self.assertEqual(len(fake.uids("INBOX")), 4)   # one copy each, not two
        self.assertEqual(fake.uids(TRASH), [])

    def test_a_dropped_connection_during_undo_raises_and_leaves_the_log_unused(self) -> None:
        fake = FakeIMAP(gmail=True)
        _session, log, _result = self.apply(fake, bulk(fake, 4))
        fake.fail_when = lambda line: imaplib.IMAP4.abort("eof") if line.startswith("UID COPY") else None
        with self.assertRaises(ConnectionLost):
            self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertFalse(UndoLog.load(log.path).undone)

    def test_entries_without_a_message_id_or_with_damage_go_the_old_way(self) -> None:
        fake = FakeIMAP(move=True)
        message = fake.add_message("Trash", message_id="<ok@example.com>")
        log = self.new_log()
        log.add({"action": "trash", "uid": 1, "folder": "INBOX", "message_id": "<ok@example.com>", "to_folder": "Trash",
                 "to_uid": message.uid, "to_uidvalidity": fake.uidvalidity["Trash"], "state": "done"})
        log.add({"action": "trash", "uid": 2, "folder": "INBOX", "message_id": "", "to_folder": "Trash",
                 "to_uid": 99, "to_uidvalidity": fake.uidvalidity["Trash"], "state": "done"})
        log.add({"action": "trash", "uid": True, "folder": "INBOX", "message_id": "<x@example.com>",
                 "to_folder": "Trash", "to_uid": 5, "to_uidvalidity": 7})
        undone = self.sign_in(fake).undo(log)
        self.assertEqual((undone.done, undone.skipped, len(undone.failed)), (1, 1, 1))


# ---------------------------------------------------------------- the result's notes reach the user

class NotesTests(unittest.TestCase):
    def test_the_command_line_prints_the_notes_of_a_result(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._report_result_notes(ApplyResult(done=1, notes=["2 moved messages: unverified (" + PASSWORD + ")"]),
                                     [PASSWORD])
        self.assertIn("note: 2 moved messages: unverified", out.getvalue())
        self.assertNotIn(PASSWORD, out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._report_result_notes(ApplyResult(done=1), [])
        self.assertEqual(out.getvalue(), "")

    def test_an_apply_result_still_has_its_old_fields_and_defaults(self) -> None:
        result = ApplyResult()
        self.assertEqual((result.done, result.skipped, result.failed, result.notes), (0, 0, [], []))
        self.assertIsNot(ApplyResult().notes, result.notes)


if __name__ == "__main__":
    unittest.main()
