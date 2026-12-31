"""Antigravity (Gemini) local SQLite/Protobuf conversation editing, backup, and restore."""

import contextlib
import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
import threading
import time
from urllib.parse import unquote, urlparse
import uuid

from backup_management import backup_deletable, backup_title, delete_backup as delete_backup_directory
from session_actions import archive_marker
from recovery import ExcerptMixin, message_turns
from store import (
    ClosingConnection,
    StoreError,
    atomic_write,
    backup_database,
    connect,
    encode,
    fingerprint,
    jsonl_lines,
    try_lock_file,
    unlock_file,
)


UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
MAX_BYTES = 180 * 1024 * 1024

STEP_USER_INPUT = 14
STEP_PLANNER_RESPONSE = 15
STEP_AGENT_MESSAGE = 101
STEP_TOOL_CALL = 132


# ---------------------------------------------------------------------------
# Pure-Python lossless Protobuf wire-format codec
# ---------------------------------------------------------------------------

def pb_encode_varint(value):
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def pb_decode_varint(data, pos):
    result, shift, length = 0, 0, len(data)
    while pos < length:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def pb_decode(data):
    """Decode protobuf wire bytes into [(field_number, wire_type, value), ...]."""
    pos, length = 0, len(data)
    fields = []
    while pos < length:
        tag, pos = pb_decode_varint(data, pos)
        field_num, wire_type = tag >> 3, tag & 7
        if field_num == 0:
            raise ValueError("invalid field number 0")
        if wire_type == 0:
            value, pos = pb_decode_varint(data, pos)
            fields.append((field_num, 0, value))
        elif wire_type == 1:
            if pos + 8 > length:
                raise ValueError("truncated 64-bit field")
            fields.append((field_num, 1, data[pos:pos + 8]))
            pos += 8
        elif wire_type == 2:
            size, pos = pb_decode_varint(data, pos)
            if pos + size > length:
                raise ValueError("truncated length-delimited field")
            fields.append((field_num, 2, data[pos:pos + size]))
            pos += size
        elif wire_type == 5:
            if pos + 4 > length:
                raise ValueError("truncated 32-bit field")
            fields.append((field_num, 5, data[pos:pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire_type}")
    return fields


def pb_encode(fields):
    parts = []
    for field_num, wire_type, value in fields:
        parts.append(pb_encode_varint((field_num << 3) | wire_type))
        if wire_type == 0:
            parts.append(pb_encode_varint(value))
        elif wire_type in (1, 5):
            parts.append(value)
        elif wire_type == 2:
            parts.append(pb_encode_varint(len(value)))
            parts.append(value)
        else:
            raise ValueError(f"unsupported wire type {wire_type}")
    return b"".join(parts)


def pb_decode_packed_varints(data):
    pos, length, values = 0, len(data), []
    while pos < length:
        value, pos = pb_decode_varint(data, pos)
        values.append(value)
    return values


def pb_encode_packed_varints(values):
    return b"".join(pb_encode_varint(v) for v in values)


def pb_first(fields, field_num, wire_type=None):
    for fn, wt, val in fields:
        if fn == field_num and (wire_type is None or wt == wire_type):
            return val
    return None


def pb_all(fields, field_num, wire_type=None):
    return [val for fn, wt, val in fields if fn == field_num and (wire_type is None or wt == wire_type)]


def pb_set(fields, field_num, wire_type, value):
    """Replace first matching field (dropping duplicates) or append; remove if value is None."""
    result, placed = [], False
    for fn, wt, val in fields:
        if fn == field_num:
            if value is not None and not placed:
                result.append((field_num, wire_type, value))
                placed = True
        else:
            result.append((fn, wt, val))
    if value is not None and not placed:
        result.append((field_num, wire_type, value))
    return result


def pb_str(raw):
    return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else ""


def pb_timestamp_iso(blob):
    if not blob:
        return ""
    try:
        fields = pb_decode(blob)
    except ValueError:
        return ""
    seconds = pb_first(fields, 1, 0)
    nanos = pb_first(fields, 2, 0) or 0
    if not isinstance(seconds, int) or seconds <= 0:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(seconds + nanos / 1e9, tz=datetime.timezone.utc)
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return ""


def pb_timestamp_ns(blob):
    if not blob:
        return 0
    try:
        fields = pb_decode(blob)
    except ValueError:
        return 0
    seconds = pb_first(fields, 1, 0)
    nanos = pb_first(fields, 2, 0) or 0
    if not isinstance(seconds, int) or seconds <= 0:
        return 0
    return seconds * 1_000_000_000 + nanos


# ---------------------------------------------------------------------------
# Workspace URI & annotation helpers
# ---------------------------------------------------------------------------

def uri_to_path(uri):
    if not isinstance(uri, str) or not uri:
        return ""
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        path = unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        return path
    return uri


def folder_name(path):
    if not path:
        return "未分组项目"
    normalized = path.replace("\\", "/").rstrip("/")
    return PurePosixPath(normalized).name or normalized


def project_key_for(path):
    if not path:
        return "antigravity:default"
    normalized = path.replace("\\", "/").rstrip("/")
    if re.match(r"^[A-Za-z]:/", normalized):
        normalized = normalized[0].lower() + normalized[1:]
    return "antigravity:" + normalized


def parse_pbtxt_title(text):
    match = re.search(r'\btitle\s*:\s*"((?:\\.|[^"\\])*)"', text)
    if not match:
        return ""
    try:
        return json.loads('"' + match.group(1) + '"')
    except ValueError:
        return match.group(1)


# Match only top-level annotation fields. Titles and map entries may contain
# literal strings such as "archived:true" and must survive a round trip.
_ANNOTATION_TOKEN = re.compile(
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|#[^\n]*|[{}<>]|'''
    r'\barchived\s*:\s*(?P<flag>true|false|1|0)\b[,;]?|'
    r'\barchival_status_timestamp\s*:?\s*(?:\{[^{}]*\}|<[^<>]*>)[,;]?')


def archive_fields(text):
    depth = 0
    for token in _ANNOTATION_TOKEN.finditer(text):
        if token[0] in ("{", "<"):
            depth += 1
        elif token[0] in ("}", ">"):
            depth -= 1
        elif not depth and token[0].startswith("archiv"):
            yield token


def annotation_archive_state(text, fallback=False):
    return next((t["flag"] in ("true", "1") for t in archive_fields(text) if t["flag"]), fallback)


def set_annotation_archive(text, archived, seconds, nanos):
    for token in reversed(list(archive_fields(text))):
        text = text[:token.start()] + text[token.end():]
    return (text.rstrip() + f"\narchived:{str(archived).lower()}  "
            f"archival_status_timestamp:{{seconds:{seconds}  nanos:{nanos}}}\n")


def summary_archived(raw):
    try:
        annotations = pb_first(pb_decode(raw or b""), 15, 2)
        return bool(pb_first(pb_decode(annotations or b""), 4, 0))
    except ValueError:
        return False


def format_pbtxt_title(title):
    escaped = json.dumps(str(title), ensure_ascii=False)
    now = datetime.datetime.now(datetime.timezone.utc)
    seconds = int(now.timestamp())
    nanos = now.microsecond * 1000
    return f"title:{escaped}  last_user_view_time:{{seconds:{seconds}  nanos:{nanos}}}\n"


# ---------------------------------------------------------------------------
# Step <-> JSONL conversion and surgical binary patching
# ---------------------------------------------------------------------------

def _decode_user_f19(blob):
    fields = pb_decode(blob)
    user_response = pb_first(fields, 2, 2)
    items = pb_all(fields, 3, 2)
    attachments = 0
    item_texts = []
    for item in items:
        try:
            sub = pb_decode(item)
        except ValueError:
            attachments += 1
            continue
        has_attachment = any(fn != 1 for fn, _, _ in sub)
        if has_attachment:
            attachments += 1
        t = pb_first(sub, 1, 2)
        if t is not None:
            item_texts.append(pb_str(t))
    text = pb_str(user_response) if user_response is not None else "".join(item_texts)
    return text, attachments, "".join(item_texts)


def _decode_planner_f20(blob):
    fields = pb_decode(blob)
    resp = pb_first(fields, 1, 2)
    mod_resp = pb_first(fields, 8, 2)
    text = pb_str(resp if resp is not None else mod_resp)
    thinking_raw = pb_first(fields, 3, 2)
    thinking = pb_str(thinking_raw) if thinking_raw is not None else None
    tool_calls = []
    for tc_raw in pb_all(fields, 7, 2):
        try:
            tc_fields = pb_decode(tc_raw)
        except ValueError:
            continue
        tool_calls.append({
            "id": pb_str(pb_first(tc_fields, 1, 2)),
            "name": pb_str(pb_first(tc_fields, 2, 2)),
            "arguments": pb_str(pb_first(tc_fields, 3, 2)),
        })
    has_sig = pb_first(fields, 14, 2) is not None
    return text, thinking, tool_calls, has_sig


def _decode_tool_step(meta_fields, payload_fields):
    call_id, tool_name, arguments, output = "", "", "", ""
    f4 = pb_first(meta_fields, 4, 2)
    if f4 is not None:
        try:
            call_fields = pb_decode(f4)
            call_id = pb_str(pb_first(call_fields, 1, 2))
            tool_name = pb_str(pb_first(call_fields, 2, 2))
            arguments = pb_str(pb_first(call_fields, 3, 2))
        except ValueError:
            pass
    f140 = pb_first(payload_fields, 140, 2)
    if f140 is not None:
        try:
            tool_fields = pb_decode(f140)
            res_raw = pb_first(tool_fields, 2, 2)
            if res_raw is not None:
                res_fields = pb_decode(res_raw)
                output = pb_str(pb_first(res_fields, 1, 2))
        except ValueError:
            pass
    return call_id, tool_name, arguments, output


def step_to_record(row, cwd=""):
    idx = row["idx"]
    step_type = row["step_type"]
    status = row["status"]
    step_format = row["step_format"]
    payload_bytes = row["step_payload"] or b""
    meta_bytes = row["metadata"] or b""

    payload_fields = []
    meta_fields = []
    if step_format == 0 and payload_bytes:
        try:
            payload_fields = pb_decode(payload_bytes)
        except ValueError:
            payload_fields = []
    if meta_bytes:
        try:
            meta_fields = pb_decode(meta_bytes)
        except ValueError:
            meta_fields = []
    elif payload_fields:
        f5 = pb_first(payload_fields, 5, 2)
        if f5:
            try:
                meta_fields = pb_decode(f5)
            except ValueError:
                meta_fields = []

    timestamp = pb_timestamp_iso(pb_first(meta_fields, 1, 2))
    step_id = pb_str(pb_first(meta_fields, 35, 2))

    base = {
        "idx": idx,
        "stepType": step_type,
        "status": status,
        "stepId": step_id,
        "timestamp": timestamp,
    }
    if cwd:
        base["cwd"] = cwd

    if step_type == STEP_USER_INPUT:
        f19 = pb_first(payload_fields, 19, 2)
        text, attachments = "", 0
        if f19 is not None:
            try:
                text, attachments, _ = _decode_user_f19(f19)
            except ValueError:
                pass
        return {"type": "user", **base, "role": "user", "text": text, "attachments": attachments}

    if step_type == STEP_PLANNER_RESPONSE:
        f20 = pb_first(payload_fields, 20, 2)
        text, thinking, tool_calls, has_sig = "", None, [], False
        if f20 is not None:
            try:
                text, thinking, tool_calls, has_sig = _decode_planner_f20(f20)
            except ValueError:
                pass
        rec = {"type": "assistant", **base, "role": "assistant", "text": text}
        if thinking is not None:
            rec["thinking"] = thinking
        if tool_calls:
            rec["toolCalls"] = tool_calls
        if has_sig:
            rec["hasSignature"] = True
        return rec

    if step_type == STEP_TOOL_CALL:
        call_id, tool_name, arguments, output = _decode_tool_step(meta_fields, payload_fields)
        return {
            "type": "tool",
            **base,
            "callId": call_id,
            "toolName": tool_name,
            "arguments": arguments,
            "output": output,
        }

    if step_type == STEP_AGENT_MESSAGE:
        text = ""
        f114 = pb_first(payload_fields, 114, 2)
        if f114 is not None:
            try:
                sub = pb_decode(f114)
                text = pb_str(pb_first(sub, 1, 2))
            except ValueError:
                pass
        return {"type": "agent_message", **base, "text": text}

    return {"type": f"step_{step_type}", **base}


def _patch_user_f19(f19_bytes, new_text):
    fields = pb_decode(f19_bytes)
    orig_text, attachments, orig_joined_items = _decode_user_f19(f19_bytes)
    encoded_full = new_text.encode("utf-8")
    fields = pb_set(fields, 2, 2, encoded_full)

    if attachments == 0:
        item_bytes = pb_encode([(1, 2, encoded_full)])
        new_fields = []
        placed = False
        for fn, wt, val in fields:
            if fn == 3 and wt == 2:
                if not placed:
                    new_fields.append((3, 2, item_bytes))
                    placed = True
            else:
                new_fields.append((fn, wt, val))
        if not placed:
            new_fields.append((3, 2, item_bytes))
        return pb_encode(new_fields)

    # Preserve mention / media attachment items untouched; update only text item(s).
    item_text = new_text
    if orig_joined_items and orig_text.endswith(orig_joined_items):
        prefix = orig_text[:-len(orig_joined_items)]
        if prefix and new_text.startswith(prefix):
            item_text = new_text[len(prefix):]
    elif not orig_joined_items and orig_text and new_text.startswith(orig_text):
        item_text = new_text[len(orig_text):]

    encoded_item = item_text.encode("utf-8")
    new_fields = []
    text_placed = False
    for fn, wt, val in fields:
        if fn == 3 and wt == 2:
            try:
                sub = pb_decode(val)
            except ValueError:
                new_fields.append((fn, wt, val))
                continue
            has_attachment = any(sfn != 1 for sfn, _, _ in sub)
            if has_attachment:
                new_fields.append((fn, wt, val))
            elif not text_placed:
                new_fields.append((3, 2, pb_encode(pb_set(sub, 1, 2, encoded_item))))
                text_placed = True
        else:
            new_fields.append((fn, wt, val))
    if not text_placed and item_text:
        new_fields.append((3, 2, pb_encode([(1, 2, encoded_item)])))
    return pb_encode(new_fields)


def _patch_planner_f20(f20_bytes, new_text, new_thinking, update_text, update_thinking):
    fields = pb_decode(f20_bytes)
    if update_text:
        if new_text:
            encoded = new_text.encode("utf-8")
            fields = pb_set(fields, 1, 2, encoded)
            fields = pb_set(fields, 8, 2, encoded)
        else:
            fields = pb_set(fields, 1, 2, None)
            fields = pb_set(fields, 8, 2, None)
    if update_thinking:
        if new_thinking:
            fields = pb_set(fields, 3, 2, new_thinking.encode("utf-8"))
        else:
            fields = pb_set(fields, 3, 2, None)
    return pb_encode(fields)


def _patch_tool_f140(f140_bytes, new_output):
    fields = pb_decode(f140_bytes)
    res_raw = pb_first(fields, 2, 2)
    res_fields = pb_decode(res_raw) if res_raw is not None else []
    res_fields = pb_set(res_fields, 1, 2, new_output.encode("utf-8"))
    fields = pb_set(fields, 2, 2, pb_encode(res_fields))
    return pb_encode(fields)


def _patch_metadata_locator(meta_bytes, new_idx, cascade_id=None, trajectory_id=None):
    if not meta_bytes:
        return meta_bytes
    fields = pb_decode(meta_bytes)
    f20 = pb_first(fields, 20, 2)
    if f20 is None:
        return meta_bytes
    loc = pb_decode(f20)
    loc = pb_set(loc, 2, 0, new_idx if new_idx > 0 else None)
    if trajectory_id is not None:
        loc = pb_set(loc, 1, 2, trajectory_id.encode("utf-8"))
    if cascade_id is not None:
        loc = pb_set(loc, 4, 2, cascade_id.encode("utf-8"))
    fields = pb_set(fields, 20, 2, pb_encode(loc))
    return pb_encode(fields)


def patch_step_row(orig_row, orig_record, new_record, new_idx, cascade_id=None, trajectory_id=None):
    """Apply surgical edits & re-indexing to a step row while preserving untouched bytes."""
    step_type = orig_row["step_type"]
    meta_bytes = orig_row["metadata"]
    payload_bytes = orig_row["step_payload"]
    need_content_patch = False

    if step_type == STEP_USER_INPUT:
        new_text = new_record.get("text")
        if not isinstance(new_text, str):
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步用户 text 必须为字符串。")
        if new_text != orig_record.get("text", ""):
            need_content_patch = True
    elif step_type == STEP_PLANNER_RESPONSE:
        new_text = new_record.get("text", "")
        if not isinstance(new_text, str):
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步助手 text 必须为字符串。")
        new_thinking = new_record.get("thinking")
        if new_thinking is not None and not isinstance(new_thinking, str):
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步 thinking 必须为字符串。")
        if new_text != orig_record.get("text", "") or new_thinking != orig_record.get("thinking"):
            need_content_patch = True
    elif step_type == STEP_TOOL_CALL:
        new_output = new_record.get("output", "")
        if not isinstance(new_output, str):
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步工具 output 必须为字符串。")
        if new_output != orig_record.get("output", ""):
            need_content_patch = True
    elif step_type == STEP_AGENT_MESSAGE:
        new_text = new_record.get("text", "")
        if not isinstance(new_text, str):
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步消息 text 必须为字符串。")
        if new_text != orig_record.get("text", ""):
            need_content_patch = True

    need_locator_patch = (
        new_idx != orig_row["idx"]
        or cascade_id is not None
        or trajectory_id is not None
    )

    if not need_content_patch and not need_locator_patch:
        return dict(orig_row, idx=new_idx)

    if orig_row["step_format"] != 0 and need_content_patch:
        raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步的 step_format={orig_row['step_format']} 暂不支持内容修改。")

    payload_fields = pb_decode(payload_bytes) if (orig_row["step_format"] == 0 and payload_bytes) else None

    if need_content_patch:
        if payload_fields is None:
            raise StoreError(f"Antigravity 第 {orig_row['idx'] + 1} 步缺少可编辑的 step_payload。")
        if step_type == STEP_USER_INPUT:
            f19 = pb_first(payload_fields, 19, 2)
            if f19 is None:
                raise StoreError("用户步骤缺少输入结构，无法修改。")
            payload_fields = pb_set(payload_fields, 19, 2, _patch_user_f19(f19, new_record["text"]))
        elif step_type == STEP_PLANNER_RESPONSE:
            f20 = pb_first(payload_fields, 20, 2)
            if f20 is None:
                raise StoreError("助手步骤缺少回复结构，无法修改。")
            update_text = new_record.get("text", "") != orig_record.get("text", "")
            update_thinking = new_record.get("thinking") != orig_record.get("thinking")
            payload_fields = pb_set(
                payload_fields, 20, 2,
                _patch_planner_f20(f20, new_record.get("text", ""), new_record.get("thinking"), update_text, update_thinking),
            )
        elif step_type == STEP_TOOL_CALL:
            f140 = pb_first(payload_fields, 140, 2)
            if f140 is None:
                raise StoreError("此工具步骤不包含可编辑的标准输出结构。")
            payload_fields = pb_set(payload_fields, 140, 2, _patch_tool_f140(f140, new_record.get("output", "")))
        elif step_type == STEP_AGENT_MESSAGE:
            f114 = pb_first(payload_fields, 114, 2)
            if f114 is None:
                raise StoreError("此消息步骤不包含可编辑文本结构。")
            sub = pb_decode(f114)
            sub = pb_set(sub, 1, 2, new_record.get("text", "").encode("utf-8"))
            payload_fields = pb_set(payload_fields, 114, 2, pb_encode(sub))

    if need_locator_patch:
        if meta_bytes:
            meta_bytes = _patch_metadata_locator(meta_bytes, new_idx, cascade_id, trajectory_id)
        if payload_fields is not None:
            f5 = pb_first(payload_fields, 5, 2)
            if f5 is not None:
                new_f5 = meta_bytes if meta_bytes else _patch_metadata_locator(f5, new_idx, cascade_id, trajectory_id)
                payload_fields = pb_set(payload_fields, 5, 2, new_f5)

    if payload_fields is not None:
        payload_bytes = pb_encode(payload_fields)

    return {
        **orig_row,
        "idx": new_idx,
        "metadata": meta_bytes,
        "step_payload": payload_bytes,
    }


def _remap_gen_metadata(rows, old_to_new):
    remapped = []
    for row in rows:
        data = row["data"]
        if not data:
            continue
        try:
            fields = pb_decode(data)
        except ValueError:
            remapped.append((len(remapped), data, row["size"]))
            continue
        f2 = pb_first(fields, 2, 2)
        if f2 is None:
            remapped.append((len(remapped), data, row["size"]))
            continue
        try:
            old_indices = pb_decode_packed_varints(f2)
        except ValueError:
            remapped.append((len(remapped), data, row["size"]))
            continue
        new_indices = [old_to_new[i] for i in old_indices if i in old_to_new]
        if not new_indices:
            continue
        if new_indices != old_indices:
            fields = pb_set(fields, 2, 2, pb_encode_packed_varints(new_indices))
            data = pb_encode(fields)
        remapped.append((len(remapped), data, row["size"]))
    return remapped


def _remap_executor_metadata(rows, old_to_new):
    if not old_to_new:
        return []
    kept_old_sorted = sorted(old_to_new)
    remapped = []
    for row in rows:
        data = row["data"]
        if not data:
            continue
        try:
            fields = pb_decode(data)
        except ValueError:
            remapped.append((len(remapped), data))
            continue
        f3 = pb_first(fields, 3, 0)
        if f3 is not None:
            candidates = [old_to_new[i] for i in kept_old_sorted if i <= f3]
            if not candidates:
                continue
            new_end = candidates[-1]
            if new_end != f3:
                fields = pb_set(fields, 3, 0, new_end if new_end > 0 else None)
                data = pb_encode(fields)
        remapped.append((len(remapped), data))
    return remapped


def _patch_trajectory_metadata_blob(data, new_cascade_id):
    if not data:
        return data
    try:
        fields = pb_decode(data)
    except ValueError:
        return data
    fields = pb_set(fields, 6, 2, new_cascade_id.encode("utf-8"))
    return pb_encode(fields)


def _extract_workspace_from_blob(data):
    if not data:
        return ""
    try:
        fields = pb_decode(data)
    except ValueError:
        return ""
    f7 = pb_first(fields, 7, 2)
    if f7:
        return uri_to_path(pb_str(f7))
    f1 = pb_first(fields, 1, 2)
    if f1:
        try:
            sub = pb_decode(f1)
            uri = pb_first(sub, 1, 2)
            if uri:
                return uri_to_path(pb_str(uri))
        except ValueError:
            pass
    return ""


def parse_antigravity_jsonl(source):
    if not isinstance(source, str) or not source.strip() or source.startswith("\ufeff"):
        raise StoreError("需要无 BOM 的非空 Antigravity JSONL。")
    records = []
    seen_idx = set()
    for number, line in enumerate(jsonl_lines(source), 1):
        try:
            record = json.loads(
                line,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("非有限数值")),
            )
        except ValueError as error:
            raise StoreError(f"Antigravity 第 {number} 行不是有效 JSON：{error}")
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise StoreError(f"Antigravity 第 {number} 行必须是带 type 的 JSON 对象。")
        idx = record.get("idx")
        step_type = record.get("stepType")
        if type(idx) is not int or idx < 0:
            raise StoreError(f"Antigravity 第 {number} 行缺少有效的原始步骤编号 idx（不支持凭空新增二进制步骤）。")
        if idx in seen_idx:
            raise StoreError(f"Antigravity 第 {number} 行 idx={idx} 重复。")
        if type(step_type) is not int:
            raise StoreError(f"Antigravity 第 {number} 行缺少有效的 stepType。")
        seen_idx.add(idx)
        records.append(record)
    if not records:
        raise StoreError("不能删除会话中的全部步骤，至少需保留一条记录。")
    return records


def serialize_records(records):
    return "".join(encode(record) + "\n" for record in records)


# ---------------------------------------------------------------------------
# AntigravityStore
# ---------------------------------------------------------------------------

def antigravity_events(records):
    for rec in records:
        role = rec["type"]
        calls = [(call["id"], call["name"], call["arguments"]) for call in rec.get("toolCalls", [])]
        results = [(rec["callId"], rec["output"])] if role == "tool" else []
        if role == "agent_message":
            role = "assistant"
        yield rec, role, rec.get("text", ""), calls, results, role == "assistant" and rec["status"] == 3


class AntigravityStore(ExcerptMixin):
    def __init__(self, home=None, check_locks=True):
        self.home = Path(
            home or os.environ.get("ANTIGRAVITY_HOME", "~/.gemini/antigravity")
        ).expanduser().resolve()
        self.conversations_dir = self.home / "conversations"
        self.annotations_dir = self.home / "annotations"
        self.presence_dir = self.home / "presence"
        self.summaries_db = self.home / "conversation_summaries.db"
        self.recovery_root = self.home / "backups" / "chat-sync-workbench"
        self.snapshots = {}
        self.catalog_cache = {}
        self.mutex = threading.RLock()
        self.check_locks = check_locks

    def available(self):
        return self.conversations_dir.is_dir() and any(
            UUID.fullmatch(p.stem) for p in self.conversations_dir.glob("*.db")
        )

    def owned(self, path):
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(self.home):
            raise StoreError("Antigravity 文件不在当前数据目录内。", 403)
        return resolved

    def conversation_path(self, identifier):
        if not isinstance(identifier, str) or not UUID.fullmatch(identifier):
            raise StoreError("Antigravity 会话 ID 无效。")
        path = self.owned(self.conversations_dir / (identifier + ".db"))
        if path.parent != self.conversations_dir or not path.is_file():
            raise StoreError("Antigravity 会话不存在。", 404)
        return path

    def _read_summaries_index(self):
        if not self.summaries_db.is_file():
            return {}
        try:
            with connect(self.summaries_db, True) as db:
                rows = db.execute(
                    "SELECT conversation_id, title, preview, step_count, last_modified_time, "
                    "workspace_uris, status, agent_name, parent_conversation_id, last_user_input_step_index, raw_summary "
                    "FROM conversation_summaries"
                ).fetchall()
                index = {}
                for row in rows:
                    item = dict(row)
                    item["archived"] = summary_archived(item.pop("raw_summary"))
                    index[item["conversation_id"]] = item
                return index
        except sqlite3.Error:
            return {}

    def _read_db_state(self, path):
        with connect(path, True) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "steps" not in tables:
                raise StoreError("Antigravity 会话数据库缺少 steps 表。")
            steps = [
                dict(row)
                for row in db.execute(
                    "SELECT idx, step_type, status, has_subtrajectory, metadata, error_details, "
                    "permissions, task_details, render_info, step_payload, step_format "
                    "FROM steps ORDER BY idx"
                )
            ]
            gen_meta = (
                [dict(r) for r in db.execute("SELECT idx, data, size FROM gen_metadata ORDER BY idx")]
                if "gen_metadata" in tables
                else []
            )
            exec_meta = (
                [dict(r) for r in db.execute("SELECT idx, data FROM executor_metadata ORDER BY idx")]
                if "executor_metadata" in tables
                else []
            )
            traj_meta = (
                [dict(r) for r in db.execute("SELECT trajectory_id, cascade_id, trajectory_type, source FROM trajectory_meta")]
                if "trajectory_meta" in tables
                else []
            )
            traj_blob = None
            if "trajectory_metadata_blob" in tables:
                row = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
                traj_blob = row["data"] if row else None
        return {
            "steps": steps,
            "gen_metadata": gen_meta,
            "executor_metadata": exec_meta,
            "trajectory_meta": traj_meta,
            "trajectory_blob": traj_blob,
        }

    def _db_fingerprint(self, db_state):
        digest = hashlib.sha256()
        for row in db_state["trajectory_meta"]:
            digest.update(encode(row).encode("utf-8"))
        for row in db_state["steps"]:
            digest.update(f"S:{row['idx']}:{row['step_type']}:{row['status']}:{row['step_format']}:".encode())
            for col in ("metadata", "error_details", "permissions", "task_details", "render_info", "step_payload"):
                val = row.get(col)
                if val is not None:
                    digest.update(len(val).to_bytes(8, "little"))
                    digest.update(val)
                else:
                    digest.update(b"\xff")
        for row in db_state["gen_metadata"]:
            val = row.get("data") or b""
            digest.update(f"G:{row['idx']}:{row['size']}:".encode())
            digest.update(len(val).to_bytes(8, "little"))
            digest.update(val)
        for row in db_state["executor_metadata"]:
            val = row.get("data") or b""
            digest.update(f"E:{row['idx']}:".encode())
            digest.update(len(val).to_bytes(8, "little"))
            digest.update(val)
        return digest.hexdigest()

    def _metadata(self, identifier, path, db_state, summary_row=None):
        cwd = ""
        if summary_row and summary_row.get("workspace_uris"):
            try:
                uris = json.loads(summary_row["workspace_uris"])
                if isinstance(uris, list) and uris:
                    cwd = uri_to_path(uris[0])
            except ValueError:
                pass
        if not cwd:
            cwd = _extract_workspace_from_blob(db_state.get("trajectory_blob"))

        title = ""
        archived = (summary_row or {}).get("archived", False)
        ann_path = self.annotations_dir / (identifier + ".pbtxt")
        if ann_path.is_file():
            try:
                text = ann_path.read_text("utf-8", errors="replace")
                title = parse_pbtxt_title(text)
                archived = annotation_archive_state(text, archived)
            except OSError:
                pass
        if not title and summary_row:
            title = summary_row.get("title") or summary_row.get("preview") or ""

        records = [step_to_record(row, cwd=cwd if row["step_type"] == STEP_USER_INPUT else "") for row in db_state["steps"]]
        first_prompt = next((r["text"] for r in records if r["type"] == "user" and r.get("text", "").strip()), "")
        display_title = " ".join(str(title or first_prompt or identifier).split())[:160]
        message_count = sum(
            1 for r in records
            if (r["type"] == "user" and r.get("text", "").strip())
            or (r["type"] == "assistant" and r.get("text", "").strip())
        )
        return {
            "id": identifier,
            "cwd": cwd,
            "name": display_title,
            "archived": archived,
            "title": display_title,
            "stepCount": len(records),
            "messageCount": message_count,
            "parentConversationId": (summary_row or {}).get("parent_conversation_id", ""),
            "agentName": (summary_row or {}).get("agent_name", ""),
        }, records

    def sidebar(self, query="", group_key=None, offset=0, limit=5, project_key=None):
        if not self.conversations_dir.is_dir():
            return {"groups": [], "total": 0}
        summaries = self._read_summaries_index()
        groups = {}
        for path in self.conversations_dir.glob("*.db"):
            identifier = path.stem
            if not UUID.fullmatch(identifier):
                continue
            summary_row = summaries.get(identifier)
            # Exclude agent-spawned child subagent conversations from top-level sidebar.
            if summary_row and summary_row.get("parent_conversation_id"):
                continue

            wal = path.with_name(path.name + "-wal")
            stat = path.stat()
            wal_stat = wal.stat() if wal.is_file() else None
            ann = self.annotations_dir / (identifier + ".pbtxt")
            ann_mtime = ann.stat().st_mtime_ns if ann.is_file() else 0
            stamp = (
                stat.st_mtime_ns,
                stat.st_size,
                wal_stat.st_mtime_ns if wal_stat else 0,
                wal_stat.st_size if wal_stat else 0,
                ann_mtime,
                (summary_row or {}).get("archived", False),
                (summary_row or {}).get("title", ""),
                (summary_row or {}).get("workspace_uris", ""),
                (summary_row or {}).get("step_count", -1),
            )
            cached = self.catalog_cache.get(identifier)
            if cached and cached[0] == stamp:
                meta = cached[1]
            else:
                try:
                    db_state = self._read_db_state(path)
                    meta, _ = self._metadata(identifier, path, db_state, summary_row)
                except (StoreError, sqlite3.Error, OSError):
                    meta = {"id": identifier, "cwd": "", "name": identifier, "title": identifier}
                self.catalog_cache[identifier] = (stamp, meta)

            native = meta.get("archived", (summary_row or {}).get("archived", False))
            pending = not native and archive_marker(self, identifier).is_file()
            archived = native or pending
            key = "archived" if archived else project_key_for(meta.get("cwd", ""))
            if project_key and key != project_key:
                continue
            name = "归档" if archived else folder_name(meta.get("cwd", ""))
            if query.casefold() not in " ".join((meta["name"], identifier, meta.get("cwd", ""), name)).casefold():
                continue

            mtime = max(stat.st_mtime_ns, wal_stat.st_mtime_ns if wal_stat else 0)
            group = groups.setdefault(key, {"key": key, "name": name, "threads": []})
            group["threads"].append({"id": identifier, "title": meta["name"], "_mtime": mtime,
                                     "archivePending": pending})

        ordered = sorted(groups.values(), key=lambda g: g["name"].casefold())
        for group in ordered:
            group["threads"].sort(key=lambda row: (-row["_mtime"], row["id"]))
            for row in group["threads"]:
                del row["_mtime"]
            group["total"] = len(group["threads"])

        if group_key is not None:
            if group_key not in groups:
                raise StoreError("Antigravity 项目不存在。", 404)
            group = groups[group_key]
            rows = group["threads"][offset:offset + limit]
            return {
                "key": group_key,
                "rows": rows,
                "total": group["total"],
                "nextOffset": offset + len(rows),
                "hasMore": offset + len(rows) < group["total"],
            }

        total = sum(g["total"] for g in ordered)
        for group in ordered:
            group["threads"] = group["threads"][:limit]
            group["nextOffset"] = len(group["threads"])
        return {"groups": ordered, "total": total}

    def info(self, path, metadata, records):
        return {
            "metadata": metadata,
            "path": str(path),
            "fileBytes": path.stat().st_size,
            "health": "ready",
            "counts": {"messages": metadata["messageCount"], "records": len(records)},
            "projection": None,
            "historyBase": None,
            "blocked": self._has_blocked_journal(metadata["id"]),
            "provider": "antigravity",
        }

    def open(self, identifier):
        with self.mutex:
            path = self.conversation_path(identifier)
            db_state = self._read_db_state(path)
            summary_row = self._read_summaries_index().get(identifier)
            metadata, records = self._metadata(identifier, path, db_state, summary_row)
            source = serialize_records(records)
            if len(source.encode("utf-8")) > MAX_BYTES:
                raise StoreError("Antigravity 会话导出数据超过 180 MiB 上限。")
            version = uuid.uuid4().hex
            self.snapshots[version] = {
                "id": identifier,
                "path": path,
                "metadata": metadata,
                "dbHash": self._db_fingerprint(db_state),
                "sourceHash": fingerprint(source.encode("utf-8")),
                "records": records,
            }
            if len(self.snapshots) > 100:
                self.snapshots.pop(next(iter(self.snapshots)))
            return {
                "source": source,
                "version": version,
                "name": path.name,
                "inherited": [],
                "info": self.info(path, metadata, records),
            }

    def inspect(self, identifier):
        return self.open(identifier)["info"]

    def set_archived(self, identifier, snap, archived):
        """Called under writer(). Keep the native annotation, summary and search rows together."""
        self._check_recovery(identifier)
        self.assert_unlocked(identifier)
        path = self.conversation_path(identifier)
        if path != snap["path"] or self._db_fingerprint(self._read_db_state(path)) != snap["dbHash"]:
            raise StoreError("Antigravity 会话已变化，请重新读取。", 409)
        ann = self.annotations_dir / (identifier + ".pbtxt")
        if self.owned(ann) != ann or ann.is_symlink() or self.summaries_db.is_symlink():
            raise StoreError("Antigravity 标注或索引路径异常。", 409)
        self.annotations_dir.mkdir(parents=True, exist_ok=True)
        before = ann.read_bytes() if ann.exists() else None
        seconds, nanos = divmod(time.time_ns(), 1_000_000_000)
        text = (before or b"").decode("utf-8")
        updated = set_annotation_archive(text, archived, seconds, nanos).encode("utf-8")
        try:
            with connect(self.summaries_db) if self.summaries_db.exists() else contextlib.nullcontext() as db:
                if db is not None:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT raw_summary FROM conversation_summaries WHERE conversation_id=?",
                                     (identifier,)).fetchone()
                    if row:
                        # CascadeTrajectorySummary.annotations = 15, archived = 4, status timestamp = 5.
                        fields = pb_decode(row[0] or b"")
                        annotations = pb_decode(pb_first(fields, 15, 2) or b"")
                        annotations = pb_set(annotations, 4, 0, int(archived))
                        timestamp = pb_encode([(1, 0, seconds), (2, 0, nanos)])
                        annotations = pb_set(annotations, 5, 2, timestamp)
                        raw = pb_encode(pb_set(fields, 15, 2, pb_encode(annotations)))
                        db.execute("UPDATE conversation_summaries SET raw_summary=? WHERE conversation_id=?",
                                   (raw, identifier))
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='conversations_fts'").fetchone():
                        db.execute("UPDATE conversations_fts SET archived=? WHERE conversation_id=?",
                                   (int(archived), identifier))
                self.assert_unlocked(identifier)
                if (ann.read_bytes() if ann.exists() else None) != before:
                    raise StoreError("Antigravity 标注已变化，请刷新后重试。", 409)
                atomic_write(ann, updated)
                if db is not None:
                    db.commit()
        except Exception:
            if ann.exists() and ann.read_bytes() == updated:
                if before is None:
                    ann.unlink()
                else:
                    atomic_write(ann, before)
            raise
        self.catalog_cache.pop(identifier, None)

    def is_locked(self, identifier):
        if not self.check_locks:
            return False
        lock_file = self.presence_dir / (identifier + ".lock")
        if lock_file.is_file():
            try:
                with lock_file.open("r+b") as handle:
                    try:
                        try_lock_file(handle)
                        unlock_file(handle)
                    except BlockingIOError:
                        return True
            except OSError:
                return True
        summary = self._read_summaries_index().get(identifier)
        if summary and summary.get("status") == "CASCADE_RUN_STATUS_RUNNING":
            return True
        return False

    def assert_unlocked(self, identifier):
        if self.is_locked(identifier):
            raise StoreError(
                "检测到 Antigravity 正在使用这条对话，请先关闭该对话或退出 Antigravity 后再保存。",
                409,
                code="writer_locked",
            )

    @contextlib.contextmanager
    def writer(self):
        self.home.mkdir(parents=True, exist_ok=True)
        with (self.home / ".history-manager.lock").open("a+b") as lock:
            try:
                try_lock_file(lock)
            except BlockingIOError:
                raise StoreError("Antigravity 历史正在被本工具修改，请稍后重试。", 409)
            try:
                yield
            finally:
                unlock_file(lock)

    def _has_blocked_journal(self, identifier):
        if not self.recovery_root.is_dir():
            return False
        for path in self.recovery_root.glob("*/journal.json"):
            try:
                entry = json.loads(path.read_text("utf-8"))
                if entry.get("threadId") == identifier and entry.get("status") in ("prepared", "recovery_required"):
                    return True
            except (OSError, ValueError):
                return True
        return False

    def _check_recovery(self, identifier):
        if not self.recovery_root.is_dir():
            return
        for path in self.recovery_root.glob("*/journal.json"):
            try:
                entry = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                raise StoreError("Antigravity 备份日志损坏，检查后才能继续写入。", 409)
            if entry.get("threadId") == identifier and entry.get("status") in ("prepared", "recovery_required"):
                raise StoreError("Antigravity 会话有未完成的保存日志，检查备份后才能继续写入。", 409)

    def _backup_db(self, identifier, path, metadata, source_text, kind="manual"):
        name = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
        directory = self.recovery_root / name
        directory.mkdir(parents=True, mode=0o700)
        db_copy = directory / "before.db"
        backup_database(path, db_copy)
        db_bytes = db_copy.read_bytes()
        snapshot_path = directory / "snapshot.jsonl"
        atomic_write(snapshot_path, source_text.encode("utf-8"))
        manifest = {
            "threadId": identifier,
            "cwd": metadata.get("cwd", ""),
            "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "status": "snapshot",
            "kind": kind,
            "dbFile": "before.db",
            "dbHash": fingerprint(db_bytes),
            "fileBytes": len(db_bytes),
        }
        atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))
        return directory, manifest

    def backup(self, identifier):
        with self.mutex, self.writer():
            path = self.conversation_path(identifier)
            db_state = self._read_db_state(path)
            before_hash = self._db_fingerprint(db_state)
            summary_row = self._read_summaries_index().get(identifier)
            metadata, records = self._metadata(identifier, path, db_state, summary_row)
            directory, manifest = self._backup_db(identifier, path, metadata, serialize_records(records), "manual")
            if self._db_fingerprint(self._read_db_state(path)) != before_hash:
                manifest["status"] = "snapshot_failed"
                atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))
                raise StoreError("备份期间 Antigravity 会话发生了变化，请重试。", 409)
            return {**manifest, "backupId": directory.name, "backupPath": str(directory)}

    def backups(self, identifier=None):
        rows = []
        if self.recovery_root.is_dir():
            for path in self.recovery_root.glob("*/journal.json"):
                if path.parent.is_symlink() or path.is_symlink():
                    continue
                try:
                    entry = json.loads(path.read_text("utf-8"))
                    if not isinstance(entry, dict) or entry.get("kind") == "copy":
                        continue
                    if identifier and entry.get("threadId") != identifier:
                        continue
                    db_snap = path.parent / entry.get("dbFile", "before.db")
                    jsonl_snap = path.parent / "snapshot.jsonl"
                    rows.append({
                        **entry,
                        "backupId": path.parent.name,
                        "backupPath": str(path.parent),
                        "title": backup_title(jsonl_snap, entry.get("threadId"), entry.get("cwd", "")),
                        "fileBytes": db_snap.stat().st_size if db_snap.is_file() else 0,
                        "deletable": backup_deletable(entry),
                        "restorable": (
                            entry.get("status") in ("snapshot", "committed", "rolled_back")
                            and db_snap.is_file()
                        ),
                    })
                except (OSError, ValueError, TypeError, StoreError):
                    continue
        return {"rows": sorted(rows, key=lambda row: row["backupId"], reverse=True)}

    def delete_backup(self, backup_id):
        with self.mutex:
            return delete_backup_directory(self.recovery_root, backup_id)

    def _prepare_steps(self, db_state, orig_records, edited_records, mirror=True,
                       cascade_id=None, trajectory_id=None):
        orig_by_idx = {row["idx"]: row for row in db_state["steps"]}
        orig_rec_by_idx = {rec["idx"]: rec for rec in orig_records}

        # Validate every edited record references an existing step with unchanged stepType.
        for rec in edited_records:
            old_idx = rec["idx"]
            if old_idx not in orig_by_idx:
                raise StoreError(f"Antigravity 步骤 idx={old_idx} 不存在于原始会话中，不能凭空新增步骤。")
            if rec["stepType"] != orig_by_idx[old_idx]["step_type"]:
                raise StoreError(f"不能更改已有步骤 idx={old_idx} 的 stepType。")

        kept_old_indices = {rec["idx"] for rec in edited_records}
        removed_old_indices = set(orig_by_idx) - kept_old_indices

        # Identify orphaned tool steps whose parent planner_response was deleted.
        deleted_call_ids = set()
        for old_idx in removed_old_indices:
            rec = orig_rec_by_idx.get(old_idx)
            if rec and rec["type"] == "assistant":
                for tc in rec.get("toolCalls") or []:
                    if tc.get("id"):
                        deleted_call_ids.add(tc["id"])

        linked_changes = 0
        filtered = []
        for rec in edited_records:
            if (
                mirror
                and deleted_call_ids
                and rec["type"] == "tool"
                and rec.get("callId") in deleted_call_ids
            ):
                linked_changes += 1
                continue
            filtered.append(rec)

        if not filtered:
            raise StoreError("清理关联步骤后会话为空，至少需保留一条记录。")

        old_to_new = {rec["idx"]: new_idx for new_idx, rec in enumerate(filtered)}
        new_steps = []
        for new_idx, rec in enumerate(filtered):
            old_idx = rec["idx"]
            patched = patch_step_row(
                orig_by_idx[old_idx],
                orig_rec_by_idx[old_idx],
                rec,
                new_idx,
                cascade_id=cascade_id,
                trajectory_id=trajectory_id,
            )
            new_steps.append(patched)

        new_gen = _remap_gen_metadata(db_state["gen_metadata"], old_to_new)
        new_exec = _remap_executor_metadata(db_state["executor_metadata"], old_to_new)
        return new_steps, new_gen, new_exec, linked_changes

    def _write_conversation_db(self, path, new_steps, new_gen, new_exec,
                               new_cascade_id=None, new_trajectory_id=None):
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                db.execute("DELETE FROM steps")
                db.executemany(
                    "INSERT INTO steps (idx, step_type, status, has_subtrajectory, metadata, "
                    "error_details, permissions, task_details, render_info, step_payload, step_format) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            s["idx"], s["step_type"], s["status"], s["has_subtrajectory"],
                            s["metadata"], s["error_details"], s["permissions"],
                            s["task_details"], s["render_info"], s["step_payload"], s["step_format"],
                        )
                        for s in new_steps
                    ],
                )
                if "gen_metadata" in tables:
                    db.execute("DELETE FROM gen_metadata")
                    db.executemany(
                        "INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)",
                        new_gen,
                    )
                if "executor_metadata" in tables:
                    db.execute("DELETE FROM executor_metadata")
                    db.executemany(
                        "INSERT INTO executor_metadata (idx, data) VALUES (?, ?)",
                        new_exec,
                    )
                if new_cascade_id is not None and "trajectory_meta" in tables:
                    db.execute(
                        "UPDATE trajectory_meta SET cascade_id=?, trajectory_id=?",
                        (new_cascade_id, new_trajectory_id),
                    )
                if new_cascade_id is not None and "trajectory_metadata_blob" in tables:
                    row = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
                    if row and row["data"]:
                        db.execute(
                            "UPDATE trajectory_metadata_blob SET data=? WHERE id='main'",
                            (_patch_trajectory_metadata_blob(row["data"], new_cascade_id),),
                        )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def _sync_summary_db(self, identifier, db_state, title=None, cwd="",
                         create_if_missing=False, source_id=None, trajectory_id=None):
        if not self.summaries_db.is_file():
            return
        steps = db_state["steps"]
        step_count = len(steps)
        records = [step_to_record(row) for row in steps]

        last_user_idx = -1
        user_parts, user_offsets, user_pos = [], [], 0
        agent_parts, agent_offsets, agent_pos = [], [], 0
        last_step_ns = 0
        for row, rec in zip(steps, records):
            meta_bytes = row.get("metadata") or b""
            if meta_bytes:
                try:
                    mfields = pb_decode(meta_bytes)
                    ns = pb_timestamp_ns(pb_first(mfields, 1, 2))
                    if ns > last_step_ns:
                        last_step_ns = ns
                except ValueError:
                    pass
            if row["step_type"] == STEP_USER_INPUT:
                last_user_idx = row["idx"]
                user_offsets.append([row["idx"], user_pos])
                chunk = rec.get("text", "") + "\n"
                user_parts.append(chunk)
                user_pos += len(chunk.encode("utf-8"))
            elif row["step_type"] == STEP_PLANNER_RESPONSE:
                agent_offsets.append([row["idx"], agent_pos])
                chunk = rec.get("text", "") + "\n"
                agent_parts.append(chunk)
                agent_pos += len(chunk.encode("utf-8"))

        now_dt = datetime.datetime.now(datetime.timezone.utc)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
        now_ns = int(now_dt.timestamp() * 1_000_000_000)
        now_ts_blob = pb_encode([(1, 0, int(now_dt.timestamp())), (2, 0, now_dt.microsecond * 1000)])

        with connect(self.summaries_db) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                existing = None
                effective_title = title or identifier
                workspace_label = folder_name(cwd)
                if "conversation_summaries" in tables:
                    existing = db.execute(
                        "SELECT title, workspace_uris, raw_summary FROM conversation_summaries WHERE conversation_id=?",
                        (identifier,),
                    ).fetchone()
                    if existing:
                        raw = existing["raw_summary"]
                        if raw:
                            try:
                                rfields = pb_decode(raw)
                                rfields = pb_set(rfields, 2, 0, step_count)
                                rfields = pb_set(rfields, 3, 2, now_ts_blob)
                                if last_user_idx >= 0:
                                    rfields = pb_set(rfields, 16, 0, last_user_idx)
                                if title:
                                    rfields = pb_set(rfields, 1, 2, title.encode("utf-8"))
                                raw = pb_encode(rfields)
                            except ValueError:
                                pass
                        effective_title = title if title is not None else existing["title"]
                        db.execute(
                            "UPDATE conversation_summaries SET step_count=?, last_user_input_step_index=?, "
                            "last_modified_time=?, title=?, preview=?, raw_summary=? WHERE conversation_id=?",
                            (step_count, last_user_idx, now_str, effective_title, effective_title, raw, identifier),
                        )
                        workspace_label = folder_name(cwd)
                        if existing["workspace_uris"]:
                            try:
                                uris = json.loads(existing["workspace_uris"])
                                if isinstance(uris, list) and uris:
                                    workspace_label = folder_name(uri_to_path(uris[0]))
                            except ValueError:
                                pass
                    elif create_if_missing:
                        effective_title = title or identifier
                        src_row = None
                        if source_id:
                            src_row = db.execute(
                                "SELECT workspace_uris, source, project_id, group_id, app_data_dir, raw_summary "
                                "FROM conversation_summaries WHERE conversation_id=?",
                                (source_id,),
                            ).fetchone()
                        if src_row and src_row["workspace_uris"]:
                            ws_json = src_row["workspace_uris"]
                            try:
                                uris = json.loads(ws_json)
                                if isinstance(uris, list) and uris:
                                    workspace_label = folder_name(uri_to_path(uris[0]))
                            except ValueError:
                                pass
                        else:
                            ws_uri = f"file:///{cwd.replace(os.sep, '/').lstrip('/')}" if cwd else ""
                            ws_json = json.dumps([ws_uri]) if ws_uri else "[]"
                            workspace_label = folder_name(cwd)
                        project_id = src_row["project_id"] if src_row else ""
                        source_col = src_row["source"] if src_row else ""
                        group_id = src_row["group_id"] if src_row else ""
                        app_data_dir = (src_row["app_data_dir"] if src_row and src_row["app_data_dir"] else "antigravity")

                        raw_fields = None
                        if src_row and src_row["raw_summary"]:
                            try:
                                raw_fields = pb_decode(src_row["raw_summary"])
                            except ValueError:
                                raw_fields = None
                        if raw_fields is None:
                            raw_fields = [(5, 0, 1), (22, 0, 4), (28, 0, 4)]
                        raw_fields = pb_set(raw_fields, 1, 2, effective_title.encode("utf-8"))
                        raw_fields = pb_set(raw_fields, 2, 0, step_count)
                        raw_fields = pb_set(raw_fields, 3, 2, now_ts_blob)
                        if trajectory_id:
                            raw_fields = pb_set(raw_fields, 4, 2, trajectory_id.encode("utf-8"))
                        raw_fields = pb_set(raw_fields, 5, 0, 1)
                        raw_fields = pb_set(raw_fields, 7, 2, now_ts_blob)
                        raw_fields = pb_set(raw_fields, 10, 2, now_ts_blob)
                        ann_blob = pb_first(raw_fields, 15, 2)
                        ann_fields = []
                        if ann_blob:
                            try:
                                ann_fields = pb_decode(ann_blob)
                            except ValueError:
                                ann_fields = []
                        ann_fields = pb_set(ann_fields, 1, 2, effective_title.encode("utf-8"))
                        ann_fields = pb_set(pb_set(ann_fields, 4, 0, None), 5, 2, None)
                        raw_fields = pb_set(raw_fields, 15, 2, pb_encode(ann_fields))
                        raw_fields = pb_set(raw_fields, 16, 0, last_user_idx if last_user_idx >= 0 else None)
                        if db_state.get("trajectory_blob"):
                            raw_fields = pb_set(raw_fields, 17, 2, db_state["trajectory_blob"])

                        db.execute(
                            "INSERT INTO conversation_summaries ("
                            "conversation_id, title, preview, step_count, last_modified_time, "
                            "workspace_uris, status, source, project_id, last_user_input_time, "
                            "last_user_input_step_index, app_data_dir, raw_summary, group_id) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                identifier, effective_title, effective_title, step_count, now_str,
                                ws_json, "CASCADE_RUN_STATUS_IDLE", source_col, project_id, now_str,
                                last_user_idx, app_data_dir, pb_encode(raw_fields), group_id,
                            ),
                        )
                    else:
                        effective_title = title or identifier
                        workspace_label = folder_name(cwd)

                if "conversations_fts" in tables and (existing or create_if_missing):
                    archived = int(bool(existing) and summary_archived(existing["raw_summary"]))
                    db.execute("DELETE FROM conversations_fts WHERE conversation_id=?", (identifier,))
                    db.execute(
                        "INSERT INTO conversations_fts ("
                        "conversation_id, chunk_index, chunk_first_step, chunk_last_step, "
                        "last_modified_time, step_count, last_step_created_at, archived, "
                        "user_step_byte_offsets, agent_step_byte_offsets, title, workspace, project, "
                        "user_body, agent_body) VALUES (?, -1, 0, 0, ?, ?, ?, ?, '', '', ?, ?, ?, '', '')",
                        (identifier, now_ns, step_count, last_step_ns, archived, effective_title, workspace_label, workspace_label),
                    )
                    if user_parts or agent_parts:
                        db.execute(
                            "INSERT INTO conversations_fts ("
                            "conversation_id, chunk_index, chunk_first_step, chunk_last_step, "
                            "last_modified_time, step_count, last_step_created_at, archived, "
                            "user_step_byte_offsets, agent_step_byte_offsets, title, workspace, project, "
                            "user_body, agent_body) VALUES (?, 0, 0, ?, 0, 0, 0, ?, ?, ?, '', '', '', ?, ?)",
                            (
                                identifier,
                                max(0, step_count - 1),
                                archived,
                                json.dumps(user_offsets, separators=(",", ":")).encode("utf-8"),
                                json.dumps(agent_offsets, separators=(",", ":")).encode("utf-8"),
                                "".join(user_parts),
                                "".join(agent_parts),
                            ),
                        )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def save(self, identifier, version, source, mirror=True):
        with self.mutex, self.writer():
            snap = self.snapshots.get(version)
            if not snap or snap["id"] != identifier:
                raise StoreError("Antigravity 编辑快照已失效，请重新读取。", 409)
            self._check_recovery(identifier)
            self.assert_unlocked(identifier)
            path = self.conversation_path(identifier)
            db_state = self._read_db_state(path)
            if self._db_fingerprint(db_state) != snap["dbHash"]:
                raise StoreError("Antigravity 会话已被外部修改，请重新读取后再保存。", 409)

            edited_records = parse_antigravity_jsonl(source)
            new_steps, new_gen, new_exec, linked = self._prepare_steps(
                db_state, snap["records"], edited_records, mirror=bool(mirror),
            )

            directory, manifest = self._backup_db(
                identifier, path, snap["metadata"], serialize_records(snap["records"]), "save",
            )
            self.assert_unlocked(identifier)
            manifest["status"] = "prepared"
            atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))

            try:
                self._write_conversation_db(path, new_steps, new_gen, new_exec)
                updated_state = self._read_db_state(path)
                try:
                    self._sync_summary_db(identifier, updated_state, cwd=snap["metadata"].get("cwd", ""))
                except sqlite3.Error:
                    # Summary/FTS index is derived; conversation .db is already committed.
                    pass
                manifest["status"] = "committed"
                atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))
            except Exception:
                try:
                    backup_database(directory / "before.db", path)
                    manifest["status"] = "rolled_back"
                    atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))
                except Exception:
                    manifest["status"] = "recovery_required"
                    atomic_write(directory / "journal.json", encode(manifest).encode("utf-8"))
                    raise StoreError(f"Antigravity 自动回滚失败，请检查备份：{directory}", 500)
                raise

            self.snapshots.pop(version, None)
            self.catalog_cache.pop(identifier, None)
            result = self.open(identifier)
            return {**result, "backup": str(directory), "linkedChanges": linked}

    def restore(self, identifier, version, backup_id):
        if not isinstance(backup_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", backup_id):
            raise StoreError("Antigravity 备份 ID 无效。")
        with self.mutex, self.writer():
            snap = self.snapshots.get(version)
            if not snap or snap["id"] != identifier:
                raise StoreError("Antigravity 编辑快照已失效，请重新读取。", 409)
            self._check_recovery(identifier)
            self.assert_unlocked(identifier)
            directory = self.owned(self.recovery_root / backup_id)
            journal_path = directory / "journal.json"
            if not journal_path.is_file():
                raise StoreError("Antigravity 备份不存在。", 404)
            manifest = json.loads(journal_path.read_text("utf-8"))
            if manifest.get("threadId") != identifier or manifest.get("status") not in ("snapshot", "committed", "rolled_back"):
                raise StoreError("Antigravity 备份不属于当前会话或状态不可恢复。")
            db_file = directory / manifest.get("dbFile", "before.db")
            if not db_file.is_file() or fingerprint(db_file.read_bytes()) != manifest.get("dbHash"):
                raise StoreError("Antigravity 备份数据库校验失败。")

            path = self.conversation_path(identifier)
            current_state = self._read_db_state(path)
            if self._db_fingerprint(current_state) != snap["dbHash"]:
                raise StoreError("Antigravity 会话已被外部修改，请重新读取后再恢复。", 409)

            pre_dir, pre_manifest = self._backup_db(
                identifier, path, snap["metadata"], serialize_records(snap["records"]), "save",
            )
            pre_manifest["status"] = "prepared"
            atomic_write(pre_dir / "journal.json", encode(pre_manifest).encode("utf-8"))
            try:
                backup_database(db_file, path)
                restored_state = self._read_db_state(path)
                try:
                    self._sync_summary_db(identifier, restored_state, cwd=snap["metadata"].get("cwd", ""))
                except sqlite3.Error:
                    pass
                pre_manifest["status"] = "committed"
                atomic_write(pre_dir / "journal.json", encode(pre_manifest).encode("utf-8"))
            except Exception:
                try:
                    backup_database(pre_dir / "before.db", path)
                    pre_manifest["status"] = "rolled_back"
                    atomic_write(pre_dir / "journal.json", encode(pre_manifest).encode("utf-8"))
                except Exception:
                    pre_manifest["status"] = "recovery_required"
                    atomic_write(pre_dir / "journal.json", encode(pre_manifest).encode("utf-8"))
                    raise StoreError(f"Antigravity 恢复回滚失败，请检查备份：{pre_dir}", 500)
                raise

            self.snapshots.pop(version, None)
            self.catalog_cache.pop(identifier, None)
            result = self.open(identifier)
            return {**result, "backup": str(pre_dir)}

    def excerpt_turns(self, identifier, snap):
        path = self.conversation_path(identifier)
        if path != snap["path"] or self._db_fingerprint(self._read_db_state(path)) != snap["dbHash"]:
            raise StoreError("Antigravity 会话已变化，请重新读取。", 409)
        return serialize_records(snap["records"]), message_turns(antigravity_events(snap["records"]))

    @staticmethod
    def handoff_record(prompt, handoff):
        return {**prompt, "text": handoff, "attachments": 0}

    def create_edited_copy(self, identifier, version, source, baseline_source, mirror=True, *,
                           excerpt_mode=None, copy_title=None):
        with self.mutex, self.writer():
            snap = self.snapshots.get(version)
            if not snap or snap["id"] != identifier:
                raise StoreError("Antigravity 编辑快照已失效，请重新读取。", 409)
            if not isinstance(baseline_source, str) or fingerprint(baseline_source.encode("utf-8")) != snap["sourceHash"]:
                raise StoreError("Antigravity 原始编辑快照校验失败。", 409)

            path = self.conversation_path(identifier)
            new_cascade_id = str(uuid.uuid4())
            new_trajectory_id = str(uuid.uuid4())
            destination = self.owned(self.conversations_dir / (new_cascade_id + ".db"))
            if destination.exists():
                raise StoreError("Antigravity 副本目标文件已存在。")

            edited_records = parse_antigravity_jsonl(source)
            kind = "recovery" if excerpt_mode else "copy"
            directory, manifest = self._backup_db(identifier, path, snap["metadata"], baseline_source, kind)
            if not excerpt_mode:
                atomic_write(directory / "draft.jsonl", source.encode("utf-8"))
            with tempfile.TemporaryDirectory(prefix="ag-copy-") as temp_dir:
                staged = Path(temp_dir) / "copy.db"
                backup_database(directory / manifest["dbFile"], staged)
                db_state = self._read_db_state(staged)
                if self._db_fingerprint(db_state) != snap["dbHash"]:
                    manifest["status"] = "snapshot_failed"
                    atomic_write(directory / "journal.json", encode(manifest).encode())
                    raise StoreError("原会话在读取后已变化，请重新读取后再保存副本。", 409)
                new_steps, new_gen, new_exec, linked = self._prepare_steps(
                    db_state, snap["records"], edited_records, mirror=bool(mirror),
                    cascade_id=new_cascade_id, trajectory_id=new_trajectory_id,
                )
                if excerpt_mode == "handoff":
                    # Replace the entire input block so mentions and attachments cannot follow the text.
                    step = new_steps[0]
                    payload = pb_decode(step["step_payload"])
                    plain = edited_records[0]["text"].encode()
                    block = pb_encode([(2, 2, plain), (3, 2, pb_encode([(1, 2, plain)]))])
                    step["step_payload"] = pb_encode(pb_set(payload, 19, 2, block))
                    new_gen, new_exec = [], []
                self._write_conversation_db(
                    staged, new_steps, new_gen, new_exec,
                    new_cascade_id=new_cascade_id, new_trajectory_id=new_trajectory_id,
                )
                copied_state = self._read_db_state(staged)
                if excerpt_mode and self._db_fingerprint(self._read_db_state(path)) != snap["dbHash"]:
                    raise StoreError("Antigravity 会话已变化，请重新读取。", 409)
                backup_database(staged, destination)

            title = copy_title or snap["metadata"]["name"] + " · 编辑副本"
            annotation = self.annotations_dir / (new_cascade_id + ".pbtxt")
            try:
                self.annotations_dir.mkdir(parents=True, exist_ok=True)
                atomic_write(annotation, format_pbtxt_title(title).encode("utf-8"))
                self._sync_summary_db(
                    new_cascade_id, copied_state, title=title,
                    cwd=snap["metadata"].get("cwd", ""), create_if_missing=True,
                    source_id=identifier, trajectory_id=new_trajectory_id,
                )
            except Exception as error:
                if excerpt_mode or not isinstance(error, sqlite3.Error):
                    destination.unlink(missing_ok=True)
                    annotation.unlink(missing_ok=True)
                    raise
            self.catalog_cache.pop(new_cascade_id, None)
            return {
                "threadId": new_cascade_id,
                "title": title,
                "path": str(destination),
                "backupPath": str(directory),
                "linkedChanges": linked,
            }
