import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from antigravity_store import AntigravityStore
from claude_store import ClaudeStore
from recovery import RecoveryService
from session_actions import change_session, copy_options, archive_marker
from store import ChatStore, StoreError, atomic_write, connect, encode
from test_antigravity_store import (CONV_ID, CHILD_ID, _create_conv_db,
                                    _create_summaries_db, _user_step)
from test_claude_store import SESSION, claude_fixture
from test_store import THREAD, SEGMENT, fixture, segmented_fixture


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def action(self, store, provider, identifier, action="delete", version=None, phrase="删除会话"):
        service = RecoveryService(store) if provider == "codex" else store
        return change_session(store, service, provider, action, identifier,
                              version or store.open(identifier)["version"], phrase)

    def test_codex_archive_round_trip_and_conflict(self):
        path, _ = fixture(self.home)
        store = ChatStore(self.home)
        original = path.read_bytes()
        dest = self.home / "archived_sessions" / path.name
        dest.parent.mkdir()
        dest.write_bytes(b"do not overwrite")
        with self.assertRaises(StoreError):
            self.action(store, "codex", THREAD, "archive")
        self.assertEqual(dest.read_bytes(), b"do not overwrite")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(store.thread(THREAD)[0]["archived"])
        dest.unlink()
        self.action(store, "codex", THREAD, "archive")
        self.assertFalse(path.exists())
        self.assertEqual(store.sidebar()["groups"][0]["key"], "archived")
        self.assertEqual(store.thread(THREAD)[1], dest)
        self.assertTrue(store.thread(THREAD)[0]["archived_at"])
        self.action(store, "codex", THREAD, "unarchive")
        meta, live = store.thread(THREAD)
        self.assertFalse(meta["archived"])
        self.assertIsNone(meta["archived_at"])
        self.assertTrue(live.is_relative_to(self.home / "sessions"))
        self.assertEqual(live.read_bytes(), original)

    def test_copy_options_clean_legacy_names_and_guard_old_session(self):
        path, _ = claude_fixture(self.home)
        store = ClaudeStore(self.home, check_processes=False)
        identifier = "project-a/" + SESSION
        title = "任务 · 编辑副本 · 恢复副本 · 对话截选"
        with path.open("a") as f:
            f.write(encode({"type": "custom-title", "sessionId": SESSION, "customTitle": title}) + "\n")
        version = store.open(identifier)["version"]
        self.assertEqual(copy_options(store, "claude", identifier, version)["title"], "任务 · V5")
        with self.assertRaises(StoreError):
            copy_options(store, "claude", "other", version)
        with path.open("a") as f:
            f.write(encode({"type": "last-prompt", "sessionId": SESSION, "lastPrompt": "new"}) + "\n")
        with self.assertRaisesRegex(StoreError, "有新内容"):
            change_session(store, store, "claude", "archive", identifier, version, after_copy=True)
        self.assertFalse(archive_marker(store, identifier).exists())

    def test_deletion_requires_exact_phrase_correct_version_and_idle_writer(self):
        path, _ = fixture(self.home)
        store = ChatStore(self.home)
        version = store.open(THREAD)["version"]
        for phrase in [None, "", "删除会", "删除会话 ", " 删除会话", True, ["删除会话"]]:
            with self.subTest(phrase=phrase), self.assertRaises(StoreError):
                self.action(store, "codex", THREAD, version=version, phrase=phrase)
        with self.assertRaises(StoreError):
            self.action(store, "codex", SEGMENT, version=version)
        with store.writer_lock(THREAD), self.assertRaises(StoreError):
            self.action(store, "codex", THREAD, version=version)
        path.write_bytes(path.read_bytes() + b"{}\n")
        with self.assertRaises(StoreError):
            self.action(store, "codex", THREAD, version=version)
        self.assertTrue(path.exists())
        self.assertFalse(store.recovery_root.exists())

    def test_codex_segment_delete_and_rollback(self):
        paths = segmented_fixture(self.home)
        store = ChatStore(self.home)
        with connect(store.history_db) as db:
            db.executemany("INSERT INTO thread_history_projection_state "
                           "(thread_id,next_rollout_byte_offset,next_rollout_ordinal) VALUES (?,1,1)",
                           [(THREAD,), (SEGMENT,), (CHILD_ID,)])
        original = [p.read_bytes() for p in paths]
        rename = Path.rename

        def fail_second(path, target):
            if path == paths[1]:
                raise OSError("injected")
            return rename(path, target)

        with patch.object(Path, "rename", fail_second), self.assertRaisesRegex(OSError, "injected"):
            self.action(store, "codex", THREAD)
        self.assertEqual([p.read_bytes() for p in paths], original)
        self.assertEqual(store.sidebar()["total"], 1)
        with connect(store.history_db, True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM thread_history_projection_state").fetchone()[0], 3)
        result = self.action(store, "codex", THREAD)
        self.assertFalse(any(p.exists() for p in paths))
        self.assertEqual(store.sidebar()["total"], 0)
        backup = Path(result["backupPath"])
        self.assertEqual((backup / "rollout.before.jsonl").read_bytes(), original[-1])
        with connect(store.history_db, True) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT thread_id FROM thread_history_projection_state")], [CHILD_ID])

    def test_codex_referenced_parent_is_preserved(self):
        path, _ = fixture(self.home)
        other = path.with_name("rollout-" + CHILD_ID + ".jsonl")
        other.write_text(encode({"type": "session_meta", "payload": {
            "id": CHILD_ID, "history_base": {"thread_id": THREAD}}}) + "\n")
        with self.assertRaisesRegex(StoreError, "继承"):
            self.action(ChatStore(self.home), "codex", THREAD)
        self.assertTrue(path.exists())

    def test_claude_project_isolation_and_rollback(self):
        path, _ = claude_fixture(self.home)
        store = ClaudeStore(self.home, check_processes=False)
        identifier = "project-a/" + SESSION
        originals = {p: p.read_bytes() for p in store.files(path)}
        self.action(store, "claude", identifier, "archive")
        self.assertEqual(ClaudeStore(self.home).sidebar()["groups"][0]["key"], "archived")
        self.action(store, "claude", identifier, "unarchive")
        self.assertEqual(store.sidebar()["groups"][0]["key"], "claude:project-a")

        def fail_history(p, data):
            if p == self.home / "history.jsonl":
                raise OSError("injected")
            atomic_write(p, data)

        with patch("session_actions.atomic_write", fail_history), self.assertRaisesRegex(OSError, "injected"):
            self.action(store, "claude", identifier)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})
        self.action(store, "claude", identifier)
        self.assertFalse(path.exists())
        index = json.loads((path.parent / "sessions-index.json").read_text())
        self.assertEqual([row["sessionId"] for row in index["entries"]], ["other"])
        history = [json.loads(line) for line in (self.home / "history.jsonl").read_text().splitlines()]
        self.assertEqual([row["project"] for row in history], ["/workspace/example", "/other/project"])

    def test_antigravity_archive_and_delete_keeps_other_conversations(self):
        store = AntigravityStore(self.home)
        store.conversations_dir.mkdir()
        path = store.conversations_dir / (CONV_ID + ".db")
        _create_conv_db(path, [_user_step(0, "test")], gen_groups=[], exec_ends=[])
        _create_summaries_db(store.summaries_db)
        self.action(store, "antigravity", CONV_ID, "archive")
        self.assertEqual(store.sidebar()["groups"][0]["key"], "archived")
        with connect(store.summaries_db) as db:
            db.execute("INSERT INTO conversations_fts(conversation_id,title) VALUES (?,?)", (CONV_ID, "test"))
        self.action(store, "antigravity", CONV_ID)
        self.assertFalse(path.exists())
        with connect(store.summaries_db, True) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT conversation_id FROM conversation_summaries")], [CHILD_ID])
            self.assertEqual(db.execute("SELECT count(*) FROM conversations_fts").fetchone()[0], 0)
