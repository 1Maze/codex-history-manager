import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from session_actions import archive_marker, change_session, copy_options

from antigravity_store import (
    AntigravityStore,
    STEP_AGENT_MESSAGE,
    STEP_PLANNER_RESPONSE,
    STEP_TOOL_CALL,
    STEP_USER_INPUT,
    pb_decode,
    pb_decode_packed_varints,
    pb_encode,
    pb_encode_packed_varints,
    pb_first,
    serialize_records,
)
from store import StoreError, try_lock_file, unlock_file


CONV_ID = "11111111-1111-4111-8111-111111111111"
CHILD_ID = "22222222-2222-4222-8222-222222222222"
TRAJ_ID = "33333333-3333-4333-8333-333333333333"
WORKSPACE_URI = "file:///e%3A/Gemini/DemoProject"


def _ts_blob(seconds=1795965878, nanos=266000000):
    return pb_encode([(1, 0, seconds), (2, 0, nanos)])


def _meta_blob(idx, step_id, cascade_id=CONV_ID, traj_id=TRAJ_ID, tool_call=None):
    loc = [(1, 2, traj_id.encode())]
    if idx > 0:
        loc.append((2, 0, idx))
    loc.append((4, 2, cascade_id.encode()))
    fields = [
        (1, 2, _ts_blob(1795965878 + idx)),
        (20, 2, pb_encode(loc)),
        (35, 2, step_id.encode()),
    ]
    if tool_call:
        tc_id, tc_name, tc_args = tool_call
        fields.append((4, 2, pb_encode([
            (1, 2, tc_id.encode()),
            (2, 2, tc_name.encode()),
            (3, 2, tc_args.encode()),
        ])))
    return pb_encode(fields)


def _user_step(idx, text, step_id="u-0", attachment_bytes=None):
    meta = _meta_blob(idx, step_id)
    f19_fields = [(2, 2, text.encode("utf-8"))]
    if attachment_bytes is not None:
        # Mention attachment + text suffix
        prefix = "@[src/app.py] "
        suffix = text[len(prefix):] if text.startswith(prefix) else text
        f19_fields.append((3, 2, pb_encode([(2, 2, attachment_bytes)])))
        f19_fields.append((3, 2, pb_encode([(1, 2, suffix.encode("utf-8"))])))
    else:
        f19_fields.append((3, 2, pb_encode([(1, 2, text.encode("utf-8"))])))
    f19_fields.append((12, 2, b"system-config-keep-bytes"))
    payload = pb_encode([
        (1, 0, STEP_USER_INPUT),
        (4, 0, 3),
        (5, 2, meta),
        (19, 2, pb_encode(f19_fields)),
    ])
    return (idx, STEP_USER_INPUT, 3, 0, meta, None, None, None, None, payload, 0)


def _assistant_step(idx, text="", thinking=None, tool_calls=None, signature=None, step_id="a-1"):
    meta = _meta_blob(idx, step_id)
    f20_fields = []
    if text:
        f20_fields.append((1, 2, text.encode("utf-8")))
    if thinking is not None:
        f20_fields.append((3, 2, thinking.encode("utf-8")))
    f20_fields.append((6, 2, step_id.encode("utf-8")))
    for tc_id, tc_name, tc_args, tc_sig in (tool_calls or []):
        tc_fields = [
            (1, 2, tc_id.encode("utf-8")),
            (2, 2, tc_name.encode("utf-8")),
            (3, 2, tc_args.encode("utf-8")),
        ]
        if tc_sig:
            tc_fields.append((7, 2, tc_sig))
        f20_fields.append((7, 2, pb_encode(tc_fields)))
    if text:
        f20_fields.append((8, 2, text.encode("utf-8")))
    f20_fields.append((12, 0, 2))
    if signature is not None:
        f20_fields.append((14, 2, signature))
    f20_fields.append((15, 2, step_id.encode("utf-8")))
    payload = pb_encode([
        (1, 0, STEP_PLANNER_RESPONSE),
        (4, 0, 3),
        (5, 2, meta),
        (20, 2, pb_encode(f20_fields)),
    ])
    return (idx, STEP_PLANNER_RESPONSE, 3, 0, meta, None, None, None, None, payload, 0)


def _tool_step(idx, call_id, name, args, output, step_id="t-2"):
    meta = _meta_blob(idx, step_id, tool_call=(call_id, name, args))
    f140 = pb_encode([
        (1, 2, pb_encode([(1, 2, b"Path"), (2, 2, b"demo.py")])),
        (2, 2, pb_encode([(1, 2, output.encode("utf-8")), (6, 2, b"keep-tool-meta")])),
    ])
    payload = pb_encode([
        (1, 0, STEP_TOOL_CALL),
        (4, 0, 3),
        (5, 2, meta),
        (140, 2, f140),
    ])
    return (idx, STEP_TOOL_CALL, 3, 0, meta, None, None, None, None, payload, 0)


def _create_conv_db(path, steps, cascade_id=CONV_ID, traj_id=TRAJ_ID, gen_groups=None, exec_ends=None):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE trajectory_meta (
            trajectory_id text PRIMARY KEY,
            cascade_id text,
            trajectory_type integer,
            source integer
        );
        CREATE TABLE steps (
            idx integer PRIMARY KEY,
            step_type integer NOT NULL DEFAULT 0,
            status integer NOT NULL DEFAULT 0,
            has_subtrajectory numeric NOT NULL DEFAULT false,
            metadata blob,
            error_details blob,
            permissions blob,
            task_details blob,
            render_info blob,
            step_payload blob,
            step_format integer NOT NULL DEFAULT 0
        );
        CREATE TABLE gen_metadata (
            idx integer PRIMARY KEY,
            data blob,
            size integer NOT NULL DEFAULT 0
        );
        CREATE TABLE executor_metadata (
            idx integer PRIMARY KEY,
            data blob
        );
        CREATE TABLE trajectory_metadata_blob (
            id text PRIMARY KEY DEFAULT "main",
            data blob
        );
    """)
    conn.execute("INSERT INTO trajectory_meta VALUES (?, ?, 4, 1)", (traj_id, cascade_id))
    conn.executemany("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", steps)
    for gidx, step_indices in enumerate(gen_groups or [[1, 2], [3]]):
        gblob = pb_encode([(2, 2, pb_encode_packed_varints(step_indices)), (4, 2, b"turn-id")])
        conn.execute("INSERT INTO gen_metadata VALUES (?, ?, 0)", (gidx, gblob))
    for eidx, end_idx in enumerate(exec_ends or [3]):
        eblob = pb_encode([(1, 0, 4), (2, 0, 2), (3, 0, end_idx)])
        conn.execute("INSERT INTO executor_metadata VALUES (?, ?)", (eidx, eblob))
    traj_blob = pb_encode([(6, 2, cascade_id.encode()), (7, 2, WORKSPACE_URI.encode())])
    conn.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (traj_blob,))
    conn.commit()
    conn.close()


def _create_summaries_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE conversation_summaries (
            conversation_id text PRIMARY KEY,
            title text NOT NULL DEFAULT "",
            preview text NOT NULL DEFAULT "",
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT "",
            source text NOT NULL DEFAULT "",
            project_id text NOT NULL DEFAULT "",
            agent_name text NOT NULL DEFAULT "",
            parent_conversation_id text NOT NULL DEFAULT "",
            nesting_depth integer NOT NULL DEFAULT 0,
            battle_id text NOT NULL DEFAULT "",
            winning_conversation_id text NOT NULL DEFAULT "",
            not_fully_idle numeric NOT NULL DEFAULT false,
            killed numeric NOT NULL DEFAULT false,
            last_user_input_time datetime NOT NULL,
            last_user_input_step_index integer NOT NULL DEFAULT -1,
            app_data_dir text NOT NULL DEFAULT "",
            raw_summary blob,
            group_id text NOT NULL DEFAULT ""
        );
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED,
            chunk_index UNINDEXED,
            chunk_first_step UNINDEXED,
            chunk_last_step UNINDEXED,
            last_modified_time UNINDEXED,
            step_count UNINDEXED,
            last_step_created_at UNINDEXED,
            archived UNINDEXED,
            user_step_byte_offsets UNINDEXED,
            agent_step_byte_offsets UNINDEXED,
            title,
            workspace,
            project,
            user_body,
            agent_body
        );
    """)
    raw = pb_encode([(1, 2, b"Demo Chat"), (2, 0, 4), (16, 0, 0)])
    conn.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, preview, step_count, last_modified_time, "
        "workspace_uris, status, project_id, agent_name, parent_conversation_id, last_user_input_time, last_user_input_step_index, "
        "app_data_dir, raw_summary) VALUES (?, ?, ?, 4, '2026-11-29 12:00:00+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', "
        "'proj-demo-1', '', '', '2026-11-29 12:00:00+00:00', 0, 'antigravity', ?)",
        (CONV_ID, "Demo Chat", "Demo Chat", json.dumps([WORKSPACE_URI]), raw),
    )
    conn.execute(
        "INSERT INTO conversation_summaries (conversation_id, title, preview, step_count, last_modified_time, "
        "workspace_uris, status, agent_name, parent_conversation_id, last_user_input_time, last_user_input_step_index, "
        "app_data_dir, raw_summary) VALUES (?, '', '', 1, '2026-11-29 12:00:00+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', "
        "'image-generator', ?, '0001-01-01 00:00:00+00:00', -1, 'antigravity', ?)",
        (CHILD_ID, json.dumps([WORKSPACE_URI]), CONV_ID, b""),
    )
    conn.commit()
    conn.close()


class AntigravityStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="antigravity-store-test-")
        self.home = Path(self.temp.name)
        (self.home / "conversations").mkdir()
        (self.home / "annotations").mkdir()
        (self.home / "presence").mkdir()
        self.sig_bytes = b"\x01\x58\xd5\x07opaque-thought-signature"
        self.tc_sig = b"\x12\x08tool-call-signature"
        self.attach_bytes = b"\x12\x10file:///src/app.py"
        steps = [
            _user_step(0, "@[src/app.py] Hello Gemini", step_id="u-0", attachment_bytes=self.attach_bytes),
            _assistant_step(
                1, text="", thinking="Planning tool call",
                tool_calls=[("call_1", "read_file", '{"Path":"demo.py"}', self.tc_sig)],
                step_id="a-1",
            ),
            _tool_step(2, "call_1", "read_file", '{"Path":"demo.py"}', "original tool output", step_id="t-2"),
            _assistant_step(
                3, text="Original Gemini reply", thinking="Final thought",
                signature=self.sig_bytes, step_id="a-3",
            ),
        ]
        self.db_path = self.home / "conversations" / f"{CONV_ID}.db"
        _create_conv_db(self.db_path, steps)
        _create_conv_db(
            self.home / "conversations" / f"{CHILD_ID}.db",
            [_user_step(0, "subagent prompt")],
            cascade_id=CHILD_ID,
            gen_groups=[],
            exec_ends=[],
        )
        _create_summaries_db(self.home / "conversation_summaries.db")
        (self.home / "annotations" / f"{CONV_ID}.pbtxt").write_text('title:"Demo Chat"\n', encoding="utf-8")
        self.store = AntigravityStore(self.home, check_locks=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_excerpt_conversation_and_plain_handoff(self):
        opened = self.store.open(CONV_ID)
        version = opened["version"]
        plan = self.store.preview(CONV_ID, version, 1)
        self.assertEqual(plan["selectedTurns"], 1)
        self.assertEqual(plan["selectedToolCalls"], 1)
        self.assertEqual(plan["conversation"][1]["output"], "original tool output")
        self.assertNotIn("Planning tool call", json.dumps(plan))
        copy = self.store.create_copy(CONV_ID, version, 1)
        steps = self.store._read_db_state(Path(copy["path"]))["steps"]
        self.assertEqual(len(steps), 4)
        self.assertIn(self.tc_sig, steps[1]["step_payload"])
        self.assertIn(self.sig_bytes, steps[3]["step_payload"])
        self.assertIn(self.attach_bytes, steps[0]["step_payload"])
        handoff = self.store.create_copy(CONV_ID, version, 1, "just text", mode="handoff")
        user = json.loads(self.store.open(handoff["threadId"])["source"])
        self.assertEqual((user["idx"], user["type"], user["text"], user["attachments"]), (0, "user", "just text", 0))
        self.assertEqual(self.store.open(CONV_ID)["source"], opened["source"])
        self.assertEqual(len(self.store.backups(CONV_ID)["rows"]), 2)

    def test_excerpt_skips_unfinished_and_reindexes_steps(self):
        self.db_path.unlink()
        _create_conv_db(self.db_path, [_user_step(0, "first"), _assistant_step(1, "answer"),
            _user_step(2, "second"), _assistant_step(3, "done"), _user_step(4, "unfinished"),
            _assistant_step(5, "running", tool_calls=[("x", "read", "{}", None)])],
            gen_groups=[], exec_ends=[])
        version = self.store.open(CONV_ID)["version"]
        plan = self.store.preview(CONV_ID, version)
        self.assertEqual([t["selected"] for t in plan["turns"]], [False, True, False])
        copy = self.store.create_copy(CONV_ID, version, 1)
        rows = [json.loads(line) for line in self.store.open(copy["threadId"])["source"].splitlines()]
        self.assertEqual([(r["idx"], r["text"]) for r in rows], [(0, "second"), (1, "done")])

    def test_protobuf_roundtrip(self):
        raw = pb_encode([
            (1, 0, 15),
            (2, 2, b"hello"),
            (5, 1, b"12345678"),
            (9, 5, b"1234"),
        ])
        self.assertEqual(pb_encode(pb_decode(raw)), raw)

    def test_sidebar_groups_by_workspace_and_filters_subagents(self):
        sidebar = self.store.sidebar()
        self.assertEqual(sidebar["total"], 1)
        self.assertEqual(len(sidebar["groups"]), 1)
        self.assertEqual(sidebar["groups"][0]["name"], "DemoProject")
        self.assertEqual(sidebar["groups"][0]["threads"][0]["id"], CONV_ID)
        self.assertEqual(sidebar["groups"][0]["threads"][0]["title"], "Demo Chat")

    def test_edit_user_and_assistant_preserves_attachments_and_signatures(self):
        opened = self.store.open(CONV_ID)
        self.assertEqual(opened["info"]["provider"], "antigravity")
        records = [json.loads(line) for line in opened["source"].splitlines()]
        self.assertEqual([r["type"] for r in records], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(records[0]["attachments"], 1)
        self.assertTrue(records[3]["hasSignature"])

        records[0]["text"] = "@[src/app.py] Updated prompt text"
        records[2]["output"] = "patched tool output"
        records[3]["text"] = "Updated Gemini reply"
        result = self.store.save(CONV_ID, opened["version"], serialize_records(records))
        saved_records = [json.loads(line) for line in result["source"].splitlines()]
        self.assertEqual(saved_records[0]["text"], "@[src/app.py] Updated prompt text")
        self.assertEqual(saved_records[0]["attachments"], 1)
        self.assertEqual(saved_records[2]["output"], "patched tool output")
        self.assertEqual(saved_records[3]["text"], "Updated Gemini reply")
        self.assertTrue(saved_records[3]["hasSignature"])

        # Verify binary protobuf preserved attachment bytes, tool call signature, and thought signature.
        conn = sqlite3.connect(self.db_path)
        p0 = conn.execute("SELECT step_payload FROM steps WHERE idx=0").fetchone()[0]
        p1 = conn.execute("SELECT step_payload FROM steps WHERE idx=1").fetchone()[0]
        p3 = conn.execute("SELECT step_payload FROM steps WHERE idx=3").fetchone()[0]
        conn.close()
        self.assertIn(self.attach_bytes, p0)
        self.assertIn(b"system-config-keep-bytes", p0)
        self.assertIn(self.tc_sig, p1)
        f20 = pb_decode(pb_first(pb_decode(p3), 20, 2))
        self.assertEqual(pb_first(f20, 1, 2), b"Updated Gemini reply")
        self.assertEqual(pb_first(f20, 8, 2), b"Updated Gemini reply")
        self.assertEqual(pb_first(f20, 14, 2), self.sig_bytes)

        # Verify FTS updated in conversation_summaries.db.
        sconn = sqlite3.connect(self.home / "conversation_summaries.db")
        fts = sconn.execute(
            "SELECT user_body, agent_body FROM conversations_fts WHERE conversation_id=? AND chunk_index=0",
            (CONV_ID,),
        ).fetchone()
        sconn.close()
        self.assertIn("Updated prompt text", fts[0])
        self.assertIn("Updated Gemini reply", fts[1])

    def test_delete_assistant_cleans_orphan_tool_and_reindexes_metadata(self):
        opened = self.store.open(CONV_ID)
        records = [json.loads(line) for line in opened["source"].splitlines()]
        # Delete step 1 (assistant with tool_call call_1), keeping step 2 (tool) in input.
        # mirror=True should automatically remove orphaned tool step 2 and re-index step 3 -> idx 1.
        kept = [records[0], records[2], records[3]]
        result = self.store.save(CONV_ID, opened["version"], serialize_records(kept), mirror=True)
        self.assertEqual(result["linkedChanges"], 1)
        after = [json.loads(line) for line in result["source"].splitlines()]
        self.assertEqual([r["idx"] for r in after], [0, 1])
        self.assertEqual([r["type"] for r in after], ["user", "assistant"])

        conn = sqlite3.connect(self.db_path)
        meta1 = conn.execute("SELECT metadata FROM steps WHERE idx=1").fetchone()[0]
        loc1 = pb_decode(pb_first(pb_decode(meta1), 20, 2))
        self.assertEqual(pb_first(loc1, 2, 0), 1)
        gen_rows = conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx").fetchall()
        self.assertEqual(len(gen_rows), 1)
        self.assertEqual(pb_decode_packed_varints(pb_first(pb_decode(gen_rows[0][1]), 2, 2)), [1])
        exec_rows = conn.execute("SELECT idx, data FROM executor_metadata ORDER BY idx").fetchall()
        self.assertEqual(pb_first(pb_decode(exec_rows[0][1]), 3, 0), 1)
        conn.close()

        sconn = sqlite3.connect(self.home / "conversation_summaries.db")
        sc = sconn.execute("SELECT step_count FROM conversation_summaries WHERE conversation_id=?", (CONV_ID,)).fetchone()[0]
        sconn.close()
        self.assertEqual(sc, 2)

    def test_presence_lock_and_running_status_block_save_with_writer_locked(self):
        opened = self.store.open(CONV_ID)
        lock_file = self.home / "presence" / f"{CONV_ID}.lock"
        with lock_file.open("a+b") as handle:
            try_lock_file(handle)
            try:
                with self.assertRaises(StoreError) as ctx:
                    self.store.save(CONV_ID, opened["version"], opened["source"])
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(ctx.exception.code, "writer_locked")
            finally:
                unlock_file(handle)

    def test_native_archive_round_trip_and_copy(self):
        ann = self.store.annotations_dir / (CONV_ID + ".pbtxt")
        title = 'title:"Literal archived:false"  pinned:true'
        ann.write_text(title + '  archived:false  archival_status_timestamp:{seconds:1}\n')
        marker = archive_marker(self.store, CONV_ID)
        marker.parent.mkdir()
        marker.touch()
        self.assertTrue(self.store.sidebar()["groups"][0]["threads"][0]["archivePending"])
        with sqlite3.connect(self.store.summaries_db) as db:
            db.executemany("INSERT INTO conversations_fts(conversation_id,archived) VALUES (?,0)",
                           [(CONV_ID,), (CONV_ID,), (CHILD_ID,)])
        original = self.store.open(CONV_ID)
        for archived in (True, False):
            version = self.store.open(CONV_ID)["version"]
            change_session(self.store, self.store, "antigravity", "archive" if archived else "unarchive",
                           CONV_ID, version)
            self.assertFalse(marker.exists())
            self.assertIn(title, ann.read_text())
            self.assertEqual(ann.read_text().count("archival_status_timestamp"), 1)
            self.assertIn("archived:" + str(archived).lower(), ann.read_text()[len(title):])
            fresh = AntigravityStore(self.home)
            opened = fresh.open(CONV_ID)
            self.assertEqual(original["source"], opened["source"])
            self.assertEqual(opened["info"]["metadata"]["archived"], archived)
            self.assertEqual(copy_options(fresh, "antigravity", CONV_ID, opened["version"])["archived"], archived)
            with sqlite3.connect(fresh.summaries_db) as db:
                raw, = db.execute("SELECT raw_summary FROM conversation_summaries WHERE conversation_id=?", (CONV_ID,)).fetchone()
                fields = pb_decode(pb_first(pb_decode(raw), 15, 2))
                self.assertEqual(pb_first(fields, 4, 0), int(archived))
                self.assertGreater(pb_first(pb_decode(pb_first(fields, 5, 2)), 1, 0), 1)
                self.assertEqual({v for v, in db.execute("SELECT archived FROM conversations_fts WHERE conversation_id=?",
                                                        (CONV_ID,))}, {int(archived)})
                self.assertEqual(db.execute("SELECT archived FROM conversations_fts WHERE conversation_id=?",
                                            (CHILD_ID,)).fetchone()[0], 0)
            if archived:
                new = fresh.create_edited_copy(CONV_ID, opened["version"], opened["source"], opened["source"])
                self.assertFalse(fresh._read_summaries_index()[new["threadId"]]["archived"])
                fresh._sync_summary_db(CONV_ID, fresh._read_db_state(self.db_path))
                with sqlite3.connect(fresh.summaries_db) as db:
                    self.assertEqual(db.execute("SELECT DISTINCT archived FROM conversations_fts WHERE conversation_id=?",
                                                (CONV_ID,)).fetchall(), [(1,)])

    def test_archive_locked_and_write_failure_preserve_state(self):
        opened = self.store.open(CONV_ID)
        ann = self.store.annotations_dir / (CONV_ID + ".pbtxt")
        before = ann.read_bytes()
        def archive():
            change_session(self.store, self.store, "antigravity", "archive", CONV_ID, opened["version"])
        with patch.object(self.store, "is_locked", return_value=True), self.assertRaises(StoreError):
            archive()
        with patch("antigravity_store.atomic_write", side_effect=OSError("fail")), self.assertRaises(OSError):
            archive()
        self.assertEqual(ann.read_bytes(), before)
        self.assertFalse(self.store._read_summaries_index()[CONV_ID]["archived"])

    def test_backup_restore_and_delete(self):
        opened = self.store.open(CONV_ID)
        manual = self.store.backup(CONV_ID)
        rows = self.store.backups(CONV_ID)["rows"]
        self.assertEqual(len(rows), 1)
        self.assertIn("DemoProject", rows[0]["title"])
        self.assertIn("@[src/app.py] Hello", rows[0]["title"])
        self.assertTrue(rows[0]["restorable"])
        self.assertTrue(rows[0]["deletable"])

        records = [json.loads(line) for line in opened["source"].splitlines()]
        records[3]["text"] = "Modified before restore"
        saved = self.store.save(CONV_ID, opened["version"], serialize_records(records))
        self.assertIn("Modified before restore", saved["source"])

        restored = self.store.restore(CONV_ID, saved["version"], manual["backupId"])
        self.assertIn("Original Gemini reply", restored["source"])
        self.assertNotIn("Modified before restore", restored["source"])

        self.store.delete_backup(manual["backupId"])
        self.assertFalse(Path(manual["backupPath"]).exists())

    def test_create_edited_copy_creates_independent_conversation(self):
        opened = self.store.open(CONV_ID)
        records = [json.loads(line) for line in opened["source"].splitlines()]
        records[3]["text"] = "Copy-only reply"
        draft = serialize_records(records)

        created = self.store.create_edited_copy(CONV_ID, opened["version"], draft, opened["source"])
        new_id = created["threadId"]
        self.assertNotEqual(new_id, CONV_ID)
        self.assertTrue((self.home / "conversations" / f"{new_id}.db").is_file())
        self.assertTrue((self.home / "annotations" / f"{new_id}.pbtxt").is_file())

        # Original remains unchanged
        orig = self.store.open(CONV_ID)
        self.assertIn("Original Gemini reply", orig["source"])

        # Copy has edited text and updated cascade_id in trajectory_meta
        copied = self.store.open(new_id)
        self.assertIn("Copy-only reply", copied["source"])
        conn = sqlite3.connect(self.home / "conversations" / f"{new_id}.db")
        tid, cid = conn.execute("SELECT trajectory_id, cascade_id FROM trajectory_meta").fetchone()
        conn.close()
        self.assertEqual(cid, new_id)
        self.assertNotEqual(tid, TRAJ_ID)

        # Summary DB row inherits project_id & workspace_uris and updates raw_summary trajectory_id
        sconn = sqlite3.connect(self.home / "conversation_summaries.db")
        srow = sconn.execute(
            "SELECT project_id, workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id=?",
            (new_id,),
        ).fetchone()
        sconn.close()
        self.assertEqual(srow[0], "proj-demo-1")
        self.assertEqual(srow[1], json.dumps([WORKSPACE_URI]))
        self.assertEqual(pb_first(pb_decode(srow[2]), 4, 2), tid.encode("utf-8"))

    def test_rejects_fabricating_unknown_step_idx(self):
        opened = self.store.open(CONV_ID)
        records = [json.loads(line) for line in opened["source"].splitlines()]
        records.append({"type": "user", "idx": 99, "stepType": STEP_USER_INPUT, "text": "injected"})
        with self.assertRaises(StoreError):
            self.store.save(CONV_ID, opened["version"], serialize_records(records))


if __name__ == "__main__":
    unittest.main()
