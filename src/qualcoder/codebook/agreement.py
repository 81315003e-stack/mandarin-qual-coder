"""③ 引導模式步驟 6：編碼者一致性計算與第二位編碼者段落包（M4，純 Python 實作）。

包含：
- Cohen's κ（二元或名目類別）與百分比一致率
- Krippendorff's α（nominal，支援任意編碼者數與遺漏值 None）
- 自我一致性（Intra-coder）：從已人工標記段落隨機抽樣（預設 10 段）供隱藏重編
- 第二位編碼者（Inter-coder）：匯出待編碼段落包 Excel（.xlsx）與匯入填寫結果計算 κ 與 α
"""

from __future__ import annotations

import io
import random
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from qualcoder.codebook.models import Codebook
from qualcoder.models import Segment

_TRUTHY_CELL_VALUES = {"1", "1.0", "true", "yes", "y", "是", "有", "v", "✓", "✔", "x"}
_CODE_COL_ID_RE = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9_-]{0,63})\)\s*$")


class CodeAgreementMetric(BaseModel):
    """單一代碼的一致性計算結果。"""

    code_id: str
    code_name: str
    segment_count: int
    percent_agreement: float
    cohens_kappa: float


class AgreementReport(BaseModel):
    """整體自我一致性或第二位編碼者一致性報告。"""

    mode: str  # "intra_coder" or "inter_coder"
    segment_count: int
    per_code: list[CodeAgreementMetric] = Field(default_factory=list)
    mean_percent_agreement: float = 0.0
    mean_cohens_kappa: float = 0.0
    krippendorffs_alpha: float | None = None


def cohens_kappa(
    rater1: Sequence[Any],
    rater2: Sequence[Any],
) -> tuple[float, float]:
    """計算兩位編碼者（或前後兩次重編）的百分比一致率與 Cohen's κ。

    回傳 `(percent_agreement, kappa)`；若資料長度為 0 回傳 `(0.0, 0.0)`。
    當邊際期望一致率 p_e == 1.0（例如兩者全標同一類）：若 p_o == 1.0 則回傳 κ = 1.0，否則 0.0。
    """
    if len(rater1) != len(rater2):
        raise ValueError("兩組編碼序列長度必須相同。")
    n = len(rater1)
    if n == 0:
        return 0.0, 0.0

    matches = sum(1 for a, b in zip(rater1, rater2) if a == b)
    p_o = matches / n

    c1 = Counter(rater1)
    c2 = Counter(rater2)
    categories = set(c1.keys()) | set(c2.keys())
    p_e = sum((c1[cat] / n) * (c2[cat] / n) for cat in categories)

    if abs(1.0 - p_e) < 1e-12:
        kappa = 1.0 if abs(p_o - 1.0) < 1e-12 else 0.0
    else:
        kappa = (p_o - p_e) / (1.0 - p_e)

    return round(p_o, 6), round(kappa, 6)


def krippendorffs_alpha_nominal(
    reliability_data: Sequence[Sequence[Any]],
) -> float:
    """計算名目尺度（nominal）的 Krippendorff's α（純 Python，支援遺漏值 None）。

    參數：
        reliability_data: 形狀為 `(m_coders, n_units)` 的二維序列，每個內層序列代表一位編碼者
        對所有單位的標記值，`None` 代表遺漏值（未標記）。

    公式（Krippendorff, 2011）：
        僅保留至少有 2 個非遺漏標記的單位 u（設其標記數為 m_u）：
        n = sum(m_u)
        D_o = (1 / n) * sum_u [ (1 / (m_u - 1)) * sum_{i != j} I(v_{u,i} != v_{u,j}) ]
        D_e = 1 - sum_c [ n_c * (n_c - 1) ] / [ n * (n - 1) ]
        alpha = 1 - D_o / D_e
    """
    if len(reliability_data) < 2:
        raise ValueError("Krippendorff's α 至少需要 2 位編碼者。")

    num_units = len(reliability_data[0])
    if any(len(row) != num_units for row in reliability_data):
        raise ValueError("每位編碼者的單位數必須一致。")

    total_pairable_values = 0
    observed_disagreement_sum = 0.0
    category_counts: Counter[Any] = Counter()

    for unit_idx in range(num_units):
        values = [row[unit_idx] for row in reliability_data if row[unit_idx] is not None]
        m_u = len(values)
        if m_u < 2:
            continue

        total_pairable_values += m_u
        unit_counts = Counter(values)
        category_counts.update(unit_counts)

        # 該單位所有有序對數為 m_u * (m_u - 1)，相同對數為 sum(k * (k - 1))
        same_pairs = sum(cnt * (cnt - 1) for cnt in unit_counts.values())
        diff_pairs = m_u * (m_u - 1) - same_pairs
        observed_disagreement_sum += diff_pairs / (m_u - 1)

    if total_pairable_values < 2:
        return 0.0

    d_o = observed_disagreement_sum / total_pairable_values
    same_expected = sum(cnt * (cnt - 1) for cnt in category_counts.values())
    d_e = 1.0 - (same_expected / (total_pairable_values * (total_pairable_values - 1)))

    if abs(d_e) < 1e-12:
        return 1.0 if abs(d_o) < 1e-12 else 0.0

    alpha = 1.0 - (d_o / d_e)
    return round(alpha, 6)


def sample_segments_for_retest(
    segment_ids: Sequence[str],
    *,
    count: int = 10,
    seed: int = 42,
) -> list[str]:
    """從已人工標記的段落中隨機抽樣最多 `count` 段供自我一致性重編（固定 seed 可重現）。"""
    unique_ids = list(dict.fromkeys(segment_ids))
    if not unique_ids:
        return []
    k = min(max(1, count), len(unique_ids))
    rng = random.Random(seed)
    return rng.sample(unique_ids, k)


def compute_intra_coder_agreement(
    *,
    code_names: dict[str, str],
    segment_ids: Sequence[str],
    original_codings: dict[str, set[str]],
    retest_codings: dict[str, set[str]],
) -> AgreementReport:
    """計算自我一致性：每個代碼二元（有=1 / 無=0）的百分比一致與 Cohen's κ。

    `original_codings` / `retest_codings` 格式為 `{segment_id: set_of_code_ids}`。
    """
    per_code: list[CodeAgreementMetric] = []
    for cid, cname in code_names.items():
        r1 = [1 if cid in original_codings.get(sid, set()) else 0 for sid in segment_ids]
        r2 = [1 if cid in retest_codings.get(sid, set()) else 0 for sid in segment_ids]
        pct, kap = cohens_kappa(r1, r2)
        per_code.append(
            CodeAgreementMetric(
                code_id=cid,
                code_name=cname,
                segment_count=len(segment_ids),
                percent_agreement=pct,
                cohens_kappa=kap,
            )
        )

    mean_pct = (
        round(sum(m.percent_agreement for m in per_code) / len(per_code), 6) if per_code else 0.0
    )
    mean_kap = round(sum(m.cohens_kappa for m in per_code) / len(per_code), 6) if per_code else 0.0

    return AgreementReport(
        mode="intra_coder",
        segment_count=len(segment_ids),
        per_code=per_code,
        mean_percent_agreement=mean_pct,
        mean_cohens_kappa=mean_kap,
        krippendorffs_alpha=None,
    )


def compute_inter_coder_agreement(
    *,
    code_names: dict[str, str],
    segment_ids: Sequence[str],
    coder1_codings: dict[str, set[str]],
    coder2_codings: dict[str, set[str]],
) -> AgreementReport:
    """計算兩位編碼者的逐代碼 Cohen's κ 與整體 Krippendorff's α（nominal）。"""
    per_code: list[CodeAgreementMetric] = []
    flat_r1: list[int] = []
    flat_r2: list[int] = []

    for cid, cname in code_names.items():
        r1 = [1 if cid in coder1_codings.get(sid, set()) else 0 for sid in segment_ids]
        r2 = [1 if cid in coder2_codings.get(sid, set()) else 0 for sid in segment_ids]
        flat_r1.extend(r1)
        flat_r2.extend(r2)
        pct, kap = cohens_kappa(r1, r2)
        per_code.append(
            CodeAgreementMetric(
                code_id=cid,
                code_name=cname,
                segment_count=len(segment_ids),
                percent_agreement=pct,
                cohens_kappa=kap,
            )
        )

    mean_pct = (
        round(sum(m.percent_agreement for m in per_code) / len(per_code), 6) if per_code else 0.0
    )
    mean_kap = round(sum(m.cohens_kappa for m in per_code) / len(per_code), 6) if per_code else 0.0
    overall_alpha = krippendorffs_alpha_nominal([flat_r1, flat_r2]) if flat_r1 else 0.0

    return AgreementReport(
        mode="inter_coder",
        segment_count=len(segment_ids),
        per_code=per_code,
        mean_percent_agreement=mean_pct,
        mean_cohens_kappa=mean_kap,
        krippendorffs_alpha=overall_alpha,
    )


def export_second_coder_pack_excel(
    codebook: Codebook,
    segments: Sequence[Segment],
) -> bytes:
    """匯出「待編碼段落包」Excel（.xlsx）給第二位編碼者獨立填寫（不含第一位編碼者的標記）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "待編碼段落"

    code_headers = [f"{code.name} ({code.id})" for code in codebook.codes]
    headers = ["segment_id", "文件 ID", "說話者", "段落文字", *code_headers, "編碼者備註"]
    ws.append(headers)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws.freeze_panes = "E2"

    body_align = Alignment(vertical="top", wrap_text=True)
    for seg in segments:
        row = [
            seg.segment_id,
            seg.document_id,
            seg.speaker or "",
            seg.text,
            *["" for _ in codebook.codes],
            "",
        ]
        ws.append(row)
        row_idx = ws.max_row
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=row_idx, column=col_idx).alignment = body_align

    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 56
    for idx in range(len(codebook.codes)):
        col_letter = get_column_letter(5 + idx)
        ws.column_dimensions[col_letter].width = 18
    ws.column_dimensions[get_column_letter(5 + len(codebook.codes))].width = 24

    # 工作表 2：代碼定義與填寫說明（供第二位編碼者參照）
    ws_ref = wb.create_sheet(title="代碼定義與填寫說明")
    ref_headers = ["代碼 ID", "代碼名稱", "定義", "納入條件", "排除條件"]
    ws_ref.append(ref_headers)
    for col_idx in range(1, len(ref_headers) + 1):
        cell = ws_ref.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws_ref.freeze_panes = "A2"

    for code in codebook.codes:
        ws_ref.append([code.id, code.name, code.definition, code.inclusion, code.exclusion])
        for col_idx in range(1, len(ref_headers) + 1):
            ws_ref.cell(row=ws_ref.max_row, column=col_idx).alignment = body_align

    ws_ref.append([])
    ws_ref.append(
        [
            "填寫說明",
            "請於「待編碼段落」工作表中，在符合的代碼欄填入 1（不符合填 0 或留白），填畢後交回匯入計算一致性。",
        ]
    )
    ws_ref.column_dimensions["A"].width = 20
    ws_ref.column_dimensions["B"].width = 22
    ws_ref.column_dimensions["C"].width = 40
    ws_ref.column_dimensions["D"].width = 36
    ws_ref.column_dimensions["E"].width = 36

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _is_truthy_coding_cell(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    cleaned = str(value).strip().lower()
    return cleaned in _TRUTHY_CELL_VALUES


def parse_second_coder_pack_excel(
    xlsx_bytes: bytes,
    *,
    known_code_ids: Sequence[str],
) -> tuple[list[str], dict[str, set[str]]]:
    """解析第二位編碼者填寫完成的 Excel 段落包。

    回傳 `(segment_ids, {segment_id: set_of_coded_code_ids})`。
    """
    wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    ws = wb["待編碼段落"] if "待編碼段落" in wb.sheetnames else wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise ValueError("上傳的 Excel 檔案為空。")

    headers = [str(h).strip() if h is not None else "" for h in rows[0]]
    if "segment_id" not in headers:
        raise ValueError("找不到 `segment_id` 欄位，請確認使用本系統匯出的「待編碼段落包」。")

    seg_col = headers.index("segment_id")
    known_set = set(known_code_ids)
    code_col_map: dict[int, str] = {}

    for col_idx, header in enumerate(headers):
        if col_idx == seg_col:
            continue
        if header in known_set:
            code_col_map[col_idx] = header
            continue
        match = _CODE_COL_ID_RE.search(header)
        if match and match.group(1) in known_set:
            code_col_map[col_idx] = match.group(1)

    if not code_col_map:
        raise ValueError("在 Excel 標題列中找不到任何與目前編碼簿相符的代碼欄位。")

    segment_ids: list[str] = []
    codings: dict[str, set[str]] = {}

    for row in rows[1:]:
        raw_sid = row[seg_col] if seg_col < len(row) else None
        sid = str(raw_sid).strip() if raw_sid is not None else ""
        if not sid:
            continue
        segment_ids.append(sid)
        assigned: set[str] = set()
        for col_idx, cid in code_col_map.items():
            cell_val = row[col_idx] if col_idx < len(row) else None
            if _is_truthy_coding_cell(cell_val):
                assigned.add(cid)
        codings[sid] = assigned

    return segment_ids, codings
