# Contributing to CleanUp

Thanks for helping. CleanUp runs on strangers' mailboxes and files, so the rules below are requirements.

## Run the tests

From the repository root:

```
python3 -m unittest discover -s tests -t .
```

On Windows use `python` instead of `python3`. Add `-v` to list every test. You need Python 3.9 or newer. There is
nothing to install: the project uses the standard library only, and the tests find `src/` by themselves. The window
tests are skipped where tkinter or a display is missing. For how the code and the tests are organised, read
[docs/DESIGN.md](docs/DESIGN.md).

## Ground rules

- **Standard library only.** No third-party dependencies.
- **Python 3.9 compatible.** Start modules with `from __future__ import annotations`; no `match` statements,
  no `X | Y` unions at runtime, no `list[int]` outside annotations.
- **License header.** Every source file starts with `# SPDX-License-Identifier: GPL-3.0-or-later`. By contributing
  you agree your work is released under that license.
- **Tests use `unittest`.** A change that alters behaviour needs a test. Never weaken or delete a test to make
  it pass.
- **Tests never touch real things.** No real mailbox, no real network, no real Desktop, no real home folder. Use
  `tempfile.TemporaryDirectory()` and fake objects (see `tests/fake_imap.py`), and point `CLEANUP_HOME` at a temporary
  folder if the code under test writes to CleanUp's data folder.
- **Never log a password.** Not in a log line, an exception message, a repr or a test's expected output.
- **Safety first.** Mail goes to Trash only, never `EXPUNGE` on Gmail, never an unscoped `EXPUNGE` anywhere.
  Desktop files are moved, never deleted or overwritten. Every change is written to an undo log before it happens.
- **Keep it plain and short.** Comments say why, not what. No dead code, no unused options.

## No real data, anywhere

Do not put real names, addresses, passwords, tokens, usernames or home-folder paths in code, tests, issues, pull
requests or screenshots. Use `example.com` and `example.org` addresses and made-up file names. The one exception is
a test of `guess_imap_host`, which needs a real provider's domain; mark it with the comment
`# real provider domain on purpose: tests the host guess`. Undo logs and
reports describe a real mailbox or folder: redact them before sharing.

## Reporting a bug

Open an issue with: your operating system, Python version, the command you ran (without credentials) and the
message you saw. If you tested against a provider, say which one and whether it worked: that helps the "tested on"
table in the README. For security problems, follow `SECURITY.md` instead of opening a public issue.
