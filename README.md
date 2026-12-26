# CleanUp

CleanUp tidies two things: an email inbox (over IMAP) and the files on your computer's desktop. For mail it can
write a read-only report of who fills your inbox, add labels to newsletters and receipts, mark old unread mail as
read, and move old promotions and newsletters to Trash. For the desktop it sorts loose files into folders by type. It has a command line and a
simple window, runs on Python 3.9 or newer, and needs nothing but the Python standard library.

> **Version 0.1: early and not yet proven.** It has been tested by automated tests that use fake mail servers and
> temporary folders, and by small real checks on one personal Gmail account (one test message, then small batches
> in a large inbox). The automated tests also pass on Windows and Linux, but nobody has used it for real there,
> and it has not been run against any other provider. Read "Status and limits" below before pointing it at mail you care
> about.

## Safety summary

- **Dry run by default.** `report`, `label`, `trash`, `markread` and `desktop` only show their plan until you add `--apply`.
  (`undo` has no preview: it runs straight away, because all it does is put things back.)
- **Mail goes to Trash only.** "Delete" means "move to Trash", where your provider keeps it for its own retention
  period. CleanUp never empties Trash and never permanently deletes a message.
- **Files are never deleted.** Desktop files are moved into a `Sorted` folder, never deleted and never
  overwritten. Names that clash get ` (1)`, ` (2)`... added.
- **Undo.** Before anything changes, CleanUp writes an undo file, and it prints where it is before the first
  change. `cleanup undo FILE` reverses the run.
- **Protected mail is left alone.** Starred messages, drafts, Gmail "Important" messages, messages with a label
  you list as protected, and (command line) senders on your allowlist are never trashed. On Gmail, messages
  carrying any label you created yourself are never trashed either. Receipts are never trashed. The one
  deliberate exception is **sender-based cleanup**, where YOU name the senders and Gmail's "Important" mark and
  the receipt rule do not protect (see "Sender-based cleanup" below).
- **Mail is checked again right before each change** (in batches of 50). If a message was starred, moved or renumbered after your
  preview, it is left alone. If the server renumbered a whole folder, nothing is changed and you are asked to
  preview again.
- **Risky folders are refused.** The desktop sorter will not run on your home folder, a drive root, system
  folders, `~/Library`, dot-folders such as `~/.ssh`, `.git` folders or mount points.
- **Recently changed files are left alone** (the last 10 minutes by default).
- **Message bodies are never read** and nothing is marked as read by looking at it. The one command that sets the
  read flag is `markread`, which does that on purpose, only when you add `--apply`, and changes nothing else (it
  moves and deletes nothing); see "Marking mail as read".
- **Limits per run.** At most 200 messages are changed per run by default, and only mail older than 90 days is
  eligible for Trash (Gmail's Updates and Primary categories wait a full year by default; Primary only ever
  loses bulk mail from senders you have never written to; sender-based cleanup waits two years by default and
  never less than 180 days).
- **Your password stays with you.** It is never logged, and it is stored only if you put it in a credentials file
  yourself. See [SECURITY.md](SECURITY.md).

## Install

You need Python 3.9 or newer.

From GitHub:

```
pip install git+https://github.com/BleuBirddy/CleanUp
```

Or run it straight from a clone, with no install:

```
git clone https://github.com/BleuBirddy/CleanUp
cd CleanUp
PYTHONPATH=src python3 -m cleanup --help
```

(On Windows PowerShell: `$env:PYTHONPATH = "src"; python -m cleanup --help`.) After `pip install` you get two
commands, `cleanup` and `cleanup-gui`, and `python -m cleanup` also works. The rest of this page writes `cleanup`.

## Quick start: email

1. **Create an app password** with your email provider (see "Creating an app password" below). Use it instead of
   your main password.
2. **Give CleanUp your details.** The simplest way is to let it ask. It guesses the server for a few well-known
   providers and otherwise asks for it; it asks for the password without showing what you type.

   ```
   cleanup report --user you@example.com
   ```

   To avoid prompts, use environment variables or a credentials file (below).
3. **Look first.** `report` is read-only. It lists your top senders, your largest messages, senders whose mail
   you have never opened, and how many messages CleanUp would label or trash. The lists and the label and trash
   numbers come from the newest `scan_limit` messages; the report also says how big the folder is and how many
   old messages the server finds for `trash`. It saves a copy in the `reports` folder of CleanUp's data folder
   (`~/.cleanup/reports/`).
4. **Preview, then apply.**

   ```
   cleanup label --user you@example.com            # shows planned labels, changes nothing
   cleanup label --user you@example.com --apply

   cleanup trash --user you@example.com            # shows what would go to Trash, changes nothing
   cleanup trash --user you@example.com --apply
   ```

   `trash` accepts `--older-than DAYS` and `--max N` to override the rules for one run, and, on Gmail,
   `--category NAME` to clean other inbox tabs than Promotions (see "Other Gmail categories" below) or
   `--sender ADDRESS_OR_DOMAIN` to clean old mail from senders you name (see "Sender-based cleanup" below). `label`
   accepts `--max N`. It looks at the whole
   folder (see below), oldest mail first. If more messages were eligible than the cap, or more candidates were
   not looked at yet, the output says so; run it again after applying to reach the next ones.
5. **Undo if you want.** Each `--apply` prints the path of an undo file and the command to reverse it:

   ```
   cleanup undo ~/.cleanup/undo/mail-20250101-120000-a1b2.json --user you@example.com
   ```

   (The file name is only an example of the pattern `mail-YYYYmmdd-HHMMSS-xxxx.json`, where `xxxx` is random.)
   A mail undo file only works with the account it was made for.

### What the mail commands do

| Command | What it does |
|---|---|
| `report` | Read-only. Prints and saves a report; changes nothing. It reads the newest `scan_limit` messages for its lists, and also shows the size of the folder and how many old messages the server finds for `trash`. |
| `label` | Looks at the newest `scan_limit` messages and adds a label to those that match your label rules, or the built-ins: messages with a `List-Unsubscribe` header get `Newsletters`, and subjects mentioning "receipt", "invoice", "your order" or "order confirmation" get `Receipts`. Labels are named `<prefix>/<name>`, with the prefix `Bot` by default (for example `Bot/Receipts`). |
| `trash` | Searches the **whole folder** on the server for messages older than `older_than_days` (default 90): on Gmail the Promotions category (or the categories you choose, see "Other Gmail categories"), on other servers any message older than that. It reads the headers of those messages **oldest first** and moves at most `max_per_run` of them to Trash, if they are not protected, are not receipts, and are promotions (Gmail's Promotions category) or newsletters (they carry a `List-Unsubscribe` header; on servers other than Gmail only newsletters are kept). It stops reading as soon as it has `max_per_run` messages to move, or has read `scan_limit` candidates. With `--sender` it is a different, explicit mode: see "Sender-based cleanup". |
| `markread` | Marks **unread** mail as read, optionally only one Gmail category and only mail older than N days. It changes the read flag and nothing else: no message is moved, labelled or deleted. See "Marking mail as read". |
| `undo` | Reverses a mail or desktop run from its undo file. |

How old a message is: CleanUp uses the **later** of the message's `Date` header and the time it arrived on the
server, so a sender cannot make fresh mail look old. If neither is known, the message is not eligible.

How much of the folder is examined: `label` and `report` look at the newest `scan_limit` messages (2000 by
default). `trash` does not: it asks the server for every old message in the folder, so a big mailbox is not
limited to its newest messages, and reads the oldest candidates first. `scan_limit` is the most candidates `trash`
reads in one run. Each run prints how many candidates the server counted and how many it looked at.

On servers that are not Gmail there are no labels in the Gmail sense, so `label` **moves** matching messages into a
folder named `<prefix>/<name>` (creating and subscribing to it if needed), and undo moves them back. Protected
messages are not moved. Servers need to support `MOVE` or `UIDPLUS` for this; a server with neither cannot remove
a single message safely, and those messages are skipped with a reason.

### Other Gmail categories

By default `trash` only cleans Gmail's **Promotions** tab. On Gmail you can also clean three other tabs, and (bulk mail only) Primary, with
`--category` (repeat it, or separate names with commas), or with `trash_categories` in a rules file. Without the
option nothing changes: Promotions only.

| Category | What Gmail puts there | Minimum age by default |
|---|---|---|
| `promotions` | offers, deals, marketing | `older_than_days` (90) |
| `social` | notifications from social networks and similar sites | `older_than_days` (90) |
| `updates` | confirmations, receipts, bills, statements, bank and shipping notices, security alerts | **365 days**: the larger of `older_than_days` and a year |
| `forums` | mailing lists and online groups | `older_than_days` (90) |
| `primary` | your main inbox tab, but **bulk mail only** (see "Primary: bulk mail only" below) | **365 days**, like Updates |

```
cleanup trash --category social                          # preview: Social older than 90 days
cleanup trash --category social,updates --older-than 180 # preview: Social AND Updates, both older than 180 days
cleanup trash --category social --apply
```

- **Primary is opt-in and bulk mail only.** `primary` (your main inbox tab, where personal mail, bank alerts and
  order records live) is only searched when you name it, and naming it never means "all of Primary": only mail that
  passes the extra tests in "Primary: bulk mail only" below can move. Without `primary` in `--category` or
  `trash_categories`, nothing about Primary is searched, read or counted.
- **Updates wait a year by default** because receipts, bills and confirmations live there, and people need them
  months later (returns, taxes, warranties). A rules-file entry `category_age_days` or `--older-than` can shorten that.
- **`--older-than DAYS` applies to every category you selected, Updates included.** If you say 30 days, Updates
  older than 30 days are eligible too (the subject list below still applies).
- **Updates with a "paper trail" subject are always kept.** Even when old enough, an Updates message is never moved
  if its subject contains, in any capitalisation, any of these words: receipt, invoice, order, statement, bill,
  payment, paid, confirmation, confirm, booking, reservation, ticket, itinerary, shipped, shipping, delivery,
  delivered, tracking, security, password, verification, verify, sign-in, sign in, login, code, tax, 1099, w-2,
  policy, renewal, subscription, appointment, refund, return, account. The list is deliberately broad: it matches
  inside longer words too ("order" also catches "reorder", "code" catches "decode"), so some harmless messages are
  kept as well. It applies to Updates only; the shorter receipt rule (subjects with "receipt", "invoice", "your
  order" or "order confirmation" are never trashed) applies to every category.
- **Everything else protects as before** in every category: starred, drafts, Important, labels you created, labels in
  `protected_labels`, allowlisted senders, and anything whose flags or sender could not be read.
- **How it searches.** One search per category, each with that category's own age, for example
  `X-GM-RAW "category:social older_than:90d"`; a message found in two categories is counted once and planned under
  the stricter one. The plan lines show the category as the reason (`[social]`, `[updates]`; Promotions keep
  `[promotion]`), and the output says which categories and ages were searched. Just before moving, each message is
  checked again; one that has left its Social, Updates or Forums category since the preview, or has become protected,
  is skipped.
- **Not Gmail?** Categories are a Gmail feature. On any other server, asking for a category other than promotions is
  an error (one line, exit code 1) and nothing is changed.
- `cleanup report` on Gmail also prints, per category, how many messages on the server are older than that
  category's minimum age ("Older mail by Gmail category (counts only)"). These are the server's counts before any
  protection check; nothing is moved.
- The window cleans Promotions only: categories are a command-line option.

### Primary: bulk mail only

Primary is where personal mail, bank alerts and order records live, so `primary` is treated differently from the
other categories. It is allowed as a `--category` (and in `trash_categories` and `category_age_days`), but it is
**never the default** and it **never means all of Primary**. Choosing it means: move only *bulk mail*, from senders
you have never written to, and keep everything that looks like it could matter.

```
cleanup trash --category primary             # preview only: shows what would move, changes nothing
cleanup trash --category primary --apply     # really move it (to Trash, with an undo file, like every other run)
cleanup trash --category promotions,primary  # both at once
```

When you choose it the command prints one line, for example: `Primary: bulk mail only (an unsubscribe header is
required), older than 365 days; mail from people you have written to is never touched.`

A Primary message is moved only if **all** of this is true (on top of every protection that applies to every
category: not starred, not Important, no label you created, not a draft, no label in `protected_labels`, not from an
allowlisted sender, sender readable, not a receipt, and old enough):

1. **It is bulk mail:** it has a `List-Unsubscribe` header. Personal mail and most one-to-one notices have none.
2. **Its subject has none of the "paper trail" words** that protect Updates mail (receipt, invoice, order,
   statement, bill, payment, account, ... the list above) **and none of these extra words**: transaction, alert,
   balance, deposit, charge, fraud, overdue, due, loan, mortgage, insurance, claim, benefits, enrollment,
   application, admission, scholarship, interview, school, tuition, grade, transcript, lease, rent, utility,
   medical, health, doctor, prescription, pharmacy, vaccine, vaccination, legal, court, ticket, warranty, travel,
   flight, hotel, reservation, visa, passport. Matching is by text inside the subject in any capitalisation, so the
   list is deliberately broad ("rent" also catches "current", "grade" catches "upgrade"): some harmless messages are
   kept too.
3. **You have never written to the sender.** Before searching, CleanUp reads the To and Cc headers of your newest
   5,000 messages in the Sent folder (found by its `\Sent` marking, or Gmail's `[Gmail]/Sent Mail`; opened
   read-only, headers only, 200 messages per request, nothing is marked as read). A sender is protected if their
   exact address is in that list, **and** if their domain (or a parent domain) is: if you wrote to
   `sam@acme.example`, mail from `news@acme.example` and `news@mail.acme.example` is kept. The exception is the big
   public mail providers (gmail.com, yahoo.com, outlook.com, hotmail.com, icloud.com, aol.com, proton.me,
   protonmail.com): there only the exact address you wrote to counts, because writing to one Gmail user says nothing
   about other Gmail senders.
4. **It is old enough: 365 days by default**, the larger of `older_than_days` and a year. An explicit age wins in
   both directions: `category_age_days` in the rules file, or `--older-than N` on the command line (which applies to
   every selected category), for example `cleanup trash --category primary --older-than 90`.

If the Sent folder cannot be read, Primary cleanup **fails closed**: nothing is searched or moved (also not the
other categories of that run), the command prints why and exits with code 1. The same Sent-folder and unsubscribe
checks are repeated just before each batch is moved: a message that lost its unsubscribe header, or whose sender
you have written to since the preview, is skipped. The plan lines show `[primary-bulk]`. `cleanup report` lists
`primary (bulk mail only is moved)` among the server's per-category counts when you have selected it (the count is
of all Primary mail older than the minimum age, before any of the checks above). Primary needs a Gmail server; on any
other server asking for it is an error, like the other categories.

Limits: the Sent-folder test only knows the newest 5,000 sent messages, so someone you wrote to long ago may not be
recognised; a bulk sender you have never written to but whose mail you want to keep needs an `allow_senders` entry
or a label (`protected_labels`). Primary cleanup has been tested against fake servers only, see "Status and limits".

### Sender-based cleanup

For the long tail of automated mail (order and shipping notices, bank alerts, game and shop receipts) from a few
senders you know, `trash --sender` moves **old mail from the senders you name**, and **only those**:

```
cleanup trash --sender no.reply.alerts@chase.com,shipment-tracking@amazon.com    # preview: shows what would move
cleanup trash --sender amazon.com --sender steampowered.com                      # a domain: itself and its subdomains
cleanup trash --sender no.reply.alerts@chase.com,shipment-tracking@amazon.com --apply
```

This is a **separate, explicit mode**. It exists because Gmail marks most of this mail Important and every other
cleanup leaves Important mail alone. So, in sender mode **only**, mail from a sender you named **is moved even if
Gmail marked it Important**, and a receipt-like subject (order, invoice, statement...) does not keep it either. You
are choosing that by naming the sender, which is why the run is preview-first and loud: **every sender run starts
by printing this banner**, before the plan:

```
Sender cleanup: from <your entries> older than 730 days. Mail that Gmail marked Important IS included. Starred mail, labelled mail, drafts and mail from people you have written to are never touched.
```

**What is moved:** mail whose `From` address is one of the addresses you named, or is at a domain you named (the
domain itself or any subdomain: `amazon.com` covers `shipment-tracking@amazon.com` and `a@mail.amazon.com`, but not
`notamazon.com`), and which is **older than 2 years** (730 days). CleanUp checks the `From` address itself for every
message it reads; it does not trust the server's search alone. The age is the later of the `Date` header and the
arrival time, as always.

**What is never moved, even from a named sender** (all of these protect, just as in every other cleanup):

- starred mail, drafts, and anything flagged `\Deleted` (and the `important` keywords of other mail programs and
  Thunderbird tags);
- mail carrying a Gmail label you created, or a label listed in `protected_labels` (labels CleanUp made under
  `<label_prefix>/` do not protect, and neither do Gmail's own system labels);
- senders on your `allow_senders` list;
- mail whose sender could not be read reliably;
- **mail from people you have written to**: CleanUp reads the To and Cc headers of the newest 5,000 messages of your
  Sent folder (read-only) and leaves alone every address you wrote to and every address at a domain you wrote to
  (for public providers such as gmail.com only the exact address counts). If the Sent folder cannot be read, the
  command prints why, exits with code 1 and searches and moves nothing.

**What is NOT protected in sender mode:** the Gmail **Important** label, the receipt rule (subjects with receipt,
invoice, your order, order confirmation) and the subject word lists of Updates and Primary. Nothing else is relaxed.

**Rules for the entries.** An entry with `@` is one exact address (case-insensitive); an entry without `@` is a
domain and matches that domain and its subdomains. Give the option several times or separate entries with commas
(spaces would need quotes, and are refused inside an entry). Entries are lower-cased and duplicates dropped. CleanUp
refuses: an empty entry, spaces, quotes or angle brackets (or any character other than letters, digits and
`. _ + = -`), a domain without a dot, the big public providers as a domain (gmail.com, googlemail.com, yahoo.com,
outlook.com, hotmail.com, live.com, icloud.com, me.com, aol.com, proton.me, protonmail.com; exact addresses at them,
such as `promo@gmail.com`, are fine), the address you are signed in with (and its domain), and more than 100 entries
in one run. A sender run cannot be combined with `--category` (it ignores categories entirely).

**Age.** The default is `SENDER_DEFAULT_AGE_DAYS` = **730 days**. `--older-than DAYS` changes it, but never below
**180 days** (an error otherwise). The `older_than_days` setting of a rules file can lengthen the default but
never shorten it; only `--older-than` does that.

**The preview-first workflow.**

1. Run the command **without** `--apply`. After the plan it prints a table per sender: the address, how many
   messages would move and how many of those Gmail marked Important, with a total. Look at it. Run
   `cleanup report` first if you need to know who your senders are.
2. Run the same command again with `--apply`. There is no confirmation prompt (so it also works in scripts), which is
   why the preview is the step that matters. The apply summary prints the table again (what was really moved) and the
   undo command.
3. Every message is checked again just before it moves: starred, labelled, a draft, or from a person you have
   written to in the meantime, or a changed `From` header, and it is skipped. Becoming Important is not a reason
   to skip. Moves are batched, proven and logged in an undo file like every other run: `cleanup undo FILE` puts
   them back.

How it searches: on Gmail one `UID SEARCH X-GM-RAW "from:<entry> older_than:<N>d"` per entry; on other servers one
`UID SEARCH FROM "<entry>" BEFORE <date>` per entry; the results are joined, read oldest first in chunks of 200 and
planned as they come, stopping at `max_per_run` messages to move (200 by default; `--max N`) or `scan_limit`
candidates read. In a rules file, `trash_senders` lists the entries (used when there is no `--sender` option;
`--sender` replaces it); a rules file with `trash_senders` makes a plain `cleanup trash --rules FILE` a sender run.
The plan lines show `[sender]`.

Limits: this mode has been tested against fake servers only; how a real Gmail answers `from:` searches (including
for domains and subdomains) is unverified. The Sent-folder test only knows the newest 5,000 sent messages. Start
with a preview and a small `--max`, and keep the undo file. The window does not have this mode.

### Marking mail as read

`cleanup markread` is for the number next to a folder or a Gmail tab ("Primary 8,714"): it marks **unread** mail as
**read**, so the count goes away, without deleting, moving or labelling anything.

```
cleanup markread --category primary --older-than 30            # preview: counts only, changes nothing
cleanup markread --category primary --older-than 30 --apply    # mark them as read
cleanup undo ~/.cleanup/undo/mail-20250101-120000-a1b2.json --user you@example.com   # put them back to unread
```

The first command is the one for "mark everything in Primary that is older than 30 days as read and keep the newest
30 days unread". With `--older-than 30`, a message from the last 30 days stays unread.

Options (besides the mail options below):

| Option | Meaning |
|---|---|
| `--category NAME` | **Gmail only.** Only that inbox tab: `promotions`, `social`, `updates`, `forums` or `primary`. All five are allowed here, **Primary included**, because nothing is deleted or moved. One name per run. Without it, the whole folder (`--folder`, default `INBOX`) is used. On a server that is not Gmail, `--category` is an error (one line, exit code 1). |
| `--older-than DAYS` | Only mail older than this many days, 0 to 3650. **0 (the default) means no age limit**, which marks every unread message. |
| `--max N` | At most N messages per run, 1 to 50000, default 20000, **oldest first**. If more matched, the output says how many are left for a next run, and you run the same command again. |
| `--apply` | Really do it. Without it you only get a preview. |

**What it does.** It asks the server for the unread messages that match, and prints the folder, the category and age
it used, how many unread messages match, how many would be marked in this run, and the usual dry-run line. With
`--apply` it first writes an undo file, then marks the messages in batches of 500 with one command per batch
(`UID STORE ... +FLAGS.SILENT (\Seen)`). After each batch it **checks** with a second search that none of those
messages is still unread. A message that is still unread is tried once more, then reported as failed (exit code 1)
and left out of the undo file. The summary reads `Marked as read: N, failed: M.` and the last line is the command to
undo it.

**What it does not do.** It never reads a message's body or headers (only the search is used), moves nothing to Trash,
changes no label, and sets no flag but "read". It also skips the protections of the other commands (starred, Important,
labelled, receipts, allowlisted senders...) because it deletes nothing: a starred or Important unread message is marked
as read like any other. If the number you want to get rid of is made of mail you have not read yet and still want to
see as unread, keep it out with `--older-than` or a `--category`.

**Safety.** The folder's `UIDVALIDITY` is checked again just before the first change: if the server renumbered the
folder since the preview, nothing is changed and you are asked to preview again.

**Undo, and its caveat.** `cleanup undo FILE --user ADDRESS` marks exactly the messages the undo file lists as
**unread** again, 500 at a time, and refuses the file for a folder the server has renumbered since (those messages are
skipped, with the reason shown). The file only works with the account it was made for. **It cannot tell which of those
messages you opened in the meantime: undo marks them all unread again, even ones you have read since.** A message that
was already read before the run is not in the file and is left alone.

The window does not have this command. It has been tested against fake servers only, see "Status and limits".

### Mail options

All mail commands (`report`, `label`, `trash`, `markread`) accept:

```
--user ADDRESS   --host HOST   --port N   --credentials FILE   --rules FILE   --folder NAME
```

`--folder` chooses which folder to scan (default `INBOX`). `trash` also accepts `--older-than DAYS`, `--max N`
(overriding the rules for one run), `--category NAME` (Gmail only, see above) and `--sender ADDRESS_OR_DOMAIN`
(sender-based cleanup, see above; not together with `--category`); `label` accepts `--max N`; `markread` accepts
`--category NAME`, `--older-than DAYS` (0 to 3650, default 0 = no age limit) and `--max N` (1 to 50000, default 20000),
see "Marking mail as read".

`undo` accepts only the sign-in options, and only needs them for a mail undo file:

```
cleanup undo FILE   [--user ADDRESS]   [--host HOST]   [--port N]   [--credentials FILE]
```

Only implicit-TLS IMAP is supported (normally port 993, the default). There is no STARTTLS and no plain port 143,
and the server's certificate is always verified. A leading `~` in `--credentials`, `--rules`, `--path` and the undo
file is expanded by CleanUp itself, so it also works on Windows.

### Environment variables and credentials file

| Name | Meaning | Default |
|---|---|---|
| `CLEANUP_IMAP_HOST` | IMAP server name | guessed from the address for some providers, else asked |
| `CLEANUP_IMAP_PORT` | IMAP port (TLS) | `993` |
| `CLEANUP_IMAP_USER` | sign-in name, usually your address | asked |
| `CLEANUP_IMAP_PASSWORD` | the app password | asked (hidden) |
| `CLEANUP_HOME` | moves CleanUp's whole data folder: undo logs, reports, the default credentials file, the window's error log | `~/.cleanup` |
| `XDG_DESKTOP_DIR` | which folder `cleanup desktop` uses when you give no `--path` | your Desktop |

For each sign-in detail, a flag beats the environment variable, which beats the credentials file, which beats a
prompt. Prompts only appear when you run CleanUp from a terminal. The password has no flag on purpose (see
[SECURITY.md](SECURITY.md)).

The credentials file holds the same four `CLEANUP_IMAP_...` names as `KEY=VALUE` lines, for example
`~/.cleanup/credentials` (used automatically if it exists) or any file passed with `--credentials`. Lines starting
with `#` are ignored, values are used exactly as written (no quotes), and an unknown name is refused. On macOS and
Linux the file must belong to you and not be readable by anyone else: run `chmod 600` on it, or CleanUp refuses to
use it. Passwords and addresses must be plain ASCII.

## Creating an app password

Many providers do not let a program sign in with your normal password. Instead they let you create an
**app password**: a separate, revocable password for one program. The steps and the names of the settings differ
by provider and change over time, so this README does not list menus. Search your provider's own help site for
"app password" or "IMAP access", and check that IMAP is enabled for your account. Some providers require
two-step verification to be turned on first, and you may be shown the app password only once, so copy it into your
password manager or straight into CleanUp's prompt.

Providers that only allow sign-in through a browser (OAuth) and offer no app passwords are **not supported in
version 0.1**.

## Gmail extras

When the server announces Gmail's IMAP extensions, CleanUp uses them:

- real Gmail **labels** (added and removed, not folders);
- Gmail's **Promotions** category counts as promotions for `trash`, which asks Gmail for Promotions older than
  `older_than_days` across the whole folder; with `--category` it can also clean Social, Updates and Forums, and bulk
  mail only from Primary (see "Other Gmail categories");
- messages with the **Important** label are protected (except in sender-based cleanup, where you name the senders),
  and so is any message carrying a label you created yourself (labels CleanUp made under `<prefix>/` do not
  protect);
- moving to Trash is done by copying into the Trash folder, and **never** uses the "deleted" flag or `EXPUNGE`.

These Gmail-specific parts, and especially undoing a Gmail trash run, have **not been tried against real Gmail**
(see "Status and limits"). Google's help pages say how to enable IMAP and create an app password for your account.

## Quick start: desktop

```
cleanup desktop                      # shows the plan for your Desktop folder, changes nothing
cleanup desktop --apply              # moves the files
cleanup desktop --path ~/Downloads   # sort another folder instead
cleanup undo ~/.cleanup/undo/desktop-20250101-120000-a1b2.json
```

`cleanup desktop` also takes `--rules FILE` (see below). It needs no sign-in.

What it does:

- Looks only at the **top level** of the folder, and moves files into `<folder>/Sorted/<Category>/`
  (`Images`, `Documents`, `Spreadsheets`, `Presentations`, `Archives`, `Installers`, `Audio`, `Video`, `Code`,
  and `Other` for anything else). The category comes from the file's extension.
- **Leaves alone:** folders, symbolic links, hidden files, launchers and shortcuts (`.app`, `.lnk`,
  `.desktop`, `.url`, `.webloc`, and macOS aliases made in Finder, which are small extensionless files), unfinished downloads (`.crdownload`, `.part`, `.download`, `.tmp`, `.partial`),
  Office lock files (names starting `~$`), and any file modified, created or otherwise changed in the last 10 minutes (`recent_minutes`).
  A file that changed between the preview and the move is skipped too.
- **Refuses** to run on your whole home folder, a drive root or other mount point, a folder that contains your home
  folder, system folders and anything inside them, `~/Library` (`AppData` on Windows), dot-folders in your home
  folder such as `~/.ssh`, and any path through a `.git`, `.ssh` or `.gnupg` folder. Ordinary subfolders such as
  `Desktop` and `Downloads` are fine. It also refuses if `Sorted` or one of its category folders is a symbolic link
  or a plain file.
- Never overwrites. Undo moves each file back; if its old name is now taken, the file is restored beside it as
  `name (restored).ext`.
- Undo is careful: it checks the whole undo file before moving anything and refuses one that has been tampered
  with or points outside the sorted folder. A file whose size or modification time is no longer what it was after
  the run is left where it is. An undo file that was fully undone is marked as used and cannot be run again.
  (If some files were skipped, the file is not marked, so you can run it again.)

Where the Desktop is: `XDG_DESKTOP_DIR` if set; otherwise on Linux the setting in `~/.config/user-dirs.dirs`, on
Windows the Desktop folder Windows reports, else `Desktop` in your home folder.

## The window

`cleanup-gui` opens a simple window built with tkinter. From a clone, with no install:

```
PYTHONPATH=src python3 -m cleanup.gui
```

(PowerShell: `$env:PYTHONPATH = "src"; python -m cleanup.gui`.)

tkinter ships with most Python installs but not all. The Homebrew Python on the Mac used for testing did not have
it. If Tk is missing, CleanUp says so and you can use the command line instead.

**macOS: the window needs Tk 8.6 or newer.** Apple's built-in Python (`/usr/bin/python3`) has Tk 8.5, and on the Mac
used for testing (macOS 27.2.1) it opened a completely blank window. So on macOS the window refuses to open with a Tk
older than 8.6 and tells you why. Use the command line, or a Python with a newer Tk, for example the installer from
python.org (`python3 -c "import tkinter; print(tkinter.TkVersion)"` should print 8.6 or higher). Set
`CLEANUP_ALLOW_OLD_TK=1` to open the window anyway. With Homebrew's `python-tk@3.14` (Tk 9.1) the same window drew
correctly on that Mac, as seen in a screenshot of the window's empty form; it has been tested hidden by the automated
tests there too, but a full run with a real mailbox through the window is still to do.

- **Email tab:** enter Host, Address and App password, then **Connect**. The password is masked, is not saved, and
  the box is cleared as soon as it has been read; the window keeps it in memory only while connected. **Preview
  labels** and **Preview trash** fill a list with one row per planned change. **Report** opens a read-only
  pop-up with the report text and a **Save...** button (the window does not save reports by itself). Untick rows you
  do not want, or use **Select all** and **Select none**, then **Apply selected**.
- **Desktop tab:** pick a folder (it starts at your Desktop), **Preview**, review the list, **Apply selected**.
  The folder that was previewed is the one that is sorted, even if you edit the box afterwards.
- Both tabs have **Undo...**, which asks for an undo file. Email undo needs a connection to the same account first.
- Nothing changes until you confirm in a yes/no dialog. Slow work runs in the background; the status line at the
  bottom shows what is happening, and the undo file's location is shown before the first change and again if a
  run stops half way.
- The window cleans Promotions only; other Gmail categories are a command-line option (`cleanup trash --category`).
- The window uses the same code and the same data folder as the command line, but **always uses the default
  rules**: no rules file, no sender allowlist, no protected labels, and it scans `INBOX`. So the allowlist safety
  rule above applies to the command line only. Use the command line with `--rules` for custom settings.
- An unexpected error shows only its type in the dialog. The details, with your password and address removed, are
  appended to `gui-error.log` in the data folder.

## Settings: the rules file

Defaults are conservative. To change them, write a JSON file and pass it with `--rules FILE` (mail commands and
`desktop`). Only the keys you list are changed. Unknown keys and out-of-range values are rejected with a message
that names the problem.

`rules.example.json` is in the **root of the repository**, not inside the installed package, so a `pip install`
does not include it: download it from the repository
(`https://github.com/BleuBirddy/CleanUp/blob/main/rules.example.json`) or find it in your clone. It lists
**every setting at its default value**, so using it unchanged changes nothing. Copy it and edit the values you want,
or write a short file with only the keys you want to change, like the example further down.

| Key | Default | Meaning |
|---|---|---|
| `scan_folder` | `INBOX` | folder to scan (same as `--folder`) |
| `scan_limit` | 2000 (1-20000) | newest messages examined by `label` and `report`; for `trash`, the most (oldest) candidates read per run |
| `older_than_days` | 90 (1-3650) | minimum age before mail may go to Trash (Gmail Updates: at least 365, see `category_age_days`) |
| `max_per_run` | 200 (1-5000) | most messages changed in one run |
| `big_attachment_mb` | 5 (1-1000) | size threshold for "large message" in the report |
| `label_prefix` | `Bot` | labels and folders are named `<prefix>/<name>` |
| `protected_labels` | none | never trash mail that carries one of these labels (Gmail reports labels; other providers do not) |
| `allow_senders` | none | never trash mail from these senders: an entry with `@` is an exact address, otherwise a domain (including its subdomains) |
| `label_rules` | none | your own labelling rules, tried before the built-ins |
| `trash_categories` | `["promotions"]` | Gmail only: the categories `trash` cleans, from `promotions`, `social`, `updates`, `forums`, `primary`; `primary` only ever means bulk mail, see "Primary: bulk mail only" (same as `--category`, which overrides it) |
| `category_age_days` | none (`{}`) | per-category minimum age, 1-3650 days, for example `{"updates": 180}`; keys must be allowed categories. Without an entry, Updates and Primary use the larger of `older_than_days` and 365, the others `older_than_days`; `--older-than` overrides it for the categories of that run |
| `trash_senders` | none (`[]`) | sender-based cleanup: addresses (with `@`, exact) or domains (with their subdomains) whose old mail `trash` moves, **even if Gmail marked it Important**; used when there is no `--sender` option; at most 100, same checks as `--sender`, see "Sender-based cleanup" (default age 730 days; `older_than_days` cannot shorten it) |
| `desktop_categories` | see `rules.example.json` | category name to list of extensions (without dots) |
| `sorted_dir_name` | `Sorted` | name of the folder files are sorted into |
| `recent_minutes` | 10 (0-1440) | leave files changed more recently than this |

A label rule is an object with a `label` and exactly one condition: `from_domain` (the domain or its
subdomains), `from` (an exact address), `subject_contains` (case-insensitive text), or
`has_list_unsubscribe` (set to `true`). The first rule that matches wins.

`desktop_categories` **replaces** the whole default list: if you list only `Images`, then every other file goes to
`Other`. To add a category, copy the default list from `rules.example.json` and add to it. An extension may appear in
only one category.

An example of a short rules file, using made-up `example.com` and `example.org` data:

```json
{
  "older_than_days": 120,
  "max_per_run": 100,
  "protected_labels": ["Taxes", "Family"],
  "allow_senders": ["boss@example.com", "example.org"],
  "label_rules": [
    {"label": "Work", "from_domain": "example.org"},
    {"label": "Bills", "subject_contains": "statement"},
    {"label": "Digest", "from": "digest@example.com"},
    {"label": "Lists", "has_list_unsubscribe": true}
  ]
}
```

## Where files go: `~/.cleanup/`

| Path | Contents |
|---|---|
| `~/.cleanup/undo/` | one JSON undo file per `--apply` run: `mail-<time>-<xxxx>.json` or `desktop-<time>-<xxxx>.json` |
| `~/.cleanup/reports/` | saved copies of mail reports (`cleanup report`, or **Save...** in the window) |
| `~/.cleanup/credentials` | optional credentials file (you create it; not used unless present) |
| `~/.cleanup/gui-error.log` | the window's log of unexpected errors, with password and address removed |

Set `CLEANUP_HOME` to use another folder. On Windows the default folder is under your user profile. On macOS and
Linux, undo files and reports are created readable only by you. An undo file lists what was changed (file paths, or message numbers,
Message-ID headers and folder or label names) so the run can be reversed. It contains no password, but it does
describe your mailbox or folders. A report contains sender addresses and subjects. Keep both private.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | something CleanUp refused to do (unsafe folder, bad rules file, bad or already-used undo file, missing sign-in detail); **or** some items failed during an apply or undo; **or** an operating-system or file error; **or** you pressed Ctrl-C |
| `2` | wrong command-line usage |
| `3` | a mail-server problem: connection or sign-in failure, or the server refused a request |

## Status and limits

Be realistic about what this is: version 0.1, with automated tests that use fake mail servers and temporary
folders. **The real-world use so far** was on one personal Gmail account with about 82,000 messages, from macOS with
Python 3.14, on 2026-12-21 and 2026-12-22 (details below). About 64,600 messages were moved to Trash there, in many
runs: old Promotions, Social, Updates and Forums mail, a narrow set of bulk Primary mail, and mail from a few named
senders. Every logged move was checked against the server afterwards. The desktop sorter has been run with the real
command in a temporary folder and previewed on a real Desktop. It has not been used for real against any other
provider or on Windows or Linux, and mailbox use through the window has not been verified.

Tested on:

| Provider or system | Status |
|---|---|
| Gmail (IMAP) | used for real on one personal account, about 64,600 messages moved and re-checked (see below); no other account tried |
| Outlook.com / Microsoft 365 | not yet tested |
| Yahoo Mail | not yet tested |
| iCloud Mail | not yet tested |
| Fastmail | not yet tested |
| AOL Mail | not yet tested |
| Other IMAP servers | not yet tested |
| macOS | automated tests, the Gmail use above, and a real desktop sorter run in a temporary folder |
| Windows | automated tests pass; not yet used for real |
| Linux | automated tests pass; not yet used for real |

"Not yet tested" means nobody has used CleanUp for real on that provider or system. The automated tests use fake
mail servers and temporary folders. On GitHub Actions they pass on Ubuntu, macOS and Windows with Python 3.9, 3.12
and 3.13 (on Ubuntu, 3.9 runs on the 24.04 image). Some tests are skipped where they cannot run: the window tests
where there is no tkinter or display, and a few that need macOS or Linux file behaviour are skipped on Windows. The
window's tests drive it without showing it. Opened for real on the test Mac, Tk 8.5 showed a blank window and Tk 9.1
drew it correctly; Tk 8.6 has not been tried. A passing test run is not a test against real mail or a real desktop.

Known limits:

- **No OAuth.** Providers that only allow browser-based sign-in, and have no app passwords, do not work in 0.1.
- **Implicit TLS only.** No STARTTLS, no plain-text connection.
- **IMAP host names are from memory.** The built-in guesses of the server name for common providers were not
  looked up, so check them against your provider's help page; you can always pass `--host`.
- **What the real Gmail use showed.** On one personal account (about 82,000 messages in the Inbox), these worked:
  signing in with an app password, finding Trash, labels and their undo, moving mail to Trash by copying it into
  `[Gmail]/Trash` (no `\Deleted` flag, no `EXPUNGE`), undoing that by the recorded Trash number, and refusing to trash
  Important mail. Moves were done in batches of 50 inside runs of up to 1,000 messages, at about 0.02 seconds per
  message (14,835 messages in 9 minutes 12 seconds), against about 0.33 seconds per message one at a time. The
  categories were used for real too: Promotions (the Gmail category search, older than 90 days or 7 days), Social,
  Updates (older than a year) and Forums; Primary bulk mail (reading the real Sent folder, 206 messages moved);
  and sender-based cleanup (`trash --sender`, 298 messages moved from seven named senders). After the runs, every message listed in every undo
  file that had not been used was looked up on the server: all those with a recorded Trash number were at that
  number with the right Message-ID, the rest were each found in Trash once, and none was still in the Inbox.
  Things the real use found and that were fixed: a large inbox hid eligible mail behind protected mail in the first
  2,000 candidates (use a larger `scan_limit` in a rules file); a quoted, encoded sender name made some bulk mail look
  unreadable; three batches reported moved mail as skipped; and one batch of 50 was reported as moved when the server
  had done nothing, which is why every batch is now checked after it is sent. Not checked: any other provider, the
  window with a real mailbox, labels with unusual characters, and runs above a few thousand messages in one go.
  Sender-based cleanup is the only mode that moves mail Gmail marked Important: read its preview table first, and
  start with a small `--max`. If an undo does not work, the mail is still in Trash and you can move it
  back by hand.
- **App passwords are not available on every Google account.** Google's help page for app passwords
  (https://support.google.com/accounts/answer/185833) says 2-Step Verification must be on, and lists accounts that
  cannot create them: 2-Step Verification set up only with security keys, work or school accounts, and accounts in
  Advanced Protection. It also says app passwords "aren't recommended" where "Sign in with Google" is offered.
  Without an app password CleanUp cannot sign in to Gmail, because 0.1 has no OAuth.
- **`markread` has had one real run.** On the Gmail inbox used for testing, `cleanup markread --category primary
  --older-than 30 --apply` marked 8,174 unread Primary messages as read in about 80 seconds (batches of 500), with
  none failed. Afterwards the server showed the Primary unread count going from 8,714 to 540, the 540 being exactly the
  messages from the last 30 days, and the Primary message count unchanged. The undo was not run on that real
  inbox (it is tested against fake servers only). The check afterwards counts a message that disappeared between
  the search and the change as done (it is no longer unread); undo of such a message does nothing. Start with the
  preview and a small `--max` on your own account.
- **Every batch is verified.** On one real Gmail inbox, one batch of 50 messages in a 260-message run was answered
  with an "OK" and nothing moved, and the tool (wrongly) counted them as moved; the same messages moved normally when
  run again, and why that one reply did nothing is not known. Since then, after every batch the tool checks the
  folder: one extra search per batch (or, for a Gmail label, one fetch of the labels) must show the messages gone (or
  labelled). A message that is still there is retried once, then reported as failed (exit code 1) with no undo entry,
  and `cleanup undo` skips an entry whose message never left ("the message was never moved"). The check ran on the
  real Gmail inbox for the later runs (about 2,800 messages) without a false failure; the no-op reply itself has not
  been seen again, so the failure path is tested only against fake servers.
- **Batched moves.** Mail is re-checked and moved 50 messages at a time instead of one by one. On the real Gmail
  inbox, one-by-one moving took about a third of a second per message (1,000 messages in 5 min 32 s). Batched runs
  of 1,000 took about 20 to 35 seconds each (16 runs, 14,835 messages, 9 min 12 s in all, with the Gmail category
  searches included). A batch of 20 was also undone with the batched undo and all 20 came back exactly once. Runs
  larger than 1,000 messages in one go have not been timed.
- **Trash retention is up to your provider.** CleanUp does not control how long Trash is kept.
- **Not every server behaves the same.** Servers differ in what IMAP features they support. If one cannot safely
  remove a single message, CleanUp skips it and reports why rather than risk removing others.
- **Desktop sorting looks only at the top level** of a folder, and categories are decided by file extension only.
- Treat your first run as a trial: use `report`, preview, set a small `--max`, and keep the undo file.

If you try it, please say what worked and what did not (without posting real mail, names or passwords) in an
issue, so the table above can be filled in honestly.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and the contributor notes in
[docs/DESIGN.md](docs/DESIGN.md).

## License and non-affiliation

CleanUp is free software, released under the **GNU General Public License, version 3 or (at your option) any
later version** (GPL-3.0-or-later). See [LICENSE](LICENSE). It comes with **no warranty**, to the extent permitted
by law: you use it at your own risk, so keep backups of anything important.

```
CleanUp: tidy an email inbox and sort desktop files
Copyright (C) 2026 CleanUp contributors

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
```

CleanUp is an independent project. It is **not affiliated with, endorsed by, or sponsored by Google, Microsoft,
Apple, Yahoo, Fastmail, AOL or any other email provider**. Product and company names are used only to say which
services it may work with, and belong to their owners.
