"""⑤ 分析結果：純本機統計、矩陣、共現、代表性引文、釘選存取與圖表／匯出（M6）。

核心設計原則：
- 100% 本機計算，不呼叫任何外部 API。
- 資料來源固定為最終編碼結果（rule / manual / llm_accepted），沿用 evaluate_codebook_on_documents。
- 圖表採用 Altair（Streamlit 內建）與色盲友善配色（Okabe-Ito / Viridis），標題與標籤為白話繁體中文。
- 所有數字皆附提醒：頻率不等於重要性，質性研究中的數字僅作為輔助描述。
"""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

import altair as alt
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from qualcoder.codebook.coding import (
    CodeEvaluationResult,
    FinalCodingEntry,
    evaluate_codebook_on_documents,
)
from qualcoder.codebook.models import (
    Code,
    Codebook,
    ManualAnnotationStore,
    code_hierarchy_path,
    descendant_code_ids,
    ordered_codes_hierarchy,
)
from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.models import DataType, Document, Segment

# ── 常數與色盲友善配色（Okabe-Ito）────────────────────────────────────────────

ALL_CODING_SOURCES: tuple[Literal["rule", "manual", "llm_accepted"], ...] = (
    "rule",
    "manual",
    "llm_accepted",
)

SOURCE_LABELS_ZH: dict[str, str] = {
    "rule": "規則命中（rule）",
    "manual": "人工標記（manual）",
    "llm_accepted": "AI 候選人工接受（llm_accepted）",
}

QUOTE_PRIORITY_LABELS_ZH: dict[str, str] = {
    "typical_example": "代碼卡典型例子",
    "manual": "人工標記",
    "llm_accepted": "AI 候選人工接受",
    "rule": "規則命中",
}

QUOTE_PRIORITY_RANK: dict[str, int] = {
    "typical_example": 0,
    "manual": 1,
    "llm_accepted": 2,
    "rule": 3,
}

# Okabe-Ito 色盲友善調色盤
OKABE_ITO_PALETTE: list[str] = [
    "#0072B2",  # 藍
    "#E69F00",  # 橘
    "#009E73",  # 綠
    "#56B4E9",  # 天藍
    "#D55E00",  # 朱紅
    "#CC79A7",  # 紫紅
    "#F0E442",  # 黃
    "#999999",  # 灰
]

QUALITATIVE_FREQUENCY_REMINDER = (
    "【質性研究提醒】頻率不等於重要性：出現次數較多的代碼不一定比罕見但關鍵的洞見更重要；"
    "本頁所有次數、比例與矩陣皆為輔助您掌握資料分布與檢視全貌的描述工具，最終詮釋仍須回到文本脈絡與研究問題。"
)


# ── 資料模型 ─────────────────────────────────────────────────────────────────


class AnalysisFilter(BaseModel):
    """⑤ 頁面頂端共用篩選條件。"""

    document_ids: list[str] | None = None
    code_ids: list[str] | None = None
    sources: list[Literal["rule", "manual", "llm_accepted"]] = Field(
        default_factory=lambda: ["rule", "manual", "llm_accepted"]
    )


class CodeFrequencyRow(BaseModel):
    """單一代碼的頻率統計列。"""

    code_id: str
    code_name: str
    hierarchy_path: str
    parent_id: str | None = None
    depth: int = 0
    segment_count: int
    direct_segment_count: int
    document_count: int
    total_segments: int
    total_documents: int
    proportion: float
    rule_count: int = 0
    manual_count: int = 0
    llm_accepted_count: int = 0
    rolled_up: bool = False


class CaseCodeMatrixResult(BaseModel):
    """案例 × 代碼矩陣計算結果（同時保留次數與有／無矩陣）。"""

    document_ids: list[str]
    document_labels: list[str]
    code_ids: list[str]
    code_labels: list[str]
    counts: dict[str, dict[str, int]]  # doc_id -> code_id -> segment_count
    binary: dict[str, dict[str, int]]  # doc_id -> code_id -> 0/1

    def to_dataframe(self, *, binary: bool = False) -> pd.DataFrame:
        data: list[dict[str, Any]] = []
        source_map = self.binary if binary else self.counts
        for doc_id, doc_label in zip(self.document_ids, self.document_labels):
            row: dict[str, Any] = {"文件／案例": doc_label}
            doc_counts = source_map.get(doc_id, {})
            for cid, clabel in zip(self.code_ids, self.code_labels):
                val = doc_counts.get(cid, 0)
                row[clabel] = ("有" if val > 0 else "無") if binary else val
            data.append(row)
        return pd.DataFrame(data)

    def to_numeric_dataframe(self, *, binary: bool = False) -> pd.DataFrame:
        data: list[dict[str, Any]] = []
        source_map = self.binary if binary else self.counts
        for doc_id, doc_label in zip(self.document_ids, self.document_labels):
            row: dict[str, Any] = {"文件／案例": doc_label}
            doc_counts = source_map.get(doc_id, {})
            for cid, clabel in zip(self.code_ids, self.code_labels):
                row[clabel] = int(doc_counts.get(cid, 0))
            data.append(row)
        return pd.DataFrame(data)


class CooccurrenceSegmentItem(BaseModel):
    """共現矩陣某一格對應的段落明細（供使用者點選檢視原文）。"""

    document_id: str
    document_title: str
    segment_id: str
    segment_index: int
    speaker: str | None = None
    text: str
    matched_code_ids: list[str] = Field(default_factory=list)


class CooccurrenceMatrixResult(BaseModel):
    """兩代碼共現次數與 Jaccard 指標矩陣。"""

    level: Literal["segment", "document"]
    code_ids: list[str]
    code_labels: list[str]
    counts: dict[str, dict[str, int]]  # code_i -> code_j -> co-occurrence count
    jaccard: dict[str, dict[str, float]]  # code_i -> code_j -> Jaccard index
    pair_units: dict[str, list[str]]  # "code_a::code_b" -> shared segment_ids or document_ids
    pair_segments: dict[str, list[CooccurrenceSegmentItem]]  # "code_a::code_b" -> segments to display

    @staticmethod
    def pair_key(code_a: str, code_b: str) -> str:
        lo, hi = sorted((code_a, code_b))
        return f"{lo}::{hi}"

    def get_segments_for_pair(self, code_a: str, code_b: str) -> list[CooccurrenceSegmentItem]:
        return self.pair_segments.get(self.pair_key(code_a, code_b), [])

    def to_count_dataframe(self) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        for ci, label_i in zip(self.code_ids, self.code_labels):
            row: dict[str, Any] = {"代碼": label_i}
            for cj, label_j in zip(self.code_ids, self.code_labels):
                row[label_j] = self.counts.get(ci, {}).get(cj, 0)
            rows.append(row)
        return pd.DataFrame(rows)

    def to_jaccard_dataframe(self) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        for ci, label_i in zip(self.code_ids, self.code_labels):
            row: dict[str, Any] = {"代碼": label_i}
            for cj, label_j in zip(self.code_ids, self.code_labels):
                row[label_j] = round(self.jaccard.get(ci, {}).get(cj, 0.0), 4)
            rows.append(row)
        return pd.DataFrame(rows)


class RepresentativeQuoteItem(BaseModel):
    """單筆代表性引文候選（附優先來源、引文標示與釘選狀態）。"""

    code_id: str
    code_name: str
    document_id: str
    document_title: str
    segment_id: str
    segment_index: int
    speaker: str | None = None
    full_text: str
    highlight_quote: str = ""
    priority_source: Literal["typical_example", "manual", "llm_accepted", "rule"]
    source_label_zh: str
    note: str = ""
    is_pinned: bool = False
    pinned_note: str = ""


class PinnedQuote(BaseModel):
    """使用者釘選的代表性引文紀錄（存於 data/analysis/<project>/pinned_quotes.json）。"""

    code_id: str
    segment_id: str
    document_id: str = ""
    quote: str = ""
    note: str = ""
    pinned_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PinnedQuotesStore(BaseModel):
    """單一專案的釘選代表性引文清單。"""

    schema_version: str = "1.0"
    project_name: str = "default"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    items: list[PinnedQuote] = Field(default_factory=list)

    def is_pinned(self, code_id: str, segment_id: str) -> bool:
        return any(it.code_id == code_id and it.segment_id == segment_id for it in self.items)

    def get_item(self, code_id: str, segment_id: str) -> PinnedQuote | None:
        for it in self.items:
            if it.code_id == code_id and it.segment_id == segment_id:
                return it
        return None


# ── 資料篩選與輔助函式 ───────────────────────────────────────────────────────


def infer_case_unit_label(documents: Sequence[Document]) -> str:
    """依文件資料類型決定『涵蓋文件數』的白話標籤（訪談＝受訪者／文件數；社群＝來源數）。"""
    if not documents:
        return "涵蓋文件數"
    types = {doc.data_type for doc in documents}
    if types == {DataType.INTERVIEW}:
        return "涵蓋受訪者（文件）數"
    if types == {DataType.SOCIAL}:
        return "涵蓋社群來源數"
    return "涵蓋文件／來源數"


def format_document_display_label(doc: Document) -> str:
    """為文件產生簡明易讀的中文列標籤。"""
    title = (doc.title or "").strip()
    if title and title != doc.document_id:
        return f"{title} ({doc.document_id})"
    return doc.document_id


def filter_documents_and_codes(
    codebook: Codebook,
    documents: Sequence[Document],
    *,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
) -> tuple[list[Document], list[Code]]:
    """依篩選條件回傳納入計算的文件與代碼清單（維持原順序）。"""
    doc_id_set = set(document_ids) if document_ids is not None else None
    code_id_set = set(code_ids) if code_ids is not None else None

    filtered_docs = [
        doc for doc in documents if doc_id_set is None or doc.document_id in doc_id_set
    ]
    filtered_codes = [
        code for code in codebook.codes if code_id_set is None or code.id in code_id_set
    ]
    return filtered_docs, filtered_codes


def collect_filtered_codings(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
) -> tuple[list[Document], list[Code], dict[str, list[FinalCodingEntry]]]:
    """套用文件、代碼與來源篩選，回傳 `(filtered_docs, filtered_codes, code_id -> entries)`。"""
    filtered_docs, filtered_codes = filter_documents_and_codes(
        codebook,
        documents,
        document_ids=document_ids,
        code_ids=code_ids,
    )
    allowed_doc_ids = {d.document_id for d in filtered_docs}
    allowed_sources = set(sources) if sources is not None else set(ALL_CODING_SOURCES)

    evals = (
        evaluations
        if evaluations is not None
        else evaluate_codebook_on_documents(codebook, list(filtered_docs), annotations)
    )

    entries_by_code: dict[str, list[FinalCodingEntry]] = {}
    for code in codebook.codes:
        ev = evals.get(code.id)
        if ev is None:
            entries_by_code[code.id] = []
            continue
        entries_by_code[code.id] = [
            fc
            for fc in ev.final_codings
            if fc.document_id in allowed_doc_ids and fc.source in allowed_sources
        ]

    return filtered_docs, filtered_codes, entries_by_code


# ── 1. 頻率統計（支援階層彙總與色盲友善 Altair 長條圖）────────────────────────


def compute_code_frequencies(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
    rollup_hierarchy: bool = False,
) -> list[CodeFrequencyRow]:
    """計算每個代碼的段落數、涵蓋文件數與佔總段落比例；支援依階層向上彙總至上層代碼。"""
    filtered_docs, filtered_codes, entries_by_code = collect_filtered_codings(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )
    total_segments = sum(len(doc.segments) for doc in filtered_docs)
    total_documents = len(filtered_docs)

    codes_by_id = {c.id: c for c in codebook.codes}
    filtered_id_set = {c.id for c in filtered_codes}
    ordered = ordered_codes_hierarchy(codebook.codes)

    rows: list[CodeFrequencyRow] = []
    for code, depth in ordered:
        if code.id not in filtered_id_set:
            continue

        direct_entries = entries_by_code.get(code.id, [])
        direct_seg_ids = {e.segment_id for e in direct_entries}

        if rollup_hierarchy:
            desc_ids = descendant_code_ids(code.id, codebook.codes)
            included_ids = {code.id} | desc_ids
            # 彙總時以唯一段落去重，避免同一段同時標上層與下層被重複計數
            seg_to_doc: dict[str, str] = {}
            seg_sources: dict[str, set[str]] = {}
            for cid in included_ids:
                for entry in entries_by_code.get(cid, []):
                    seg_to_doc[entry.segment_id] = entry.document_id
                    seg_sources.setdefault(entry.segment_id, set()).add(entry.source)
            seg_count = len(seg_to_doc)
            doc_count = len(set(seg_to_doc.values()))
            # 來源細分以該代碼或其子代碼中所有命中之去重段落優先歸類（manual > llm_accepted > rule）
            rule_cnt = sum(
                1 for srcs in seg_sources.values() if "rule" in srcs and "manual" not in srcs and "llm_accepted" not in srcs
            )
            manual_cnt = sum(1 for srcs in seg_sources.values() if "manual" in srcs)
            llm_cnt = sum(
                1 for srcs in seg_sources.values() if "llm_accepted" in srcs and "manual" not in srcs
            )
        else:
            seg_count = len(direct_seg_ids)
            doc_count = len({e.document_id for e in direct_entries})
            rule_cnt = sum(1 for e in direct_entries if e.source == "rule")
            manual_cnt = sum(1 for e in direct_entries if e.source == "manual")
            llm_cnt = sum(1 for e in direct_entries if e.source == "llm_accepted")

        proportion = round(seg_count / total_segments, 6) if total_segments > 0 else 0.0
        rows.append(
            CodeFrequencyRow(
                code_id=code.id,
                code_name=code.name,
                hierarchy_path=code_hierarchy_path(code, codes_by_id),
                parent_id=code.parent_id,
                depth=depth,
                segment_count=seg_count,
                direct_segment_count=len(direct_seg_ids),
                document_count=doc_count,
                total_segments=total_segments,
                total_documents=total_documents,
                proportion=proportion,
                rule_count=rule_cnt,
                manual_count=manual_cnt,
                llm_accepted_count=llm_cnt,
                rolled_up=rollup_hierarchy,
            )
        )
    return rows


def frequency_rows_to_dataframe(
    rows: Sequence[CodeFrequencyRow],
    *,
    doc_unit_label: str = "涵蓋文件數",
) -> pd.DataFrame:
    """將頻率統計列轉為中文欄位 DataFrame，供表格顯示與 CSV/Excel 匯出。"""
    records = []
    for r in rows:
        indent = "　" * r.depth + ("└ " if r.depth > 0 else "")
        records.append(
            {
                "代碼名稱": f"{indent}{r.code_name}",
                "代碼 ID": r.code_id,
                "階層路徑": r.hierarchy_path,
                "段落數": r.segment_count,
                doc_unit_label: r.document_count,
                "佔總段落比例 (%)": round(r.proportion * 100.0, 2),
                "規則命中 (rule)": r.rule_count,
                "人工標記 (manual)": r.manual_count,
                "AI 確認 (llm_accepted)": r.llm_accepted_count,
            }
        )
    return pd.DataFrame(records)


def build_frequency_chart(
    rows: Sequence[CodeFrequencyRow],
    *,
    doc_unit_label: str = "涵蓋文件數",
    rollup_hierarchy: bool = False,
) -> alt.Chart:
    """建立色盲友善的 Altair 水平長條圖（代碼段落數與涵蓋文件數）。"""
    chart_data = pd.DataFrame(
        [
            {
                "代碼": r.hierarchy_path if r.depth > 0 else r.code_name,
                "段落數": r.segment_count,
                "涵蓋文件數": r.document_count,
                "比例 (%)": round(r.proportion * 100.0, 1),
                "層級": "上層代碼" if r.depth == 0 else f"第 {r.depth + 1} 層子代碼",
            }
            for r in rows
        ]
    )

    if chart_data.empty:
        chart_data = pd.DataFrame(
            [{"代碼": "（無資料）", "段落數": 0, "涵蓋文件數": 0, "比例 (%)": 0.0, "層級": "上層代碼"}]
        )

    title_text = (
        "各代碼出現段落數（含子代碼向上彙總）"
        if rollup_hierarchy
        else "各代碼出現段落數分布"
    )
    subtitle_text = "僅作為資料分布之輔助描述；次數多寡不等於理論或詮釋上的重要性"

    bars = (
        alt.Chart(chart_data)
        .mark_bar(cornerRadiusEnd=4)
        .encode(
            y=alt.Y("代碼:N", sort="-x", title="代碼"),
            x=alt.X("段落數:Q", title="已編碼段落數", axis=alt.Axis(tickMinStep=1)),
            color=alt.Color(
                "層級:N",
                scale=alt.Scale(range=OKABE_ITO_PALETTE),
                legend=alt.Legend(title="代碼層級"),
            ),
            tooltip=[
                alt.Tooltip("代碼:N", title="代碼"),
                alt.Tooltip("段落數:Q", title="段落數"),
                alt.Tooltip("涵蓋文件數:Q", title=doc_unit_label),
                alt.Tooltip("比例 (%):Q", title="佔總段落比例 (%)"),
            ],
        )
    )

    text_labels = bars.mark_text(align="left", dx=4, fontSize=12).encode(
        text=alt.Text("段落數:Q"),
        color=alt.value("#222222"),
    )

    height = max(220, min(680, len(chart_data) * 34 + 60))
    return (
        (bars + text_labels)
        .properties(
            title=alt.Title(text=title_text, subtitle=subtitle_text, anchor="start"),
            height=height,
        )
        .configure_axis(labelFontSize=12, titleFontSize=13)
    )


# ── 2. 案例 × 代碼矩陣（Case-by-Code）────────────────────────────────────────


def compute_case_code_matrix(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
) -> CaseCodeMatrixResult:
    """計算案例（文件／受訪者）× 代碼矩陣（次數與有／無二元值）。"""
    filtered_docs, filtered_codes, entries_by_code = collect_filtered_codings(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )

    doc_ids = [d.document_id for d in filtered_docs]
    doc_labels = [format_document_display_label(d) for d in filtered_docs]
    c_ids = [c.id for c in filtered_codes]
    c_labels = [c.name for c in filtered_codes]

    counts: dict[str, dict[str, int]] = {
        did: {cid: 0 for cid in c_ids} for did in doc_ids
    }
    binary: dict[str, dict[str, int]] = {
        did: {cid: 0 for cid in c_ids} for did in doc_ids
    }

    for cid in c_ids:
        seen_by_doc: dict[str, set[str]] = {}
        for entry in entries_by_code.get(cid, []):
            seen_by_doc.setdefault(entry.document_id, set()).add(entry.segment_id)
        for did in doc_ids:
            cnt = len(seen_by_doc.get(did, set()))
            counts[did][cid] = cnt
            binary[did][cid] = 1 if cnt > 0 else 0

    return CaseCodeMatrixResult(
        document_ids=doc_ids,
        document_labels=doc_labels,
        code_ids=c_ids,
        code_labels=c_labels,
        counts=counts,
        binary=binary,
    )


def build_case_code_heatmap(
    matrix: CaseCodeMatrixResult,
    *,
    binary: bool = False,
) -> alt.Chart:
    """建立色盲友善（Viridis / 藍橘對比）的案例 × 代碼 Altair 熱圖。"""
    records: list[dict[str, Any]] = []
    source_map = matrix.binary if binary else matrix.counts
    for doc_id, doc_label in zip(matrix.document_ids, matrix.document_labels):
        for cid, clabel in zip(matrix.code_ids, matrix.code_labels):
            val = source_map.get(doc_id, {}).get(cid, 0)
            records.append(
                {
                    "文件／案例": doc_label,
                    "代碼": clabel,
                    "數值": val,
                    "顯示標籤": ("有" if val > 0 else "無") if binary else str(val),
                }
            )

    df = pd.DataFrame(records)
    if df.empty:
        df = pd.DataFrame([{"文件／案例": "（無資料）", "代碼": "（無資料）", "數值": 0, "顯示標籤": "0"}])

    title = "案例 × 代碼分布熱圖（有／無）" if binary else "案例 × 代碼分布熱圖（段落數）"
    subtitle = "每一格代表該份文件（受訪者／來源）在該代碼下的出現情形，方便跨案例比較"

    if binary:
        color_enc = alt.Color(
            "顯示標籤:N",
            scale=alt.Scale(domain=["無", "有"], range=["#F0F0F0", "#0072B2"]),
            legend=alt.Legend(title="是否出現"),
        )
    else:
        color_enc = alt.Color(
            "數值:Q",
            scale=alt.Scale(scheme="blues"),
            legend=alt.Legend(title="段落數"),
        )

    base = alt.Chart(df).encode(
        x=alt.X("代碼:N", sort=matrix.code_labels or None, title="代碼", axis=alt.Axis(labelAngle=-30)),
        y=alt.Y("文件／案例:N", sort=matrix.document_labels or None, title="文件／受訪者"),
    )
    rect = base.mark_rect(stroke="#FFFFFF", strokeWidth=1.5).encode(
        color=color_enc,
        tooltip=[
            alt.Tooltip("文件／案例:N", title="文件／案例"),
            alt.Tooltip("代碼:N", title="代碼"),
            alt.Tooltip("顯示標籤:N", title="是否出現" if binary else "段落數"),
        ],
    )
    text = base.mark_text(fontSize=12).encode(
        text="顯示標籤:N",
        color=alt.condition(
            alt.datum["數值"] > (0 if binary else max(1, int(df["數值"].max() * 0.55))),
            alt.value("white"),
            alt.value("#222222"),
        ),
    )
    height = max(200, min(600, len(matrix.document_ids) * 42 + 80))
    return (
        (rect + text)
        .properties(
            title=alt.Title(text=title, subtitle=subtitle, anchor="start"),
            height=height,
        )
        .configure_axis(labelFontSize=12, titleFontSize=13)
    )


# ── 3. 共現矩陣（Co-occurrence + Jaccard）────────────────────────────────────


def compute_cooccurrence_matrix(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
    level: Literal["segment", "document"] = "segment",
) -> CooccurrenceMatrixResult:
    """計算兩代碼在同一段落或同一文件共現的次數與 Jaccard 指標，並保留共現段落明細。"""
    filtered_docs, filtered_codes, entries_by_code = collect_filtered_codings(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )

    c_ids = [c.id for c in filtered_codes]
    c_labels = [c.name for c in filtered_codes]

    doc_by_id = {d.document_id: d for d in filtered_docs}
    seg_by_id: dict[str, Segment] = {}
    seg_order: dict[str, tuple[int, int]] = {}
    for d_idx, doc in enumerate(filtered_docs):
        for seg in doc.segments:
            seg_by_id[seg.segment_id] = seg
            seg_order[seg.segment_id] = (d_idx, seg.index)

    # 每個代碼命中的單位集合（segment_id 或 document_id），以及每個代碼命中的 segment_id 集合
    units_by_code: dict[str, set[str]] = {}
    segs_by_code: dict[str, set[str]] = {}
    segs_by_code_doc: dict[tuple[str, str], set[str]] = {}

    for cid in c_ids:
        entries = entries_by_code.get(cid, [])
        seg_set = {e.segment_id for e in entries}
        doc_set = {e.document_id for e in entries}
        segs_by_code[cid] = seg_set
        units_by_code[cid] = seg_set if level == "segment" else doc_set
        for e in entries:
            segs_by_code_doc.setdefault((cid, e.document_id), set()).add(e.segment_id)

    counts: dict[str, dict[str, int]] = {ci: {} for ci in c_ids}
    jaccard: dict[str, dict[str, float]] = {ci: {} for ci in c_ids}
    pair_units: dict[str, list[str]] = {}
    pair_segments: dict[str, list[CooccurrenceSegmentItem]] = {}

    for i, ci in enumerate(c_ids):
        ui = units_by_code[ci]
        for j, cj in enumerate(c_ids):
            uj = units_by_code[cj]
            inter = ui & uj
            union = ui | uj
            cnt = len(inter)
            jacc = round(cnt / len(union), 6) if union else 0.0
            counts[ci][cj] = cnt
            jaccard[ci][cj] = jacc

            if j < i:
                continue

            pkey = CooccurrenceMatrixResult.pair_key(ci, cj)
            sorted_units = sorted(inter)
            pair_units[pkey] = sorted_units

            items: list[CooccurrenceSegmentItem] = []
            if level == "segment":
                for sid in sorted(inter, key=lambda s: seg_order.get(s, (999999, 999999))):
                    seg = seg_by_id.get(sid)
                    if seg is None:
                        continue
                    doc = doc_by_id.get(seg.document_id)
                    matched_codes = [ci] if ci == cj else [ci, cj]
                    items.append(
                        CooccurrenceSegmentItem(
                            document_id=seg.document_id,
                            document_title=doc.title if doc else seg.document_id,
                            segment_id=seg.segment_id,
                            segment_index=seg.index,
                            speaker=seg.speaker,
                            text=seg.text,
                            matched_code_ids=matched_codes,
                        )
                    )
            else:
                # 文件層級共現：列出共現文件中屬於這兩個代碼的所有段落（依原文順序）
                collected_sids: set[str] = set()
                for did in sorted_units:
                    collected_sids |= segs_by_code_doc.get((ci, did), set())
                    collected_sids |= segs_by_code_doc.get((cj, did), set())
                for sid in sorted(collected_sids, key=lambda s: seg_order.get(s, (999999, 999999))):
                    seg = seg_by_id.get(sid)
                    if seg is None:
                        continue
                    doc = doc_by_id.get(seg.document_id)
                    matched = [
                        c_id
                        for c_id in ([ci] if ci == cj else [ci, cj])
                        if sid in segs_by_code.get(c_id, set())
                    ]
                    items.append(
                        CooccurrenceSegmentItem(
                            document_id=seg.document_id,
                            document_title=doc.title if doc else seg.document_id,
                            segment_id=seg.segment_id,
                            segment_index=seg.index,
                            speaker=seg.speaker,
                            text=seg.text,
                            matched_code_ids=matched,
                        )
                    )
            pair_segments[pkey] = items

    return CooccurrenceMatrixResult(
        level=level,
        code_ids=c_ids,
        code_labels=c_labels,
        counts=counts,
        jaccard=jaccard,
        pair_units=pair_units,
        pair_segments=pair_segments,
    )


def build_cooccurrence_heatmap(
    cooc: CooccurrenceMatrixResult,
    *,
    metric: Literal["count", "jaccard"] = "count",
) -> alt.Chart:
    """建立色盲友善的代碼共現熱圖（可切換顯示共現次數或 Jaccard 重疊指標）。"""
    records: list[dict[str, Any]] = []
    for ci, label_i in zip(cooc.code_ids, cooc.code_labels):
        for cj, label_j in zip(cooc.code_ids, cooc.code_labels):
            cnt = cooc.counts.get(ci, {}).get(cj, 0)
            jac = cooc.jaccard.get(ci, {}).get(cj, 0.0)
            val = jac if metric == "jaccard" else cnt
            records.append(
                {
                    "代碼 A": label_i,
                    "代碼 B": label_j,
                    "共現次數": cnt,
                    "Jaccard": round(jac, 3),
                    "數值": val,
                    "顯示文字": f"{jac:.2f}" if metric == "jaccard" else str(cnt),
                }
            )

    df = pd.DataFrame(records)
    if df.empty:
        df = pd.DataFrame(
            [{"代碼 A": "（無資料）", "代碼 B": "（無資料）", "共現次數": 0, "Jaccard": 0.0, "數值": 0, "顯示文字": "0"}]
        )

    level_zh = "同一段落" if cooc.level == "segment" else "同一文件"
    if metric == "jaccard":
        title = f"代碼共現熱圖（{level_zh}・Jaccard 指標）"
        subtitle = "Jaccard 介於 0 到 1：兩代碼共同出現的比例越高越接近 1（計算方式：共同出現數 ÷ 至少出現其一的總數）"
        legend_title = "Jaccard 指標"
        threshold = 0.55
    else:
        title = f"代碼共現熱圖（{level_zh}・共同出現次數）"
        subtitle = f"數字代表兩個代碼在{level_zh}同時出現的次數；點選下方對應格可閱讀原文段落"
        legend_title = "共現次數"
        threshold = max(1, float(df["數值"].max()) * 0.55) if not df.empty else 1.0

    base = alt.Chart(df).encode(
        x=alt.X("代碼 B:N", sort=cooc.code_labels or None, title="代碼", axis=alt.Axis(labelAngle=-30)),
        y=alt.Y("代碼 A:N", sort=cooc.code_labels or None, title="代碼"),
    )
    rect = base.mark_rect(stroke="#FFFFFF", strokeWidth=1.5).encode(
        color=alt.Color(
            "數值:Q",
            scale=alt.Scale(scheme="viridis", reverse=False) if metric == "jaccard" else alt.Scale(scheme="blues"),
            legend=alt.Legend(title=legend_title),
        ),
        tooltip=[
            alt.Tooltip("代碼 A:N", title="代碼 A"),
            alt.Tooltip("代碼 B:N", title="代碼 B"),
            alt.Tooltip("共現次數:Q", title=f"共現次數（{level_zh}）"),
            alt.Tooltip("Jaccard:Q", title="Jaccard 指標"),
        ],
    )
    text = base.mark_text(fontSize=12).encode(
        text="顯示文字:N",
        color=alt.condition(
            alt.datum["數值"] > threshold,
            alt.value("white") if metric == "count" else alt.value("#111111"),
            alt.value("#222222") if metric == "count" else alt.value("white"),
        ),
    )
    height = max(240, min(640, len(cooc.code_ids) * 44 + 80))
    return (
        (rect + text)
        .properties(
            title=alt.Title(text=title, subtitle=subtitle, anchor="start"),
            height=height,
        )
        .configure_axis(labelFontSize=12, titleFontSize=13)
    )


# ── 4. 代表性引文與釘選持久化 ─────────────────────────────────────────────────


def pinned_quotes_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    """回傳 `data/analysis/<project>/pinned_quotes.json` 路徑。"""
    return paths.analysis_dir / safe_project_slug(project_name) / "pinned_quotes.json"


def load_pinned_quotes(
    paths: ProjectPaths,
    project_name: str = "default",
) -> PinnedQuotesStore:
    """讀取專案的釘選代表性引文清單；檔案不存在時回傳空集合。"""
    path = pinned_quotes_file_path(paths, project_name)
    if not path.exists():
        return PinnedQuotesStore(project_name=project_name)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return PinnedQuotesStore.model_validate(raw)
    except Exception:
        return PinnedQuotesStore(project_name=project_name)


def save_pinned_quotes(
    store: PinnedQuotesStore,
    paths: ProjectPaths,
) -> Path:
    """保存釘選代表性引文至 `data/analysis/<project>/pinned_quotes.json`。"""
    out_path = pinned_quotes_file_path(paths, store.project_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = store.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    out_path.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def toggle_pinned_quote(
    store: PinnedQuotesStore,
    *,
    code_id: str,
    code_name: str,
    segment_id: str,
    document_id: str,
    quote: str = "",
    note: str = "",
    paths: ProjectPaths,
    logger: DecisionLogger | None = None,
    reason: str = "",
) -> tuple[PinnedQuotesStore, bool]:
    """釘選或取消釘選代表性引文，儲存 JSON 並寫入決策紀錄（不含段落全文）。回傳 (new_store, is_now_pinned)。"""
    currently_pinned = store.is_pinned(code_id, segment_id)
    if currently_pinned:
        remaining = [
            it for it in store.items if not (it.code_id == code_id and it.segment_id == segment_id)
        ]
        new_store = store.model_copy(update={"items": remaining})
        now_pinned = False
    else:
        new_item = PinnedQuote(
            code_id=code_id,
            segment_id=segment_id,
            document_id=document_id,
            quote=quote.strip(),
            note=note.strip(),
            pinned_at=datetime.now(timezone.utc),
        )
        new_store = store.model_copy(update={"items": [*store.items, new_item]})
        now_pinned = True

    save_pinned_quotes(new_store, paths)
    if logger is not None:
        logger.log_quote_pinned(
            project_name=store.project_name,
            code_id=code_id,
            code_name=code_name,
            segment_id=segment_id,
            document_id=document_id,
            pinned=now_pinned,
            note=note,
            reason=reason,
        )
    return new_store, now_pinned


def remove_pinned_quotes_for_code(
    paths: ProjectPaths,
    project_name: str,
    code_id: str,
) -> PinnedQuotesStore:
    """刪除代碼時一併清除 `pinned_quotes.json` 中對應的孤兒釘選引文。"""
    path = pinned_quotes_file_path(paths, project_name)
    store = load_pinned_quotes(paths, project_name)
    if not path.exists():
        return store
    remaining = [it for it in store.items if it.code_id != code_id]
    if len(remaining) == len(store.items):
        return store
    updated = store.model_copy(update={"items": remaining})
    save_pinned_quotes(updated, paths)
    return updated


def remap_pinned_quotes_for_merge(
    paths: ProjectPaths,
    project_name: str,
    *,
    keep_code_id: str,
    merge_code_id: str,
) -> PinnedQuotesStore:
    """合併代碼時將被合併代碼的釘選引文轉移至保留代碼（已存在同段落則去重）。"""
    path = pinned_quotes_file_path(paths, project_name)
    store = load_pinned_quotes(paths, project_name)
    if not path.exists():
        return store
    keep_seg_ids = {it.segment_id for it in store.items if it.code_id == keep_code_id}
    new_items: list[PinnedQuote] = []
    changed = False
    for it in store.items:
        if it.code_id == merge_code_id:
            changed = True
            if it.segment_id not in keep_seg_ids:
                new_items.append(it.model_copy(update={"code_id": keep_code_id}))
                keep_seg_ids.add(it.segment_id)
        else:
            new_items.append(it)
    if not changed:
        return store
    updated = store.model_copy(update={"items": new_items})
    save_pinned_quotes(updated, paths)
    return updated


def collect_representative_quotes(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    pinned_store: PinnedQuotesStore | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
) -> dict[str, list[RepresentativeQuoteItem]]:
    """依優先順序為每個代碼整理代表性引文：代碼卡典型例子 → 人工標記 → llm_accepted → rule。

    已釘選的引文會保留釘選標記並優先排在最前方（其次依上述來源優先序）。
    """
    filtered_docs, filtered_codes, entries_by_code = collect_filtered_codings(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )
    allowed_doc_ids = {d.document_id for d in filtered_docs}
    doc_by_id = {d.document_id: d for d in filtered_docs}
    seg_by_id: dict[str, Segment] = {}
    for doc in filtered_docs:
        for seg in doc.segments:
            seg_by_id[seg.segment_id] = seg

    quotes_by_code: dict[str, list[RepresentativeQuoteItem]] = {}

    for code in filtered_codes:
        by_seg: dict[str, RepresentativeQuoteItem] = {}

        # 優先層級 1：代碼卡典型例子（只要其對應段落在目前篩選文件內）
        for ex in code.typical_examples:
            seg = seg_by_id.get(ex.segment_id)
            if seg is None or seg.document_id not in allowed_doc_ids:
                continue
            doc = doc_by_id.get(seg.document_id)
            pin_item = pinned_store.get_item(code.id, seg.segment_id) if pinned_store else None
            by_seg[seg.segment_id] = RepresentativeQuoteItem(
                code_id=code.id,
                code_name=code.name,
                document_id=seg.document_id,
                document_title=doc.title if doc else seg.document_id,
                segment_id=seg.segment_id,
                segment_index=seg.index,
                speaker=seg.speaker,
                full_text=seg.text,
                highlight_quote=ex.quote,
                priority_source="typical_example",
                source_label_zh=QUOTE_PRIORITY_LABELS_ZH["typical_example"],
                note=ex.note,
                is_pinned=pin_item is not None,
                pinned_note=pin_item.note if pin_item else "",
            )

        # 優先層級 2–4：final_codings（manual → llm_accepted → rule）
        for entry in entries_by_code.get(code.id, []):
            existing = by_seg.get(entry.segment_id)
            cand_rank = QUOTE_PRIORITY_RANK[entry.source]
            if existing is not None and QUOTE_PRIORITY_RANK[existing.priority_source] <= cand_rank:
                continue
            pin_item = pinned_store.get_item(code.id, entry.segment_id) if pinned_store else None
            highlight_q = ""
            if entry.spans:
                first = entry.spans[0]
                highlight_q = entry.text[first.start : first.end]
            by_seg[entry.segment_id] = RepresentativeQuoteItem(
                code_id=code.id,
                code_name=code.name,
                document_id=entry.document_id,
                document_title=entry.document_title,
                segment_id=entry.segment_id,
                segment_index=entry.segment_index,
                speaker=entry.speaker,
                full_text=entry.text,
                highlight_quote=highlight_q,
                priority_source=entry.source,
                source_label_zh=QUOTE_PRIORITY_LABELS_ZH[entry.source],
                note=entry.note,
                is_pinned=pin_item is not None,
                pinned_note=pin_item.note if pin_item else "",
            )

        items = list(by_seg.values())
        items.sort(
            key=lambda it: (
                0 if it.is_pinned else 1,
                QUOTE_PRIORITY_RANK[it.priority_source],
                it.document_id,
                it.segment_index,
            )
        )
        quotes_by_code[code.id] = items

    return quotes_by_code


# ── 6. 通用 CSV / Excel 匯出工具 ──────────────────────────────────────────────


def export_dataframe_csv(df: pd.DataFrame) -> bytes:
    """以 UTF-8 BOM（utf-8-sig）匯出 CSV，讓 macOS / Windows 的 Excel 開啟中文不亂碼。"""
    return df.to_csv(index=False).encode("utf-8-sig")


def _write_styled_sheet(
    ws: Any,
    df: pd.DataFrame,
    *,
    note_row: str | None = None,
) -> None:
    headers = list(df.columns)
    ws.append(headers)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="0072B2", end_color="0072B2", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws.freeze_panes = "A2"

    body_align = Alignment(vertical="top", wrap_text=True)
    for row_vals in df.itertuples(index=False, name=None):
        ws.append(list(row_vals))
        row_idx = ws.max_row
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=row_idx, column=col_idx).alignment = body_align

    if note_row:
        ws.append([])
        ws.append([note_row])

    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        longest = 10
        for row in ws.iter_rows(min_col=col_idx, max_col=col_idx, max_row=max(1, len(df) + 1), values_only=True):
            val = row[0]
            if val is None:
                continue
            for line in str(val).splitlines():
                w = sum(1.8 if ord(ch) > 127 else 1.0 for ch in line)
                if w > longest:
                    longest = int(w)
        ws.column_dimensions[col_letter].width = min(max(longest + 3, 12), 52)


def export_tables_excel(
    sheets: Sequence[tuple[str, pd.DataFrame]],
    *,
    footer_note: str | None = QUALITATIVE_FREQUENCY_REMINDER,
) -> bytes:
    """將一或多個 DataFrame 匯出為格式化的 Excel（.xlsx）位元組。"""
    wb = Workbook()
    first = True
    for raw_title, df in sheets:
        safe_title = (raw_title or "工作表")[:31]
        if first:
            ws = wb.active
            ws.title = safe_title
            first = False
        else:
            ws = wb.create_sheet(title=safe_title)
        _write_styled_sheet(ws, df, note_row=footer_note)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
