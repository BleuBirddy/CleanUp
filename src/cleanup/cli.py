# SPDX-License-Identifier: GPL-3.0-or-later
"""Command line for CleanUp.

Exit codes: 0 ok, 1 user mistake or a failed item, 2 usage error (argparse), 3 mail connection/sign-in.
Every error is one line on stderr; passwords are never printed.
"""
from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable, List, NoReturn, Optional, Sequence, Tuple

from . import __version__
from .desktop_cleaner import apply_moves, default_desktop_path, new_desktop_log, plan_desktop, undo_run
from .mail_imap import MailError, MailSession, PrimaryUnavailable, add_server_counts
from .mail_plan import (build_report, category_age_days, format_report, plan_labels, plan_sender_trash, plan_trash,
                        sender_age_days, sender_table)
from .models import (MARKREAD_MAX_AGE_DAYS, MARKREAD_MAX_DEFAULT, MARKREAD_MAX_LIMIT, PRIMARY_CATEGORY,
                     SENDER_MAX_ENTRIES, TRASH_CATEGORIES, ApplyResult, Credentials, MessageInfo, Rules, TrashAction)
from .rules import (RulesError, SenderError, check_category, check_sender_age, check_sender_not_own,
                    check_server_categories, load_rules, parse_categories, parse_senders)
from .safety import SafetyError, account_fingerprint, load_credentials, scrub
from .undo import UndoError, UndoLog

DRY_RUN_LINE = "Dry run: nothing was changed. Add --apply to do it."
PRIMARY_LINE = ("Primary: bulk mail only (an unsubscribe header is required), older than %d days; "
                "mail from people you have written to is never touched.")
# Always printed first in sender mode (`trash --sender`), before the plan: what the run will and will not touch.
SENDER_LINE = ("Sender cleanup: from %s older than %d days. Mail that Gmail marked Important IS included. "
               "Starred mail, labelled mail, drafts and mail from people you have written to are never touched.")
TRASH_LINE = "Moved to Trash (recoverable). Nothing was permanently deleted."
MARKREAD_UNDO_LINE = "Undo marks every message in the undo file unread again, including any you have opened since."

# Same ranges as rules.py, so a flag can never allow more than a rules file could.
OLDER_THAN_RANGE = (1, 3650)
MAX_RANGE = (1, 5000)
# `markread` changes no message but its read flag, so its caps are looser than `trash`'s.
MARKREAD_OLDER_RANGE = (0, MARKREAD_MAX_AGE_DAYS)
MARKREAD_MAX_RANGE = (1, MARKREAD_MAX_LIMIT)

_SHOW_LIMIT = 50  # lines of a plan shown before "... and N more"
# Control characters plus the Unicode ones that reorder or hide text (a file named "gpj.exe" with
# a right-to-left override would display as "exe.jpg").
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
PASSWORD_HELP = ("Passwords can't be passed as options; use CLEANUP_IMAP_PASSWORD, a mode-600 credentials "
                 "file, or the prompt.")


def data_dir() -> Path:
    """Where undo logs and reports live. CLEANUP_HOME overrides it (used by tests)."""
    override = os.environ.get("CLEANUP_HOME")
    return Path(override) if override else Path.home() / ".cleanup"


# --- argument parsing -------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    """argparse echoes the text that failed to parse; for a password typed as an option that would
    print the password. Error messages here never repeat option values."""

    def error(self, message: str) -> NoReturn:
        if "password" in message.lower():
            message = PASSWORD_HELP
        elif message.startswith("unrecognized arguments:"):
            tokens = message.split(":", 1)[1].split()
            names = [t.split("=", 1)[0] for t in tokens if t.startswith("--")]
            message = "unrecognized arguments: " + (" ".join(names) if names else "(see --help)")
        else:
            message = re.sub(r"invalid choice: '[^']*'", "invalid choice", message)
        self.print_usage(sys.stderr)
        self.exit(2, "%s: error: %s\n" % (self.prog, message))


def _reject_password_options(argv: Sequence[str]) -> None:
    """Any option that looks like --password (or a start of it), however the parser would read it."""
    for token in argv:
        if token.lower().startswith("--pass") or token.lower().startswith("--pw"):
            sys.stderr.write("cleanup: error: %s\n" % PASSWORD_HELP)
            raise SystemExit(2)


def _int_in_range(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a whole number" % text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError("must be between %d and %d" % (low, high))
        return value

    return parse


def _connection_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--user", metavar="ADDRESS", help="mail address to sign in with")
    parser.add_argument("--host", help="IMAP server, e.g. imap.example.com")
    parser.add_argument("--port", type=_int_in_range(1, 65535), help="IMAP port (default 993)")
    parser.add_argument("--credentials", metavar="FILE",
                        help="file with CLEANUP_IMAP_* lines (default ~/.cleanup/credentials if it exists)")


def _mail_options(parser: argparse.ArgumentParser) -> None:
    _connection_options(parser)
    parser.add_argument("--rules", metavar="FILE", help="JSON rules file (see rules.example.json)")
    parser.add_argument("--folder", metavar="NAME", help="mail folder to scan (default INBOX)")


def _apply_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--apply", action="store_true", help="really do it (default is a dry run)")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="cleanup", allow_abbrev=False, description="Tidy your inbox and your desktop. "
                     "Dry run by default; nothing is permanently deleted.")
    parser.add_argument("--version", action="version", version="cleanup " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    p = sub.add_parser("report", help="read-only summary of your inbox", allow_abbrev=False)
    _mail_options(p)
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("label", help="label newsletters and receipts", allow_abbrev=False)
    _mail_options(p)
    _apply_option(p)
    p.add_argument("--max", type=_int_in_range(*MAX_RANGE), metavar="N",
                   help="label at most N messages per run (overrides the rules file)")
    p.set_defaults(func=_cmd_label)

    p = sub.add_parser("trash", help="move old promotions and newsletters (or other Gmail categories) to Trash",
                       allow_abbrev=False)
    _mail_options(p)
    _apply_option(p)
    p.add_argument("--older-than", type=_int_in_range(*OLDER_THAN_RANGE), metavar="DAYS",
                   help="only mail older than this many days, in every selected category, Updates included "
                        "(overrides the rules file)")
    p.add_argument("--category", action="append", metavar="NAME",
                   help="Gmail only: clean this category (promotions, social, updates, forums or primary); repeat "
                        "the option or separate names with commas. Default: trash_categories in the rules "
                        "(promotions). primary means bulk mail only: it needs an unsubscribe header and is never "
                        "mail from people you have written to.")
    p.add_argument("--sender", action="append", metavar="ADDR_OR_DOMAIN",
                   help="SENDER cleanup: move mail from this sender, older than 2 years (730 days; --older-than "
                        "changes that, to at least 180), EVEN IF Gmail marked it Important. An entry with @ is one "
                        "address, otherwise a domain and its subdomains. Repeat the option or separate entries with "
                        "commas (at most %d). Starred, labelled and draft mail and mail from people you have written "
                        "to are never moved. Cannot be combined with --category. Look at the dry run first."
                        % SENDER_MAX_ENTRIES)
    p.add_argument("--max", type=_int_in_range(*MAX_RANGE), metavar="N",
                   help="move at most N messages per run (overrides the rules file)")
    p.set_defaults(func=_cmd_trash)

    p = sub.add_parser("markread", help="mark unread mail as read (moves and deletes nothing)", allow_abbrev=False)
    _mail_options(p)
    _apply_option(p)
    p.add_argument("--category", metavar="NAME",
                   help="Gmail only: only this inbox tab (%s). Default: all unread mail in the folder."
                        % ", ".join(TRASH_CATEGORIES))
    p.add_argument("--older-than", type=_int_in_range(*MARKREAD_OLDER_RANGE), metavar="DAYS", default=0,
                   help="only mail older than this many days; the newer mail stays unread (0 = no age limit, the "
                        "default)")
    p.add_argument("--max", type=_int_in_range(*MARKREAD_MAX_RANGE), metavar="N", default=MARKREAD_MAX_DEFAULT,
                   help="mark at most N messages per run, oldest first (default %d)" % MARKREAD_MAX_DEFAULT)
    p.set_defaults(func=_cmd_markread)

    p = sub.add_parser("desktop", help="sort desktop files into folders (never deletes)", allow_abbrev=False)
    p.add_argument("--path", metavar="DIR", help="folder to sort (default: your Desktop)")
    p.add_argument("--rules", metavar="FILE", help="JSON rules file (see rules.example.json)")
    _apply_option(p)
    p.set_defaults(func=_cmd_desktop)

    p = sub.add_parser("undo", help="reverse an earlier --apply run using its undo file", allow_abbrev=False)
    p.add_argument("file", metavar="FILE", help="undo file printed by the earlier run")
    _connection_options(p)
    p.set_defaults(func=_cmd_undo)
    return parser


# --- small helpers ----------------------------------------------------------

def _clean(text: str, limit: int = 70) -> str:
    """One printable line: mail subjects and file names can hold control characters (terminal tricks)."""
    text = _CONTROL.sub(" ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _plural(count: int, word: str) -> str:
    return "%d %s%s" % (count, word, "" if count == 1 else "s")


def _show(lines: Sequence[str]) -> None:
    for line in lines[:_SHOW_LIMIT]:
        print("  " + line)
    if len(lines) > _SHOW_LIMIT:
        print("  ... and %d more" % (len(lines) - _SHOW_LIMIT))


def _is_tty() -> bool:
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _path_arg(text: Optional[str]) -> Optional[Path]:
    # Windows shells do not expand "~" themselves.
    return Path(text).expanduser() if text else None


def _quote(text: str) -> str:
    if sys.platform.startswith("win"):
        return '"%s"' % text.replace('"', "")
    return shlex.quote(text)


def _load_rules(args: argparse.Namespace) -> Rules:
    rules = load_rules(_path_arg(args.rules))
    folder = getattr(args, "folder", None)
    return replace(rules, scan_folder=folder) if folder else rules


def _get_credentials(args: argparse.Namespace) -> Credentials:
    # Precedence per field: flag > environment > file > prompt (prompts only on a terminal).
    env = dict(os.environ)
    for name, value in (("CLEANUP_IMAP_HOST", args.host), ("CLEANUP_IMAP_USER", args.user),
                        ("CLEANUP_IMAP_PORT", args.port)):
        if value:
            env[name] = str(value)
    if args.credentials:
        file_path = _path_arg(args.credentials)
        if not file_path.is_file():
            raise SafetyError("Credentials file not found: %s" % file_path)
    else:
        default = data_dir() / "credentials"
        file_path = default if default.is_file() else None
    prompt = getpass_fn = None
    if _is_tty():
        def prompt(label: str) -> str:
            return input(label.rstrip(": ") + ": ")

        getpass_fn = getpass.getpass
    return load_credentials(env=env, file_path=file_path, prompt=prompt, getpass=getpass_fn)


def _open_mail(args: argparse.Namespace, secrets: List[str],
               check: Optional[Callable[[Credentials], None]] = None) -> Tuple[MailSession, Credentials]:
    """Sign in. `check` sees the credentials first and may refuse them, before anything connects."""
    creds = _get_credentials(args)
    secrets.append(creds.password)
    if check is not None:
        check(creds)
    return MailSession.connect(creds), creds


def _report_failures(result: ApplyResult, secrets: Sequence[str]) -> None:
    for what, why in result.failed[:5]:
        print("  could not do %s: %s" % (_clean(scrub(what, secrets), 80), _clean(scrub(why, secrets), 120)),
              file=sys.stderr)
    if len(result.failed) > 5:
        print("  ... and %d more failures" % (len(result.failed) - 5), file=sys.stderr)


def _summary(result: ApplyResult, done_word: str) -> str:
    return "%s: %d, skipped: %d, failed: %d." % (done_word, result.done, result.skipped, len(result.failed))


def _report_session_notes(session: object, secrets: Sequence[str]) -> None:
    """Say which messages were skipped at apply time and which folders were created (mail only)."""
    for where, why in list(getattr(session, "skip_reasons", []) or [])[:5]:
        print("  skipped %s: %s" % (_clean(scrub(str(where), secrets), 80), _clean(scrub(str(why), secrets), 120)))
    folders = list(getattr(session, "created_folders", []) or [])
    if folders:
        shown = ", ".join(_clean(scrub(str(name), secrets), 60) for name in folders[:10])
        more = " and %d more" % (len(folders) - 10) if len(folders) > 10 else ""
        print("Created mail folders: %s%s. They may need subscribing in your mail app." % (shown, more))


def _report_result_notes(result: ApplyResult, secrets: Sequence[str]) -> None:
    """Things worth saying that are not failures (for example a moved message whose new number was not verified)."""
    for note in list(getattr(result, "notes", []) or [])[:5]:
        print("  note: %s" % _clean(scrub(note, secrets), 200))


def _undo_command(log: UndoLog, user: Optional[str]) -> str:
    command = "cleanup undo %s" % _quote(str(log.path))
    if user:
        command += " --user %s" % _quote(user)
    return command


def _undo_hint(log: UndoLog, user: Optional[str] = None) -> None:
    print("To undo, run: %s" % _undo_command(log, user))


def _start_log(log: UndoLog) -> None:
    """Make the undo file exist and show where it is, before the first change."""
    log.save()
    print("Undo file: %s" % _clean(str(log.path), 300))


class _Interrupted(Exception):
    """Ctrl-C during an apply: the message already says where the undo file is."""


def _apply_with_undo_notice(log: UndoLog, user: Optional[str], run: Callable[[], ApplyResult],
                            mail: bool, maybe: Optional[str] = None) -> ApplyResult:
    """Run an apply step. If it stops half way, say where the undo file is, whatever stopped it.
    `maybe` replaces the "last message may or may not have been moved" sentence of a mail run."""
    if maybe is None:
        maybe = " The last message may or may not have been moved." if mail else ""
    try:
        return run()
    except KeyboardInterrupt:
        raise _Interrupted("Interrupted.%s Undo file: %s (to undo: %s)"
                           % (maybe, _clean(str(log.path), 300), _undo_command(log, user))) from None
    except Exception:
        print("Stopped by an error.%s Undo file: %s" % (maybe, _clean(str(log.path), 300)), file=sys.stderr)
        raise


def _new_mail_log(creds: Credentials) -> UndoLog:
    meta = {"account": account_fingerprint(creds.host, creds.username), "uidvalidity": {}}
    return UndoLog("mail", data_dir() / "undo", meta=meta)


# --- commands ---------------------------------------------------------------

def _cmd_report(args: argparse.Namespace, secrets: List[str]) -> int:
    rules = _load_rules(args)
    session, _creds = _open_mail(args, secrets)
    try:
        messages = session.scan(rules)
        report = build_report(messages, rules)
        # Two extra facts about the WHOLE folder; if the server refuses either, that line is left out.
        add_server_counts(report, session, rules)
    finally:
        session.close()
    text = format_report(report, rules.older_than_days)
    print(text)
    path = _save_report(text)
    print("Report saved to: %s" % path)
    return 0


def _save_report(text: str) -> Path:
    folder = data_dir() / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / ("report-%s.txt" % stamp)
    number = 2
    while path.exists():
        path = folder / ("report-%s-%d.txt" % (stamp, number))
        number += 1
    # Reports list sender addresses and subjects, so keep them private to the user.
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text + "\n")
    return path


def _cmd_label(args: argparse.Namespace, secrets: List[str]) -> int:
    rules = _load_rules(args)
    if args.max is not None:
        rules = replace(rules, max_per_run=args.max)
    session, creds = _open_mail(args, secrets)
    try:
        messages = session.scan(rules)
        # Servers without labels get a move into a folder, so protected mail is left out of the plan.
        actions = plan_labels(messages, rules, move_mode=not session.is_gmail)
        print("Scanned %s in %s." % (_plural(len(messages), "message"), rules.scan_folder))
        total = _folder_size(session, rules)
        if total > len(messages):
            print("Looked at the newest %d of %d messages." % (len(messages), total))
        if not actions:
            print("Nothing to label.")
            return 0
        print("%s to label:" % _plural(len(actions), "message"))
        _show(["%s  <-  %s  %s" % (a.label, _clean(a.from_addr, 40), _clean(a.subject)) for a in actions])
        if not session.is_gmail:
            print("This server has no labels, so each message is moved into a folder with the label's name.")
        if not args.apply:
            print(DRY_RUN_LINE)
            return 0
        log = _new_mail_log(creds)
        _start_log(log)
        result = _apply_with_undo_notice(log, creds.username, lambda: session.apply_labels(actions, log), mail=True)
    finally:
        session.close()
    print(_summary(result, "Labelled"))
    _report_session_notes(session, secrets)
    _report_result_notes(result, secrets)
    _report_failures(result, secrets)
    _undo_hint(log, creds.username)
    return 1 if result.failed else 0


def _folder_size(session: MailSession, rules: Rules) -> int:
    """How many messages the folder holds, or 0 if the server would not say (only used for a note)."""
    try:
        return int(session.folder_size(rules))
    except Exception:
        return 0


def _category_ages(rules: Rules) -> List[Tuple[str, int]]:
    return [(c, category_age_days(rules, c)) for c in rules.trash_categories]


def _is_plain_search(rules: Rules, gmail: bool) -> bool:
    """True for what `trash` always did: promotions only (or a server that is not Gmail), one age."""
    if not gmail:
        return True
    return [c for c, _d in _category_ages(rules)] == ["promotions"] and \
        category_age_days(rules, "promotions") == rules.older_than_days


def _searched_line(rules: Rules) -> str:
    return "Gmail categories searched: %s." % ", ".join(
        "%s (older than %d days)" % (c, d) for c, d in _category_ages(rules))


def _nothing_to_trash(session: MailSession, rules: Rules, examined: int, candidates: int) -> None:
    print("Nothing to move to Trash.")
    gmail = session.is_gmail
    if candidates == 0:
        if _is_plain_search(rules, gmail):
            where = "Gmail: category Promotions" if gmail else "any message"
            print("The server has no messages in %s older than %d days that match the trash search (%s)."
                  % (_clean(rules.scan_folder, 60), rules.older_than_days, where))
        else:
            print("The server has no messages in %s in the Gmail categories searched that are old enough (%s)."
                  % (_clean(rules.scan_folder, 60), ", ".join("%s: %d days" % pair for pair in _category_ages(rules))))
        return
    if gmail:
        why = "is protected (starred, important, labelled, a receipt or from an allowed sender)"
        if "updates" in rules.trash_categories:
            why = why[:-1] + ", or an Updates message with a receipt-like subject)"
        if PRIMARY_CATEGORY in rules.trash_categories:
            why = why[:-1] + ", or Primary mail that is not bulk mail from someone you have never written to)"
    else:
        why = ("is protected (starred, important, a receipt or from an allowed sender) or is not a "
               "newsletter with an unsubscribe header")
    line = "None of the oldest %d candidates can be moved: each one %s." % (examined, why)
    if candidates > examined:
        line += " Raise scan_limit (now %d) in a rules file to look at more of them." % rules.scan_limit
    print(line)


def _sender_entries(args: argparse.Namespace, rules: Rules) -> List[str]:
    """The senders of a sender run: `--sender` if given, else `trash_senders` of the rules file; [] = an ordinary
    (category) run. Checked before anything connects. Mixing senders with categories is an error."""
    if args.sender:
        where, entries = "--sender", parse_senders(args.sender, "--sender")
    elif rules.trash_senders:
        where, entries = "trash_senders", parse_senders(rules.trash_senders, "trash_senders", split_commas=False)
    else:
        return []
    if args.category:
        raise SenderError("%s cannot be combined with --category: a sender run ignores categories entirely. Use "
                          "one or the other." % where)
    return entries


def _sender_rows(rows: Sequence[Tuple[str, int, int]], title: str) -> List[str]:
    """The per-sender table as lines of text (address, messages, how many marked Important) and a total."""
    width = min(60, max([len("Sender")] + [len(_clean(addr, 60)) for addr, _n, _i in rows]))
    lines = [title, "  %-*s  %8s  %17s" % (width, "Sender", "Messages", "Marked Important")]
    for addr, count, important in rows[:100]:
        lines.append("  %-*s  %8d  %17d" % (width, _clean(addr, 60) or "(unknown)", count, important))
    if len(rows) > 100:
        more = rows[100:]
        lines.append("  ... and %s (%s)" % (_plural(len(more), "more sender"),
                                            _plural(sum(r[1] for r in more), "message")))
    lines.append("  %-*s  %8d  %17d" % (width, "Total", sum(r[1] for r in rows), sum(r[2] for r in rows)))
    return lines


def _moved_rows(log: UndoLog, messages: Sequence[MessageInfo],
                actions: Sequence[TrashAction]) -> List[Tuple[str, int, int]]:
    """The sender table of what was REALLY moved: the undo-file entries that are done, matched to what was planned."""
    done = {(e.get("folder"), e.get("uid")) for e in log.entries
            if e.get("action") == "trash" and e.get("state") == "done"}
    return sender_table([a for a in actions if (a.folder, a.uid) in done], messages)


def _cmd_trash_senders(args: argparse.Namespace, secrets: List[str], rules: Rules, entries: List[str]) -> int:
    """`trash --sender`: see mail_plan.plan_sender_trash. Same dry-run/apply flow as the categories, one banner, a
    per-sender table after the plan (and again after an apply)."""
    if args.older_than is not None:
        check_sender_age(args.older_than)
    age = sender_age_days(rules, args.older_than)
    if args.max is not None:
        rules = replace(rules, max_per_run=args.max)
    where = "--sender" if args.sender else "trash_senders"
    session, creds = _open_mail(args, secrets, lambda c: check_sender_not_own(entries, c.username, where))
    try:
        print(SENDER_LINE % (", ".join(entries), age))
        messages, candidates = session.scan_sender_candidates(rules, entries, age)
        actions, eligible = plan_sender_trash(messages, rules, entries, age, correspondents=session.correspondents)
        print("Looked at the oldest %d of %s from those senders older than %d days (the server's count)."
              % (len(messages), _plural(candidates, "candidate"), age))
        if not actions:
            print("Nothing to move to Trash.")
            if candidates:
                line = ("None of the oldest %d candidates can be moved: each one is starred, labelled, a draft, "
                        "from an allowed sender or someone you have written to, or not really from those senders."
                        % len(messages))
                if candidates > len(messages):
                    line += " Raise scan_limit (now %d) in a rules file to look at more of them." % rules.scan_limit
                print(line)
            return 0
        print("%s older than %d days to move to Trash:" % (_plural(len(actions), "message"), age))
        _show(["[%s]  %s  %s" % (a.reason, _clean(a.from_addr, 40), _clean(a.subject)) for a in actions])
        left = eligible - len(actions)
        if left > 0:
            print("%s left for the next run (at most %d per run)." % (_plural(left, "more eligible message"),
                                                                       rules.max_per_run))
        unseen = candidates - len(messages)
        if unseen > 0:
            if eligible >= rules.max_per_run:
                print("%s not looked at yet; run 'cleanup trash --sender ...' again after this run to reach them."
                      % _plural(unseen, "more candidate"))
            else:
                print("%s not looked at (scan_limit is %d); raise it in a rules file to look further."
                      % (_plural(unseen, "more candidate"), rules.scan_limit))
        if not args.apply:
            print("\n".join(_sender_rows(sender_table(actions, messages), "Would move, per sender:")))
            print(DRY_RUN_LINE)
            return 0
        log = _new_mail_log(creds)
        _start_log(log)
        result = _apply_with_undo_notice(log, creds.username, lambda: session.apply_trash(actions, log, rules),
                                         mail=True)
    finally:
        session.close()
    print(_summary(result, "Moved"))
    if result.done:
        print(TRASH_LINE)
        print("\n".join(_sender_rows(_moved_rows(log, messages, actions), "Moved, per sender:")))
    _report_session_notes(session, secrets)
    _report_result_notes(result, secrets)
    _report_failures(result, secrets)
    _undo_hint(log, creds.username)
    return 1 if result.failed else 0


def _cmd_trash(args: argparse.Namespace, secrets: List[str]) -> int:
    rules = _load_rules(args)
    entries = _sender_entries(args, rules)
    if entries:
        return _cmd_trash_senders(args, secrets, rules, entries)
    # Categories are checked before anything connects: unknown names never reach the server.
    if args.category:
        rules = replace(rules, trash_categories=parse_categories(args.category, "--category"))
    if args.older_than is not None:
        # An explicit age applies to EVERY selected category, Updates included.
        ages = dict(rules.category_age_days)
        ages.update({c: args.older_than for c in rules.trash_categories})
        rules = replace(rules, older_than_days=args.older_than, category_age_days=ages)
    if args.max is not None:
        rules = replace(rules, max_per_run=args.max)
    session, creds = _open_mail(args, secrets)
    try:
        gmail = session.is_gmail
        check_server_categories(rules.trash_categories, gmail)   # a category on a server that is not Gmail: stop here
        plain = _is_plain_search(rules, gmail)
        if PRIMARY_CATEGORY in rules.trash_categories:
            print(PRIMARY_LINE % category_age_days(rules, PRIMARY_CATEGORY))
        # The server finds the old mail in the WHOLE folder; only the oldest candidates are read.
        # (On a server that is not Gmail, asking for any category but promotions stops here with one line.)
        messages, candidates = session.scan_trash_candidates(rules)
        # Who the user has written to matters for Primary only (the session read the Sent folder for it).
        who = {"correspondents": session.correspondents} if PRIMARY_CATEGORY in rules.trash_categories else {}
        actions, eligible = plan_trash(messages, rules, **who)
        if not plain:
            print(_searched_line(rules))
        print("Looked at the oldest %d of %s%s (the server's count)."
              % (len(messages), _plural(candidates, "candidate"),
                 " older than %d days" % rules.older_than_days if plain else ""))
        if not actions:
            _nothing_to_trash(session, rules, len(messages), candidates)
            return 0
        print("%s%s to move to Trash:" % (_plural(len(actions), "message"),
                                           " older than %d days" % rules.older_than_days if plain else ""))
        _show(["[%s]  %s  %s" % (a.reason, _clean(a.from_addr, 40), _clean(a.subject)) for a in actions])
        left = eligible - len(actions)
        if left > 0:
            print("%s left for the next run (at most %d per run)." % (_plural(left, "more eligible message"),
                                                                       rules.max_per_run))
        unseen = candidates - len(messages)
        if unseen > 0:
            if eligible >= rules.max_per_run:
                print("%s not looked at yet; run 'cleanup trash' again after this run to reach them."
                      % _plural(unseen, "more candidate"))
            else:
                print("%s not looked at (scan_limit is %d); raise it in a rules file to look further."
                      % (_plural(unseen, "more candidate"), rules.scan_limit))
        if not args.apply:
            print(DRY_RUN_LINE)
            return 0
        log = _new_mail_log(creds)
        _start_log(log)
        result = _apply_with_undo_notice(log, creds.username, lambda: session.apply_trash(actions, log), mail=True)
    finally:
        session.close()
    print(_summary(result, "Moved"))
    if result.done:
        print(TRASH_LINE)
    _report_session_notes(session, secrets)
    _report_result_notes(result, secrets)
    _report_failures(result, secrets)
    _undo_hint(log, creds.username)
    return 1 if result.failed else 0


def _markread_what(folder: str, category: str, older_than: int) -> str:
    return "unread mail in %s%s%s" % (_clean(folder, 60), " (Gmail category %s)" % category if category else "",
                                      ", older than %d days" % older_than if older_than else ", of any age")


def _cmd_markread(args: argparse.Namespace, secrets: List[str]) -> int:
    """`markread`: mark unread mail as read. The only thing it changes is the \\Seen flag; nothing is moved or
    deleted. Same dry-run/apply flow as the other commands; `--apply` writes the undo file first."""
    rules = _load_rules(args)
    category = check_category(args.category, "--category") if args.category is not None else ""   # before connecting
    older_than, limit = args.older_than, args.max
    session, creds = _open_mail(args, secrets)
    try:
        search = session.markread_candidates(rules.scan_folder, category, older_than)
        matched = len(search.uids)
        todo = list(search.uids[:limit])
        print("Mark as read: %s." % _markread_what(rules.scan_folder, category, older_than))
        print("Unread messages that match: %d." % matched)
        if not todo:
            print("Nothing to mark as read.")
            return 0
        print("%s %s as read in this run, oldest first." % (_plural(len(todo), "message"),
                                                            "to be marked" if args.apply else "would be marked"))
        left = matched - len(todo)
        if left > 0:
            print("%s left for a next run (at most %d per run); run the same command again after this one."
                  % (_plural(left, "more matching message"), limit))
        if not args.apply:
            print(DRY_RUN_LINE)
            return 0
        log = _new_mail_log(creds)
        _start_log(log)
        result = _apply_with_undo_notice(
            log, creds.username, lambda: session.apply_markread(search.folder, search.uidvalidity, todo, log),
            mail=True, maybe=" The last batch may or may not have been marked as read.")
    finally:
        session.close()
    print("Marked as read: %d, failed: %d." % (result.done, len(result.failed)))
    _report_session_notes(session, secrets)
    _report_result_notes(result, secrets)
    _report_failures(result, secrets)
    print(MARKREAD_UNDO_LINE)
    _undo_hint(log, creds.username)
    return 1 if result.failed else 0


def _cmd_desktop(args: argparse.Namespace, secrets: List[str]) -> int:
    rules = load_rules(_path_arg(args.rules))
    folder = _path_arg(args.path) or default_desktop_path()
    print("Folder: %s" % _clean(str(folder), 300))
    moves = plan_desktop(folder, rules)
    if not moves:
        print("Nothing to sort in %s." % _clean(str(folder), 300))
        return 0
    print("%s to sort into %s:" % (_plural(len(moves), "file"), _clean(str(folder / rules.sorted_dir_name), 300)))
    _show(["%s  ->  %s/" % (_clean(m.src.name, 60), _clean(m.category, 40)) for m in moves])
    if not args.apply:
        print(DRY_RUN_LINE)
        return 0
    log = new_desktop_log(folder, data_dir() / "undo")
    _start_log(log)
    result = _apply_with_undo_notice(
        log, None, lambda: apply_moves(moves, log, recent_minutes=rules.recent_minutes), mail=False)
    print(_summary(result, "Moved"))
    print("Nothing was deleted.")
    _report_failures(result, secrets)
    _undo_hint(log)
    return 1 if result.failed else 0


def _cmd_undo(args: argparse.Namespace, secrets: List[str]) -> int:
    path = _path_arg(args.file)
    if path is None:
        raise UndoError("Give the undo file to use, for example: cleanup undo ~/.cleanup/undo/<file>.json")
    log = UndoLog.load(path)
    if log.undone:
        raise UndoError("This undo file was already used. Running it again could move newer files.")
    session = None
    if log.kind == "desktop":
        result = undo_run(log)
    else:
        session, _creds = _open_mail(args, secrets)
        try:
            result = session.undo(log)
        finally:
            session.close()
    print(_summary(result, "Restored"))
    if session is not None:
        _report_session_notes(session, secrets)   # e.g. "skipped INBOX UID 5: the message was never moved"
    _report_failures(result, secrets)
    return 1 if result.failed else 0


# --- entry point ------------------------------------------------------------

def _tolerate_any_text() -> None:
    """File names can hold characters a piped or ASCII terminal cannot show: print "?" instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _tolerate_any_text()
    _reject_password_options(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)  # exits with 2 on a usage error
    secrets: List[str] = []

    def fail(message: str, code: int, limit: int = 300) -> int:
        print("cleanup: error: " + _clean(scrub(message, secrets), limit), file=sys.stderr)
        return code

    try:
        return args.func(args, secrets)
    except _Interrupted as exc:
        return fail(str(exc), 1, limit=1000)
    except PrimaryUnavailable as exc:   # a refusal to clean Primary without knowing who the user writes to
        return fail(str(exc), 1, limit=1000)
    except MailError as exc:
        return fail(str(exc), 3)
    except (SafetyError, RulesError, UndoError) as exc:
        return fail(str(exc), 1)
    except (OSError, EOFError) as exc:
        return fail(str(exc) or exc.__class__.__name__, 1)
    except KeyboardInterrupt:
        return fail("Interrupted.", 1)
    except Exception as exc:  # last resort: one line, never a traceback with paths or secrets
        return fail("%s: %s" % (type(exc).__name__, exc), 1)
