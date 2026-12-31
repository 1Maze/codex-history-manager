import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from claude_store import ClaudeStore, parse, prepare, serialize
from store import StoreError, atomic_write


SESSION = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
USER = "11111111-1111-4111-8111-111111111111"
ASSISTANT = "22222222-2222-4222-8222-222222222222"
RESULT = "33333333-3333-4333-8333-333333333333"
FINAL = "44444444-4444-4444-8444-444444444444"


def claude_fixture(home):
    directory = home / "projects" / "project-a"
    directory.mkdir(parents=True)
    cwd = "/workspace/example"
    records = [
        {"type": "mode", "sessionId": SESSION, "mode": "normal"},
        {"type": "user", "uuid": USER, "parentUuid": None, "sessionId": SESSION, "cwd": cwd,
         "timestamp": "2026-11-13T01:00:00Z", "message": {"role": "user", "content": "question one"}},
        {"type": "assistant", "uuid": ASSISTANT, "parentUuid": USER, "sessionId": SESSION, "cwd": cwd,
         "requestRef": "old-request", "message": {"id": "api-message", "role": "assistant", "content": [
             {"type": "thinking", "thinking": "opaque reasoning", "signature": "keep-signature"},
             {"type": "text", "text": "answer one"},
             {"type": "tool_use", "id": "tool-one", "name": "Read", "input": {"file_path": "sample.txt"}}]}},
        {"type": "user", "uuid": RESULT, "parentUuid": ASSISTANT, "sessionId": SESSION,
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "tool-one", "content": "file contents"}]}},
        {"type": "assistant", "uuid": FINAL, "parentUuid": RESULT, "sessionId": SESSION,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "final answer"}]}},
        {"type": "api-request-blob", "hash": "old-hash", "sessionId": SESSION,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "answer one"}]}},
        {"type": "api-request", "sessionId": SESSION, "tail": ["old-hash"]},
        {"type": "last-prompt", "sessionId": SESSION, "lastPrompt": "question one", "leafUuid": FINAL},
        {"type": "unknown-version-record", "future": {"preserve": True}},
    ]
    path = directory / (SESSION + ".jsonl")
    path.write_bytes(serialize(records))
    index = {"version": 1, "entries": [
        {"sessionId": SESSION, "fullPath": str(path), "firstPrompt": "question one", "messageCount": 4,
         "created": "2026-11-13T01:00:00Z", "projectPath": cwd, "extra": "preserve"},
        {"sessionId": "other", "firstPrompt": "unrelated", "messageCount": 9},
    ]}
    (directory / "sessions-index.json").write_text(json.dumps(index))
    history = [
        {"sessionId": SESSION, "project": cwd, "display": "question one", "timestamp": 1, "pastedContents": {}},
        {"sessionId": "other", "project": cwd, "display": "unrelated", "timestamp": 2, "pastedContents": {}},
        {"sessionId": SESSION, "project": "/other/project", "display": "question one", "timestamp": 3},
    ]
    (home / "history.jsonl").write_bytes(serialize(history))
    return path, records


class ClaudeStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-store-test-")
        self.home = Path(self.temp.name)
        self.path, self.records = claude_fixture(self.home)
        self.store = ClaudeStore(self.home, check_processes=False)
        self.identifier = "project-a/" + SESSION

    def tearDown(self):
        self.temp.cleanup()

    def draft(self):
        return json.loads(json.dumps(self.records))

    def test_excerpt_keeps_complete_tool_turn_and_repairs_parent(self):
        import uuid
        first = dict(self.records[1], uuid=str(uuid.uuid4()), message={"role": "user", "content": "earlier"})
        reply = dict(self.records[4], uuid=str(uuid.uuid4()), parentUuid=first["uuid"])
        self.records[1]["parentUuid"] = reply["uuid"]
        last = dict(first, uuid=str(uuid.uuid4()), parentUuid=FINAL)
        self.path.write_bytes(serialize([first, reply, *self.records, last]))
        before = self.path.read_bytes()
        version = self.store.open(self.identifier)["version"]
        plan = self.store.preview(self.identifier, version, 1)
        self.assertEqual([turn["selected"] for turn in plan["turns"]], [False, True, False])
        self.assertEqual(plan["selectedToolCalls"], 1)
        self.assertEqual(plan["conversation"][2]["output"], "file contents")
        self.assertNotIn("keep-signature", json.dumps(plan))
        copy = self.store.create_copy(self.identifier, version, 1)
        rows = [json.loads(line) for line in Path(copy["path"]).read_text().splitlines()]
        self.assertIsNone(rows[0]["parentUuid"])
        self.assertIn("keep-signature", json.dumps(rows))
        self.assertNotIn("earlier", json.dumps(rows))
        handoff = self.store.create_copy(self.identifier, version, 1, "just text", mode="handoff")
        self.assertEqual(self.store.open(handoff["threadId"])["info"]["counts"]["messages"], 1)
        self.assertNotIn("tool-one", Path(handoff["path"]).read_text())
        self.assertEqual(len(self.store.backups(self.identifier)["rows"]), 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(before + b'{}\n')
        with self.assertRaises(StoreError):
            self.store.create_copy(self.identifier, version, 1)

    def test_subagents_scoped_to_parent_and_read_only(self):
        directory = self.path.with_suffix("") / "subagents"
        directory.mkdir(parents=True)
        agent = directory / "agent-a1.jsonl"
        agent.write_bytes(serialize([dict(self.records[1], isSidechain=True)]))
        agent.with_suffix(".meta.json").write_text('{"agentType":"Explore","description":"inspect","private":"secret"}')
        (directory / "agent-a2.jsonl").write_text("partial")
        (directory / "agent-a2.meta.json").write_text("{")
        (directory / "other.jsonl").write_text("not an agent")
        if os.name != "nt":
            (directory / "agent-link.jsonl").symlink_to(self.path)
        sidebar = self.store.sidebar()
        self.assertEqual(sidebar["total"], 1)
        self.assertEqual(sidebar["groups"][0]["threads"][0]["subagentCount"], 2)
        items = {r["id"]: r for r in self.store.subagents(self.identifier)["agents"]}
        self.assertEqual(items["agent-a1"]["type"], "Explore")
        self.assertNotIn("private", items["agent-a1"])
        self.assertEqual(items["agent-a2"]["type"], "Agent")
        self.assertEqual(self.store.subagents(self.identifier, "agent-a1")["source"], agent.read_text())
        self.assertFalse(self.store.snapshots)
        for bad in ("../agent-a1", "agent-link", "other", "", "agent-a1.jsonl"):
            with self.assertRaises(StoreError):
                self.store.subagents(self.identifier, bad)
        with self.assertRaises(StoreError):
            self.store.open(self.identifier + "/subagents/agent-a1")

    def test_agent_save_and_restore_isolated(self):
        directory = self.path.with_suffix("") / "subagents"
        directory.mkdir(parents=True)
        target = directory / "agent-one.jsonl"
        sibling = directory / "agent-two.jsonl"
        parent = self.path.read_bytes()
        original = serialize([{"type": "fork-context-ref", "parentSessionId": SESSION},
                              *[dict(r, isSidechain=True, agentId="one") for r in self.records[1:7]]])
        target.write_bytes(original)
        sibling.write_bytes(original)
        version = self.store.subagents(self.identifier, "agent-one")["version"]
        def save(**kwargs):
            return self.store.save_agent(self.identifier, "agent-one", version, **kwargs)
        for line, block in [(3, 0), (3, 2), (4, 0), (1, 0), (2, -1), (2, True)]:
            with self.assertRaises(StoreError):
                save(line=line, block=block, value="bad")
        with patch.object(self.store, "active", return_value=True), self.assertRaises(StoreError):
            save(line=2, block=0, value="busy")
        self.assertEqual(target.read_bytes(), original)
        edited = save(line=3, block=1, value="edited reply")
        rows = [json.loads(s) for s in edited["source"].splitlines()]
        self.assertEqual(rows[2]["message"]["content"][1]["text"], "edited reply")
        self.assertEqual(rows[2]["message"]["content"][0]["signature"], "keep-signature")
        self.assertEqual(rows[2]["message"]["content"][2]["id"], "tool-one")
        self.assertNotIn("requestRef", rows[2])
        self.assertNotIn("api-request", edited["source"])
        with self.assertRaisesRegex(StoreError, "文件已变化"):
            save(line=2, block=0, value="stale")
        backup = self.store.backups(self.identifier)["rows"][0]
        self.assertEqual(backup["agent"], "agent-one")
        with self.assertRaises(StoreError):
            self.store.restore(self.identifier, self.store.open(self.identifier)["version"], backup["backupId"])
        with self.assertRaises(StoreError):
            self.store.save_agent(self.identifier, "agent-two", version, backup_id=backup["backupId"])
        version = edited["version"]
        edited = save(line=2, block=0, value="edited prompt")
        self.assertIn("edited prompt", edited["source"])
        version = edited["version"]
        save(backup_id=backup["backupId"])
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(sibling.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), parent)

    def make_group(self):
        directory = self.path.with_suffix("") / "subagents"
        directory.mkdir(parents=True)
        first = directory / "agent-one.jsonl"
        other = directory / "agent-two.jsonl"
        child = [{"type": "fork-context-ref", "parentSessionId": SESSION},
                 dict(self.records[1], isSidechain=True, agentId="one"),
                 dict(self.records[4], isSidechain=True, agentId="one", parentUuid=USER)]
        first.write_bytes(serialize(child))
        first.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": "tool-one", "agentType": "Explore"}))
        other.write_bytes(serialize([dict(child[1], agentId="two")]))
        self.records[2]["message"]["content"][2]["input"] = {"prompt": "question one"}
        self.records[3]["message"]["content"][0]["content"] = "final answer"
        self.records[3]["toolUseResult"] = {"agentId": "one", "content": "final answer"}
        self.path.write_bytes(serialize(self.records))
        opened = self.store.open(self.identifier)
        draft = {"agent-one": {"version": self.store.subagents(self.identifier, "agent-one")["version"],
                 "edits": [{"line": 2, "block": 0, "value": "new task"},
                           {"line": 3, "block": 0, "value": "new result"}]}}
        return first, other, opened, draft

    def test_group_copy_and_save_restore(self):
        first, other, opened, drafts = self.make_group()
        before = {p: p.read_bytes() for p in (first, other, self.path)}
        source = opened["source"].replace("answer one", "parent edit")
        copied = self.store.create_edited_copy(self.identifier, opened["version"], source,
                                                opened["source"], agent_drafts=drafts)
        self.assertEqual(copied["agentCount"], 2)
        folder = Path(copied["path"]).with_suffix("") / "subagents"
        self.assertEqual(json.loads((folder / first.with_suffix(".meta.json").name).read_text())["toolUseId"], "tool-one")
        for p in (first, other):
            self.assertNotIn(SESSION, (folder / p.name).read_text())
            self.assertIn(folder.parent.name, (folder / p.name).read_text())
        self.assertIn("new result", (folder / first.name).read_text())
        self.assertIn("question one", (folder / other.name).read_text())
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        saved = self.store.save(self.identifier, opened["version"], source, agent_drafts=drafts)
        self.assertEqual(saved["unmatched"], 0)
        self.assertIn("parent edit", saved["source"])
        self.assertIn("new task", saved["source"])
        self.assertIn("new result", first.read_text())
        self.assertEqual(saved["source"].count("new result"), 2)
        self.assertIn("final answer", saved["source"])
        self.assertEqual(other.read_bytes(), before[other])
        restored = self.store.restore(self.identifier, saved["version"], Path(saved["backup"]).name)
        self.assertEqual(first.read_bytes(), before[first])
        self.assertNotIn("new result", restored["source"])

    def test_agent_delete_tool_and_restore(self):
        first, other, _, drafts = self.make_group()
        rows = [dict(r, isSidechain=True) for r in self.records[1:5]]
        rows[0]["parentUuid"] = "external"
        original = serialize(rows)
        first.write_bytes(original)
        opened = self.store.open(self.identifier)
        version = self.store.subagents(self.identifier, "agent-one")["version"]
        preview = lambda deleted: self.store.preview_agent_delete(self.identifier, "agent-one", version, deleted)["plan"]
        self.assertEqual(preview([2]), {2: None, 3: None, 4: {"parentUuid": USER}})
        self.assertEqual(preview([1])[2]["parentUuid"], "external")
        for invalid in ([True], [0], [5], [1, 2, 4]):
            with self.assertRaises(StoreError):
                preview(invalid)
        self.assertEqual(first.read_bytes(), original)
        saved = self.store.save(self.identifier, opened["version"], opened["source"],
                                agent_drafts={"agent-one": {"version": version, "deleted": [2]}})
        self.assertNotIn("tool-one", first.read_text())
        self.assertEqual(json.loads(first.read_text().splitlines()[-1])["parentUuid"], USER)
        self.assertIn("tool-one", saved["source"])
        self.store.restore(self.identifier, saved["version"], Path(saved["backup"]).name)
        self.assertEqual(first.read_bytes(), original)

    def test_agent_bulk_and_cutoff(self):
        from claude_store import edit_agent_blocks
        rows = self.records[1:5] + [{"type": "future-record"}]
        raw = serialize(rows)
        data, _ = edit_agent_blocks(raw, SESSION, "agent-one", [], [1, 3], after=4)
        kept = [json.loads(line) for line in data.splitlines()]
        self.assertEqual([r["uuid"] for r in kept], [ASSISTANT, FINAL])
        self.assertIsNone(kept[0]["parentUuid"])
        self.assertEqual(kept[1]["parentUuid"], ASSISTANT)
        for after in (True, 0, 5, 6, 1):
            with self.assertRaises(StoreError):
                edit_agent_blocks(raw, SESSION, "agent-one", [], [1], after=after)

    def test_agent_delete_keeps_mixed_results(self):
        from claude_store import edit_agent_blocks
        rows = self.records[1:5]
        rows[2]["message"]["content"].append({"type": "text", "text": "keep"})
        data, _ = edit_agent_blocks(serialize(rows), SESSION, "agent-one",
                                    [{"line": 3, "block": 0, "value": "edited"}], [2])
        retained = json.loads(data.splitlines()[1])
        self.assertEqual(retained["message"]["content"], [{"type": "text", "text": "edited"}])
        self.assertEqual(retained["parentUuid"], USER)

    def test_group_failure_rolls_back_and_detects_stale_agent(self):
        first, other, opened, drafts = self.make_group()
        drafts["agent-two"] = {"version": self.store.subagents(self.identifier, "agent-two")["version"],
                               "edits": [{"line": 1, "block": 0, "value": "second edit"}]}
        original_other = other.read_bytes()
        before = first.read_bytes()
        def fail_parent(path, data):
            if path == self.path.resolve():
                self.assertIn("new result", first.read_text())
                self.assertIn("second edit", other.read_text())
                raise OSError("injected")
            atomic_write(path, data)
        with patch("claude_store.atomic_write", fail_parent), self.assertRaises(OSError):
            self.store.save(self.identifier, opened["version"], opened["source"], agent_drafts=drafts)
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(other.read_bytes(), original_other)
        self.assertEqual(self.path.read_text(), opened["source"])
        opened = self.store.open(self.identifier)
        first.write_bytes(before + b"\n")
        with self.assertRaises(StoreError):
            self.store.create_edited_copy(self.identifier, opened["version"], opened["source"],
                                           opened["source"], agent_drafts=drafts)
        self.assertEqual(self.store.sidebar()["total"], 1)

    def test_group_copy_write_failure_cleans_destination(self):
        first, other, opened, drafts = self.make_group()
        before = set(self.path.parent.iterdir())
        def fail_child(path, data):
            if path.name == other.name:
                raise OSError("injected")
            atomic_write(path, data)
        with patch("claude_store.atomic_write", fail_child), self.assertRaises(OSError):
            self.store.create_edited_copy(self.identifier, opened["version"], opened["source"],
                                          opened["source"], agent_drafts=drafts)
        self.assertEqual(before, set(self.path.parent.iterdir()))
        self.assertIn("final answer", first.read_text())

    def test_discovery_and_open_are_read_only(self):
        before = self.path.read_bytes()
        sidebar = self.store.sidebar()
        self.assertEqual(sidebar["total"], 1)
        self.assertEqual(sidebar["groups"][0]["name"], "example")
        opened = self.store.open(self.identifier)
        self.assertEqual(opened["info"]["provider"], "claude")
        self.assertEqual(opened["source"].encode(), before)
        self.assertEqual(self.path.read_bytes(), before)

    def test_backup_title_and_deletion_use_only_selected_snapshot(self):
        first = self.store.backup(self.identifier)
        second = self.store.backup(self.identifier)
        self.path.write_bytes(serialize(self.records).replace(b"question one", b"later prompt"))
        rows = self.store.backups(self.identifier)["rows"]
        row = next(row for row in rows if row["backupId"] == first["backupId"])
        self.assertEqual(row["title"], f"example · {SESSION} · question one")
        self.assertTrue(row["deletable"])
        originals = {p: self.store.read(p) for p in self.store.files(self.path)}
        self.store.delete_backup(first["backupId"])
        self.assertFalse(Path(first["backupPath"]).exists())
        self.assertTrue(Path(second["backupPath"]).exists())
        for path, data in originals.items():
            self.assertEqual(self.store.read(path), data)
        self.assertEqual(len(self.store.backups(self.identifier)["rows"]), 1)

    def test_incomplete_backup_and_copy_journals_cannot_be_deleted(self):
        for status, kind in (("prepared", "save"), ("snapshot", "copy")):
            backup = self.store.backup(self.identifier)
            directory = Path(backup["backupPath"])
            manifest = json.loads((directory / "journal.json").read_text())
            manifest.update(status=status, kind=kind)
            (directory / "journal.json").write_text(json.dumps(manifest))
            with self.assertRaises(StoreError):
                self.store.delete_backup(backup["backupId"])
            self.assertTrue(directory.is_dir())

    def test_text_edits_preserve_signature_tools_and_unknown_records(self):
        opened = self.store.open(self.identifier)
        records = self.draft()
        records[2]["message"]["content"][1]["text"] = "edited answer"
        result = self.store.save(self.identifier, opened["version"], serialize(records).decode())
        saved = parse(result["source"], SESSION)
        assistant = next(r for r in saved if r.get("uuid") == ASSISTANT)
        self.assertEqual(assistant["message"]["content"][0]["signature"], "keep-signature")
        self.assertEqual(assistant["message"]["content"][2]["id"], "tool-one")
        self.assertEqual(assistant["message"]["content"][1]["text"], "edited answer")
        self.assertNotIn("requestRef", assistant)
        self.assertFalse(any(r["type"].startswith("api-request") for r in saved))
        self.assertIn(self.records[-1], saved)
        self.assertTrue((Path(result["backup"]) / "before-0.bin").exists())
        index = json.loads((self.path.parent / "sessions-index.json").read_text())
        self.assertEqual(index["entries"][1]["firstPrompt"], "unrelated")
        self.assertEqual(index["entries"][0]["extra"], "preserve")

    def test_prompt_edit_updates_only_matching_input_history(self):
        opened = self.store.open(self.identifier)
        records = self.draft()
        records[1]["message"]["content"] = "edited question"
        self.store.save(self.identifier, opened["version"], serialize(records).decode())
        history = [json.loads(line) for line in (self.home / "history.jsonl").read_text().splitlines()]
        self.assertEqual(history[0]["display"], "edited question")
        self.assertEqual(history[1]["display"], "unrelated")
        self.assertEqual(history[2]["display"], "question one")
        index = json.loads((self.path.parent / "sessions-index.json").read_text())
        self.assertEqual(index["entries"][0]["firstPrompt"], "edited question")

    def test_delete_reconnects_chain_and_removes_orphan_result(self):
        opened = self.store.open(self.identifier)
        records = [r for r in self.draft() if r.get("uuid") != ASSISTANT]
        result = self.store.save(self.identifier, opened["version"], serialize(records).decode())
        saved = parse(result["source"], SESSION)
        self.assertFalse(any(r.get("uuid") in (ASSISTANT, RESULT) for r in saved))
        self.assertEqual(next(r for r in saved if r.get("uuid") == FINAL)["parentUuid"], USER)
        self.assertEqual(saved[-1]["leafUuid"], FINAL)

    def test_deleted_prompt_becomes_null_parent_and_history_entry_removed(self):
        opened = self.store.open(self.identifier)
        records = [r for r in self.draft() if r.get("uuid") != USER]
        result = self.store.save(self.identifier, opened["version"], serialize(records).decode())
        self.assertIsNone(next(r for r in parse(result["source"], SESSION)
                               if r.get("uuid") == ASSISTANT)["parentUuid"])
        history = [json.loads(line) for line in (self.home / "history.jsonl").read_text().splitlines()]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["sessionId"], "other")

    def test_invalid_parent_foreign_session_and_signed_edits_rejected(self):
        opened = self.store.open(self.identifier)
        for mutate in (
            lambda rows: rows[1].update(parentUuid=FINAL),
            lambda rows: rows[1].update(sessionId="other"),
            lambda rows: rows[2]["message"]["content"][0].update(signature="changed"),
        ):
            records = self.draft()
            mutate(records)
            with self.assertRaises(StoreError):
                self.store.save(self.identifier, opened["version"], serialize(records).decode())
        self.assertEqual(self.path.read_bytes(), serialize(self.records))

    def test_active_session_rejects_write_but_allows_independent_copy(self):
        (self.home / "sessions").mkdir()
        (self.home / "sessions" / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SESSION}))
        opened = self.store.open(self.identifier)
        originals = {p: p.read_bytes() for p in self.store.files(self.path)}
        with self.assertRaises(StoreError) as error:
            self.store.save(self.identifier, opened["version"], opened["source"])
        self.assertEqual(error.exception.code, "writer_locked")
        copied = self.store.create_edited_copy(self.identifier, opened["version"], opened["source"], opened["source"])
        new = self.store.open(copied["threadId"])
        self.assertNotEqual(new["info"]["metadata"]["sessionId"], SESSION)
        self.assertIn("编辑副本", new["info"]["metadata"]["name"])
        for p, value in originals.items():
            self.assertEqual(p.read_bytes(), value)

    def test_non_utf8_process_arguments_allow_save_when_claude_is_inactive(self):
        self.store.check_processes = True
        opened = self.store.open(self.identifier)
        result = subprocess.CompletedProcess(
            ["ps"], 0, stdout=b"/usr/bin/unrelated unrelated \xe4\xb8\n", stderr=b"\xff")
        with patch("claude_store.subprocess.run", return_value=result) as run:
            saved = self.store.save(self.identifier, opened["version"], opened["source"])
        self.assertIn("backup", saved)
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("text", run.call_args.kwargs)
        self.assertTrue(run.call_args.kwargs["capture_output"])

    def test_non_utf8_process_arguments_do_not_hide_active_claude(self):
        self.store.check_processes = True
        opened = self.store.open(self.identifier)
        before = {p: p.read_bytes() for p in self.store.files(self.path)}
        for process in (
            b"/usr/local/bin/claude claude --resume session",
            b"/Users/example/.local/share/claude/versions/2.1.311",
            b"node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js",
        ):
            with self.subTest(process=process):
                result = subprocess.CompletedProcess(
                    ["ps"], 0, stdout=b"/usr/bin/other other \xff\n" + process + b" \xe4\xb8\n",
                    stderr=b"\xff")
                with patch("claude_store.subprocess.run", return_value=result):
                    with self.assertRaises(StoreError) as error:
                        self.store.save(self.identifier, opened["version"], opened["source"])
                self.assertEqual(error.exception.code, "writer_locked")
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)

    def test_process_check_failure_still_blocks_writes(self):
        self.store.check_processes = True
        for result in (
            subprocess.CompletedProcess(["ps"], 1, stdout=b"", stderr=b"\xff"),
            OSError("process list unavailable"),
            subprocess.TimeoutExpired(["ps"], 5),
        ):
            with self.subTest(result=result):
                kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch("claude_store.subprocess.run", **kwargs):
                    with self.assertRaisesRegex(StoreError, "无法检查 Claude 进程") as error:
                        self.store.assert_inactive()
                self.assertEqual(error.exception.status, 503)

    def test_conversation_and_history_decoding_remain_strict(self):
        original = self.path.read_bytes()
        self.path.write_bytes(original + b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            self.store.open(self.identifier)
        self.path.write_bytes(original)
        history = self.home / "history.jsonl"
        history.write_bytes(history.read_bytes() + b"\xff")
        opened = self.store.open(self.identifier)
        with self.assertRaises(UnicodeDecodeError):
            self.store.save(self.identifier, opened["version"], opened["source"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_changed_file_and_sidecar_rejected(self):
        opened = self.store.open(self.identifier)
        (self.home / "history.jsonl").write_bytes(serialize([{"display": "external"}]))
        with self.assertRaisesRegex(StoreError, "外部修改"):
            self.store.save(self.identifier, opened["version"], opened["source"])

    def test_backup_restore_and_rollback(self):
        backup = self.store.backup(self.identifier)
        opened = self.store.open(self.identifier)
        records = self.draft()
        records[1]["message"]["content"] = "new question"
        changed = self.store.save(self.identifier, opened["version"], serialize(records).decode())
        restored = self.store.restore(self.identifier, changed["version"], backup["backupId"])
        self.assertEqual(next(r for r in parse(restored["source"], SESSION)
                              if r.get("uuid") == USER)["message"]["content"], "question one")
        opened = self.store.open(self.identifier)
        originals = {p: p.read_bytes() for p in self.store.files(self.path)}
        calls = 0
        def fail_index(path, data, *args):
            nonlocal calls
            if path == self.path.parent.resolve() / "sessions-index.json" and calls == 0:
                calls += 1
                raise OSError("fixture write failure")
            return atomic_write(path, data, *args)
        with patch("claude_store.atomic_write", side_effect=fail_index):
            with self.assertRaisesRegex(OSError, "fixture write failure"):
                self.store.save(self.identifier, opened["version"], opened["source"])
        for p, value in originals.items():
            self.assertEqual(p.read_bytes(), value)

    def test_path_escape_and_bad_backup_id(self):
        for identifier in ("../" + SESSION, "project-a/../../secret", "project-a/" + SESSION + "/more"):
            with self.assertRaises(StoreError):
                self.store.open(identifier)
        with self.assertRaises(StoreError):
            self.store.restore(self.identifier, "version", "../bad")

    def test_unicode_line_separator_and_duplicate_request_tool_snapshots(self):
        records = self.draft()
        records[1]["message"]["content"] = "before\u2028after"
        source = serialize(records).decode()
        prepared, _, _ = prepare(source, source, SESSION)
        self.assertEqual(next(r for r in prepared if r.get("uuid") == USER)["message"]["content"], "before\u2028after")

    def test_restore_reinstates_deleted_input_without_reverting_other_sessions(self):
        backup = self.store.backup(self.identifier)
        opened = self.store.open(self.identifier)
        records = [r for r in self.draft() if r.get("uuid") != USER]
        changed = self.store.save(self.identifier, opened["version"], serialize(records).decode())
        history_path = self.home / "history.jsonl"
        history = [json.loads(line) for line in history_path.read_text().splitlines()]
        history.append({"sessionId": "new-other", "project": "/other", "display": "new entry", "timestamp": 4})
        history_path.write_bytes(serialize(history))
        current = self.store.open(self.identifier)
        self.store.restore(self.identifier, current["version"], backup["backupId"])
        restored = [json.loads(line) for line in history_path.read_text().splitlines()]
        self.assertEqual(restored[0]["display"], "question one")
        self.assertIn(history[-1], restored)

    def test_duplicate_session_uuid_in_another_project_is_isolated(self):
        directory = self.home / "projects" / "project-b"
        directory.mkdir()
        other = self.draft()
        for record in other:
            if "cwd" in record:
                record["cwd"] = "/workspace/other"
        other_path = directory / (SESSION + ".jsonl")
        other_path.write_bytes(serialize(other))
        before = other_path.read_bytes()
        self.assertEqual(self.store.sidebar()["total"], 2)
        opened = self.store.open(self.identifier)
        draft = self.draft()
        draft[1]["message"]["content"] = "only project a"
        self.store.save(self.identifier, opened["version"], serialize(draft).decode())
        self.assertEqual(other_path.read_bytes(), before)

    def test_incomplete_journal_blocks_further_writes(self):
        backup = self.store.backup(self.identifier)
        path = Path(backup["backupPath"]) / "journal.json"
        entry = json.loads(path.read_text())
        entry["status"] = "prepared"
        path.write_text(json.dumps(entry))
        opened = self.store.open(self.identifier)
        with self.assertRaisesRegex(StoreError, "未完成"):
            self.store.save(self.identifier, opened["version"], opened["source"])

    def test_unknown_message_field_is_preserved(self):
        records = self.draft()
        records.append({"type": "future-metadata", "message": "not a conversation object"})
        source = serialize(records).decode()
        output, _, _ = prepare(source, source, SESSION)
        self.assertIn(records[-1], output)

    def test_duplicate_tool_snapshots_are_not_treated_as_corruption(self):
        records = self.draft()
        duplicate = {"type": "assistant", "uuid": "55555555-5555-4555-8555-555555555555",
                     "parentUuid": ASSISTANT, "sessionId": SESSION, "message": {
                         "role": "assistant", "id": "api-message", "content": [
                             {"type": "tool_use", "id": "tool-one", "name": "Read", "input": {"file_path": "updated.txt"}}]}}
        records.insert(3, duplicate)
        records[4]["parentUuid"] = duplicate["uuid"]
        source = serialize(records).decode()
        output, _, _ = prepare(source, source, SESSION)
        self.assertIn(duplicate, output)
        self.assertTrue(any(r.get("uuid") == RESULT for r in output))

    def test_invalid_parent_type_and_new_forged_signature_rejected(self):
        records = self.draft()
        records[1]["parentUuid"] = []
        with self.assertRaisesRegex(StoreError, "parentUuid"):
            prepare(serialize(records).decode(), serialize(self.records).decode(), SESSION)
        records = self.draft()
        records[2]["uuid"] = "55555555-5555-4555-8555-555555555555"
        records[2]["message"]["content"][0]["signature"] = "forged"
        with self.assertRaisesRegex(StoreError, "伪造"):
            prepare(serialize(records).decode(), serialize(self.records).decode(), SESSION)

    def test_external_snake_case_session_metadata_is_not_ownership(self):
        records = self.draft()
        external = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        records[1]["session_id"] = external
        self.path.write_bytes(serialize(records))
        opened = self.store.open(self.identifier)
        copy = self.store.create_edited_copy(self.identifier, opened["version"], opened["source"], opened["source"])
        copied = self.store.open(copy["threadId"])
        user = next(r for r in parse(copied["source"], copied["info"]["metadata"]["sessionId"])
                    if r.get("uuid") == USER)
        self.assertEqual(user["session_id"], external)
        self.assertNotEqual(user["sessionId"], SESSION)


if __name__ == "__main__":
    unittest.main()
