"""社群貼文與留言匯入器（支援 csv、json）。

以單篇貼文或留言為分析單位，保留說話者（作者／帳號）、來源、時間、原始位置 offset，
並完整保留討論串脈絡（item_id、parent_id、thread_id）。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

from qualcoder.models import DataType, Document, Segment, SourceFormat

_ID_KEYS = ("id", "post_id", "comment_id", "item_id", "uid")
_PARENT_KEYS = ("parent_id", "reply_to", "in_reply_to", "parent")
_THREAD_KEYS = ("thread_id", "root_id", "topic_id", "conversation_id")
_TEXT_KEYS = ("text", "content", "body", "message", "comment")
_SPEAKER_KEYS = ("author", "speaker", "username", "user", "handle", "screen_name", "name")
_TIME_KEYS = ("timestamp", "created_at", "datetime", "time", "date", "published_at")
_SOURCE_KEYS = ("source", "platform", "board", "channel", "forum")
_TYPE_KEYS = ("type", "kind", "item_type")
_CHILD_LIST_KEYS = ("comments", "replies", "children")


def _make_doc_id(source: str, seed: str) -> str:
    digest = hashlib.sha1(f"{source}:{seed[:200]}:{len(seed)}".encode("utf-8")).hexdigest()[:8]
    stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", Path(source).stem).strip("_") or "social"
    return f"{stem}_{digest}"


def _pick_first(record: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    lowered = {
        k.strip().lower(): v for k, v in record.items() if isinstance(k, str)
    }
    for key in keys:
        if key in lowered:
            val = lowered[key]
            if val is not None:
                s = str(val).strip()
                if s != "":
                    return s
    return None


def _decode_bytes(data: str | bytes) -> str:
    if isinstance(data, str):
        return data.lstrip("\ufeff")
    return data.decode("utf-8-sig")


def _flatten_json_items(payload: Any) -> list[dict[str, Any]]:
    """支援平面清單、外層物件包裝（posts/items/data）及巢狀 comments/replies 結構。"""
    if isinstance(payload, dict):
        for wrapper_key in ("items", "posts", "data", "messages", "records", "threads"):
            if wrapper_key in payload and isinstance(payload[wrapper_key], list):
                payload = payload[wrapper_key]
                break
        else:
            payload = [payload]

    if not isinstance(payload, list):
        raise ValueError("JSON 社群資料必須為物件陣列或包含陣列的物件。")

    flattened: list[dict[str, Any]] = []

    def visit(
        node: dict[str, Any],
        inherited_parent_id: str | None = None,
        inherited_thread_id: str | None = None,
    ) -> None:
        item = dict(node)
        children: list[dict[str, Any]] = []
        for child_key in _CHILD_LIST_KEYS:
            if child_key in item and isinstance(item[child_key], list):
                children.extend(c for c in item.pop(child_key) if isinstance(c, dict))

        item_id = _pick_first(item, _ID_KEYS)
        parent_id = _pick_first(item, _PARENT_KEYS) or inherited_parent_id
        thread_id = _pick_first(item, _THREAD_KEYS) or inherited_thread_id or (
            item_id if parent_id is None else None
        )

        if parent_id is not None and "parent_id" not in item:
            item["parent_id"] = parent_id
        if thread_id is not None and "thread_id" not in item:
            item["thread_id"] = thread_id

        flattened.append(item)

        next_parent = item_id
        next_thread = thread_id or item_id
        for child in children:
            visit(child, inherited_parent_id=next_parent, inherited_thread_id=next_thread)

    for entry in payload:
        if isinstance(entry, dict):
            visit(entry)

    return flattened


def _resolve_thread_ids(items: list[dict[str, Any]]) -> list[str | None]:
    """若未顯式提供 thread_id，沿 parent_id 回溯至討論串根貼文 ID。"""
    id_to_parent: dict[str, str | None] = {}
    explicit_threads: list[str | None] = []
    ids: list[str | None] = []

    for item in items:
        item_id = _pick_first(item, _ID_KEYS)
        parent_id = _pick_first(item, _PARENT_KEYS)
        thread_id = _pick_first(item, _THREAD_KEYS)
        ids.append(item_id)
        explicit_threads.append(thread_id)
        if item_id:
            id_to_parent[item_id] = parent_id

    resolved: list[str | None] = []
    for item_id, explicit_thread in zip(ids, explicit_threads):
        if explicit_thread:
            resolved.append(explicit_thread)
            continue
        if not item_id:
            resolved.append(None)
            continue
        curr = item_id
        visited = {curr}
        while id_to_parent.get(curr):
            nxt = id_to_parent[curr]
            if not nxt or nxt in visited:
                break
            visited.add(nxt)
            curr = nxt
        resolved.append(curr)
    return resolved


def _build_social_document(
    records: list[dict[str, Any]],
    source: str,
    source_format: SourceFormat,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    resolved_threads = _resolve_thread_ids(records)

    raw_parts: list[str] = []
    spans: list[tuple[int, int]] = []
    cursor = 0
    normalized_records: list[tuple[int, dict[str, Any], str, str | None]] = []

    for idx, rec in enumerate(records):
        text = _pick_first(rec, _TEXT_KEYS)
        if text is None:
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if raw_parts:
            cursor += 2  # "\n\n" separator
        start = cursor
        end = start + len(text)
        raw_parts.append(text)
        spans.append((start, end))
        cursor = end
        normalized_records.append((idx, rec, text, resolved_threads[idx]))

    raw_text = "\n\n".join(raw_parts)
    doc_id = document_id or _make_doc_id(source, raw_text)

    known_keys = set(
        _ID_KEYS + _PARENT_KEYS + _THREAD_KEYS + _TEXT_KEYS + _SPEAKER_KEYS + _TIME_KEYS + _SOURCE_KEYS + _TYPE_KEYS
    )

    segments: list[Segment] = []
    for seg_idx, ((orig_idx, rec, text, thread_id), (start, end)) in enumerate(
        zip(normalized_records, spans)
    ):
        item_id = _pick_first(rec, _ID_KEYS) or f"item_{orig_idx:04d}"
        parent_id = _pick_first(rec, _PARENT_KEYS)
        speaker = _pick_first(rec, _SPEAKER_KEYS)
        timestamp = _pick_first(rec, _TIME_KEYS)
        item_source = _pick_first(rec, _SOURCE_KEYS) or source
        seg_type = _pick_first(rec, _TYPE_KEYS)
        if not seg_type:
            seg_type = "comment" if parent_id else "post"

        extra_meta = {
            k: v
            for k, v in rec.items()
            if isinstance(k, str) and k.strip().lower() not in known_keys and v not in (None, "")
        }
        extra_meta["record_index"] = orig_idx

        segments.append(
            Segment(
                segment_id=f"{doc_id}_{item_id}",
                document_id=doc_id,
                index=seg_idx,
                text=text,
                speaker=speaker,
                source=item_source,
                timestamp=timestamp,
                char_start=start,
                char_end=end,
                item_id=item_id,
                parent_id=parent_id,
                thread_id=thread_id or (parent_id or item_id),
                segment_type=seg_type,
                metadata=extra_meta,
            )
        )

    return Document(
        document_id=doc_id,
        title=title or Path(source).stem,
        source=source,
        source_format=source_format,
        data_type=DataType.SOCIAL,
        raw_text=raw_text,
        segments=segments,
        metadata={"record_count": len(segments)},
    )


def _has_nonempty_csv_value(val: Any) -> bool:
    if isinstance(val, list):
        return any(str(item).strip() for item in val if item is not None)
    return bool((val or "").strip())


def import_csv(
    data: str | bytes,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    """匯入 CSV 社群貼文與留言資料。"""
    text = _decode_bytes(data)
    reader = csv.DictReader(io.StringIO(text))
    records = [
        {k: v for k, v in row.items() if k is not None}
        for row in reader
        if any(_has_nonempty_csv_value(v) for v in row.values())
    ]
    return _build_social_document(
        records=records,
        source=source,
        source_format=SourceFormat.CSV,
        document_id=document_id,
        title=title,
    )


def import_json(
    data: str | bytes,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    """匯入 JSON 社群貼文與留言資料（支援平面與巢狀討論串）。"""
    text = _decode_bytes(data)
    payload = json.loads(text)
    records = _flatten_json_items(payload)
    return _build_social_document(
        records=records,
        source=source,
        source_format=SourceFormat.JSON,
        document_id=document_id,
        title=title,
    )
