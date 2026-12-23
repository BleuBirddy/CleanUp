# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cleanup.mail_imap, run against FakeIMAP. No network, no real mailbox."""
from __future__ import annotations

import imaplib
import logging
import re
import ssl
import tempfile
import traceback
import unittest
from pathlib import Path
from typing import Any, List, Optional
from unittest import mock

from cleanup import mail_imap
from cleanup.mail_imap import MailError, MailSession
from cleanup.models import Credentials, LabelAction, Rules, TrashAction
from cleanup.undo import UndoLog

from tests.fake_imap import PASSWORD, FakeIMAP

HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID)]"
MUTATING = ("UID STORE", "UID COPY", "UID MOVE", "UID EXPUNGE", "CREATE ", "EXPUNGE", "CLOSE")


def creds(password: str = PASSWORD) -> Credentials:
    return Credentials(host="imap.example.com", username="user@example.com", password=password)


def message_id(message: Any) -> str:
    return re.search(rb"Message-ID: (\S+)", message.headers).group(1).decode()


# FakeIMAP numbers its folders 1000, 1001, ...: INBOX is always the first, so 1000 is the
# UIDVALIDITY a scan of INBOX would have recorded.
INBOX_VALIDITY = 1000


def trash_action(message: Any, folder: str = "INBOX", with_id: bool = True,
                 uidvalidity: int = INBOX_VALIDITY) -> TrashAction:
    return TrashAction(message.uid, folder, "news@example.com", "Hello", "newsletter",
                       message_id(message) if with_id else "", uidvalidity)


def label_action(uid: int, label: str = "Bot/Newsletters", folder: str = "INBOX",
                 uidvalidity: int = INBOX_VALIDITY) -> LabelAction:
    return LabelAction(uid, folder, label, "news@example.com", "Hello", uidvalidity)


def is_mutation(line: str) -> bool:
    return line.startswith(MUTATING)


def names_uid(line: str, uid: int) -> bool:
    """True if a UID COPY / MOVE / STORE command line names `uid`, alone or inside a set like 1,3:5."""
    match = re.match(r"UID (?:STORE|MOVE|COPY) (\S+) ", line)
    if not match:
        return False
    for part in match.group(1).split(","):
        low, _colon, high = part.partition(":")
        if int(low) <= uid <= int(high or low):
            return True
    return False


# The scenarios of UndoLogAndFailureTests whose changes go out as one command per batch. Servers with only
# COPY + UID EXPUNGE (no MOVE) are still handled one message at a time.
BATCHED = ("gmail label", "gmail trash", "generic trash, move")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class MailTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        capture = _Capture()
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old_level)
        self.addCleanup(root.removeHandler, capture)
        self.captured = capture

    def new_log(self) -> UndoLog:
        return UndoLog("mail", self.dir / "undo")

    def sign_in(self, fake: FakeIMAP) -> MailSession:
        return MailSession.connect(creds(), factory=lambda host, port, timeout: fake)

    def assert_nothing_destructive(self, fake: FakeIMAP) -> None:
        for line in fake.commands:
            self.assertFalse(line.startswith(("EXPUNGE", "UID EXPUNGE", "CLOSE")), line)
            self.assertNotIn("Deleted", line)

    def trash_selected(self, fake: FakeIMAP, commands: Optional[List[str]] = None) -> List[str]:
        needle = '"%s"' % fake.trash_name
        return [c for c in (fake.commands if commands is None else commands)
                if c.startswith(("SELECT ", "EXAMINE ")) and needle in c]

    def assert_no_password(self, error: BaseException) -> None:
        trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        for text in (str(error), repr(error), repr(error.args), trace):
            self.assertNotIn(PASSWORD, text)
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)  # the original exception text could hold the password


# ---------------------------------------------------------------- the fake itself

class FakeBehaviourTests(MailTestCase):
    """The safety tests below only mean something if the fake is as strict as a real server."""

    def ready(self, **kwargs: Any) -> FakeIMAP:
        fake = FakeIMAP(**kwargs)
        fake.login("user@example.com", PASSWORD)
        return fake

    def test_unquoted_name_with_a_space_is_a_bad_command(self) -> None:
        fake = self.ready()
        with self.assertRaises(imaplib.IMAP4.error):
            fake.select("My Folder")

    def test_missing_folder_raises_like_imaplib(self) -> None:
        with self.assertRaises(imaplib.IMAP4.error):
            self.ready().select('"Nope"')

    def test_close_really_expunges_deleted_mail(self) -> None:
        fake = self.ready()
        fake.add_message(flags=["\\Deleted"])
        fake.select('"INBOX"')
        fake.close()
        self.assertEqual(fake.uids("INBOX"), [])

    def test_plain_body_fetch_marks_mail_read_but_peek_does_not(self) -> None:
        fake = self.ready()
        fake.add_message()
        fake.select('"INBOX"')
        fake.uid("FETCH", "1", "(BODY.PEEK[])")
        self.assertEqual(fake.message("INBOX", 1).flags, set())
        fake.uid("FETCH", "1", "(BODY[])")
        self.assertEqual(fake.message("INBOX", 1).flags, {"\\Seen"})
        self.assertEqual(len(fake.body_fetches), 2)

    def test_read_only_folder_refuses_store(self) -> None:
        fake = self.ready()
        fake.add_message()
        fake.select('"INBOX"', readonly=True)
        status, _data = fake.uid("STORE", "1", "+FLAGS", "(\\Seen)")
        self.assertEqual(status, "NO")

    def test_move_and_uid_expunge_need_their_capability(self) -> None:
        fake = self.ready(move=False, uidplus=False)
        fake.add_message()
        fake.select('"INBOX"')
        with self.assertRaises(imaplib.IMAP4.error):
            fake.uid("MOVE", "1", '"Trash"')
        with self.assertRaises(imaplib.IMAP4.error):
            fake.uid("EXPUNGE", "1")

    def test_uid_expunge_removes_only_the_named_deleted_message(self) -> None:
        fake = self.ready()
        fake.add_message(flags=["\\Deleted"])
        fake.add_message(flags=["\\Deleted"])
        fake.select('"INBOX"')
        fake.uid("EXPUNGE", "2")
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_login_records_no_password(self) -> None:
        fake = self.ready()
        self.assertNotIn(PASSWORD, "\n".join(fake.commands))


# ---------------------------------------------------------------- connecting

class ConnectTests(MailTestCase):
    def test_connect_passes_host_port_and_timeout(self) -> None:
        seen = []
        fake = FakeIMAP()

        def factory(host: str, port: int, timeout: float) -> FakeIMAP:
            seen.append((host, port, timeout))
            return fake

        MailSession.connect(creds(), factory=factory, timeout=12.5)
        self.assertEqual(seen, [("imap.example.com", 993, 12.5)])
        self.assertEqual(fake.state, "AUTH")

    def test_default_connection_checks_the_server_certificate(self) -> None:
        with mock.patch.object(imaplib, "IMAP4_SSL") as imap_ssl:
            imap_ssl.return_value = FakeIMAP()
            MailSession.connect(creds())
        context = imap_ssl.call_args.kwargs["ssl_context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_wrong_password_gives_a_plain_error_without_the_password(self) -> None:
        fake = FakeIMAP(password="some-other-password")
        with self.assertRaises(MailError) as caught:
            self.sign_in(fake)
        self.assertIn("Sign-in failed", str(caught.exception))
        self.assert_no_password(caught.exception)
        self.assertTrue(fake.logged_out)

    def test_failed_sign_in_with_spaces_in_the_password_hints_at_removing_them(self) -> None:
        for password, expect_hint in (("abcd efgh ijkl mnop", True), ("abcdefghijklmnop", False)):
            with self.subTest(password_has_spaces=expect_hint):
                fake = FakeIMAP(password="some-other-password")
                with self.assertRaises(MailError) as caught:
                    MailSession.connect(creds(password), factory=lambda host, port, timeout: fake)
                text = str(caught.exception)
                self.assertEqual("try it without them" in text, expect_hint)
                self.assertNotIn(password, text)
                for part in password.split():
                    self.assertNotIn(part, text)

    def test_server_that_echoes_the_password_is_scrubbed(self) -> None:
        fake = FakeIMAP(password="some-other-password", echo_password_in_errors=True)  # the reply repeats what we sent
        with self.assertRaises(MailError) as caught:
            self.sign_in(fake)
        self.assertIn("***", str(caught.exception))
        self.assert_no_password(caught.exception)

    def test_connection_failure_with_the_password_in_its_text_is_scrubbed(self) -> None:
        def factory(host: str, port: int, timeout: float) -> Any:
            raise OSError("could not reach %s using %s" % (host, PASSWORD))

        with self.assertRaises(MailError) as caught:
            MailSession.connect(creds(), factory=factory)
        self.assertIn("Could not connect", str(caught.exception))
        self.assert_no_password(caught.exception)

    def test_connection_dropping_during_sign_in_is_a_mail_error(self) -> None:
        fake = FakeIMAP()
        fake.fail_when = lambda line: OSError("reset by peer, password was %s" % PASSWORD) \
            if line == "LOGIN" else None
        with self.assertRaises(MailError) as caught:
            self.sign_in(fake)
        self.assert_no_password(caught.exception)

    def test_password_appears_in_no_log_line_or_command(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        session = self.sign_in(fake)
        session.scan(Rules())
        session.apply_labels([label_action(1)], self.new_log())
        session.close()
        self.assertNotIn(PASSWORD, "\n".join(fake.commands))
        self.assertNotIn(PASSWORD, "\n".join(self.captured.lines))

    def test_errors_during_a_session_are_scrubbed(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        session = self.sign_in(fake)
        fake.fail_when = lambda line: imaplib.IMAP4.error(
            b"denied, the secret %s was rejected" % PASSWORD.encode()) if line.startswith("UID STORE") else None
        result = session.apply_labels([label_action(1)], self.new_log())
        self.assertEqual(len(result.failed), 1)
        self.assertIn("***", result.failed[0][1])
        self.assertNotIn(PASSWORD, repr(result))

    def test_is_gmail_follows_the_capability_list(self) -> None:
        self.assertTrue(self.sign_in(FakeIMAP(gmail=True)).is_gmail)
        self.assertFalse(self.sign_in(FakeIMAP()).is_gmail)

    def test_close_logs_out_never_sends_close_and_ignores_errors(self) -> None:
        fake = FakeIMAP()
        fake.add_message(flags=["\\Deleted"])  # a message some other program flagged
        session = self.sign_in(fake)
        session.scan(Rules())
        session.apply_labels([label_action(1)], self.new_log())
        session.close()
        self.assertTrue(fake.logged_out)
        self.assertNotIn("CLOSE", fake.commands)

        broken = FakeIMAP()
        session = self.sign_in(broken)
        broken.fail_when = lambda line: OSError("already gone") if line == "LOGOUT" else None
        session.close()  # must not raise


# ---------------------------------------------------------------- names and quoting

class QuotingTests(MailTestCase):
    def test_gmail_label_with_quote_backslash_and_space(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        label = 'Bot/My "Best" \\ Label'
        session = self.sign_in(fake)
        result = session.apply_labels([label_action(1, label)], self.new_log())
        self.assertEqual(result.done, 1)
        self.assertIn('UID STORE 1 +X-GM-LABELS ("Bot/My \\"Best\\" \\\\ Label")', fake.commands)
        self.assertEqual(fake.message("INBOX", 1).labels, {label})  # the server read it back unchanged

    def test_folder_names_with_space_and_quote_on_a_generic_server(self) -> None:
        fake = FakeIMAP()
        fake.add_message()
        label = 'Bot/My "Quoted" Label'
        log = self.new_log()
        session = self.sign_in(fake)
        self.assertEqual(session.apply_labels([label_action(1, label)], log).done, 1)
        self.assertIn('CREATE "Bot/My \\"Quoted\\" Label"', fake.commands)
        self.assertEqual(len(fake.uids(label)), 1)
        self.assertEqual(session.undo(log).done, 1)
        self.assertEqual(len(fake.uids("INBOX")), 1)

    def test_scan_folder_with_a_space(self) -> None:
        fake = FakeIMAP()
        fake.add_folder("Old Mail")
        fake.add_message("Old Mail")
        found = self.sign_in(fake).scan(Rules(scan_folder="Old Mail"))
        self.assertEqual(len(found), 1)
        self.assertIn('EXAMINE "Old Mail"', fake.commands)

    def test_control_characters_are_refused_and_never_sent(self) -> None:
        for bad in ("Bot/evil\r\nA1 DELETE INBOX", "Bot/tab\there", "Bot/nul\x00", "Bot/bell\x07", "Bot/del\x7f"):
            for gmail in (True, False):
                with self.subTest(label=repr(bad), gmail=gmail):
                    fake = FakeIMAP(gmail=gmail)
                    fake.add_message()
                    result = self.sign_in(fake).apply_labels([label_action(1, bad)], self.new_log())
                    self.assertEqual((result.done, len(result.failed)), (0, 1))
                    self.assertFalse([c for c in fake.commands if is_mutation(c)])
                    for line in fake.commands:
                        self.assertNotIn("DELETE", line)
                        self.assertNotRegex(line, r"[\x00-\x1f\x7f]")

    def test_empty_label_is_refused(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        result = self.sign_in(fake).apply_labels([label_action(1, "")], self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))

    def test_scan_folder_with_a_line_break_is_refused_before_anything_is_sent(self) -> None:
        fake = FakeIMAP()
        session = self.sign_in(fake)
        with self.assertRaises(MailError):
            session.scan(Rules(scan_folder='INBOX\r\nA1 DELETE "INBOX"'))
        self.assertFalse([c for c in fake.commands if c.startswith(("SELECT", "EXAMINE"))])
        self.assertFalse([c for c in fake.commands if "DELETE" in c])

    def test_trash_action_from_a_folder_with_a_control_character_fails_safely(self) -> None:
        fake = FakeIMAP()
        fake.add_message()
        action = TrashAction(1, "INBOX\r\nX", "a@example.com", "s", "newsletter", "<m@example.com>",
                             INBOX_VALIDITY)
        with self.assertRaises(MailError):  # the whole apply is refused before anything is sent
            self.sign_in(fake).apply_trash([action], self.new_log())
        self.assertFalse([c for c in fake.commands if is_mutation(c) or c.startswith("UID")])

    def test_non_ascii_names_use_modified_utf7(self) -> None:
        fake = FakeIMAP()
        fake.add_folder("Entw&APw-rfe")  # Entwürfe
        fake.add_message("Entw&APw-rfe")
        found = self.sign_in(fake).scan(Rules(scan_folder="Entwürfe"))
        self.assertIn('EXAMINE "Entw&APw-rfe"', fake.commands)
        self.assertEqual([m.folder for m in found], ["Entwürfe"])

    def test_utf7_vector_and_ampersand(self) -> None:
        # Vector from RFC 3501 section 5.1.3 (quoted from memory; it also matches a direct computation).
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        session = self.sign_in(fake)
        session.apply_labels([label_action(1, "~peter/mail/台北/日本語"), label_action(1, "Bot/R&D")], self.new_log())
        self.assertIn('UID STORE 1 +X-GM-LABELS ("~peter/mail/&U,BTFw-/&ZeVnLIqe-")', fake.commands)
        self.assertIn('UID STORE 1 +X-GM-LABELS ("Bot/R&-D")', fake.commands)

    def test_hierarchy_separator_of_the_server_is_used_for_label_folders(self) -> None:
        fake = FakeIMAP(delimiter=".")
        fake.add_message()
        log = self.new_log()
        result = self.sign_in(fake).apply_labels([label_action(1, "Bot/Receipts")], log)
        self.assertEqual(result.done, 1)
        self.assertEqual(log.entries[0]["to_folder"], "Bot.Receipts")
        self.assertEqual(len(fake.uids("Bot.Receipts")), 1)


# ---------------------------------------------------------------- trash folder discovery

class TrashDiscoveryTests(MailTestCase):
    def test_found_by_attribute_for_a_non_english_name(self) -> None:
        for literal in (False, True):
            with self.subTest(literal_list=literal):
                fake = FakeIMAP(trash="Gel&APY-schte Elemente", literal_list=literal)  # Gelöschte Elemente
                fake.add_folder("Trash")  # a decoy: right English name, but no \Trash attribute
                self.assertEqual(self.sign_in(fake).trash_folder, "Gelöschte Elemente")

    def test_result_is_cached(self) -> None:
        fake = FakeIMAP()
        session = self.sign_in(fake)
        self.assertEqual((session.trash_folder, session.trash_folder), ("Trash", "Trash"))
        self.assertEqual(len([c for c in fake.commands if c.startswith("LIST")]), 1)

    def test_gmail_falls_back_to_the_standard_name(self) -> None:
        fake = FakeIMAP(gmail=True, trash_attribute=False)
        self.assertEqual(self.sign_in(fake).trash_folder, "[Gmail]/Trash")

    def test_gmail_uses_the_attribute_when_the_name_is_localised(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.folders["[Google Mail]/Papierkorb"] = fake.folders.pop("[Gmail]/Trash")
        fake.attributes["[Google Mail]/Papierkorb"] = fake.attributes.pop("[Gmail]/Trash")
        self.assertEqual(self.sign_in(fake).trash_folder, "[Google Mail]/Papierkorb")

    def test_other_servers_without_the_attribute_get_an_error(self) -> None:
        fake = FakeIMAP(trash_attribute=False)
        with self.assertRaisesRegex(MailError, "no Trash folder found"):
            self.sign_in(fake).trash_folder

    def test_trashing_without_a_trash_folder_changes_nothing(self) -> None:
        fake = FakeIMAP(trash_attribute=False)
        message = fake.add_message()
        with self.assertRaises(MailError):
            self.sign_in(fake).apply_trash([trash_action(message)], self.new_log())
        self.assertFalse([c for c in fake.commands if is_mutation(c)])
        self.assertEqual(fake.uids("INBOX"), [1])


# ---------------------------------------------------------------- scan

class ScanTests(MailTestCase):
    def fill_gmail(self) -> FakeIMAP:
        fake = FakeIMAP(gmail=True)
        fake.add_message(from_="News <News@Example.com>", subject="Weekly", flags=["\\Seen"], size=4321,
                         labels=["\\Important", "Bot/Receipts", "Caf&AOk-"], unsubscribe="<mailto:u@example.com>",
                         message_id="<one@example.com>")
        fake.add_message(from_="deals@example.org", subject="Sale", promotion=True, flags=["\\Flagged"],
                         message_id="<two@example.com>")
        return fake

    def test_scan_is_read_only_and_never_reads_a_body(self) -> None:
        fake = self.fill_gmail()
        before = {m.uid: set(m.flags) for m in fake.folders["INBOX"]}
        session = self.sign_in(fake)
        session.scan(Rules())
        self.assertIn('EXAMINE "INBOX"', fake.commands)
        self.assertFalse([c for c in fake.commands if c.startswith("SELECT")])
        fetches = [c for c in fake.commands if c.startswith("UID FETCH")]
        self.assertTrue(fetches)
        for line in fetches:
            self.assertIn(HEADER_FIELDS, line)
            self.assertEqual(re.findall(r"BODY[^ ]*\[", line), ["BODY.PEEK["])
        self.assertEqual(fake.body_fetches, [])
        self.assertEqual({m.uid: set(m.flags) for m in fake.folders["INBOX"]}, before)  # nothing marked read
        allowed = ("LOGIN", "CAPABILITY", "EXAMINE", "UID SEARCH", "UID FETCH")
        for line in fake.commands:
            self.assertTrue(line.startswith(allowed), line)

    def test_gmail_scan_result(self) -> None:
        found = self.sign_in(self.fill_gmail()).scan(Rules())
        first, second = found
        self.assertEqual((first.uid, first.folder, first.from_addr, first.from_domain, first.subject),
                         (1, "INBOX", "news@example.com", "example.com", "Weekly"))
        self.assertEqual(first.size, 4321)
        self.assertEqual(first.flags, frozenset({"\\Seen"}))
        self.assertEqual(first.labels, frozenset({"\\Important", "Bot/Receipts", "Café"}))
        self.assertEqual(first.list_unsubscribe, "<mailto:u@example.com>")
        self.assertEqual(first.message_id, "<one@example.com>")
        self.assertIsNotNone(first.date)
        self.assertFalse(first.is_promotion)
        self.assertTrue(second.is_promotion)
        self.assertEqual(second.flags, frozenset({"\\Flagged"}))

    def test_gmail_extras_are_not_requested_from_other_servers(self) -> None:
        fake = FakeIMAP()
        fake.add_message(labels=["ignored"])
        found = self.sign_in(fake).scan(Rules())
        self.assertEqual(found[0].labels, frozenset())
        self.assertFalse([c for c in fake.commands if "X-GM" in c])

    def test_fetch_is_chunked_by_200(self) -> None:
        fake = FakeIMAP()
        for _ in range(450):
            fake.add_message()
        found = self.sign_in(fake).scan(Rules())
        self.assertEqual(len(found), 450)
        sizes = [len(c.split(" ")[2].split(",")) for c in fake.commands if c.startswith("UID FETCH")]
        self.assertEqual(sizes, [200, 200, 50])

    def test_only_the_newest_scan_limit_messages_are_read(self) -> None:
        fake = FakeIMAP()
        for _ in range(10):
            fake.add_message()
        found = self.sign_in(fake).scan(Rules(scan_limit=4))
        self.assertEqual([m.uid for m in found], [7, 8, 9, 10])

    def test_empty_folder(self) -> None:
        fake = FakeIMAP()
        self.assertEqual(self.sign_in(fake).scan(Rules()), [])
        self.assertFalse([c for c in fake.commands if c.startswith("UID FETCH")])

    def test_unrelated_status_updates_in_a_fetch_reply_are_ignored(self) -> None:
        fake = FakeIMAP()
        for _ in range(3):
            fake.add_message()
        original = fake._uid_fetch

        def noisy(rest: str) -> Any:
            status, data = original(rest)
            return status, data + [b"9 (UID 99 FLAGS (\\Seen))"]

        fake._uid_fetch = noisy  # type: ignore[assignment]
        self.assertEqual([m.uid for m in self.sign_in(fake).scan(Rules())], [1, 2, 3])

    def test_a_failed_fetch_is_a_mail_error(self) -> None:
        fake = FakeIMAP()
        fake.add_message()
        fake.fail_when = lambda line: ("NO", [b"server busy"]) if line.startswith("UID FETCH") else None
        with self.assertRaisesRegex(MailError, "server busy"):
            self.sign_in(fake).scan(Rules())


# ---------------------------------------------------------------- Gmail changes

class GmailTests(MailTestCase):
    def test_trash_copies_to_trash_and_never_deletes(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = fake.add_message()
        bystander = fake.add_message(flags=["\\Deleted"])  # flagged by some other program
        log = self.new_log()
        session = self.sign_in(fake)
        result = session.apply_trash([trash_action(target)], log)
        session.close()
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertIn('UID COPY 1 "[Gmail]/Trash"', fake.commands)
        self.assert_nothing_destructive(fake)
        # Trash is only ever looked at read-only (EXAMINE, to check where the copy landed), never selected writable.
        self.assertEqual(self.trash_selected(fake), ['EXAMINE "[Gmail]/Trash"'])
        self.assertEqual(fake.uids("INBOX"), [bystander.uid])  # the bystander is untouched
        self.assertEqual(len(fake.folders["[Gmail]/Trash"]), 1)
        self.assertEqual(log.entries, [{"action": "trash", "uid": 1, "folder": "INBOX",
                                        "message_id": message_id(target), "to_folder": "[Gmail]/Trash",
                                        "state": "done", "uidvalidity": INBOX_VALIDITY,
                                        "to_uidvalidity": fake.uidvalidity["[Gmail]/Trash"], "to_uid": 1}])

    def test_missing_message_id_is_read_from_the_header_only(self) -> None:
        fake = FakeIMAP(gmail=True)
        target = fake.add_message(message_id="<found@example.com>")
        log = self.new_log()
        self.sign_in(fake).apply_trash([trash_action(target, with_id=False)], log)
        self.assertEqual(log.entries[0]["message_id"], "<found@example.com>")
        self.assertEqual(fake.body_fetches, [])
        # the re-check, and the check of where the copy landed (Message-ID only): header fields, always PEEK
        self.assertFalse(any(c.startswith("UID FETCH") and "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM)]" not in c
                             and "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]" not in c for c in fake.commands))

    def test_trash_action_for_a_message_already_in_trash_is_skipped(self) -> None:
        fake = FakeIMAP(gmail=True)
        inside = fake.add_message("[Gmail]/Trash")
        result = self.sign_in(fake).apply_trash([trash_action(inside, "[Gmail]/Trash")], self.new_log())
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertEqual(self.trash_selected(fake), [])

    def test_label_and_undo_round_trip(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message(labels=["\\Inbox"])
        log = self.new_log()
        result = self.sign_in(fake).apply_labels([label_action(1, "Bot/Receipts")], log)
        self.assertEqual(result.done, 1)
        self.assertIn('UID STORE 1 +X-GM-LABELS ("Bot/Receipts")', fake.commands)
        self.assertEqual(fake.message("INBOX", 1).labels, {"\\Inbox", "Bot/Receipts"})
        self.assertEqual(fake.uids("INBOX"), [1])  # a label never moves the message

        undone = self.sign_in(fake).undo(UndoLog.load(log.path))  # a fresh session, from the file on disk
        self.assertEqual((undone.done, undone.skipped, undone.failed), (1, 0, []))
        self.assertIn('UID STORE 1 -X-GM-LABELS ("Bot/Receipts")', fake.commands)
        self.assertEqual(fake.message("INBOX", 1).labels, {"\\Inbox"})
        self.assert_nothing_destructive(fake)

    def test_trash_undo_round_trip(self) -> None:
        # This proves the undo code does what the design says against FakeIMAP's model of Gmail.
        # The same round trip was also checked once on a real personal Gmail account (one message).
        fake = FakeIMAP(gmail=True)
        target = fake.add_message(message_id="<back@example.com>")
        log = self.new_log()
        self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual(fake.uids("INBOX"), [])
        before = len(fake.commands)
        # apply only looked at Trash read-only; the writable SELECT comes with the undo below
        self.assertEqual(self.trash_selected(fake), ['EXAMINE "[Gmail]/Trash"'])

        result = self.sign_in(fake).undo(UndoLog.load(log.path))
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertEqual(len(self.trash_selected(fake, fake.commands[before:])), 1)  # one SELECT, by the undo
        self.assertEqual(len(fake.find("INBOX", "<back@example.com>")), 1)
        self.assertEqual(fake.folders["[Gmail]/Trash"], [])
        after = fake.commands[before:]
        # found again by the number the server gave the Trash copy, not by a Message-ID search
        self.assertFalse(any(c.startswith("UID SEARCH") for c in after))
        self.assertTrue(any(c.startswith('UID COPY') and c.endswith('"INBOX"') for c in after))
        self.assertTrue(any("-X-GM-LABELS (\\Trash)" in c for c in after))
        self.assert_nothing_destructive(fake)

    def test_undo_skips_entries_without_a_message_id_or_message(self) -> None:
        fake = FakeIMAP(gmail=True)
        log = self.new_log()
        log.add({"action": "trash", "uid": 1, "folder": "INBOX", "message_id": "", "to_folder": "[Gmail]/Trash"})
        log.add({"action": "trash", "uid": 2, "folder": "INBOX", "message_id": "<gone@example.com>",
                 "to_folder": "[Gmail]/Trash"})
        result = self.sign_in(fake).undo(log)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 2, []))
        self.assertFalse([c for c in fake.commands if is_mutation(c)])


# ---------------------------------------------------------------- generic IMAP changes

class GenericServerTests(MailTestCase):
    def test_trash_with_move(self) -> None:
        fake = FakeIMAP(move=True)
        target = fake.add_message()
        log = self.new_log()
        result = self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual(result.done, 1)
        self.assertIn('UID MOVE 1 "Trash"', fake.commands)
        self.assertFalse([c for c in fake.commands if c.startswith(("UID COPY", "UID STORE", "UID EXPUNGE"))])
        self.assert_nothing_destructive(fake)
        self.assertEqual((fake.uids("INBOX"), len(fake.folders["Trash"])), ([], 1))
        self.assertEqual(log.entries[0]["to_folder"], "Trash")

    def test_trash_without_move_copies_first_then_expunges_only_that_uid(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        target = fake.add_message()
        bystander = fake.add_message(flags=["\\Deleted"])  # flagged by some other program
        session = self.sign_in(fake)
        result = session.apply_trash([trash_action(target)], self.new_log())
        session.close()
        self.assertEqual(result.done, 1)
        copy = fake.commands.index('UID COPY 1 "Trash"')
        flag = fake.commands.index("UID STORE 1 +FLAGS (\\Deleted)")
        expunge = fake.commands.index("UID EXPUNGE 1")
        self.assertTrue(copy < flag < expunge)
        for line in fake.commands:
            self.assertFalse(line.startswith(("EXPUNGE", "CLOSE")), line)
        self.assertEqual(fake.uids("INBOX"), [bystander.uid])  # the other \Deleted message survives
        self.assertEqual(len(fake.folders["Trash"]), 1)

    def test_nothing_is_flagged_or_expunged_if_the_copy_fails(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        target = fake.add_message()
        fake.fail_when = lambda line: ("NO", [b"[OVERQUOTA] full"]) if line.startswith("UID COPY") else None
        result = self.sign_in(fake).apply_trash([trash_action(target)], self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertFalse([c for c in fake.commands if c.startswith(("UID STORE", "UID EXPUNGE", "EXPUNGE"))])
        self.assertEqual(fake.uids("INBOX"), [1])

    def test_failed_expunge_clears_the_deleted_flag_again(self) -> None:
        fake = FakeIMAP(move=False, uidplus=True)
        target = fake.add_message()
        fake.fail_when = lambda line: imaplib.IMAP4.error("nope") if line.startswith("UID EXPUNGE") else None
        log = self.new_log()
        result = self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        # The copy exists in Trash and the original is still in INBOX: the entry stays, as pending,
        # with the copy's number, so Undo and a re-run can both see it.
        self.assertEqual([(e["state"], e.get("to_uid"), e.get("note")) for e in log.entries],
                         [("pending", 1, "copied, original not removed")])
        self.assertNotIn("\\Deleted", fake.message("INBOX", 1).flags)

    def test_without_move_and_uidplus_it_refuses_instead_of_using_plain_expunge(self) -> None:
        fake = FakeIMAP(move=False, uidplus=False)
        target = fake.add_message()
        log = self.new_log()
        result = self.sign_in(fake).apply_trash([trash_action(target)], log)
        self.assertEqual((result.done, result.skipped), (0, 0))
        self.assertEqual(len(result.failed), 1)
        self.assertIn("server cannot expunge a single message safely", result.failed[0][1])
        self.assertFalse([c for c in fake.commands if is_mutation(c)])
        self.assertEqual((fake.uids("INBOX"), fake.folders["Trash"]), ([1], []))
        self.assertEqual(log.entries, [])

    def test_labels_without_move_and_uidplus_are_refused_too(self) -> None:
        fake = FakeIMAP(move=False, uidplus=False)
        fake.add_message()
        result = self.sign_in(fake).apply_labels([label_action(1)], self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 1))
        self.assertFalse([c for c in fake.commands if is_mutation(c)])

    def test_label_moves_to_a_created_folder_and_undo_moves_back(self) -> None:
        for move in (True, False):
            with self.subTest(move=move):
                fake = FakeIMAP(move=move, uidplus=True)
                fake.add_message(message_id="<l1@example.com>")
                fake.add_message(message_id="<l2@example.com>")
                log = self.new_log()
                result = self.sign_in(fake).apply_labels(
                    [label_action(1, "Bot/Receipts"), label_action(2, "Bot/Receipts")], log)
                self.assertEqual((result.done, result.failed), (2, []))
                self.assertEqual(len([c for c in fake.commands if c.startswith("CREATE")]), 1)  # once, then remembered
                self.assertEqual((fake.uids("INBOX"), len(fake.folders["Bot/Receipts"])), ([], 2))
                self.assertEqual(log.entries[0]["to_folder"], "Bot/Receipts")
                self.assertEqual(log.entries[0]["message_id"], "<l1@example.com>")

                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, undone.skipped, undone.failed), (2, 0, []))
                self.assertEqual(len(fake.uids("INBOX")), 2)
                self.assertEqual(fake.folders["Bot/Receipts"], [])
                self.assertEqual(len(fake.find("INBOX", "<l1@example.com>")), 1)
                for line in fake.commands:
                    self.assertFalse(line.startswith(("EXPUNGE", "CLOSE")), line)

    def test_existing_folder_is_not_an_error(self) -> None:
        fake = FakeIMAP()
        fake.add_folder("Bot/Receipts")
        fake.add_message()
        result = self.sign_in(fake).apply_labels([label_action(1, "Bot/Receipts")], self.new_log())
        self.assertEqual(result.done, 1)

    def test_trash_undo_round_trip(self) -> None:
        for move, uidplus in ((True, True), (False, True)):
            with self.subTest(move=move):
                fake = FakeIMAP(move=move, uidplus=uidplus)
                target = fake.add_message(message_id="<t1@example.com>")
                log = self.new_log()
                self.sign_in(fake).apply_trash([trash_action(target, with_id=False)], log)
                self.assertEqual((fake.uids("INBOX"), len(fake.folders["Trash"])), ([], 1))
                before = len(fake.commands)
                # with MOVE, apply looked at Trash read-only to check where the copy landed; never SELECTed it
                self.assertEqual([c for c in self.trash_selected(fake) if c.startswith("SELECT")], [])

                undone = self.sign_in(fake).undo(UndoLog.load(log.path))
                self.assertEqual((undone.done, undone.skipped, undone.failed), (1, 0, []))
                self.assertEqual(len(self.trash_selected(fake, fake.commands[before:])), 1)
                self.assertEqual(len(fake.find("INBOX", "<t1@example.com>")), 1)
                self.assertEqual(fake.folders["Trash"], [])

    def test_undo_where_the_message_is_gone_or_has_no_id_is_skipped(self) -> None:
        fake = FakeIMAP()
        log = self.new_log()
        log.add({"action": "trash", "uid": 1, "folder": "INBOX", "message_id": "<gone@example.com>",
                 "to_folder": "Trash"})
        log.add({"action": "label", "uid": 2, "folder": "INBOX", "label": "Bot/X", "message_id": "",
                 "to_folder": "Bot/X"})
        result = self.sign_in(fake).undo(log)
        self.assertEqual((result.done, result.skipped, result.failed), (0, 2, []))

    def test_damaged_undo_entries_fail_without_stopping_the_rest(self) -> None:
        fake = FakeIMAP()
        message = fake.add_message("Trash", message_id="<ok@example.com>")
        log = self.new_log()
        log.add({"action": "trash", "uid": message.uid, "folder": "INBOX", "message_id": "<ok@example.com>",
                 "to_folder": "Trash"})
        log.add({"action": "explode", "uid": 1, "folder": "INBOX"})
        log.add({"action": "trash", "uid": "x", "folder": "INBOX"})
        log.add({"action": "trash", "uid": 3, "folder": "INBOX", "message_id": "<m@example.com>"})  # no to_folder
        result = self.sign_in(fake).undo(log)
        self.assertEqual((result.done, len(result.failed)), (1, 3))


# ---------------------------------------------------------------- the undo log and failures

class UndoLogAndFailureTests(MailTestCase):
    def scenarios(self) -> List[Any]:
        """(name, fake, how to build actions, which method) for each way a change can be made."""
        return [
            ("gmail label", FakeIMAP(gmail=True), "label"),
            ("gmail trash", FakeIMAP(gmail=True), "trash"),
            ("generic label, move", FakeIMAP(move=True), "label"),
            ("generic trash, move", FakeIMAP(move=True), "trash"),
            ("generic label, copy", FakeIMAP(move=False), "label"),
            ("generic trash, copy", FakeIMAP(move=False), "trash"),
        ]

    def run_apply(self, session: MailSession, fake: FakeIMAP, kind: str, uids: List[int], log: UndoLog) -> Any:
        if kind == "label":
            return session.apply_labels([label_action(u) for u in uids], log)
        return session.apply_trash([trash_action(fake.message("INBOX", u)) for u in uids], log)

    def test_log_is_on_disk_before_the_first_change(self) -> None:
        for name, fake, kind in self.scenarios():
            with self.subTest(name):
                for _ in range(2):
                    fake.add_message()
                log = self.new_log()
                seen = {}

                def hook(line: str) -> Any:
                    if is_mutation(line) and "first" not in seen:
                        seen["first"] = line
                        seen["file_existed"] = log.path.exists()
                        seen["on_disk"] = [e["state"] for e in UndoLog.load(log.path).entries] \
                            if log.path.exists() else None
                        return imaplib.IMAP4.error("simulated server failure")
                    return None

                fake.fail_when = hook
                session = self.sign_in(fake)
                result = self.run_apply(session, fake, kind, [1, 2], log)
                self.assertIn("first", seen)
                self.assertTrue(seen["file_existed"], "the log must exist before the first change: %s" % seen["first"])
                UndoLog.load(log.path)  # it is a valid log file, not a stub
                if name in BATCHED:
                    # The first change command is the one for both messages, and both entries are already on disk
                    # as pending. The refused batch is redone message by message and both go through.
                    self.assertEqual(seen["on_disk"], ["pending", "pending"])
                    self.assertEqual((result.done, result.failed), (2, []))
                elif name.startswith("generic label"):
                    # A label folder is created before any message is touched, so the first change is that
                    # CREATE and no entry exists yet. Message 1 fails for want of the folder; 2 goes through.
                    self.assertTrue(seen["first"].startswith("CREATE"))
                    self.assertEqual(seen["on_disk"], [])
                    self.assertEqual((result.done, [w for w, _why in result.failed]), (1, ["INBOX UID 1"]))
                else:
                    # COPY without MOVE is still one message at a time: message 1 is refused, 2 goes through.
                    self.assertEqual(seen["on_disk"], ["pending"])
                    self.assertEqual(result.failed[0][0], "INBOX UID 1")
                    self.assertEqual(result.done, 1)

    def test_one_failing_message_does_not_stop_the_batch(self) -> None:
        # The poisoned message is part of a batch command, so the batch is refused as a whole and then redone
        # message by message: only the poisoned one fails.
        for name, fake, kind in self.scenarios():
            with self.subTest(name):
                for _ in range(3):
                    fake.add_message()
                fake.fail_when = lambda line: imaplib.IMAP4.error("mailbox locked") \
                    if names_uid(line, 2) else None
                log = self.new_log()
                result = self.run_apply(self.sign_in(fake), fake, kind, [1, 2, 3], log)
                self.assertEqual(result.done, 2)
                self.assertEqual([w for w, _why in result.failed], ["INBOX UID 2"])
                self.assertIn("mailbox locked", result.failed[0][1])
                self.assertEqual([e["uid"] for e in log.entries], [1, 3])
                self.assertEqual([e["uid"] for e in UndoLog.load(log.path).entries], [1, 3])  # saved to disk
                self.assertEqual([e["state"] for e in log.entries], ["done", "done"])

    def test_log_on_disk_already_holds_the_entries_of_the_batch_being_changed(self) -> None:
        # Write-ahead, in batches of 50: when each UID STORE goes out, every message of that batch is already
        # on disk as pending, and everything before it as done.
        fake = FakeIMAP(gmail=True)
        for _ in range(120):
            fake.add_message()
        log = self.new_log()
        on_disk = []

        def hook(line: str) -> Any:
            if line.startswith("UID STORE "):
                entries = UndoLog.load(log.path).entries
                on_disk.append((line.split(" ")[2], [e["state"] for e in entries].count("pending"), len(entries)))
            return None

        fake.fail_when = hook
        result = self.sign_in(fake).apply_labels([label_action(u) for u in range(1, 121)], log)
        self.assertEqual(result.done, 120)
        self.assertEqual(on_disk, [("1:50", 50, 50), ("51:100", 50, 100), ("101:120", 20, 120)])
        self.assertEqual(len(UndoLog.load(log.path).entries), 120)
        self.assertEqual({e["state"] for e in UndoLog.load(log.path).entries}, {"done"})

    def test_a_dropped_connection_stops_the_run_but_keeps_the_log(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(5):
            fake.add_message()
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID STORE ") else None
        log = self.new_log()
        with self.assertRaises(MailError):
            self.sign_in(fake).apply_labels([label_action(u) for u in range(1, 6)], log)
        saved = UndoLog.load(log.path).entries
        # the batch command was on the wire when the line went dead: all five are on disk as pending
        self.assertEqual([(e["uid"], e["state"]) for e in saved], [(u, "pending") for u in range(1, 6)])

    def test_a_dropped_connection_in_the_second_batch_keeps_the_first_as_done(self) -> None:
        fake = FakeIMAP(gmail=True)
        for _ in range(60):
            fake.add_message()
        fake.fail_when = lambda line: imaplib.IMAP4.abort("socket error") if line.startswith("UID STORE 51:60 ") else None
        log = self.new_log()
        with self.assertRaises(mail_imap.ConnectionLost):
            self.sign_in(fake).apply_labels([label_action(u) for u in range(1, 61)], log)
        saved = UndoLog.load(log.path).entries
        self.assertEqual([e["state"] for e in saved], ["done"] * 50 + ["pending"] * 10)

    def test_empty_action_list_creates_no_log_file(self) -> None:
        fake = FakeIMAP(gmail=True)
        log = self.new_log()
        session = self.sign_in(fake)
        self.assertEqual(session.apply_labels([], log).done, 0)
        self.assertEqual(session.apply_trash([], log).done, 0)
        self.assertFalse(log.path.exists())

    def test_invalid_uids_fail_without_a_command(self) -> None:
        fake = FakeIMAP(gmail=True)
        fake.add_message()
        result = self.sign_in(fake).apply_labels([label_action(0), label_action(-4)], self.new_log())
        self.assertEqual((result.done, len(result.failed)), (0, 2))
        self.assertFalse([c for c in fake.commands if is_mutation(c)])


if __name__ == "__main__":
    unittest.main()
