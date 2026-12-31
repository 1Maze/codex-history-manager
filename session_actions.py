"""Archive and delete one versioned local session under its provider's write lock."""

import contextlib
import json
import os
from pathlib import Path
import re
import time

from store import (HISTORY_TABLES, ROLLOUT_IDENTITY, UUID_PATTERN, StoreError,
                   atomic_write, connect, encode, fingerprint, path_key)


def archive_marker(store, identifier):
    # Claude local flags and legacy Antigravity flags awaiting native sync.
    return store.home / ".chat-sync-archive" / fingerprint(identifier.encode())


def copy_options(store, provider, identifier, version):
    """Suggest a short title, including versions made from an older branch."""
    with store.mutex:
        snap = store.snapshots.get(version) if isinstance(version, str) else None
        if not snap or snap.get("threadId" if provider == "codex" else "id") != identifier:
            raise StoreError("会话快照已失效，请重新读取。", 409)
        if provider == "codex":
            meta, _ = store.thread(identifier)
            archived = bool(meta["archived"])
        else:
            meta = snap["metadata"]
            archived = bool(meta.get("archived")) or archive_marker(store, identifier).is_file()
        base = " ".join((meta.get("name") or meta.get("title") or "未命名会话").split())
        number, legacy_copies = 1, 0
        while match := re.search(r" · (?:编辑副本|对话截选|恢复副本|V([1-9][0-9]{0,8}))$", base):
            if match[1]:
                number = max(number, int(match[1]))
            else:
                legacy_copies += 1
            base = base[:match.start()].rstrip()
        number += legacy_copies
        base = base[:120].rstrip() or "未命名会话"
        prefix = base + " · V"
        # Sidebar titles include archived sessions, even when their projects are collapsed.
        for group in store.sidebar(query=prefix, limit=1000000)["groups"]:
            for row in group["threads"]:
                title = row["title"]
                if title.startswith(prefix) and re.fullmatch("[1-9][0-9]{0,8}", title[len(prefix):]):
                    number = max(number, int(title[len(prefix):]))
        return {"base": base, "title": prefix + str(number + 1), "archived": archived}


def mark_missing_sessions(store, provider, rows):
    """In-place restore needs an existing session, even for pre-deletion snapshots."""
    missing = set()
    for identifier in {row["threadId"] for row in rows if isinstance(row.get("threadId"), str)}:
        try:
            if provider == "codex":
                store.thread(identifier)
            elif provider == "claude":
                store.session(identifier)
            else:
                store.conversation_path(identifier)
        except (StoreError, OSError):
            missing.add(identifier)
    for row in rows:
        if isinstance(row.get("threadId"), str) and row["threadId"] in missing:
            row.update(restorable=False, sessionMissing=True)


def change_session(store, maintenance, provider, action, identifier, version, confirmation=None, *, after_copy=False):
    if action not in ("archive", "unarchive", "delete"):
        raise StoreError("未知会话操作。")
    if action == "delete" and confirmation != "删除会话":
        raise StoreError("请完整输入“删除会话”后再确认。", 400)
    if not isinstance(identifier, str) or not identifier or not isinstance(version, str):
        raise StoreError("缺少会话 ID 或版本。")
    with store.mutex:
        snap = store.snapshots.get(version)
        if not snap or snap.get("threadId" if provider == "codex" else "id") != identifier:
            raise StoreError("会话快照已失效，请重新读取。", 409)
        if provider == "codex":
            if not re.fullmatch(UUID_PATTERN, identifier, re.I) or identifier in store.blocked:
                raise StoreError("会话 ID 无效或存在未完成的恢复记录。", 409)
            with store.writer_lock(identifier):
                meta, path = store.thread(identifier)
                _check_codex(store, identifier, snap, meta, path)
                if action == "delete":
                    result = _delete_codex(store, maintenance, identifier, snap, path)
                else:
                    result = _archive_codex(store, identifier, meta, path, action == "archive")
        else:
            with store.writer():
                marker = archive_marker(store, identifier)
                if marker.parent.is_symlink() or marker.is_symlink():
                    raise StoreError("归档标记路径无效。", 409)
                if action != "delete" and provider == "antigravity":
                    archived = action == "archive"
                    # Undoing an old workbench-only flag need not touch a live conversation.
                    if archived or not marker.exists() or snap["metadata"].get("archived"):
                        store.set_archived(identifier, snap, archived)
                    marker.unlink(missing_ok=True)
                    result = {"archived": archived}
                elif action != "delete":
                    path = store.session(identifier)[0]
                    if path != snap["path"]:
                        raise StoreError("会话路径发生变化，请刷新。", 409)
                    if action == "archive":
                        if after_copy:
                            store.assert_inactive()
                            store.check_agents(snap)
                            data = store.read(path)
                            if data is None or fingerprint(data) != snap["hashes"][str(path)]:
                                raise StoreError("上一版有新内容，已保留在原项目。", 409)
                        marker.parent.mkdir(mode=0o700, exist_ok=True)
                        atomic_write(marker, b"")
                    else:
                        marker.unlink(missing_ok=True)
                    result = {"archived": action == "archive"}
                elif provider == "claude":
                    result = _delete_claude(store, identifier, snap, marker)
                else:
                    result = _delete_antigravity(store, identifier, snap, marker)
        store.snapshots.pop(version, None)
        return result


def _check_codex(store, identifier, snap, meta, path):
    original = Path(meta["rollout_path"]).expanduser()
    if original.is_symlink() or path.suffix != ".jsonl":
        raise StoreError("无法确认会话文件路径。", 409)
    raw = path.read_bytes()
    store.check_baseline(identifier, snap, meta, path, raw)
    first = json.loads(raw.split(b"\n", 1)[0])
    identity = ROLLOUT_IDENTITY.fullmatch(path.name)
    if (first.get("type") != "session_meta" or first["payload"].get("id") != identifier
            or identity and identity[1].lower() != identifier.lower()):
        raise StoreError("会话 ID 与文件不一致。", 409)


def _archive_codex(store, identifier, meta, path, archived):
    if bool(meta["archived"]) == archived:
        raise StoreError("归档状态已变化，请刷新列表。", 409)
    root = store.home / ("archived_sessions" if archived else "sessions")
    folder = root
    date = re.match(r"rollout-(\d{4})-(\d{2})-(\d{2})T", path.name)
    if not archived and date:
        folder = root.joinpath(*date.groups())
    if root.is_symlink() or not path_key(folder.resolve()).is_relative_to(path_key(root.resolve())):
        raise StoreError("归档目标路径异常。", 409)
    target = folder / path.name
    move = not path_key(path).is_relative_to(path_key(root.resolve()))
    with connect(store.state_db) as db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute("UPDATE threads SET archived=?, archived_at=?, rollout_path=? "
                             "WHERE id=? AND archived=? AND rollout_path=?",
                             (int(archived), int(time.time()) if archived else None,
                              str(target if move else path), identifier, meta["archived"], meta["rollout_path"]))
        if updated.rowcount != 1:
            raise StoreError("会话已变化，请刷新列表。", 409)
        if move:
            folder.mkdir(parents=True, exist_ok=True)
            # Creating the new name must never overwrite an existing rollout.
            try:
                os.link(path, target)
            except FileExistsError:
                raise StoreError("目标位置已存在同名会话文件。", 409)
            try:
                path.unlink()
                db.commit()
            except Exception:
                if not path.exists():
                    os.link(target, path)
                target.unlink()
                raise
    return {"archived": archived}


def _commit_removal(directory, manifest, paths, db=None, updates=None):
    """Keep originals in the snapshot until the file changes and index commit succeed."""
    journal = directory / "journal.json"
    staged = [(path, directory / ("removed-" + str(i) + path.suffix)) for i, path in enumerate(paths)]
    manifest.update(status="prepared", removed=[{"path": str(p), "file": tmp.name} for p, tmp in staged])
    atomic_write(journal, encode(manifest).encode())
    moved, written = [], []
    try:
        for path, tmp in staged:
            if path.is_symlink() or not path.is_file() or tmp.exists():
                raise StoreError("会话文件发生变化，已停止删除。", 409)
            path.rename(tmp)
            moved.append((path, tmp))
        for path, (old, new) in (updates or {}).items():
            if path.read_bytes() != old:
                raise StoreError("会话索引发生变化，已停止删除。", 409)
            written.append((path, old, new))
            atomic_write(path, new)
        if db is not None:
            db.commit()
    except Exception:
        failed = False
        for path, old, new in reversed(written):
            try:
                current = path.read_bytes()
                if current == new:
                    atomic_write(path, old)
                elif current != old:
                    failed = True
            except OSError:
                failed = True
        for path, tmp in reversed(moved):
            try:
                if path.exists() or path.is_symlink():
                    failed = True
                else:
                    tmp.rename(path)
            except OSError:
                failed = True
        manifest["status"] = "recovery_required" if failed else "rolled_back"
        atomic_write(journal, encode(manifest).encode())
        if failed:
            raise StoreError(f"自动回滚未完成，请检查备份 {directory}", 500)
        raise
    manifest["status"] = "committed"
    try:
        atomic_write(journal, encode(manifest).encode())
    except OSError:
        return {"deleted": manifest["threadId"], "backupPath": str(directory), "journalPending": True}
    return {"deleted": manifest["threadId"], "backupPath": str(directory)}


def _codex_files(store, identifier, path, db):
    # A rotated thread can own multiple segments. Never take another thread's parent.
    paths = [path, *(p["path"] for p in store.lineage(identifier) if p["ownerId"] == identifier)]
    keys = {path_key(p) for p in paths}
    ids = {store.history_id(identifier, p).lower() for p in paths} | {identifier.lower()}
    for row in db.execute("SELECT id,rollout_path FROM threads WHERE id<>?", (identifier,)):
        if row["id"].lower() in ids or path_key(Path(row["rollout_path"]).expanduser().resolve()) in keys:
            raise StoreError("其他会话仍在使用该历史文件，不能删除。", 409)
    for root in ("sessions", "archived_sessions"):
        for other in (store.home / root).rglob("*.jsonl"):
            if other.is_symlink() or path_key(other.resolve()) in keys:
                continue
            if store.history_id("", other).lower() in ids:
                raise StoreError("存在重复的历史分段，不能删除。", 409)
            with other.open("rb") as handle:
                line = handle.readline()
            if b"history_base" not in line:
                continue
            base = json.loads(line).get("payload", {}).get("history_base") or {}
            if str(base.get("thread_id", "")).lower() in ids:
                raise StoreError("其他会话继承了这条会话的记录，请先处理子会话或改用归档。", 409)
    return paths, ids


def _delete_codex(store, maintenance, identifier, snap, path):
    with connect(store.state_db) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("ATTACH DATABASE ? AS history", (str(store.history_db),))
        db.execute("BEGIN IMMEDIATE")
        paths, ids = _codex_files(store, identifier, path, db)
        backup = maintenance.backup(identifier, kind="delete", _locked=True)
        directory = Path(backup["backupPath"])
        manifest = json.loads((directory / "journal.json").read_bytes())
        _check_codex(store, identifier, snap, *store.thread(identifier))
        for table in HISTORY_TABLES:
            db.executemany(f'DELETE FROM history."{table}" WHERE thread_id=?', [(key,) for key in ids])
        tables = {row[0] for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
        if "thread_spawn_edges" in tables:
            db.execute("DELETE FROM thread_spawn_edges WHERE child_thread_id=? OR parent_thread_id=?",
                       (identifier, identifier))
        if "thread_read_receipts" in tables:
            db.execute("DELETE FROM thread_read_receipts WHERE thread_id=?", (identifier,))
        if db.execute("DELETE FROM threads WHERE id=?", (identifier,)).rowcount != 1:
            raise StoreError("会话已不存在。", 409)
        return _commit_removal(directory, manifest, paths, db)


def _delete_claude(store, identifier, snap, marker):
    store.check_recovery(identifier)
    store.assert_inactive()
    path, session_id = store.session(identifier)
    project = identifier.split("/")[0]
    files = store.files(path)
    if (path != store.projects / project / (session_id + ".jsonl") or
            files[1:] != [path.parent / "sessions-index.json", store.home / "history.jsonl"]):
        raise StoreError("Claude 会话或索引路径异常。", 409)
    originals = {p: store.read(p) for p in files}
    hashes = {str(p): fingerprint(data) if data is not None else None for p, data in originals.items()}
    if hashes != snap["hashes"]:
        raise StoreError("Claude 会话或索引已变化，请重新读取。", 409)
    _, index_path, history_path = files
    updates = {}
    if originals[index_path] is not None:
        index = json.loads(originals[index_path])
        if not isinstance(index, dict) or not isinstance(index.get("entries"), list):
            raise StoreError("无法识别 Claude 会话索引。", 409)
        index["entries"] = [row for row in index["entries"]
                            if not isinstance(row, dict) or row.get("sessionId") != session_id]
        updates[index_path] = (originals[index_path], (json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode())
    if originals[history_path] is not None:
        retained = []
        for line in originals[history_path].splitlines(keepends=True):
            row = json.loads(line) if line.strip() else {}
            if not isinstance(row, dict) or row.get("sessionId") != session_id or row.get("project") != snap["metadata"]["cwd"]:
                retained.append(line)
        updates[history_path] = (originals[history_path], b"".join(retained))
    directory, manifest = store.backup_data(identifier, originals, "delete")
    store.assert_inactive()
    store.check(originals)
    result = _commit_removal(directory, manifest, [path] + ([marker] if marker.exists() else []), updates=updates)
    store.catalog_cache.pop(path, None)
    return result


def _delete_antigravity(store, identifier, snap, marker):
    store._check_recovery(identifier)
    store.assert_unlocked(identifier)
    path = store.conversation_path(identifier)
    if path != store.conversations_dir / (identifier + ".db") or store.summaries_db.is_symlink():
        raise StoreError("Antigravity 会话或索引路径异常。", 409)
    data = store._read_db_state(path)
    if path != snap["path"] or store._db_fingerprint(data) != snap["dbHash"]:
        raise StoreError("Antigravity 会话已变化，请重新读取。", 409)
    directory, manifest = store._backup_db(identifier, path, snap["metadata"],
        "".join(encode(record) + "\n" for record in snap["records"]), "delete")
    with contextlib.ExitStack() as stack:
        db = None
        if store.summaries_db.is_file():
            db = stack.enter_context(connect(store.summaries_db))
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (identifier,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversations_fts'").fetchone():
                db.execute("DELETE FROM conversations_fts WHERE conversation_id=?", (identifier,))
        store.assert_unlocked(identifier)
        if store._db_fingerprint(store._read_db_state(path)) != snap["dbHash"]:
            raise StoreError("Antigravity 会话已变化，请重新读取。", 409)
        annotation = store.annotations_dir / (identifier + ".pbtxt")
        if store.owned(annotation) != annotation:
            raise StoreError("Antigravity 标注文件路径异常。", 409)
        files = [path, annotation, marker]
        files.extend(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
        result = _commit_removal(directory, manifest, [p for p in files if p.exists()], db)
    store.catalog_cache.pop(identifier, None)
    return result
