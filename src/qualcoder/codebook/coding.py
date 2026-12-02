"""即時命中、人工標記（漏抓／誤抓）與最終編碼結果計算（M3）。

核心公式（人工標記與規則命中分開儲存）：
- 規則命中 `R`：由代碼的規則積木／regex 即時比對去識別化段落產生。
- 人工標記 `M_pos`（`should_code`）與 `M_fp`（`false_positive`）：獨立存於 `ManualAnnotationStore`。
- 三個清單：
  1. 命中（`hits`）：`R − M_fp`（規則有效命中；另保留 `rule_hits = R` 供追蹤）
  2. 漏抓（`missed`）：`M_pos − R`（人工標了「應該編這個代碼」但規則沒抓到）
  3. 可能誤抓（`false_positives`）：`R ∩ M_fp`（規則抓到但人工標為「這是誤抓」）
- 最終編碼結果（`final_codings`）：`(R − M_fp) ∪ M_pos`，每筆皆標註來源（`rule` / `manual`）。
"""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

from qualcoder.codebook.models import (
    Code,
    Codebook,
    ManualAnnotation,
    ManualAnnotationStore,
)
from qualcoder.codebook.rules import (
    DEFAULT_REGEX_TIMEOUT_SECONDS,
    RuleExecutionError,
    RuleMatchSpan,
    match_code_rules_on_text,
)
from qualcoder.models import Document


class SegmentHit(BaseModel):
    """單一段落在某代碼下的命中或人工標記摘要。"""

    document_id: str
    document_title: str
    segment_id: str
    segment_index: int
    speaker: str | None = None
    text: str
    spans: list[RuleMatchSpan] = Field(default_factory=list)
    manual_label: Literal["should_code", "false_positive"] | None = None
    manual_source: Literal["manual", "llm_accepted"] | None = None
    manual_note: str = ""


class FinalCodingEntry(BaseModel):
    """最終編碼結果的一筆紀錄（明確保留來源：rule / manual / llm_accepted）。"""

    code_id: str
    code_name: str
    document_id: str
    document_title: str
    segment_id: str
    segment_index: int
    speaker: str | None = None
    text: str
    source: Literal["rule", "manual", "llm_accepted"]
    manual_confirmed: bool = False
    spans: list[RuleMatchSpan] = Field(default_factory=list)
    note: str = ""


class CodeEvaluationResult(BaseModel):
    """單一代碼在所選去識別化文件上的即時評估結果。"""

    code_id: str
    code_name: str
    rule_hits: list[SegmentHit] = Field(default_factory=list)
    hits: list[SegmentHit] = Field(default_factory=list)
    missed: list[SegmentHit] = Field(default_factory=list)
    false_positives: list[SegmentHit] = Field(default_factory=list)
    final_codings: list[FinalCodingEntry] = Field(default_factory=list)
    doc_distribution: dict[str, int] = Field(default_factory=dict)
    rule_hit_doc_distribution: dict[str, int] = Field(default_factory=dict)
    rule_errors: list[RuleExecutionError] = Field(default_factory=list)

    @property
    def rule_source_count(self) -> int:
        return sum(1 for entry in self.final_codings if entry.source == "rule")

    @property
    def manual_source_count(self) -> int:
        return sum(1 for entry in self.final_codings if entry.source == "manual")

    @property
    def llm_accepted_source_count(self) -> int:
        return sum(1 for entry in self.final_codings if entry.source == "llm_accepted")


def set_manual_annotation(
    store: ManualAnnotationStore,
    *,
    code_id: str,
    document_id: str,
    segment_id: str,
    label: Literal["should_code", "false_positive"] | None,
    note: str = "",
    source: Literal["manual", "llm_accepted"] = "manual",
) -> ManualAnnotationStore:
    """新增、更新或移除單筆人工標記（不修改原物件，回傳新的 ManualAnnotationStore）。"""
    remaining = [
        ann
        for ann in store.annotations
        if not (ann.code_id == code_id and ann.segment_id == segment_id)
    ]
    if label is not None:
        remaining.append(
            ManualAnnotation(
                code_id=code_id,
                document_id=document_id,
                segment_id=segment_id,
                label=label,
                source=source,
                note=note.strip(),
                created_at=datetime.now(timezone.utc),
            )
        )
    return store.model_copy(
        update={
            "updated_at": datetime.now(timezone.utc),
            "annotations": remaining,
        }
    )


def remove_annotations_for_code(
    store: ManualAnnotationStore,
    code_id: str,
) -> ManualAnnotationStore:
    """刪除指定代碼的所有人工標記（例如刪除代碼時清理用）。"""
    remaining = [ann for ann in store.annotations if ann.code_id != code_id]
    return store.model_copy(
        update={
            "updated_at": datetime.now(timezone.utc),
            "annotations": remaining,
        }
    )


def evaluate_code_on_documents(
    code: Code,
    documents: list[Document],
    annotations: list[ManualAnnotation] | ManualAnnotationStore | None = None,
    *,
    timeout: float = DEFAULT_REGEX_TIMEOUT_SECONDS,
) -> CodeEvaluationResult:
    """針對單一代碼在所選去識別化文件上計算：命中、漏抓、可能誤抓與最終編碼結果。"""
    ann_list = (
        annotations.annotations
        if isinstance(annotations, ManualAnnotationStore)
        else list(annotations or [])
    )
    ann_by_seg: dict[str, ManualAnnotation] = {
        ann.segment_id: ann for ann in ann_list if ann.code_id == code.id
    }

    rule_hits: list[SegmentHit] = []
    hits: list[SegmentHit] = []
    missed: list[SegmentHit] = []
    false_positives: list[SegmentHit] = []
    final_codings: list[FinalCodingEntry] = []

    doc_distribution: dict[str, int] = {doc.document_id: 0 for doc in documents}
    rule_hit_doc_distribution: dict[str, int] = {doc.document_id: 0 for doc in documents}
    seen_errors: set[tuple[str, str, str]] = set()
    rule_errors: list[RuleExecutionError] = []

    for doc in documents:
        for seg in doc.segments:
            spans, seg_errors = match_code_rules_on_text(
                code.rules,
                seg.text,
                timeout=timeout,
            )
            for err in seg_errors:
                key = (err.rule_id, err.error_type, err.message)
                if key not in seen_errors:
                    seen_errors.add(key)
                    rule_errors.append(err)

            ann = ann_by_seg.get(seg.segment_id)
            manual_label = ann.label if ann is not None else None
            manual_source = ann.source if ann is not None else None
            manual_note = ann.note if ann is not None else ""
            matched = bool(spans)

            if matched:
                seg_hit = SegmentHit(
                    document_id=doc.document_id,
                    document_title=doc.title,
                    segment_id=seg.segment_id,
                    segment_index=seg.index,
                    speaker=seg.speaker,
                    text=seg.text,
                    spans=spans,
                    manual_label=manual_label,
                    manual_source=manual_source,
                    manual_note=manual_note,
                )
                rule_hits.append(seg_hit)

                if manual_label == "false_positive":
                    false_positives.append(seg_hit)
                else:
                    hits.append(seg_hit)
                    rule_hit_doc_distribution[doc.document_id] = (
                        rule_hit_doc_distribution.get(doc.document_id, 0) + 1
                    )
                    final_codings.append(
                        FinalCodingEntry(
                            code_id=code.id,
                            code_name=code.name,
                            document_id=doc.document_id,
                            document_title=doc.title,
                            segment_id=seg.segment_id,
                            segment_index=seg.index,
                            speaker=seg.speaker,
                            text=seg.text,
                            source="rule",
                            manual_confirmed=(manual_label == "should_code"),
                            spans=spans,
                            note=manual_note,
                        )
                    )
                    doc_distribution[doc.document_id] = (
                        doc_distribution.get(doc.document_id, 0) + 1
                    )
            elif manual_label == "should_code":
                coding_source: Literal["manual", "llm_accepted"] = (
                    "llm_accepted" if manual_source == "llm_accepted" else "manual"
                )
                seg_missed = SegmentHit(
                    document_id=doc.document_id,
                    document_title=doc.title,
                    segment_id=seg.segment_id,
                    segment_index=seg.index,
                    speaker=seg.speaker,
                    text=seg.text,
                    spans=[],
                    manual_label="should_code",
                    manual_source=coding_source,
                    manual_note=manual_note,
                )
                missed.append(seg_missed)
                final_codings.append(
                    FinalCodingEntry(
                        code_id=code.id,
                        code_name=code.name,
                        document_id=doc.document_id,
                        document_title=doc.title,
                        segment_id=seg.segment_id,
                        segment_index=seg.index,
                        speaker=seg.speaker,
                        text=seg.text,
                        source=coding_source,
                        manual_confirmed=True,
                        spans=[],
                        note=manual_note,
                    )
                )
                doc_distribution[doc.document_id] = (
                    doc_distribution.get(doc.document_id, 0) + 1
                )

    return CodeEvaluationResult(
        code_id=code.id,
        code_name=code.name,
        rule_hits=rule_hits,
        hits=hits,
        missed=missed,
        false_positives=false_positives,
        final_codings=final_codings,
        doc_distribution=doc_distribution,
        rule_hit_doc_distribution=rule_hit_doc_distribution,
        rule_errors=rule_errors,
    )


def evaluate_codebook_on_documents(
    codebook: Codebook,
    documents: list[Document],
    annotations: list[ManualAnnotation] | ManualAnnotationStore | None = None,
    *,
    timeout: float = DEFAULT_REGEX_TIMEOUT_SECONDS,
) -> dict[str, CodeEvaluationResult]:
    """一次評估整個編碼簿所有代碼，回傳 `code_id -> CodeEvaluationResult`。"""
    return {
        code.id: evaluate_code_on_documents(
            code,
            documents,
            annotations,
            timeout=timeout,
        )
        for code in codebook.codes
    }


def highlight_segment_html(text: str, spans: list[RuleMatchSpan]) -> str:
    """將命中區間在原文中以安全轉義的 HTML `<mark>` 高亮顯示。"""
    if not spans:
        return html.escape(text)

    # 合併重疊區間
    intervals = sorted(
        (max(0, min(s.start, len(text))), max(0, min(s.end, len(text))))
        for s in spans
        if s.end > s.start
    )
    if not intervals:
        return html.escape(text)

    merged: list[tuple[int, int]] = [intervals[0]]
    for start, end in intervals[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))

    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            parts.append(html.escape(text[cursor:start]))
        parts.append(
            "<mark style='background-color:#ffe58f;padding:0 2px;border-radius:2px;'>"
            f"{html.escape(text[start:end])}"
            "</mark>"
        )
        cursor = end
    if cursor < len(text):
        parts.append(html.escape(text[cursor:]))
    return "".join(parts)
