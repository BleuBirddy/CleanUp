# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for safety, undo, rules and desktop_cleaner.

Written from the written design (module interfaces and required behaviour) and models.py only,
not from the implementation.
All data is fake (example.com style) and lives in temporary folders; HOME is
pointed at a temporary folder so the real home and Desktop are never touched.
"""
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from cleanup import desktop_cleaner, safety  # noqa: E402
from cleanup.models import ApplyResult, Credentials, Move, Rules  # noqa: E402
from cleanup.rules import RulesError, default_rules, load_rules  # noqa: E402
from cleanup.safety import SafetyError  # noqa: E402
from cleanup.undo import UndoError, UndoLog  # noqa: E402

POSIX = os.name == "posix"
FAKE_PW = "fake-app-password-123"


class TempCase(unittest.TestCase):
    """A temporary root (already resolved) and helpers shared by all groups."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))

    def use_fake_home(self, home=None):
        home = Path(home) if home is not None else self.root / "home"
        home.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.dict(
            os.environ, {"HOME": str(home), "USERPROFILE": str(home)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("XDG_DESKTOP_DIR", None)  # restored by patch.dict on stop
        return home

    def chdir(self, path):
        old = os.getcwd()
        os.chdir(str(path))
        self.addCleanup(os.chdir, old)


# --------------------------------------------------------------------------
# A. safety.py : scrub
# --------------------------------------------------------------------------
class ScrubTests(unittest.TestCase):
    def test_replaces_secret(self):
        self.assertEqual(safety.scrub("login pw=hunter2 ok", ["hunter2"]), "login pw=*** ok")

    def test_no_secrets_leaves_text_unchanged(self):
        self.assertEqual(safety.scrub("nothing to hide", []), "nothing to hide")

    def test_secret_not_present_leaves_text_unchanged(self):
        self.assertEqual(safety.scrub("nothing to hide", ["zzz"]), "nothing to hide")

    def test_empty_string_secret_is_ignored(self):
        self.assertEqual(safety.scrub("abc", [""]), "abc")
        self.assertEqual(safety.scrub("abc", ["", "b"]), "a***c")
        self.assertEqual(safety.scrub("abc", ["", ""]), "abc")

    def test_empty_text(self):
        self.assertEqual(safety.scrub("", ["x"]), "")
        self.assertEqual(safety.scrub("", [""]), "")

    def test_replaces_every_occurrence(self):
        self.assertEqual(safety.scrub("pw pw pwpw", ["pw"]), "*** *** ******")

    def test_longest_secret_first(self):
        self.assertEqual(safety.scrub("abcdef", ["abc", "abcdef"]), "***")
        self.assertEqual(safety.scrub("abcdef", ["abcdef", "abc"]), "***")
        self.assertEqual(safety.scrub("my password is pass", ["pass", "password"]), "my *** is ***")

    def test_regex_special_characters_are_literal(self):
        specials = [".", "*", "+", "?", "(", ")", "[", "]", "{", "}", "^", "$", "|",
                    "\\", "a.b", "a+b*", "(x|y)", "[abc]", ".*", "\\d+", "\\1"]
        for secret in specials:
            with self.subTest(secret=secret):
                self.assertEqual(safety.scrub("pre " + secret + " post", [secret]), "pre *** post")

    def test_regex_special_characters_do_not_act_as_patterns(self):
        self.assertEqual(safety.scrub("axb", ["a.b"]), "axb")
        self.assertEqual(safety.scrub("aab", ["a+b"]), "aab")
        self.assertEqual(safety.scrub("abc", [".*"]), "abc")
        self.assertEqual(safety.scrub("5", ["\\d"]), "5")
        self.assertEqual(safety.scrub("xy", ["(x|y)"]), "xy")

    def test_unicode_and_newline_secrets(self):
        self.assertEqual(safety.scrub("a pässwörd✓ b", ["pässwörd✓"]), "a *** b")
        self.assertEqual(safety.scrub("l1\nl2 end", ["l1\nl2"]), "*** end")

    def test_secret_is_whole_text(self):
        self.assertEqual(safety.scrub("secret", ["secret"]), "***")

    def test_accepts_any_iterable(self):
        self.assertEqual(safety.scrub("ab cd", iter(["ab", "cd"])), "*** ***")
        self.assertEqual(safety.scrub("ab cd", (s for s in ["ab", "cd"])), "*** ***")
        self.assertEqual(safety.scrub("ab cd", {"cd"}), "ab ***")
        self.assertEqual(safety.scrub("ab cd", ("ab",)), "*** cd")

    def test_whitespace_only_secret_is_non_empty(self):
        # The documented behaviour is "every non-empty secret".
        self.assertEqual(safety.scrub("a b", [" "]), "a***b")

    def test_result_is_str(self):
        self.assertIsInstance(safety.scrub("x", []), str)


# --------------------------------------------------------------------------
# A. safety.py : assert_safe_folder
# --------------------------------------------------------------------------
class AssertSafeFolderTests(TempCase):
    def setUp(self):
        super().setUp()
        self.home = self.use_fake_home()
        self.work = self.root / "work"
        self.work.mkdir()

    def assertUnsafe(self, path):
        with self.assertRaises(SafetyError):
            safety.assert_safe_folder(path)

    def test_safety_error_is_an_exception(self):
        self.assertTrue(issubclass(SafetyError, Exception))

    def test_accepts_ordinary_folder_and_returns_resolved_path(self):
        result = safety.assert_safe_folder(self.work)
        self.assertIsInstance(result, Path)
        self.assertEqual(result, self.work)

    def test_accepts_subfolder_of_home(self):
        desktop = self.home / "Desktop"
        desktop.mkdir()
        self.assertEqual(safety.assert_safe_folder(desktop), desktop)

    def test_rejects_home(self):
        self.assertUnsafe(self.home)

    def test_rejects_home_with_trailing_separator_and_dots(self):
        self.assertUnsafe(Path(str(self.home) + os.sep))
        self.assertUnsafe(Path(str(self.home) + os.sep + "."))
        self.assertUnsafe(Path(str(self.home) + os.sep + os.sep))

    def test_rejects_home_reached_through_dotdot(self):
        (self.home / "Desktop").mkdir()
        self.assertUnsafe(self.home / "Desktop" / "..")
        self.assertUnsafe(self.home / "Desktop" / ".." / "Desktop" / "..")

    def test_rejects_parents_of_home(self):
        self.assertUnsafe(self.root)
        self.assertUnsafe(self.root.parent)
        self.assertUnsafe(self.home / "..")
        (self.home / "Desktop").mkdir()
        self.assertUnsafe(self.home / "Desktop" / ".." / "..")

    def test_rejects_filesystem_root(self):
        self.assertUnsafe(Path(os.path.abspath(os.sep)))

    def test_rejects_nonexistent_folder(self):
        self.assertUnsafe(self.root / "does-not-exist")

    def test_rejects_regular_file(self):
        f = self.root / "file.txt"
        f.write_text("x")
        self.assertUnsafe(f)

    def test_dotdot_that_lands_on_safe_folder_is_fine(self):
        (self.work / "sub").mkdir()
        self.assertEqual(safety.assert_safe_folder(self.work / "sub" / ".."), self.work)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_rejects_symlink_to_home(self):
        link = self.root / "link-to-home"
        os.symlink(str(self.home), str(link))
        self.assertUnsafe(link)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_rejects_symlink_to_parent_of_home(self):
        link = self.root / "link-to-parent"
        os.symlink(str(self.root), str(link))
        self.assertUnsafe(link)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_rejects_symlink_to_filesystem_root(self):
        link = self.root / "link-to-root"
        os.symlink(os.sep, str(link))
        self.assertUnsafe(link)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_rejects_chain_of_symlinks_to_home(self):
        inner = self.root / "inner"
        outer = self.root / "outer"
        os.symlink(str(self.home), str(inner))
        os.symlink(str(inner), str(outer))
        self.assertUnsafe(outer)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_symlink_to_safe_folder_returns_target(self):
        link = self.root / "link-to-work"
        os.symlink(str(self.work), str(link))
        self.assertEqual(safety.assert_safe_folder(link), self.work)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_symlink_that_dotdots_into_home(self):
        # <work>/sneaky -> <home>/Desktop ; then sneaky/.. is the home folder.
        (self.home / "Desktop").mkdir()
        os.symlink(str(self.home / "Desktop"), str(self.work / "sneaky"))
        self.assertUnsafe(self.work / "sneaky" / "..")

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_home_given_as_symlink_is_still_recognised(self):
        real = self.root / "realhome"
        real.mkdir()
        link = self.root / "homelink"
        os.symlink(str(real), str(link))
        self.use_fake_home(link)
        self.assertUnsafe(real)
        self.assertUnsafe(link)

    def test_relative_dot_in_home_is_rejected(self):
        self.chdir(self.home)
        self.assertUnsafe(Path("."))

    def test_relative_dotdot_to_home_is_rejected(self):
        (self.home / "Desktop").mkdir()
        self.chdir(self.home / "Desktop")
        self.assertUnsafe(Path(".."))

    def test_relative_safe_folder_is_resolved_to_absolute(self):
        (self.work / "sub").mkdir()
        self.chdir(self.root)
        for rel in (Path("work"), Path("./work"), Path("work") / "." / "sub" / ".."):
            with self.subTest(rel=str(rel)):
                result = safety.assert_safe_folder(rel)
                self.assertTrue(result.is_absolute())
        self.assertEqual(safety.assert_safe_folder(Path("work")), self.work)

    def test_rejects_listed_system_folders(self):
        found = 0
        for name in ("/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/var",
                     "/opt", "/private", "/Applications"):
            if not os.path.isdir(name):
                continue
            found += 1
            with self.subTest(folder=name):
                self.assertUnsafe(Path(name))
        if not found:
            self.skipTest("none of the listed system folders exist on this machine")

    def test_rejects_system_folder_reached_through_dotdot(self):
        for base, tail in (("/usr/bin", "usr"), ("/etc", "etc")):
            if os.path.isdir(base):
                with self.subTest(base=base):
                    self.assertUnsafe(Path(base) / ".." / tail)
        if os.path.isdir("/usr/bin"):
            self.assertUnsafe(Path("/usr/bin/.."))

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_rejects_symlink_to_system_folder(self):
        for name in ("/usr", "/etc", "/System", "/Library", "/var", "/private", "/opt"):
            if os.path.isdir(name):
                link = self.root / ("sys" + name.replace("/", "_"))
                os.symlink(name, str(link))
                with self.subTest(target=name):
                    self.assertUnsafe(link)


# --------------------------------------------------------------------------
# A. safety.py : guess_imap_host
# --------------------------------------------------------------------------
class GuessImapHostTests(unittest.TestCase):
    def test_known_domains(self):
        # real provider domain on purpose: tests the host guess
        table = {
            "gmail.com": "imap.gmail.com",
            "googlemail.com": "imap.gmail.com",
            "outlook.com": "outlook.office365.com",
            "hotmail.com": "outlook.office365.com",
            "live.com": "outlook.office365.com",
            "yahoo.com": "imap.mail.yahoo.com",
            "icloud.com": "imap.mail.me.com",
            "me.com": "imap.mail.me.com",
            "mac.com": "imap.mail.me.com",
            "fastmail.com": "imap.fastmail.com",
            "aol.com": "imap.aol.com",
        }
        for domain, host in table.items():
            with self.subTest(domain=domain):
                self.assertEqual(safety.guess_imap_host("someone@" + domain), host)

    def test_case_insensitive(self):
        # real provider domain on purpose: tests the host guess
        self.assertEqual(safety.guess_imap_host("Someone@GMAIL.COM"), "imap.gmail.com")
        self.assertEqual(safety.guess_imap_host("a@Outlook.Com"), "outlook.office365.com")
        self.assertEqual(safety.guess_imap_host("A@ICloud.com"), "imap.mail.me.com")

    def test_unknown_domain_is_none(self):
        self.assertIsNone(safety.guess_imap_host("someone@example.com"))
        self.assertIsNone(safety.guess_imap_host("someone@example.org"))

    def test_not_an_address_is_none(self):
        for value in ("", "someone", "someone@", "@"):
            with self.subTest(value=value):
                self.assertIsNone(safety.guess_imap_host(value))

    def test_lookalike_domains_are_not_matched(self):
        # real provider domain on purpose: tests the host guess
        for value in ("someone@evilgmail.com", "someone@gmail.com.example.org",
                      "someone@gmail.co", "someone@notoutlook.com", "someone@gmail.comx"):
            with self.subTest(value=value):
                self.assertIsNone(safety.guess_imap_host(value))


# --------------------------------------------------------------------------
# A. safety.py : load_credentials
# --------------------------------------------------------------------------
class NoPrompt(Exception):
    """Raised when code falls through to a real interactive prompt."""


def never(label=None):
    raise AssertionError("prompt/getpass must not be called (label=%r)" % (label,))


class Asker:
    def __init__(self, answer):
        self.answer = answer
        self.labels = []

    def __call__(self, label):
        self.labels.append(label)
        return self.answer


def full_env(**over):
    env = {
        "CLEANUP_IMAP_HOST": "imap.example.com",
        "CLEANUP_IMAP_USER": "user@example.com",
        "CLEANUP_IMAP_PASSWORD": FAKE_PW,
    }
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


class CredentialTests(TempCase):
    def setUp(self):
        super().setUp()
        # If the code falls through to a real prompt, fail loudly instead of hanging.
        def boom(*a, **k):
            raise NoPrompt("a real prompt was used")
        for target in ("builtins.input", "getpass.getpass"):
            p = mock.patch(target, side_effect=boom)
            p.start()
            self.addCleanup(p.stop)

    def write_file(self, lines, mode=0o600, name="credentials"):
        path = self.root / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(str(path), mode)
        return path

    def load(self, **kw):
        kw.setdefault("prompt", never)
        kw.setdefault("getpass", never)
        return safety.load_credentials(**kw)

    def assertNoSecret(self, exc, secret=FAKE_PW):
        self.assertNotIn(secret, str(exc))
        self.assertNotIn(secret, repr(exc))

    # --- env ---
    def test_env_only(self):
        c = self.load(env=full_env(CLEANUP_IMAP_PORT="1143"))
        self.assertEqual(c.host, "imap.example.com")
        self.assertEqual(c.username, "user@example.com")
        self.assertEqual(c.password, FAKE_PW)
        self.assertEqual(c.port, 1143)
        self.assertIsInstance(c.port, int)

    def test_default_port_is_993(self):
        c = self.load(env=full_env())
        self.assertEqual(c.port, 993)
        self.assertIsInstance(c.port, int)

    def test_returns_credentials_object(self):
        self.assertIsInstance(self.load(env=full_env()), Credentials)

    def test_default_env_is_os_environ(self):
        with mock.patch.dict(os.environ, full_env(CLEANUP_IMAP_PORT="143"), clear=True):
            c = self.load()
        self.assertEqual((c.host, c.username, c.password, c.port),
                         ("imap.example.com", "user@example.com", FAKE_PW, 143))

    def test_given_env_replaces_os_environ(self):
        ambient = full_env(CLEANUP_IMAP_HOST="ambient.example.com",
                           CLEANUP_IMAP_PASSWORD="ambient-pw-should-not-be-used")
        asker = Asker("from-getpass")
        with mock.patch.dict(os.environ, ambient, clear=True):
            c = safety.load_credentials(
                env={"CLEANUP_IMAP_HOST": "given.example.com",
                     "CLEANUP_IMAP_USER": "user@example.com"},
                prompt=never, getpass=asker)
        self.assertEqual(c.host, "given.example.com")
        self.assertEqual(c.password, "from-getpass")

    # --- file ---
    def test_file_only(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=files.example.com",
            "CLEANUP_IMAP_USER=file-user@example.com",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
            "CLEANUP_IMAP_PORT=143",
        ])
        c = self.load(env={}, file_path=path)
        self.assertEqual((c.host, c.username, c.password, c.port),
                         ("files.example.com", "file-user@example.com", FAKE_PW, 143))

    def test_file_comments_and_blank_lines_are_ignored(self):
        path = self.write_file([
            "# a comment",
            "",
            "# CLEANUP_IMAP_HOST=evil.example.com",
            "CLEANUP_IMAP_HOST=good.example.com",
            "   ",
            "#CLEANUP_IMAP_PASSWORD=wrong-password",
            "CLEANUP_IMAP_USER=user@example.com",
            "",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
        ])
        c = self.load(env={}, file_path=path)
        self.assertEqual(c.host, "good.example.com")
        self.assertEqual(c.password, FAKE_PW)

    def test_file_value_containing_equals_sign_is_kept_whole(self):
        pw = "ab=cd==ef"
        path = self.write_file([
            "CLEANUP_IMAP_HOST=imap.example.com",
            "CLEANUP_IMAP_USER=user@example.com",
            "CLEANUP_IMAP_PASSWORD=" + pw,
        ])
        self.assertEqual(self.load(env={}, file_path=path).password, pw)

    def test_file_with_malformed_lines_never_leaks_contents(self):
        # The design does not say whether a line without "=" is ignored or rejected.
        # Either is fine, but it must not crash with a foreign exception or
        # echo the file contents.
        path = self.write_file([
            "this line has no equals sign " + FAKE_PW,
            "= no key",
            "CLEANUP_IMAP_HOST=imap.example.com",
        ])
        try:
            self.load(env=full_env(), file_path=path)
        except SafetyError as exc:
            self.assertNoSecret(exc)

    # --- file permissions ---
    @unittest.skipUnless(POSIX, "permission bits need POSIX")
    def test_group_or_other_bits_are_rejected(self):
        for mode in (0o644, 0o640, 0o604, 0o660, 0o666, 0o770, 0o601, 0o610, 0o777):
            with self.subTest(mode=oct(mode)):
                path = self.write_file([
                    "CLEANUP_IMAP_HOST=secret-host.example.com",
                    "CLEANUP_IMAP_USER=user@example.com",
                    "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
                ], mode=mode, name="cred-%o" % mode)
                with self.assertRaises(SafetyError) as cm:
                    self.load(env={}, file_path=path)
                self.assertIn("chmod 600", str(cm.exception))
                self.assertNoSecret(cm.exception)
                self.assertNotIn("secret-host.example.com", str(cm.exception))
                # The loader must not silently "fix" the mode.
                self.assertEqual(stat.S_IMODE(os.stat(str(path)).st_mode), mode)

    @unittest.skipUnless(POSIX, "permission bits need POSIX")
    def test_owner_only_modes_are_accepted(self):
        for mode in (0o600, 0o400, 0o700):
            with self.subTest(mode=oct(mode)):
                path = self.write_file([
                    "CLEANUP_IMAP_HOST=imap.example.com",
                    "CLEANUP_IMAP_USER=user@example.com",
                    "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
                ], mode=mode, name="cred-ok-%o" % mode)
                self.assertEqual(self.load(env={}, file_path=path).password, FAKE_PW)

    @unittest.skipUnless(POSIX, "permission bits need POSIX")
    def test_loose_file_with_garbage_still_gives_safety_error(self):
        path = self.write_file(["\x00\x01 garbage " + FAKE_PW], mode=0o644)
        with self.assertRaises(SafetyError) as cm:
            self.load(env=full_env(), file_path=path)
        self.assertNoSecret(cm.exception)

    # --- precedence ---
    def test_env_beats_file_per_field(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=file.example.com",
            "CLEANUP_IMAP_USER=file-user@example.com",
            "CLEANUP_IMAP_PASSWORD=file-password",
            "CLEANUP_IMAP_PORT=143",
        ])
        c = self.load(env={"CLEANUP_IMAP_USER": "env-user@example.com"}, file_path=path)
        self.assertEqual(c.username, "env-user@example.com")
        self.assertEqual(c.host, "file.example.com")
        self.assertEqual(c.password, "file-password")
        self.assertEqual(c.port, 143)

    def test_env_password_beats_file_password(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=file.example.com",
            "CLEANUP_IMAP_USER=file-user@example.com",
            "CLEANUP_IMAP_PASSWORD=file-password",
        ])
        c = self.load(env={"CLEANUP_IMAP_PASSWORD": "env-password"}, file_path=path)
        self.assertEqual(c.password, "env-password")
        self.assertEqual(c.host, "file.example.com")

    def test_env_host_beats_file_host(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=file.example.com",
            "CLEANUP_IMAP_USER=u@example.com",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
        ])
        c = self.load(env={"CLEANUP_IMAP_HOST": "env.example.com"}, file_path=path)
        self.assertEqual(c.host, "env.example.com")

    def test_env_port_beats_file_port(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=h.example.com",
            "CLEANUP_IMAP_USER=u@example.com",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
            "CLEANUP_IMAP_PORT=143",
        ])
        c = self.load(env={"CLEANUP_IMAP_PORT": "1993"}, file_path=path)
        self.assertEqual(c.port, 1993)

    def test_file_beats_prompt(self):
        path = self.write_file([
            "CLEANUP_IMAP_HOST=h.example.com",
            "CLEANUP_IMAP_USER=u@example.com",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
        ])
        c = self.load(env={}, file_path=path)  # prompt/getpass are `never`
        self.assertEqual(c.username, "u@example.com")

    def test_prompt_only_for_missing_password(self):
        gp = Asker("typed-password")
        c = safety.load_credentials(env=full_env(CLEANUP_IMAP_PASSWORD=None),
                                    prompt=never, getpass=gp)
        self.assertEqual(c.password, "typed-password")
        self.assertEqual(len(gp.labels), 1)
        self.assertIsInstance(gp.labels[0], str)

    def test_prompt_only_for_missing_user(self):
        pr = Asker("typed-user@example.com")
        c = safety.load_credentials(env=full_env(CLEANUP_IMAP_USER=None),
                                    prompt=pr, getpass=never)
        self.assertEqual(c.username, "typed-user@example.com")
        self.assertEqual(len(pr.labels), 1)
        self.assertIsInstance(pr.labels[0], str)

    def test_prompt_only_for_missing_host_when_user_is_not_an_address(self):
        pr = Asker("typed.example.com")
        c = safety.load_credentials(env=full_env(CLEANUP_IMAP_HOST=None,
                                                 CLEANUP_IMAP_USER="plainname"),
                                    prompt=pr, getpass=never)
        self.assertEqual(c.host, "typed.example.com")
        self.assertEqual(len(pr.labels), 1)

    def test_password_comes_from_getpass_not_prompt(self):
        pr, gp = Asker("should-not-be-password"), Asker("the-password")
        c = safety.load_credentials(env=full_env(CLEANUP_IMAP_PASSWORD=None),
                                    prompt=pr, getpass=gp)
        self.assertEqual(c.password, "the-password")
        self.assertEqual(pr.labels, [])

    # --- host guessing ---
    def test_missing_host_is_guessed_from_known_address(self):
        # real provider domain on purpose: tests the host guess
        c = self.load(env=full_env(CLEANUP_IMAP_HOST=None,
                                   CLEANUP_IMAP_USER="Someone@GMAIL.com"))
        self.assertEqual(c.host, "imap.gmail.com")

    def test_guess_uses_user_from_file(self):
        # real provider domain on purpose: tests the host guess
        path = self.write_file([
            "CLEANUP_IMAP_USER=someone@outlook.com",
            "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
        ])
        c = self.load(env={}, file_path=path)
        self.assertEqual(c.host, "outlook.office365.com")

    def test_explicit_host_beats_guess(self):
        # real provider domain on purpose: tests the host guess
        c = self.load(env=full_env(CLEANUP_IMAP_HOST="mail.example.com",
                                   CLEANUP_IMAP_USER="someone@gmail.com"))
        self.assertEqual(c.host, "mail.example.com")

    def test_unknown_domain_falls_back_to_prompt(self):
        pr = Asker("asked.example.com")
        c = safety.load_credentials(env=full_env(CLEANUP_IMAP_HOST=None),
                                    prompt=pr, getpass=never)
        self.assertEqual(c.host, "asked.example.com")
        self.assertEqual(len(pr.labels), 1)

    # --- missing fields without prompts ---
    def test_missing_fields_raise_safety_error_naming_the_field(self):
        cases = (
            ("host", full_env(CLEANUP_IMAP_HOST=None, CLEANUP_IMAP_USER="plainname")),
            ("user", full_env(CLEANUP_IMAP_USER=None)),
            ("password", full_env(CLEANUP_IMAP_PASSWORD=None)),
        )
        for field, env in cases:
            with self.subTest(field=field):
                with self.assertRaises(SafetyError) as cm:
                    safety.load_credentials(env=env)
                self.assertIn(field, str(cm.exception).lower())
                self.assertNoSecret(cm.exception)

    def test_nothing_at_all_raises_safety_error(self):
        with self.assertRaises(SafetyError):
            safety.load_credentials(env={})

    def test_unknown_domain_without_prompt_names_host(self):
        with self.assertRaises(SafetyError) as cm:
            safety.load_credentials(env=full_env(CLEANUP_IMAP_HOST=None))
        self.assertIn("host", str(cm.exception).lower())

    # --- port ---
    def test_valid_ports(self):
        for text, number in (("1", 1), ("143", 143), ("993", 993), ("65535", 65535)):
            with self.subTest(port=text):
                self.assertEqual(self.load(env=full_env(CLEANUP_IMAP_PORT=text)).port, number)

    def test_invalid_ports_from_env(self):
        for text in ("0", "65536", "-1", "abc", "99.5", "1e3", "0x50", "999999999999999999999"):
            with self.subTest(port=text):
                with self.assertRaises(SafetyError) as cm:
                    self.load(env=full_env(CLEANUP_IMAP_PORT=text))
                self.assertNoSecret(cm.exception)

    def test_invalid_port_from_file(self):
        for text in ("0", "70000", "abc"):
            with self.subTest(port=text):
                path = self.write_file([
                    "CLEANUP_IMAP_HOST=h.example.com",
                    "CLEANUP_IMAP_USER=u@example.com",
                    "CLEANUP_IMAP_PASSWORD=" + FAKE_PW,
                    "CLEANUP_IMAP_PORT=" + text,
                ], name="cred-port-" + re.sub(r"\W", "_", text))
                with self.assertRaises(SafetyError) as cm:
                    self.load(env={}, file_path=path)
                self.assertNoSecret(cm.exception)

    # --- the password never leaks ---
    def test_password_not_in_repr_or_str(self):
        c = self.load(env=full_env())
        for text in (repr(c), str(c), "%s" % (c,), "%r" % (c,), "{}".format(c)):
            self.assertNotIn(FAKE_PW, text)

    def test_password_not_in_any_error_message(self):
        bad_envs = (
            full_env(CLEANUP_IMAP_PORT="bad"),
            full_env(CLEANUP_IMAP_PORT="0"),
            full_env(CLEANUP_IMAP_HOST=None, CLEANUP_IMAP_USER="plainname"),
            full_env(CLEANUP_IMAP_USER=None),
        )
        for env in bad_envs:
            with self.subTest(env=sorted(env)):
                with self.assertRaises(SafetyError) as cm:
                    safety.load_credentials(env=env)
                self.assertNoSecret(cm.exception)


# --------------------------------------------------------------------------
# A. undo.py
# --------------------------------------------------------------------------
class UndoLogTests(TempCase):
    def setUp(self):
        super().setUp()
        self.dir = self.root / "undo"

    def write_raw(self, data, name="log.json"):
        path = self.root / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def doc(self, **over):
        d = {"version": 1, "kind": "desktop", "created": "2026-01-01T00:00:00", "entries": []}
        for key, value in over.items():
            if value is KeyError:
                d.pop(key, None)
            else:
                d[key] = value
        return d

    # --- construction ---
    def test_file_name_from_kind_and_created(self):
        # Names end in 4 random hex digits so two processes never collide.
        log = UndoLog("desktop", self.dir, datetime(2026, 1, 2, 3, 4, 5))
        self.assertRegex(log.path.name, r"^desktop-20260102-030405-[0-9a-f]{4}\.json$")
        self.assertEqual(log.path.parent, self.dir)
        self.assertEqual(log.kind, "desktop")
        log = UndoLog("mail", self.dir, datetime(2031, 12, 31, 23, 59, 58))
        self.assertRegex(log.path.name, r"^mail-20311231-235958-[0-9a-f]{4}\.json$")
        self.assertEqual(log.kind, "mail")

    def test_default_created_is_now(self):
        log = UndoLog("mail", self.dir)
        self.assertRegex(log.path.name, r"^mail-\d{8}-\d{6}-[0-9a-f]{4}\.json$")
        self.assertEqual(log.path.parent, self.dir)

    def test_bad_kind_raises(self):
        for kind in ("", "Desktop", "DESKTOP", "desktop ", "other", "../x", "mail/..", "desktop-"):
            with self.subTest(kind=kind):
                with self.assertRaises(UndoError):
                    UndoLog(kind, self.dir)

    def test_bad_kind_creates_nothing(self):
        with self.assertRaises(UndoError):
            UndoLog("bogus", self.dir)
        # Either the folder is absent or empty; no log file may exist.
        if self.dir.exists():
            self.assertEqual(list(self.dir.iterdir()), [])

    def test_creates_directory_with_parents_but_writes_nothing(self):
        deep = self.root / "a" / "b" / "c"
        log = UndoLog("desktop", deep)
        self.assertTrue(deep.is_dir())
        self.assertEqual(list(deep.iterdir()), [])
        self.assertFalse(log.path.exists())

    def test_existing_directory_is_fine(self):
        self.dir.mkdir()
        UndoLog("mail", self.dir)

    def test_entries_start_empty_and_are_not_shared(self):
        a = UndoLog("desktop", self.dir)
        b = UndoLog("desktop", self.dir)
        self.assertEqual(a.entries, [])
        a.add({"from": "x", "to": "y"})
        self.assertEqual(b.entries, [])
        self.assertEqual(UndoLog("mail", self.dir).entries, [])

    def test_add_appends_in_order(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.add({"from": "c", "to": "d"})
        self.assertEqual(log.entries, [{"from": "a", "to": "b"}, {"from": "c", "to": "d"}])

    def test_name_collision_appends_counter_and_keeps_old_file(self):
        c = datetime(2026, 1, 2, 3, 4, 5)
        first = UndoLog("desktop", self.dir, c)
        first.add({"from": "one", "to": "two"})
        first.save()
        before = first.path.read_bytes()
        second = UndoLog("desktop", self.dir, c)
        self.assertNotEqual(second.path, first.path)
        # A random part in the name, not a "-2", "-3" counter, keeps names apart.
        self.assertFalse(second.path.exists())
        second.save()
        third = UndoLog("desktop", self.dir, c)
        self.assertNotIn(third.path, (first.path, second.path))
        third.save()
        self.assertEqual(first.path.read_bytes(), before)
        self.assertEqual(len({first.path, second.path, third.path}), 3)

    def test_other_kind_same_time_does_not_collide(self):
        c = datetime(2026, 1, 2, 3, 4, 5)
        UndoLog("desktop", self.dir, c).save()
        self.assertRegex(UndoLog("mail", self.dir, c).path.name, r"^mail-20260102-030405-[0-9a-f]{4}\.json$")

    # --- save ---
    def test_save_writes_documented_format(self):
        log = UndoLog("desktop", self.dir, datetime(2026, 1, 2, 12, 34, 56))
        log.add({"from": "/x/a.jpg", "to": "/x/Sorted/Images/a.jpg"})
        returned = log.save()
        self.assertEqual(returned, log.path)
        data = json.loads(log.path.read_bytes().decode("utf-8"))
        self.assertEqual(set(data), {"version", "kind", "created", "meta", "entries"})
        self.assertEqual(data["meta"], {})
        self.assertEqual(data["version"], 1)
        self.assertIs(type(data["version"]), int)
        self.assertEqual(data["kind"], "desktop")
        self.assertEqual(data["entries"], [{"from": "/x/a.jpg", "to": "/x/Sorted/Images/a.jpg"}])
        created = data["created"]
        self.assertIsInstance(created, str)
        datetime.fromisoformat(created.replace("Z", "+00:00"))
        self.assertTrue(created.startswith("2026-01-02"), created)

    def test_save_empty_log_is_valid_and_loadable(self):
        log = UndoLog("mail", self.dir)
        log.save()
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_save_twice_overwrites_with_latest_entries(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.save()
        log.add({"from": "c", "to": "d"})
        log.save()
        self.assertEqual(UndoLog.load(log.path).entries,
                         [{"from": "a", "to": "b"}, {"from": "c", "to": "d"}])

    def test_save_leaves_no_temp_files_behind(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.save()
        log.save()
        self.assertEqual([p.name for p in self.dir.iterdir()], [log.path.name])

    def test_save_uses_os_replace_from_same_folder(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        with mock.patch("os.replace", side_effect=os.replace) as spy:
            log.save()
        self.assertEqual(spy.call_count, 1)
        src, dst = spy.call_args[0]
        self.assertEqual(os.path.abspath(str(dst)), os.path.abspath(str(log.path)))
        self.assertEqual(os.path.dirname(os.path.abspath(str(src))),
                         os.path.dirname(os.path.abspath(str(log.path))))
        self.assertNotEqual(os.path.abspath(str(src)), os.path.abspath(str(log.path)))

    def test_failed_replace_keeps_previous_file_intact(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.save()
        log.add({"from": "c", "to": "d"})
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises((OSError, UndoError)):
                log.save()
        self.assertEqual(UndoLog.load(log.path).entries, [{"from": "a", "to": "b"}])

    def test_failed_first_save_leaves_no_log_file(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises((OSError, UndoError)):
                log.save()
        self.assertFalse(log.path.exists())

    def test_file_is_utf8_json(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "/x/café ☕ 日本.png", "to": "/x/Sorted/Images/café ☕ 日本.png"})
        log.save()
        text = log.path.read_bytes().decode("utf-8")
        self.assertEqual(json.loads(text)["entries"][0]["from"], "/x/café ☕ 日本.png")

    # --- load ---
    def test_roundtrip_desktop_and_mail_entries(self):
        for kind, entries in (
            ("desktop", [{"from": "/a/b c.jpg", "to": "/a/Sorted/Images/b c.jpg"},
                         {"from": "/a/café ☕.png", "to": "/a/Sorted/Images/café ☕.png"}]),
            ("mail", [{"action": "label", "uid": 7, "folder": "INBOX", "label": "Bot/News",
                       "message_id": "<id1@example.com>"},
                      {"action": "trash", "uid": 10 ** 20, "folder": "INBOX",
                       "message_id": "", "to_folder": "[Gmail]/Trash"}]),
        ):
            with self.subTest(kind=kind):
                log = UndoLog(kind, self.root / ("rt-" + kind))
                for e in entries:
                    log.add(e)
                log.save()
                loaded = UndoLog.load(log.path)
                self.assertEqual(loaded.kind, kind)
                self.assertEqual(loaded.path, log.path)
                self.assertEqual(loaded.entries, entries)
                if kind == "mail":
                    self.assertIs(type(loaded.entries[0]["uid"]), int)

    def test_loaded_log_can_be_extended_and_saved(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.save()
        loaded = UndoLog.load(log.path)
        loaded.add({"from": "c", "to": "d"})
        loaded.save()
        self.assertEqual(len(UndoLog.load(log.path).entries), 2)

    def test_load_missing_file(self):
        with self.assertRaises(UndoError):
            UndoLog.load(self.root / "nope.json")

    def test_load_rejects_malformed_documents(self):
        good_entry = {"from": "a", "to": "b"}
        cases = {
            "empty": b"",
            "not json": b"not json at all",
            "truncated": b'{"version": 1, "kind": "desktop", "created": "2026-01-01T00:00:00", "entr',
            "trailing garbage": json.dumps(self.doc()).encode() + b" xx",
            "binary": b"\xff\xfe\x00\x01garbage\x80",
            "top-level list": b"[]",
            "top-level string": b'"text"',
            "top-level null": b"null",
            "top-level number": b"42",
            "empty object": b"{}",
            "no version": json.dumps(self.doc(version=KeyError)).encode(),
            "version 2": json.dumps(self.doc(version=2)).encode(),
            "version 0": json.dumps(self.doc(version=0)).encode(),
            "version string": json.dumps(self.doc(version="1")).encode(),
            "version null": json.dumps(self.doc(version=None)).encode(),
            "version true": json.dumps(self.doc(version=True)).encode(),
            "version list": json.dumps(self.doc(version=[1])).encode(),
            "no kind": json.dumps(self.doc(kind=KeyError)).encode(),
            "kind other": json.dumps(self.doc(kind="other")).encode(),
            "kind upper": json.dumps(self.doc(kind="DESKTOP")).encode(),
            "kind number": json.dumps(self.doc(kind=5)).encode(),
            "kind null": json.dumps(self.doc(kind=None)).encode(),
            "kind list": json.dumps(self.doc(kind=["desktop"])).encode(),
            "kind dict": json.dumps(self.doc(kind={"a": 1})).encode(),
            "no entries": json.dumps(self.doc(entries=KeyError)).encode(),
            "entries null": json.dumps(self.doc(entries=None)).encode(),
            "entries dict": json.dumps(self.doc(entries={})).encode(),
            "entries string": json.dumps(self.doc(entries="x")).encode(),
            "entries number": json.dumps(self.doc(entries=5)).encode(),
            "entry number": json.dumps(self.doc(entries=[good_entry, 1])).encode(),
            "entry string": json.dumps(self.doc(entries=["x"])).encode(),
            "entry null": json.dumps(self.doc(entries=[None])).encode(),
            "entry list": json.dumps(self.doc(entries=[[]])).encode(),
        }
        for label, data in cases.items():
            with self.subTest(case=label):
                path = self.write_raw(data, name="bad.json")
                with self.assertRaises(UndoError):
                    UndoLog.load(path)

    def test_load_valid_minimal_document(self):
        path = self.write_raw(json.dumps(self.doc(kind="mail")))
        loaded = UndoLog.load(path)
        self.assertEqual(loaded.kind, "mail")
        self.assertEqual(loaded.entries, [])

    def test_load_deeply_nested_json_is_an_undo_error(self):
        depth = 100000
        text = ('{"version": 1, "kind": "desktop", "created": "x", "entries": '
                + "[" * depth + "]" * depth + "}")
        with self.assertRaises(UndoError):
            UndoLog.load(self.write_raw(text))

    def test_load_deeply_nested_top_level_is_an_undo_error(self):
        depth = 100000
        with self.assertRaises(UndoError):
            UndoLog.load(self.write_raw("[" * depth + "]" * depth))

    def test_load_huge_integer_literal_never_raises_foreign_exception(self):
        text = ('{"version": 1, "kind": "mail", "created": "x", "entries": [{"uid": '
                + "9" * 5000 + "}]}")
        path = self.write_raw(text)
        try:
            loaded = UndoLog.load(path)
        except UndoError:
            return  # acceptable (Python 3.11+ refuses very long integers)
        self.assertEqual(len(loaded.entries), 1)

    def test_load_does_not_modify_the_file(self):
        log = UndoLog("desktop", self.dir)
        log.add({"from": "a", "to": "b"})
        log.save()
        before = log.path.read_bytes()
        UndoLog.load(log.path)
        self.assertEqual(log.path.read_bytes(), before)


# --------------------------------------------------------------------------
# A. rules.py
# --------------------------------------------------------------------------
class RulesTests(TempCase):
    NUMERIC = {
        "older_than_days": (1, 3650),
        "max_per_run": (1, 5000),
        "scan_limit": (1, 20000),
        "big_attachment_mb": (1, 1000),
        "recent_minutes": (0, 1440),
    }

    def load_obj(self, obj):
        return self.load_text(json.dumps(obj))

    def load_text(self, text):
        path = self.root / "rules.json"
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        return load_rules(path)

    def assertRejects(self, obj, field=None):
        with self.assertRaises(RulesError) as cm:
            self.load_obj(obj)
        if field:
            self.assertIn(field, str(cm.exception))

    # --- defaults ---
    def test_default_rules_equal_model_defaults(self):
        self.assertEqual(default_rules(), Rules())

    def test_default_rules_are_independent_copies(self):
        a, b = default_rules(), default_rules()
        a.protected_labels.append("X")
        a.allow_senders.append("x@example.com")
        a.label_rules.append({"label": "L", "from": "x@example.com"})
        a.desktop_categories["Images"].append("zzz")
        a.desktop_categories["New"] = ["qqq"]
        self.assertEqual(b, Rules())
        self.assertEqual(default_rules(), Rules())

    def test_load_none_gives_fresh_defaults(self):
        r = load_rules(None)
        self.assertEqual(r, default_rules())
        r.protected_labels.append("X")
        r.desktop_categories["Images"].append("zzz")
        self.assertEqual(load_rules(None), default_rules())

    def test_empty_object_gives_defaults(self):
        self.assertEqual(self.load_obj({}), default_rules())

    def test_returns_rules_instance(self):
        self.assertIsInstance(self.load_obj({"older_than_days": 30}), Rules)

    def test_full_valid_override(self):
        obj = {
            "scan_folder": "Archive 2026",
            "scan_limit": 500,
            "older_than_days": 30,
            "max_per_run": 50,
            "big_attachment_mb": 10,
            "label_prefix": "Tidy",
            "protected_labels": ["Keep", "Taxes"],
            "allow_senders": ["boss@example.com", "example.org"],
            "label_rules": [{"label": "Work", "from_domain": "example.com"}],
            "sorted_dir_name": "Tidied",
            "recent_minutes": 5,
        }
        r = self.load_obj(obj)
        for key, value in obj.items():
            self.assertEqual(getattr(r, key), value, key)
        # untouched fields keep their defaults
        self.assertEqual(r.desktop_categories, Rules().desktop_categories)

    def test_unknown_key_names_the_key(self):
        for key in ("bogus_key", "Older_Than_Days", "older-than-days", "", "ünknown"):
            with self.subTest(key=key):
                with self.assertRaises(RulesError) as cm:
                    self.load_obj({"older_than_days": 30, key: 1})
                self.assertIn(key, str(cm.exception))

    # --- numeric ranges ---
    def test_numeric_boundaries(self):
        for field, (lo, hi) in self.NUMERIC.items():
            for value in (lo, hi, (lo + hi) // 2):
                with self.subTest(field=field, value=value, ok=True):
                    self.assertEqual(getattr(self.load_obj({field: value}), field), value)
            for value in (lo - 1, hi + 1, -1, 10 ** 30):
                with self.subTest(field=field, value=value, ok=False):
                    self.assertRejects({field: value}, field)

    def test_numeric_wrong_types(self):
        for field in self.NUMERIC:
            for value in ("5", "", 5.5, 0.5, True, False, None, [5], {"a": 1}):
                with self.subTest(field=field, value=value):
                    self.assertRejects({field: value}, field)

    def test_numeric_special_floats_and_huge_literals(self):
        for field in self.NUMERIC:
            for text in ("Infinity", "-Infinity", "NaN", "1e999", "9" * 5000):
                with self.subTest(field=field, literal=text[:12]):
                    with self.assertRaises(RulesError):
                        self.load_text('{"%s": %s}' % (field, text))

    # --- string and list fields ---
    def test_string_fields_wrong_type(self):
        for field in ("scan_folder", "label_prefix", "sorted_dir_name"):
            for value in (5, None, True, [], {}, ["x"]):
                with self.subTest(field=field, value=value):
                    self.assertRejects({field: value}, field)

    def test_string_list_fields(self):
        for field in ("protected_labels", "allow_senders"):
            for value in ("text", 5, None, {}, True):
                with self.subTest(field=field, value=value, case="not a list"):
                    self.assertRejects({field: value}, field)
            for value in ([1], [None], [["a"]], ["ok", 5], [True]):
                with self.subTest(field=field, value=value, case="bad item"):
                    self.assertRejects({field: value}, field)
            self.assertEqual(getattr(self.load_obj({field: ["A", "b@example.com"]}), field),
                             ["A", "b@example.com"])
            self.assertEqual(getattr(self.load_obj({field: []}), field), [])

    # --- label_rules ---
    def test_label_rules_valid_entries(self):
        rules = [
            {"label": "Work", "from_domain": "example.com"},
            {"label": "Bob", "from": "bob@example.com"},
            {"label": "Sale", "subject_contains": "sale"},
            {"label": "News", "has_list_unsubscribe": True},
        ]
        self.assertEqual(self.load_obj({"label_rules": rules}).label_rules, rules)
        self.assertEqual(self.load_obj({"label_rules": []}).label_rules, [])

    def test_label_rules_not_a_list_of_dicts(self):
        for value in ({}, "x", None, 5, True, ["x"], [5], [None], [[]], [{"label": "A", "from": "a@example.com"}, 1]):
            with self.subTest(value=value):
                self.assertRejects({"label_rules": value}, "label_rules")

    def test_label_rules_label_must_be_non_empty_string(self):
        for label in ("", 5, None, ["A"], True, KeyError):
            with self.subTest(label=label):
                entry = {"from_domain": "example.com"}
                if label is not KeyError:
                    entry["label"] = label
                self.assertRejects({"label_rules": [entry]}, "label_rules")

    def test_label_rules_need_exactly_one_condition(self):
        bad = [
            {"label": "X"},
            {"label": "X", "from_domain": "example.com", "from": "a@example.com"},
            {"label": "X", "from_domain": "example.com", "subject_contains": "s"},
            {"label": "X", "from": "a@example.com", "has_list_unsubscribe": True},
            {"label": "X", "from_domain": "example.com", "from": "a@example.com",
             "subject_contains": "s", "has_list_unsubscribe": True},
        ]
        for entry in bad:
            with self.subTest(entry=entry):
                self.assertRejects({"label_rules": [entry]}, "label_rules")

    def test_label_rules_condition_strings_must_be_non_empty_strings(self):
        for key in ("from_domain", "from", "subject_contains"):
            for value in ("", 5, None, ["example.com"], True, {}):
                with self.subTest(key=key, value=value):
                    self.assertRejects({"label_rules": [{"label": "X", key: value}]}, "label_rules")

    def test_label_rules_has_list_unsubscribe_must_be_true(self):
        for value in (False, 1, 0, "true", "True", None, [True], {}):
            with self.subTest(value=value):
                self.assertRejects({"label_rules": [{"label": "X", "has_list_unsubscribe": value}]},
                                   "label_rules")

    def test_label_rules_one_bad_entry_rejects_the_whole_list(self):
        self.assertRejects({"label_rules": [{"label": "Ok", "from": "a@example.com"},
                                            {"label": "Bad"}]}, "label_rules")

    # --- desktop_categories ---
    def test_desktop_categories_lowercased(self):
        r = self.load_obj({"desktop_categories": {"Pics": ["JPG", "Png"], "Stuff": ["xyz"]}})
        self.assertEqual(r.desktop_categories["Pics"], ["jpg", "png"])
        self.assertEqual(r.desktop_categories["Stuff"], ["xyz"])
        self.assertEqual(set(r.desktop_categories["Pics"]) | set(r.desktop_categories["Stuff"]),
                         {"jpg", "png", "xyz"})

    def test_desktop_categories_wrong_shapes(self):
        for value in ([], "x", None, 5, True, [["A", ["x"]]]):
            with self.subTest(top=value):
                self.assertRejects({"desktop_categories": value}, "desktop_categories")
        for value in ("jpg", 5, None, {"a": 1}, True):
            with self.subTest(list=value):
                self.assertRejects({"desktop_categories": {"A": value}}, "desktop_categories")
        for ext in (5, None, ["x"], True, {}):
            with self.subTest(ext=ext):
                self.assertRejects({"desktop_categories": {"A": ["ok", ext]}}, "desktop_categories")

    def test_desktop_categories_bad_names(self):
        seps = ["/"] + ([os.sep] if os.sep != "/" else []) + ([os.altsep] if os.altsep else [])
        names = ["", "a/b", "/", "../x", "x/", "a/../b"] + ["a" + s + "b" for s in seps]
        for name in names:
            with self.subTest(name=name):
                with self.assertRaises(RulesError):
                    self.load_obj({"desktop_categories": {name: ["xyz"]}})

    def test_desktop_categories_extension_in_two_categories(self):
        for cats in ({"A": ["xyz"], "B": ["xyz"]},
                     {"A": ["XYZ"], "B": ["xyz"]},
                     {"A": ["Xyz", "abc"], "B": ["abc"]}):
            with self.subTest(cats=cats):
                with self.assertRaises(RulesError):
                    self.load_obj({"desktop_categories": cats})

    # --- sorted_dir_name ---
    def test_sorted_dir_name_valid(self):
        for name in ("Tidy", "Sorted Files", "sorted.d", "ünï", "Sorted2"):
            with self.subTest(name=name):
                self.assertEqual(self.load_obj({"sorted_dir_name": name}).sorted_dir_name, name)

    def test_sorted_dir_name_invalid(self):
        for name in ("", ".", "..", "a/b", "/", "../x", "x/", "a/../b", "./x"):
            with self.subTest(name=name):
                self.assertRejects({"sorted_dir_name": name}, "sorted_dir_name")

    # --- file level ---
    def test_not_a_json_object(self):
        for text in (b"", b"not json", b"[]", b'"x"', b"null", b"42", b"true", b'{"a": 1,}',
                     b"{'older_than_days': 5}", b"\xff\xfe\x00garbage", b'{"older_than_days": 5} x'):
            with self.subTest(text=text[:20]):
                with self.assertRaises(RulesError):
                    self.load_text(text)

    def test_load_does_not_modify_file(self):
        path = self.root / "rules.json"
        path.write_text('{"older_than_days": 30}', encoding="utf-8")
        before = path.read_bytes()
        load_rules(path)
        self.assertEqual(path.read_bytes(), before)

    def test_loads_do_not_share_state(self):
        a = self.load_obj({"protected_labels": ["A"]})
        b = self.load_obj({})
        a.protected_labels.append("B")
        self.assertEqual(b.protected_labels, [])


# --------------------------------------------------------------------------
# B. desktop_cleaner.py
# --------------------------------------------------------------------------
def snapshot(top):
    """Everything under `top` (without following links): type, bytes, mtime, link target."""
    out = {}
    top = str(top)
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, top)
            st = os.lstat(full)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(full))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir",)
            else:
                with open(full, "rb") as fh:
                    out[rel] = ("file", fh.read(), st.st_mtime_ns)
    return out


class DesktopCase(TempCase):
    OLD = 1_700_000_000.0
    # Planning also looks at st_ctime, which the test cannot set (it is the real creation/change
    # time of the temp file). The fixed clock must therefore be later than the real time of the test run.
    NOW = 2_000_000_000.0

    def setUp(self):
        super().setUp()
        self.home = self.use_fake_home()
        self.folder = self.home / "Desktop"
        self.folder.mkdir()
        self.undo_dir = self.root / "undo"

    def make(self, name, content=None, mtime=None, folder=None):
        p = (Path(folder) if folder is not None else self.folder) / name
        data = content if content is not None else "content of " + name
        p.write_bytes(data.encode("utf-8"))
        t = self.OLD if mtime is None else mtime
        os.utime(str(p), (t, t))
        return p

    def plan(self, rules=None, now=None, folder=None):
        return desktop_cleaner.plan_desktop(
            folder if folder is not None else self.folder,
            rules if rules is not None else Rules(),
            now=self.NOW if now is None else now,
        )

    def new_log(self):
        # Desktop logs are made through new_desktop_log (it records the folder).
        return desktop_cleaner.new_desktop_log(self.folder, self.undo_dir)

    def real_dst(self, *parts):
        return Path(os.path.realpath(str(self.folder))).joinpath(*parts)

    def planned_names(self, moves):
        return [m.src.name for m in moves]


class DefaultDesktopPathTests(DesktopCase):
    def test_honours_xdg_desktop_dir(self):
        target = self.root / "xdg-desk"
        with mock.patch.dict(os.environ, {"XDG_DESKTOP_DIR": str(target)}):
            result = desktop_cleaner.default_desktop_path()
        self.assertIsInstance(result, Path)
        self.assertEqual(result, target)

    @unittest.skipUnless(POSIX, "uses HOME")
    def test_falls_back_to_home_desktop(self):
        os.environ.pop("XDG_DESKTOP_DIR", None)
        self.assertEqual(desktop_cleaner.default_desktop_path(), self.home / "Desktop")


class CategorizeTests(unittest.TestCase):
    def test_default_categories(self):
        rules = Rules()
        cases = {
            "photo.jpg": "Images", "PHOTO.JPG": "Images", "Photo.JpEg": "Images",
            "report.pdf": "Documents", "Report.PDF": "Documents", "notes.TXT": "Documents",
            "data.csv": "Spreadsheets", "deck.pptx": "Presentations", "a.zip": "Archives",
            "a.7z": "Archives", "setup.dmg": "Installers", "song.mp3": "Audio",
            "clip.MP4": "Video", "script.py": "Code",
        }
        for name, cat in cases.items():
            with self.subTest(name=name):
                self.assertEqual(desktop_cleaner.categorize(name, rules), cat)

    def test_last_suffix_only(self):
        rules = Rules()
        self.assertEqual(desktop_cleaner.categorize("backup.tar.gz", rules), "Archives")
        self.assertEqual(desktop_cleaner.categorize("report.final.PDF", rules), "Documents")
        self.assertEqual(desktop_cleaner.categorize("photo.png.unknownext", rules), "Other")
        self.assertEqual(desktop_cleaner.categorize("x.zip.txt", rules), "Documents")

    def test_unknown_or_missing_extension_is_other(self):
        rules = Rules()
        for name in ("README", "weird.unknownext", "file.", "Makefile", "a b c", "ünï"):
            with self.subTest(name=name):
                self.assertEqual(desktop_cleaner.categorize(name, rules), "Other")

    def test_names_with_spaces_and_unicode(self):
        rules = Rules()
        self.assertEqual(desktop_cleaner.categorize("my holiday photo (1).JPG", rules), "Images")
        self.assertEqual(desktop_cleaner.categorize("café ☕.png", rules), "Images")
        self.assertEqual(desktop_cleaner.categorize("日本語.pdf", rules), "Documents")

    def test_uses_given_rules(self):
        rules = Rules(desktop_categories={"Pics": ["jpg"], "Things": ["xyz"]})
        self.assertEqual(desktop_cleaner.categorize("a.JPG", rules), "Pics")
        self.assertEqual(desktop_cleaner.categorize("a.xyz", rules), "Things")
        self.assertEqual(desktop_cleaner.categorize("a.pdf", rules), "Other")

    def test_empty_categories_everything_is_other(self):
        self.assertEqual(desktop_cleaner.categorize("a.jpg", Rules(desktop_categories={})), "Other")


class PlanDesktopTests(DesktopCase):
    PLANNED = {  # name -> category
        "photo.JPG": "Images",
        "My Report v2.final.PDF": "Documents",
        "café ☕.png": "Images",
        "README": "Other",
        "x.y.z.tar.gz": "Archives",
        "song.MP3": "Audio",
        "data.csv": "Spreadsheets",
        "weird.unknownext": "Other",
        "file.part.pdf": "Documents",   # last suffix is pdf, not .part
        "a~$b.docx": "Documents",       # "~$" is not at the start
        "my.app.txt": "Documents",      # .app is not the last suffix
        "tmp.txt": "Documents",
        "app": "Other",
        "url": "Other",
        "~doc.docx": "Documents",       # "~" alone is not a lock-file prefix
        "name  with  two  spaces.txt": "Documents",
    }
    SKIPPED_FILES = [
        ".hidden.jpg", ".DS_Store", "desktop.ini", "Thumbs.db", ".gitignore", "..double.txt",
        "x.app", "a.lnk", "b.desktop", "c.url", "d.webloc",
        "z.crdownload", "z.part", "z.download", "z.tmp", "z.partial",
        "~$Lock.docx", "~$", "~$nolockext",
    ]

    def build_mixed_folder(self):
        outside = self.home / "Documents"
        outside.mkdir()
        secret = outside / "secret.jpg"
        secret.write_text("outside data")
        for name in self.PLANNED:
            self.make(name)
        for name in self.SKIPPED_FILES:
            self.make(name)
        self.make("recent.pdf", mtime=self.NOW - 60)
        (self.folder / "Folder.jpg").mkdir()
        (self.folder / "Folder.jpg" / "inner.png").write_text("inner")
        (self.folder / "Bundle.app").mkdir()
        (self.folder / "Bundle.app" / "bin.txt").write_text("inner")
        (self.folder / "Sorted").mkdir()
        (self.folder / "Sorted" / "old.jpg").write_text("old")
        if POSIX:
            os.symlink(str(secret), str(self.folder / "link.jpg"))
            os.symlink(str(outside), str(self.folder / "dirlink"))
            os.symlink(str(self.root / "nonexistent-target"), str(self.folder / "dangling.jpg"))
            os.symlink("photo.JPG", str(self.folder / "filelink.txt"))
        return secret

    def test_basic_layout(self):
        for name in ("a.jpg", "b.pdf", "c.unknownext", "noext"):
            self.make(name)
        moves = self.plan()
        self.assertIsInstance(moves, list)
        by_name = {m.src.name: m for m in moves}
        self.assertEqual(set(by_name), {"a.jpg", "b.pdf", "c.unknownext", "noext"})
        for name, cat in (("a.jpg", "Images"), ("b.pdf", "Documents"),
                          ("c.unknownext", "Other"), ("noext", "Other")):
            m = by_name[name]
            self.assertIsInstance(m, Move)
            self.assertEqual(m.category, cat)
            self.assertEqual(Path(os.path.realpath(str(m.src))), self.real_dst(name))
            self.assertEqual(Path(os.path.realpath(str(m.dst))), self.real_dst("Sorted", cat, name))

    def test_empty_folder_plans_nothing(self):
        self.assertEqual(self.plan(), [])

    def test_planning_is_read_only(self):
        self.build_mixed_folder()
        before = snapshot(self.home)
        self.plan()
        self.plan()
        self.assertEqual(snapshot(self.home), before)

    def test_results_sorted_by_name_case_insensitively(self):
        names = ["b.txt", "A.txt", "c.txt", "B2.txt", "a2.txt", "Z.txt", "é.txt", "_x.txt", "1.txt"]
        for n in names:
            self.make(n)
        got = self.planned_names(self.plan())
        self.assertEqual(sorted(got, key=str.lower), got)
        self.assertEqual(sorted(got), sorted(names))

    def test_plan_is_stable_between_calls(self):
        for n in ("b.txt", "A.txt", "c.pdf"):
            self.make(n)
        self.assertEqual(self.plan(), self.plan())

    def test_mixed_folder_plans_exactly_the_movable_files(self):
        self.build_mixed_folder()
        moves = self.plan()
        self.assertEqual({m.src.name: m.category for m in moves}, self.PLANNED)

    def test_every_move_stays_inside_the_chosen_folder(self):
        self.build_mixed_folder()
        real = Path(os.path.realpath(str(self.folder)))
        for m in self.plan():
            self.assertEqual(Path(os.path.realpath(str(m.src))).parent, real)
            dst = Path(os.path.realpath(str(m.dst)))
            self.assertEqual(dst.parent.parent, real / "Sorted")
            self.assertEqual(dst.parent.name, m.category)

    def test_upper_case_skip_extensions(self):
        for name in ("E.LNK", "Z.PART", "Q.CRDOWNLOAD", "W.Url", "R.WEBLOC", "T.TMP", "Y.Partial",
                     "U.Download", "I.DESKTOP", "O.APP"):
            self.make(name)
        self.assertEqual(self.plan(), [])

    def test_directories_and_nested_files_are_never_planned(self):
        (self.folder / "Photos.jpg").mkdir()
        self.make("deep.jpg", folder=self.folder / "Photos.jpg")
        (self.folder / "sub").mkdir()
        self.make("nested.pdf", folder=self.folder / "sub")
        self.assertEqual(self.plan(), [])

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_symlinks_are_never_planned(self):
        outside = self.home / "Documents"
        outside.mkdir()
        target = outside / "t.jpg"
        target.write_text("x")
        os.symlink(str(target), str(self.folder / "a.jpg"))
        os.symlink(str(outside), str(self.folder / "b.pdf"))
        os.symlink(str(self.root / "missing"), str(self.folder / "c.png"))
        self.assertEqual(self.plan(), [])

    def test_recent_files_are_skipped(self):
        self.make("fresh.pdf", mtime=self.NOW - 5 * 60)
        self.make("justnow.pdf", mtime=self.NOW)
        self.make("older.pdf", mtime=self.NOW - 11 * 60)
        self.make("ancient.pdf", mtime=self.OLD)
        self.assertEqual(sorted(self.planned_names(self.plan())), ["ancient.pdf", "older.pdf"])

    def test_recent_minutes_setting_is_used(self):
        self.make("thirty.pdf", mtime=self.NOW - 30 * 60)
        self.make("ninety.pdf", mtime=self.NOW - 90 * 60)
        self.assertEqual(self.planned_names(self.plan(Rules(recent_minutes=60))), ["ninety.pdf"])
        self.assertEqual(sorted(self.planned_names(self.plan(Rules(recent_minutes=10)))),
                         ["ninety.pdf", "thirty.pdf"])
        self.assertEqual(sorted(self.planned_names(self.plan(Rules(recent_minutes=1440)))), [])

    def test_recent_minutes_zero_still_moves_old_files(self):
        self.make("old.pdf", mtime=self.NOW - 1000)
        self.assertEqual(self.planned_names(self.plan(Rules(recent_minutes=0))), ["old.pdf"])

    def test_default_now_is_the_current_time(self):
        # The files' real ctime is "now", so the clock the planner reads is moved a day ahead.
        clock = time.time() + 86400
        self.make("fresh.pdf", mtime=clock - 30)
        self.make("old.pdf", mtime=clock - 2 * 86400)
        with mock.patch("cleanup.desktop_cleaner.time.time", return_value=clock):
            moves = desktop_cleaner.plan_desktop(self.folder, Rules())
        self.assertEqual(self.planned_names(moves), ["old.pdf"])

    def test_existing_destination_gets_numbered_name(self):
        images = self.folder / "Sorted" / "Images"
        images.mkdir(parents=True)
        (images / "a.jpg").write_text("user file")
        (images / "a (1).jpg").write_text("user file 2")
        self.make("a.jpg")
        (m,) = self.plan()
        self.assertEqual(m.dst.name, "a (2).jpg")
        self.assertEqual(m.dst.parent.name, "Images")

    def test_numbering_goes_before_the_last_extension_only(self):
        cases = {
            "my.photo.v2.jpg": ("Images", "my.photo.v2 (1).jpg"),
            "Photo.JPG": ("Images", "Photo (1).JPG"),
            "README": ("Other", "README (1)"),
            "café ☕.png": ("Images", "café ☕ (1).png"),
            "with space.pdf": ("Documents", "with space (1).pdf"),
        }
        for name, (cat, expected) in cases.items():
            self.make(name)
            d = self.folder / "Sorted" / cat
            d.mkdir(parents=True, exist_ok=True)
            (d / name).write_text("existing")
        moves = {m.src.name: m for m in self.plan()}
        for name, (cat, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(moves[name].dst.name, expected)

    def test_existing_directory_at_destination_counts_as_taken(self):
        (self.folder / "Sorted" / "Images" / "a.jpg").mkdir(parents=True)
        self.make("a.jpg")
        (m,) = self.plan()
        self.assertEqual(m.dst.name, "a (1).jpg")

    def test_planned_names_never_collide_with_each_other_or_disk(self):
        images = self.folder / "Sorted" / "Images"
        images.mkdir(parents=True)
        (images / "a.jpg").write_text("user")
        (images / "a (1).jpg").write_text("user")
        for n in ("a.jpg", "a (1).jpg", "a (2).jpg", "a (1) (1).jpg"):
            self.make(n)
        moves = self.plan()
        self.assertEqual(len(moves), 4)
        dsts = [str(m.dst) for m in moves]
        self.assertEqual(len(set(dsts)), 4, dsts)
        for m in moves:
            self.assertFalse(os.path.lexists(str(m.dst)), m.dst)
            self.assertTrue(m.dst.name.endswith(".jpg"))
            self.assertEqual(m.dst.parent.name, "Images")

    def test_custom_sorted_dir_name_and_categories(self):
        rules = Rules(sorted_dir_name="Tidy", desktop_categories={"Pics": ["jpg"]})
        self.make("a.jpg")
        self.make("b.pdf")
        moves = {m.src.name: m for m in self.plan(rules)}
        self.assertEqual(Path(os.path.realpath(str(moves["a.jpg"].dst))),
                         self.real_dst("Tidy", "Pics", "a.jpg"))
        self.assertEqual(Path(os.path.realpath(str(moves["b.pdf"].dst))),
                         self.real_dst("Tidy", "Other", "b.pdf"))

    def test_move_dataclass_is_hashable_and_immutable(self):
        self.make("a.jpg")
        (m,) = self.plan()
        hash(m)
        with self.assertRaises(Exception):
            m.category = "x"

    # --- unsafe folders ---
    def test_unsafe_folders_raise_safety_error(self):
        self.make("a.jpg", folder=self.home)
        for folder in (self.home, self.root, Path(os.path.abspath(os.sep)),
                       self.root / "missing", self.home / "a.jpg",
                       self.folder / ".."):
            with self.subTest(folder=str(folder)):
                with self.assertRaises(SafetyError):
                    desktop_cleaner.plan_desktop(folder, Rules(), now=self.NOW)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_symlink_to_home_is_unsafe(self):
        link = self.root / "homelink"
        os.symlink(str(self.home), str(link))
        with self.assertRaises(SafetyError):
            desktop_cleaner.plan_desktop(link, Rules(), now=self.NOW)

    @unittest.skipUnless(POSIX, "symlinks need POSIX")
    def test_symlinked_folder_argument_plans_inside_the_target(self):
        link = self.root / "desklink"
        os.symlink(str(self.folder), str(link))
        self.make("a.jpg")
        (m,) = desktop_cleaner.plan_desktop(link, Rules(), now=self.NOW)
        self.assertEqual(Path(os.path.realpath(str(m.src))), self.real_dst("a.jpg"))
        self.assertEqual(Path(os.path.realpath(str(m.dst))), self.real_dst("Sorted", "Images", "a.jpg"))

    def test_relative_folder_argument(self):
        self.make("a.jpg")
        self.chdir(self.home)
        (m,) = desktop_cleaner.plan_desktop(Path("Desktop"), Rules(), now=self.NOW)
        self.assertEqual(Path(os.path.realpath(str(m.src))), self.real_dst("a.jpg"))

    def test_trailing_separator_folder_argument(self):
        self.make("a.jpg")
        moves = desktop_cleaner.plan_desktop(Path(str(self.folder) + os.sep), Rules(), now=self.NOW)
        self.assertEqual(self.planned_names(moves), ["a.jpg"])

    def test_relative_dot_in_home_is_unsafe(self):
        self.chdir(self.home)
        with self.assertRaises(SafetyError):
            desktop_cleaner.plan_desktop(Path("."), Rules(), now=self.NOW)


class ApplyMovesTests(DesktopCase):
    def apply(self, moves, log=None):
        log = log or self.new_log()
        return desktop_cleaner.apply_moves(moves, log), log

    def test_moves_files_and_reports_counts(self):
        for n in ("a.jpg", "b.pdf", "c"):
            self.make(n)
        moves = self.plan()
        result, log = self.apply(moves)
        self.assertIsInstance(result, ApplyResult)
        self.assertEqual((result.done, result.skipped, result.failed), (3, 0, []))
        for m in moves:
            self.assertFalse(os.path.lexists(str(m.src)))
            self.assertEqual(m.dst.read_text(encoding="utf-8"), "content of " + m.src.name)

    def test_empty_move_list(self):
        result, _ = self.apply([])
        self.assertEqual((result.done, result.skipped, result.failed), (0, 0, []))

    def test_saved_log_lists_exactly_the_moves(self):
        for n in ("a.jpg", "b.pdf"):
            self.make(n)
        moves = self.plan()
        _, log = self.apply(moves)
        saved = UndoLog.load(log.path)
        self.assertEqual(saved.kind, "desktop")
        pairs = sorted((e["from"], e["to"]) for e in saved.entries)
        self.assertEqual(pairs, sorted((str(m.src), str(m.dst)) for m in moves))
        for e in saved.entries:
            self.assertIsInstance(e["from"], str)
            self.assertIsInstance(e["to"], str)

    def test_log_is_saved_before_any_file_moves(self):
        for n in ("a.jpg", "b.pdf", "c.txt"):
            self.make(n)
        moves = self.plan()
        log = self.new_log()
        seen = []
        real_move = desktop_cleaner._exclusive_move  # files move through this, not shutil.move

        def spy(src, dst, *a, **k):
            if not seen:
                self.assertTrue(log.path.exists(), "log not on disk before the first move")
                on_disk = UndoLog.load(log.path)
                seen.append(len(on_disk.entries))
            return real_move(src, dst, *a, **k)

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=spy):
            desktop_cleaner.apply_moves(moves, log)
        self.assertEqual(seen, [3])

    def test_one_failure_is_recorded_and_the_rest_continue(self):
        for n in ("a.jpg", "bad.jpg", "c.jpg"):
            self.make(n)
        moves = self.plan()
        real_move = desktop_cleaner._exclusive_move  # files move through this, not shutil.move

        def flaky(src, dst, *a, **k):
            if os.fspath(src).endswith("bad.jpg"):
                raise OSError("simulated failure")
            return real_move(src, dst, *a, **k)

        log = self.new_log()
        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            result = desktop_cleaner.apply_moves(moves, log)
        self.assertEqual(result.done, 2)
        self.assertEqual(len(result.failed), 1)
        what, why = result.failed[0]
        self.assertIsInstance(what, str)
        self.assertIsInstance(why, str)
        self.assertTrue((self.folder / "bad.jpg").exists())
        saved = UndoLog.load(log.path)
        self.assertEqual(sorted(Path(e["from"]).name for e in saved.entries), ["a.jpg", "c.jpg"])

    def test_shutil_error_is_also_recorded(self):
        self.make("a.jpg")
        self.make("b.jpg")
        moves = self.plan()
        real_move = desktop_cleaner._exclusive_move  # files move through this, not shutil.move

        def flaky(src, dst, *a, **k):
            if os.fspath(src).endswith("a.jpg"):
                raise shutil.Error("simulated")
            return real_move(src, dst, *a, **k)

        with mock.patch.object(desktop_cleaner, "_exclusive_move", side_effect=flaky):
            result = desktop_cleaner.apply_moves(moves, self.new_log())
        self.assertEqual((result.done, len(result.failed)), (1, 1))

    def test_unusable_destination_folder_fails_every_file_without_raising(self):
        for n in ("a.jpg", "b.pdf"):
            self.make(n)
        moves = self.plan()
        (self.folder / "Sorted").write_text("I am a file, not a folder")
        result, log = self.apply(moves)
        self.assertEqual(result.done, 0)
        self.assertEqual(len(result.failed), 2)
        self.assertTrue((self.folder / "a.jpg").exists())
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertEqual((self.folder / "Sorted").read_text(), "I am a file, not a folder")
        self.assertEqual(UndoLog.load(log.path).entries, [])

    def test_source_that_vanished_is_skipped_not_logged(self):
        for n in ("a.jpg", "gone.jpg"):
            self.make(n)
        moves = self.plan()
        os.remove(str(self.folder / "gone.jpg"))
        result, log = self.apply(moves)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        saved = UndoLog.load(log.path)
        self.assertEqual([Path(e["from"]).name for e in saved.entries], ["a.jpg"])

    def test_destination_created_meanwhile_is_never_overwritten(self):
        self.make("a.jpg", content="new content")
        self.make("b.jpg")
        moves = self.plan()
        taken = [m for m in moves if m.src.name == "a.jpg"][0].dst
        taken.parent.mkdir(parents=True)
        taken.write_text("precious")
        result, log = self.apply(moves)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertEqual(taken.read_text(), "precious")
        self.assertEqual((self.folder / "a.jpg").read_text(), "new content")
        saved = UndoLog.load(log.path)
        self.assertEqual([Path(e["from"]).name for e in saved.entries], ["b.jpg"])

    def test_destination_directory_is_never_overwritten(self):
        self.make("a.jpg")
        (m,) = self.plan()
        m.dst.mkdir(parents=True)
        result, _ = self.apply([m])
        self.assertEqual((result.done, result.skipped), (0, 1))
        self.assertTrue(m.dst.is_dir())
        self.assertTrue(m.src.exists())

    def test_two_moves_to_one_destination_second_is_skipped(self):
        a = self.make("a.jpg", content="first")
        b = self.make("b.jpg", content="second")
        dst = self.folder / "Sorted" / "Images" / "same.jpg"
        moves = [Move(a, dst, "Images"), Move(b, dst, "Images")]
        result, log = self.apply(moves)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertEqual(dst.read_text(), "first")
        self.assertEqual(b.read_text(), "second")
        self.assertEqual(len(UndoLog.load(log.path).entries), 1)

    def test_same_source_twice_second_is_skipped(self):
        a = self.make("a.jpg")
        dst = self.folder / "Sorted" / "Images" / "a.jpg"
        dst2 = self.folder / "Sorted" / "Images" / "a (1).jpg"
        result, log = self.apply([Move(a, dst, "Images"), Move(a, dst2, "Images")])
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertFalse(dst2.exists())
        self.assertEqual(len(UndoLog.load(log.path).entries), 1)

    def test_apply_creates_nested_folders(self):
        self.make("a.jpg")
        (m,) = self.plan()
        self.assertFalse(m.dst.parent.exists())
        self.apply([m])
        self.assertTrue(m.dst.exists())

    def test_nothing_outside_the_folder_is_touched(self):
        outside = self.home / "Documents"
        outside.mkdir()
        (outside / "secret.jpg").write_text("keep")
        (self.home / "top.txt").write_text("keep too")
        self.make("a.jpg")
        self.make("b.pdf")
        if POSIX:
            os.symlink(str(outside / "secret.jpg"), str(self.folder / "link.jpg"))
            os.symlink(str(outside), str(self.folder / "dirlink"))
            os.symlink("../top.txt", str(self.folder / "toplink.txt"))
        before_outside = {k: v for k, v in snapshot(self.home).items()
                          if k != "Desktop" and not k.startswith("Desktop" + os.sep)}
        moves = self.plan()
        result, log = self.apply(moves)
        self.assertEqual(result.done, 2)
        desktop_cleaner.undo_run(UndoLog.load(log.path))
        after_outside = {k: v for k, v in snapshot(self.home).items()
                         if k != "Desktop" and not k.startswith("Desktop" + os.sep)}
        self.assertEqual(after_outside, before_outside)
        if POSIX:
            self.assertTrue(os.path.islink(str(self.folder / "link.jpg")))
            self.assertTrue(os.path.islink(str(self.folder / "dirlink")))
            self.assertTrue(os.path.islink(str(self.folder / "toplink.txt")))


class UndoRunTests(DesktopCase):
    def apply_all(self, rules=None):
        moves = self.plan(rules)
        log = self.new_log()
        result = desktop_cleaner.apply_moves(moves, log)
        return moves, result, UndoLog.load(log.path)

    def test_apply_then_undo_restores_the_exact_tree(self):
        pre = self.folder / "Sorted" / "Images"
        pre.mkdir(parents=True)
        (pre / "a.jpg").write_text("user content")
        (self.folder / "Sorted" / "Documents").mkdir()
        (self.folder / "Sorted" / "Documents" / "doc one.pdf").write_text("user doc")
        for n in ("a.jpg", "a (1).jpg", "my.photo.v2.JPG", "doc one.pdf", "café ☕.txt", "README",
                  "x.tar.gz", "UPPER.PNG", "song.mp3"):
            self.make(n)
        for n in (".hidden", "keep.part", "~$lock.docx", "x.lnk"):
            self.make(n)
        self.make("recent.pdf", mtime=self.NOW - 30)
        (self.folder / "Sub").mkdir()
        self.make("inner.jpg", folder=self.folder / "Sub")
        if POSIX:
            os.symlink("README", str(self.folder / "readme-link"))
        before = snapshot(self.folder)
        moves, result, log = self.apply_all()
        self.assertEqual(result.done, 9)
        self.assertEqual(result.failed, [])
        self.assertNotEqual(snapshot(self.folder), before)
        self.assertEqual((pre / "a.jpg").read_text(), "user content")
        self.assertEqual((self.folder / "Sorted" / "Documents" / "doc one.pdf").read_text(), "user doc")
        undone = desktop_cleaner.undo_run(log)
        self.assertEqual((undone.done, undone.skipped, undone.failed), (9, 0, []))
        self.assertEqual(snapshot(self.folder), before)

    def test_apply_then_undo_removes_everything_it_created(self):
        for n in ("a.jpg", "b.pdf", "c.zip", "d.xyz"):
            self.make(n)
        before = snapshot(self.folder)
        _, _, log = self.apply_all()
        self.assertTrue((self.folder / "Sorted").is_dir())
        desktop_cleaner.undo_run(log)
        self.assertFalse((self.folder / "Sorted").exists())
        self.assertEqual(snapshot(self.folder), before)

    def test_undo_with_custom_sorted_name_restores_files(self):
        rules = Rules(sorted_dir_name="Tidy")
        for n in ("a.jpg", "b.pdf"):
            self.make(n)
        before = {k: v for k, v in snapshot(self.folder).items()}
        _, result, log = self.apply_all(rules)
        self.assertEqual(result.done, 2)
        desktop_cleaner.undo_run(log)
        for rel, value in before.items():
            self.assertEqual(snapshot(self.folder)[rel], value)

    def test_undo_twice_is_harmless(self):
        for n in ("a.jpg", "b.pdf"):
            self.make(n)
        before = snapshot(self.folder)
        _, _, log = self.apply_all()
        first = desktop_cleaner.undo_run(log)
        self.assertEqual((first.done, first.skipped), (2, 0))
        # A log that was fully undone is refused instead of replayed (nothing changes).
        with self.assertRaises(UndoError):
            desktop_cleaner.undo_run(log)
        self.assertEqual(snapshot(self.folder), before)

    def test_missing_moved_file_is_skipped(self):
        for n in ("a.jpg", "b.pdf"):
            self.make(n)
        moves, _, log = self.apply_all()
        gone = [m for m in moves if m.src.name == "a.jpg"][0]
        os.remove(str(gone.dst))
        result = desktop_cleaner.undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 1, []))
        self.assertTrue((self.folder / "b.pdf").exists())
        self.assertFalse((self.folder / "a.jpg").exists())

    def test_occupied_original_is_never_overwritten(self):
        self.make("a.jpg", content="original")
        _, _, log = self.apply_all()
        self.make("a.jpg", content="newer file with the same name")
        result = desktop_cleaner.undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (1, 0, []))
        self.assertEqual((self.folder / "a.jpg").read_text(), "newer file with the same name")
        restored = [p for p in self.folder.iterdir() if p.is_file() and p.name != "a.jpg"]
        self.assertEqual(len(restored), 1)
        self.assertIn("(restored)", restored[0].name)
        self.assertTrue(restored[0].name.startswith("a"))
        self.assertEqual(restored[0].read_text(), "original")
        self.assertFalse((self.folder / "Sorted" / "Images" / "a.jpg").exists())

    def test_second_restore_gets_numbered_name(self):
        # Two log entries want to go back to the same occupied original path.
        orig = self.make("a.jpg", content="occupant")
        d1 = self.folder / "Sorted" / "Images"
        d2 = self.folder / "Sorted" / "Documents"
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)
        (d1 / "a.jpg").write_text("one")
        (d2 / "a.jpg").write_text("two")
        log = self.new_log()
        for current in (d1 / "a.jpg", d2 / "a.jpg"):  # entries carry size and mtime_ns
            info = current.stat()
            log.add({"from": str(orig), "to": str(current), "size": info.st_size, "mtime_ns": info.st_mtime_ns})
        result = desktop_cleaner.undo_run(log)
        self.assertEqual((result.done, result.skipped, result.failed), (2, 0, []))
        self.assertEqual(orig.read_text(), "occupant")
        others = {p.name: p.read_text() for p in self.folder.iterdir() if p.is_file() and p != orig}
        self.assertEqual(sorted(others.values()), ["one", "two"])
        names = sorted(others)
        self.assertEqual(len([n for n in names if "(restored)" in n]), 1, names)
        self.assertEqual(len([n for n in names if "(restored 2)" in n]), 1, names)

    def test_user_files_in_category_folder_keep_the_folder(self):
        self.make("a.jpg")
        _, _, log = self.apply_all()
        (self.folder / "Sorted" / "Images" / "user-added.jpg").write_text("mine")
        desktop_cleaner.undo_run(log)
        self.assertEqual((self.folder / "Sorted" / "Images" / "user-added.jpg").read_text(), "mine")
        self.assertTrue((self.folder / "a.jpg").exists())

    def test_sorted_folder_with_other_content_is_kept(self):
        self.make("a.jpg")
        self.make("b.pdf")
        _, _, log = self.apply_all()
        (self.folder / "Sorted" / "keep.txt").write_text("mine")
        desktop_cleaner.undo_run(log)
        self.assertEqual((self.folder / "Sorted" / "keep.txt").read_text(), "mine")
        self.assertFalse((self.folder / "Sorted" / "Images").exists())
        self.assertFalse((self.folder / "Sorted" / "Documents").exists())

    def test_unrelated_empty_folder_inside_sorted_is_kept(self):
        self.make("a.jpg")
        (self.folder / "Sorted" / "Unrelated").mkdir(parents=True)
        _, _, log = self.apply_all()
        desktop_cleaner.undo_run(log)
        self.assertTrue((self.folder / "Sorted" / "Unrelated").is_dir())
        self.assertFalse((self.folder / "Sorted" / "Images").exists())

    def test_empty_folders_outside_sorted_are_never_removed(self):
        docs = self.folder / "Docs"
        docs.mkdir()
        moved = docs / "x.jpg"
        moved.write_text("data")
        log = self.new_log()
        info = moved.stat()
        log.add({"from": str(self.folder / "x.jpg"), "to": str(moved), "size": info.st_size,
                 "mtime_ns": info.st_mtime_ns})
        # An entry that is not <folder>/<Sorted>/<Category>/<name> is refused outright:
        # nothing is moved or tidied.
        with self.assertRaises(UndoError):
            desktop_cleaner.undo_run(log)
        self.assertFalse((self.folder / "x.jpg").exists())
        self.assertTrue(moved.exists())
        self.assertTrue(docs.is_dir())

    def test_undoing_an_older_run_keeps_files_of_a_newer_run(self):
        self.make("a.jpg")
        _, _, log1 = self.apply_all()
        self.make("b.jpg")
        _, _, log2 = self.apply_all()
        desktop_cleaner.undo_run(log1)
        self.assertTrue((self.folder / "a.jpg").exists())
        self.assertTrue((self.folder / "Sorted" / "Images" / "b.jpg").exists())
        desktop_cleaner.undo_run(log2)
        self.assertTrue((self.folder / "b.jpg").exists())
        self.assertFalse((self.folder / "Sorted").exists())

    def test_undo_touches_only_files_named_in_the_log(self):
        self.make("a.jpg")
        _, _, log = self.apply_all()
        other = self.make("unrelated.jpg", content="stay")
        (self.folder / "Sorted" / "Images" / "other.jpg").write_text("other")
        stray = self.home / "outside.txt"
        stray.write_text("outside")
        desktop_cleaner.undo_run(log)
        self.assertEqual(other.read_text(), "stay")
        self.assertEqual((self.folder / "Sorted" / "Images" / "other.jpg").read_text(), "other")
        self.assertEqual(stray.read_text(), "outside")

    def test_undo_of_empty_log(self):
        result = desktop_cleaner.undo_run(self.new_log())
        self.assertEqual((result.done, result.skipped, result.failed), (0, 0, []))


if __name__ == "__main__":
    unittest.main()
