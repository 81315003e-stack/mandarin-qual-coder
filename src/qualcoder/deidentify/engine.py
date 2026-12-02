"""去識別化核心引擎：候選生成、人工審核套用、替換對照表建構與還原。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

from qualcoder.deidentify.rules import (
    CATEGORY_LABELS_ZH,
    EntityCategory,
    UserEntityLists,
    detect_rule_matches,
    detect_user_list_matches,
    resolve_overlaps,
)
from qualcoder.models import Document, Segment
from qualcoder.normalize import canonicalize_entity, normalize_for_matching


class CandidateStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    MODIFIED = "modified"
    REJECTED = "rejected"


class RedactionCandidate(BaseModel):
    """單筆候選替換項目，供使用者逐筆接受、修改或拒絕。"""

    candidate_id: str
    document_id: str
    segment_id: str
    segment_index: int
    field: Literal["text", "speaker"] = "text"
    category: EntityCategory
    original_text: str
    normalized_text: str
    suggested_replacement: str
    replacement: str
    start: int
    end: int
    doc_char_start: int | None = None
    doc_char_end: int | None = None
    context: str
    source: Literal["rule", "user_list"]
    rule_name: str
    status: CandidateStatus = CandidateStatus.PENDING
    reason: str = ""


class MappingOccurrence(BaseModel):
    """單次實際替換的位置與原文紀錄（支援 100% 精確還原）。"""

    candidate_id: str
    segment_id: str
    field: Literal["text", "speaker"]
    category: EntityCategory
    original_text: str
    replacement: str
    original_start: int
    original_end: int
    redacted_start: int
    redacted_end: int
    status: CandidateStatus
    reason: str = ""


class MappingTable(BaseModel):
    """去識別化替換對照表（僅存於本機 data/private/）。"""

    document_id: str
    source: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    placeholder_to_original: dict[str, str] = Field(default_factory=dict)
    placeholder_to_variants: dict[str, list[str]] = Field(default_factory=dict)
    placeholder_categories: dict[str, EntityCategory] = Field(default_factory=dict)
    occurrences: list[MappingOccurrence] = Field(default_factory=list)


class DeidentificationResult(BaseModel):
    """確認去識別化後的完整輸出（含去識別化文件與本機替換對照表）。"""

    deidentified_document: Document
    mapping_table: MappingTable
    applied_count: int
    rejected_count: int
    pending_count: int


def _make_context_snippet(text: str, start: int, end: int, radius: int = 18) -> str:
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(text) else ""
    return f"{prefix}{text[left:start]}【{text[start:end]}】{text[end:right]}{suffix}".replace(
        "\n", " "
    )


def generate_candidates(
    document: Document,
    user_lists: UserEntityLists | None = None,
    enabled_categories: set[EntityCategory] | None = None,
    include_speaker: bool = True,
) -> list[RedactionCandidate]:
    """對整份文件的所有 Segment（文本與可選的說話者欄位）產生去識別化候選清單。"""
    entity_counters: dict[EntityCategory, int] = {}
    entity_placeholders: dict[tuple[EntityCategory, str], str] = {}
    candidates: list[RedactionCandidate] = []

    def get_placeholder(category: EntityCategory, original_text: str) -> str:
        canon = canonicalize_entity(original_text, category.value)
        key = (category, canon)
        if key not in entity_placeholders:
            next_num = entity_counters.get(category, 0) + 1
            entity_counters[category] = next_num
            label = CATEGORY_LABELS_ZH[category]
            entity_placeholders[key] = f"[{label}_{next_num:02d}]"
        return entity_placeholders[key]

    def scan_field(seg: Segment, field: Literal["text", "speaker"], value: str) -> None:
        raw_matches = detect_rule_matches(value, enabled_categories=enabled_categories)
        raw_matches.extend(detect_user_list_matches(value, user_lists=user_lists))
        resolved = resolve_overlaps(raw_matches)

        for rm in resolved:
            orig = value[rm.start : rm.end]
            placeholder = get_placeholder(rm.category, orig)
            cand_idx = len(candidates) + 1
            doc_start: int | None = None
            doc_end: int | None = None
            if field == "text":
                doc_start = seg.char_start + rm.start
                doc_end = seg.char_start + rm.end
            elif (
                field == "speaker"
                and "speaker_char_start" in seg.metadata
                and isinstance(seg.metadata["speaker_char_start"], int)
            ):
                doc_start = seg.metadata["speaker_char_start"] + rm.start
                doc_end = seg.metadata["speaker_char_start"] + rm.end

            candidates.append(
                RedactionCandidate(
                    candidate_id=f"cand_{cand_idx:04d}",
                    document_id=document.document_id,
                    segment_id=seg.segment_id,
                    segment_index=seg.index,
                    field=field,
                    category=rm.category,
                    original_text=orig,
                    normalized_text=normalize_for_matching(orig),
                    suggested_replacement=placeholder,
                    replacement=placeholder,
                    start=rm.start,
                    end=rm.end,
                    doc_char_start=doc_start,
                    doc_char_end=doc_end,
                    context=_make_context_snippet(value, rm.start, rm.end),
                    source="user_list" if rm.source == "user_list" else "rule",
                    rule_name=rm.rule_name,
                    status=CandidateStatus.PENDING,
                )
            )

    for seg in document.segments:
        if include_speaker and seg.speaker:
            scan_field(seg, "speaker", seg.speaker)
        scan_field(seg, "text", seg.text)

    return candidates


def _apply_field_replacements(
    text: str,
    field_candidates: list[RedactionCandidate],
) -> tuple[str, list[tuple[RedactionCandidate, int, int]]]:
    """由左至右組裝替換後字串，並回傳每筆替換在去識別化字串中的新 offset。"""
    ordered = sorted(field_candidates, key=lambda c: (c.start, c.end))
    out_parts: list[str] = []
    cursor = 0
    new_cursor = 0
    placed: list[tuple[RedactionCandidate, int, int]] = []

    for cand in ordered:
        if cand.start < cursor:
            raise ValueError(
                f"候選項目區間重疊：{cand.candidate_id} ({cand.start}-{cand.end}) 與先前位置 {cursor} 衝突。"
            )
        unchanged = text[cursor : cand.start]
        out_parts.append(unchanged)
        new_cursor += len(unchanged)

        rep = cand.replacement
        red_start = new_cursor
        out_parts.append(rep)
        new_cursor += len(rep)
        red_end = new_cursor
        placed.append((cand, red_start, red_end))
        cursor = cand.end

    out_parts.append(text[cursor:])
    return "".join(out_parts), placed


def apply_redactions(
    document: Document,
    candidates: list[RedactionCandidate],
) -> DeidentificationResult:
    """根據使用者審核結果（僅套用 accepted / modified）產出去識別化文件與替換對照表。"""
    active_by_seg_field: dict[tuple[str, str], list[RedactionCandidate]] = {}
    applied_count = 0
    rejected_count = 0
    pending_count = 0

    for cand in candidates:
        if cand.status in (CandidateStatus.ACCEPTED, CandidateStatus.MODIFIED):
            active_by_seg_field.setdefault((cand.segment_id, cand.field), []).append(cand)
            applied_count += 1
        elif cand.status == CandidateStatus.REJECTED:
            rejected_count += 1
        else:
            pending_count += 1

    # 先同步更新 raw_text（依 doc_char_start/doc_char_end），並計算每段新 offset
    raw_patches: list[tuple[int, int, str]] = []
    for seg_field_cands in active_by_seg_field.values():
        for cand in seg_field_cands:
            if cand.doc_char_start is not None and cand.doc_char_end is not None:
                raw_patches.append((cand.doc_char_start, cand.doc_char_end, cand.replacement))
    raw_patches.sort(key=lambda item: (item[0], item[1]))

    def map_raw_offset(orig_pos: int, is_end: bool = False) -> int:
        delta = 0
        for p_start, p_end, p_rep in raw_patches:
            if p_end <= orig_pos:
                delta += len(p_rep) - (p_end - p_start)
            elif is_end and p_start < orig_pos <= p_end:
                delta += len(p_rep) - (p_end - p_start)
        return orig_pos + delta

    raw_out_parts: list[str] = []
    raw_cursor = 0
    for p_start, p_end, p_rep in raw_patches:
        if p_start < raw_cursor:
            continue
        raw_out_parts.append(document.raw_text[raw_cursor:p_start])
        raw_out_parts.append(p_rep)
        raw_cursor = p_end
    raw_out_parts.append(document.raw_text[raw_cursor:])
    new_raw_text = "".join(raw_out_parts)

    occurrences: list[MappingOccurrence] = []
    placeholder_to_original: dict[str, str] = {}
    placeholder_to_variants: dict[str, list[str]] = {}
    placeholder_categories: dict[str, EntityCategory] = {}

    new_segments: list[Segment] = []
    for seg in document.segments:
        text_cands = active_by_seg_field.get((seg.segment_id, "text"), [])
        speaker_cands = active_by_seg_field.get((seg.segment_id, "speaker"), [])

        new_text, placed_text = _apply_field_replacements(seg.text, text_cands)
        if seg.speaker is not None and speaker_cands:
            new_speaker, placed_speaker = _apply_field_replacements(seg.speaker, speaker_cands)
        else:
            new_speaker = seg.speaker
            placed_speaker = []

        for cand, red_start, red_end in placed_speaker + placed_text:
            occurrences.append(
                MappingOccurrence(
                    candidate_id=cand.candidate_id,
                    segment_id=seg.segment_id,
                    field=cand.field,
                    category=cand.category,
                    original_text=cand.original_text,
                    replacement=cand.replacement,
                    original_start=cand.start,
                    original_end=cand.end,
                    redacted_start=red_start,
                    redacted_end=red_end,
                    status=cand.status,
                    reason=cand.reason,
                )
            )
            placeholder_to_original.setdefault(cand.replacement, cand.original_text)
            variants = placeholder_to_variants.setdefault(cand.replacement, [])
            if cand.original_text not in variants:
                variants.append(cand.original_text)
            placeholder_categories.setdefault(cand.replacement, cand.category)

        new_char_start = map_raw_offset(seg.char_start, is_end=False)
        new_char_end = new_char_start + len(new_text)

        new_meta = dict(seg.metadata)
        if "speaker_char_start" in new_meta and isinstance(new_meta["speaker_char_start"], int):
            new_sp_start = map_raw_offset(new_meta["speaker_char_start"], is_end=False)
            new_meta["speaker_char_start"] = new_sp_start
            new_meta["speaker_char_end"] = new_sp_start + len(new_speaker or "")

        new_segments.append(
            seg.model_copy(
                update={
                    "text": new_text,
                    "speaker": new_speaker,
                    "char_start": new_char_start,
                    "char_end": new_char_end,
                    "metadata": new_meta,
                }
            )
        )

    deid_doc = document.model_copy(
        update={
            "raw_text": new_raw_text,
            "segments": new_segments,
            "metadata": {
                **document.metadata,
                "deidentified": True,
                "deidentified_at": datetime.now(timezone.utc).isoformat(),
                "applied_redactions": applied_count,
            },
        }
    )

    mapping_table = MappingTable(
        document_id=document.document_id,
        source=document.source,
        placeholder_to_original=placeholder_to_original,
        placeholder_to_variants=placeholder_to_variants,
        placeholder_categories=placeholder_categories,
        occurrences=occurrences,
    )

    return DeidentificationResult(
        deidentified_document=deid_doc,
        mapping_table=mapping_table,
        applied_count=applied_count,
        rejected_count=rejected_count,
        pending_count=pending_count,
    )


def restore_text(deidentified_text: str, mapping_table: MappingTable) -> str:
    """利用替換對照表將一般去識別化字串還原（由長代號優先替換）。"""
    restored = deidentified_text
    for placeholder in sorted(mapping_table.placeholder_to_original, key=len, reverse=True):
        restored = restored.replace(placeholder, mapping_table.placeholder_to_original[placeholder])
    return restored


def restore_document(deidentified_document: Document, mapping_table: MappingTable) -> Document:
    """利用逐筆位置對照表將去識別化 Document 100% 精確還原回原始內容。"""
    occ_by_seg_field: dict[tuple[str, str], list[MappingOccurrence]] = {}
    for occ in mapping_table.occurrences:
        occ_by_seg_field.setdefault((occ.segment_id, occ.field), []).append(occ)

    def restore_field(value: str, occs: list[MappingOccurrence]) -> str:
        out = value
        for occ in sorted(occs, key=lambda o: o.redacted_start, reverse=True):
            out = out[: occ.redacted_start] + occ.original_text + out[occ.redacted_end :]
        return out

    # 同時還原 raw_text：收集所有在 raw_text 裡對應的區間
    raw_restores: list[tuple[int, int, str]] = []
    restored_segments: list[Segment] = []

    for seg in deidentified_document.segments:
        text_occs = occ_by_seg_field.get((seg.segment_id, "text"), [])
        speaker_occs = occ_by_seg_field.get((seg.segment_id, "speaker"), [])

        for occ in text_occs:
            raw_restores.append(
                (seg.char_start + occ.redacted_start, seg.char_start + occ.redacted_end, occ.original_text)
            )
        if "speaker_char_start" in seg.metadata and isinstance(seg.metadata["speaker_char_start"], int):
            sp_base = seg.metadata["speaker_char_start"]
            for occ in speaker_occs:
                raw_restores.append(
                    (sp_base + occ.redacted_start, sp_base + occ.redacted_end, occ.original_text)
                )

    raw_restores.sort(key=lambda item: (item[0], item[1]))

    def map_restore_offset(red_pos: int) -> int:
        delta = 0
        for r_start, r_end, orig_str in raw_restores:
            if r_end <= red_pos:
                delta += len(orig_str) - (r_end - r_start)
        return red_pos + delta

    restored_raw = deidentified_document.raw_text
    for r_start, r_end, orig_str in reversed(raw_restores):
        restored_raw = restored_raw[:r_start] + orig_str + restored_raw[r_end:]

    for seg in deidentified_document.segments:
        text_occs = occ_by_seg_field.get((seg.segment_id, "text"), [])
        speaker_occs = occ_by_seg_field.get((seg.segment_id, "speaker"), [])

        restored_text = restore_field(seg.text, text_occs)
        restored_speaker = (
            restore_field(seg.speaker, speaker_occs) if seg.speaker is not None else None
        )
        restored_start = map_restore_offset(seg.char_start)
        restored_end = restored_start + len(restored_text)

        new_meta = dict(seg.metadata)
        if "speaker_char_start" in new_meta and isinstance(new_meta["speaker_char_start"], int):
            new_sp_start = map_restore_offset(new_meta["speaker_char_start"])
            new_meta["speaker_char_start"] = new_sp_start
            new_meta["speaker_char_end"] = new_sp_start + len(restored_speaker or "")

        restored_segments.append(
            seg.model_copy(
                update={
                    "text": restored_text,
                    "speaker": restored_speaker,
                    "char_start": restored_start,
                    "char_end": restored_end,
                    "metadata": new_meta,
                }
            )
        )

    clean_meta = dict(deidentified_document.metadata)
    clean_meta["deidentified"] = False
    return deidentified_document.model_copy(
        update={
            "raw_text": restored_raw,
            "segments": restored_segments,
            "metadata": clean_meta,
        }
    )
