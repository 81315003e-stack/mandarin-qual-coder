"""訪談逐字稿匯入器（支援 txt、docx、srt）。

依說話輪次切分為 Segment，保留說話者、來源、時間戳與在 Document.raw_text 中的精確字元 offset。
"""

from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path
from typing import BinaryIO

from docx import Document as DocxDocument

from qualcoder.models import DataType, Document, Segment, SourceFormat

# 匹配常見逐字稿說話者前綴：
# 例：訪談員：... / [00:01:12] 受訪者A：... / 受訪者A (00:01:12)：... / Interviewer: ...
_SPEAKER_LINE_RE = re.compile(
    r"^(?P<lead_ws>[ \t]*)"
    r"(?:[\[\(（]?(?P<ts_before>\d{1,2}:\d{2}(?::\d{2})?)[\]\)）]?\s+)?"
    r"(?P<speaker>[^:\n：/，。？！、；「」『』《》\[\]\(\)（）]{1,24}?)"
    r"(?:\s*[\[\(（](?P<ts_after>\d{1,2}:\d{2}(?::\d{2})?)[\]\)）])?"
    r"(?P<colon>[:：])"
    r"(?!//)"
    r"(?P<after_ws>[ \t]*)"
)

# 匹配 SRT 中以中括號標示說話者，例如：[陳小華] 我覺得...
_SRT_BRACKET_SPEAKER_RE = re.compile(
    r"^(?P<lead_ws>[ \t]*)[\[\【](?P<speaker>[^\]\】\n]{1,24})[\]\】](?P<after_ws>[ \t]*)"
)

# 匹配 SRT 時間軸行
_SRT_TIME_RE = re.compile(
    r"^(?P<start>\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*-->\s*(?P<end>\d{2}:\d{2}:\d{2}[,\.]\d{3})(?:[^\n]*)$"
)

_NON_SPEAKER_PREFIXES = {"http", "https", "ftp", "mailto", "www"}


def _make_doc_id(source: str, raw_text: str) -> str:
    digest = hashlib.sha1(f"{source}:{raw_text[:200]}:{len(raw_text)}".encode("utf-8")).hexdigest()[:8]
    stem = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", Path(source).stem).strip("_") or "doc"
    return f"{stem}_{digest}"


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _match_speaker_prefix(line: str) -> dict[str, int | str | None] | None:
    """嘗試解析單行開頭的說話者標籤與時間戳。"""
    m = _SPEAKER_LINE_RE.match(line)
    if not m:
        return None
    speaker = m.group("speaker").strip()
    if not speaker:
        return None
    if speaker.lower() in _NON_SPEAKER_PREFIXES:
        return None
    if re.fullmatch(r"\d+", speaker):
        return None
    timestamp = m.group("ts_before") or m.group("ts_after")
    return {
        "speaker": speaker,
        "timestamp": timestamp,
        "content_offset": m.end(),
        "speaker_start": m.start("speaker"),
        "speaker_end": m.end("speaker"),
    }


def _segment_turns_from_raw_text(
    raw_text: str,
    document_id: str,
    source: str,
    line_to_paragraph: dict[int, int] | None = None,
) -> list[Segment]:
    """依說話輪次切分文本；若整份文本無說話者標記，則以非空段落切分。"""
    lines_with_ends = raw_text.splitlines(keepends=True)
    line_records: list[dict] = []
    cursor = 0
    for idx, raw_line in enumerate(lines_with_ends):
        line_no_nl = raw_line.rstrip("\n")
        line_start = cursor
        line_end = cursor + len(line_no_nl)
        cursor += len(raw_line)
        parsed = _match_speaker_prefix(line_no_nl) if line_no_nl.strip() else None
        line_records.append(
            {
                "line_index": idx,
                "text": line_no_nl,
                "start": line_start,
                "end": line_end,
                "parsed": parsed,
            }
        )

    # 只有當某個說話者標籤重複出現（至少一位說話者 ≥2 次）才視為逐字稿；
    # 否則像「研究題目：」「檢核說明：」這類一次性的欄位標題會被誤認為說話者。
    from collections import Counter

    speaker_counts = Counter(rec["parsed"]["speaker"] for rec in line_records if rec["parsed"])
    if not speaker_counts or max(speaker_counts.values()) < 2:
        for rec in line_records:
            rec["parsed"] = None
    has_any_speaker = any(rec["parsed"] is not None for rec in line_records)
    segments: list[Segment] = []

    if has_any_speaker:
        active: dict | None = None

        def flush_active() -> None:
            nonlocal active
            if active is None:
                return
            seg_start = active["char_start"]
            seg_end = active["char_end"]
            seg_text = raw_text[seg_start:seg_end]
            if seg_text.strip():
                seg_idx = len(segments)
                meta: dict = {
                    "line_start": active["line_start"],
                    "line_end": active["line_end"],
                }
                if active.get("speaker_char_start") is not None:
                    meta["speaker_char_start"] = active["speaker_char_start"]
                    meta["speaker_char_end"] = active["speaker_char_end"]
                if line_to_paragraph is not None:
                    para_ids = sorted(
                        {
                            line_to_paragraph[li]
                            for li in range(active["line_start"], active["line_end"] + 1)
                            if li in line_to_paragraph
                        }
                    )
                    meta["paragraph_indices"] = para_ids
                segments.append(
                    Segment(
                        segment_id=f"{document_id}_seg_{seg_idx:04d}",
                        document_id=document_id,
                        index=seg_idx,
                        text=seg_text,
                        speaker=active["speaker"],
                        source=source,
                        timestamp=active["timestamp"],
                        char_start=seg_start,
                        char_end=seg_end,
                        segment_type="turn",
                        metadata=meta,
                    )
                )
            active = None

        for rec in line_records:
            stripped = rec["text"].strip()
            if not stripped:
                continue
            parsed = rec["parsed"]
            if parsed is not None:
                flush_active()
                content_start = rec["start"] + int(parsed["content_offset"])
                # 若說話者行當行沒有文字（內容在下一行），延後到下一行設定起點
                has_inline_content = content_start < rec["end"] and bool(
                    raw_text[content_start : rec["end"]].strip()
                )
                active = {
                    "speaker": parsed["speaker"],
                    "timestamp": parsed["timestamp"],
                    "char_start": content_start if has_inline_content else None,
                    "char_end": rec["end"] if has_inline_content else None,
                    "line_start": rec["line_index"],
                    "line_end": rec["line_index"],
                    "speaker_char_start": rec["start"] + int(parsed["speaker_start"]),
                    "speaker_char_end": rec["start"] + int(parsed["speaker_end"]),
                }
            else:
                if active is None:
                    # 檔頭前言或尚未標示說話者的段落
                    active = {
                        "speaker": None,
                        "timestamp": None,
                        "char_start": rec["start"],
                        "char_end": rec["end"],
                        "line_start": rec["line_index"],
                        "line_end": rec["line_index"],
                    }
                else:
                    if active["char_start"] is None:
                        active["char_start"] = rec["start"]
                    active["char_end"] = rec["end"]
                    active["line_end"] = rec["line_index"]

        flush_active()
    else:
        # 無說話者標記：依非空段落切分
        para_start: int | None = None
        para_end: int | None = None
        para_line_start = 0
        para_line_end = 0

        def flush_para() -> None:
            nonlocal para_start, para_end
            if para_start is None or para_end is None:
                return
            seg_text = raw_text[para_start:para_end]
            if seg_text.strip():
                seg_idx = len(segments)
                meta: dict = {"line_start": para_line_start, "line_end": para_line_end}
                if line_to_paragraph is not None:
                    meta["paragraph_indices"] = sorted(
                        {
                            line_to_paragraph[li]
                            for li in range(para_line_start, para_line_end + 1)
                            if li in line_to_paragraph
                        }
                    )
                segments.append(
                    Segment(
                        segment_id=f"{document_id}_seg_{seg_idx:04d}",
                        document_id=document_id,
                        index=seg_idx,
                        text=seg_text,
                        speaker=None,
                        source=source,
                        timestamp=None,
                        char_start=para_start,
                        char_end=para_end,
                        segment_type="paragraph",
                        metadata=meta,
                    )
                )
            para_start = None
            para_end = None

        for rec in line_records:
            if not rec["text"].strip():
                flush_para()
                continue
            if para_start is None:
                para_start = rec["start"]
                para_line_start = rec["line_index"]
            para_end = rec["end"]
            para_line_end = rec["line_index"]
        flush_para()

    return segments


def import_txt(
    text: str,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    """匯入純文字訪談逐字稿（.txt）。"""
    raw_text = _normalize_newlines(text).lstrip("\ufeff")
    doc_id = document_id or _make_doc_id(source, raw_text)
    segments = _segment_turns_from_raw_text(raw_text, doc_id, source)
    return Document(
        document_id=doc_id,
        title=title or Path(source).stem,
        source=source,
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text=raw_text,
        segments=segments,
    )


def import_docx(
    path_or_bytes: Path | str | bytes | BinaryIO,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    """匯入 Word 訪談逐字稿（.docx）。"""
    if isinstance(path_or_bytes, (Path, str)):
        docx_doc = DocxDocument(str(path_or_bytes))
    elif isinstance(path_or_bytes, bytes):
        docx_doc = DocxDocument(io.BytesIO(path_or_bytes))
    else:
        docx_doc = DocxDocument(path_or_bytes)

    para_texts: list[str] = []
    line_to_paragraph: dict[int, int] = {}
    current_line = 0
    for p_idx, para in enumerate(docx_doc.paragraphs):
        p_text = _normalize_newlines(para.text)
        para_texts.append(p_text)
        sub_lines = p_text.split("\n")
        for _ in sub_lines:
            line_to_paragraph[current_line] = p_idx
            current_line += 1

    raw_text = "\n".join(para_texts)
    doc_id = document_id or _make_doc_id(source, raw_text)
    segments = _segment_turns_from_raw_text(
        raw_text, doc_id, source, line_to_paragraph=line_to_paragraph
    )
    return Document(
        document_id=doc_id,
        title=title or Path(source).stem,
        source=source,
        source_format=SourceFormat.DOCX,
        data_type=DataType.INTERVIEW,
        raw_text=raw_text,
        segments=segments,
        metadata={"paragraph_count": len(docx_doc.paragraphs)},
    )


def import_srt(
    text: str,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    """匯入字幕檔訪談逐字稿（.srt），保留時間軸、說話者與精確原文 offset。"""
    raw_text = _normalize_newlines(text).lstrip("\ufeff")
    doc_id = document_id or _make_doc_id(source, raw_text)

    lines_with_ends = raw_text.splitlines(keepends=True)
    line_spans: list[tuple[str, int, int]] = []
    cursor = 0
    for raw_line in lines_with_ends:
        content = raw_line.rstrip("\n")
        line_spans.append((content, cursor, cursor + len(content)))
        cursor += len(raw_line)

    segments: list[Segment] = []
    i = 0
    n = len(line_spans)

    while i < n:
        line, _, _ = line_spans[i]
        if not line.strip():
            i += 1
            continue

        subtitle_index: int | None = None
        if line.strip().isdigit() and i + 1 < n and _SRT_TIME_RE.match(line_spans[i + 1][0].strip()):
            subtitle_index = int(line.strip())
            i += 1

        if i >= n:
            break

        time_line, _, _ = line_spans[i]
        tm = _SRT_TIME_RE.match(time_line.strip())
        if not tm:
            i += 1
            continue

        timestamp = f"{tm.group('start')} --> {tm.group('end')}"
        i += 1

        content_lines: list[tuple[str, int, int]] = []
        while i < n and line_spans[i][0].strip():
            content_lines.append(line_spans[i])
            i += 1

        if not content_lines:
            continue

        first_line, first_start, _ = content_lines[0]
        _, _, last_end = content_lines[-1]

        speaker: str | None = None
        char_start = first_start
        meta: dict = {
            "subtitle_index": subtitle_index,
            "start_time": tm.group("start"),
            "end_time": tm.group("end"),
        }

        parsed = _match_speaker_prefix(first_line)
        if parsed is not None:
            speaker = str(parsed["speaker"])
            char_start = first_start + int(parsed["content_offset"])
            meta["speaker_char_start"] = first_start + int(parsed["speaker_start"])
            meta["speaker_char_end"] = first_start + int(parsed["speaker_end"])
        else:
            bm = _SRT_BRACKET_SPEAKER_RE.match(first_line)
            if bm:
                speaker = bm.group("speaker").strip()
                char_start = first_start + bm.end()
                meta["speaker_char_start"] = first_start + bm.start("speaker")
                meta["speaker_char_end"] = first_start + bm.end("speaker")

        seg_text = raw_text[char_start:last_end]
        if not seg_text.strip():
            continue

        seg_idx = len(segments)
        segments.append(
            Segment(
                segment_id=f"{document_id or doc_id}_seg_{seg_idx:04d}",
                document_id=doc_id,
                index=seg_idx,
                text=seg_text,
                speaker=speaker,
                source=source,
                timestamp=timestamp,
                char_start=char_start,
                char_end=last_end,
                segment_type="turn" if speaker else "subtitle",
                metadata=meta,
            )
        )

    return Document(
        document_id=doc_id,
        title=title or Path(source).stem,
        source=source,
        source_format=SourceFormat.SRT,
        data_type=DataType.INTERVIEW,
        raw_text=raw_text,
        segments=segments,
    )
