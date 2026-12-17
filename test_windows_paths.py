from pathlib import PurePosixPath, PureWindowsPath
import unittest
from unittest.mock import patch

from store import ChatStore, StoreError, path_key


class ResolvedWindowsPath(PureWindowsPath):
    """Model already-resolved Windows paths without a Windows filesystem."""

    def expanduser(self):
        return self

    def resolve(self):
        return self

    def is_file(self):
        return True


class WindowsPathTests(unittest.TestCase):
    def test_drive_and_unc_aliases(self):
        pairs = [
            (r"C:\Users\EDY\.codex\sessions\chat.jsonl",
             r"\\?\C:\Users\EDY\.codex\sessions\chat.jsonl"),
            (r"c:\users\edy\.CODEX\sessions\chat.jsonl",
             r"\\?\C:\Users\EDY\.codex\sessions\chat.jsonl"),
            (r"\\server\share\.codex\sessions\chat.jsonl",
             r"\\?\UNC\server\share\.codex\sessions\chat.jsonl"),
        ]
        for normal, extended in pairs:
            with self.subTest(normal=normal):
                normal, extended = map(PureWindowsPath, (normal, extended))
                self.assertEqual(path_key(normal), path_key(extended))
                self.assertEqual(len({path_key(normal), path_key(extended)}), 1)

    def test_open_accepts_mixed_prefixes_and_keeps_io_path(self):
        roots = [r"C:\Users\EDY\.codex", r"\\server\share\.codex"]
        for root in roots:
            extended_root = ("\\\\?\\UNC\\" + root[2:] if root.startswith("\\\\")
                             else "\\\\?\\" + root)
            for configured, stored in [(root, extended_root), (extended_root, root)]:
                for directory in ("sessions", "archived_sessions"):
                    with self.subTest(configured=configured, stored=stored, directory=directory):
                        store = ChatStore.__new__(ChatStore)
                        store.home = ResolvedWindowsPath(configured)
                        value = str(ResolvedWindowsPath(stored) / directory / "2026/12/17/chat.jsonl")
                        with patch("store.Path", ResolvedWindowsPath):
                            actual = store.rollout_path(value)
                        self.assertEqual(str(actual), value)

    def test_outside_paths_still_rejected(self):
        store = ChatStore.__new__(ChatStore)
        store.home = ResolvedWindowsPath(r"C:\Users\EDY\.codex")
        paths = [
            r"\\?\D:\Users\EDY\.codex\sessions\chat.jsonl",
            r"\\?\C:\Users\OTHER\.codex\sessions\chat.jsonl",
            r"\\?\C:\Users\EDY\.codex\sessions-other\chat.jsonl",
            r"\\?\C:\Users\EDY\.codex\backups\chat.jsonl",
            r"\\?\GLOBALROOT\Device\HarddiskVolume1\Users\EDY\.codex\sessions\chat.jsonl",
            r"\\.\C:\Users\EDY\.codex\sessions\chat.jsonl",
        ]
        with patch("store.Path", ResolvedWindowsPath):
            for value in paths:
                with self.subTest(value=value), self.assertRaises(StoreError):
                    store.rollout_path(value)

    def test_copy_relative_path_with_mixed_prefixes(self):
        root = PureWindowsPath(r"C:\Temp\offline\sessions")
        native = PureWindowsPath(r"\\?\C:\Temp\offline\sessions\2026\12\17\chat.jsonl")
        relative = path_key(native).relative_to(path_key(root))
        self.assertEqual(relative.parts, ("2026", "12", "17", "chat.jsonl"))

    def test_posix_spelling_unchanged(self):
        path = PurePosixPath("/tmp/project/\\\\?\\C:\\chat.jsonl")
        self.assertIs(path_key(path), path)


if __name__ == "__main__":
    unittest.main()
