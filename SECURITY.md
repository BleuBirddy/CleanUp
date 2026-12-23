# Security

CleanUp signs in to your mailbox and moves files on your computer, so it is built to ask for as little as
possible and to change as little as possible. This page says what it does with your credentials and your data, and
how to report a problem.

## How credentials are handled

- **Not stored by default.** CleanUp does not save your password anywhere unless you choose to put it in a
  credentials file yourself.
- **Where sign-in details can come from.** For each detail, in this order: a command-line flag, an environment
  variable, the credentials file, then a prompt. The flags cover only the **host, port and user name**
  (`--host`, `--port`, `--user`), not the password. The password comes from `CLEANUP_IMAP_PASSWORD`, the
  credentials file, or a prompt (which does not echo what you type; prompts are used only when the program is run
  from a terminal). The window has its own masked box. There is deliberately no password flag (it would show up in
  the list of running programs and in your shell history); an option like `--password` is refused with an error
  that does not repeat what you typed.
- **Shell history.** The password flag does not exist, but typing `CLEANUP_IMAP_PASSWORD=... cleanup report` (or
  `export CLEANUP_IMAP_PASSWORD=...`) in a shell puts the password in that shell's history. Prefer the prompt, or a
  credentials file that only you can read.
- **Credentials file.** If you use one (`~/.cleanup/credentials` or `--credentials FILE`), it holds `KEY=VALUE` lines
  with the same names as the environment variables. On macOS and Linux CleanUp refuses to read it unless you own
  it and nobody else can access it: run `chmod 600` on the file. The check is skipped on Windows. Error messages
  about the file never show its contents.
- **The window.** The password is read once when you press Connect and the box is cleared at once. The window
  keeps it in memory only while connected (it needs it to sign in again); it is gone when you close the window.
- **Never logged.** The password is not written to reports, undo files or error messages. Error text, on the
  command line and in the window, is passed through a scrubber that replaces the password with `***` before it is
  shown. A password given in the wrong place on the command line is not echoed back either.
- **Unexpected errors in the window.** If something unexpected goes wrong, the dialog shows only the kind of error.
  The full details are appended to `gui-error.log` in CleanUp's data folder (`~/.cleanup/` unless `CLEANUP_HOME` is
  set; on macOS and Linux the file is readable only by you). Your password and address are removed from that text;
  other text, such as a folder name that appears in an error, is not.
- **Certificates are verified.** CleanUp connects to the IMAP host you give it over TLS (port 993 by default) and
  checks the server's certificate against the system's trusted authorities. There is no STARTTLS and no plain-text
  connection.
- **Only your mail server is contacted.** CleanUp makes no other network connections and has no web, update or
  crash-report calls.
- **No telemetry.** Nothing is collected or sent anywhere.
- **Message bodies are never read.** CleanUp fetches headers, sizes and flags only, and reads without marking
  anything as read.
- **Least-destructive actions.** Mail is moved to Trash, never permanently deleted, and Trash is never emptied.
  Desktop files are moved into a `Sorted` folder, never deleted or overwritten. Every run writes an undo file
  before it changes anything. See the [README](README.md) for details.

Use an **app password** (a separate password your provider lets you create for one program) rather than your main
account password where your provider offers it. You can revoke an app password at any time from your provider's
account settings without changing your main password.

## What CleanUp writes to disk

All of it goes in CleanUp's data folder (`~/.cleanup/`, or the folder named by `CLEANUP_HOME`). On macOS and Linux
these files are created readable only by you.

- **Reports** (`reports/`, from `cleanup report` or the window's Save button) contain your **sender addresses and
  message subjects**, with sizes and counts. They contain no message bodies.
- **Mail undo files** (`undo/mail-...json`) contain message numbers, Message-ID headers, folder and label names,
  and a short code identifying the account. They do not contain subjects or sender addresses.
- **Desktop undo files** (`undo/desktop-...json`) contain **full file paths** (so file names), sizes and modification
  times.
- **`gui-error.log`**: see above.

None of these contain a password, but they do describe your mailbox and your folders, so do not post them publicly
or attach them to an issue without removing the private parts.

## Limits worth knowing

- This is version 0.1. Beyond automated tests with fake servers, it has had small real checks on one personal Gmail
  account and nothing else. See "Status and limits" in the README.
- Anyone who can read your environment, your credentials file or your shell history on your own computer can see
  what you put there. Keep the credentials file at mode 600.

## Reporting a vulnerability

Please use GitHub's **private security advisory** feature on this repository (the "Security" tab, then
"Report a vulnerability") so the problem can be fixed before it is made public. Do not open a public issue for a
security problem, and do not include real passwords, real mail or real file names in your report: describe the
steps with made-up data.
