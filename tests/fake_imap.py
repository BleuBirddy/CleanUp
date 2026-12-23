# SPDX-License-Identifier: GPL-3.0-or-later
"""An in-memory stand-in for imaplib.IMAP4, for tests only. It never touches the network.

It behaves like imaplib where the difference matters for safety:
- Every method returns (status, data) and raises imaplib.IMAP4.error where a real server
  (or imaplib itself) would, e.g. a BAD reply or a failed SELECT.
- Arguments are joined into one command line and parsed like a server would, so a name
  that is not quoted properly (a space, a quote, a line break) is a BAD command here too.
- It really does what the commands say: CLOSE and EXPUNGE remove every \\Deleted message,
  a non-PEEK body fetch sets \\Seen, STORE needs a writable folder. A bug that would hurt
  a real mailbox therefore hurts the fake mailbox, and the tests can see it.
- `commands` is the call log: one line per command, as it would go over the wire.

Folder names and Gmail labels are kept exactly as they appear on the wire (modified UTF-7),
so the fake does not share any encoding code with the module it tests.
Gmail model (an assumption, not verified against real Gmail): COPY into the Trash folder
moves the message out of the source folder, and removing the \\Trash label while Trash is
selected removes the message from Trash. In a STORE, a bare \\Trash atom names the system
label; a quoted "\\Trash" is a user label that merely looks like it (this is also a model).

SEARCH models (the syntax of the first two was checked read-only on one real Gmail inbox, counts only):
`ALL`, `BEFORE <DD-Mon-YYYY>` (INTERNALDATE's calendar day is earlier; English month names only, like
the RFC), Gmail `X-GM-RAW "category:<name>"` (promotions, social, updates, forums, primary; a message carries
one category: `add_message(category=...)`, and `promotion=True` means promotions) with an optional
`older_than:<N>d` (INTERNALDATE is earlier than `FakeIMAP.now` minus N days; the real server's rounding is not
modelled), `FROM "<text>" BEFORE <date>` and Gmail `X-GM-RAW "from:<text> older_than:<N>d"` (sender cleanup; both a
case-insensitive substring test on the From header, looser than a real server's), `UID <set>` alone (the messages with those numbers: what the apply-time proof sends), `UID <set> <key>` (the
key's answer limited to that set; the Gmail form is NOT verified on a real server) and `HEADER`.
`FakeIMAP.now` is the fake server's clock (None: the real clock); tests set it so ages are exact.
`add_many` fills a folder with thousands of cheap messages quickly. `add_message(to=..., cc=...)` sets the To and
Cc headers (default To: me@example.org, no Cc), which is how a test fills a Sent folder.

UID FETCH / STORE / COPY / MOVE take UID sets (`1,3:5`, ranges either way round). COPY and MOVE copy the
messages in the order the set is written, hand out destination numbers in that order, and answer with ONE
[COPYUID uidvalidity source-set destination-set] for the whole set (RFC 4315; `copyuid_filter` lets a test
make the answer wrong, odd or missing). Real Gmail's exact answers for big sets were not checked.

`copy_then_no` models the server behaviour suspected behind a real run (NOT confirmed: nobody saw the reply):
a batch COPY/MOVE of more than one message is carried out and then answered NO. "all": every message of the
set moved; "all_but_first": the first (lowest) one did not; "all_first_stale": every message moved, but the
first one is still listed in the source folder (a late view), and copying it to Trash again adds nothing
(Gmail: the message already carries the label) and gives no [COPYUID ...]. `copy_then_no_times` says for
how many batch commands (default 1). The fake's Gmail search also knows `X-GM-RAW "rfc822msgid:<id>"`.

`lie` models the real run behind a bug report (one batch of 50 was answered with a tagged OK, no [COPYUID], and
nothing moved; the same messages moved normally on a later try). It is NOT confirmed why the server did that. Set
`lie` to "noop" (OK, no [COPYUID], nothing moved), "harmless" (OK, everything moved, no [COPYUID]) or "garbled"
(OK, a garbled [COPYUID], nothing moved). `lie_on` is the set of COPY/MOVE commands, counted from 1 in the order
the client sends them (a one-message command counts too), that lie; None means every one does, so a retry lies
as well. `lie_keep` (noop and garbled only) lists the source numbers that really stay; the others of that
command move normally, with the [COPYUID] still withheld. `store_noop_on` does the same for `STORE +X-GM-LABELS`:
those commands (counted from 1) answer OK and change nothing.

Read state (`cleanup markread`): a message is read when it carries `\\Seen`, and unread otherwise (that is what a new
`add_message` is). SEARCH knows `UNSEEN` (alone and with `BEFORE <date>`), and Gmail `X-GM-RAW "is:unread"` alone and
with `category:<c>` and/or `older_than:<N>d` (the Gmail forms are a model, not checked on a real server).
`STORE <set> +FLAGS.SILENT (\\Seen)` (and `-FLAGS.SILENT`, and the non-silent forms) work on UID sets; the SILENT forms
send no untagged FETCH reply, the others do. `flag_noop_on` models a server that answers a `STORE +FLAGS` with OK and
sets nothing: the commands (counted from 1, in the order the client sends them) that do nothing, or None for every
one; `flag_noop_keep` limits the damage to the listed numbers, the others of that command are set normally.

Also modelled (RFC behaviour, not any real server): UIDVALIDITY is
reported by SELECT and read back with response(); COPY and MOVE report [COPYUID ...] when the
fake has UIDPLUS; FETCH can return INTERNALDATE; X-GM-LABELS can be sent as IMAP literals;
`omit_flags` / `omit_labels` drop those items from FETCH answers; SUBSCRIBE exists.
"""
from __future__ import annotations

import imaplib
import re
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

PASSWORD = "correct-horse-Zq7Xk"

Hook = Callable[[str], Any]


@dataclass
class FakeMessage:
    uid: int
    headers: bytes
    size: int = 1000
    flags: Set[str] = field(default_factory=set)
    labels: Set[str] = field(default_factory=set)
    promotion: bool = False
    internal_date: str = ""   # IMAP form, "01-Jan-2024 10:00:00 +0000"
    category: str = ""        # Gmail category ("promotions", "social", "updates", "forums", "primary"); "" = none

    also_in: Set[str] = field(default_factory=set)   # further categories (a message CAN carry two category labels)

    @property
    def gm_category(self) -> str:
        """The category the fake's Gmail search sees: `promotion=True` means promotions."""
        return self.category or ("promotions" if self.promotion else "")

    @property
    def gm_categories(self) -> Set[str]:
        return ({self.gm_category} if self.gm_category else set()) | set(self.also_in)


def make_headers(from_: str, subject: str, date: str, message_id: str,
                 unsubscribe: Optional[str] = None, to: str = "me@example.org", cc: Optional[str] = None) -> bytes:
    lines = ["From: %s" % from_, "To: %s" % to, "Subject: %s" % subject, "Date: %s" % date,
             "Received: from mail.example.com by mx.example.org"]
    if cc:
        lines.insert(2, "Cc: %s" % cc)
    if message_id:
        lines.append("Message-ID: %s" % message_id)
    if unsubscribe:
        lines.append("List-Unsubscribe: %s" % unsubscribe)
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")


_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def imap_date(rfc2822: str) -> str:
    """An RFC 2822 Date header as an IMAP INTERNALDATE string (always +0000)."""
    when = parsedate_to_datetime(rfc2822).astimezone(timezone.utc)
    return "%02d-%s-%04d %02d:%02d:%02d +0000" % (when.day, _MONTHS[when.month - 1], when.year,
                                                  when.hour, when.minute, when.second)


@lru_cache(maxsize=None)
def _internal_datetime(text: str) -> datetime:
    """An INTERNALDATE string ("01-Jan-2024 10:00:00 +0000") as an aware datetime. Cached: a fake
    mailbox of thousands of messages is searched many times. No strptime (that follows the locale)."""
    match = re.fullmatch(r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})\s*", text)
    if not match:
        raise _imap_error("BAD unreadable INTERNALDATE in the fake mailbox: %r" % text)
    sign = -1 if match.group(7) == "-" else 1
    zone = timezone(sign * timedelta(hours=int(match.group(8)), minutes=int(match.group(9))))
    return datetime(int(match.group(3)), _MONTHS.index(match.group(2).capitalize()) + 1, int(match.group(1)),
                    int(match.group(4)), int(match.group(5)), int(match.group(6)), tzinfo=zone)


def _search_day(text: str) -> Tuple[int, int, int]:
    """(year, month, day) of an IMAP search date, DD-Mon-YYYY. Anything else is a BAD command."""
    match = re.fullmatch(r"(\d{1,2})-(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-(\d{4})", text, re.I)
    if not match:
        raise _imap_error("BAD invalid search date")
    return int(match.group(3)), _MONTHS.index(match.group(2).capitalize()) + 1, int(match.group(1))


def _imap_error(text: str) -> imaplib.IMAP4.error:
    return imaplib.IMAP4.error(text)


# --- command-line tokens: ("q", text) quoted string, ("a", text) atom, ("(", "(") and (")", ")")

def _tokens(line: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    i = 0
    while i < len(line):
        char = line[i]
        if char == " ":
            i += 1
        elif char in "()":
            out.append((char, char))
            i += 1
        elif char == '"':
            i += 1
            text = []
            while True:
                if i >= len(line):
                    raise _imap_error("BAD unterminated quoted string")
                char = line[i]
                if char == "\\" and i + 1 < len(line) and line[i + 1] in '\\"':
                    text.append(line[i + 1])
                    i += 2
                elif char == "\\":
                    raise _imap_error("BAD bad escape in quoted string")
                elif char == '"':
                    i += 1
                    break
                elif ord(char) < 0x20 or ord(char) == 0x7F:
                    raise _imap_error("BAD control character in quoted string")
                else:
                    text.append(char)
                    i += 1
            out.append(("q", "".join(text)))
        else:
            start = i
            while i < len(line) and line[i] not in ' ()"':
                i += 1
            atom = line[start:i]
            if any(ord(c) < 0x20 or ord(c) == 0x7F for c in atom):
                raise _imap_error("BAD control character in atom")
            out.append(("a", atom))
    return out


def _single_name(arg: str) -> str:
    tokens = _tokens(arg)
    if len(tokens) != 1 or tokens[0][0] not in ("q", "a"):
        raise _imap_error("BAD wrong number of arguments (an unquoted name with a space?)")
    return tokens[0][1]


def _paren_list(tokens: Sequence[Tuple[str, str]]) -> List[str]:
    if len(tokens) < 2 or tokens[0][0] != "(" or tokens[-1][0] != ")":
        raise _imap_error("BAD expected a parenthesised list")
    return [text for kind, text in tokens[1:-1] if kind in ("q", "a")]


def _uid_set(text: str) -> List[int]:
    """The numbers of a UID set (`1,3:5`), in the order the command wrote them. A range may be written
    either way round (RFC 3501: `5:3` is `3:5`). Anything else is a BAD command, like on a server."""
    uids: List[int] = []
    for part in text.split(","):
        low, colon, high = part.partition(":")
        if not (low.isdigit() and (not colon or high.isdigit())):
            raise _imap_error("BAD invalid sequence set")
        first, last = int(low), (int(high) if colon else int(low))
        uids.extend(range(first, last + 1) if first <= last else range(first, last - 1, -1))
    return uids


def _wire_set(uids: Sequence[int]) -> str:
    """A UID set as a server writes it in [COPYUID ...], numbers in the order given: runs of
    consecutive numbers become ranges. (Written here on its own, not shared with the code under test.)"""
    parts: List[str] = []
    i = 0
    while i < len(uids):
        j = i
        while j + 1 < len(uids) and uids[j + 1] == uids[j] + 1:
            j += 1
        parts.append(str(uids[i]) if i == j else "%d:%d" % (uids[i], uids[j]))
        i = j + 1
    return ",".join(parts)


def _filter_headers(raw: bytes, names: Sequence[str]) -> bytes:
    wanted = {n.upper() for n in names}
    kept: List[str] = []
    keep = False
    for line in raw.decode("utf-8").split("\r\n"):
        if not line:
            continue
        if line[0] in " \t":
            if keep:
                kept.append(line)
            continue
        keep = line.split(":", 1)[0].upper() in wanted
        if keep:
            kept.append(line)
    return ("\r\n".join(kept) + "\r\n\r\n").encode("utf-8")


class FakeIMAP:
    def __init__(self, *, gmail: bool = False, move: bool = True, uidplus: bool = True,
                 trash: str = "Trash", trash_attribute: bool = True, delimiter: str = "/",
                 literal_list: bool = False, password: str = PASSWORD,
                 echo_password_in_errors: bool = False, report_uidvalidity: bool = True,
                 label_literals: bool = False) -> None:
        self.gmail = gmail
        self.report_uidvalidity = report_uidvalidity
        self.label_literals = label_literals
        self.omit_flags = False
        self.omit_labels = False
        self.report_copyuid = True
        self.copy_then_no: Optional[str] = None   # "all", "all_but_first" or "all_first_stale" (see the module doc)
        self.copy_then_no_times = 1
        self.lie: Optional[str] = None                 # "noop", "harmless" or "garbled" (see the module doc)
        self.lie_on: Optional[Set[int]] = {1}          # which COPY/MOVE commands lie (None: all of them)
        self.lie_keep: Optional[Set[int]] = None       # source numbers that really stay (None: the whole command)
        self.store_noop_on: Set[int] = set()           # which `STORE +X-GM-LABELS` commands do nothing
        self.flag_noop_on: Optional[Set[int]] = set()  # which `STORE +FLAGS` commands do nothing (None: all of them)
        self.flag_noop_keep: Optional[Set[int]] = None  # numbers that really stay unchanged (None: the whole command)
        self.flag_stores = 0                           # `STORE +FLAGS` commands received so far
        self.copy_commands = 0                         # COPY/MOVE commands received so far
        self.label_stores = 0                          # `STORE +X-GM-LABELS` commands received so far
        self._stale: Set[Tuple[str, int]] = set()  # (folder, uid) still listed after the batch moved it
        # A test can make the server answer COPY/MOVE with a wrong or odd [COPYUID ...]: a function of
        # (uidvalidity, source uids, destination uids) that returns the text to send instead (None: no code).
        self.copyuid_filter: Optional[Callable[[int, List[int], List[int]], Optional[str]]] = None
        self.uidvalidity: Dict[str, int] = {}
        self._untagged: Dict[str, List[Any]] = {}
        self.subscribed: List[str] = []
        self.move = move
        self.uidplus = uidplus
        self.delimiter = delimiter
        self.literal_list = literal_list
        self._password = password
        self._echo_password = echo_password_in_errors
        if gmail:
            trash = "[Gmail]/Trash"
        self.trash_name = trash
        self.folders: Dict[str, List[FakeMessage]] = {"INBOX": [], trash: []}
        self.attributes: Dict[str, List[str]] = {"INBOX": ["\\HasNoChildren"],
                                                 trash: ["\\HasNoChildren", "\\Trash"] if trash_attribute
                                                 else ["\\HasNoChildren"]}
        self._next_uid: Dict[str, int] = {}
        self.state = "NONAUTH"
        self.selected: Optional[str] = None
        self.readonly = False
        self.commands: List[str] = []       # every command line, in order
        self.body_fetches: List[str] = []   # FETCH lines that asked for anything but header fields
        self.fail_when: Optional[Hook] = None
        self.now: Optional[datetime] = None  # the fake server's clock for Gmail older_than (None: real time)
        self.logged_out = False
        for name in self.folders:
            self._set_validity(name)

    # ------------------------------------------------------------ test helpers

    def _set_validity(self, name: str) -> None:
        self.uidvalidity.setdefault(name, 1000 + len(self.uidvalidity))

    def bump_uidvalidity(self, folder: str) -> None:
        """The server renumbered the folder: every UID the client remembers is now meaningless."""
        self.uidvalidity[folder] += 1000

    def add_folder(self, name: str, attributes: Sequence[str] = ()) -> None:
        self.folders.setdefault(name, [])
        self._set_validity(name)
        self.attributes.setdefault(name, list(attributes))

    def add_message(self, folder: str = "INBOX", *, from_: str = "news@example.com", subject: str = "Hello",
                    date: str = "Mon, 01 Jan 2024 10:00:00 +0000", message_id: Optional[str] = None,
                    flags: Sequence[str] = (), labels: Sequence[str] = (), unsubscribe: Optional[str] = None,
                    size: int = 1000, promotion: bool = False,
                    internal_date: Optional[str] = None, category: str = "",
                    also_in: Sequence[str] = (), to: str = "me@example.org",
                    cc: Optional[str] = None) -> FakeMessage:
        uid = self._alloc(folder)
        if message_id is None:
            message_id = "<%s-%d@example.com>" % (re.sub(r"\W", "", folder), uid)
        message = FakeMessage(uid, make_headers(from_, subject, date, message_id, unsubscribe, to, cc), size,
                              set(flags), set(labels), promotion,
                              internal_date if internal_date is not None else imap_date(date), category,
                              set(also_in))
        self.add_folder(folder)
        self.folders[folder].append(message)
        return message

    def add_many(self, count: int, folder: str = "INBOX", *, first_day: datetime,
                 step: timedelta = timedelta(hours=1), **kwargs: Any) -> List[FakeMessage]:
        """`count` cheap messages, the n-th arriving at first_day + n * step (naive = UTC); the Date
        header is the same moment. Extra keyword arguments go to add_message for every message
        (a callable is called with the index first, e.g. `promotion=lambda i: i % 2 == 0`).
        Fast enough for tens of thousands."""
        added = []
        first_day = first_day if first_day.tzinfo else first_day.replace(tzinfo=timezone.utc)
        for index in range(count):
            moment = (first_day + index * step).astimezone(timezone.utc)
            options = {key: (value(index) if callable(value) else value) for key, value in kwargs.items()}
            date = "%s, %02d %s %04d %02d:%02d:%02d +0000" % (
                ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][moment.weekday()], moment.day,
                _MONTHS[moment.month - 1], moment.year, moment.hour, moment.minute, moment.second)
            arrival = "%02d-%s-%04d %02d:%02d:%02d +0000" % (
                moment.day, _MONTHS[moment.month - 1], moment.year, moment.hour, moment.minute, moment.second)
            added.append(self.add_message(folder, date=date, internal_date=arrival, **options))
        return added

    def uids(self, folder: str) -> List[int]:
        return [m.uid for m in self.folders[folder]]

    def message(self, folder: str, uid: int) -> FakeMessage:
        return next(m for m in self.folders[folder] if m.uid == uid)

    def find(self, folder: str, message_id: str) -> List[FakeMessage]:
        return [m for m in self.folders[folder] if message_id.encode() in m.headers]

    def _alloc(self, folder: str) -> int:
        self._next_uid[folder] = self._next_uid.get(folder, 0) + 1
        return self._next_uid[folder]

    # ------------------------------------------------------------ plumbing

    def _record(self, line: str) -> None:
        self.commands.append(line)

    def _hook(self, line: str) -> Optional[Tuple[str, List[Any]]]:
        if self.fail_when is None:
            return None
        outcome = self.fail_when(line)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _need(self, *states: str) -> None:
        if self.state not in states:
            raise _imap_error("command illegal in state %s, only allowed in states %s"
                              % (self.state, ", ".join(states)))

    def _folder(self, name: str) -> str:
        if name not in self.folders:
            raise _imap_error("[NONEXISTENT] Unknown Mailbox: %s" % name)
        return name

    # ------------------------------------------------------------ imaplib API

    def capability(self) -> Tuple[str, List[bytes]]:
        self._record("CAPABILITY")
        outcome = self._hook("CAPABILITY")
        if outcome:
            return outcome
        words = ["IMAP4rev1", "UNSELECT", "ID"]
        if self.move:
            words.append("MOVE")
        if self.uidplus:
            words.append("UIDPLUS")
        if self.gmail:
            words.append("X-GM-EXT-1")
        return "OK", [" ".join(words).encode()]

    def login(self, user: str, password: str) -> Tuple[str, List[bytes]]:
        self._record("LOGIN %s ***" % user)  # the password is never written to the call log
        _single_name(user)  # a server reads one token here: an unquoted name with a space is BAD
        outcome = self._hook("LOGIN")
        if outcome:
            return outcome
        if password != self._password:
            text = "[AUTHENTICATIONFAILED] Invalid credentials (Failure)"
            if self._echo_password:
                text += " for password %s" % password
            raise _imap_error_bytes(text)
        self.state = "AUTH"
        return "OK", [b"Logged in"]

    def response(self, code: str) -> Tuple[str, List[Any]]:
        """Like imaplib: the stored untagged data for `code`, which is forgotten once read."""
        return code, self._untagged.pop(code.upper(), [None])

    def subscribe(self, mailbox: str) -> Tuple[str, List[bytes]]:
        self._need("AUTH", "SELECTED")
        line = "SUBSCRIBE %s" % mailbox
        self._record(line)
        outcome = self._hook(line)
        if outcome:
            return outcome
        self.subscribed.append(_single_name(mailbox))
        return "OK", [b"Subscribed"]

    def logout(self) -> Tuple[str, List[bytes]]:
        self._record("LOGOUT")
        self.logged_out = True
        self._hook("LOGOUT")
        self.state = "LOGOUT"
        return "BYE", [b"Logging out"]

    def list(self, directory: str = '""', pattern: str = "*") -> Tuple[str, List[Any]]:
        self._need("AUTH", "SELECTED")
        self._record("LIST %s %s" % (directory, pattern))
        outcome = self._hook("LIST")
        if outcome:
            return outcome
        data: List[Any] = []
        for name, attrs in self.attributes.items():
            head = "(%s) \"%s\" " % (" ".join(attrs), self.delimiter)
            if self.literal_list:
                data.append((("%s{%d}" % (head, len(name))).encode(), name.encode()))
                data.append(b"")
            else:
                data.append((head + '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"').encode())
        return "OK", data

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> Tuple[str, List[bytes]]:
        self._need("AUTH", "SELECTED")
        line = "%s %s" % ("EXAMINE" if readonly else "SELECT", mailbox)
        self._record(line)
        outcome = self._hook(line)
        if outcome:
            return outcome
        name = self._folder(_single_name(mailbox))
        self.selected, self.readonly, self.state = name, readonly, "SELECTED"
        self._untagged = {}   # imaplib forgets old responses on SELECT
        if self.report_uidvalidity:
            self._untagged["UIDVALIDITY"] = [str(self.uidvalidity[name]).encode()]
        return "OK", [str(len(self.folders[name])).encode()]

    def create(self, mailbox: str) -> Tuple[str, List[bytes]]:
        self._need("AUTH", "SELECTED")
        line = "CREATE %s" % mailbox
        self._record(line)
        outcome = self._hook(line)
        if outcome:
            return outcome
        name = _single_name(mailbox)
        if name in self.folders:
            return "NO", [b"[ALREADYEXISTS] Mailbox already exists"]
        self.add_folder(name, ["\\HasNoChildren"])
        return "OK", [b"Mailbox created"]

    def close(self) -> Tuple[str, List[bytes]]:
        self._need("SELECTED")
        self._record("CLOSE")
        outcome = self._hook("CLOSE")
        if outcome:
            return outcome
        if not self.readonly:  # CLOSE really does expunge every \Deleted message
            self.folders[self.selected] = [m for m in self.folders[self.selected] if "\\Deleted" not in m.flags]
        self.state, self.selected = "AUTH", None
        return "OK", [b"Closed"]

    def expunge(self) -> Tuple[str, List[bytes]]:
        self._need("SELECTED")
        self._record("EXPUNGE")
        outcome = self._hook("EXPUNGE")
        if outcome:
            return outcome
        if self.readonly:
            return "NO", [b"[READ-ONLY] Mailbox is read-only"]
        self.folders[self.selected] = [m for m in self.folders[self.selected] if "\\Deleted" not in m.flags]
        return "OK", [None]

    def uid(self, command: str, *args: Any) -> Tuple[str, List[Any]]:
        command = command.upper()
        if command not in ("SEARCH", "FETCH", "STORE", "COPY", "MOVE", "EXPUNGE"):
            raise _imap_error("Unknown IMAP4 UID command: %s" % command)
        self._need("SELECTED")
        rest = " ".join(str(a) for a in args if a is not None)
        line = "UID %s %s" % (command, rest)
        self._record(line)
        outcome = self._hook(line)
        if outcome:
            return outcome
        return getattr(self, "_uid_" + command.lower())(rest)

    # ------------------------------------------------------------ UID commands

    def _selected_messages(self) -> List[FakeMessage]:
        return self.folders[self.selected]

    def _uid_search(self, rest: str) -> Tuple[str, List[bytes]]:
        restricted = re.match(r"UID (\S+) (.+)$", rest, re.I)
        if restricted:   # `UID <set> <other key>`: the other key, limited to the numbers in the set
            _typ, data = self._uid_search(restricted.group(2))
            allowed = set(_uid_set(restricted.group(1)))
            return "OK", [" ".join(u for u in data[0].decode().split() if int(u) in allowed).encode()]
        tokens = _tokens(rest)
        words = [t for _k, t in tokens]
        if len(words) == 2 and words[0].upper() == "UID":   # `UID <set>`: the messages with those numbers (RFC 3501)
            wanted = set(_uid_set(words[1]))
            found = [m for m in self._selected_messages() if m.uid in wanted]
        elif words == ["ALL"]:
            found = self._selected_messages()
        elif words == ["UNSEEN"]:
            found = [m for m in self._selected_messages() if "\\Seen" not in m.flags]
        elif len(words) == 3 and words[0].upper() == "UNSEEN" and words[1].upper() == "BEFORE":
            day = _search_day(words[2])
            found = []
            for message in self._selected_messages():
                when = _internal_datetime(message.internal_date)
                if "\\Seen" not in message.flags and (when.year, when.month, when.day) < day:
                    found.append(message)
        elif len(words) == 2 and words[0].upper() == "X-GM-RAW" and self.gmail:
            found = self._gmail_raw_search(words[1])
        elif len(words) == 4 and words[0].upper() == "FROM" and words[2].upper() == "BEFORE":
            # IMAP FROM is a case-insensitive SUBSTRING match of the From header (RFC 3501): looser than the
            # client's own check on purpose, so the tests can see the client dropping what the server over-matched.
            day = _search_day(words[3])
            needle = words[1].lower()
            found = []
            for message in self._selected_messages():
                when = _internal_datetime(message.internal_date)
                if (when.year, when.month, when.day) < day and needle in self._from_header(message).lower():
                    found.append(message)
        elif len(words) == 2 and words[0].upper() == "BEFORE":
            day = _search_day(words[1])
            found = []
            for message in self._selected_messages():
                when = _internal_datetime(message.internal_date)  # the arrival day as the message itself states it
                if (when.year, when.month, when.day) < day:
                    found.append(message)
        elif len(words) == 3 and words[0].upper() == "HEADER":
            needle = (words[1] + ": ").lower()
            value = words[2].lower()
            found = []
            for message in self._selected_messages():
                for header in message.headers.decode("utf-8").split("\r\n"):
                    if header.lower().startswith(needle) and value in header.lower():
                        found.append(message)
                        break
        else:
            raise _imap_error("BAD unsupported search")
        return "OK", [" ".join(str(m.uid) for m in found).encode()]

    @staticmethod
    def _from_header(message: FakeMessage) -> str:
        for header in message.headers.decode("utf-8").split("\r\n"):
            if header.lower().startswith("from:"):
                return header[5:].strip()
        return ""

    def _gmail_raw_search(self, query: str) -> List[FakeMessage]:
        """The X-GM-RAW forms this fake knows: `category:promotions`, optionally with `older_than:<N>d`, and
        `from:<text> older_than:<N>d` (a model: `from:` matches when the text is a case-insensitive SUBSTRING of the
        From header, which is looser than real Gmail on purpose, so the client's own re-check is exercised)."""
        category = ""
        has_category = False
        from_text: Optional[str] = None
        unread = False
        older: Optional[timedelta] = None
        wanted_id = re.fullmatch(r"rfc822msgid:(\S+)", query)
        if wanted_id:
            needle = ("message-id: <%s>" % wanted_id.group(1)).lower()
            return [m for m in self._selected_messages()
                    if any(h.lower() == needle for h in m.headers.decode("utf-8").split("\r\n"))]
        for part in query.split():
            days = re.fullmatch(r"older_than:(\d+)d", part)
            named = re.fullmatch(r"category:(promotions|social|updates|forums|primary)", part)
            sender = re.fullmatch(r"from:(\S+)", part)
            if part == "is:unread" and not unread:
                unread = True
            elif named and not has_category:
                category, has_category = named.group(1), True
            elif sender and from_text is None:
                from_text = sender.group(1).lower()
            elif days:
                older = timedelta(days=int(days.group(1)))
            else:
                raise _imap_error("BAD unsupported X-GM-RAW query in this fake")
        if not has_category and older is None and not (unread and from_text is None):
            raise _imap_error("BAD unsupported X-GM-RAW query in this fake")   # (`from:` is only known with an age)
        found = []
        cutoff = None
        if older is not None:
            cutoff = (self.now or datetime.now(timezone.utc)) - older
        for message in self._selected_messages():
            if has_category and category not in message.gm_categories:
                continue
            if unread and "\\Seen" in message.flags:
                continue
            if from_text is not None and from_text not in self._from_header(message).lower():
                continue
            if cutoff is not None and not _internal_datetime(message.internal_date) < cutoff:
                continue
            found.append(message)
        return found

    def _uid_fetch(self, rest: str) -> Tuple[str, List[Any]]:
        set_text, _sep, items = rest.partition(" ")
        wanted = set(_uid_set(set_text))
        body = re.search(r"BODY(\.PEEK)?\[([^\]]*)\]", items)
        others = re.sub(r"BODY(\.PEEK)?\[[^\]]*\]", " ", items).replace("(", " ").replace(")", " ").split()
        for item in others:
            if item.upper() not in ("UID", "FLAGS", "RFC822.SIZE", "X-GM-LABELS", "INTERNALDATE"):
                raise _imap_error("BAD unknown fetch item %s" % item)
        if "X-GM-LABELS" in (o.upper() for o in others) and not self.gmail:
            raise _imap_error("BAD X-GM-LABELS is a Gmail extension")
        section = body.group(2) if body else None
        header_section = section is not None and section.upper().startswith("HEADER.FIELDS (")
        if body and not header_section:
            self.body_fetches.append(rest)
        if body and not body.group(1) and not self.readonly:
            for message in self._selected_messages():  # a plain BODY[] fetch marks the mail as read
                if message.uid in wanted:
                    message.flags.add("\\Seen")
        data: List[Any] = []
        for seq, message in enumerate(self._selected_messages(), 1):
            if message.uid not in wanted:
                continue
            # parts: ("t", text) or ("l", literal bytes); turned into imaplib's tuple layout below
            parts: List[Tuple[str, Any]] = [("t", "%d (UID %d" % (seq, message.uid))]
            for item in others:
                key = item.upper()
                if key == "FLAGS" and not self.omit_flags:
                    parts.append(("t", " FLAGS (%s)" % " ".join(sorted(message.flags))))
                elif key == "RFC822.SIZE":
                    parts.append(("t", " RFC822.SIZE %d" % message.size))
                elif key == "INTERNALDATE":
                    parts.append(("t", ' INTERNALDATE "%s"' % message.internal_date))
                elif key == "X-GM-LABELS" and not self.omit_labels:
                    parts.append(("t", " X-GM-LABELS ("))
                    for number, label in enumerate(sorted(message.labels)):
                        parts.append(("t", " " if number else ""))
                        if self.label_literals and not label.startswith("\\"):
                            parts.append(("l", label.encode("utf-8")))
                        else:
                            parts.append(("t", _label_wire(label)))
                    parts.append(("t", ")"))
            if body:
                if header_section:
                    names = section[len("HEADER.FIELDS ("):].rstrip(")").split()
                    literal = _filter_headers(message.headers, names)
                else:
                    literal = b"the body of the message"
                parts.append(("t", " BODY[%s] " % section))
                parts.append(("l", literal))
            parts.append(("t", ")"))
            data.extend(_imaplib_layout(parts))
        return "OK", data if data else [None]

    def _writable(self) -> Optional[Tuple[str, List[bytes]]]:
        if self.readonly:
            return "NO", [b"[READ-ONLY] Mailbox is read-only"]
        return None

    def _uid_store(self, rest: str) -> Tuple[str, List[Any]]:
        tokens = _tokens(rest)
        if len(tokens) < 4 or tokens[0][0] != "a" or tokens[1][0] != "a":
            raise _imap_error("BAD store needs a uid, an operation and a list")
        uids, operation = _uid_set(tokens[0][1]), tokens[1][1].upper()
        values = _paren_list(tokens[2:])
        bare = [text for kind, text in tokens[2:] if kind == "a"]
        match = re.match(r"([+-])(FLAGS|X-GM-LABELS)(\.SILENT)?$", operation)
        if not match or (match.group(2) == "X-GM-LABELS" and not self.gmail):
            raise _imap_error("BAD unknown store operation")
        refused = self._writable()
        if refused:
            return refused
        sign, what = match.group(1), match.group(2)
        if sign == "+" and what == "X-GM-LABELS":
            self.label_stores += 1
            if self.label_stores in self.store_noop_on:
                return "OK", [None]   # answered OK, changed nothing
        silent = bool(match.group(3))
        staying: Set[int] = set()
        if sign == "+" and what == "FLAGS":
            self.flag_stores += 1
            if self.flag_noop_on is None or self.flag_stores in self.flag_noop_on:
                staying = set(uids) if self.flag_noop_keep is None else set(self.flag_noop_keep)
        data: List[Any] = []
        for message in list(self._selected_messages()):
            if message.uid not in uids or message.uid in staying:
                continue
            seq = self._selected_messages().index(message) + 1
            target = message.flags if what == "FLAGS" else message.labels
            if sign == "+":
                target.update(values)
            else:
                target.difference_update(values)
                if what == "X-GM-LABELS" and "\\Trash" in bare and self._is_trash(self.selected):
                    self._selected_messages().remove(message)  # Gmail: no \Trash label, no longer in Trash
            if not silent:   # `.SILENT` means no untagged FETCH reply
                data.append(("%d (UID %d FLAGS (%s))" % (seq, message.uid, " ".join(sorted(message.flags)))).encode())
        return "OK", data if data else [None]

    def _is_trash(self, folder: str) -> bool:
        return "\\Trash" in self.attributes.get(folder, [])

    def _copy_to(self, message: FakeMessage, dest: str) -> FakeMessage:
        copy = FakeMessage(self._alloc(dest), message.headers, message.size, set(message.flags),
                           set(message.labels), message.promotion, message.internal_date, message.category,
                           set(message.also_in))
        self.folders[dest].append(copy)
        return copy

    def _copy_set(self, set_text: str, dest: str) -> List[Tuple[FakeMessage, FakeMessage]]:
        """Copy the messages of a UID set, in the order the command wrote them (a number twice, or one
        that does not exist, is ignored, like a server does). Destination numbers are handed out in that
        order. Returns (original, copy) pairs and, when the fake has UIDPLUS, sets the [COPYUID ...] answer
        (RFC 4315: source set and destination set list the same messages in the same order)."""
        done: List[Tuple[FakeMessage, FakeMessage]] = []
        seen: Set[int] = set()
        for uid in _uid_set(set_text):
            found = [m for m in self._selected_messages() if m.uid == uid]
            if uid in seen or not found:
                continue
            seen.add(uid)
            done.append((found[0], self._copy_to(found[0], dest)))
        if done and self.uidplus and self.report_copyuid:
            validity = self.uidvalidity[dest]
            sources, copies = [m.uid for m, _c in done], [c.uid for _m, c in done]
            if self.copyuid_filter is not None:
                text = self.copyuid_filter(validity, sources, copies)
            else:
                text = "%d %s %s" % (validity, _wire_set(sources), _wire_set(copies))
            if text is not None:
                self._untagged["COPYUID"] = [text.encode()]
        return done

    def _do_copy(self, set_text: str, dest: str, move: bool) -> None:
        for original, _copy in self._copy_set(set_text, dest):
            # MODEL (not verified against real Gmail beyond single messages): COPY into Trash moves the
            # message out of the folder it was copied from.
            if move or (self.gmail and self._is_trash(dest) and dest != self.selected):
                self._selected_messages().remove(original)

    def _faulty(self, set_text: str, dest: str, move: bool) -> Optional[Tuple[str, List[Any]]]:
        """`copy_then_no`: carry out a batch command and answer NO (see the module doc)."""
        uids = list(dict.fromkeys(_uid_set(set_text)))
        if not self.copy_then_no or self.copy_then_no_times < 1 or len(uids) < 2:
            return None
        self.copy_then_no_times -= 1
        first = next((m for m in self._selected_messages() if m.uid == uids[0]), None)
        todo = uids[1:] if self.copy_then_no == "all_but_first" else uids
        self._do_copy(_wire_set(todo), dest, move)
        self._untagged.pop("COPYUID", None)
        if self.copy_then_no == "all_first_stale" and first is not None and first not in self._selected_messages():
            self._selected_messages().append(first)
            self._selected_messages().sort(key=lambda m: m.uid)
            self._stale.add((self.selected, first.uid))
        return "NO", [b"[SERVERBUG] something went wrong"]

    def _lying(self, set_text: str, dest: str, move: bool) -> Optional[Tuple[str, List[Any]]]:
        """`lie`: answer OK without doing what was asked (see the module doc)."""
        self.copy_commands += 1
        if self.lie is None or (self.lie_on is not None and self.copy_commands not in self.lie_on):
            return None
        uids = list(dict.fromkeys(_uid_set(set_text)))
        if self.lie == "harmless":
            todo = uids
        else:
            keep = set(uids) if self.lie_keep is None else set(self.lie_keep)
            todo = [u for u in uids if u not in keep]
        if todo:
            self._do_copy(_wire_set(todo), dest, move)
        self._untagged.pop("COPYUID", None)
        if self.lie == "garbled":
            self._untagged["COPYUID"] = [b"garbled 1:x 7:?"]
        return "OK", [None]

    def _uid_copy(self, rest: str) -> Tuple[str, List[Any]]:
        tokens = _tokens(rest)
        if len(tokens) != 2 or tokens[0][0] != "a" or tokens[1][0] not in ("q", "a"):
            raise _imap_error("BAD copy needs a uid and one mailbox name")
        dest = tokens[1][1]
        if dest not in self.folders:
            return "NO", [b"[TRYCREATE] No such mailbox"]
        lying = self._lying(tokens[0][1], dest, False)
        if lying:
            return lying
        faulty = self._faulty(tokens[0][1], dest, False)
        if faulty:
            return faulty
        wanted = _uid_set(tokens[0][1])
        if self.gmail and self._is_trash(dest):
            # Gmail: copying a message that already carries the label adds nothing and says no [COPYUID]
            for message in list(self._selected_messages()):
                if (self.selected, message.uid) in self._stale and message.uid in wanted and \
                        any(c.headers == message.headers for c in self.folders[dest]):
                    self._stale.discard((self.selected, message.uid))
                    self._selected_messages().remove(message)
                    wanted = [u for u in wanted if u != message.uid]
        if wanted:
            self._do_copy(_wire_set(wanted), dest, False)
        return "OK", [None]

    def _uid_move(self, rest: str) -> Tuple[str, List[Any]]:
        if not self.move:
            raise _imap_error("BAD Command Argument Error. 11")
        tokens = _tokens(rest)
        if len(tokens) != 2 or tokens[0][0] != "a" or tokens[1][0] not in ("q", "a"):
            raise _imap_error("BAD move needs a uid and one mailbox name")
        refused = self._writable()
        if refused:
            return refused
        dest = tokens[1][1]
        if dest not in self.folders:
            return "NO", [b"[TRYCREATE] No such mailbox"]
        lying = self._lying(tokens[0][1], dest, True)
        if lying:
            return lying
        faulty = self._faulty(tokens[0][1], dest, True)
        if faulty:
            return faulty
        self._do_copy(tokens[0][1], dest, True)
        return "OK", [None]

    def _uid_expunge(self, rest: str) -> Tuple[str, List[Any]]:
        if not self.uidplus:
            raise _imap_error("BAD Command Argument Error. 11")
        tokens = _tokens(rest)
        if len(tokens) != 1 or tokens[0][0] != "a":
            raise _imap_error("BAD uid expunge needs a uid set")
        refused = self._writable()
        if refused:
            return refused
        uids = _uid_set(tokens[0][1])
        self.folders[self.selected] = [m for m in self._selected_messages()
                                       if not (m.uid in uids and "\\Deleted" in m.flags)]
        return "OK", [None]


def _imap_error_bytes(text: str) -> imaplib.IMAP4.error:
    # imaplib raises login failures with the server's reply as bytes, so tests see that form.
    return imaplib.IMAP4.error(text.encode())


def _imaplib_layout(parts: Sequence[Tuple[str, Any]]) -> List[Any]:
    """Arrange response parts the way imaplib returns them: each literal arrives as
    (text up to and including its {n} marker, literal), and the text after the last literal
    as a plain bytes item."""
    data: List[Any] = []
    text = ""
    for kind, value in parts:
        if kind == "t":
            text += value
        else:
            data.append(((text + "{%d}" % len(value)).encode("utf-8"), value))
            text = ""
    if text:
        data.append(text.encode("utf-8"))
    return data


def _label_wire(label: str) -> str:
    if label.startswith("\\") and re.fullmatch(r"\\[A-Za-z0-9]+", label):
        return label   # system labels such as \Inbox are bare atoms, as Gmail sends them
    if re.fullmatch(r"[A-Za-z0-9/._-]+", label):
        return label
    return '"' + label.replace("\\", "\\\\").replace('"', '\\"') + '"'
