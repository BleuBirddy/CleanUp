# CleanUp design notes

For people who want to change the code. For what the program does for users, see the [README](../README.md);
for credentials and reporting problems, see [SECURITY.md](../SECURITY.md).

CleanUp is plain Python 3.9+ with only the standard library. The package is `src/cleanup/`; the import name is
`cleanup` and the pip name is `cleanup-tool`.

## Modules

| Module | What it does |
|---|---|
| `models.py` | The shared data types (below). No logic. |
| `rules.py` | `load_rules(path)` reads the JSON settings file and checks every key and range; every problem raises `RulesError` naming the field. Also the Gmail category checks (`check_category`, `parse_categories`, `check_server_categories`; `CategoryError` is a `RulesError`) and the sender checks (`check_sender_entry`, `parse_senders`, `check_sender_not_own`, `check_sender_age`; `SenderError` is a `RulesError`; `SENDER_PUBLIC_DOMAINS`). |
| `safety.py` | `scrub` (removes secrets from text), `assert_safe_folder` (which folders may be sorted), `load_credentials` (flags/env, file, prompt), `guess_imap_host`, `account_fingerprint`. |
| `undo.py` | `UndoLog`: the JSON file that records every change so it can be reversed. |
| `desktop_cleaner.py` | Plan (`plan_desktop`), apply (`apply_moves`) and reverse (`undo_run`) the file sorting; `new_desktop_log` creates the log; `default_desktop_path` finds the Desktop. |
| `mail_plan.py` | Pure functions, no network: parse headers into `MessageInfo`, decide protection, plan labels and trash, build and format the report. |
| `mail_imap.py` | All IMAP traffic: `MailSession` connects (implicit TLS, certificate verified), scans (`scan`: the newest messages; `trash_candidate_uids` and `scan_trash_candidates`: old mail found by a server search), applies labels or Trash moves in batches of 50, marks unread mail as read in batches of 500 (`markread_candidates`, `apply_markread`), and undoes all of these (also in batches). |
| `cli.py` | The `cleanup` command (`report`, `label`, `trash`, `markread`, `desktop`, `undo`): argument parsing, the dry-run/apply flow, printing, exit codes. |
| `gui_logic.py` | Window logic without tkinter: preview rows, confirmation text, result text, error log, report file. |
| `gui.py` | The tkinter window. tkinter is imported inside `main()` so the module imports without it. |
| `__main__.py` | `python -m cleanup` calls `cli.main()`. |

The flow is always **plan, then apply**. Planning (`plan_desktop`, `plan_labels`, `plan_trash`) only reads. Applying
takes the plan plus an `UndoLog`, saves the log first, and only then changes anything. The command line and the
window call the same functions.

## Data types (`models.py`)

- `Rules`: all settings with their defaults (`scan_folder`, `scan_limit`, `older_than_days`, `max_per_run`,
  `big_attachment_mb`, `label_prefix`, `protected_labels`, `allow_senders`, `label_rules`, `trash_categories`,
  `category_age_days`, `trash_senders`, `desktop_categories`, `sorted_dir_name`, `recent_minutes`). `DEFAULT_DESKTOP_CATEGORIES` holds
  the default desktop categories; `GMAIL_CATEGORIES` (`promotions`, `social`, `updates`, `forums`)
  the four tabs cleaned as a whole, `TRASH_CATEGORIES` those plus `primary` (everything `--category`,
  `trash_categories` and `category_age_days` accept; primary only ever means bulk mail, see below), and
  `UPDATES_MIN_AGE_DAYS` / `PRIMARY_MIN_AGE_DAYS` (both 365) the default minimum ages of Updates and Primary.
  The sender mode constants are `SENDER_DEFAULT_AGE_DAYS` (730), `SENDER_MIN_AGE_DAYS` (180), `SENDER_MAX_ENTRIES` (100)
  and `SENDER_REASON` (`"sender"`). The mark-as-read constants are `MARKREAD_CATEGORIES` (= `TRASH_CATEGORIES`),
  `MARKREAD_MAX_AGE_DAYS` (3650), `MARKREAD_MAX_DEFAULT` (20000) and `MARKREAD_MAX_LIMIT` (50000).
- `Credentials`: `host`, `username`, `password` (left out of `repr`), `port` (default 993).
- `Move`: one planned file move (`src`, `dst`, `category`).
- `MessageInfo`: one scanned message: uid, folder, sender address and domain, subject, `date`, `internal_date`
  (arrival time), `list_unsubscribe`, size, flags, labels, `message_id`, `is_promotion`, `category` (the Gmail
  category the trash search found it in, `""` = none; promotions also set `is_promotion`), `uidvalidity`, and
  `protected_unknown` (flags, labels or the From header could not be read reliably, so the message counts as
  protected).
- `LabelAction`, `TrashAction`: one planned mail change; both carry the folder's `uidvalidity` from the scan.
  `TrashAction` also has `reason` (`promotion` and `newsletter` as before; the category name for `social`,
  `updates` and `forums`; `primary-bulk` for Primary; `sender` for sender mode), `message_id`, `category` (checked
  again at apply time, see below) and `sender` (sender mode only: the named entry the From address matched, checked
  again at apply time).
- `MarkReadSearch`: what `markread_candidates` found: `folder`, `uidvalidity` (of that folder when it was searched) and
  `uids` (ascending). It carries the version the numbers came from to `apply_markread`.
- `ApplyResult`: `done`, `skipped` and `failed` (a list of `(what, why)`; `why` is already scrubbed), and `notes`
  (text that is not a failure, for example that the new number of some moved messages could not be verified).
- `Report`: the numbers behind `cleanup report`. `inbox_total` (messages in the folder, 0 = unknown) and
  `trash_candidates` (the server's count for the trash search before protection checks, `None` = not computed)
  are set by the command line or window after `build_report`, because they need the server. On Gmail
  `category_counts` (a list of `(category, minimum age in days, server count)`) and `trash_categories` are set the
  same way (`add_server_counts`); both default to `None` and `format_report` leaves them out then.

## Gmail categories and their ages

`rules.trash_categories` (default `["promotions"]`; allowed `promotions`, `social`, `updates`, `forums`, validated
in `rules.py`; unknown names are refused with a message and never reach the server, even when code
builds a `Rules` by hand; `primary` is allowed but is a special case, see "Primary: bulk mail only") says which categories `trash` cleans, and the minimum age of each one is
`mail_plan.category_age_days(rules, category)`: `rules.category_age_days[c]` if present, else
`max(older_than_days, 365)` for `updates` (receipts, bills and confirmations live there) and for `primary`
(personal mail), and `older_than_days` for the others. `cleanup trash --older-than N` sets `category_age_days` for every selected category, so it applies to
Updates too. On a server that is not Gmail any category other than promotions is a `CategoryError` (the command line
prints one line and exits 1); promotions there keep the old `SEARCH BEFORE` path with `older_than_days`.

`MailSession._trash_search` sends one `UID SEARCH X-GM-RAW "category:<c> older_than:<N>d"` per selected category and
takes the union. A message found by more than one search is counted once and tagged with the STRICTEST category
(`_pick_category`: longest minimum age, then updates, then order), so the Updates subject filter and age cannot be
dodged by a second category label. The fetched `MessageInfo` carries `category`.

`plan_trash` makes a message with a category eligible only when that category is selected, it is older than that
category's minimum age, and it passes every protection and the receipt rule. For `updates` ONLY it also refuses a
subject containing any word of `mail_plan.UPDATES_PROTECTED_WORDS` (case-insensitive substring; deliberately broad,
see the comment at the constant). A message with no category still qualifies as a newsletter through
`List-Unsubscribe`, as before. `scan` (used by `report` and `label`) tags promotions and every selected category
except `primary` (its bulk-mail test needs the Sent folder, which a read-only scan does not read).

## Primary: bulk mail only

`primary` is in `models.TRASH_CATEGORIES` but is never the default (`DEFAULT_TRASH_CATEGORIES` stays `promotions`) and
it never means "all of Primary". The decisions are split so that each part is testable alone:

- `mail_plan.plan_trash(msgs, rules, now, correspondents)`: a primary message is planned only if `correspondents` is
  given (a `mail_plan.Correspondents`; `None` means the Sent folder was not read, so nothing from primary is
  planned: the default fails closed), it has a `List-Unsubscribe` header and a readable sender, its subject has none
  of `UPDATES_PROTECTED_WORDS` or `PRIMARY_EXTRA_PROTECTED_WORDS` (money, health, school, legal, housing, travel; a
  broad substring match on purpose, see the comment at the constant), the sender is not `correspondents.knows(...)`,
  it is older than `category_age_days(rules, "primary")` (default 365, explicit wins) and it passes every ordinary
  protection and the receipt rule. Reason `primary-bulk`.
- `Correspondents` is built from the To/Cc headers of the Sent folder. It holds every address, and every domain
  except `PUBLIC_MAIL_DOMAINS` (gmail.com, yahoo.com, outlook.com, hotmail.com, icloud.com, aol.com, proton.me,
  protonmail.com), for which only the exact address counts. `knows(addr)` is true for a known address and for an
  address whose domain or parent domain is a known domain (a design choice where the brief said "the domain": a
  subdomain of a written-to domain is covered too, the safer reading).
- `MailSession.load_correspondents()` reads the Sent folder once per session: LIST finds the `\Sent` attribute
  (fallback `[Gmail]/Sent Mail`), `EXAMINE`, `UID SEARCH ALL`, then `UID FETCH <set> (BODY.PEEK[HEADER.FIELDS (TO
  CC)])` for the newest `SENT_SCAN_LIMIT` (5000) numbers in chunks of 200. Any refusal (folder missing, search or
  fetch refused) raises `PrimaryUnavailable` (a `MailError`; the command line prints it and exits 1 instead of 3);
  a lost connection stays `ConnectionLost`.
- `_trash_search(..., for_cleaning=True)` (used by `scan_trash_candidates`) loads the correspondents BEFORE sending any
  search when primary is selected, so an unreadable Sent folder means no search at all, also for the other categories
  of the same run. The counting paths (`trash_candidate_uids`, `category_count`) do not need it and do not read it.
  The search itself is the ordinary one, `UID SEARCH X-GM-RAW "category:primary older_than:<N>d"`, and the fetched
  messages carry `category="primary"`. A message also found under a longer-aged or equal category is planned under
  the strictest one as usual (`_pick_category`).
- At apply time `_judge` repeats the unsubscribe-header and correspondent tests on the freshly read message
  (`_category_problems` already covers the Gmail category as for the other non-promotion categories). The re-check
  FETCH asks for `LIST-UNSUBSCRIBE` as one more header name when the batch (or the one message) holds a primary
  action; the number of commands is unchanged, and a batch with no primary action sends the old line. A session that
  did not plan the actions reads the Sent folder in `apply_trash` before any folder is selected for changing; if
  that fails the primary actions are skipped with a reason and the others continue. The sets are cached for the
  session, so a message whose sender you wrote to AFTER the session read the Sent folder is only caught by a new
  session.
- Reports: `add_server_counts` adds `primary` to the per-category counts only when it is selected, and
  `format_report` labels it `primary (bulk mail only is moved)`. The command line prints one banner line when primary
  is selected (`cli.PRIMARY_LINE`).

## Sender-based cleanup: `trash --sender`

A separate, explicit, narrow mode, added because the old Primary mail of the person who asked for it is mostly
automated mail (orders, alerts) from a few hundred senders that Gmail marks Important, which every other cleanup
protects. The user's own words were: trash mail from senders I name, only when it is over 2 years old, even if Gmail
marked it Important, after I review a preview. Everything about it is therefore explicit and loud. It is in no way
connected to categories: a sender run ignores them, and `--sender` with `--category` (or with `trash_senders` in the
rules) is an error.

- **Entries** (`rules.check_sender_entry`, shared by `--sender` and `trash_senders`): lower-cased, trimmed; with `@` an
  exact address, without it a domain that matches itself and its subdomains (`mail_plan.match_sender_entry`, which
  uses the same domain test as `allow_senders`, so `notamazon.com` is not `amazon.com`; when several entries match,
  the exact address, then the longest domain). Refused: empty, anything but ASCII letters, digits and `. _ + = -`
  (spaces, quotes, angle brackets, backslash, backtick, operators of Gmail's search language), a domain without a
  dot, the public providers (`rules.SENDER_PUBLIC_DOMAINS`) as a domain, more than 100 distinct entries. The CLI
  also refuses the signed-in address and its domain (`check_sender_not_own`, run on the credentials before connecting).
- **Which list**: `--sender` if given (repeatable, comma separated), else `rules.trash_senders`; `--sender` replaces the
  rules list, like `--category` replaces `trash_categories`. Sender mode is on whenever the list is not empty.
- **Age** (`mail_plan.sender_age_days`): `--older-than` if given (error below `SENDER_MIN_AGE_DAYS`, 180), else
  `max(older_than_days, SENDER_DEFAULT_AGE_DAYS)`. The age is passed as an argument, not stored in `Rules`, so
  `category_age_days` and the settings table are untouched.
- **Search** (`MailSession.sender_candidate_uids`): Gmail `UID SEARCH X-GM-RAW "from:<entry> older_than:<N>d"` per entry;
  other servers `UID SEARCH FROM "<entry>" BEFORE <DD-Mon-YYYY>` per entry (`_imap_date`, English month names); the
  union, ascending. `scan_sender_candidates` reads the Sent folder FIRST (`load_correspondents("Sender cleanup")`; if
  it cannot be read, `PrimaryUnavailable`, exit code 1, no search), then fetches headers in chunks of 200 with
  `_fetch_headers` (no category) and runs `plan_sender_trash` after each chunk, stopping at `max_per_run` eligible
  or `scan_limit` read.
- **Plan** (`mail_plan.plan_sender_trash(msgs, rules, entries, age_days, now, correspondents)`): eligible when the From
  address matches an entry (a local check; the server's search is only a filter and is looser: IMAP `FROM` is a
  substring test), the message is older than the age (later of Date and INTERNALDATE, strict), it is not
  `is_sender_protected` and the sender is not a correspondent (`None` = Sent not read = nothing planned). The
  prominent comment above `match_sender_entry` and the docstring state what is NOT applied in this mode: the Gmail
  Important label, the receipt rule (`RECEIPT_WORDS`), `UPDATES_PROTECTED_WORDS` and `PRIMARY_EXTRA_PROTECTED_WORDS`.
  `is_sender_protected` is `is_trash_protected` with `ignore_gmail_important=True` (the label `\Important` is skipped;
  `protected_labels` is still honoured, also when it lists "Important"; a Gmail label without a backslash, even one
  named Important, is a user label and protects; the `$Important`/`important` keywords of other mail programs and
  `$label...` tags still protect, because "Gmail marked it Important" is what the user chose to ignore).
- **Apply** is the ordinary `apply_trash` (batches of 50, proof after each, undo entries unchanged). `_judge` branches
  on `action.reason == "sender"`: `is_sender_protected` on the fresh flags and labels (no Important rule), the fresh From
  address must still match `action.sender` (an action without an entry is never applied), and the correspondents
  check (`None` after a failed Sent read: skipped, "could not confirm"). The re-check FETCH is the standard line
  (`MESSAGE-ID FROM` is already in it), and since sender actions have no category there is no `X-GM-RAW` re-check
  either. `apply_trash` reads the Sent folder first in a session that did not plan, and holds sender (and Primary)
  actions back, with a reason, if it cannot.
- **CLI** (`cli._cmd_trash_senders`): the banner `cli.SENDER_LINE` is always the first line, then the usual "looked at" and
  plan lines (`[sender]  address  subject`), and in a dry run a per-sender table (`mail_plan.sender_table`: address,
  messages, how many carry Gmail's Important label; at most 100 rows, then a "... and N more senders" line, and a
  total). On `--apply` there is no prompt; the summary prints the table again for what really moved (the done entries
  of the undo log matched back to the plan), then the undo command.
- **Not done**: no window support, no per-sender age, and the real servers' answers to the `from:` / `FROM` searches
  are not verified (see below).

## Marking mail as read: `markread`

`cleanup markread [mail options] [--category NAME] [--older-than DAYS] [--max N] [--apply]` marks unread mail as read.
The ONE thing it changes is the `\Seen` flag: nothing is moved, copied, labelled or deleted, and no header or body is
read, so none of the protection rules apply (a starred or Important unread message is marked like any other). It was
added because the user's real complaint was the unread number on the Primary tab (8,714), not the size of the mail.

- **Options** (`cli.build_parser`): `--category NAME` (one of `promotions`, `social`, `updates`, `forums`, `primary`;
  all five are allowed because nothing is deleted; validated by `rules.check_category` before connecting, so an unknown
  name never reaches the server; omitted = the whole scan folder), `--older-than DAYS` (0..3650, default 0 = no age
  limit), `--max N` (1..50000, default 20000; the cap is applied in the command line to the ascending list). The folder
  is `--folder` / `scan_folder`. `rules.max_per_run` and the other trash settings are not used.
- **Candidates** (`MailSession.markread_candidates(folder, category, older_than_days, now)` returns a `MarkReadSearch`;
  read-only, `EXAMINE`; nothing fetched). Gmail with a category: `UID SEARCH X-GM-RAW "category:<c> is:unread
  older_than:<N>d"`, the `older_than` part only when N > 0. Gmail without one: `X-GM-RAW "is:unread older_than:<N>d"`
  for N > 0, else plain `UID SEARCH UNSEEN`. Other servers: `UID SEARCH UNSEEN`, plus `BEFORE <DD-Mon-YYYY>` (the
  `_imap_date` helper: English month names, cutoff = now in UTC minus N days) for N > 0. A category on a server that is
  not Gmail is a `CategoryError` (`rules.check_markread_category`), for every category: unlike `trash`, promotions
  has no non-Gmail meaning here. The answer is sorted ascending (oldest first).
- **Apply** (`apply_markread(folder, uidvalidity, uids, log)`): `SELECT` the folder writable and `_need_same_validity`
  (a changed `UIDVALIDITY` raises `FolderChanged` before any change; exit code 3 like the other apply paths), put the
  account and `uidvalidity` in `log.meta` exactly like `_bind`, save, then batches of `_MARK_BATCH` (500) numbers:
  write-ahead entries and ONE `log.save()`, ONE `UID STORE <compressed set> +FLAGS.SILENT (\Seen)`, then the PROOF
  `UID SEARCH UID <set> UNSEEN` (`_still_unseen`): numbers it lists were not marked. Proven entries become `done`
  (saved with the next batch and at the end). The numbers still unread get the STORE and the proof ONE more time
  (just those numbers); after that they are `failed` and their entries are taken out of the log, so no `done` entry
  exists for a message the check did not confirm. A refused `STORE` changes nothing: the batch is failed and its entries
  removed, and the next batch is still tried. A refused proof proves nothing: those messages are failed with "could not
  confirm" and their entries stay `pending` (the flag may be set; Undo treats `pending` like `done`). `ConnectionLost`
  and `KeyboardInterrupt` leave the batch `pending` and the log is saved on the way out (`try/finally`), like the other
  apply paths. This path does not use `_apply`/`_run_batch`: there is no re-check FETCH (nothing is protected) and no
  destination to verify.
  Known gap: the proof treats "not listed as unseen" as marked, so a message deleted or moved by someone else between
  the search and the change is counted as done (it is no longer unread; undo of it does nothing).
- **Command count**: 2,000 messages = 4 batches = CAPABILITY, EXAMINE, SEARCH, SELECT and 8 STORE/proof commands (12,
  after the sign-in); 1,203 messages = 3 batches (`UID STORE 1:500`, `501:1000`, `1001:1203`).
- **Output** (`cli._cmd_markread`): `Mark as read: unread mail in <folder> (Gmail category <c>), older than <N> days.`
  (or `, of any age`), `Unread messages that match: <n>.`, `<k> messages would be marked as read in this run, oldest
  first.`, the leftover line when `--max` cut the list (`<m> more matching messages left for a next run (at most <max>
  per run)`), then `DRY_RUN_LINE`. With `--apply`: `Undo file: ...`, `Marked as read: N, failed: M.`, notes and
  failures as for the other commands, the caveat line, and `To undo, run: cleanup undo FILE --user ADDRESS`. Exit code 1
  when anything failed. No match prints `Nothing to mark as read.` and exits 0 without an undo file.
- **Undo** (`MailSession._undo_markread`, called from `undo` for the entries whose action is `markread`; the other
  entries go the old way): `done` and `pending` entries are grouped by (folder, `uidvalidity`). A folder whose current
  `UIDVALIDITY` differs from the entry's is refused: the entries are `skipped` with a reason in `skip_reasons`, and
  no STORE is sent. Otherwise one `UID STORE <set> -FLAGS.SILENT (\Seen)` per 500 numbers, all counted as restored; a
  refused STORE is `failed` for that batch. There is no per-message check of the current state, so a message opened
  since is marked unread too (the README states this caveat). An entry with a bad number, folder, `uidvalidity` or
  state is `failed` ("damaged"). The log is marked undone only when nothing failed, as always, and the account check
  of `undo` (`account_fingerprint`) comes first.
- **Not done**: no window support, and `report` does not print per-folder unread counts (it would be one more
  command for a line nobody asked for).

## What is read: `label`/`report` and `trash`

- `label` and `report` read the headers of the newest `scan_limit` messages (`MailSession.scan`).
- `trash` does not. `MailSession.trash_candidate_uids` asks the server for the whole folder's old messages
  (read-only, nothing fetched): on Gmail `UID SEARCH X-GM-RAW "category:promotions older_than:<N>d"` (one such
  search per selected category, see above); elsewhere
  `UID SEARCH BEFORE <DD-Mon-YYYY>` (cutoff = now in UTC minus `older_than_days`; the month is always one of the
  English abbreviations, never from the locale), after which the planner keeps only messages with a
  `List-Unsubscribe` header. The numbers come back ascending, which is oldest first.
- `MailSession.scan_trash_candidates` fetches those headers in chunks of 200 with the same items and parsing as
  `scan` (and `is_promotion=True` for Gmail hits), runs `plan_trash` after each chunk, and stops when
  `max_per_run` messages are eligible, `scan_limit` candidates have been read, or none are left. It returns the
  messages read and the server's candidate count, and records what `scan` records (Message-IDs, rules, folder
  version), so the checks at apply time work the same.
- The server only narrows the list by age (and category on Gmail); everything about protection is decided locally.
- On Gmail `report` also asks, per category, how many messages are older than that category's minimum age
  (`MailSession.category_count`, four searches, five when primary is selected; counts only). They are extras like the two lines below: each one is
  skipped if the server refuses it and a failure never breaks the report.
- `MailSession.folder_size` is the `EXISTS` count the server sends when the folder is opened; `report` uses it and
  the candidate count for its "Inbox size" and "On the server" lines (`add_server_counts`; if either question
  fails the line is left out).

## Safety rules

These are the invariants the code and tests hold. A change that breaks one needs a very good reason.

**Everywhere**

- Nothing is permanently deleted. Mail goes to Trash; files go into a `Sorted` folder.
- Dry run first: nothing changes without `--apply` (command line) or a confirmation dialog (window).
- The undo log is saved before the first change, and again before every batch (see "Applying and undoing in batches").
- A password never appears in an error, a log, a repr or an undo file. Text that may contain one goes through
  `scrub`.
- Text from outside (subjects, file names) is stripped of control characters before it is printed.

**Desktop**

- `assert_safe_folder` refuses: a path that does not exist or is not a folder, the top of a file system, the home
  folder, a folder that contains the home folder, a mount point or drive root, folders that only hold drives or
  users (`/Volumes`, `/mnt`, `/media`, `/home`, `/Users`, `C:\Users`), the temp folder itself, system folders
  and anything inside them, `~/Library` or `AppData`, dot-folders directly in the home folder (such as `~/.ssh`),
  and any path containing a `.git`, `.ssh` or `.gnupg` folder. Folders on a mounted drive and inside the temp
  folder are allowed.
- Only the top level of the folder is looked at. Folders, symbolic links, hidden files, launchers (including macOS
  Finder aliases, recognised by their `book\0\0\0\0mark` file header; found on a real Desktop), unfinished
  downloads, Office lock files (`~$...`) and files whose modification or change time is within `recent_minutes` are left
  alone. The recent-file check is repeated at apply time.
- A symbolic link or file where the `Sorted` folder or a category folder should be is refused.
- Moves never overwrite. A file is moved by creating a hard link at the destination (which fails if the name is
  taken) and then removing the source; where links are impossible it is copied with an exclusive create, checked
  and then the source is removed. `shutil.move` is not used.
- Before moving each file, apply checks that it still has the size and times it had when planned.
- Undo reads the whole log first and refuses it if anything is off: wrong kind, already used, a folder that is
  not safe or not a plain full path, entries with the wrong fields, paths outside the sorted folder, links in the
  way. Only then does it move anything. A file whose size or modification time no longer matches the log is
  skipped.

**Mail**

- Scanning and searching select the folder read-only and fetch header fields with `BODY.PEEK`: bodies are never
  read and nothing is marked as read. The one deliberate exception that sets the read flag is `markread`, which
  changes that flag and nothing else, only with `--apply`, with a write-ahead log and a proof (see "Marking mail as
  read").
- Trash only. On Gmail a message is copied into the Trash folder, with no `\Deleted` flag and no `EXPUNGE`. Elsewhere
  `UID MOVE` is used if the server has `MOVE`; otherwise copy, then `\Deleted` and `UID EXPUNGE` (needs
  `UIDPLUS`). Without either, the message is skipped. There is no plain `EXPUNGE`, and the connection is closed with
  `LOGOUT`, never `CLOSE` (which would expunge messages flagged `\Deleted`).
- Folder versions: each message carries the folder's `UIDVALIDITY` from the scan. At apply time every folder must
  still have it, or nothing is changed (`FolderChanged`).
- Re-check: just before each batch of changes every message in it is read again (one `FETCH` for the batch). A
  message is left alone if it is gone, if its Message-ID differs from the one planned, or if it is now protected;
  the rest of the batch still moves. For a Trash action planned from social, updates or forums there is one more
  question per category and batch, `UID SEARCH UID <set> X-GM-RAW "category:<c>"` (`_category_problems`): a message
  that is not in the answer has left its category and is skipped; a refused search skips them all ("could not
  confirm"), because this check fails closed. Promotions are not re-checked this way: that path was verified on a
  real inbox without it and is left as it was, and an action with no category is not checked either.
- Protected (`is_protected_state`, `is_protected`, `is_trash_protected` in `mail_plan.py`): starred, draft, flagged
  `\Deleted`, `important` keywords, Thunderbird tags (`$label...`), the Gmail Important label, labels in
  `protected_labels`, allowlisted senders, and anything whose flags, labels or From could not be read. For
  Trash, any Gmail label that is not a system label and not under `<label_prefix>/` also protects.
- Receipts (subject contains "receipt", "invoice", "your order" or "order confirmation") are never trashed, in every
  category. Gmail Updates messages are additionally kept when the subject contains any word of the longer list
  `UPDATES_PROTECTED_WORDS`. Personal mail (`primary`) is only ever cleaned as bulk mail, with the extra tests above
  ("Primary: bulk mail only").
- Age is the later of the Date header and the server's arrival time; with neither, the message is not eligible.
  "Older than N days" is strict.
- Without Gmail labels, labelling moves the message into a folder `<prefix>/<name>`; protected messages are not
  planned, and folders are created and subscribed. A message without a Message-ID is not moved, because undo
  could not find it again.
- Sign-in: implicit TLS only (no STARTTLS), default context so the certificate is checked, 30 second timeout. User
  name and password must be ASCII without control characters.
- Undo of a mail log needs a session on the same account (compared by `account_fingerprint`).

## Applying and undoing in batches

A real Gmail inbox showed that one message at a time (re-check, COPY, COPYUID, a log save) costs about a third of a
second each, nearly all of it waiting for the network. `MailSession.apply_trash` and `apply_labels` therefore work
in batches of `_APPLY_BATCH` (50, a module constant) actions. `max_per_run` is still the only cap on how many
messages a run touches. For each batch, in this order:

1. **Validate** each action (valid number, label name, not already in Trash). A bad one fails or is skipped alone.
2. **Re-check** the whole batch with ONE `UID FETCH <set> (UID FLAGS [X-GM-LABELS] BODY.PEEK[HEADER.FIELDS
   (MESSAGE-ID FROM)])`. UID sets are sorted and written as ranges (`5,9:12`). The same tests as for a single
   message apply (`_judge`): gone, a different Message-ID, now protected, the folder renumbered. Messages that fail
   are skipped with the usual `skip_reasons` text; the others form the batch. A changed `UIDVALIDITY` found before
   the first batch (`_bind`) still refuses the whole apply before anything is sent and before any file is written.
3. **Write ahead**: one `pending` entry per message, then ONE `log.save()`, before any change command.
4. **Change**, with one command per batch: Gmail trash `UID COPY <set> "<[Gmail]/Trash>"` (no `\Deleted`, no
   `EXPUNGE`, as before); other servers with `MOVE`: `UID MOVE <set> <trash>`; Gmail labels
   `UID STORE <set> +X-GM-LABELS (<label>)`, one command per label in the batch; other servers' label folders
   `UID MOVE <set> <folder>`, one per folder. A server with neither `MOVE` nor `UIDPLUS` still refuses. A server
   with `UIDPLUS` but no `MOVE` is **still handled one message at a time** (COPY, then `+FLAGS \Deleted`, then
   `UID EXPUNGE <that one uid>`): batching it would need the same "only our own numbers, only after the copy
   was answered OK" guarantee for a whole set, and that rare path was not worth the risk.
5. **Prove** the change before counting it. A tagged `OK` is not proof: on one real Gmail inbox a batch of 50 was
   answered with a plain OK (no `[COPYUID]`) while nothing moved, and the run counted all 50 as moved (why the server
   did that is not known). So after each change command ONE more command checks the result, in the source folder,
   which is still selected writable (no reselect, no `EXAMINE`): for a move (Gmail trash by `COPY`, `UID MOVE`, a
   label made by moving) `UID SEARCH UID <set>` with the numbers of that command, where any number still listed was
   NOT moved; for a Gmail label `UID FETCH <set> (UID X-GM-LABELS)`, where the label must be on each message
   (`_unproven`). Only the proven messages are marked `done` and counted; their entries stay `pending` until then,
   so an interrupt (or a dropped connection) during the check leaves them `pending`.
6. **Retry once, then fail.** Messages the check did not prove keep their `pending` entries and go through the
   message-by-message path (`_one_by_one`, which re-checks the message and makes a new entry), and that path proves
   what it did with one more check of the same kind (one per 50 messages and folder, `_prove_singles`). A message that
   is still in the source then is `failed` with "the server answered OK but the message is still in the folder" (a
   label: "...the label is not on the message"), and its entry is taken out of the log: no `done` entry ever
   exists for a message the check did not confirm. If the retry finds the message gone (the server moved it after
   all, or a late view), its entry stays `pending` and the destination is searched for it as described below. A
   check that is itself refused proves nothing: the messages take the same retry path, and a second refusal leaves
   them `failed` ("could not confirm...") with their entries `pending` (they may have moved; Undo handles `pending`
   entries by looking in both folders). The same proof ends the message-by-message paths used for servers with
   `UIDPLUS` but no `MOVE`, and for batches that were refused and redone. It is one command per batch (Gmail
   labels: per label and batch), plus the retry only when something is wrong. For 120 actions on Gmail that is 14
   commands instead of 11, for 2,000 actions 134 instead of 94 (Gmail trash or `MOVE`; measured against `FakeIMAP`).

If the batch re-check or the change command is refused (`NO`, `BAD`, an IMAP error), that part of the batch is redone
with the original one-message-at-a-time code, so one bad message cannot fail 49 good ones. Before that, the batch's
entries are taken out of the log again (a refused command changed nothing), except for a message the redo then finds
gone: that one gets its `pending` entry back, because a server that moved it and still said `NO` must not leave a
change without a record. Once the redo has finished, each such message is looked up in its destination (Trash, or the
label folder), read-only, with one search each (Gmail: `UID SEARCH X-GM-RAW "rfc822msgid:<id>"`; elsewhere
`UID SEARCH HEADER Message-ID "<id>"`). If it is there exactly once and the Message-ID read back from that number
matches, the server did carry out the batch and only the answer was wrong: the entry becomes `done` with that verified
`to_uid`/`to_uidvalidity`, the message counts as moved, and `ApplyResult.notes` says how many. Zero or several hits, an
unreadable destination or a message without a Message-ID keep the old result (skipped, entry `pending`). The search is
only made for messages our own batch command was sent for and that are `gone`; never for protected, changed or
already-in-Trash ones, and never for a message found gone at the batch re-check (nothing of ours was sent for it, and the
user may have trashed it themselves). A dead connection (`ConnectionLost`) is not retried: the log is saved with what is done and
the batch's entries still `pending`, and the error is raised. `KeyboardInterrupt` saves the log and is re-raised.

**Where did the copies land?** The answer to `COPY`/`MOVE` carries `[COPYUID uidvalidity source-set destination-set]`
(RFC 4315; tagged for `COPY`, usually untagged for `MOVE`). Both sets are expanded and the n-th source number is
paired with the n-th destination number (`304,319:320` and `3956:3958` give 304 to 3956, 319 to 3957, 320 to 3958).
That is what the RFC says, but a wrong pairing would make Undo restore the wrong message, so it is **checked
before it is trusted**: the destination folder is opened read-only (`EXAMINE`), one `UID FETCH <destination set>
(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])` reads the Message-IDs there, and only a destination number whose Message-ID
equals the one recorded for its source is written to the entry as `to_uid` / `to_uidvalidity`. A garbled or missing
code, a different `UIDVALIDITY`, a mismatch, an unreadable Trash, a message without a Message-ID, or two messages in
one batch with the same Message-ID leave the entry without `to_uid` (state `done` all the same: the move worked) and add a
note to `ApplyResult.notes`; Undo then uses its Message-ID search, which acts only on exactly one hit. When the answer carried no usable
code the source check has already shown that the messages LEFT the source folder, so they stay `done`; at the next
flush each is also looked up once in its destination by Message-ID (`_look_up`, read-only, at most `_LOOKUP_MAX`
(100) lookups per run, so a server that never sends the code cannot make every batch cost fifty commands). Found
exactly once means Undo's Message-ID search will work, and nothing else changes; found zero or several times (or the
lookup refused) is counted and reported ("they may be there in a different state"), the entry still `done` and still
without a number. These checks
are collected and done together every `_VERIFY_EVERY` (500) messages and at the end, not after each batch: every
check means opening Trash and selecting the source folder again, which would add four commands to every batch. The
price is that a run that dies between two such checks leaves up to 500 `done` entries without `to_uid`.

**Undo** goes through the entries newest first and groups them into batches of up to 50:

- Trash entries that have a `to_uid`, `to_uidvalidity` and Message-ID, in the same (folder, `to_folder`,
  `to_uidvalidity`): one `FETCH` of the Message-IDs at those numbers in the Trash folder, then, for those that
  match, one `UID COPY <set> <original folder>` plus one `UID STORE <set> -X-GM-LABELS (\Trash)` (system label as a
  bare atom) on Gmail, or one `UID MOVE <set> <original folder>` where the server has `MOVE`. If the batch `COPY`
  was answered but the `STORE` was refused, only the `STORE` is retried per message (a second `COPY` would make a
  second copy).
- Gmail label entries: one check, then one `UID STORE <set> -X-GM-LABELS (<label>)` per label and batch. Labels that
  were applied by moving (other servers) are moved back like Trash entries.
- Everything else goes the old way, one message at a time: an entry with no recorded number or Message-ID, one
  still `pending` (an interrupted run: both the destination and the source are searched to see where the message is),
  one whose check failed (renumbered folder, a different message at that number, gone) and a server without `MOVE`.
  Those report "ambiguous" or skip exactly as before.
- The log is marked undone only if nothing failed.
- **A `done` entry is not trusted blindly.** When a move entry's message is not found in the destination, the source
  folder is looked at (same `UIDVALIDITY`): if the recorded number still holds a message with the recorded
  Message-ID, the message never left and the entry is counted as skipped with the reason "the message was never
  moved" (`MailSession.skip_reasons`, printed by `cleanup undo`), not as restored and not as failed. This applies to
  `done` entries with or without a destination number and to `pending` ones.

## The undo log

A UTF-8 JSON file in `<data dir>/undo/`, written atomically (temp file in the same folder, then `os.replace`) with
mode 0600. The name is `<kind>-<YYYYmmdd-HHMMSS>-<4 random hex digits>.json`.

```
{
  "version": 1,
  "kind": "desktop" | "mail",
  "created": "<ISO-8601 time with offset>",
  "meta": { ... },
  "entries": [ ... ],
  "undone": true            // only present once the log has been used
}
```

`UndoLog.load` rejects a file with the wrong version, kind, entries or meta types, or a missing/invalid time.

**Desktop** (`meta` made by `new_desktop_log`):

- `meta`: `{"folder": "<resolved absolute path of the folder that was sorted>"}`
- entry: `{"from": "<original path>", "to": "<new path>", "size": <bytes>, "mtime_ns": <int>}`; `size` and
  `mtime_ns` describe the file at its new place, and undo only moves it back if they still match.
- The entries are written before any file moves; at the end, files that were skipped or failed are removed so the
  log lists only real moves. If the run is interrupted, only the files that really moved stay in it.

**Mail**:

- `meta`: `{"account": "<first 16 hex digits of sha256(host + "\n" + user), lower-cased>", "uidvalidity": {"<folder>": <int>}}`
- entry: `{"action": "label" | "trash", "uid": <int>, "folder": "<folder>", "message_id": "<Message-ID>",
  "state": "pending" | "done", "uidvalidity": <int>}` plus, depending on the case:
  - `"label": "<prefix>/<name>"` for labels;
  - `"to_folder": "<folder>"` for anything that moves a message (every Trash move, and labels on servers
    without Gmail labels);
  - `"to_uid"` and `"to_uidvalidity"` when the server reported where the copy landed (`COPYUID`) and, for a
    batch, the Message-ID there matched;
  - `"note": "copied, original not removed"` when a fallback move copied a message but could not remove the original.
  - `markread` entries (`mark as read`) have the action `"markread"` and ONLY these keys:
    `{"action": "markread", "uid": <int>, "folder": "<folder>", "uidvalidity": <int>, "state": "pending" | "done"}`
    (no `message_id` and no destination: nothing moves, and the numbers are checked against the folder's
    `UIDVALIDITY` instead). `meta` is as for the other mail logs (`account`, `uidvalidity` per folder).
- An entry is saved as `pending` before the change (for a batch: all of its entries in one save, before the one
  command) and becomes `done` only after the change was proven (the source check above), so a crash leaves a record
  of the changes that may or may not have happened. An entry the server refused is dropped again, and so is one whose
  message the check still found in its folder after the retry. If the connection is lost, the entries stay `pending`.
- `to_uid` and `to_uidvalidity` are only ever written for a number whose Message-ID was compared (batches) or that
  the server named for a single message (one-at-a-time path).
- Undo goes through the entries in reverse. It finds each message by its recorded number when `UIDVALIDITY` and
  Message-ID still agree, otherwise by searching for the Message-ID, and only acts on a single match: none is
  skipped, several are reported as ambiguous and left alone. A `pending` entry is only undone if the message is
  now only in the destination.
- A log whose undo had no failures is marked `"undone": true` and refused afterwards. For desktop logs this also
  needs nothing to have been skipped.

## Tests

Run from the repository root: `python3 -m unittest discover -s tests -t .`. `tests/__init__.py` puts `src/` on the
path, so nothing needs installing. Tests use `unittest` only and never touch a real mailbox, network, Desktop or
home folder: they use `tempfile.TemporaryDirectory()` and `CLEANUP_HOME` pointed at a temporary folder.

| File | Covers |
|---|---|
| `test_safety.py`, `test_undo.py`, `test_rules.py` | `safety`, `undo`, `rules` |
| `test_desktop.py` | `desktop_cleaner`: planning, applying, undo, hostile undo logs, interrupted runs |
| `test_mail_plan.py` | `mail_plan`: parsing, protection, labels, Trash, report |
| `test_mail_imap.py`, `test_mail_safety.py` | `mail_imap` against `FakeIMAP`: protocol use, write-ahead logging, re-checks, `UIDVALIDITY`, undo |
| `test_mail_trash_search.py` | The trash search: the exact command lines through the real `imaplib`, oldest first, early stop, `scan_limit`, protection, apply and undo after it, `folder_size`, and `cleanup trash`/`report`/`label` end to end |
| `test_mail_categories.py` | Other Gmail categories: the fake's category model, per-category ages, the Updates subject filter, protection in every category, the candidate search (union, strictest category, exact lines through the real `imaplib`), the apply-time category check (batched and one by one), report counts, `cleanup trash --category` and its refusals (unknown names, not Gmail) |
| `test_sender_cleanup.py` | Sender-based cleanup: the entry checks (every refusal, public providers, 100 entries, own address, age floor), the rules field, matching (subdomains, look-alikes, exact address wins), the planner (Important and receipt subjects ARE planned; starred, draft, labelled, unreadable, allowlisted, correspondent are not), the candidate search (exact lines on Gmail and elsewhere, union, chunks, fail closed without Sent), the apply-time re-check (starred, From changed, correspondent; Important no reason), batched apply with proof and undo, the lines through the real `imaplib`, and the command line (banner, tables, ages, exclusive with `--category`, rules file) |
| `test_spec_sender.py` | Spec-style tests for sender cleanup written from the feature brief only (plus the README and example file) |
| `test_primary_bulk.py` | Primary, bulk mail only: the planner (each protection, every word of both lists, the sender rules, ages), reading the Sent folder (chunks, the 5000 limit, fail closed), the candidate search, the batched apply with proof and undo, the apply-time re-check, the report labelling, the lines on the wire through the real `imaplib`, and the command line (banner, ages, mixed categories, exit code 1) |
| `test_spec_primary.py` | Spec-style tests for Primary written from the feature brief only |
| `test_rules_categories.py` | `trash_categories` and `category_age_days`: defaults, validation, the example file, and that the README settings table lists every `Rules` field |
| `test_mail_proof.py` | The proof after each change: `FakeIMAP.lie` (a tagged OK with no `[COPYUID]` and nothing moved, all or a subset, the harmless variant that moved everything, a garbled code), retry once then fail, the log never holding `done` for a message still in the source, label and label-by-move, the slow path, interruptions and a refused check, the CLI exit code, undo's "never moved", the exact commands through the real `imaplib` |
| `test_mail_batch.py` | Batched apply and undo: UID sets, the exact commands (counts for 120 and 2,000 actions, and through the real `imaplib`), the safety properties in batches, the `COPYUID` pairing and its verification (including a hostile server), batched undo |
| `test_markread.py` | `markread`: the fake's read/unread model, the exact search lines (Gmail, with and without category and age; other servers), batched apply (1,203 messages = 3 batches, the write-ahead file on disk before the first STORE, the proof, retry once, failures, refused STORE and proof, lost connection, Ctrl-C, a renumbered folder), undo (round trip, renumbered folder, another account, pending and damaged entries), the command line, and the real `imaplib` lines against a scripted server |
| `test_spec_markread.py` | Spec-style tests for `markread` written from the feature brief only (behaviour through the command line, the README and this file) |
| `test_cli.py` | `cli`: commands, dry run, exit codes, output, passwords never echoed |
| `test_gui_logic.py` | `gui_logic` |
| `test_gui_window.py` | The real window, hidden, with stubbed dialogs. Skipped where tkinter or a display is missing. |
| `test_spec_core.py`, `test_spec_mail_plan.py`, `test_spec_categories.py` | A second set of tests for `safety`, `undo`, `rules`, `desktop_cleaner` and `mail_plan` (and, in `test_spec_categories.py`, the category settings, ages and Updates filter), written from the written design only, not from the implementation |
| `fake_imap.py` | `FakeIMAP` (UID sets in FETCH/STORE/COPY/MOVE and one `[COPYUID ...]` for a whole set, which a test can make wrong with `copyuid_filter`; `copy_then_no` makes a batch COPY/MOVE take effect and then answer `NO`; `lie` makes chosen COPY/MOVE commands answer OK without doing it (`lie_on`, `lie_keep`) and `store_noop_on` does the same for label STOREs; it also understands `SEARCH BEFORE <date>`, `SEARCH FROM "<text>" BEFORE <date>` and `X-GM-RAW "from:<text> older_than:<N>d"` (both a substring test on the From header, looser than a real server, on purpose), `UID <set> <key>` and the Gmail query `category:<name> older_than:<N>d` for the four categories plus primary (a message has one category, `add_message(category=...)`, `promotion=True` means promotions, `also_in=` adds a second), and has `add_many` for thousands of cheap messages, models `\Seen` (a new message is unread; `UNSEEN`, `UNSEEN BEFORE <date>`, `UID <set> UNSEEN` and Gmail `is:unread`, alone or with a category and `older_than`; `STORE +FLAGS.SILENT`/`-FLAGS.SILENT (\Seen)` on UID sets with no untagged FETCH reply; `flag_noop_on` / `flag_noop_keep` make a `STORE +FLAGS` answer OK and set nothing), and `add_message(to=..., cc=...)` for filling a Sent folder): an in-memory stand-in for `imaplib.IMAP4` that behaves like a server where it matters for safety (for example `EXPUNGE` and `CLOSE` really remove `\Deleted` messages, and a non-PEEK fetch sets `\Seen`). It keeps a log of every command. |
| `scripted_imap.py` | A scripted server for the few tests that need the real `imaplib` client reading bytes the test chose |

`FakeIMAP` and the scripted server are models of RFC behaviour, not recordings of real servers.

## Known limits

- A batch `COPY` answered with a plain OK (no `[COPYUID]`) that moved nothing was seen ONCE on a real Gmail inbox (50
  messages of a 260-message run, very old numbers; the same messages moved normally when run again). The cause is not
  established. The tool used to count such a batch as moved; it now proves every batch (see "Applying and undoing in
  batches"). That the proof works on a real server is unverified: it was written against `FakeIMAP`, whose
  `UID SEARCH UID <set>` and Gmail model (a COPY into Trash takes the message out of the source folder at once) are
  assumptions. A server that kept listing a moved message for a while would make the check fail that message after
  its retry although it is in Trash; the cost is a wrong "failed" and no undo entry for a message that is in Trash
  (rerun, or find it there), never a lost message.
- The fallback for servers with `UIDPLUS` but no `MOVE` (COPY, then `\Deleted` and `UID EXPUNGE`, one message at a
  time) deletes the original after an OK `COPY` without checking that a copy exists, and the new source check cannot
  see a copy that never happened (the original is gone either way). Only a server that answers `COPY` with an OK and
  does nothing could lose a message there; it is not known that any does, and the path has never run on a real server.
- The GUI's undo does not show the "never moved" reasons (only the command line prints them).
- Gmail answered `NO` (suspected, the reply was never seen) for a few batch `COPY`s that it had carried out, in 3 of 46
  real runs of 1,000: the messages were in Trash but the first version reported them as skipped and left their entries
  `pending`. Fixed by the lookup described under "Applying and undoing in batches". The first message of such a batch
  can still end `done` without a `to_uid` (the redo copies it again and Gmail answers without `[COPYUID]`); Undo then
  finds it by Message-ID.
- A From header with an RFC 2047 encoded word inside a quoted display name (`"=?utf-8?B?...?=" <a@b.example>`) is
  common in real mail. The standard parser reports a defect for it, which used to make the sender unreadable (so the
  message was protected and never trashed). `mail_plan._parse_address` now reads the address from the addr-spec of the
  raw header (`_scan_from`, which never decodes or looks at the display name) and accepts it only if the standard
  parser found the same single address; lists, two `@`, unbalanced quotes or angle brackets stay unreadable.

- Beyond the automated tests, the real checks were all on one personal Gmail account (labels, trash and undo,
  Important protection, and 5-message batches in an inbox of about 82,000 messages). No other provider; see
  "Status and limits" in the README.
- Undo of a Gmail trash run (`MailSession._undo_gmail_trash`, the one-message path) worked on that one message and on a
  5-message batch; it has not been tried at larger scale.
- The batched apply and undo (sets in `FETCH`/`COPY`/`MOVE`/`STORE`, one `COPYUID` for a set) are tested only
  against `FakeIMAP` and a scripted server. They have not been run on any real server yet, so how much faster they are
  there, and whether Gmail answers a big set the way the fake does, is unmeasured.
- Only the Promotions search was checked on a real inbox. The searches for social, updates and forums use the same
  syntax but have never been sent to a real Gmail, and the apply-time check `UID SEARCH UID <set> X-GM-RAW
  "category:<c>"` (a UID set combined with X-GM-RAW) is unverified there too; against a server that refuses it, those
  messages are skipped rather than moved. Whether a message can carry two category labels on real Gmail is not known;
  the code handles it either way.
- The trash searches (`category:promotions older_than:<N>d` and `BEFORE`) were checked read-only on one real Gmail
  inbox, counts only; applying real Promotions has not been run. The fake's `older_than` rounding and the
  server's real one may differ.
- Sender cleanup (`trash --sender`) is tested against `FakeIMAP` and a scripted server only. Neither the Gmail
  `X-GM-RAW "from:<entry> older_than:<N>d"` search (does `from:amazon.com` match subdomains? how does it treat
  `+` tags and punctuation in an address?) nor IMAP `FROM ... BEFORE` has been sent to a real server; the local
  From check makes a loose answer harmless, but a stricter one than expected could hide mail from the preview (never
  move extra mail). It is the one mode that moves Gmail-Important mail, by design.
- `markread` (`UID SEARCH X-GM-RAW "category:<c> is:unread older_than:<N>d"`, `UID STORE <500 numbers>
  +FLAGS.SILENT (\Seen)`, the proof `UID SEARCH UID <set> UNSEEN` and the undo's `-FLAGS.SILENT`) is tested against
  `FakeIMAP` and a scripted server only. Whether Gmail accepts a set of 500 in one STORE, answers the `is:unread`
  search with every Primary message (including how it rounds `older_than`), and sets the flag at once enough for the
  proof is unverified. The proof cannot tell a message that was marked from one that was deleted meanwhile.
- The IMAP host guesses in `safety.py` are from memory.
- Only implicit-TLS IMAP with a password (an app password); no OAuth, no STARTTLS.
- The window always uses the default rules, scans only `INBOX`, and has no allowlist.
- Desktop sorting looks only at the top level and chooses categories by extension only.
- Servers that have neither `MOVE` nor `UIDPLUS` can't have a single message removed safely, so those messages are
  skipped.
