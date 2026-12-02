"""編碼簿匯出模組（M3–M4）：Excel（openpyxl）、YAML（可重新匯入）、Markdown（可貼論文附錄）、REFI-QDA（.qdc）。

所有匯出引文皆來自 ① 確認後的去識別化資料；對外分享前應再次確認已無可識別受訪者之細節。
"""

from __future__ import annotations

import io
import uuid
import xml.etree.ElementTree as ET
from typing import Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from qualcoder.codebook.coding import CodeEvaluationResult
from qualcoder.codebook.models import (
    Code,
    CodeExample,
    Codebook,
    code_hierarchy_path,
    ordered_codes_hierarchy,
)
from qualcoder.codebook.rules import RegexSyntaxError, compile_rule_pattern, explain_rule
from qualcoder.codebook.storage import dump_codebook_yaml
from qualcoder.models import Document

DEIDENTIFIED_SHARE_REMINDER = (
    "提醒：本編碼簿引文來自 ① 確認後的去識別化資料；對外分享或放入論文附錄前，請再次確認內容已無可識別受訪者之細節。"
)


def _format_examples_cell(examples: list[CodeExample]) -> str:
    if not examples:
        return ""
    lines: list[str] = []
    for ex in examples:
        line = f"[{ex.segment_id}] 「{ex.quote}」"
        if ex.note:
            line += f"（{ex.note}）"
        lines.append(line)
    return "\n".join(lines)


def _format_rules_plain(code: Code) -> str:
    if not code.rules:
        return ""
    lines: list[str] = []
    for idx, rule in enumerate(code.rules, start=1):
        status = "" if rule.enabled else "[停用] "
        lines.append(f"{idx}. {status}{explain_rule(rule)}")
    return "\n".join(lines)


def _format_rules_regex(code: Code) -> str:
    if not code.rules:
        return ""
    lines: list[str] = []
    for idx, rule in enumerate(code.rules, start=1):
        status = "" if rule.enabled else "[停用] "
        try:
            pat = compile_rule_pattern(rule)
        except RegexSyntaxError as exc:
            pat = f"[錯誤：{exc}]"
        lines.append(f"{idx}. {status}{pat}")
    return "\n".join(lines)


def _format_history_cell(code: Code) -> str:
    if not code.history:
        return ""
    lines: list[str] = []
    for entry in code.history:
        ts = entry.timestamp.strftime("%Y-%m-%d %H:%M")
        summaries = "；".join(c.summary for c in entry.changes if c.summary)
        detail = f"[{ts}] {entry.action}"
        if summaries:
            detail += f"：{summaries}"
        if entry.reason:
            detail += f"（理由：{entry.reason}）"
        lines.append(detail)
    return "\n".join(lines)


def export_codebook_yaml(codebook: Codebook) -> str:
    """匯出可重新匯入本系統的編碼簿 YAML（含 schema 版本號與去識別化提醒註解）。"""
    return f"# {DEIDENTIFIED_SHARE_REMINDER}\n" + dump_codebook_yaml(codebook)


def _collect_document_ids(
    codebook: Codebook,
    evaluations: dict[str, CodeEvaluationResult] | None,
    documents: list[Document] | None,
) -> list[tuple[str, str]]:
    """回傳 (document_id, display_title) 清單，供統計工作表呈現各文件分布。"""
    seen: dict[str, str] = {}
    if documents:
        for doc in documents:
            seen[doc.document_id] = doc.title or doc.document_id
    for doc_id in codebook.selected_document_ids:
        seen.setdefault(doc_id, doc_id)
    if evaluations:
        for ev in evaluations.values():
            for doc_id in ev.doc_distribution:
                seen.setdefault(doc_id, doc_id)
    return list(seen.items())


def _style_header_row(ws, col_count: int) -> None:
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for col_idx in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align


def _auto_fit_columns(ws, max_widths: dict[int, int] | None = None) -> None:
    limits = max_widths or {}
    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)
        longest = 10
        for row in ws.iter_rows(min_col=col_idx, max_col=col_idx, values_only=True):
            val = row[0]
            if val is None:
                continue
            for line in str(val).splitlines():
                # 中文寬度近似 1.8 字元寬
                width_est = sum(1.8 if ord(ch) > 127 else 1.0 for ch in line)
                if width_est > longest:
                    longest = int(width_est)
        cap = limits.get(col_idx, 48)
        ws.column_dimensions[col_letter].width = min(max(longest + 3, 12), cap)


def export_codebook_excel(
    codebook: Codebook,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    documents: list[Document] | None = None,
) -> bytes:
    """匯出編碼簿為 Excel (.xlsx) 位元組內容。

    工作表 1「編碼簿」：一個代碼一列，包含定義、納入／排除條件、典型／邊界例子、
    規則白話說明與 regex、來源（origin）、階層與修改歷程。
    工作表 2「編碼結果統計」：每個代碼的規則命中、漏抓、誤抓、最終編碼總數、來源拆解與各文件分布。
    """
    wb = Workbook()
    ws_codes = wb.active
    ws_codes.title = "編碼簿"

    code_headers = [
        "代碼 ID",
        "階層路徑",
        "上層代碼",
        "代碼名稱",
        "來源 (origin)",
        "定義",
        "納入條件",
        "排除條件",
        "典型例子",
        "邊界例子",
        "規則白話說明",
        "規則 Regex",
        "建立與修改歷程",
    ]
    ws_codes.append(code_headers)
    _style_header_row(ws_codes, len(code_headers))
    ws_codes.freeze_panes = "A2"

    codes_by_id = {c.id: c for c in codebook.codes}
    ordered = ordered_codes_hierarchy(codebook.codes)
    body_align = Alignment(vertical="top", wrap_text=True)

    for code, depth in ordered:
        parent_name = codes_by_id[code.parent_id].name if code.parent_id in codes_by_id else ""
        indent_name = ("  " * depth + "└─ " if depth > 0 else "") + code.name
        row_values = [
            code.id,
            code_hierarchy_path(code, codes_by_id),
            f"{parent_name} ({code.parent_id})" if code.parent_id else "",
            indent_name,
            code.origin,
            code.definition,
            code.inclusion,
            code.exclusion,
            _format_examples_cell(code.typical_examples),
            _format_examples_cell(code.borderline_examples),
            _format_rules_plain(code),
            _format_rules_regex(code),
            _format_history_cell(code),
        ]
        ws_codes.append(row_values)
        row_idx = ws_codes.max_row
        for col_idx in range(1, len(code_headers) + 1):
            ws_codes.cell(row=row_idx, column=col_idx).alignment = body_align

    _auto_fit_columns(ws_codes, max_widths={6: 44, 7: 36, 8: 36, 9: 48, 10: 48, 11: 44, 12: 44, 13: 46})

    # 工作表 2：編碼結果統計
    ws_stats = wb.create_sheet(title="編碼結果統計")
    doc_cols = _collect_document_ids(codebook, evaluations, documents)
    stats_headers = [
        "代碼 ID",
        "代碼名稱",
        "階層路徑",
        "規則有效命中數",
        "漏抓（人工補標）數",
        "誤抓（已排除）數",
        "最終編碼總數",
        "來源：規則 (rule)",
        "來源：人工 (manual)",
        "來源：AI 接受 (llm_accepted)",
        *[f"文件：{title} ({doc_id})" if title != doc_id else f"文件：{doc_id}" for doc_id, title in doc_cols],
    ]
    ws_stats.append(stats_headers)
    _style_header_row(ws_stats, len(stats_headers))
    ws_stats.freeze_panes = "A2"

    eval_map = evaluations or {}
    for code, _depth in ordered:
        ev = eval_map.get(code.id)
        if ev is not None:
            hit_cnt = len(ev.hits)
            missed_cnt = len(ev.missed)
            fp_cnt = len(ev.false_positives)
            final_cnt = len(ev.final_codings)
            rule_src_cnt = ev.rule_source_count
            manual_src_cnt = ev.manual_source_count
            llm_src_cnt = ev.llm_accepted_source_count
            per_doc = [ev.doc_distribution.get(doc_id, 0) for doc_id, _ in doc_cols]
        else:
            hit_cnt = missed_cnt = fp_cnt = final_cnt = rule_src_cnt = manual_src_cnt = llm_src_cnt = 0
            per_doc = [0 for _ in doc_cols]

        ws_stats.append(
            [
                code.id,
                code.name,
                code_hierarchy_path(code, codes_by_id),
                hit_cnt,
                missed_cnt,
                fp_cnt,
                final_cnt,
                rule_src_cnt,
                manual_src_cnt,
                llm_src_cnt,
                *per_doc,
            ]
        )
        row_idx = ws_stats.max_row
        for col_idx in range(1, len(stats_headers) + 1):
            ws_stats.cell(row=row_idx, column=col_idx).alignment = body_align

    _auto_fit_columns(ws_stats)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _md_escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", "<br>")


def _format_examples_md(examples: Iterable[CodeExample]) -> list[str]:
    lines: list[str] = []
    for ex in examples:
        item = f"- `{ex.segment_id}`：「{ex.quote}」"
        if ex.note:
            item += f" — {ex.note}"
        lines.append(item)
    return lines


def export_codebook_markdown(
    codebook: Codebook,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
) -> str:
    """匯出適合直接貼進論文附錄的 Markdown 編碼簿。"""
    codes_by_id = {c.id: c for c in codebook.codes}
    ordered = ordered_codes_hierarchy(codebook.codes)
    eval_map = evaluations or {}

    lines: list[str] = [
        f"# 編碼簿：{codebook.project_name}",
        "",
        f"> {DEIDENTIFIED_SHARE_REMINDER}",
        "",
        "## 基本資訊",
        "",
        f"- **Schema 版本**：`{codebook.schema_version}`",
        f"- **方法論**：{codebook.method_card_name or '（未指定）'}"
        + (f" (`{codebook.method_card_id}`)" if codebook.method_card_id else ""),
        f"- **理論框架**：{('、'.join(codebook.framework_card_names) if codebook.framework_card_names else '無（純歸納）')}",
        f"- **代碼總數**：{len(codebook.codes)}",
        f"- **更新時間 (UTC)**：{codebook.updated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 代碼總覽",
        "",
        "| 代碼 ID | 階層路徑 | 來源 | 定義 | 最終編碼數（規則／人工／AI 接受） |",
        "|---|---|---|---|---|",
    ]

    for code, _depth in ordered:
        ev = eval_map.get(code.id)
        if ev is not None:
            count_cell = (
                f"{len(ev.final_codings)}（規則 {ev.rule_source_count}／"
                f"人工 {ev.manual_source_count}／AI 接受 {ev.llm_accepted_source_count}）"
            )
        else:
            count_cell = "—"
        lines.append(
            f"| `{code.id}` | {_md_escape_cell(code_hierarchy_path(code, codes_by_id))} "
            f"| `{code.origin}` | {_md_escape_cell(code.definition or '（未填寫）')} | {count_cell} |"
        )

    lines.extend(["", "## 代碼卡明細", ""])

    for code, depth in ordered:
        heading_prefix = "#" * min(3 + depth, 6)
        lines.append(f"{heading_prefix} {code.name}（`{code.id}`）")
        lines.append("")
        lines.append(f"- **階層路徑**：{code_hierarchy_path(code, codes_by_id)}")
        if code.parent_id and code.parent_id in codes_by_id:
            lines.append(f"- **上層代碼**：{codes_by_id[code.parent_id].name}（`{code.parent_id}`）")
        lines.append(f"- **來源（origin）**：`{code.origin}`")
        lines.append(f"- **定義**：{code.definition or '（未填寫）'}")
        lines.append(f"- **納入條件**：{code.inclusion or '（未填寫）'}")
        lines.append(f"- **排除條件**：{code.exclusion or '（未填寫）'}")

        if code.typical_examples:
            lines.append("- **典型例子**：")
            lines.extend("  " + ln for ln in _format_examples_md(code.typical_examples))
        else:
            lines.append("- **典型例子**：（尚未指定）")

        if code.borderline_examples:
            lines.append("- **邊界例子**：")
            lines.extend("  " + ln for ln in _format_examples_md(code.borderline_examples))
        else:
            lines.append("- **邊界例子**：（尚未指定）")

        if code.rules:
            lines.append("- **比對規則**：")
            for idx, rule in enumerate(code.rules, start=1):
                status = "" if rule.enabled else "（已停用）"
                plain = explain_rule(rule)
                try:
                    pat = compile_rule_pattern(rule)
                    pat_md = f"`{pat}`"
                except RegexSyntaxError as exc:
                    pat_md = f"（規則錯誤：{exc}）"
                lines.append(f"  {idx}. {status}{plain} — Regex：{pat_md}")
        else:
            lines.append("- **比對規則**：（尚未設定規則）")

        if code.history:
            lines.append("- **建立與修改歷程**：")
            for entry in code.history:
                ts = entry.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                summary = "；".join(c.summary for c in entry.changes if c.summary) or entry.action
                reason_part = f"（理由：{entry.reason}）" if entry.reason else ""
                lines.append(f"  - `{ts} UTC`｜{summary}{reason_part}")

        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


REFI_QDA_NAMESPACE_URI = "urn:QDA-XML:codebook:1.0"
REFI_QDA_UUID_NAMESPACE = uuid.UUID("7f3b9a2e-6c4d-5b1e-9a8f-2c1d4e5f6a7b")


def code_guid(code_id: str) -> str:
    """以 UUID5 依代碼 ID 穩定產生 REFI-QDA GUID（重複匯出結果固定不變）。"""
    return str(uuid.uuid5(REFI_QDA_UUID_NAMESPACE, f"qualcoder:code:{code_id.strip()}"))


def _set_guid(set_key: str) -> str:
    return str(uuid.uuid5(REFI_QDA_UUID_NAMESPACE, f"qualcoder:set:{set_key.strip()}"))


def _format_qdc_description(code: Code) -> str:
    """組合放入 REFI-QDA <Description> 的定義、納入／排除條件與輔助資訊。"""
    parts: list[str] = []
    if code.definition.strip():
        parts.append(f"定義：{code.definition.strip()}")
    if code.inclusion.strip():
        parts.append(f"納入條件：{code.inclusion.strip()}")
    if code.exclusion.strip():
        parts.append(f"排除條件：{code.exclusion.strip()}")
    if code.typical_examples:
        ex_text = "；".join(f"[{e.segment_id}]「{e.quote}」" for e in code.typical_examples)
        parts.append(f"典型例子：{ex_text}")
    if code.borderline_examples:
        bdr_text = "；".join(f"[{e.segment_id}]「{e.quote}」" for e in code.borderline_examples)
        parts.append(f"邊界例子：{bdr_text}")
    plain_rules = _format_rules_plain(code)
    if plain_rules:
        parts.append(f"比對規則：\n{plain_rules}")
    return "\n".join(parts)


def export_codebook_qdc(
    codebook: Codebook,
    *,
    include_sets: bool = True,
) -> str:
    """匯出符合 REFI-QDA Codebook Exchange 1.0 標準之 XML（.qdc）。

    結構重點：
    - 根元素 `<CodeBook xmlns="urn:QDA-XML:codebook:1.0" origin="qual-coder">`
    - `<Codes>` 內以巢狀 `<Code guid="..." name="..." isCodable="true">` 表示階層
    - `<Description>` 內含定義、納入／排除條件（並依 REFI-QDA XSD 置於子 `<Code>` 之前）
    - `guid` 由 `uuid.uuid5` 依 `code.id` 穩定產生
    - 選用 `<Sets>` 依來源（框架卡／歸納）整理代碼群組
    """
    ET.register_namespace("", REFI_QDA_NAMESPACE_URI)
    ns = f"{{{REFI_QDA_NAMESPACE_URI}}}"

    root = ET.Element(f"{ns}CodeBook", attrib={"origin": "qual-coder"})
    codes_el = ET.SubElement(root, f"{ns}Codes")

    by_id = {c.id: c for c in codebook.codes}
    children_map: dict[str | None, list[Code]] = {}
    for code in codebook.codes:
        parent = code.parent_id if code.parent_id in by_id else None
        children_map.setdefault(parent, []).append(code)

    visited: set[str] = set()

    def _append_code_node(parent_el: ET.Element, code: Code) -> None:
        if code.id in visited:
            return
        visited.add(code.id)

        code_el = ET.SubElement(
            parent_el,
            f"{ns}Code",
            attrib={
                "guid": code_guid(code.id),
                "name": code.name,
                "isCodable": "true",
            },
        )
        desc_text = _format_qdc_description(code)
        if desc_text:
            desc_el = ET.SubElement(code_el, f"{ns}Description")
            desc_el.text = desc_text

        for child in children_map.get(code.id, []):
            _append_code_node(code_el, child)

    for top_code in children_map.get(None, []):
        _append_code_node(codes_el, top_code)

    # 防禦性補齊
    for code in codebook.codes:
        if code.id not in visited:
            _append_code_node(codes_el, code)

    if include_sets and codebook.codes:
        grouped: dict[str, list[Code]] = {}
        for code in codebook.codes:
            if code.origin.startswith("framework:"):
                fw_id = code.origin.split(":", 1)[1].split("/", 1)[0]
                group_key = f"framework:{fw_id}"
            else:
                group_key = "inductive"
            grouped.setdefault(group_key, []).append(code)

        if grouped:
            sets_el = ET.SubElement(root, f"{ns}Sets")
            for group_key, members in grouped.items():
                if group_key == "inductive":
                    set_name = "歸納建立代碼"
                else:
                    fw_id = group_key.split(":", 1)[1]
                    set_name = f"框架來源：{fw_id}"
                set_el = ET.SubElement(
                    sets_el,
                    f"{ns}Set",
                    attrib={
                        "guid": _set_guid(group_key),
                        "name": set_name,
                    },
                )
                for member in members:
                    ET.SubElement(
                        set_el,
                        f"{ns}MemberCode",
                        attrib={"targetGUID": code_guid(member.id)},
                    )

    ET.indent(root, space="  ")
    xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8") + "\n"
