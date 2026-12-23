# SPDX-License-Identifier: GPL-3.0-or-later
"""The CleanUp window (tkinter). Same core functions as the command line.

tkinter is imported inside main() so this module still imports on machines without it.
Slow work runs in a worker thread. The worker never touches a widget: it hands its result to a
queue and the main thread picks it up with `after`.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional

from . import cli
from .desktop_cleaner import apply_moves, default_desktop_path, new_desktop_log, plan_desktop, undo_run
from .gui_logic import (
    PASSWORD_NOTE,
    STALE_PREVIEW_TEXT,
    PreviewRow,
    confirm_text,
    error_report,
    format_result,
    rows_from_labels,
    rows_from_moves,
    rows_from_trash,
    save_report_file,
    selected_payloads,
    session_notes,
    set_all,
    stopped_text,
    toggle,
    trash_status_text,
    undo_confirm_text,
    validate_connection_fields,
    write_error_log,
)
from .mail_imap import ConnectionLost, FolderChanged, MailError, MailSession, add_server_counts
from .mail_plan import build_report, format_report, plan_labels, plan_trash
from .models import Credentials
from .rules import RulesError, load_rules
from .safety import SafetyError, account_fingerprint, scrub
from .undo import UndoError, UndoLog

NO_TK_MESSAGE = "tkinter is not available here; use the command line instead (cleanup --help)."

# Apple's built-in Tk 8.5 opened a completely blank window on macOS 27.2.1 (seen on a real Mac), so on
# macOS the window refuses to open with a Tk older than 8.6 unless the user insists.
OLD_TK_MESSAGE = (
    "This Python's Tk is version %s. On macOS, Tk older than 8.6 (Apple's built-in one) can draw a blank "
    "window, so the window was not opened. Use the command line instead (cleanup --help), or a Python with "
    "Tk 8.6 or newer (for example the installer from python.org). To open the window anyway, set "
    "CLEANUP_ALLOW_OLD_TK=1."
)

# Only these carry text that is safe to show. For anything else we show the type name only, because
# an unexpected exception could in principle quote what was typed into the sign-in form.
_SHOWABLE_ERRORS = (MailError, SafetyError, RulesError, UndoError, OSError)

_CHECKED = "\u2611"
_UNCHECKED = "\u2610"


class _RowList:
    """A tree view of preview rows with a clickable tick column."""

    def __init__(self, ttk: Any, parent: Any, is_busy: Callable[[], bool]) -> None:
        self.rows: List[PreviewRow] = []
        self._is_busy = is_busy
        self.frame = ttk.Frame(parent)
        self.tree = ttk.Treeview(self.frame, columns=("tick", "summary"), show="headings",
                                 selectmode="none", height=12)
        self.tree.heading("tick", text="Do it")
        self.tree.column("tick", width=60, anchor="center", stretch=False)
        self.tree.heading("summary", text="What will happen")
        self.tree.column("summary", width=620)
        bar = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)

    def set_rows(self, rows: List[PreviewRow]) -> None:
        self.rows = list(rows)
        self.tree.delete(*self.tree.get_children())
        for row in self.rows:
            self.tree.insert("", "end", iid=row.row_id,
                             values=(_CHECKED if row.checked else _UNCHECKED, row.summary))

    def set_all(self, checked: bool) -> None:
        if self._is_busy():
            return
        self.rows = set_all(self.rows, checked)
        self._redraw_ticks()

    def _redraw_ticks(self) -> None:
        for row in self.rows:
            self.tree.set(row.row_id, "tick", _CHECKED if row.checked else _UNCHECKED)

    def _on_click(self, event: Any) -> None:
        # Rows are replaced when a job finishes, so ignore clicks while one is running.
        if self._is_busy() or self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.rows = toggle(self.rows, row_id)
            self._redraw_ticks()


class _App:
    def __init__(self, tk: Any, ttk: Any, filedialog: Any, messagebox: Any, root: Any) -> None:
        self._tk = tk
        self._filedialog = filedialog
        self._messagebox = messagebox
        self.root = root
        self.rules = load_rules(None)
        self.session: Optional[MailSession] = None
        self._account = ""                      # fingerprint of the signed-in account, for undo logs
        self._secrets: List[str] = []           # typed sign-in values, only to scrub them out of messages
        self._previewed_folder: Optional[Path] = None   # what Apply sorts: the folder that was previewed
        self._busy = False
        self._always_buttons: List[Any] = []   # usable whenever no job is running
        self._mail_buttons: List[Any] = []     # also need a signed-in session

        root.title("CleanUp")
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.status = tk.StringVar(value="Ready. Nothing changes until you confirm.")

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)
        email_tab = ttk.Frame(notebook)
        desktop_tab = ttk.Frame(notebook)
        notebook.add(email_tab, text="Email")
        notebook.add(desktop_tab, text="Desktop")
        ttk.Label(root, textvariable=self.status, anchor="w").pack(fill="x", padx=8, pady=(0, 8))

        self._build_email(ttk, email_tab)
        self._build_desktop(ttk, desktop_tab)
        self._refresh_buttons()

    # ---- layout ----

    def _button(self, ttk: Any, parent: Any, text: str, command: Callable[[], None],
                needs_session: bool = False) -> Any:
        button = ttk.Button(parent, text=text, command=command)
        (self._mail_buttons if needs_session else self._always_buttons).append(button)
        return button

    def _build_email(self, ttk: Any, tab: Any) -> None:
        form = ttk.Frame(tab)
        form.pack(fill="x", padx=8, pady=8)
        self.host_var = self._tk.StringVar()
        self.user_var = self._tk.StringVar()
        for row, (label, var) in enumerate((("Host", self.host_var), ("Address", self.user_var))):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(form, textvariable=var, width=40).grid(row=row, column=1, sticky="we", pady=2)
        ttk.Label(form, text="App password").grid(row=2, column=0, sticky="w", pady=2)
        # An Entry, not a StringVar: the password is read once on Connect, then wiped from the box.
        self.password_entry = ttk.Entry(form, show="*", width=40)
        self.password_entry.grid(row=2, column=1, sticky="we", pady=2)
        self._button(ttk, form, "Connect", self._connect).grid(row=0, column=2, rowspan=3, padx=8)
        ttk.Label(form, text=PASSWORD_NOTE).grid(row=3, column=0, columnspan=3, sticky="w")
        form.columnconfigure(1, weight=1)

        top = ttk.Frame(tab)
        top.pack(fill="x", padx=8)
        self._button(ttk, top, "Report", self._mail_report, True).pack(side="left", padx=2)
        self._button(ttk, top, "Preview labels", self._preview_labels, True).pack(side="left", padx=2)
        self._button(ttk, top, "Preview trash", self._preview_trash, True).pack(side="left", padx=2)

        self.mail_list = _RowList(ttk, tab, lambda: self._busy)
        self.mail_list.frame.pack(fill="both", expand=True, padx=8, pady=8)

        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self._button(ttk, bottom, "Select all", lambda: self.mail_list.set_all(True)).pack(side="left", padx=2)
        self._button(ttk, bottom, "Select none", lambda: self.mail_list.set_all(False)).pack(side="left", padx=2)
        self._button(ttk, bottom, "Undo...", self._undo_mail, True).pack(side="right", padx=2)
        self._button(ttk, bottom, "Apply selected", self._apply_mail, True).pack(side="right", padx=2)

    def _build_desktop(self, ttk: Any, tab: Any) -> None:
        top = ttk.Frame(tab)
        top.pack(fill="x", padx=8, pady=8)
        ttk.Label(top, text="Folder").pack(side="left")
        self.folder_var = self._tk.StringVar(value=str(default_desktop_path()))
        ttk.Entry(top, textvariable=self.folder_var).pack(side="left", fill="x", expand=True, padx=6)
        self._button(ttk, top, "Choose...", self._choose_folder).pack(side="left", padx=2)
        self._button(ttk, top, "Preview", self._preview_desktop).pack(side="left", padx=2)

        self.desktop_list = _RowList(ttk, tab, lambda: self._busy)
        self.desktop_list.frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", padx=8, pady=(0, 8))
        self._button(ttk, bottom, "Select all", lambda: self.desktop_list.set_all(True)).pack(side="left", padx=2)
        self._button(ttk, bottom, "Select none", lambda: self.desktop_list.set_all(False)).pack(side="left", padx=2)
        self._button(ttk, bottom, "Undo...", self._undo_desktop).pack(side="right", padx=2)
        self._button(ttk, bottom, "Apply selected", self._apply_desktop).pack(side="right", padx=2)

    # ---- busy state, worker thread, errors ----

    def _refresh_buttons(self) -> None:
        for button in self._always_buttons:
            button.state(["disabled"] if self._busy else ["!disabled"])
        usable = not self._busy and self.session is not None
        for button in self._mail_buttons:
            button.state(["!disabled"] if usable else ["disabled"])

    def _run(self, working_text: str, work: Callable[[], Any], done: Callable[[Any], None],
             on_error: Optional[Callable[[BaseException], None]] = None) -> None:
        """Run work() off the main thread, then done(result) back on it (or on_error(exc))."""
        self._busy = True
        self.status.set(working_text)
        self._refresh_buttons()
        results: "queue.Queue[Any]" = queue.Queue()

        def target() -> None:
            try:
                results.put(("ok", work()))
            except Exception as exc:  # reported to the user by the main thread
                results.put(("error", exc))

        def poll() -> None:
            try:
                outcome, value = results.get_nowait()
            except queue.Empty:
                self.root.after(100, poll)
                return
            self._busy = False
            self._refresh_buttons()
            if outcome == "ok":
                done(value)
            elif on_error is not None:
                on_error(value)
            else:
                self._show_error(value)

        threading.Thread(target=target, daemon=True).start()
        self.root.after(100, poll)

    def _describe(self, exc: BaseException) -> str:
        """Text that is safe to show. Only the known error types show their own text; for anything
        else the dialog gets the type name, and the details go to a private file with the sign-in
        values removed."""
        if isinstance(exc, _SHOWABLE_ERRORS) and str(exc):
            return scrub(str(exc), self._secrets)
        try:
            path = write_error_log(cli.data_dir(), error_report(exc, self._secrets))
            where = "Details, with your password and address removed, were saved to %s." % path
        except OSError:
            where = "The details could not be saved."
        return "Something unexpected went wrong (%s). %s" % (type(exc).__name__, where)

    def _show_error(self, exc: BaseException, undo_path: Optional[Path] = None) -> None:
        """Show an error. With `undo_path`, an apply stopped half way: say where the undo file is."""
        lost = isinstance(exc, ConnectionLost)
        if lost:   # the connection is dead: the user has to connect again
            self.session = None
            self._refresh_buttons()
        text = self._describe(exc)
        if undo_path is not None:
            text = stopped_text(text, undo_path, lost)
        if self.session is None:
            self._secrets = []   # nothing is connected, so there is nothing left to hide
        self.status.set("Stopped: see the message.")
        self._messagebox.showerror("CleanUp", text)

    def _apply_failed(self, log: UndoLog, exc: BaseException) -> None:
        """An apply raised. If it had not changed anything yet there is nothing to undo."""
        if isinstance(exc, FolderChanged):
            self._discard_unused(log)
            self.mail_list.set_rows([])
            self.status.set("The folder changed. Please preview again.")
            self._messagebox.showerror("CleanUp", STALE_PREVIEW_TEXT)
        elif not log.entries:
            self._discard_unused(log)
            self._show_error(exc)
        else:
            self._show_error(exc, undo_path=log.path)

    @staticmethod
    def _discard_unused(log: UndoLog) -> None:
        if not log.entries:
            try:
                log.path.unlink()
            except OSError:
                pass

    def _start_log(self, log: UndoLog) -> bool:
        """Make the undo file exist before the first change, and show where it is."""
        try:
            log.save()
        except UndoError as exc:
            self._show_error(exc)
            return False
        return True

    def _on_close(self) -> None:
        if self._busy:
            self._messagebox.showinfo("CleanUp", "Please wait until the current job has finished.")
            return
        if self.session is not None:
            self.session.close()
        self._secrets = []
        self.root.destroy()

    # ---- email ----

    def _connect(self) -> None:
        host = self.host_var.get().strip()
        user = self.user_var.get().strip()
        password = self.password_entry.get()
        problems = validate_connection_fields(host, user, password)
        if problems:
            self._messagebox.showerror("CleanUp", "\n".join(problems))
            return
        self.password_entry.delete(0, "end")   # wiped from the box as soon as it has been read
        old, self.session = self.session, None
        self._secrets = [password, user]
        self._account = account_fingerprint(host, user)
        self.mail_list.set_rows([])

        def work() -> MailSession:
            if old is not None:
                old.close()
            return MailSession.connect(Credentials(host=host, username=user, password=password))

        def done(session: MailSession) -> None:
            self.session = session
            self._refresh_buttons()
            self.status.set("Connected. Nothing has been changed.")

        self._run("Connecting...", work, done)

    def _signed_in(self) -> Optional[MailSession]:
        if self.session is None:
            self._messagebox.showerror("CleanUp", "Connect to your mail first.")
        return self.session

    def _mail_report(self) -> None:
        session = self._signed_in()
        if session is None:
            return

        def work() -> str:
            report = build_report(session.scan(self.rules), self.rules)
            add_server_counts(report, session, self.rules)   # the whole folder, not just the newest messages
            return format_report(report, self.rules.older_than_days)

        def done(text: str) -> None:
            self.status.set("Report ready. Nothing was changed.")
            self._show_text("Mail report", text, saveable=True)

        self._run("Reading your mail headers (nothing is changed)...", work, done)

    def _preview_labels(self) -> None:
        session = self._signed_in()
        if session is None:
            return

        def work() -> List[PreviewRow]:
            messages = session.scan(self.rules)
            # Without Gmail labels a label is a folder and labelling MOVES mail: leave protected mail out.
            return rows_from_labels(plan_labels(messages, self.rules, move_mode=not session.is_gmail))

        def done(rows: List[PreviewRow]) -> None:
            self.mail_list.set_rows(rows)
            self.status.set("%d messages could be labelled. Nothing has been changed yet." % len(rows))

        self._run("Scanning...", work, done)

    def _preview_trash(self) -> None:
        session = self._signed_in()
        if session is None:
            return

        def work() -> Any:
            # The server finds the old mail in the whole folder; only the oldest candidates are read.
            messages, candidates = session.scan_trash_candidates(self.rules)
            actions, eligible = plan_trash(messages, self.rules)
            return (rows_from_trash(actions),
                    trash_status_text(len(actions), eligible, len(messages), candidates,
                                      self.rules.older_than_days))

        def done(result: Any) -> None:
            rows, status = result
            self.mail_list.set_rows(rows)
            self.status.set(status)

        self._run("Scanning...", work, done)

    def _apply_mail(self) -> None:
        session = self._signed_in()
        rows = self.mail_list.rows
        chosen = selected_payloads(rows)
        if session is None:
            return
        if not chosen:
            self._messagebox.showinfo("CleanUp", "Nothing is ticked. Preview first, then tick what you want.")
            return
        kind = rows[0].kind
        if not self._messagebox.askyesno("CleanUp", confirm_text(kind, len(chosen))):
            return

        try:
            # Same shape as the command line makes; the library adds the folder versions to it.
            log = UndoLog("mail", cli.data_dir() / "undo",
                          meta={"account": self._account, "uidvalidity": {}})
        except UndoError as exc:
            self._show_error(exc)
            return
        if not self._start_log(log):
            return

        def work() -> Any:
            # The library re-reads every message just before changing it and refuses if the
            # folder was renumbered since the preview (FolderChanged: nothing is changed).
            if kind == "trash":
                result = session.apply_trash(chosen, log, self.rules)
            else:
                result = session.apply_labels(chosen, log, self.rules)
            return (result, log.path, session_notes(session.skip_reasons, session.created_folders)
                    + ["Note: " + str(note) for note in getattr(result, "notes", [])])

        self._run("Applying... Undo file: %s" % log.path, work, self._finished,
                  lambda exc: self._apply_failed(log, exc))

    def _undo_mail(self) -> None:
        session = self._signed_in()
        if session is None:
            return
        log = self._pick_undo_log("mail")
        if log is None:
            return
        self._run("Undoing...", lambda: (session.undo(log), None, []), self._finished)

    # ---- desktop ----

    def _choose_folder(self) -> None:
        chosen = self._filedialog.askdirectory(initialdir=self.folder_var.get() or None)
        if chosen:
            self.folder_var.set(chosen)

    def _preview_desktop(self) -> None:
        text = self.folder_var.get().strip()
        if not text:   # Path("") would silently mean the current folder
            self._messagebox.showerror("CleanUp", "Choose a folder first.")
            return
        folder = Path(text)
        rules = self.rules

        def work() -> List[PreviewRow]:
            return rows_from_moves(plan_desktop(folder, rules))

        def done(rows: List[PreviewRow]) -> None:
            self.desktop_list.set_rows(rows)
            self._previewed_folder = folder   # Apply sorts this folder, whatever the box says by then
            self.status.set("%d files could be sorted. Nothing has been moved yet." % len(rows))

        self._run("Looking at the folder...", work, done)

    def _apply_desktop(self) -> None:
        chosen = selected_payloads(self.desktop_list.rows)
        if not chosen:
            self._messagebox.showinfo("CleanUp", "Nothing is ticked. Preview first, then tick what you want.")
            return
        folder = self._previewed_folder
        if folder is None:
            self._messagebox.showinfo("CleanUp", "Preview a folder first.")
            return
        if not self._messagebox.askyesno("CleanUp", confirm_text("move", len(chosen))):
            return
        try:
            log = new_desktop_log(folder, cli.data_dir() / "undo")   # the only way desktop logs are made
        except (SafetyError, UndoError, OSError) as exc:
            self._show_error(exc)
            return
        if not self._start_log(log):
            return

        def work() -> Any:
            return apply_moves(chosen, log, recent_minutes=self.rules.recent_minutes), log.path, []

        self._run("Moving files... Undo file: %s" % log.path, work, self._finished,
                  lambda exc: self._apply_failed(log, exc))

    def _undo_desktop(self) -> None:
        log = self._pick_undo_log("desktop")
        if log is None:
            return
        self._run("Undoing...", lambda: (undo_run(log), None, []), self._finished)

    # ---- shared ----

    def _pick_undo_log(self, kind: str) -> Optional[UndoLog]:
        """Ask for an undo file and a yes. Returns None if the user backs out or the file is wrong."""
        undo_dir = cli.data_dir() / "undo"
        path = self._filedialog.askopenfilename(
            title="Choose an undo file",
            initialdir=str(undo_dir) if undo_dir.is_dir() else None,
            filetypes=[("Undo files", "*.json"), ("All files", "*")],
        )
        if not path:
            return None
        try:
            log = UndoLog.load(Path(path))
        except (UndoError, OSError) as exc:
            self._show_error(exc)
            return None
        if log.kind != kind:
            self._messagebox.showerror("CleanUp", "That undo file is for %s, not %s." % (log.kind, kind))
            return None
        if log.undone:
            self._messagebox.showerror("CleanUp", "That undo file was already used. Running it again could "
                                                  "move things that have changed since.")
            return None
        if not self._messagebox.askyesno("CleanUp", undo_confirm_text(len(log.entries))):
            return None
        return log

    def _finished(self, outcome: Any) -> None:
        result, undo_path, notes = outcome
        self.mail_list.set_rows([])
        self.desktop_list.set_rows([])
        self._previewed_folder = None
        self.status.set("Finished. See the summary.")
        self._messagebox.showinfo("CleanUp", format_result(result, undo_path, notes))

    def _show_text(self, title: str, text: str, saveable: bool = False) -> None:
        window = self._tk.Toplevel(self.root)
        window.title(title)
        frame = self._tk.Frame(window)
        frame.pack(fill="both", expand=True)
        box = self._tk.Text(frame, width=100, height=30, wrap="none")
        down = self._tk.Scrollbar(frame, orient="vertical", command=box.yview)
        across = self._tk.Scrollbar(frame, orient="horizontal", command=box.xview)
        box.configure(yscrollcommand=down.set, xscrollcommand=across.set)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        box.grid(row=0, column=0, sticky="nsew")
        down.grid(row=0, column=1, sticky="ns")
        across.grid(row=1, column=0, sticky="ew")
        box.insert("1.0", text)
        box.configure(state="disabled")
        buttons = self._tk.Frame(window)
        buttons.pack(fill="x")
        if saveable:
            self._tk.Button(buttons, text="Save...", command=lambda: self._save_report(text)).pack(
                side="left", padx=4, pady=4)
        self._tk.Button(buttons, text="Close", command=window.destroy).pack(side="right", padx=4, pady=4)

    def _save_report(self, text: str) -> None:
        try:
            path = save_report_file(cli.data_dir() / "reports", text)
        except OSError as exc:
            self._messagebox.showerror("CleanUp", "Could not save the report: %s" % (exc.strerror or exc))
            return
        self._messagebox.showinfo("CleanUp", "Report saved to %s" % path)


def main() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError:
        print(NO_TK_MESSAGE, file=sys.stderr)
        return 1
    if sys.platform == "darwin" and float(tk.TkVersion) < 8.6 and not os.environ.get("CLEANUP_ALLOW_OLD_TK"):
        print(OLD_TK_MESSAGE % tk.TkVersion, file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print("Could not open a window (%s); use the command line instead (cleanup --help)." % exc,
              file=sys.stderr)
        return 1
    _App(tk, ttk, filedialog, messagebox, root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
