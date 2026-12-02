"""⑤ 依案例屬性比較編碼分布模組（M7：純本機描述性比較，不做統計檢定）。

功能重點：
- 選擇一個類別屬性（或將數值屬性切成區間），計算「代碼 × 屬性類別」的案例數與比例表。
- 以「案例」為單位計算（多份文件歸屬同一案例時只算 1 個案例，且任一文件命中即計入該案例）。
- 對每個屬性類別明確顯示 n（案例數）；當 n < 3 時標示「人數太少，請謹慎解讀」。
- 質性研究不做任何統計顯著性檢定（無卡方／p 值），頁面與匯出均說明比例只是描述。
- 點選任一格（代碼 × 屬性類別）可檢視對應的所有去識別化段落。
- 支援色盲友善 Altair 熱圖與多工作表 Excel 匯出。
"""

from __future__ import annotations

import math
from typing import Any, Literal, Sequence

import altair as alt
import pandas as pd
from pydantic import BaseModel, Field

from qualcoder.analysis.metrics import (
    ALL_CODING_SOURCES,
    collect_filtered_codings,
    export_tables_excel,
)
from qualcoder.cases.models import (
    AttributeType,
    CaseAttributesStore,
    CaseRecord,
    is_empty_attr_value,
    parse_numeric_value,
    sync_cases_with_documents,
)
from qualcoder.codebook.coding import CodeEvaluationResult
from qualcoder.codebook.models import Codebook, ManualAnnotationStore
from qualcoder.models import Document

SMALL_N_THRESHOLD = 3
SMALL_N_WARNING_ZH = "人數太少，請謹慎解讀"
MISSING_CATEGORY_LABEL = "（未填寫）"

ATTRIBUTE_COMPARISON_DISCLAIMER = (
    "【質性比較說明】本表與熱圖僅提供各屬性類別中的案例數與描述性比例，協助觀察不同群體的編碼分布差異；"
    "質性研究不做任何統計檢定（如卡方檢定或 p 值），比例僅為描述，詮釋時請點選格子回到段落原文脈絡。"
)


class AttributeGroupSummary(BaseModel):
    """單一屬性類別（或數值區間）的案例數與小樣本警示。"""

    category: str
    case_ids: list[str] = Field(default_factory=list)
    case_count_n: int
    is_small_n: bool = False
    warning_text: str = ""

    @property
    def display_label(self) -> str:
        suffix = f" (n={self.case_count_n} ⚠)" if self.is_small_n else f" (n={self.case_count_n})"
        return f"{self.category}{suffix}"


class AttributeComparisonSegmentItem(BaseModel):
    """比較表某一格（代碼 × 屬性類別）對應的段落原文（供點選檢視）。"""

    case_id: str
    case_name: str
    document_id: str
    document_title: str
    segment_id: str
    segment_index: int
    speaker: str | None = None
    text: str
    source: Literal["rule", "manual", "llm_accepted"]


class AttributeComparisonCell(BaseModel):
    """比較表的單一儲存格統計（代碼 × 屬性類別）。"""

    code_id: str
    code_name: str
    category: str
    case_count: int
    group_n: int
    proportion: float  # 0.0 ~ 1.0
    segment_count: int
    is_small_n: bool = False

    @property
    def proportion_pct(self) -> float:
        return round(self.proportion * 100.0, 1)


class AttributeComparisonResult(BaseModel):
    """代碼 × 屬性類別 完整比較結果。"""

    attribute_id: str
    attribute_name: str
    attr_type: AttributeType
    bin_description: str = ""
    groups: list[AttributeGroupSummary] = Field(default_factory=list)
    code_ids: list[str] = Field(default_factory=list)
    code_labels: list[str] = Field(default_factory=list)
    cells: dict[str, dict[str, AttributeComparisonCell]] = Field(default_factory=dict)  # code_id -> category -> cell
    cell_segments: dict[str, list[AttributeComparisonSegmentItem]] = Field(default_factory=dict)  # "code_id::category" -> segs

    @staticmethod
    def cell_key(code_id: str, category: str) -> str:
        return f"{code_id}::{category}"

    @property
    def small_n_groups(self) -> list[AttributeGroupSummary]:
        return [g for g in self.groups if g.is_small_n]

    def get_cell(self, code_id: str, category: str) -> AttributeComparisonCell | None:
        return self.cells.get(code_id, {}).get(category)

    def get_segments(self, code_id: str, category: str) -> list[AttributeComparisonSegmentItem]:
        return self.cell_segments.get(self.cell_key(code_id, category), [])

    def to_combined_dataframe(self) -> pd.DataFrame:
        """合併顯示表：每格呈現 `案例數/n (比例%)`，清楚一目了然。"""
        rows: list[dict[str, Any]] = []
        for cid, clabel in zip(self.code_ids, self.code_labels):
            row: dict[str, Any] = {"代碼": clabel}
            for g in self.groups:
                cell = self.get_cell(cid, g.category)
                if cell is None:
                    row[g.display_label] = f"0/{g.case_count_n} (0.0%)"
                else:
                    row[g.display_label] = f"{cell.case_count}/{cell.group_n} ({cell.proportion_pct:.1f}%)"
            rows.append(row)
        return pd.DataFrame(rows)

    def to_count_dataframe(self) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        for cid, clabel in zip(self.code_ids, self.code_labels):
            row: dict[str, Any] = {"代碼": clabel}
            for g in self.groups:
                cell = self.get_cell(cid, g.category)
                row[g.display_label] = cell.case_count if cell else 0
            rows.append(row)
        return pd.DataFrame(rows)

    def to_proportion_dataframe(self) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        for cid, clabel in zip(self.code_ids, self.code_labels):
            row: dict[str, Any] = {"代碼": clabel}
            for g in self.groups:
                cell = self.get_cell(cid, g.category)
                row[g.display_label] = cell.proportion_pct if cell else 0.0
            rows.append(row)
        return pd.DataFrame(rows)

    def groups_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "屬性類別／區間": g.category,
                    "案例數 (n)": g.case_count_n,
                    "樣本數提醒": g.warning_text or "—",
                    "包含案例 ID": "、".join(g.case_ids),
                }
                for g in self.groups
            ]
        )


def _fmt_num(v: float) -> str:
    if float(v).is_integer():
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def parse_cutpoints_text(raw_text: str) -> list[float]:
    """解析使用者輸入的切點字串（如 `3, 5, 10`）為遞增唯一浮點數清單。"""
    if not raw_text or not raw_text.strip():
        return []
    tokens = [t.strip() for t in raw_text.replace("，", ",").replace("、", ",").split(",") if t.strip()]
    vals: list[float] = []
    for tok in tokens:
        v = float(tok)
        if math.isnan(v) or math.isinf(v):
            raise ValueError(f"切點「{tok}」不是有效數值")
        vals.append(v)
    return sorted(set(vals))


def bin_numeric_values(
    values_by_case: dict[str, float | int | None],
    *,
    cutpoints: Sequence[float] | None = None,
    num_bins: int = 3,
) -> tuple[dict[str, str], list[str], str]:
    """將數值屬性切分為清楚易讀的區間標籤。

    - 若指定 `cutpoints`（例 `[3, 5]`），區間為 `< 3`、`3～<5`、`≥ 5`。
    - 若未指定 `cutpoints`，依資料最小／最大值平均切成 `num_bins` 段（最後一段含最大值）。
    - 空值統一歸類為 `（未填寫）`。
    回傳 `(case_id -> bin_label, ordered_bin_labels, bin_description)`。
    """
    valid_nums: list[float] = []
    parsed_by_case: dict[str, float | None] = {}
    for cid, raw in values_by_case.items():
        if is_empty_attr_value(raw):
            parsed_by_case[cid] = None
        else:
            num = float(parse_numeric_value(raw))
            parsed_by_case[cid] = num
            valid_nums.append(num)

    if not valid_nums:
        return (
            {cid: MISSING_CATEGORY_LABEL for cid in values_by_case},
            [MISSING_CATEGORY_LABEL],
            "所有案例皆未填寫此數值屬性",
        )

    clean_cuts = sorted({float(c) for c in (cutpoints or ()) if not (math.isnan(c) or math.isinf(c))})
    assigned: dict[str, str] = {}
    ordered_labels: list[str] = []

    if clean_cuts:
        # 自訂切點：(-inf, c0), [c0, c1), ..., [c_{k-1}, +inf)
        ordered_labels.append(f"< {_fmt_num(clean_cuts[0])}")
        for lo, hi in zip(clean_cuts[:-1], clean_cuts[1:]):
            ordered_labels.append(f"{_fmt_num(lo)}～<{_fmt_num(hi)}")
        ordered_labels.append(f"≥ {_fmt_num(clean_cuts[-1])}")

        for cid, num in parsed_by_case.items():
            if num is None:
                assigned[cid] = MISSING_CATEGORY_LABEL
            elif num < clean_cuts[0]:
                assigned[cid] = ordered_labels[0]
            elif num >= clean_cuts[-1]:
                assigned[cid] = ordered_labels[-1]
            else:
                for idx, (lo, hi) in enumerate(zip(clean_cuts[:-1], clean_cuts[1:]), start=1):
                    if lo <= num < hi:
                        assigned[cid] = ordered_labels[idx]
                        break
        desc = f"依自訂切點分組（切點：{', '.join(_fmt_num(c) for c in clean_cuts)}）"
    else:
        lo_val = min(valid_nums)
        hi_val = max(valid_nums)
        safe_bins = max(1, min(int(num_bins), 10))
        if lo_val == hi_val or safe_bins == 1:
            lbl = _fmt_num(lo_val) if lo_val == hi_val else f"{_fmt_num(lo_val)}～{_fmt_num(hi_val)}"
            ordered_labels.append(lbl)
            for cid, num in parsed_by_case.items():
                assigned[cid] = MISSING_CATEGORY_LABEL if num is None else lbl
            desc = f"單一數值區間（{lbl}）"
        else:
            step = (hi_val - lo_val) / safe_bins
            edges = [lo_val + i * step for i in range(safe_bins + 1)]
            edges[-1] = hi_val
            for idx in range(safe_bins):
                left = _fmt_num(edges[idx])
                right = _fmt_num(edges[idx + 1])
                if idx < safe_bins - 1:
                    ordered_labels.append(f"{left}～<{right}")
                else:
                    ordered_labels.append(f"{left}～{right}")

            for cid, num in parsed_by_case.items():
                if num is None:
                    assigned[cid] = MISSING_CATEGORY_LABEL
                    continue
                placed = False
                for idx in range(safe_bins):
                    if idx < safe_bins - 1:
                        if edges[idx] <= num < edges[idx + 1]:
                            assigned[cid] = ordered_labels[idx]
                            placed = True
                            break
                    else:
                        if edges[idx] <= num <= edges[idx + 1]:
                            assigned[cid] = ordered_labels[idx]
                            placed = True
                            break
                if not placed:
                    assigned[cid] = ordered_labels[-1]
            desc = f"依資料範圍（{_fmt_num(lo_val)}～{_fmt_num(hi_val)}）自動等寬切為 {safe_bins} 個區間"

    if any(v == MISSING_CATEGORY_LABEL for v in assigned.values()) and MISSING_CATEGORY_LABEL not in ordered_labels:
        ordered_labels.append(MISSING_CATEGORY_LABEL)

    return assigned, ordered_labels, desc


def compute_attribute_comparison(
    codebook: Codebook,
    documents: Sequence[Document],
    case_store: CaseAttributesStore,
    attribute_name_or_id: str,
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
    cutpoints: Sequence[float] | None = None,
    num_bins: int = 3,
    include_missing: bool = True,
) -> AttributeComparisonResult:
    """計算「代碼 × 屬性類別（或數值區間）」的案例數、比例與對應段落明細。"""
    attr = case_store.get_attribute(attribute_name_or_id)
    if attr.attr_type == "text":
        raise ValueError(f"屬性「{attr.name}」為文字類型，無法直接分組比較；請選擇類別或數值屬性。")

    filtered_docs, filtered_codes, entries_by_code = collect_filtered_codings(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources or list(ALL_CODING_SOURCES),
    )
    allowed_doc_ids = {d.document_id for d in filtered_docs}
    synced = sync_cases_with_documents(case_store, filtered_docs)

    # 僅納入至少含有一份在篩選範圍內文件的案例
    active_cases: list[CaseRecord] = [
        c for c in synced.cases if any(did in allowed_doc_ids for did in c.document_ids)
    ]
    doc_to_case: dict[str, CaseRecord] = {}
    for c in active_cases:
        for did in c.document_ids:
            if did in allowed_doc_ids:
                doc_to_case[did] = c

    # 將每個案例指派至對應類別／區間
    case_category: dict[str, str] = {}
    ordered_categories: list[str] = []
    bin_desc = ""

    if attr.attr_type == "categorical":
        ordered_categories = list(attr.options)
        for c in active_cases:
            raw_v = c.attributes.get(attr.name)
            if raw_v is None and attr.id in c.attributes:
                raw_v = c.attributes.get(attr.id)
            if is_empty_attr_value(raw_v):
                case_category[c.case_id] = MISSING_CATEGORY_LABEL
            else:
                val_str = str(raw_v).strip()
                case_category[c.case_id] = val_str
                if val_str not in ordered_categories:
                    ordered_categories.append(val_str)
        if any(v == MISSING_CATEGORY_LABEL for v in case_category.values()):
            ordered_categories.append(MISSING_CATEGORY_LABEL)
        bin_desc = f"類別屬性（共 {len(attr.options)} 個預設選項）"
    else:
        raw_num_map: dict[str, Any] = {}
        for c in active_cases:
            raw_v = c.attributes.get(attr.name)
            if raw_v is None and attr.id in c.attributes:
                raw_v = c.attributes.get(attr.id)
            raw_num_map[c.case_id] = raw_v
        case_category, ordered_categories, bin_desc = bin_numeric_values(
            raw_num_map,
            cutpoints=cutpoints,
            num_bins=num_bins,
        )

    # 彙整每個類別的案例清單（只保留有案例的類別；並依 include_missing 決定是否納入未填寫）
    cases_by_cat: dict[str, list[str]] = {}
    for c in active_cases:
        cat = case_category[c.case_id]
        if cat == MISSING_CATEGORY_LABEL and not include_missing:
            continue
        cases_by_cat.setdefault(cat, []).append(c.case_id)

    groups: list[AttributeGroupSummary] = []
    for cat in ordered_categories:
        cids = cases_by_cat.get(cat, [])
        if not cids:
            continue
        n = len(cids)
        small = n < SMALL_N_THRESHOLD
        groups.append(
            AttributeGroupSummary(
                category=cat,
                case_ids=cids,
                case_count_n=n,
                is_small_n=small,
                warning_text=SMALL_N_WARNING_ZH if small else "",
            )
        )

    active_group_map = {g.category: g for g in groups}
    code_ids_out = [c.id for c in filtered_codes]
    code_labels_out = [c.name for c in filtered_codes]

    cells: dict[str, dict[str, AttributeComparisonCell]] = {}
    cell_segments: dict[str, list[AttributeComparisonSegmentItem]] = {}

    for code in filtered_codes:
        cells[code.id] = {}
        entries = entries_by_code.get(code.id, [])

        # 按類別收集有命中的不重複案例與段落明細
        hit_cases_by_cat: dict[str, set[str]] = {g.category: set() for g in groups}
        segs_by_cat: dict[str, list[AttributeComparisonSegmentItem]] = {g.category: [] for g in groups}
        seen_seg_keys: dict[str, set[str]] = {g.category: set() for g in groups}

        for entry in entries:
            case_rec = doc_to_case.get(entry.document_id)
            if case_rec is None:
                continue
            cat = case_category.get(case_rec.case_id)
            if cat not in active_group_map:
                continue
            hit_cases_by_cat[cat].add(case_rec.case_id)
            if entry.segment_id not in seen_seg_keys[cat]:
                seen_seg_keys[cat].add(entry.segment_id)
                segs_by_cat[cat].append(
                    AttributeComparisonSegmentItem(
                        case_id=case_rec.case_id,
                        case_name=case_rec.name,
                        document_id=entry.document_id,
                        document_title=entry.document_title,
                        segment_id=entry.segment_id,
                        segment_index=entry.segment_index,
                        speaker=entry.speaker,
                        text=entry.text,
                        source=entry.source,
                    )
                )

        for g in groups:
            case_cnt = len(hit_cases_by_cat[g.category])
            prop = round(case_cnt / g.case_count_n, 6) if g.case_count_n > 0 else 0.0
            seg_list = segs_by_cat[g.category]
            cells[code.id][g.category] = AttributeComparisonCell(
                code_id=code.id,
                code_name=code.name,
                category=g.category,
                case_count=case_cnt,
                group_n=g.case_count_n,
                proportion=prop,
                segment_count=len(seg_list),
                is_small_n=g.is_small_n,
            )
            cell_segments[AttributeComparisonResult.cell_key(code.id, g.category)] = seg_list

    return AttributeComparisonResult(
        attribute_id=attr.id,
        attribute_name=attr.name,
        attr_type=attr.attr_type,
        bin_description=bin_desc,
        groups=groups,
        code_ids=code_ids_out,
        code_labels=code_labels_out,
        cells=cells,
        cell_segments=cell_segments,
    )


def build_attribute_comparison_heatmap(
    result: AttributeComparisonResult,
    *,
    metric: Literal["proportion", "count"] = "proportion",
) -> alt.Chart:
    """建立色盲友善 Altair 熱圖（代碼 × 屬性類別，X 軸標示 n 與小樣本警示）。"""
    records: list[dict[str, Any]] = []
    for cid, clabel in zip(result.code_ids, result.code_labels):
        for g in result.groups:
            cell = result.get_cell(cid, g.category)
            cnt = cell.case_count if cell else 0
            pct = cell.proportion_pct if cell else 0.0
            seg_cnt = cell.segment_count if cell else 0
            records.append(
                {
                    "代碼": clabel,
                    "屬性類別": g.display_label,
                    "案例數": cnt,
                    "總案例數 (n)": g.case_count_n,
                    "比例 (%)": pct,
                    "段落數": seg_cnt,
                    "摘要": f"{cnt}/{g.case_count_n} ({pct:.0f}%)",
                    "顯示數值": pct if metric == "proportion" else cnt,
                }
            )

    df = pd.DataFrame(records)
    if df.empty:
        df = pd.DataFrame(
            [
                {
                    "代碼": "（無資料）",
                    "屬性類別": "（無類別）",
                    "案例數": 0,
                    "總案例數 (n)": 0,
                    "比例 (%)": 0.0,
                    "段落數": 0,
                    "摘要": "0/0",
                    "顯示數值": 0.0,
                }
            ]
        )

    legend_title = "涵蓋案例比例 (%)" if metric == "proportion" else "涵蓋案例數"
    x_order = [g.display_label for g in result.groups] or ["（無類別）"]
    y_order = list(result.code_labels) or ["（無資料）"]

    base = alt.Chart(df).encode(
        x=alt.X("屬性類別:N", sort=x_order, title=f"屬性：{result.attribute_name}（括號為該組案例數 n）", axis=alt.Axis(labelAngle=-25)),
        y=alt.Y("代碼:N", sort=y_order, title="代碼"),
    )

    color_scale = (
        alt.Scale(scheme="viridis", domain=[0, 100])
        if metric == "proportion"
        else alt.Scale(scheme="viridis")
    )

    rect = base.mark_rect(stroke="#ffffff", strokeWidth=1).encode(
        color=alt.Color(
            "顯示數值:Q",
            scale=color_scale,
            legend=alt.Legend(title=legend_title),
        ),
        tooltip=[
            alt.Tooltip("代碼:N", title="代碼"),
            alt.Tooltip("屬性類別:N", title="屬性類別"),
            alt.Tooltip("案例數:Q", title="出現此代碼的案例數"),
            alt.Tooltip("總案例數 (n):Q", title="該類別總案例數 (n)"),
            alt.Tooltip("比例 (%):Q", title="描述性比例 (%)"),
            alt.Tooltip("段落數:Q", title="涵蓋段落數"),
        ],
    )

    threshold = 55.0 if metric == "proportion" else max(1.0, float(df["顯示數值"].max()) * 0.55)
    text = base.mark_text(fontSize=11).encode(
        text="摘要:N",
        color=alt.condition(
            alt.datum["顯示數值"] > threshold,
            alt.value("#111111"),
            alt.value("#222222"),
        ),
    )

    height = max(240, min(680, 42 * len(y_order) + 90))
    return (
        (rect + text)
        .properties(
            title={
                "text": f"依屬性比較：代碼 × {result.attribute_name}",
                "subtitle": "描述性比例與案例數（不做統計檢定；標示 ⚠ 表示 n < 3，人數太少請謹慎解讀）",
            },
            height=height,
        )
        .configure_axis(labelFontSize=12, titleFontSize=13)
    )


def export_attribute_comparison_excel(result: AttributeComparisonResult) -> bytes:
    """匯出依屬性比較表為多工作表 Excel（含案例數與比例總表、案例數、比例(%)、樣本數與小樣本警示）。"""
    small_n_note = ""
    if result.small_n_groups:
        names = "、".join(f"{g.category} (n={g.case_count_n})" for g in result.small_n_groups)
        small_n_note = f" ⚠ 小樣本提醒（{SMALL_N_WARNING_ZH}）：{names}。"
    footer = f"{ATTRIBUTE_COMPARISON_DISCLAIMER}{small_n_note}"

    return export_tables_excel(
        [
            ("案例數與比例總表", result.to_combined_dataframe()),
            ("案例數矩陣", result.to_count_dataframe()),
            ("描述性比例(%)", result.to_proportion_dataframe()),
            ("各類別案例數(n)", result.groups_dataframe()),
        ],
        footer_note=footer,
    )
