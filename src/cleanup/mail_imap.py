# SPDX-License-Identifier: GPL-3.0-or-later
"""All IMAP traffic for CleanUp.

Safety rules this module keeps (the tests check each one against a fake server):
- Scanning opens the folder read-only and fetches header fields only with BODY.PEEK.
- Mail is only ever moved to the server's Trash folder, never deleted. Nothing here
  issues a plain EXPUNGE, and on Gmail nothing here issues EXPUNGE or \\Deleted at all.
- Write-ahead undo log: before each batch of up to _APPLY_BATCH messages is touched, one "pending" entry
  per message is saved, and the entries become "done" afterwards (saved with the next batch, and at the
  end). A crash therefore leaves a record of the changes that may or may not have happened, never a change
  with no record.
- Changes are made in batches (one re-check FETCH and one COPY/MOVE/STORE per batch). If a batch command
  is refused, that batch is redone message by message, so one bad message cannot fail the others.
- A change is counted as made, and its undo entry becomes "done", only after it was PROVEN: one read-only
  `UID SEARCH UID <set>` in the source folder says the moved messages are gone from it (for a Gmail label,
  one FETCH shows the label on each message). A server's OK is not proof: a message still in the folder is
  retried once, one at a time, and if it is still there it is reported as failed with no "done" entry.
- The answer to a batch COPY/MOVE ([COPYUID ...], RFC 4315) is only trusted after the Message-IDs found at
  the reported destination numbers have been compared with the ones recorded; a number that was not
  verified is never written to the undo log.
- Folder numbers (UIDVALIDITY) are recorded at scan time and checked again at apply time, and every
  message is re-read just before it is changed (same Message-ID, still unprotected), so a message
  that moved, was renumbered or was starred after the preview is left alone.
- Sender cleanup (`scan_sender_candidates`, `_judge` with a "sender" action) is the ONE path that moves mail Gmail
  marked Important, because the user named the sender (see mail_plan.plan_sender_trash). It reads the Sent folder
  first and fails closed, matches the From address locally, and repeats every other protection at apply time.
- Mark as read (`markread_candidates`, `apply_markread`) changes ONE flag (`\\Seen`, added with
  `STORE +FLAGS.SILENT`) and nothing else: no message is moved, copied or deleted. It follows the same write-ahead and
  proof rules (a message counts as marked only after `UID SEARCH UID <set> UNSEEN` no longer lists it), and its undo
  (`_undo_markread`) removes `\\Seen` again from exactly the messages the log names.
- The connection is never closed with CLOSE, because CLOSE silently expunges every
  message flagged \\Deleted in the selected folder, including ones flagged by the user.
"""
from __future__ import annotations

import base64
import imaplib
import re
import ssl
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .mail_plan import (Correspondents, category_age_days, is_protected_state, is_sender_protected, is_trash_protected,
                        match_sender_entry, parse_message_info, plan_sender_trash, plan_trash)
from .models import (PRIMARY_CATEGORY, SENDER_REASON, TRASH_CATEGORIES, ApplyResult, Credentials, LabelAction,
                     MarkReadSearch, MessageInfo, Report, Rules, TrashAction)
from .rules import check_category, check_markread_category, check_server_categories, parse_categories
from .safety import account_fingerprint, scrub
from .undo import UndoError, UndoLog

_SCAN_CHUNK = 200
_APPLY_BATCH = 50           # messages per re-check FETCH / COPY / MOVE / STORE, and per undo command
_MARK_BATCH = 500           # messages per `STORE +FLAGS.SILENT (\\Seen)` (and per undo STORE) of `markread`
_VERIFY_EVERY = 500         # destination checks (see _flush_checks) are collected and done together
_FETCH_IDS_MAX = 500        # most message numbers in one Message-ID FETCH
_MAX_SET = 100000           # a [COPYUID] set that expands to more numbers than this is not used
_LOOKUP_MAX = 100           # most moved messages per run looked up in their destination by Message-ID (no [COPYUID])
_GONE = "the message is no longer in the folder"
_HEADER_FIELDS = "FROM SUBJECT DATE LIST-UNSUBSCRIBE MESSAGE-ID"
_GMAIL_TRASH = "[Gmail]/Trash"
_GMAIL_SENT = "[Gmail]/Sent Mail"   # used when the server's LIST names no folder with the \Sent attribute
SENT_SCAN_LIMIT = 5000      # newest messages of the Sent folder read to learn who the user has written to
_CANNOT_REMOVE = "server cannot expunge a single message safely"
_NOT_MOVED = "the server answered OK but the message is still in the folder"
_NOT_LABELLED = "the server answered OK but the label is not on the message"
_UNCONFIRMED = "could not confirm that the change was made (the check was refused); the undo file marks it pending"
_NEVER_MOVED = "the message was never moved"
_NOT_MARKED = "the server answered OK but the message is still unread"
_MAX_ERROR_LENGTH = 300

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
# IMAP dates (RFC 3501 "date") always use these English abbreviations, whatever the user's locale is:
# never build them with strftime("%b"), which follows the locale.
_IMAP_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class MailError(Exception):
    """A mail-server problem. The text is already scrubbed of the password."""


class PrimaryUnavailable(MailError):
    """Primary or sender cleanup cannot be done safely (the Sent folder could not be read, so the people the user
    has written to are unknown). It fails closed: nothing is searched or moved. The command line exits with 1."""


class ConnectionLost(MailError):
    """The connection died, so the rest of a batch cannot be attempted. The message being
    changed at that moment may or may not have been moved."""


class FolderChanged(MailError):
    """The server renumbered a folder (UIDVALIDITY) since it was read, so the message numbers in
    a preview mean nothing now. Raised before anything is changed: preview again."""


class _CopiedNotRemoved(MailError):
    """A fallback move copied the message but could not remove the original.
    `copy` is (uidvalidity, uid) of the new copy when the server said so."""

    def __init__(self, message: str, copy: Optional[Tuple[int, int]]) -> None:
        super().__init__(message)
        self.copy = copy


class _BatchKind:
    """What differs between the kinds of batched change (trash, Gmail label, label by move).

    protect  -- "trash", "move" or "none": which protection test the re-check applies
    prepare  -- (action) -> "" or the reason to skip it; raises MailError for an action that is invalid
    entry    -- (action, re-checked message) -> the undo-log entry, state "pending"; may raise MailError
    group    -- (action) -> key; actions with the same key share one change command
    send     -- (key, sorted uids) -> {source uid: (uidvalidity, new uid)} for moves, else None; raises MailError
    moves    -- the change copies messages to another folder (so a [COPYUID] answer is expected)
    """

    def __init__(self, protect: str, prepare: Callable[[Any], str], entry: Callable[[Any, MessageInfo], Dict[str, Any]],
                 group: Callable[[Any], Any], send: Callable[[Any, Sequence[int]], Any], moves: bool) -> None:
        self.protect = protect
        self.prepare = prepare
        self.entry = entry
        self.group = group
        self.send = send
        self.moves = moves


# ---------------------------------------------------------------- names

def _utf7_encode(text: str) -> str:
    """IMAP modified UTF-7 (RFC 3501 5.1.3): the only way to send non-ASCII folder names."""
    out: List[str] = []
    run: List[str] = []

    def flush() -> None:
        if run:
            raw = "".join(run).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",") + "-")
            del run[:]

    for char in text:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            run.append(char)
    flush()
    return "".join(out)


def _utf7_decode(wire: str) -> str:
    def replace(match: "re.Match[str]") -> str:
        chunk = match.group(1)
        if not chunk:
            return "&"
        try:
            padded = chunk.replace(",", "/") + "=" * (-len(chunk) % 4)
            return base64.b64decode(padded).decode("utf-16-be")
        except ValueError:  # not valid modified UTF-7: show it as the server sent it
            return match.group(0)

    return re.sub(r"&([^-]*)-", replace, wire)


def _quote_string(text: str) -> str:
    """Double-quote text for the wire. Control characters are refused, not stripped:
    a line break in a name could otherwise start a second IMAP command."""
    if _CONTROL.search(text):
        raise MailError("A folder or label name contains a control character, so it was not used.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quote_name(name: str) -> str:
    if not name:
        raise MailError("A folder or label name is empty, so it was not used.")
    _quote_string(name)  # refuse control characters before encoding hides them
    return _quote_string(_utf7_encode(name))


def _label_atom(name: str) -> str:
    """A label name for STORE. System labels (a leading backslash, such as \\Trash) are bare atoms:
    quoted, the same text names a user label that merely looks like it."""
    if re.fullmatch(r"\\[A-Za-z0-9]+", name):
        return name
    return _quote_name(name)


def _parse_internaldate(value: Any) -> Optional[datetime]:
    match = re.fullmatch(r"\s*(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})\s*",
                         value if isinstance(value, str) else "")
    if not match or match.group(2).lower() not in _MONTHS:
        return None
    sign = -1 if match.group(7) == "-" else 1
    try:
        zone = timezone(sign * timedelta(hours=int(match.group(8)), minutes=int(match.group(9))))
        return datetime(int(match.group(3)), _MONTHS.index(match.group(2).lower()) + 1, int(match.group(1)),
                        int(match.group(4)), int(match.group(5)), int(match.group(6)), tzinfo=zone)
    except (ValueError, OverflowError):
        return None


def _imap_date(when: datetime) -> str:
    """`when` as an IMAP search date, DD-Mon-YYYY, with an English month name in any locale."""
    return "%02d-%s-%04d" % (when.day, _IMAP_MONTHS[when.month - 1], when.year)


def _same_folder(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def _where(entry_folder: Any, uid: Any) -> str:
    """Short name for a message in error lists. Control characters never reach the output."""
    return "%s UID %s" % (_CONTROL.sub("?", str(entry_folder)), _CONTROL.sub("?", str(uid)))


# ---------------------------------------------------------------- response parsing

class _Literal(str):
    """Text that arrived as an IMAP literal: it is raw, so it must not be unquoted again."""


def _text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", "replace")
    if isinstance(data, str):
        return data
    return " ".join(part for part in (_text(item) for item in data) if part)


def _unquote(token: str) -> str:
    if isinstance(token, _Literal):
        return str(token)
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return re.sub(r"\\(.)", r"\1", token[1:-1])
    return token


_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|\{\d+\}|[^\s()"{\[]+(?:\[[^\]]*\])?', re.S)


def _parse_sexpr(text: str) -> List[Any]:
    """Tokens of an IMAP response as nested lists. Tolerates a missing closing paren."""
    stack: List[List[Any]] = [[]]
    for token in _TOKEN.findall(text):
        if token == "(":
            stack.append([])
        elif token == ")":
            if len(stack) > 1:
                done = stack.pop()
                stack[-1].append(done)
        else:
            stack[-1].append(token)
    while len(stack) > 1:
        done = stack.pop()
        stack[-1].append(done)
    return stack[0]


# imaplib hands each literal back as (text up to and including "{n}", literal bytes). We put a
# marker token "\0<index>" where the literal was, so the response can be read as one expression.
_LITERAL_TAIL = re.compile(r"\{\d+\}\s*$")
_LITERAL_REF = re.compile(r'^"\x00(\d+)"$')
_RESPONSE_START = re.compile(r"\s*\d+ \(")


def _resolve(node: Any, literals: List[bytes]) -> Any:
    if isinstance(node, list):
        return [_resolve(child, literals) for child in node]
    match = _LITERAL_REF.match(node) if isinstance(node, str) else None
    if match and int(match.group(1)) < len(literals):
        return _Literal(literals[int(match.group(1))].decode("utf-8", "replace"))
    return node


def _fetch_fields(text: str, literals: List[bytes]) -> Tuple[Dict[str, Any], bytes]:
    top = _parse_sexpr(text)
    items = next((item for item in top if isinstance(item, list)), [])
    fields: Dict[str, Any] = {}
    header = b""
    i = 0
    while i < len(items):
        key = items[i]
        i += 1
        if not isinstance(key, str):
            continue
        if key.upper().startswith("BODY["):
            if i < len(items):
                value = items[i]
                i += 1
                match = _LITERAL_REF.match(value) if isinstance(value, str) else None
                if match and int(match.group(1)) < len(literals):
                    header = literals[int(match.group(1))]
                elif isinstance(value, str):
                    header = _unquote(value).encode("utf-8", "replace")
            continue
        if i < len(items):
            fields[key.upper()] = _resolve(items[i], literals)
            i += 1
    return fields, header


def _parse_fetch(data: Any) -> List[Tuple[Dict[str, Any], bytes]]:
    """One (fields, header bytes) per FETCH response.

    imaplib returns a response with literals as several items: (text, literal) tuples and plain
    bytes between them. Items are grouped by the "<n> (" that starts every response, and the
    literals are spliced back into the response they belong to. Treating each tuple as a response
    of its own once made a label that arrived as a literal look like a header and then vanish."""
    texts: List[str] = []
    literal_lists: List[List[bytes]] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            text, literal = _text(item[0]), bytes(item[1] or b"")
        elif isinstance(item, (bytes, bytearray)):
            text, literal = _text(item), None
        else:
            continue
        if _RESPONSE_START.match(text):
            texts.append("")
            literal_lists.append([])
        elif not texts:
            continue  # the tail of a response we never saw the start of
        if literal is not None:
            text = _LITERAL_TAIL.sub('"\x00%d"' % len(literal_lists[-1]), text)
            literal_lists[-1].append(literal)
        texts[-1] += " " + text
    return [_fetch_fields(text, literals) for text, literals in zip(texts, literal_lists)]


def _as_int(value: Any) -> int:
    return int(value) if isinstance(value, str) and value.isdigit() else 0


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _parse_uids(data: Any) -> List[int]:
    return [int(n) for n in re.findall(r"\d+", _text(data))]


def _compress_uids(uids: Iterable[int]) -> str:
    """A UID set for the wire: sorted, no duplicates, runs written as ranges (5,9:12)."""
    numbers = sorted(set(uids))
    parts: List[str] = []
    i = 0
    while i < len(numbers):
        j = i
        while j + 1 < len(numbers) and numbers[j + 1] == numbers[j] + 1:
            j += 1
        parts.append(str(numbers[i]) if i == j else "%d:%d" % (numbers[i], numbers[j]))
        i = j + 1
    return ",".join(parts)


def _expand_uid_set(text: str) -> Optional[List[int]]:
    """The numbers of an IMAP UID set (`304,319:320`) in the order written, or None if it is not a plain
    set of numbers (a `*`, junk, or more than _MAX_SET numbers). A range may be written either way round."""
    numbers: List[int] = []
    for part in text.split(","):
        low, colon, high = part.partition(":")
        if not (low.isdigit() and (not colon or high.isdigit())) or not low.isascii() or not high.isascii():
            return None
        first, last = int(low), (int(high) if colon else int(low))
        if first < 1 or last < 1:
            return None
        step = 1 if last >= first else -1
        if abs(last - first) + 1 + len(numbers) > _MAX_SET:
            return None
        numbers.extend(range(first, last + step, step))
    return numbers


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


_LIST_LINE = re.compile(r'\(([^)]*)\)\s+(NIL|"(?:[^"\\]|\\.)*")\s+(.*)$', re.S)


def _parse_list(data: Any) -> List[Tuple[List[str], Optional[str], str]]:
    """(attributes, delimiter, name) for each LIST line; the name is decoded from modified UTF-7."""
    folders = []
    for item in data or []:
        literal = None
        if isinstance(item, tuple):
            line, literal = _text(item[0]), _text(item[1])
        elif isinstance(item, (bytes, bytearray)):
            line = _text(item)
        else:
            continue
        match = _LIST_LINE.match(line)
        if not match:
            continue
        delimiter = None if match.group(2) == "NIL" else _unquote(match.group(2))
        name = literal if literal is not None else _unquote(match.group(3).strip())
        folders.append((match.group(1).split(), delimiter, _utf7_decode(name)))
    return folders


def add_server_counts(report: Report, session: Any, rules: Rules) -> None:
    """Fill the whole-folder numbers of a report: how many messages the folder holds, how many match the trash
    search on the server and, on Gmail, how many are older than each category's minimum age. They are extras:
    when the server refuses a question the field stays unset (0 / None) and the report simply leaves that line
    out; a failure here never breaks the report."""
    try:
        report.inbox_total = int(session.folder_size(rules))
    except Exception:
        pass
    try:
        report.trash_candidates = len(session.trash_candidate_uids(rules))
        if session.is_gmail:
            report.trash_categories = list(rules.trash_categories)
    except Exception:
        pass
    try:
        if session.is_gmail is True:
            counts: List[Tuple[str, int, int]] = []
            for category in TRASH_CATEGORIES:
                if category == PRIMARY_CATEGORY and category not in rules.trash_categories:
                    continue   # Primary is opt-in by name: its count is only asked for when it was selected
                try:
                    counts.append((category, category_age_days(rules, category),
                                   session.category_count(rules, category)))
                except Exception:
                    pass   # this category's line is left out; the others still show
            report.category_counts = counts or None
    except Exception:
        pass


def _pick_category(found_in: Sequence[str], rules: Rules) -> str:
    """The category to plan a message under when the server found it in several selected ones (it should be
    one tab, but a message can carry two category labels). The STRICTEST wins: the longest minimum age, then
    updates (which also has the subject filter), then the order they were asked for."""
    return max(found_in, key=lambda c: (category_age_days(rules, c), c == "updates", -list(found_in).index(c)))


# ---------------------------------------------------------------- connecting

def _verifying_ssl_factory(host: str, port: int, timeout: float) -> imaplib.IMAP4:
    # imaplib.IMAP4_SSL on its own does NOT check the server certificate, which would let
    # anyone on the network read the app password. Always pass a verifying context.
    return imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=timeout)


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, imaplib.IMAP4.error):
        return _text(list(exc.args))
    return str(exc)


def _check_sign_in_text(creds: Credentials) -> None:
    """Refuse sign-in text that could break the LOGIN command, before anything is sent.
    The messages are fixed text: they never repeat any part of what was typed."""
    for text in (creds.username, creds.password):
        if _CONTROL.search(text):
            raise MailError("Sign-in details cannot contain control characters.")
    if not creds.password.isascii():
        raise MailError("App passwords must be plain ASCII.")
    if not creds.username.isascii():
        raise MailError("The address must be plain ASCII.")


class MailSession:
    def __init__(self, conn: Any, secrets: Sequence[str] = ()) -> None:
        self._conn = conn
        self._secrets = [s for s in secrets if s]
        self._capabilities: Optional[Set[str]] = None
        self._folders: Optional[List[Tuple[List[str], Optional[str], str]]] = None
        self._trash: Optional[str] = None
        self._selected: Optional[Tuple[str, bool]] = None
        self._created: Set[str] = set()
        self._validity: Dict[str, int] = {}                  # folder -> UIDVALIDITY at its last SELECT
        self._exists: Dict[str, int] = {}                    # folder -> message count at its last SELECT
        self._scanned: Dict[Tuple[str, int, int], str] = {}  # (folder, uidvalidity, uid) -> Message-ID
        self._copies: Dict[Tuple[str, int, int], Tuple[int, int]] = {}  # copied, original not removed yet
        self._rules: Optional[Rules] = None                  # what the last scan used
        # Who the user has written to (Sent folder To/Cc), read once per session and only when Primary is cleaned.
        self._correspondents: Optional[Correspondents] = None
        # Destination numbers of moved messages not yet compared with their Message-ID (see _flush_checks):
        # (undo entry, Message-ID, destination folder, destination UIDVALIDITY, destination uid)
        self._checks: List[Tuple[Dict[str, Any], str, str, int, int]] = []
        # Moved messages whose destination number is unknown: (undo entry), looked up by Message-ID at the next flush.
        self._lookups: List[Dict[str, Any]] = []
        self._looked = 0      # how many such lookups this run has made (capped at _LOOKUP_MAX)
        # moved, destination not verified ("absent": also not found in the destination by Message-ID)
        self._unchecked: Dict[str, int] = {"missing": 0, "different": 0, "absent": 0}
        self._recovered = 0   # messages found already moved after their batch was refused (see _settle_gone)
        self._recovered_late = 0   # the same, after a batch the proof check could not confirm (see _prove_batch)
        self._account = ""
        # Folders this session really created (not ones that already existed), in order.
        self.created_folders: List[str] = []
        # (message, why) for every message the last apply left alone on purpose.
        self.skip_reasons: List[Tuple[str, str]] = []

    @classmethod
    def connect(cls, creds: Credentials, factory: Any = None, timeout: float = 30.0) -> "MailSession":
        """Open a verified TLS connection and sign in. `factory` is for tests."""
        secrets = [creds.password]
        factory = factory or _verifying_ssl_factory
        _check_sign_in_text(creds)

        def fail(message: str, exc: BaseException) -> MailError:
            detail = " ".join(scrub(_error_detail(exc), secrets).split())[:_MAX_ERROR_LENGTH]
            return MailError(scrub(message, secrets) + (" (%s)" % detail if detail else ""))

        # The error is raised after the except block, so it carries no reference to the
        # original exception, whose text could still contain the password.
        error: Optional[MailError] = None
        try:
            conn = factory(creds.host, creds.port, timeout=timeout)
        except (imaplib.IMAP4.error, OSError, UnicodeError) as exc:
            error = fail("Could not connect to %s on port %s. Check the host, the port and your network."
                         % (creds.host, creds.port), exc)
        if error is not None:
            raise error
        try:
            # imaplib quotes the password but sends the user name as it is, so quote it here.
            conn.login(_quote_string(creds.username), creds.password)
        except imaplib.IMAP4.error as exc:
            message = "Sign-in failed. Check the address and app password."
            if any(char.isspace() for char in creds.password):
                # Fixed text: it never repeats the password. Providers often show app passwords in groups.
                message += " The password contains spaces; app passwords are often shown in groups, so try it without them."
            error = fail(message, exc)
        except (OSError, UnicodeError) as exc:
            error = fail("The connection failed while signing in.", exc)
        if error is not None:
            _quiet_logout(conn)
            raise error
        session = cls(conn, secrets)
        session._account = account_fingerprint(creds.host, creds.username)
        return session

    # ------------------------------------------------------------ plumbing

    def _error(self, what: str, detail: str, cls: type = MailError) -> MailError:
        text = scrub("%s failed: %s" % (what, detail), self._secrets)
        return cls(" ".join(text.split())[:_MAX_ERROR_LENGTH])

    def _raw(self, what: str, method: str, *args: Any, **kwargs: Any) -> Tuple[str, Any]:
        try:
            return getattr(self._conn, method)(*args, **kwargs)
        except (imaplib.IMAP4.abort, OSError) as exc:
            raise self._error(what, _error_detail(exc), ConnectionLost) from None
        except (imaplib.IMAP4.error, UnicodeError) as exc:
            raise self._error(what, _error_detail(exc)) from None

    def _cmd(self, what: str, method: str, *args: Any, **kwargs: Any) -> Any:
        typ, data = self._raw(what, method, *args, **kwargs)
        if typ != "OK":
            raise self._error(what, _text(data) or typ)
        return data

    def _uid(self, what: str, *args: Any) -> Any:
        return self._cmd(what, "uid", *args)

    @property
    def _caps(self) -> Set[str]:
        if self._capabilities is None:
            self._capabilities = set(_text(self._cmd("CAPABILITY", "capability")).upper().split())
        return self._capabilities

    @property
    def is_gmail(self) -> bool:
        return "X-GM-EXT-1" in self._caps

    def _list(self) -> List[Tuple[List[str], Optional[str], str]]:
        if self._folders is None:
            self._folders = _parse_list(self._cmd("Listing folders", "list"))
        return self._folders

    @property
    def trash_folder(self) -> str:
        if self._trash is None:
            for attrs, _delimiter, name in self._list():
                if "\\trash" in (a.lower() for a in attrs):
                    self._trash = name
                    break
            else:
                if not self.is_gmail:
                    raise MailError("no Trash folder found")
                self._trash = _GMAIL_TRASH
        return self._trash

    @property
    def sent_folder(self) -> str:
        """The Sent folder: the one the server marks \\Sent, else Gmail's "[Gmail]/Sent Mail"."""
        for attrs, _delimiter, name in self._list():
            if "\\sent" in (a.lower() for a in attrs):
                return name
        return _GMAIL_SENT

    @property
    def correspondents(self) -> Optional[Correspondents]:
        """Who the user has written to, once `load_correspondents` has read the Sent folder (else None)."""
        return self._correspondents

    def load_correspondents(self, purpose: str = "Primary cleanup") -> Correspondents:
        """Read the Sent folder, once per session, READ-ONLY (EXAMINE; BODY.PEEK of the To and Cc headers of the
        newest SENT_SCAN_LIMIT messages, 200 per FETCH), and remember every address written to.

        Primary cleanup and sender cleanup (`purpose` names which, for the message) depend on this: if the folder
        cannot be read the result is PrimaryUnavailable and nothing is planned or moved (fail closed). A lost
        connection stays ConnectionLost."""
        if self._correspondents is not None:
            return self._correspondents
        try:
            folder = self.sent_folder
            self._select(folder, True)
            uids = sorted(set(_parse_uids(self._uid("Reading the Sent folder", "SEARCH", "ALL"))))
            uids = uids[-SENT_SCAN_LIMIT:]
            headers: List[bytes] = []
            for start in range(0, len(uids), _SCAN_CHUNK):
                part = uids[start:start + _SCAN_CHUNK]
                data = self._uid("Reading the Sent folder", "FETCH", _compress_uids(part),
                                 "(BODY.PEEK[HEADER.FIELDS (TO CC)])")
                headers.extend(header for _fields, header in _parse_fetch(data))
        except ConnectionLost:
            raise
        except MailError as exc:
            raise PrimaryUnavailable(
                "%s needs the Sent folder, to leave mail from people you have written to alone, and "
                "it could not be read (%s). Nothing was searched or moved." % (purpose, exc)) from None
        self._correspondents = Correspondents.from_headers(headers)
        return self._correspondents

    def _response(self, code: str) -> List[Any]:
        """Data of an untagged response or response code (imaplib forgets it once read)."""
        getter = getattr(self._conn, "response", None)
        if getter is None:
            return []
        try:
            _typ, data = getter(code)
        except (imaplib.IMAP4.error, OSError):
            return []
        return [item for item in (data or []) if item is not None]

    def _select(self, folder: str, readonly: bool) -> None:
        if self._selected == (folder, readonly):
            return
        self._selected = None
        data = self._cmd("Opening folder", "select", _quote_name(folder), readonly=readonly)
        count = _text(data).strip()   # imaplib returns the EXISTS count of the folder
        if count.isdigit():
            self._exists[folder] = int(count)
        else:
            self._exists.pop(folder, None)
        found = self._response("UIDVALIDITY")
        number = _as_int(_text(found[-1]).strip()) if found else 0
        if number == 0 and isinstance(self._conn, imaplib.IMAP4):
            # Without it a message number can mean a different message after the server renumbers.
            raise MailError("The mail server did not report a folder version (UIDVALIDITY), "
                            "so changes cannot be made safely.")
        self._validity[folder] = number
        self._selected = (folder, readonly)

    def _need_same_validity(self, folder: str, wanted: int, what: str) -> None:
        """Raise unless `folder` (just selected) still has the UIDVALIDITY the message numbers came from.
        0 on the server side means a test fake that does not report it."""
        now = self._validity.get(folder, 0)
        if now and wanted != now:
            raise FolderChanged("%s: the folder '%s' was renumbered on the server since it was read. "
                                "Nothing was changed. Preview again." % (what, _CONTROL.sub("?", folder)))

    def _search_message_id(self, message_id: str) -> List[int]:
        data = self._uid("Searching", "SEARCH", "HEADER", "Message-ID", _quote_string(message_id))
        return _parse_uids(data)

    def _recheck_items(self, unsubscribe: bool = False) -> Tuple[bool, str]:
        """The FETCH items of the apply-time re-check. `unsubscribe` adds the List-Unsubscribe header (one more
        header name in the same command) for Primary actions, which are only moved while they still have it."""
        gmail = self.is_gmail
        return gmail, "(UID FLAGS%s BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM%s)])" % (
            " X-GM-LABELS" if gmail else "", " LIST-UNSUBSCRIBE" if unsubscribe else "")

    @staticmethod
    def _recheck_info(folder: str, uid: int, fields: Dict[str, Any], header: bytes, gmail: bool) -> MessageInfo:
        flags = fields.get("FLAGS")
        labels = fields.get("X-GM-LABELS") if gmail else []
        unknown = not isinstance(flags, list) or not isinstance(labels, list)
        return parse_message_info(
            uid, folder, header, 0,
            [f for f in (flags if isinstance(flags, list) else []) if isinstance(f, str)],
            [_utf7_decode(_unquote(f)) for f in (labels if isinstance(labels, list) else [])
             if isinstance(f, str)],
            protected_unknown=unknown)

    def _refresh(self, folder: str, uid: int, unsubscribe: bool = False) -> Optional[MessageInfo]:
        """Read the CURRENT flags, labels, Message-ID and sender of one message (None: it is gone).
        Anything unreadable is reported as protected_unknown, which callers treat as protected."""
        gmail, items = self._recheck_items(unsubscribe)
        data = self._uid("Re-checking", "FETCH", str(uid), items)
        for fields, header in _parse_fetch(data):
            if _as_int(fields.get("UID")) != uid:
                continue
            return self._recheck_info(folder, uid, fields, header, gmail)
        return None

    def _refresh_many(self, folder: str, uids: Sequence[int], unsubscribe: bool = False) -> Dict[int, MessageInfo]:
        """`_refresh` for many messages of the selected folder with ONE FETCH. A message missing from the
        answer is missing from the result (it is gone)."""
        gmail, items = self._recheck_items(unsubscribe)
        wanted = set(uids)
        found: Dict[int, MessageInfo] = {}
        data = self._uid("Re-checking", "FETCH", _compress_uids(uids), items)
        for fields, header in _parse_fetch(data):
            uid = _as_int(fields.get("UID"))
            if uid in wanted:
                found[uid] = self._recheck_info(folder, uid, fields, header, gmail)
        return found

    def _message_ids(self, uids: Sequence[int]) -> Dict[int, str]:
        """Message-ID of each given message of the selected folder (read-only BODY.PEEK of that one header).
        A number the server did not answer for is missing from the result."""
        ordered = sorted(set(uids))
        found: Dict[int, str] = {}
        for start in range(0, len(ordered), _FETCH_IDS_MAX):
            part = ordered[start:start + _FETCH_IDS_MAX]
            wanted = set(part)
            data = self._uid("Checking", "FETCH", _compress_uids(part), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for fields, header in _parse_fetch(data):
                uid = _as_int(fields.get("UID"))
                if uid in wanted:
                    found[uid] = parse_message_info(uid, "", header, 0, [], []).message_id
        return found

    # ------------------------------------------------------------ scan

    def _fetch_headers(self, folder: str, validity: int, chunk: Sequence[int], gmail: bool,
                       categories: Dict[int, str]) -> Dict[int, MessageInfo]:
        """Read the header fields of one chunk of messages (BODY.PEEK, nothing is marked as read) and
        remember their Message-IDs for the re-check at apply time. `categories` maps a message number to the
        Gmail category the search found it in (promotions also sets is_promotion)."""
        items = "(UID FLAGS INTERNALDATE RFC822.SIZE%s BODY.PEEK[HEADER.FIELDS (%s)])" % (
            " X-GM-LABELS" if gmail else "", _HEADER_FIELDS)
        wanted = set(chunk)
        found: Dict[int, MessageInfo] = {}
        data = self._uid("Reading headers", "FETCH", ",".join(str(u) for u in chunk), items)
        for fields, header in _parse_fetch(data):
            uid = _as_int(fields.get("UID"))
            if uid not in wanted:
                continue  # an unrelated status update the server sent along
            raw_flags = fields.get("FLAGS")
            raw_labels = fields.get("X-GM-LABELS")
            # Fail closed: a message whose flags (or, on Gmail, labels) did not come back
            # might be starred or important, so it must never be treated as unprotected.
            unknown = not isinstance(raw_flags, list) or (gmail and not isinstance(raw_labels, list))
            flags = [f for f in _as_list(raw_flags) if isinstance(f, str)]
            labels = [_utf7_decode(_unquote(f)) for f in _as_list(raw_labels) if isinstance(f, str)]
            raw_date = fields.get("INTERNALDATE")
            category = categories.get(uid, "")
            info = parse_message_info(
                uid, folder, header, _as_int(fields.get("RFC822.SIZE")), flags, labels, category == "promotions",
                uidvalidity=validity,
                internal_date=_parse_internaldate(_unquote(raw_date)) if isinstance(raw_date, str) else None,
                protected_unknown=unknown, category=category)
            found[uid] = info
            self._scanned[(folder, validity, uid)] = info.message_id
        return found

    def scan(self, rules: Rules) -> List[MessageInfo]:
        """Read the headers of the NEWEST `rules.scan_limit` messages of the folder (used by label and report).
        Trash uses scan_trash_candidates instead, which searches the whole folder for old mail."""
        self._rules = rules
        if rules.scan_limit <= 0:
            return []
        folder = rules.scan_folder
        self._select(folder, True)
        validity = self._validity.get(folder, 0)
        uids = sorted(set(_parse_uids(self._uid("Searching", "SEARCH", "ALL"))))[-rules.scan_limit:]
        gmail = self.is_gmail
        categories: Dict[int, str] = {}
        if gmail:
            # Promotions are always tagged (as before); so is every category the rules select, so the report
            # counts what `trash` would. One search per category, no age: the tags only mark the newest messages.
            # Primary is left out: its bulk-mail test needs the Sent folder, which a read-only scan does not read.
            wanted = ["promotions"] + [c for c in parse_categories(rules.trash_categories)
                                       if c not in ("promotions", PRIMARY_CATEGORY)]
            hits: Dict[int, List[str]] = {}
            for category in wanted:
                for uid in set(_parse_uids(self._uid("Searching", "SEARCH", "X-GM-RAW", '"category:%s"' % category))):
                    hits.setdefault(uid, []).append(category)
            categories = {uid: _pick_category(found_in, rules) for uid, found_in in hits.items()}
        found: Dict[int, MessageInfo] = {}
        for start in range(0, len(uids), _SCAN_CHUNK):
            found.update(self._fetch_headers(folder, validity, uids[start:start + _SCAN_CHUNK], gmail, categories))
        return [found[uid] for uid in sorted(found)]

    def folder_size(self, rules: Rules) -> int:
        """Number of messages in `rules.scan_folder`. It comes from the EXISTS count the server sends when
        the folder is opened, so no extra command is needed once the folder has been read."""
        folder = rules.scan_folder
        self._select(folder, True)
        if folder not in self._exists:  # the server did not say: count them
            self._exists[folder] = len(set(_parse_uids(self._uid("Searching", "SEARCH", "ALL"))))
        return self._exists[folder]

    def _trash_search(self, rules: Rules, now: Optional[datetime] = None,
                      for_cleaning: bool = False) -> Tuple[List[int], Dict[int, str]]:
        """(candidate numbers oldest first, {number: category it will be planned under}) for the trash search.

        Gmail: one `UID SEARCH X-GM-RAW "category:<c> older_than:<N>d"` per selected category, each with that
        category's own minimum age, joined without duplicates. A message found under two categories is planned
        under the stricter one (`_pick_category`). Other servers: one `SEARCH BEFORE <DD-Mon-YYYY>`, no categories.

        `for_cleaning` is set when the messages found will be planned for moving (not just counted): if Primary is
        among the categories, the Sent folder is read FIRST, and when that fails nothing is searched."""
        gmail = self.is_gmail
        categories = parse_categories(rules.trash_categories, "trash_categories")   # unknown names: never sent
        check_server_categories(categories, gmail)
        if for_cleaning and PRIMARY_CATEGORY in categories:
            self.load_correspondents()
        folder = rules.scan_folder
        self._select(folder, True)
        if gmail:
            hits: Dict[int, List[str]] = {}
            for category in categories:
                query = '"category:%s older_than:%dd"' % (category, category_age_days(rules, category))
                for uid in set(_parse_uids(self._uid("Searching", "SEARCH", "X-GM-RAW", query))):
                    hits.setdefault(uid, []).append(category)
            return sorted(hits), {uid: _pick_category(found_in, rules) for uid, found_in in hits.items()}
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        cutoff = current.astimezone(timezone.utc) - timedelta(days=rules.older_than_days)
        data = self._uid("Searching", "SEARCH", "BEFORE", _imap_date(cutoff))
        return sorted(set(_parse_uids(data))), {}

    def trash_candidate_uids(self, rules: Rules, now: Optional[datetime] = None) -> List[int]:
        """Numbers of the messages in the whole folder that are older than their category's minimum age, oldest
        first, as the SERVER counts them (read-only; nothing is fetched).

        Gmail: the categories in `rules.trash_categories` (default: promotions), each searched with its own age
        (`category_age_days`); a message in two of them is counted once. Other servers: every message that
        arrived before the cutoff date (`SEARCH BEFORE <DD-Mon-YYYY>`, age = `older_than_days`); the planner
        then keeps only the ones with a List-Unsubscribe header, because searching headers on the
        server is far too slow on large mailboxes. Anything but promotions on another server is an error."""
        return self._trash_search(rules, now)[0]

    def sender_candidate_uids(self, rules: Rules, entries: Sequence[str], age_days: int,
                              now: Optional[datetime] = None) -> List[int]:
        """Numbers of the messages the SERVER says come from the named senders and are older than `age_days`, oldest
        first (read-only; nothing is fetched). One search per entry, joined without duplicates.

        Gmail: `UID SEARCH X-GM-RAW "from:<entry> older_than:<N>d"`; other servers:
        `UID SEARCH FROM "<entry>" BEFORE <DD-Mon-YYYY>` (English month names, cutoff = now in UTC minus the age).
        The server's idea of "from" is looser than ours (a substring on IMAP), so the caller must check the From
        address again locally (plan_sender_trash does); nothing here is trusted on its own."""
        self._select(rules.scan_folder, True)
        found: Set[int] = set()
        if self.is_gmail:
            for entry in entries:
                found.update(_parse_uids(self._uid("Searching", "SEARCH", "X-GM-RAW",
                                                   _quote_string("from:%s older_than:%dd" % (entry, age_days)))))
        else:
            current = now if now is not None else datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            cutoff = _imap_date(current.astimezone(timezone.utc) - timedelta(days=age_days))
            for entry in entries:
                found.update(_parse_uids(self._uid("Searching", "SEARCH", "FROM", _quote_string(entry),
                                                   "BEFORE", cutoff)))
        return sorted(found)

    def scan_sender_candidates(self, rules: Rules, entries: Sequence[str], age_days: int,
                               now: Optional[datetime] = None) -> Tuple[List[MessageInfo], int]:
        """SENDER mode (see mail_plan.plan_sender_trash): read the headers of the OLDEST messages the server finds
        for the named senders until `rules.max_per_run` of them are eligible, `rules.scan_limit` have been read, or
        none are left. Returns (the messages read, in UID order; the number of candidates the server reported).

        The Sent folder is read FIRST and, when that fails, nothing is searched (PrimaryUnavailable, fail closed).
        Headers come in chunks of 200 and the plan runs after each chunk, as in scan_trash_candidates."""
        self._rules = rules
        if rules.scan_limit <= 0:
            return [], 0
        self.load_correspondents("Sender cleanup")
        uids = self.sender_candidate_uids(rules, entries, age_days, now)
        if not uids:
            return [], 0
        folder = rules.scan_folder
        validity = self._validity.get(folder, 0)
        gmail = self.is_gmail
        todo = uids[:rules.scan_limit]
        found: Dict[int, MessageInfo] = {}
        for start in range(0, len(todo), _SCAN_CHUNK):
            found.update(self._fetch_headers(folder, validity, todo[start:start + _SCAN_CHUNK], gmail, {}))
            if plan_sender_trash([found[u] for u in sorted(found)], rules, entries, age_days, now,
                                 self._correspondents)[1] >= rules.max_per_run:
                break
        return [found[uid] for uid in sorted(found)], len(uids)

    def category_count(self, rules: Rules, category: str) -> int:
        """How many messages of `rules.scan_folder` the server says are in one Gmail category and older than that
        category's minimum age (counts only; read-only; used by `report`)."""
        category = parse_categories([category])[0]
        self._select(rules.scan_folder, True)
        query = '"category:%s older_than:%dd"' % (category, category_age_days(rules, category))
        return len(set(_parse_uids(self._uid("Searching", "SEARCH", "X-GM-RAW", query))))

    def scan_trash_candidates(self, rules: Rules,
                              now: Optional[datetime] = None) -> Tuple[List[MessageInfo], int]:
        """Read the headers of the OLDEST messages that match the trash search, until `rules.max_per_run`
        of them are eligible, `rules.scan_limit` have been read, or none are left.

        Returns (the messages read, in UID order; the number of candidates the server reported).
        Headers are fetched in chunks of 200, oldest first, and the trash plan is run after each chunk,
        so a big mailbox with plenty of old mail costs one or two chunks, not the whole folder."""
        self._rules = rules
        if rules.scan_limit <= 0:
            return [], 0
        uids, categories = self._trash_search(rules, now, for_cleaning=True)
        if not uids:
            return [], 0
        folder = rules.scan_folder
        validity = self._validity.get(folder, 0)
        gmail = self.is_gmail
        todo = uids[:rules.scan_limit]
        found: Dict[int, MessageInfo] = {}
        for start in range(0, len(todo), _SCAN_CHUNK):
            found.update(self._fetch_headers(folder, validity, todo[start:start + _SCAN_CHUNK], gmail, categories))
            if plan_trash([found[u] for u in sorted(found)], rules, now,
                          self._correspondents)[1] >= rules.max_per_run:
                break
        return [found[uid] for uid in sorted(found)], len(uids)

    # ------------------------------------------------------------ changes

    def _copyuid(self) -> Optional[Tuple[int, int]]:
        """(uidvalidity, uid) of the copy the last COPY/MOVE made, from its [COPYUID ...] code (UIDPLUS).
        Only a single-message answer is used; a set or range is treated as unknown."""
        for item in reversed(self._response("COPYUID")):
            parts = _text(item).split()
            if len(parts) == 3 and all(part.isdigit() for part in parts):
                return int(parts[0]), int(parts[2])
        return None

    def _move(self, uid: int, dest: str, flags: Iterable[str] = ()) -> Optional[Tuple[int, int]]:
        """Move a message out of the selected folder; returns where the copy landed if the server said.
        Never uses a plain EXPUNGE. `flags` are the message's current flags: a \\Deleted flag that
        was already there is not ours to take away if the removal fails."""
        quoted = _quote_name(dest)
        self._copyuid()  # forget any older answer
        if "MOVE" in self._caps:
            self._uid("Moving", "MOVE", str(uid), quoted)
            return self._copyuid()
        if "UIDPLUS" not in self._caps:
            raise MailError(_CANNOT_REMOVE)
        folder = self._selected[0] if self._selected else ""
        key = (folder, self._validity.get(folder, 0), uid)
        copy = self._copies.get(key)  # a copy from an earlier failed attempt: do not make another
        if copy is None:
            self._uid("Copying", "COPY", str(uid), quoted)
            copy = self._copyuid()
            if copy is not None:
                self._copies[key] = copy
        we_set_it = "\\deleted" not in {f.lower() for f in flags}
        flagged = False
        try:
            # Only now that the copy is safe is the original flagged and removed. UID EXPUNGE
            # touches just this message, not other messages the user has flagged as deleted.
            self._uid("Removing the original", "STORE", str(uid), "+FLAGS", "(\\Deleted)")
            flagged = True
            self._uid("Removing the original", "EXPUNGE", str(uid))
        except ConnectionLost:
            raise
        except MailError as exc:
            if flagged and we_set_it:  # leave nothing for another client's expunge to pick up
                try:
                    self._uid("Clearing the deleted flag", "STORE", str(uid), "-FLAGS", "(\\Deleted)")
                except MailError:
                    pass
            raise _CopiedNotRemoved("copied, but the original could not be removed: %s" % exc, copy) from None
        self._copies.pop(key, None)
        return copy

    def _ensure_folder(self, name: str) -> None:
        if name in self._created:
            return
        typ, data = self._raw("Creating folder", "create", _quote_name(name))
        # "already exists" is the normal case after the first run.
        if typ == "OK":
            self.created_folders.append(name)
            try:  # many mail programs only show subscribed folders
                self._raw("Subscribing to folder", "subscribe", _quote_name(name))
            except ConnectionLost:
                raise
            except MailError:
                pass
        elif "exists" not in _text(data).lower():
            raise self._error("Creating folder", _text(data) or typ)
        self._created.add(name)

    def _label_folder(self, label: str) -> str:
        """A label is a folder on non-Gmail servers; use the server's hierarchy separator."""
        delimiters = [d for _a, d, _n in self._list() if d]
        separator = delimiters[0] if delimiters else "/"
        return label.replace("/", separator)

    @staticmethod
    def _check_uid(uid: Any) -> str:
        if type(uid) is not int or uid < 1:
            raise MailError("Not a valid message number.")
        return str(uid)

    def _bind(self, actions: Sequence[Any], log: UndoLog, avoid: str = "") -> None:
        """Before anything changes: every folder must still have the UIDVALIDITY the actions were
        planned with, and the log learns which account and folder versions it belongs to.
        `avoid` is a folder that is never selected here (the Trash folder)."""
        meta_validity = log.meta.setdefault("uidvalidity", {})
        seen: Set[str] = set()
        for action in actions:
            if action.folder in seen or (avoid and _same_folder(action.folder, avoid)):
                continue
            seen.add(action.folder)
            self._select(action.folder, False)
            now = self._validity.get(action.folder, 0)
            for other in actions:
                if other.folder == action.folder and other.uidvalidity != now and now:
                    raise FolderChanged("The folder '%s' changed on the server since the preview (or was not "
                                        "previewed in this session). Nothing was changed. Preview again."
                                        % _CONTROL.sub("?", action.folder))
            meta_validity[action.folder] = now
        if self._account:
            log.meta.setdefault("account", self._account)

    def _judge(self, action: Any, info: Optional[MessageInfo], rules: Rules,
               protect: str) -> Tuple[Optional[MessageInfo], str]:
        """Decide from a fresh read of the message (None: gone) whether it may still be changed:
        (message, "") or (None, why). `protect` is "trash", "move" or "none"."""
        if info is None:
            return None, _GONE
        expected = getattr(action, "message_id", "") or self._scanned.get(
            (action.folder, action.uidvalidity, action.uid), "")
        if expected and info.message_id != expected:
            return None, "the message at this number is a different message now (Message-ID changed)"
        if protect == "trash" and getattr(action, "reason", "") == SENDER_REASON:
            # SENDER action (the user named the sender): the Gmail Important label is NOT a reason to skip, but
            # everything else that protects is checked again, and so is the From address and the correspondents.
            if is_sender_protected(info, rules):
                return None, "the message is protected now (starred, labelled, draft or unreadable)"
            entry = getattr(action, "sender", "")
            if not entry or match_sender_entry(info.from_addr, [entry]) is None:
                return None, "the message is no longer from the named sender (the From header changed)"
            if self._correspondents is None:
                return None, "could not confirm that the sender is nobody you have written to (Sent folder not read)"
            if self._correspondents.knows(info.from_addr):
                return None, "the sender is someone you have written to"
        elif protect == "trash" and is_trash_protected(info, rules):
            return None, "the message is protected now (starred, important, labelled, draft or unreadable)"
        if protect == "move" and (info.protected_unknown or is_protected_state(info.flags, info.labels, rules)):
            return None, "the message is protected now (starred, important, draft or unreadable)"
        if protect == "trash" and getattr(action, "category", "") == PRIMARY_CATEGORY:
            # Primary is bulk mail only, and only from people the user has not written to: both are checked again.
            if info.list_unsubscribe is None:
                return None, "the message has no List-Unsubscribe header now (Primary: bulk mail only)"
            if self._correspondents is None:
                return None, "could not confirm that the sender is nobody you have written to (Sent folder not read)"
            if not info.from_addr or self._correspondents.knows(info.from_addr):
                return None, "the sender is someone you have written to (Primary: bulk mail only)"
        return info, ""

    def _category_problems(self, actions: Sequence[Any]) -> Dict[int, str]:
        """Apply-time check of the Gmail category, for the messages of the SELECTED folder: {number: why} for each
        action that was planned from social, updates or forums and is no longer in that category (or whose category
        could not be confirmed: the check fails closed). One `UID SEARCH UID <set> X-GM-RAW "category:<c>"` per
        category. Promotions are not re-checked (they never were; the verified path stays as it was), and an action
        with no category (other servers, older plans) is not either."""
        wanted: Dict[str, List[int]] = {}
        for action in actions:
            category = getattr(action, "category", "")
            if category and category != "promotions":
                wanted.setdefault(category, []).append(action.uid)
        problems: Dict[int, str] = {}
        for category, uids in wanted.items():
            try:
                data = self._uid("Re-checking", "SEARCH", "UID", _compress_uids(uids),
                                 "X-GM-RAW", '"category:%s"' % category)
                still = set(_parse_uids(data))
            except ConnectionLost:
                raise
            except MailError:
                for uid in uids:
                    problems[uid] = "could not confirm that the message is still in the Gmail category %s" % category
                continue
            for uid in uids:
                if uid not in still:
                    problems[uid] = "the message is no longer in the Gmail category %s" % category
        return problems

    def _vet(self, action: Any, rules: Rules, protect: str) -> Tuple[Optional[MessageInfo], str]:
        """Select the folder and re-read the message. Returns (message, "") if it may be changed,
        or (None, why) if it must be left alone. `protect` is "trash", "move" or "none"."""
        self._check_uid(action.uid)
        self._select(action.folder, False)
        self._need_same_validity(action.folder, action.uidvalidity, "Not changed")
        info, why = self._judge(
            action, self._refresh(action.folder, action.uid, getattr(action, "category", "") == PRIMARY_CATEGORY),
            rules, protect)
        if info is not None and protect == "trash":
            why = self._category_problems([action]).get(action.uid, "")
            if why:
                return None, why
        return info, why

    def _commit(self, log: UndoLog, entry: Dict[str, Any], change: Callable[[], Dict[str, Any]]) -> None:
        """Write-ahead: save the entry as pending, make the change, then mark it done."""
        log.add(entry)
        stored = log.entries[-1]
        log.save()
        try:
            extra = change()
        except ConnectionLost:
            raise  # the change may or may not have happened; the pending entry says so
        except _CopiedNotRemoved as exc:
            if exc.copy is not None:
                stored["to_uidvalidity"], stored["to_uid"] = exc.copy
            stored["note"] = "copied, original not removed"
            raise
        except MailError:
            log.entries[:] = [e for e in log.entries if e is not stored]  # refused: nothing changed
            log.save()
            raise
        stored.update(extra)
        stored["state"] = "done"  # saved with the next entry, and at the end of the run

    # ---- applying: message by message (the slow path) and in batches

    def _one_by_one(self, actions: Sequence[Any], log: UndoLog, rules: Rules,
                    one: Callable[[Any, UndoLog, Rules], str], result: ApplyResult,
                    maybe_sent: Sequence[Optional[Dict[str, Any]]] = (), proof: str = "",
                    in_log: bool = False, unmoved: Sequence[bool] = ()) -> None:
        """The original, careful path: re-check, write-ahead entry, change, for each message in turn.
        `maybe_sent` are the entries a batch had saved for these messages: if the message is then found to be
        gone, the batch command may have moved it after all, so its entry goes back in the log, and once the
        others are done the destination is searched for it (`_settle_gone`): a server that carried out the batch
        and still answered NO has moved it, and that is not a skip. With `in_log` those entries are still in the
        log as "pending" (the batch command was answered OK but the check did not prove it): one that is replaced
        by a new entry, or whose message was seen still in its folder (`unmoved`) and is now left alone, is taken
        out; one whose message is gone stays.
        `proof` is "moved" or "labelled": a message counts as done only after ONE check per folder and 50
        messages (`_prove_singles`) showed the change really happened; "" means no proof is possible."""
        unsettled: List[Tuple[Any, Dict[str, Any]]] = []
        proving: List[Tuple[Any, Dict[str, Any]]] = []
        for index, action in enumerate(actions):
            earlier = maybe_sent[index] if index < len(maybe_sent) else None
            seen_in_folder = earlier is not None and index < len(unmoved) and bool(unmoved[index])
            try:
                why = one(action, log, rules)
            except ConnectionLost:
                raise
            except MailError as exc:
                result.failed.append((_where(action.folder, action.uid), str(exc)))
                if earlier is not None and in_log and seen_in_folder:
                    self._drop(log, earlier)   # the check saw it in its folder: the first command changed nothing
                continue
            if why:
                if earlier is not None and why == _GONE:
                    if not in_log:
                        log.entries.append(earlier)  # still "pending": it may or may not have happened
                    if earlier.get("message_id") and isinstance(earlier.get("to_folder"), str):
                        unsettled.append((action, earlier))   # counted later, after looking in the destination
                        why = ""
                elif earlier is not None and in_log and seen_in_folder:
                    self._drop(log, earlier)
                if why:
                    result.skipped += 1
                    self.skip_reasons.append((_where(action.folder, action.uid), why))
            else:
                if earlier is not None and in_log:
                    self._drop(log, earlier)   # replaced by the entry the message-by-message path just made
                if not proof:
                    result.done += 1
                else:
                    entry = self._entry_of(log, action)
                    if entry is None:
                        result.failed.append((_where(action.folder, action.uid), _UNCONFIRMED))
                    else:
                        entry["state"] = "pending"   # "done" only once the change is proven
                        proving.append((action, entry))
                        if len(proving) >= _APPLY_BATCH:
                            self._prove_singles(proving, log, result, proof == "moved")
                            proving = []
            if (index + 1) % _APPLY_BATCH == 0:
                log.save()
        if proving:
            self._prove_singles(proving, log, result, proof == "moved")
        if unsettled:
            self._settle_gone(unsettled, log, result, after_check=in_log)

    @staticmethod
    def _drop(log: UndoLog, entry: Dict[str, Any]) -> None:
        log.entries[:] = [e for e in log.entries if e is not entry]

    @staticmethod
    def _entry_of(log: UndoLog, action: Any) -> Optional[Dict[str, Any]]:
        """The newest log entry made for this action's message."""
        for entry in reversed(log.entries):
            if entry.get("uid") == action.uid and entry.get("folder") == action.folder:
                return entry
        return None

    def _unproven(self, folder: str, pairs: Sequence[Tuple[Any, Dict[str, Any]]],
                  moves: bool) -> Dict[int, Tuple[bool, str]]:
        """PROOF that a change command did what the server said: {number: (certain, why)} for each message of
        `pairs` (all in `folder`, which is selected writable by now) for which the change is NOT there.
        Moves: ONE `UID SEARCH UID <set>` in the source folder, and any number still listed was not moved
        (`certain`). Gmail labels: ONE `UID FETCH <set> (UID X-GM-LABELS)`, and the label must be on the message.
        A message the answer says nothing useful about is `certain` False (unknown). The caller handles a
        refused command (MailError); ConnectionLost is raised."""
        uids = [a.uid for a, _e in pairs]
        wanted = set(uids)
        self._select(folder, False)
        bad: Dict[int, Tuple[bool, str]] = {}
        if moves:
            data = self._uid("Verifying the move", "SEARCH", "UID", _compress_uids(uids))
            for uid in {u for u in _parse_uids(data) if u in wanted}:
                bad[uid] = (True, _NOT_MOVED)
            return bad
        data = self._uid("Verifying the label", "FETCH", _compress_uids(uids), "(UID X-GM-LABELS)")
        have: Dict[int, Optional[Set[str]]] = {}
        for fields, _header in _parse_fetch(data):
            uid = _as_int(fields.get("UID"))
            labels = fields.get("X-GM-LABELS")
            if uid in wanted:
                have[uid] = ({_utf7_decode(_unquote(f)).casefold() for f in labels if isinstance(f, str)}
                             if isinstance(labels, list) else None)
        for action, _entry in pairs:
            got = have.get(action.uid, False)
            if got is False:
                bad[action.uid] = (True, _GONE)
            elif got is None:
                bad[action.uid] = (False, _UNCONFIRMED)
            elif action.label.casefold() not in got:
                bad[action.uid] = (True, _NOT_LABELLED)
        return bad

    def _prove_singles(self, pairs: Sequence[Tuple[Any, Dict[str, Any]]], log: UndoLog, result: ApplyResult,
                       moves: bool) -> None:
        """Prove what the message-by-message path just did (see `_unproven`, one check per folder): proven
        entries become "done" and count; a message still in its folder is `failed` and its entry is taken out of
        the log (nothing changed); one the check could not tell about stays "pending" and is `failed` too."""
        by_folder: Dict[str, List[Tuple[Any, Dict[str, Any]]]] = {}
        for action, entry in pairs:
            by_folder.setdefault(action.folder, []).append((action, entry))
        for folder, group in by_folder.items():
            try:
                bad = self._unproven(folder, group, moves)
            except ConnectionLost:
                raise
            except MailError:
                bad = {a.uid: (False, _UNCONFIRMED) for a, _e in group}
            for action, entry in group:
                problem = bad.get(action.uid)
                if problem is None:
                    entry["state"] = "done"
                    result.done += 1
                    continue
                result.failed.append((_where(action.folder, action.uid), problem[1]))
                if problem[0]:
                    self._drop(log, entry)
        log.save()

    def _prove_batch(self, members: Sequence[Any], entries: Sequence[Dict[str, Any]],
                     landed: Optional[Dict[int, Tuple[int, int]]], log: UndoLog, rules: Rules,
                     one: Callable[[Any, UndoLog, Rules], str], result: ApplyResult, kind: "_BatchKind") -> None:
        """A batch change command was answered OK: prove it (ONE check, see `_unproven`) before anything is
        counted. Proven messages become "done". The rest keep their "pending" entries and go once through the
        message-by-message path, which checks again and fails what is still not there."""
        pairs = list(zip(members, entries))
        try:
            bad = self._unproven(members[0].folder, pairs, kind.moves)
        except ConnectionLost:
            raise
        except MailError:
            bad = {a.uid: (False, _UNCONFIRMED) for a in members}
        good = [(a, e) for a, e in pairs if a.uid not in bad]
        for _a, entry in good:
            entry["state"] = "done"   # saved with the next batch, and at the end of the run
        result.done += len(good)
        if kind.moves and good:
            self._queue_checks([a for a, _e in good], [e for _a, e in good], landed or {})
        again = [(a, e) for a, e in pairs if a.uid in bad]
        if again:
            self._one_by_one([a for a, _e in again], log, rules, one, result, [e for _a, e in again],
                             proof="moved" if kind.moves else "labelled", in_log=True,
                             unmoved=[bad[a.uid][0] for a, _e in again])

    def _settle_gone(self, items: Sequence[Tuple[Any, Dict[str, Any]]], log: UndoLog, result: ApplyResult,
                     after_check: bool = False) -> None:
        """Messages that a refused batch command may have moved and that are no longer in their folder:
        did they reach the destination? Each (action, its pending entry) is looked up there by Message-ID
        (read-only, one search each). Found exactly once, and the Message-ID read back from that number
        matches: the entry becomes `done` with the verified number and the message counts as moved. Anything
        else (not there, there twice, unreadable destination): skipped, entry left `pending`, as before."""
        by_folder: Dict[str, List[Tuple[Any, Dict[str, Any]]]] = {}
        for action, entry in items:
            by_folder.setdefault(str(entry["to_folder"]), []).append((action, entry))
        for folder, group in by_folder.items():
            try:
                arrived = self._arrived(folder, [str(entry["message_id"]) for _a, entry in group])
            except ConnectionLost:
                raise
            except MailError:
                arrived = {}   # cannot tell: leave it as it was
            for action, entry in group:
                found = arrived.get(str(entry["message_id"]))
                if found is None:
                    result.skipped += 1
                    self.skip_reasons.append((_where(action.folder, action.uid), _GONE))
                    continue
                if found[0] > 0:
                    entry["to_uidvalidity"], entry["to_uid"] = found
                entry["state"] = "done"
                result.done += 1
                if after_check:
                    self._recovered_late += 1
                else:
                    self._recovered += 1
        log.save()

    def _arrived(self, folder: str, message_ids: Sequence[str]) -> Dict[str, Tuple[int, int]]:
        """{Message-ID: (UIDVALIDITY, number)} for each Message-ID that is in `folder` exactly once (the folder
        is opened read-only). A Message-ID given twice is left out (two messages cannot be told apart), and so
        is one whose number does not read back with the same Message-ID."""
        wanted = [m for m in dict.fromkeys(message_ids) if list(message_ids).count(m) == 1]
        if not wanted:
            return {}
        self._select(folder, True)
        validity = self._validity.get(folder, 0)
        hits: Dict[str, int] = {}
        for message_id in wanted:
            numbers = set(self._search_arrived(message_id))
            if len(numbers) == 1:
                hits[message_id] = next(iter(numbers))
        if len(set(hits.values())) != len(hits):
            return {}
        found = self._message_ids(list(hits.values()))
        return {m: (validity, uid) for m, uid in hits.items() if found.get(uid) == m}

    def _search_arrived(self, message_id: str) -> List[int]:
        """Numbers of the messages with this Message-ID in the selected folder. Gmail answers
        `X-GM-RAW "rfc822msgid:<id>"` from its index (fast); other servers, and ids with odd characters,
        get a header search."""
        bare = message_id[1:-1] if message_id.startswith("<") and message_id.endswith(">") else message_id
        if self.is_gmail and re.fullmatch(r'[^\s<>"\\(){}]+', bare):
            return _parse_uids(self._uid("Searching", "SEARCH", "X-GM-RAW", '"rfc822msgid:%s"' % bare))
        return self._search_message_id(message_id)

    def _apply(self, actions: Sequence[Any], log: UndoLog, rules: Optional[Rules],
               one: Callable[[Any, UndoLog, Rules], str], avoid: str = "",
               batch: Optional["_BatchKind"] = None, proof: str = "") -> ApplyResult:
        result = ApplyResult()
        self.skip_reasons = []
        if not actions:
            return result
        rules = rules or self._rules or Rules()
        self._bind(actions, log, avoid)
        log.save()  # before any change, so a crash can never leave changes with no way back
        self._checks = []
        self._unchecked = {"missing": 0, "different": 0, "absent": 0}
        self._lookups = []
        self._looked = 0
        self._recovered = 0
        self._recovered_late = 0
        try:
            if batch is None:
                self._one_by_one(actions, log, rules, one, result, proof=proof)
            else:
                for start in range(0, len(actions), _APPLY_BATCH):
                    self._run_batch(actions[start:start + _APPLY_BATCH], log, rules, one, result, batch)
                    if len(self._checks) + len(self._lookups) >= _VERIFY_EVERY:
                        self._flush_checks(log)
                self._flush_checks(log)
        finally:
            log.save()
        if self._recovered:
            result.notes.append(
                "%d message%s had already been moved when the server reported an error for their batch; "
                "%s counted as moved." % (self._recovered, "" if self._recovered == 1 else "s",
                                          "it is" if self._recovered == 1 else "they are"))
        if self._recovered_late:
            result.notes.append(
                "%d message%s moved although the check right after the batch did not show it; %s counted as moved "
                "after the retry found %s in the destination." % (
                    self._recovered_late, "" if self._recovered_late == 1 else "s",
                    "it is" if self._recovered_late == 1 else "they are",
                    "it" if self._recovered_late == 1 else "them"))
        if self._unchecked["absent"]:
            result.notes.append(
                "%d moved message%s: confirmed to have left the folder, but the server did not say where the copy "
                "landed and %s not found in the destination exactly once by Message-ID (%s may be there in a "
                "different state); Undo will search for %s by Message-ID." % (
                    self._unchecked["absent"], "" if self._unchecked["absent"] == 1 else "s",
                    "it was" if self._unchecked["absent"] == 1 else "they were",
                    "it" if self._unchecked["absent"] == 1 else "they",
                    "it" if self._unchecked["absent"] == 1 else "them"))
        if self._unchecked["missing"]:
            result.notes.append(
                "%d moved message%s: the server did not say where the copy landed (or said it unclearly), so "
                "Undo will find %s again by Message-ID." % (
                    self._unchecked["missing"], "" if self._unchecked["missing"] == 1 else "s",
                    "it" if self._unchecked["missing"] == 1 else "them"))
        if self._unchecked["different"]:
            result.notes.append(
                "%d moved message%s: the server's answer about where the copy landed did not check out against "
                "the Message-ID, so it was not trusted; Undo will find %s again by Message-ID." % (
                    self._unchecked["different"], "" if self._unchecked["different"] == 1 else "s",
                    "it" if self._unchecked["different"] == 1 else "them"))
        return result

    def _run_batch(self, chunk: Sequence[Any], log: UndoLog, rules: Rules,
                   one: Callable[[Any, UndoLog, Rules], str], result: ApplyResult, kind: "_BatchKind") -> None:
        """One batch, in this order: validate each action; ONE FETCH to re-check every message; one
        "pending" entry per message, saved ONCE; the change command(s); mark done. A refused command
        sends just that part of the batch back through the message-by-message path."""
        def fail(action: Any, exc: BaseException) -> None:
            result.failed.append((_where(action.folder, action.uid), str(exc)))

        def skip(action: Any, why: str) -> None:
            result.skipped += 1
            self.skip_reasons.append((_where(action.folder, action.uid), why))

        proof = "moved" if kind.moves else "labelled"
        todo: List[Any] = []
        for action in chunk:
            try:
                why = kind.prepare(action)
            except ConnectionLost:
                raise
            except MailError as exc:
                fail(action, exc)
                continue
            if why:
                skip(action, why)
            else:
                todo.append(action)
        vetted: List[Tuple[Any, MessageInfo]] = []
        for folder in list(dict.fromkeys(a.folder for a in todo)):
            group = [a for a in todo if a.folder == folder]
            try:
                self._select(folder, False)
                checkable = []
                for action in group:
                    try:
                        self._need_same_validity(folder, action.uidvalidity, "Not changed")
                    except FolderChanged as exc:
                        fail(action, exc)
                    else:
                        checkable.append(action)
                unsubscribe = any(getattr(a, "category", "") == PRIMARY_CATEGORY for a in checkable)
                fresh = self._refresh_many(folder, [a.uid for a in checkable], unsubscribe) if checkable else {}
            except ConnectionLost:
                raise
            except MailError:
                self._one_by_one(group, log, rules, one, result, proof=proof)  # the batch re-check was refused
                continue
            passed: List[Tuple[Any, MessageInfo]] = []
            for action in checkable:
                info, why = self._judge(action, fresh.get(action.uid), rules, kind.protect)
                if info is None:
                    skip(action, why)
                else:
                    passed.append((action, info))
            moved_out = self._category_problems([a for a, _i in passed]) if kind.protect == "trash" else {}
            for action, info in passed:
                if action.uid in moved_out:
                    skip(action, moved_out[action.uid])
                else:
                    vetted.append((action, info))
        ready: List[Tuple[Any, Dict[str, Any]]] = []
        for action, info in vetted:
            try:
                ready.append((action, kind.entry(action, info)))
            except ConnectionLost:
                raise
            except MailError as exc:
                fail(action, exc)
        if not ready:
            return
        stored: List[Dict[str, Any]] = []
        for _action, entry in ready:
            log.add(entry)
            stored.append(log.entries[-1])
        log.save()  # write-ahead: every message of this batch is on disk as "pending" before the first command
        groups: Dict[Any, List[int]] = {}
        for index, (action, _entry) in enumerate(ready):
            groups.setdefault(kind.group(action), []).append(index)
        for key, indexes in groups.items():
            members = [ready[i][0] for i in indexes]
            entries = [stored[i] for i in indexes]
            try:
                landed = kind.send(key, [a.uid for a in members])
            except ConnectionLost:
                raise
            except MailError:
                # Refused, so nothing changed: take the entries back out and do these messages one at a time.
                gone = {id(e) for e in entries}
                log.entries[:] = [e for e in log.entries if id(e) not in gone]
                log.save()
                self._one_by_one(members, log, rules, one, result, entries, proof=proof)
                continue
            # The server said OK. That is not proof: the entries stay "pending" until the check shows the change.
            self._prove_batch(members, entries, landed, log, rules, one, result, kind)

    # ---- the answer to a batch COPY / MOVE

    def _copyuid_map(self) -> Dict[int, Tuple[int, int]]:
        """{source uid: (uidvalidity, destination uid)} from the [COPYUID ...] answer(s) of the last command
        (RFC 4315: the n-th number of the source set went to the n-th number of the destination set). A
        garbled answer, sets of different sizes, or a source named twice with different answers: left out."""
        mapping: Dict[int, Optional[Tuple[int, int]]] = {}
        for item in self._response("COPYUID"):
            parts = _text(item).split()
            if len(parts) != 3 or not parts[0].isdigit() or not parts[0].isascii():
                continue
            source, destination = _expand_uid_set(parts[1]), _expand_uid_set(parts[2])
            if source is None or destination is None or len(source) != len(destination):
                continue
            for uid, copy in zip(source, destination):
                pair = (int(parts[0]), copy)
                mapping[uid] = None if mapping.get(uid, pair) != pair else pair
        return {uid: pair for uid, pair in mapping.items() if pair is not None}

    def _queue_checks(self, members: Sequence[Any], entries: Sequence[Dict[str, Any]],
                      landed: Dict[int, Tuple[int, int]]) -> None:
        """Remember which destination numbers still have to be compared with the recorded Message-IDs.
        Nothing is written to the entries until that comparison has passed."""
        ids = [e.get("message_id") for e in entries]
        pairs = [landed.get(a.uid) for a in members]
        for action, entry, pair in zip(members, entries, pairs):
            message_id = entry.get("message_id")
            if pair is None or not isinstance(message_id, str) or not message_id:
                self._unchecked["missing"] += 1
                if isinstance(message_id, str) and message_id and ids.count(message_id) == 1:
                    self._lookups.append(entry)   # no usable [COPYUID]: look for it by Message-ID at the next flush
            elif ids.count(message_id) > 1 or pairs.count(pair) > 1:
                self._unchecked["different"] += 1  # two messages that cannot be told apart: do not guess
            else:
                self._checks.append((entry, message_id, str(entry.get("to_folder")), pair[0], pair[1]))

    def _flush_checks(self, log: UndoLog) -> None:
        """Compare, in each destination folder (opened read-only), the Message-ID at every reported
        destination number with the one recorded. Only a match is written to the entry as to_uid /
        to_uidvalidity. Everything else is counted and left to Undo's search by Message-ID. One FETCH
        covers many batches (the numbers are usually one run), so the source folder is not reselected
        after every batch."""
        checks, self._checks = self._checks, []
        lookups, self._lookups = self._lookups, []
        if not checks and not lookups:
            return
        by_folder: Dict[str, List[Tuple[Dict[str, Any], str, str, int, int]]] = {}
        for check in checks:
            by_folder.setdefault(check[2], []).append(check)
        for folder, items in by_folder.items():
            try:
                self._select(folder, True)
                now = self._validity.get(folder, 0)
                current = [c for c in items if not now or c[3] == now]
                found = self._message_ids([c[4] for c in current])
            except ConnectionLost:
                raise
            except MailError:
                self._unchecked["different"] += len(items)
                continue
            self._unchecked["different"] += len(items) - len(current)
            for entry, message_id, _folder, validity, uid in current:
                if found.get(uid) == message_id:
                    entry["to_uidvalidity"], entry["to_uid"] = validity, uid
                else:
                    self._unchecked["different"] += 1
        self._look_up(lookups)
        log.save()

    def _look_up(self, entries: Sequence[Dict[str, Any]]) -> None:
        """Moved messages with no usable [COPYUID]: the check already showed they left the source folder; now
        one best-effort search per message (at most _LOOKUP_MAX per run, so a server that never sends the code
        cannot make every batch cost fifty commands) for each in its destination, by Message-ID. It only decides
        what the run says: found exactly once (and the Message-ID read back from that number matches) means Undo's
        search by Message-ID will work, and the plain "did not say where" note stands. Anything else is counted as
        "absent" (it left the source, but may be in the destination in a different state). Nothing is written to
        the entry: its number is still only ever recorded after the Message-ID there was compared with the server's
        own answer (`_flush_checks`), and the entry stays "done", because the source check proved it left. Not
        looked up at all (over the cap) stays counted as "missing"."""
        by_folder: Dict[str, List[Dict[str, Any]]] = {}
        for entry in entries:
            by_folder.setdefault(str(entry.get("to_folder")), []).append(entry)
        for folder, group in by_folder.items():
            take = group[:max(0, _LOOKUP_MAX - self._looked)]
            if not take:
                continue
            self._looked += len(take)
            try:
                arrived = self._arrived(folder, [str(e["message_id"]) for e in take])
            except ConnectionLost:
                raise
            except MailError:
                arrived = {}
            for entry in take:
                if str(entry["message_id"]) not in arrived:
                    self._unchecked["missing"] -= 1
                    self._unchecked["absent"] += 1

    # ---- mark as read (`cleanup markread`): the one change that moves nothing

    def markread_candidates(self, folder: str, category: str = "", older_than_days: int = 0,
                            now: Optional[datetime] = None) -> MarkReadSearch:
        """The UNREAD messages of `folder`, optionally of one Gmail category and older than `older_than_days` (0 = no
        age limit), oldest first (ascending UID) as the SERVER counts them. Read-only (EXAMINE); nothing is fetched,
        so no header is read and nothing can be marked by looking.

        Gmail with a category: `UID SEARCH X-GM-RAW "category:<c> is:unread older_than:<N>d"` (the older_than part
        only when N > 0). Gmail without one: `X-GM-RAW "is:unread older_than:<N>d"` for N > 0, else plain `UNSEEN`.
        Other servers: `UID SEARCH UNSEEN`, plus `BEFORE <DD-Mon-YYYY>` (English month names; cutoff = now in UTC
        minus N days) for N > 0. A category on a server that is not Gmail is a CategoryError, before any search."""
        if type(older_than_days) is not int or older_than_days < 0:
            raise MailError("The age must be a whole number of days, 0 or more.")
        name = check_category(category, "category") if category else ""
        gmail = self.is_gmail
        check_markread_category(name, gmail)
        self._select(folder, True)
        validity = self._validity.get(folder, 0)
        if gmail and (name or older_than_days):
            query = " ".join(([("category:%s" % name)] if name else []) + ["is:unread"]
                             + (["older_than:%dd" % older_than_days] if older_than_days else []))
            data = self._uid("Searching", "SEARCH", "X-GM-RAW", '"%s"' % query)
        elif older_than_days:
            current = now if now is not None else datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            cutoff = current.astimezone(timezone.utc) - timedelta(days=older_than_days)
            data = self._uid("Searching", "SEARCH", "UNSEEN", "BEFORE", _imap_date(cutoff))
        else:
            data = self._uid("Searching", "SEARCH", "UNSEEN")
        return MarkReadSearch(folder, validity, tuple(sorted(set(_parse_uids(data)))))

    def _still_unseen(self, uids: Sequence[int]) -> Optional[Set[int]]:
        """PROOF for `apply_markread`: ONE `UID SEARCH UID <set> UNSEEN` in the (writable, selected) folder. The numbers
        it still lists were NOT marked. None: the check was refused, so nothing is proven. ConnectionLost is raised."""
        try:
            data = self._uid("Verifying the change", "SEARCH", "UID", _compress_uids(uids), "UNSEEN")
        except ConnectionLost:
            raise
        except MailError:
            return None
        wanted = set(uids)
        return {u for u in _parse_uids(data) if u in wanted}

    def apply_markread(self, folder: str, uidvalidity: int, uids: Sequence[int], log: UndoLog) -> ApplyResult:
        """Mark the given messages of `folder` as read (the `\\Seen` flag, nothing else), in batches of `_MARK_BATCH`.

        The folder is selected writable and its UIDVALIDITY must still be `uidvalidity` (the one the numbers came
        from), or FolderChanged is raised before anything is changed. For each batch, in this order: one `pending`
        entry per message and ONE `log.save()` (write-ahead), ONE `UID STORE <set> +FLAGS.SILENT (\\Seen)`, then the
        PROOF: `UID SEARCH UID <set> UNSEEN` must list none of them. A message that is still unread is stored once
        more and checked once more; if it is still unread it is `failed` and its entry is taken out of the log (no
        `done` entry ever exists for a message the check did not confirm). A refused STORE changes nothing: the
        batch is failed and its entries removed. A refused check proves nothing: the messages are failed with their
        entries left `pending` (the flag may have been set; Undo handles `pending` entries). A lost connection
        leaves the batch `pending` and is raised; the log is saved on the way out, also on Ctrl-C."""
        result = ApplyResult()
        self.skip_reasons = []
        todo: List[int] = []
        for uid in dict.fromkeys(uids):
            try:
                self._check_uid(uid)
            except MailError as exc:
                result.failed.append((_where(folder, uid), str(exc)))
            else:
                todo.append(uid)
        if not todo:
            return result
        todo.sort()
        self._select(folder, False)
        self._need_same_validity(folder, uidvalidity, "Not changed")
        now = self._validity.get(folder, 0)
        log.meta.setdefault("uidvalidity", {})[folder] = now
        if self._account:
            log.meta.setdefault("account", self._account)
        log.save()  # before any change, so a crash can never leave changes with no way back
        try:
            for start in range(0, len(todo), _MARK_BATCH):
                self._mark_batch(folder, now, todo[start:start + _MARK_BATCH], log, result)
        finally:
            log.save()
        return result

    def _mark_batch(self, folder: str, validity: int, batch: Sequence[int], log: UndoLog, result: ApplyResult) -> None:
        entries: Dict[int, Dict[str, Any]] = {}
        for uid in batch:
            log.add({"action": "markread", "uid": uid, "folder": folder, "uidvalidity": validity, "state": "pending"})
            entries[uid] = log.entries[-1]
        log.save()  # write-ahead: every message of this batch is on disk as "pending" before the first command
        remaining: Sequence[int] = batch
        for attempt in (1, 2):
            try:
                self._uid("Marking as read", "STORE", _compress_uids(remaining), "+FLAGS.SILENT", "(\\Seen)")
            except ConnectionLost:
                raise   # the change may or may not have happened; the pending entries say so
            except MailError as exc:
                for uid in remaining:   # refused: nothing changed
                    self._drop(log, entries[uid])
                    result.failed.append((_where(folder, uid), str(exc)))
                log.save()
                return
            unseen = self._still_unseen(remaining)
            if unseen is None:
                for uid in remaining:   # nothing proven: the flag may or may not be set, so the entry stays pending
                    result.failed.append((_where(folder, uid), _UNCONFIRMED))
                return
            for uid in remaining:
                if uid not in unseen:
                    entries[uid]["state"] = "done"   # saved with the next batch, and at the end of the run
                    result.done += 1
            remaining = [uid for uid in remaining if uid in unseen]
            if not remaining:
                return
        for uid in remaining:   # still unread after the retry: the server's OK did nothing
            self._drop(log, entries[uid])
            result.failed.append((_where(folder, uid), _NOT_MARKED))
        log.save()

    # ---- what each kind of change sends

    def apply_labels(self, actions: Sequence[LabelAction], log: UndoLog,
                     rules: Optional[Rules] = None) -> ApplyResult:
        """Label messages. `rules` default to those of the last scan (they decide what counts as protected)."""
        if self.is_gmail:
            return self._apply(actions, log, rules, self._label_gmail, batch=self._gmail_label_kind())
        batch = self._move_label_kind() if "MOVE" in self._caps else None
        return self._apply(actions, log, rules, self._label_by_move, batch=batch, proof="moved")

    def _gmail_label_kind(self) -> "_BatchKind":
        def prepare(action: LabelAction) -> str:
            self._check_uid(action.uid)
            _quote_name(action.label)
            return ""

        def entry(action: LabelAction, info: MessageInfo) -> Dict[str, Any]:
            return {"action": "label", "uid": action.uid, "folder": action.folder, "label": action.label,
                    "message_id": info.message_id, "state": "pending",
                    "uidvalidity": self._validity.get(action.folder, 0)}

        def send(key: Any, uids: Sequence[int]) -> None:
            folder, label = key
            self._select(folder, False)
            self._uid("Labelling", "STORE", _compress_uids(uids), "+X-GM-LABELS", "(%s)" % _quote_name(label))

        return _BatchKind("none", prepare, entry, lambda a: (a.folder, a.label), send, moves=False)

    def _move_label_kind(self) -> "_BatchKind":
        def prepare(action: LabelAction) -> str:
            self._check_uid(action.uid)
            return ""

        def entry(action: LabelAction, info: MessageInfo) -> Dict[str, Any]:
            if not info.message_id:
                raise MailError("This message has no Message-ID, so Undo could not find it again. Not moved.")
            dest = self._label_folder(action.label)
            self._ensure_folder(dest)
            return {"action": "label", "uid": action.uid, "folder": action.folder, "label": action.label,
                    "message_id": info.message_id, "to_folder": dest, "state": "pending",
                    "uidvalidity": self._validity.get(action.folder, 0)}

        def send(key: Any, uids: Sequence[int]) -> Dict[int, Tuple[int, int]]:
            folder, dest = key
            self._select(folder, False)
            quoted = _quote_name(dest)
            self._response("COPYUID")  # forget any older answer
            self._uid("Moving", "MOVE", _compress_uids(uids), quoted)
            return self._copyuid_map()

        return _BatchKind("move", prepare, entry, lambda a: (a.folder, self._label_folder(a.label)), send,
                          moves=True)

    def _label_gmail(self, action: LabelAction, log: UndoLog, rules: Rules) -> str:
        label = _quote_name(action.label)
        info, why = self._vet(action, rules, "none")  # a Gmail label is only a label: protected mail may get one
        if info is None:
            return why
        entry = {"action": "label", "uid": action.uid, "folder": action.folder, "label": action.label,
                 "message_id": info.message_id, "state": "pending",
                 "uidvalidity": self._validity.get(action.folder, 0)}

        def change() -> Dict[str, Any]:
            self._uid("Labelling", "STORE", str(action.uid), "+X-GM-LABELS", "(%s)" % label)
            return {}

        self._commit(log, entry, change)
        return ""

    def _label_by_move(self, action: LabelAction, log: UndoLog, rules: Rules) -> str:
        if "MOVE" not in self._caps and "UIDPLUS" not in self._caps:
            raise MailError(_CANNOT_REMOVE)  # checked early so no folder gets created for nothing
        dest = self._label_folder(action.label)
        info, why = self._vet(action, rules, "move")
        if info is None:
            return why
        if not info.message_id:
            raise MailError("This message has no Message-ID, so Undo could not find it again. Not moved.")
        self._ensure_folder(dest)
        entry = {"action": "label", "uid": action.uid, "folder": action.folder, "label": action.label,
                 "message_id": info.message_id, "to_folder": dest, "state": "pending",
                 "uidvalidity": self._validity.get(action.folder, 0)}

        def change() -> Dict[str, Any]:
            return self._arrival(self._move(action.uid, dest, info.flags))

        self._commit(log, entry, change)
        return ""

    @staticmethod
    def _arrival(copy: Optional[Tuple[int, int]]) -> Dict[str, Any]:
        """Undo-log fields for where a moved message landed, when the server told us."""
        if copy is None:
            return {}
        return {"to_uidvalidity": copy[0], "to_uid": copy[1]}

    def apply_trash(self, actions: Sequence[TrashAction], log: UndoLog,
                    rules: Optional[Rules] = None) -> ApplyResult:
        """Move messages to Trash. `rules` default to those of the last scan (they decide what counts as protected)."""
        if not actions:
            self.skip_reasons = []
            return ApplyResult()
        trash = self.trash_folder  # fail once, up front, if there is nowhere safe to put mail
        gmail = self.is_gmail
        held: List[TrashAction] = []

        def needs_sent(action: TrashAction) -> bool:
            return action.category == PRIMARY_CATEGORY or action.reason == SENDER_REASON

        if self._correspondents is None and any(needs_sent(a) for a in actions):
            # A session that did not plan the actions (so never read the Sent folder) reads it now, before any
            # folder is selected for changing. Fail closed: if it cannot be read, Primary and sender actions are
            # not applied.
            try:
                self.load_correspondents("Primary or sender cleanup")
            except PrimaryUnavailable:
                held = [a for a in actions if needs_sent(a)]
                actions = [a for a in actions if not needs_sent(a)]

        def one(action: TrashAction, log: UndoLog, rules: Rules) -> str:
            self._check_uid(action.uid)
            if _same_folder(action.folder, trash):
                return "the message is already in the Trash folder"
            info, why = self._vet(action, rules, "trash")
            if info is None:
                return why
            entry = {"action": "trash", "uid": action.uid, "folder": action.folder,
                     "message_id": info.message_id, "to_folder": trash, "state": "pending",
                     "uidvalidity": self._validity.get(action.folder, 0)}

            def change() -> Dict[str, Any]:
                if gmail:
                    # COPY into Trash is how Gmail trashes a message. No \Deleted flag, no EXPUNGE.
                    self._copyuid()
                    self._uid("Moving to Trash", "COPY", str(action.uid), _quote_name(trash))
                    return self._arrival(self._copyuid())
                return self._arrival(self._move(action.uid, trash, info.flags))

            self._commit(log, entry, change)
            return ""

        batch: Optional[_BatchKind] = None
        if gmail or "MOVE" in self._caps:  # without MOVE the removal needs COPY + \Deleted + UID EXPUNGE: one by one
            batch = self._trash_kind(trash, gmail)
        result = self._apply(actions, log, rules, one, avoid=trash, batch=batch, proof="moved")
        for action in held:
            result.skipped += 1
            self.skip_reasons.append((_where(action.folder, action.uid),
                                      "could not confirm that the sender is nobody you have written to "
                                      "(the Sent folder could not be read)"))
        return result

    def _trash_kind(self, trash: str, gmail: bool) -> "_BatchKind":
        def prepare(action: TrashAction) -> str:
            self._check_uid(action.uid)
            if _same_folder(action.folder, trash):
                return "the message is already in the Trash folder"
            return ""

        def entry(action: TrashAction, info: MessageInfo) -> Dict[str, Any]:
            return {"action": "trash", "uid": action.uid, "folder": action.folder,
                    "message_id": info.message_id, "to_folder": trash, "state": "pending",
                    "uidvalidity": self._validity.get(action.folder, 0)}

        def send(key: Any, uids: Sequence[int]) -> Dict[int, Tuple[int, int]]:
            folder = key[0]
            self._select(folder, False)
            quoted = _quote_name(trash)
            self._response("COPYUID")  # forget any older answer
            if gmail:
                # COPY into Trash is how Gmail trashes a message. No \Deleted flag, no EXPUNGE.
                self._uid("Moving to Trash", "COPY", _compress_uids(uids), quoted)
            else:
                self._uid("Moving", "MOVE", _compress_uids(uids), quoted)
            return self._copyuid_map()

        return _BatchKind("trash", prepare, entry, lambda a: (a.folder,), send, moves=True)

    # ------------------------------------------------------------ undo

    def undo(self, log: UndoLog) -> ApplyResult:
        """Reverse a mail log. The log must belong to the account this session signed in to.

        Each message is found by its recorded number (checked against the folder's UIDVALIDITY and
        its Message-ID). If numbers can no longer be trusted it is searched by Message-ID, and only
        a single match is used: with none the entry is skipped, with several (or when an interrupted
        change leaves the message in two places) it is reported in `failed` as ambiguous and left alone.

        Entries that recorded where the moved copy landed are undone in batches: one FETCH checks the
        Message-IDs at those numbers, then one COPY + STORE (Gmail) or one MOVE puts them back. Any entry
        whose check fails, that has no recorded number, or that is still "pending" goes the slow way, one
        message at a time, with the Message-ID search."""
        if getattr(log, "undone", False):
            raise UndoError("This undo file has already been used.")
        mine, theirs = self._account, str(log.meta.get("account", ""))
        if mine and theirs and mine != theirs:
            raise MailError("This undo file was made for a different mail account. "
                            "Sign in to the account it came from.")
        result = ApplyResult()
        self.skip_reasons = []
        marks = [e for e in log.entries if e.get("action") == "markread"]
        for key, group in self._undo_plan(list(reversed([e for e in log.entries if e.get("action") != "markread"]))):
            self._undo_group(key, group, result)
        if marks:
            self._undo_markread(marks, result)
        if not result.failed:
            try:  # like the desktop undo: a log that was fully undone cannot be replayed
                log.mark_undone()
            except UndoError as exc:
                result.failed.append((str(log.path), "Could not mark the undo file as used: %s" % exc))
        return result

    def _undo_markread(self, entries: Sequence[Dict[str, Any]], result: ApplyResult) -> None:
        """Undo `markread` entries: remove `\\Seen` again (`UID STORE <set> -FLAGS.SILENT (\\Seen)`), in batches of
        `_MARK_BATCH`, from the messages the log names (`done` and `pending`: a pending one may or may not have been
        marked). Entries are grouped by folder and UIDVALIDITY; a folder renumbered since is refused (skipped, with a
        reason): the numbers mean nothing now. Nothing about the CURRENT state of a message is checked, so a
        message opened since is marked unread too (the README says so). A refused STORE fails that batch."""
        groups: Dict[Tuple[str, int], List[int]] = {}
        for entry in entries:
            uid, folder, validity = entry.get("uid"), entry.get("folder"), entry.get("uidvalidity")
            if (not _positive_int(uid) or not isinstance(folder, str) or not folder or type(validity) is not int
                    or entry.get("state") not in ("done", "pending")):
                result.failed.append((_where(folder, uid), "This undo entry is damaged."))
                continue
            groups.setdefault((folder, validity), []).append(uid)
        for (folder, validity), found in groups.items():
            uids = sorted(set(found))
            try:
                self._select(folder, False)
            except ConnectionLost:
                raise
            except MailError as exc:
                result.failed.extend((_where(folder, uid), str(exc)) for uid in uids)
                continue
            now = self._validity.get(folder, 0)
            if now and now != validity:
                for uid in uids:
                    result.skipped += 1
                    self.skip_reasons.append((_where(folder, uid), "the folder was renumbered on the server since the "
                                                                   "messages were marked as read; left alone"))
                continue
            for start in range(0, len(uids), _MARK_BATCH):
                batch = uids[start:start + _MARK_BATCH]
                try:
                    self._uid("Marking as unread", "STORE", _compress_uids(batch), "-FLAGS.SILENT", "(\\Seen)")
                except ConnectionLost:
                    raise
                except MailError as exc:
                    result.failed.extend((_where(folder, uid), str(exc)) for uid in batch)
                else:
                    result.done += len(batch)

    def _undo_key(self, entry: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
        """Which batch an entry can be undone with, or None if it must be undone on its own: damaged,
        interrupted ("pending"), no Message-ID to check, or no recorded number for the moved copy."""
        action, folder, message_id = entry.get("action"), entry.get("folder"), entry.get("message_id")
        if (action not in ("label", "trash") or not _positive_int(entry.get("uid")) or not isinstance(folder, str)
                or not folder or not isinstance(message_id, str) or not message_id
                or entry.get("state") == "pending"):
            return None
        try:
            gmail = self.is_gmail
            if action == "label" and gmail:
                label = entry.get("label")
                if isinstance(label, str) and label and _positive_int(entry.get("uidvalidity")):
                    return ("label", folder, entry["uidvalidity"], label)
                return None
            source = entry.get("to_folder")
            if (not isinstance(source, str) or not source or not _positive_int(entry.get("to_uid"))
                    or not _positive_int(entry.get("to_uidvalidity"))):
                return None
            if gmail:
                if action != "trash" or not _same_folder(source, self.trash_folder):
                    return None
            elif "MOVE" not in self._caps:
                return None  # COPY + \Deleted + UID EXPUNGE one message at a time
            return ("moved", folder, source, entry["to_uidvalidity"])
        except ConnectionLost:
            raise
        except MailError:
            return None

    def _undo_plan(self, entries: Sequence[Dict[str, Any]]) -> List[Tuple[Optional[Tuple[Any, ...]], List[Dict[str, Any]]]]:
        """The entries (newest first) as (key, entries) groups: batches of up to _APPLY_BATCH that share a
        key, and one-entry groups with key None for everything that must be undone on its own."""
        plan: List[Tuple[Optional[Tuple[Any, ...]], List[Dict[str, Any]]]] = []
        open_batch: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
        for entry in entries:
            key = self._undo_key(entry)
            if key is None:
                plan.append((None, [entry]))
                continue
            current = open_batch.get(key)
            if current is None or len(current) >= _APPLY_BATCH:
                current = []
                open_batch[key] = current
                plan.append((key, current))
            current.append(entry)
        return plan

    def _undo_group(self, key: Optional[Tuple[Any, ...]], entries: List[Dict[str, Any]],
                    result: ApplyResult) -> None:
        """Undo one group of the plan, adding to `result`."""
        slow = entries if key is None else self._undo_batch(key, entries, result)
        for entry in slow:
            try:
                restored = self._undo_one(entry)
            except ConnectionLost:
                raise
            except MailError as exc:
                result.failed.append((_where(entry.get("folder"), entry.get("uid")), str(exc)))
                continue
            if restored:
                result.done += 1
            else:
                result.skipped += 1

    def _undo_batch(self, key: Tuple[Any, ...], entries: List[Dict[str, Any]],
                    result: ApplyResult) -> List[Dict[str, Any]]:
        """Undo what can be undone with one check and one command; returns the entries that could not be
        (their check failed or the command was refused) for the message-by-message path."""
        gmail = self.is_gmail
        label = key[0] == "label"
        folder = key[1]                                   # where the message was
        where = folder if label else key[2]               # where it is now: the folder to select and check
        validity = key[2] if label else key[3]
        number = "uid" if label else "to_uid"
        try:
            self._select(where, False)
            now = self._validity.get(where, 0)
            if now and now != validity:
                return entries   # renumbered since: the recorded numbers mean nothing
            ids = self._message_ids([e[number] for e in entries])
        except ConnectionLost:
            raise
        except MailError:
            return entries
        verified: List[Dict[str, Any]] = []
        slow: List[Dict[str, Any]] = []
        counts = [e[number] for e in entries]
        for entry in entries:
            if ids.get(entry[number]) == entry["message_id"] and counts.count(entry[number]) == 1:
                verified.append(entry)
            else:
                slow.append(entry)   # gone, a different message now, or named twice: look at it on its own
        if not verified:
            return slow
        wanted = _compress_uids(e[number] for e in verified)
        copied = False
        try:
            if label:
                self._uid("Removing label", "STORE", wanted, "-X-GM-LABELS", "(%s)" % _quote_name(key[3]))
            elif gmail:
                # Copying a message out of Trash gives it a label again; removing the \Trash label empties
                # it from Trash (the same two commands as one message, for the whole set).
                self._uid("Restoring", "COPY", wanted, _quote_name(folder))
                copied = True
                # \Trash is a system label: a bare atom. Quoted it would name a user label instead.
                self._uid("Restoring", "STORE", wanted, "-X-GM-LABELS", "(%s)" % _label_atom("\\Trash"))
            else:
                self._uid("Moving", "MOVE", wanted, _quote_name(folder))
        except ConnectionLost:
            raise
        except MailError:
            if not copied:
                return slow + verified   # nothing was changed: one at a time
            # The copies are back but the \Trash label could not be removed from all of them at once.
            # Copying again would make second copies, so only the label is retried, message by message.
            for entry in verified:
                try:
                    self._uid("Restoring", "STORE", str(entry["to_uid"]), "-X-GM-LABELS",
                              "(%s)" % _label_atom("\\Trash"))
                except ConnectionLost:
                    raise
                except MailError as inner:
                    result.failed.append((_where(entry.get("folder"), entry.get("uid")), str(inner)))
                else:
                    result.done += 1
            return slow
        result.done += len(verified)
        return slow

    def _locate(self, folder: str, uid: Any, uidvalidity: Any, message_id: str) -> Optional[MessageInfo]:
        """Find one message again in `folder` (selected writable here). None: it is no longer there.
        Raises MailError("ambiguous...") rather than guess."""
        self._select(folder, False)
        now = self._validity.get(folder, 0)
        usable = type(uid) is int and uid > 0 and type(uidvalidity) is int and uidvalidity > 0
        if usable and (now == uidvalidity or now == 0):
            info = self._refresh(folder, uid)
            if info is None:
                return None
            if message_id and info.message_id != message_id:
                raise MailError("ambiguous: that message number now holds a different message; left alone.")
            return info
        if not message_id:
            raise MailError("ambiguous: the folder was renumbered and the message has no Message-ID; left alone.")
        hits = self._search_message_id(message_id)
        if not hits:
            return None
        if len(hits) > 1:
            raise MailError("ambiguous: %d messages in '%s' share this Message-ID; left alone."
                            % (len(hits), _CONTROL.sub("?", folder)))
        return self._refresh(folder, hits[0])

    def _undo_one(self, entry: Dict[str, Any]) -> bool:
        """True if restored, False if there was nothing to do (skipped)."""
        action, uid, folder = entry.get("action"), entry.get("uid"), entry.get("folder")
        if action not in ("label", "trash") or type(uid) is not int or not isinstance(folder, str):
            raise MailError("This undo entry is damaged.")
        message_id = entry.get("message_id")
        message_id = message_id if isinstance(message_id, str) else ""
        pending = entry.get("state") == "pending"
        gmail = self.is_gmail
        if action == "label" and gmail:
            label = entry.get("label")
            if not isinstance(label, str) or not label:
                raise MailError("This undo entry has no label.")
            # A pending label may or may not have been applied; removing a label that is not there is harmless.
            found = self._locate(folder, uid, entry.get("uidvalidity"), message_id)
            if found is None:
                return False
            self._uid("Removing label", "STORE", str(found.uid), "-X-GM-LABELS", "(%s)" % _quote_name(label))
            return True
        source = entry.get("to_folder")
        if not isinstance(source, str) or not source:
            raise MailError("This undo log was made on a different kind of account.")
        if not message_id:
            if pending:
                raise MailError("ambiguous: this change was interrupted and has no Message-ID to check "
                                "where the message is now; left alone.")
            if not isinstance(entry.get("to_uid"), int):
                return False  # nothing to find the message by
        if pending:
            if not self._pending_moved(folder, source, message_id):
                self._note_never_moved(entry)
                return False
            found = self._locate(source, None, None, message_id)
        else:
            found = self._locate(source, entry.get("to_uid"), entry.get("to_uidvalidity"), message_id)
        if found is None:
            self._note_never_moved(entry)
            return False
        if gmail:
            return self._undo_gmail_trash(folder, found.uid)
        self._move(found.uid, folder, found.flags)
        return True

    def _note_never_moved(self, entry: Dict[str, Any]) -> None:
        """A move entry whose message is not in the destination: if its recorded number in the source folder
        (same UIDVALIDITY) still holds a message with the recorded Message-ID, that message never left, so the
        entry is a record of a move that did not happen (a server that answered OK and did nothing). It is
        reported as skipped with that reason, never as restored and never as failed. Read-only; anything
        unreadable or unclear says nothing (the plain skip stays)."""
        folder, uid, message_id = entry.get("folder"), entry.get("uid"), entry.get("message_id")
        validity = entry.get("uidvalidity")
        if (not isinstance(folder, str) or type(uid) is not int or uid < 1 or not isinstance(message_id, str)
                or not message_id or type(validity) is not int or validity < 1):
            return
        try:
            self._select(folder, False)
            now = self._validity.get(folder, 0)
            if now and now != validity:
                return
            info = self._refresh(folder, uid)
        except ConnectionLost:
            raise
        except MailError:
            return
        if info is not None and info.message_id == message_id:
            self.skip_reasons.append((_where(folder, uid), _NEVER_MOVED))

    def _pending_moved(self, folder: str, to_folder: str, message_id: str) -> bool:
        """For an interrupted change: True if the message is now (only) in the destination.
        Not found there: nothing moved. In both folders, or twice: ambiguous."""
        self._select(to_folder, False)
        moved = self._search_message_id(message_id)
        if not moved:
            return False
        self._select(folder, False)
        stayed = self._search_message_id(message_id)
        if stayed or len(moved) > 1:
            raise MailError("ambiguous: this change was interrupted and the message is in more than one "
                            "place; left alone. Check '%s' and '%s' yourself."
                            % (_CONTROL.sub("?", folder), _CONTROL.sub("?", to_folder)))
        return True

    def _undo_gmail_trash(self, folder: str, trash_uid: int) -> bool:
        # Copying a message out of Trash gives it a label again; removing the \Trash label empties
        # it from Trash. Checked once against a real personal Gmail account with one test message
        # (2026-12-21); not checked at scale. Keep it simple on purpose.
        self._select(self.trash_folder, False)
        self._uid("Restoring", "COPY", str(trash_uid), _quote_name(folder))
        # \Trash is a system label: a bare atom. Quoted it would name a user label instead.
        self._uid("Restoring", "STORE", str(trash_uid), "-X-GM-LABELS", "(%s)" % _label_atom("\\Trash"))
        return True

    def close(self) -> None:
        # LOGOUT only. CLOSE would expunge any message flagged \Deleted in the open folder.
        try:
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def _quiet_logout(conn: Any) -> None:
    try:
        conn.logout()
    except (imaplib.IMAP4.error, OSError, AttributeError):
        pass
