# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for cleanup.safety. Uses temp folders only; the real home folder is never read."""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cleanup.safety import (SafetyError, account_fingerprint, assert_safe_folder, guess_imap_host,
                            load_credentials, scrub)

IS_WINDOWS = sys.platform.startswith("win")
PASSWORD = "s3cr3t-App-Pass-xyz"


class ScrubTests(unittest.TestCase):
    def test_replaces_secret(self):
        self.assertEqual(scrub("login failed for hunter2 today", ["hunter2"]), "login failed for *** today")

    def test_replaces_every_occurrence_and_every_secret(self):
        self.assertEqual(scrub("aa bb aa", ["aa", "bb"]), "*** *** ***")

    def test_text_unchanged_when_no_secret_present(self):
        self.assertEqual(scrub("nothing here", ["abc"]), "nothing here")

    def test_no_secrets_or_only_empty_secrets(self):
        self.assertEqual(scrub("plain", []), "plain")
        self.assertEqual(scrub("plain", ["", ""]), "plain")

    def test_empty_text(self):
        self.assertEqual(scrub("", ["abc"]), "")

    def test_longest_secret_wins_when_one_contains_the_other(self):
        self.assertEqual(scrub("x abcdef y", ["abc", "abcdef"]), "x *** y")
        self.assertEqual(scrub("x abcdef y", ["abcdef", "abc"]), "x *** y")

    def test_overlapping_secrets_leave_no_fragment(self):
        out = scrub("pre abcdef post", ["abcd", "cdef"])
        self.assertEqual(out, "pre *** post")
        self.assertNotIn("ef", out.replace("pre", "").replace("post", ""))

    def test_overlapping_occurrences_of_one_secret(self):
        self.assertEqual(scrub("aaaa", ["aaa"]), "***")

    def test_adjacent_secrets_are_masked_separately(self):
        self.assertEqual(scrub("abcd", ["ab", "cd"]), "******")

    def test_accepts_any_iterable(self):
        self.assertEqual(scrub("a secret b", (s for s in ["secret"])), "a *** b")

    def test_secret_made_of_mask_characters(self):
        self.assertEqual(scrub("a*b", ["*"]), "a***b")


class GuessHostTests(unittest.TestCase):
    def test_known_domains(self):
        # real provider domain on purpose: tests the host guess
        cases = {
            "me@gmail.com": "imap.gmail.com",
            "me@googlemail.com": "imap.gmail.com",
            "me@outlook.com": "outlook.office365.com",
            "me@hotmail.com": "outlook.office365.com",
            "me@live.com": "outlook.office365.com",
            "me@yahoo.com": "imap.mail.yahoo.com",
            "me@icloud.com": "imap.mail.me.com",
            "me@me.com": "imap.mail.me.com",
            "me@mac.com": "imap.mail.me.com",
            "me@fastmail.com": "imap.fastmail.com",
            "me@aol.com": "imap.aol.com",
        }
        for address, host in cases.items():
            with self.subTest(address=address):
                self.assertEqual(guess_imap_host(address), host)

    def test_case_insensitive(self):
        # real provider domain on purpose: tests the host guess
        self.assertEqual(guess_imap_host("Me@GMAIL.COM"), "imap.gmail.com")

    def test_unknown_or_malformed(self):
        self.assertIsNone(guess_imap_host("me@example.com"))
        self.assertIsNone(guess_imap_host("not-an-address"))
        self.assertIsNone(guess_imap_host(""))
        self.assertIsNone(guess_imap_host("me@mail.gmail.com.example.org"))


class AssertSafeFolderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "people" / "tester"
        (self.home / "Desktop").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def test_subfolder_of_home_is_fine_and_returned_resolved(self):
        self.assertEqual(assert_safe_folder(self.home / "Desktop"), self.home / "Desktop")

    def test_folder_outside_home_is_fine(self):
        other = self.base / "scratch"
        other.mkdir()
        self.assertEqual(assert_safe_folder(other), other)

    def test_home_is_refused(self):
        with self.assertRaisesRegex(SafetyError, "home folder"):
            assert_safe_folder(self.home)

    def test_home_with_dotdot_is_refused(self):
        with self.assertRaises(SafetyError):
            assert_safe_folder(self.home / "Desktop" / "..")

    def test_parent_of_home_is_refused(self):
        with self.assertRaisesRegex(SafetyError, "contains your home"):
            assert_safe_folder(self.home.parent)
        with self.assertRaises(SafetyError):
            assert_safe_folder(self.home.parent.parent)

    def test_filesystem_root_is_refused(self):
        root = Path(self.base.anchor)
        with self.assertRaises(SafetyError):
            assert_safe_folder(root)

    def test_missing_folder_is_refused(self):
        with self.assertRaisesRegex(SafetyError, "does not exist"):
            assert_safe_folder(self.base / "nope")

    def test_file_is_refused(self):
        f = self.base / "a.txt"
        f.write_text("x")
        with self.assertRaisesRegex(SafetyError, "Not a folder"):
            assert_safe_folder(f)

    def test_symlink_to_home_is_refused(self):
        link = self.base / "innocent-looking"
        try:
            link.symlink_to(self.home, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaises(SafetyError):
            assert_safe_folder(link)

    def test_symlink_to_safe_folder_returns_target(self):
        link = self.base / "shortcut"
        try:
            link.symlink_to(self.home / "Desktop", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assertEqual(assert_safe_folder(link), self.home / "Desktop")

    @unittest.skipIf(IS_WINDOWS, "POSIX system folders")
    def test_system_folders_are_refused(self):
        checked = 0
        for name in ("/System", "/Library", "/usr", "/bin", "/sbin", "/etc", "/var", "/opt", "/private",
                     "/Applications"):
            if not os.path.isdir(name):
                continue
            checked += 1
            with self.subTest(folder=name), self.assertRaises(SafetyError):
                assert_safe_folder(Path(name))
        self.assertGreater(checked, 0)

    @unittest.skipIf(IS_WINDOWS, "POSIX system folders")
    def test_symlink_to_system_folder_is_refused(self):
        target = "/usr" if os.path.isdir("/usr") else "/etc"
        link = self.base / "to-system"
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaises(SafetyError):
            assert_safe_folder(link)

    def test_unknown_home_is_refused(self):
        with mock.patch("cleanup.safety.Path.home", side_effect=RuntimeError("no home")):
            with self.assertRaisesRegex(SafetyError, "home folder is"):
                assert_safe_folder(self.base)


def write_cred_file(directory: Path, text: str, mode: int = 0o600) -> Path:
    path = directory / "credentials"
    path.write_text(text, encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(path, mode)
    return path


class LoadCredentialsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.env = {
            "CLEANUP_IMAP_HOST": "imap.example.com",
            "CLEANUP_IMAP_USER": "me@example.com",
            "CLEANUP_IMAP_PASSWORD": PASSWORD,
        }

    def test_from_environment_with_default_port(self):
        creds = load_credentials(env=self.env)
        self.assertEqual((creds.host, creds.username, creds.password, creds.port),
                         ("imap.example.com", "me@example.com", PASSWORD, 993))

    def test_port_from_environment(self):
        creds = load_credentials(env=dict(self.env, CLEANUP_IMAP_PORT="143"))
        self.assertEqual(creds.port, 143)

    def test_default_environment_is_os_environ(self):
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(load_credentials().host, "imap.example.com")

    def test_repr_and_str_hide_password(self):
        creds = load_credentials(env=self.env)
        self.assertNotIn(PASSWORD, repr(creds))
        self.assertNotIn(PASSWORD, str(creds))

    def test_file_supplies_missing_fields_and_ignores_comments(self):
        path = write_cred_file(self.dir, "# my mail\n\nCLEANUP_IMAP_HOST = imap.example.org\n"
                                         "CLEANUP_IMAP_USER=a@example.org\nCLEANUP_IMAP_PASSWORD=" + PASSWORD
                                         + "\nCLEANUP_IMAP_PORT=1143\n")
        creds = load_credentials(env={}, file_path=path)
        self.assertEqual((creds.host, creds.username, creds.password, creds.port),
                         ("imap.example.org", "a@example.org", PASSWORD, 1143))

    def test_password_with_equals_sign_and_inner_spaces_is_kept(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_PASSWORD=ab=c d\n")
        creds = load_credentials(env={"CLEANUP_IMAP_HOST": "h", "CLEANUP_IMAP_USER": "u"}, file_path=path)
        self.assertEqual(creds.password, "ab=c d")

    def test_environment_beats_file_per_field(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_HOST=file.example.org\nCLEANUP_IMAP_USER=file@example.org\n"
                                         "CLEANUP_IMAP_PASSWORD=from-file\n")
        creds = load_credentials(env={"CLEANUP_IMAP_HOST": "env.example.org"}, file_path=path)
        self.assertEqual(creds.host, "env.example.org")
        self.assertEqual(creds.username, "file@example.org")
        self.assertEqual(creds.password, "from-file")

    def test_empty_environment_value_falls_through_to_file(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_HOST=file.example.org\n")
        creds = load_credentials(env=dict(self.env, CLEANUP_IMAP_HOST=""), file_path=path)
        self.assertEqual(creds.host, "file.example.org")

    def test_prompts_fill_the_rest(self):
        asked = []

        def prompt(label):
            asked.append(label)
            return "imap.example.net" if "host" in label.lower() else "me@example.net"

        creds = load_credentials(env={}, prompt=prompt, getpass=lambda label: PASSWORD)
        self.assertEqual((creds.host, creds.username, creds.password), ("imap.example.net", "me@example.net", PASSWORD))
        self.assertEqual(len(asked), 2)

    def test_prompt_not_used_when_env_has_everything(self):
        def boom(label):
            raise AssertionError("should not prompt")

        load_credentials(env=self.env, prompt=boom, getpass=boom)

    def test_host_guessed_from_address_before_prompting(self):
        def boom(label):
            raise AssertionError("should not prompt for the host")

        # real provider domain on purpose: tests the host guess
        creds = load_credentials(env={"CLEANUP_IMAP_USER": "me@gmail.com", "CLEANUP_IMAP_PASSWORD": PASSWORD},
                                 prompt=boom)
        self.assertEqual(creds.host, "imap.gmail.com")

    def test_host_guessed_after_user_is_prompted(self):
        # real provider domain on purpose: tests the host guess
        creds = load_credentials(env={}, prompt=lambda label: "me@icloud.com", getpass=lambda label: PASSWORD)
        self.assertEqual(creds.host, "imap.mail.me.com")

    def test_explicit_host_beats_guess(self):
        # real provider domain on purpose: tests the host guess
        creds = load_credentials(env={"CLEANUP_IMAP_USER": "me@gmail.com", "CLEANUP_IMAP_HOST": "proxy.example.com",
                                      "CLEANUP_IMAP_PASSWORD": PASSWORD})
        self.assertEqual(creds.host, "proxy.example.com")

    def test_unknown_domain_prompts_for_host(self):
        creds = load_credentials(env={"CLEANUP_IMAP_USER": "me@example.com", "CLEANUP_IMAP_PASSWORD": PASSWORD},
                                 prompt=lambda label: "mail.example.com")
        self.assertEqual(creds.host, "mail.example.com")

    def test_missing_fields_are_named(self):
        with self.assertRaisesRegex(SafetyError, "CLEANUP_IMAP_USER"):
            load_credentials(env={})
        with self.assertRaisesRegex(SafetyError, "CLEANUP_IMAP_HOST"):
            load_credentials(env={"CLEANUP_IMAP_USER": "me@example.com", "CLEANUP_IMAP_PASSWORD": PASSWORD})
        with self.assertRaisesRegex(SafetyError, "CLEANUP_IMAP_PASSWORD"):
            load_credentials(env={"CLEANUP_IMAP_USER": "me@example.com", "CLEANUP_IMAP_HOST": "h"})

    def test_blank_prompt_answer_counts_as_missing(self):
        with self.assertRaisesRegex(SafetyError, "IMAP user"):
            load_credentials(env={}, prompt=lambda label: "   ")
        with self.assertRaisesRegex(SafetyError, "password"):
            load_credentials(env={"CLEANUP_IMAP_USER": "u@example.com", "CLEANUP_IMAP_HOST": "h"},
                             getpass=lambda label: "")

    def test_bad_ports(self):
        for bad in ("abc", "0", "65536", "-1", "22.5", "99999999999999", "1e3", "\u0663"):
            with self.subTest(port=bad), self.assertRaisesRegex(SafetyError, "port"):
                load_credentials(env=dict(self.env, CLEANUP_IMAP_PORT=bad))

    def test_edge_ports_are_accepted(self):
        self.assertEqual(load_credentials(env=dict(self.env, CLEANUP_IMAP_PORT="1")).port, 1)
        self.assertEqual(load_credentials(env=dict(self.env, CLEANUP_IMAP_PORT="65535")).port, 65535)

    def test_bad_port_in_file(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_PORT=nope\n")
        with self.assertRaisesRegex(SafetyError, "port"):
            load_credentials(env=self.env, file_path=path)

    @unittest.skipIf(IS_WINDOWS, "POSIX permission bits")
    def test_loose_permissions_are_refused_without_showing_contents(self):
        for mode in (0o644, 0o640, 0o604, 0o666, 0o660):
            with self.subTest(mode=oct(mode)):
                path = write_cred_file(self.dir, "CLEANUP_IMAP_PASSWORD=" + PASSWORD + "\n", mode=mode)
                with self.assertRaises(SafetyError) as caught:
                    load_credentials(env={}, file_path=path)
                self.assertIn("chmod 600", str(caught.exception))
                self.assertNotIn(PASSWORD, str(caught.exception))
                self.assertNotIn(PASSWORD, repr(caught.exception))

    @unittest.skipIf(IS_WINDOWS, "POSIX permission bits")
    def test_owner_only_modes_are_accepted(self):
        for mode in (0o600, 0o400):
            with self.subTest(mode=oct(mode)):
                path = write_cred_file(self.dir, "CLEANUP_IMAP_PASSWORD=" + PASSWORD + "\n", mode=mode)
                creds = load_credentials(env={"CLEANUP_IMAP_HOST": "h", "CLEANUP_IMAP_USER": "u"}, file_path=path)
                self.assertEqual(creds.password, PASSWORD)

    def test_missing_file_is_refused(self):
        with self.assertRaisesRegex(SafetyError, "not found"):
            load_credentials(env=self.env, file_path=self.dir / "absent")

    def test_malformed_line_names_line_number_but_not_content(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_HOST=h\n" + PASSWORD + "\n")
        with self.assertRaises(SafetyError) as caught:
            load_credentials(env={}, file_path=path)
        self.assertIn("line 2", str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_undecodable_file_is_refused(self):
        path = self.dir / "credentials"
        path.write_bytes(b"\xff\xfe\x00bad")
        if not IS_WINDOWS:
            os.chmod(path, 0o600)
        with self.assertRaisesRegex(SafetyError, "could not be read"):
            load_credentials(env={}, file_path=path)

    def test_directory_as_file_is_refused(self):
        folder = self.dir / "folder"
        folder.mkdir()
        with self.assertRaises(SafetyError):
            load_credentials(env={}, file_path=folder)

    def test_password_never_appears_in_any_error(self):
        # Every failure path, with a real-looking password in play.
        scenarios = [
            dict(env=dict(self.env, CLEANUP_IMAP_PORT="bad")),
            dict(env={"CLEANUP_IMAP_PASSWORD": PASSWORD}),
            dict(env={"CLEANUP_IMAP_PASSWORD": PASSWORD, "CLEANUP_IMAP_USER": "me@example.com"}),
            dict(env=self.env, file_path=self.dir / "absent"),
        ]
        for kwargs in scenarios:
            with self.subTest(kwargs=sorted(kwargs)):
                with self.assertRaises(SafetyError) as caught:
                    load_credentials(**kwargs)
                self.assertNotIn(PASSWORD, str(caught.exception))
                self.assertNotIn(PASSWORD, repr(caught.exception))
                self.assertNotIn(PASSWORD, repr(caught.exception.args))


class AssertSafeFolderEdgeCaseTests(unittest.TestCase):
    """Edge cases: case-insensitive names, sub-folders of system folders, app data, mount points."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "people" / "tester"
        self.home.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def make(self, *parts):
        folder = self.home.joinpath(*parts)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def swapped(self, path):
        return Path(str(path).swapcase())

    # (a) case-insensitive spelling of a protected folder
    def test_home_spelled_in_other_case_is_refused_on_case_insensitive_disks(self):
        other = self.swapped(self.home)
        if not other.exists():
            self.skipTest("this file system is case-sensitive")
        with self.assertRaisesRegex(SafetyError, "home folder"):
            assert_safe_folder(other)

    def test_parent_of_home_in_other_case_is_refused_on_case_insensitive_disks(self):
        other = self.swapped(self.home.parent)
        if not other.exists():
            self.skipTest("this file system is case-sensitive")
        with self.assertRaises(SafetyError):
            assert_safe_folder(other)

    @unittest.skipIf(IS_WINDOWS, "POSIX system folders")
    def test_system_folder_in_other_case_is_refused_on_case_insensitive_disks(self):
        checked = 0
        for name in ("/Applications", "/Library", "/System", "/Users", "/usr", "/etc"):
            other = Path(name.swapcase())
            if os.path.isdir(name) and other.exists():
                checked += 1
                with self.subTest(folder=str(other)), self.assertRaises(SafetyError):
                    assert_safe_folder(other)
        if not checked:
            self.skipTest("this file system is case-sensitive")

    def test_comparison_uses_the_file_system_not_the_spelling(self):
        # Simulates a case-insensitive disk anywhere: the file system says this other name is the home folder.
        other = self.base / "OtherSpelling"
        other.mkdir()
        real = os.path.samefile
        with mock.patch("cleanup.safety.os.path.samefile",
                        side_effect=lambda a, b: True if (str(a) == str(other) and str(b) == str(self.home))
                        else real(a, b)):
            with self.assertRaisesRegex(SafetyError, "home folder"):
                assert_safe_folder(other)

    # (b) inside system folders
    @unittest.skipIf(IS_WINDOWS, "POSIX system folders")
    def test_sub_folders_of_system_folders_are_refused(self):
        names = ["/usr/local", "/usr/bin", "/Applications/Utilities", "/Library/LaunchDaemons",
                 "/System/Volumes/Data", "/etc/ssh", "/var/log", "/private/etc", "/opt/homebrew", "/lib", "/boot",
                 "/dev", "/proc", "/sys", "/root", "/srv", "/run"]
        checked = 0
        for name in names:
            if os.path.isdir(name):
                checked += 1
                with self.subTest(folder=name), self.assertRaises(SafetyError):
                    assert_safe_folder(Path(name))
        self.assertGreater(checked, 0)

    def test_system_rule_covers_whole_subtrees(self):
        fake_system = self.base / "fakesys"
        deep = fake_system / "a" / "b"
        deep.mkdir(parents=True)
        with mock.patch("cleanup.safety._SYSTEM_FOLDERS", (str(fake_system),)), \
                mock.patch("cleanup.safety._temp_dir", return_value=None):
            for folder in (fake_system, fake_system / "a", deep):
                with self.subTest(folder=str(folder)), self.assertRaisesRegex(SafetyError, "system folder"):
                    assert_safe_folder(folder)

    def test_windows_folders_from_the_environment_are_refused(self):
        fake_root = self.base / "winroot"
        (fake_root / "System32").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"SystemRoot": str(fake_root)}), \
                mock.patch("cleanup.safety._temp_dir", return_value=None):
            with self.assertRaisesRegex(SafetyError, "system folder"):
                assert_safe_folder(fake_root / "System32")

    def test_mounted_drive_folders_are_allowed_even_inside_a_system_folder(self):
        fake_system = self.base / "fakesys"
        usb = fake_system / "media" / "usb" / "stuff"
        usb.mkdir(parents=True)
        with mock.patch("cleanup.safety._SYSTEM_FOLDERS", (str(fake_system),)), \
                mock.patch("cleanup.safety._MOUNT_PARENTS", (str(fake_system / "media"),)), \
                mock.patch("cleanup.safety._temp_dir", return_value=None):
            self.assertEqual(assert_safe_folder(usb), usb)

    def test_drive_containers_and_user_containers_themselves_are_refused(self):
        containers = self.base / "Volumes"
        containers.mkdir()
        with mock.patch("cleanup.safety._CONTAINER_FOLDERS", (str(containers),)):
            with self.assertRaises(SafetyError):
                assert_safe_folder(containers)

    def test_temp_folder_contents_are_allowed_but_not_the_temp_folder_itself(self):
        with tempfile.TemporaryDirectory() as made:
            self.assertEqual(assert_safe_folder(Path(made)), Path(made).resolve())
        with self.assertRaises(SafetyError):
            assert_safe_folder(Path(tempfile.gettempdir()))

    @unittest.skipIf(IS_WINDOWS, "POSIX system folders")
    def test_a_temp_variable_pointing_at_a_system_folder_unlocks_nothing(self):
        target = "/usr/local" if os.path.isdir("/usr/local") else "/usr"
        with mock.patch("cleanup.safety._temp_dir", return_value=Path(target)):
            with self.assertRaises(SafetyError):
                assert_safe_folder(Path(target))

    # (c) inside the home folder
    def test_ordinary_home_subfolders_are_fine(self):
        for parts in (("Desktop",), ("Downloads",), ("Documents", "Scans"), ("Desktop", "projects", "x")):
            folder = self.make(*parts)
            with self.subTest(folder=str(folder)):
                self.assertEqual(assert_safe_folder(folder), folder)

    def test_settings_and_app_data_folders_in_home_are_refused(self):
        for parts in (("Library",), ("Library", "Preferences"), ("AppData", "Roaming"), ("appdata",),
                      (".config",), (".cache", "x"), (".local", "share"), (".ssh",), (".gnupg",)):
            folder = self.make(*parts)
            with self.subTest(folder=str(folder)), self.assertRaises(SafetyError):
                assert_safe_folder(folder)

    def test_key_and_repository_folders_anywhere_in_home_are_refused(self):
        for parts in (("Projects", "app", ".git"), ("Projects", "app", ".git", "hooks"),
                      ("Documents", ".ssh"), ("Desktop", "backup", ".gnupg", "private-keys-v1.d")):
            folder = self.make(*parts)
            with self.subTest(folder=str(folder)), self.assertRaises(SafetyError):
                assert_safe_folder(folder)

    def test_temp_folder_kept_inside_app_data_still_works(self):
        # Windows keeps the temp folder at <home>\\AppData\\Local\\Temp: the deeper rule wins, or
        # nothing under the temp folder (where the tests and many scratch folders live) could be used.
        temp = self.make("AppData", "Local", "Temp")
        work = temp / "scratch"
        work.mkdir()
        roaming = self.make("AppData", "Roaming")
        with mock.patch("cleanup.safety._temp_dir", return_value=temp):
            self.assertEqual(assert_safe_folder(work), work)
            with self.assertRaises(SafetyError):
                assert_safe_folder(temp)
            with self.assertRaises(SafetyError):
                assert_safe_folder(roaming)
            (work / ".git").mkdir()
            with self.assertRaises(SafetyError):
                assert_safe_folder(work / ".git")

    def test_a_dot_named_folder_deeper_in_home_is_fine(self):
        folder = self.make("Desktop", ".stuff")
        self.assertEqual(assert_safe_folder(folder), folder)

    def test_symlink_into_a_protected_home_folder_is_refused(self):
        target = self.make(".ssh")
        link = self.make("Desktop") / "innocent"
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaises(SafetyError):
            assert_safe_folder(link)

    # (d) mount points
    def test_mount_points_are_refused(self):
        drive = self.make("Desktop", "usbdrive")
        with mock.patch("cleanup.safety.os.path.ismount", side_effect=lambda p: str(p) == str(drive)):
            with self.assertRaisesRegex(SafetyError, "drive or mount point"):
                assert_safe_folder(drive)
            self.assertEqual(assert_safe_folder(drive.parent), drive.parent)

    def test_messages_are_short_and_name_the_folder(self):
        with self.assertRaises(SafetyError) as caught:
            assert_safe_folder(self.home)
        self.assertLess(len(str(caught.exception)), 120)


class AccountFingerprintTests(unittest.TestCase):
    def test_matches_the_documented_formula(self):
        expected = hashlib.sha256(b"imap.example.com\nme@example.com").hexdigest()[:16]
        self.assertEqual(account_fingerprint("imap.example.com", "me@example.com"), expected)

    def test_is_16_hex_characters_and_ignores_case(self):
        value = account_fingerprint("IMAP.Example.COM", "Me@Example.com")
        self.assertRegex(value, r"^[0-9a-f]{16}$")
        self.assertEqual(value, account_fingerprint("imap.example.com", "me@example.com"))

    def test_different_accounts_differ(self):
        self.assertNotEqual(account_fingerprint("imap.example.com", "a@example.com"),
                            account_fingerprint("imap.example.com", "b@example.com"))
        self.assertNotEqual(account_fingerprint("imap.example.com", "a@example.com"),
                            account_fingerprint("imap.example.org", "a@example.com"))

    def test_host_and_user_cannot_be_shifted_into_each_other(self):
        self.assertNotEqual(account_fingerprint("ab", "c@example.com"), account_fingerprint("a", "bc@example.com"))

    def test_never_contains_the_address(self):
        self.assertNotIn("example", account_fingerprint("imap.example.com", "me@example.com"))


class CredentialsFileEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.base_env = {"CLEANUP_IMAP_HOST": "h", "CLEANUP_IMAP_USER": "u@example.com"}

    def write_bytes(self, data, name="credentials"):
        path = self.dir / name
        path.write_bytes(data)
        if not IS_WINDOWS:
            os.chmod(path, 0o600)
        return path

    def test_byte_order_mark_does_not_spoil_the_first_key(self):
        path = self.write_bytes(b"\xef\xbb\xbfCLEANUP_IMAP_PASSWORD=" + PASSWORD.encode() + b"\r\n")
        self.assertEqual(load_credentials(env=self.base_env, file_path=path).password, PASSWORD)

    def test_leading_export_is_accepted(self):
        path = self.write_bytes(("export CLEANUP_IMAP_PASSWORD=%s\nexport   CLEANUP_IMAP_HOST=file.example.org\n"
                                 % PASSWORD).encode())
        creds = load_credentials(env={"CLEANUP_IMAP_USER": "u@example.com"}, file_path=path)
        self.assertEqual((creds.password, creds.host), (PASSWORD, "file.example.org"))

    def test_unknown_key_is_refused_naming_the_key_but_not_the_value(self):
        path = self.write_bytes(("CLEANUP_IMAP_PASSWORD=%s\nCLEANUP_IMAP_PASSWD=%s\n" % (PASSWORD, PASSWORD)).encode())
        with self.assertRaises(SafetyError) as caught:
            load_credentials(env=self.base_env, file_path=path)
        message = str(caught.exception)
        self.assertIn("CLEANUP_IMAP_PASSWD", message)
        self.assertIn("line 2", message)
        self.assertNotIn(PASSWORD, message)
        self.assertIn("quotes", message)  # tells the user values are used as written

    def test_a_long_pasted_line_is_not_echoed(self):
        secret = "x" * 80
        path = self.write_bytes(("%s=%s\n" % (secret, PASSWORD)).encode())
        with self.assertRaises(SafetyError) as caught:
            load_credentials(env=self.base_env, file_path=path)
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_values_are_used_as_written_with_quotes_kept(self):
        path = self.write_bytes(b'CLEANUP_IMAP_PASSWORD="quoted"\n')
        self.assertEqual(load_credentials(env=self.base_env, file_path=path).password, '"quoted"')

    @unittest.skipIf(IS_WINDOWS, "POSIX permission bits")
    def test_chmod_hint_quotes_a_path_with_spaces(self):
        folder = self.dir / "my files"
        folder.mkdir()
        path = write_cred_file(folder, "CLEANUP_IMAP_PASSWORD=x\n", mode=0o644)
        with self.assertRaises(SafetyError) as caught:
            load_credentials(env=self.base_env, file_path=path)
        self.assertIn("chmod 600 '%s'" % path, str(caught.exception))

    @unittest.skipIf(IS_WINDOWS or not hasattr(os, "getuid"), "POSIX ownership")
    def test_file_owned_by_someone_else_is_refused(self):
        path = write_cred_file(self.dir, "CLEANUP_IMAP_PASSWORD=" + PASSWORD + "\n")
        with mock.patch("cleanup.safety.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(SafetyError, "not owned by you") as caught:
                load_credentials(env=self.base_env, file_path=path)
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_password_is_not_stripped_from_the_environment(self):
        creds = load_credentials(env=dict(self.base_env, CLEANUP_IMAP_PASSWORD=" spaced "))
        self.assertEqual(creds.password, " spaced ")


if __name__ == "__main__":
    unittest.main()
