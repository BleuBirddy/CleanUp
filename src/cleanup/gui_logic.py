# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure helpers for the CleanUp window. No tkinter here, so everything is testable."""
from __future__ import annotations

import os
import traceback
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from .models import ApplyResult, LabelAction, Move, TrashAction
from .safety import scrub

_MAX_SUMMARY = 200   # keeps one row on one line even for very long subjects
_MAX_FAILURES_SHOWN = 5
_MAX_NOTES_SHOWN = 5
_MAX_ERROR_LOG_BYTES = 200_000   # older entries are dropped rather than growing without limit

# Said next to the password box. The password is read once on Connect and wiped from the box,
# but the session keeps it in memory while connected (it is needed to sign in again).
PASSWORD_NOTE = "Use an app password, not your normal one. It is kept only in memory while connected."


@dataclass(frozen=True)
class PreviewRow:
    row_id: str      # unique inside one list; used by the tree view
    checked: bool
    kind: str        # "move", "label" or "trash"
    summary: str     # one line of plain text for the user
    payload: Any     # the Move / LabelAction / TrashAction this row stands for


def _one_line(text: str) -> str:
    """Mail subjects can hold newlines and control characters; show them as spaces."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _MAX_SUMMARY:
        cleaned = cleaned[: _MAX_SUMMARY - 3] + "..."
    return cleaned


def rows_from_moves(moves: Sequence[Move]) -> List[PreviewRow]:
    return [
        PreviewRow(
            row_id="move-%d" % i,
            checked=True,
            kind="move",
            summary=_one_line("%s -> %s/%s" % (m.src.name, m.category, m.dst.name)),
            payload=m,
        )
        for i, m in enumerate(moves)
    ]


def rows_from_labels(actions: Sequence[LabelAction]) -> List[PreviewRow]:
    return [
        PreviewRow(
            row_id="label-%d" % i,
            checked=True,
            kind="label",
            summary=_one_line("%s | %s -> %s" % (a.from_addr or "(unknown sender)", a.subject or "(no subject)", a.label)),
            payload=a,
        )
        for i, a in enumerate(actions)
    ]


def rows_from_trash(actions: Sequence[TrashAction]) -> List[PreviewRow]:
    return [
        PreviewRow(
            row_id="trash-%d" % i,
            checked=True,
            kind="trash",
            summary=_one_line("%s | %s (%s)" % (a.from_addr or "(unknown sender)", a.subject or "(no subject)", a.reason)),
            payload=a,
        )
        for i, a in enumerate(actions)
    ]


def trash_status_text(count: int, eligible: int, examined: int, candidates: int, older_than_days: int) -> str:
    """The status line under "Preview trash": what was found, how much of the server's list was read,
    and what is left for later. `count` rows are shown, `eligible` is how many could go before the cap,
    `examined` of the server's `candidates` were read (oldest first)."""
    parts = ["%d message%s could go to Trash." % (count, "" if count == 1 else "s")]
    if eligible > count:
        parts.append("%d more are left for a later run." % (eligible - count))
    parts.append("Looked at the oldest %d of %d candidate%s older than %d days (the server's count)."
                 % (examined, candidates, "" if candidates == 1 else "s", older_than_days))
    if count == 0 and candidates > 0:
        parts.append("None of them can be moved (they are protected, or are not newsletters)."
                     + (" Raise scan_limit in a rules file to look further." if candidates > examined else ""))
    parts.append("Nothing has been changed yet.")
    return " ".join(parts)


def toggle(rows: Sequence[PreviewRow], row_id: str) -> List[PreviewRow]:
    """New list with that row's tick flipped. An unknown id changes nothing."""
    return [replace(r, checked=not r.checked) if r.row_id == row_id else r for r in rows]


def set_all(rows: Sequence[PreviewRow], checked: bool) -> List[PreviewRow]:
    return [replace(r, checked=checked) for r in rows]


def selected_payloads(rows: Sequence[PreviewRow]) -> list:
    return [r.payload for r in rows if r.checked]


def _noun(kind: str, count: int) -> str:
    word = "file" if kind == "move" else "message"
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def confirm_text(kind: str, count: int) -> str:
    """The question shown before anything changes."""
    if count < 1:
        raise ValueError("count must be at least 1")
    them = "it" if count == 1 else "them"
    if kind == "trash":
        # How long Trash keeps mail is the provider's choice (and the user's setting), not ours.
        return ("Move %s to Trash? You can get %s back from Trash (how long Trash keeps them depends "
                "on your mail provider), or with Undo." % (_noun(kind, count), them))
    if kind == "label":
        return ("Label %s? On providers without labels they are moved into folders instead. "
                "Nothing is deleted, and Undo puts everything back." % _noun(kind, count))
    if kind == "move":
        return ("Move %s into Sorted folders? Nothing is deleted, and Undo puts %s back."
                % (_noun(kind, count), them))
    raise ValueError("unknown kind: %r" % (kind,))


def undo_confirm_text(count: int) -> str:
    return "Undo this run? %d change%s will be reversed." % (count, "" if count == 1 else "s")


def format_result(result: ApplyResult, undo_path: Optional[Path], notes: Sequence[str] = ()) -> str:
    """Plain summary of an apply or undo. `failed` texts are already scrubbed by the core.
    `notes` are extra lines such as why messages were left alone (see session_notes)."""
    lines = ["Done: %d. Skipped: %d. Failed: %d." % (result.done, result.skipped, len(result.failed))]
    for what, why in result.failed[:_MAX_FAILURES_SHOWN]:
        lines.append("  - %s: %s" % (_one_line(what), _one_line(why)))
    if len(result.failed) > _MAX_FAILURES_SHOWN:
        lines.append("  ...and %d more." % (len(result.failed) - _MAX_FAILURES_SHOWN))
    for note in notes:
        lines.append(note)
    if undo_path is not None:
        lines.append("")
        lines.append("Undo file: %s" % undo_path)
        lines.append("To reverse this run, use the Undo... button and pick that file.")
    return "\n".join(lines)


def session_notes(skip_reasons: Iterable[Tuple[str, str]], created_folders: Iterable[str]) -> List[str]:
    """Lines for the result window: messages left alone on purpose, and folders that were created."""
    notes: List[str] = []
    skipped = list(skip_reasons)
    if skipped:
        notes.append("Left alone on purpose:")
        for what, why in skipped[:_MAX_NOTES_SHOWN]:
            notes.append("  - %s: %s" % (_one_line(what), _one_line(why)))
        if len(skipped) > _MAX_NOTES_SHOWN:
            notes.append("  ...and %d more." % (len(skipped) - _MAX_NOTES_SHOWN))
    folders = [_one_line(name) for name in created_folders]
    if folders:
        notes.append("Created folders: %s" % ", ".join(folders))
    return notes


def stopped_text(reason: str, undo_path: Path, connection_lost: bool) -> str:
    """Shown when an apply stops half way. It always names the undo file, because some messages
    may already have been changed; after a dropped connection the last one is uncertain."""
    lines = ["Stopped before finishing: %s" % _one_line(reason)]
    if connection_lost:
        lines.append("The connection dropped. The last message may or may not have moved.")
    lines.append("Some messages may already have been changed.")
    lines.append("")
    lines.append("Undo file: %s" % undo_path)
    lines.append("Connect again, then use the Undo... button and pick that file. "
                 "Undo checks where each message is before it moves anything.")
    return "\n".join(lines)


STALE_PREVIEW_TEXT = ("The mail folder changed on the server since you previewed it, so the preview is out of date. "
                      "Nothing was changed. Please preview again.")


def error_report(exc: BaseException, secrets: Iterable[str]) -> str:
    """The exception type and full traceback with every secret (password, address) replaced by ***.
    This is what goes to the error log file; the dialog only ever shows the type name."""
    secret_list = [s for s in secrets if s]
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return "%s\n%s" % (type(exc).__name__, scrub(text, secret_list))


def _private_append(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", errors="replace") as handle:
        if os.name == "posix":
            os.fchmod(handle.fileno(), 0o600)   # a file that already existed may have been looser
        handle.write(text)


def write_error_log(directory: Path, report: str, now: Optional[datetime] = None) -> Path:
    """Append `report` to <directory>/gui-error.log (mode 0600) and return the path. The file is
    restarted when it gets large. Raises OSError if it cannot be written."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gui-error.log"
    try:
        if path.stat().st_size > _MAX_ERROR_LOG_BYTES:
            path.unlink()
    except FileNotFoundError:
        pass
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    _private_append(path, "=== %s ===\n%s\n\n" % (stamp, report.rstrip()))
    return path


def save_report_file(directory: Path, text: str, now: Optional[datetime] = None) -> Path:
    """Write a mail report to <directory>/report-<time>.txt (mode 0600: it lists senders and
    subjects) without overwriting an earlier one, and return the path."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    path = directory / ("report-%s.txt" % stamp)
    number = 2
    while True:
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            path = directory / ("report-%s-%d.txt" % (stamp, number))
            number += 1
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")
    return path


def validate_connection_fields(host: str, user: str, password: str) -> List[str]:
    """Human-readable problems with the sign-in form. Never repeats the password."""
    problems: List[str] = []
    host = host.strip()
    if not host:
        problems.append("Enter the mail server (host), for example imap.example.com.")
    elif any(ch.isspace() for ch in host) or "/" in host or "@" in host:
        problems.append("The mail server should be just a name like imap.example.com: "
                        "no spaces, no web address, no @.")
    if not user.strip():
        problems.append("Enter your email address.")
    if not password:
        problems.append("Enter your app password.")
    return problems
