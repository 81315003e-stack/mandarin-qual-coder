"""案例與屬性的本機 YAML 讀寫、Excel／CSV 範本匯出與嚴格逐列驗證匯入（M7）。

儲存位置：`data/cases/<project>/attributes.yaml`。
驗證原則：欄位錯誤、未知案例／未知文件、文件重複歸屬、型別錯誤、類別不在選項、案例 ID 空值皆逐列回報，
只要有任何錯誤就「絕不寫入」磁碟。
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import yaml
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import ValidationError

from qualcoder.cases.models import (
    ATTRIBUTE_TYPE_LABELS_ZH,
    CASE_ATTRIBUTES_PRIVACY_REMINDER,
    CASES_SCHEMA_VERSION,
    AttributeImportIssue,
    AttributeImportResult,
    CaseAttributesStore,
    CaseRecord,
    is_empty_attr_value,
    sync_cases_with_documents,
    validate_attribute_value,
)
from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.models import Document

COL_CASE_ID = "案例 ID"
COL_CASE_NAME = "案例名稱"
COL_DOCUMENT_IDS = "包含文件 ID（多份以逗號分隔）"

_CASE_ID_ALIASES = {COL_CASE_ID, "case_id", "Case ID", "案例ID", "案例編號"}
_CASE_NAME_ALIASES = {COL_CASE_NAME, "case_name", "Case Name", "受訪者／案例名稱"}
_DOC_IDS_ALIASES = {
    COL_DOCUMENT_IDS,
    "document_ids",
    "包含文件 ID",
    "文件 ID",
    "文件ID",
    "document_id",
}


class CaseAttributesLoadError(ValueError):
    """讀取或解析 attributes.yaml 失敗。"""


def attributes_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    """回傳 `data/cases/<專案>/attributes.yaml` 路徑。"""
    return paths.cases_dir / safe_project_slug(project_name) / "attributes.yaml"


def load_case_attributes(
    paths: ProjectPaths,
    project_name: str = "default",
) -> CaseAttributesStore:
    """讀取專案案例與屬性設定；若尚不存在則回傳空白集合。"""
    p = attributes_file_path(paths, project_name)
    if not p.exists():
        return CaseAttributesStore(project_name=project_name)
    try:
        payload = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CaseAttributesLoadError(f"案例屬性 YAML 解析失敗：{exc}") from exc
    if payload is None:
        return CaseAttributesStore(project_name=project_name)
    if not isinstance(payload, dict):
        raise CaseAttributesLoadError("案例屬性 YAML 格式錯誤（根節點應為鍵值對應表）。")
    try:
        return CaseAttributesStore.model_validate(payload)
    except ValidationError as exc:
        raise CaseAttributesLoadError(f"案例屬性 Schema 驗證失敗：{exc}") from exc


def save_case_attributes(
    store: CaseAttributesStore,
    paths: ProjectPaths,
) -> Path:
    """儲存專案案例與屬性設定至 `data/cases/<專案>/attributes.yaml`。"""
    out_path = attributes_file_path(paths, store.project_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = store.model_copy(
        update={
            "schema_version": store.schema_version or CASES_SCHEMA_VERSION,
            "updated_at": datetime.now(timezone.utc),
        }
    )
    header = (
        "# qual-coder 案例與屬性設定（請勿上傳包含可回推身分細節的真實研究資料至公開儲存庫）\n"
        f"# schema_version: {updated.schema_version}\n"
    )
    body = yaml.safe_dump(
        updated.model_dump(mode="json"),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    out_path.write_text(header + body, encoding="utf-8")
    return out_path


# ── 範本匯出（Excel / CSV）────────────────────────────────────────────────────


def _build_template_rows(
    store: CaseAttributesStore,
    documents: Sequence[Document],
) -> tuple[list[str], list[list[Any]]]:
    synced = sync_cases_with_documents(store, documents)
    attr_names = [a.name for a in synced.attributes]
    headers = [COL_CASE_ID, COL_CASE_NAME, COL_DOCUMENT_IDS, *attr_names]

    rows: list[list[Any]] = []
    for c in synced.cases:
        row: list[Any] = [
            c.case_id,
            c.name,
            ", ".join(c.document_ids),
        ]
        for attr in synced.attributes:
            val = c.attributes.get(attr.name)
            if val is None and attr.id in c.attributes:
                val = c.attributes.get(attr.id)
            row.append("" if is_empty_attr_value(val) else val)
        rows.append(row)
    return headers, rows


def export_attribute_template_csv(
    store: CaseAttributesStore,
    documents: Sequence[Document],
) -> bytes:
    """匯出案例屬性填寫範本（UTF-8 with BOM CSV，Excel 開啟中文不亂碼）。"""
    headers, rows = _build_template_rows(store, documents)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def export_attribute_template_excel(
    store: CaseAttributesStore,
    documents: Sequence[Document],
) -> bytes:
    """匯出案例屬性填寫範本 Excel（含「案例屬性表」與「屬性填寫說明」兩頁）。"""
    headers, rows = _build_template_rows(store, documents)
    wb = Workbook()

    ws = wb.active
    ws.title = "案例屬性表"
    ws.append(headers)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="0072B2", end_color="0072B2", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    body_align = Alignment(vertical="top", wrap_text=True)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws.freeze_panes = "A2"

    for r in rows:
        ws.append(r)
        r_idx = ws.max_row
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=r_idx, column=col_idx).alignment = body_align

    for col_idx in range(1, len(headers) + 1):
        col_letter = get_column_letter(col_idx)
        longest = 12
        for col_vals in ws.iter_rows(min_col=col_idx, max_col=col_idx, values_only=True):
            v = col_vals[0]
            if v is None:
                continue
            w = sum(1.8 if ord(ch) > 127 else 1.0 for ch in str(v))
            if w > longest:
                longest = int(w)
        ws.column_dimensions[col_letter].width = min(max(longest + 3, 14), 44)

    # 第二頁：屬性填寫說明
    ws_guide = wb.create_sheet(title="屬性填寫說明")
    guide_headers = ["屬性名稱", "屬性 ID", "類型", "允許選項（類別用）", "說明"]
    ws_guide.append(guide_headers)
    for col_idx in range(1, len(guide_headers) + 1):
        cell = ws_guide.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
    ws_guide.freeze_panes = "A2"

    for attr in store.attributes:
        ws_guide.append(
            [
                attr.name,
                attr.id,
                ATTRIBUTE_TYPE_LABELS_ZH.get(attr.attr_type, attr.attr_type),
                "、".join(attr.options) if attr.options else "—",
                attr.description or "",
            ]
        )
    ws_guide.append([])
    ws_guide.append([CASE_ATTRIBUTES_PRIVACY_REMINDER])
    ws_guide.append(["說明：若要將多份文件歸屬到同一個案例（例如同一受訪者多次訪談），請在「包含文件 ID（多份以逗號分隔）」欄以逗號分隔填入多份文件 ID。"])

    for col_idx in range(1, len(guide_headers) + 1):
        ws_guide.column_dimensions[get_column_letter(col_idx)].width = 28

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── 匯入解析與逐列驗證 ────────────────────────────────────────────────────────


def _read_tabular_rows(file_bytes: bytes, filename: str) -> tuple[list[str], list[tuple[int, dict[str, Any]]]]:
    """讀取 Excel（.xlsx）或 CSV（.csv），回傳 `(headers, [(1-based Excel 列號, row_dict), ...])`。"""
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
        ws = wb["案例屬性表"] if "案例屬性表" in wb.sheetnames else wb.active
        all_rows = list(ws.iter_rows(values_only=True))
        if not all_rows:
            return [], []
        raw_headers = [str(h).strip() if h is not None else "" for h in all_rows[0]]
        headers = [h for h in raw_headers if h]
        records: list[tuple[int, dict[str, Any]]] = []
        for excel_row_no, vals in enumerate(all_rows[1:], start=2):
            if all(is_empty_attr_value(v) for v in vals):
                continue
            row_dict: dict[str, Any] = {}
            for idx, h in enumerate(raw_headers):
                if not h:
                    continue
                row_dict[h] = vals[idx] if idx < len(vals) else None
            records.append((excel_row_no, row_dict))
        return headers, records

    if suffix == ".csv":
        decoded: str | None = None
        for enc in ("utf-8-sig", "utf-8", "cp950"):
            try:
                decoded = file_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            raise ValueError("無法以 UTF-8 或 Big5/CP950 解析 CSV 檔案，請改存為 UTF-8 CSV 或 Excel (.xlsx)。")
        reader = csv.DictReader(io.StringIO(decoded))
        raw_fields = [str(f).strip() for f in (reader.fieldnames or []) if f is not None and str(f).strip()]
        records = []
        for row_no, raw_row in enumerate(reader, start=2):
            cleaned_row = {
                str(k).strip(): v
                for k, v in raw_row.items()
                if isinstance(k, str) and k.strip()
            }
            if all(is_empty_attr_value(v) for v in cleaned_row.values()):
                continue
            records.append((row_no, cleaned_row))
        return raw_fields, records

    raise ValueError(f"不支援的檔案格式「{suffix}」，請上傳 .xlsx 或 .csv 檔。")


def _split_doc_ids_cell(val: Any) -> list[str]:
    if is_empty_attr_value(val):
        return []
    parts = re.split(r"[,，、;\s]+", str(val).strip())
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        s = p.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def validate_and_import_attributes_file(
    file_bytes: bytes,
    filename: str,
    store: CaseAttributesStore,
    documents: Sequence[Document],
    *,
    allow_empty: bool = True,
    paths: ProjectPaths | None = None,
    logger: DecisionLogger | None = None,
    save: bool = False,
) -> AttributeImportResult:
    """驗證並匯入 Excel／CSV 案例屬性檔。

    - 驗證欄位名稱、型別（數值／類別選項）、未知案例／未知文件、文件重複歸屬、案例 ID 空值。
    - 屬性空值預設允許（存為 None，並於 warnings 明確列出空值列），若 `allow_empty=False` 則視為錯誤。
    - 只要有任何 errors，絕不寫入磁碟且 `result.store` 為 None。
    """
    errors: list[AttributeImportIssue] = []
    warnings: list[AttributeImportIssue] = []

    try:
        headers, rows = _read_tabular_rows(file_bytes, filename)
    except Exception as exc:
        return AttributeImportResult(
            store=None,
            errors=[AttributeImportIssue(row_number=None, message=f"檔案讀取失敗：{exc}")],
        )

    if not headers:
        return AttributeImportResult(
            store=None,
            errors=[AttributeImportIssue(row_number=1, message="檔案沒有表頭列（欄位名稱）。")],
        )

    case_id_col = next((h for h in headers if h in _CASE_ID_ALIASES), None)
    case_name_col = next((h for h in headers if h in _CASE_NAME_ALIASES), None)
    doc_ids_col = next((h for h in headers if h in _DOC_IDS_ALIASES), None)

    if case_id_col is None:
        errors.append(
            AttributeImportIssue(
                row_number=1,
                column=COL_CASE_ID,
                message=f"缺少必要欄位「{COL_CASE_ID}」（或 `case_id`）。",
            )
        )

    # 對應表頭欄位與已定義屬性
    attr_by_col: dict[str, Any] = {}
    meta_cols = {c for c in (case_id_col, case_name_col, doc_ids_col) if c is not None}
    for h in headers:
        if h in meta_cols:
            continue
        attr = store.find_attribute(h)
        if attr is None:
            errors.append(
                AttributeImportIssue(
                    row_number=1,
                    column=h,
                    message=f"未知欄位「{h}」：請先在系統中建立此屬性定義，或檢查欄名是否拼錯。",
                )
            )
        else:
            attr_by_col[h] = attr

    if not rows:
        errors.append(AttributeImportIssue(row_number=None, message="匯入檔案中沒有任何資料列。"))

    if errors and case_id_col is None:
        return AttributeImportResult(store=None, errors=errors, warnings=warnings)

    synced = sync_cases_with_documents(store, documents)
    known_doc_ids = {d.document_id for d in documents}
    existing_cases_by_id = {c.case_id: c for c in synced.cases}
    doc_title_by_id = {d.document_id: d.title or d.document_id for d in documents}

    seen_case_ids_in_file: dict[str, int] = {}
    claimed_docs_in_file: dict[str, tuple[str, int]] = {}
    imported_cases: dict[str, CaseRecord] = {}

    for row_no, row in rows:
        assert case_id_col is not None
        raw_cid = row.get(case_id_col)
        if is_empty_attr_value(raw_cid):
            errors.append(
                AttributeImportIssue(
                    row_number=row_no,
                    column=case_id_col,
                    message=f"第 {row_no} 列：「{case_id_col}」不可為空值。",
                )
            )
            continue
        cid = str(raw_cid).strip()

        if cid in seen_case_ids_in_file:
            errors.append(
                AttributeImportIssue(
                    row_number=row_no,
                    case_id=cid,
                    column=case_id_col,
                    message=f"第 {row_no} 列：案例 ID「{cid}」與第 {seen_case_ids_in_file[cid]} 列重複。",
                )
            )
            continue
        seen_case_ids_in_file[cid] = row_no

        raw_cname = row.get(case_name_col) if case_name_col else None
        cname = "" if is_empty_attr_value(raw_cname) else str(raw_cname).strip()

        # 解析該列對應的 document_ids（支援多文件歸併到同一案例）
        explicit_doc_ids = _split_doc_ids_cell(row.get(doc_ids_col)) if doc_ids_col else []
        resolved_doc_ids: list[str] = []

        if explicit_doc_ids:
            unknown_docs = [did for did in explicit_doc_ids if did not in known_doc_ids]
            if unknown_docs:
                errors.append(
                    AttributeImportIssue(
                        row_number=row_no,
                        case_id=cid,
                        column=doc_ids_col or COL_DOCUMENT_IDS,
                        message=(
                            f"第 {row_no} 列（案例「{cid}」）：找不到未知文件 ID「{'、'.join(unknown_docs)}」，"
                            "請確認這些文件已完成 ① 去識別化並存在於專案中。"
                        ),
                    )
                )
                continue
            resolved_doc_ids = explicit_doc_ids
        elif cid in existing_cases_by_id:
            resolved_doc_ids = list(existing_cases_by_id[cid].document_ids)
        elif cid in known_doc_ids:
            resolved_doc_ids = [cid]
        else:
            errors.append(
                AttributeImportIssue(
                    row_number=row_no,
                    case_id=cid,
                    column=case_id_col,
                    message=(
                        f"第 {row_no} 列：未知案例「{cid}」（系統中找不到此案例或同名去識別化文件；"
                        "若要建立合併多份文件的新案例，請在「包含文件 ID」欄填入對應文件 ID）。"
                    ),
                )
            )
            continue

        # 檢查每份文件不可重複歸屬到多個案例
        doc_conflict = False
        for did in resolved_doc_ids:
            if did in claimed_docs_in_file:
                prev_cid, prev_row = claimed_docs_in_file[did]
                errors.append(
                    AttributeImportIssue(
                        row_number=row_no,
                        case_id=cid,
                        column=doc_ids_col or COL_DOCUMENT_IDS,
                        message=(
                            f"第 {row_no} 列（案例「{cid}」）：文件「{did}」已在第 {prev_row} 列歸屬於案例「{prev_cid}」，"
                            "同一份文件不可重複屬於兩個案例。"
                        ),
                    )
                )
                doc_conflict = True
            else:
                claimed_docs_in_file[did] = (cid, row_no)
        if doc_conflict:
            continue

        # 驗證各屬性欄型別與選項
        base_attrs = dict(existing_cases_by_id[cid].attributes) if cid in existing_cases_by_id else {}
        for col_name, attr in attr_by_col.items():
            raw_val = row.get(col_name)
            if is_empty_attr_value(raw_val):
                base_attrs[attr.name] = None
                issue = AttributeImportIssue(
                    row_number=row_no,
                    case_id=cid,
                    column=col_name,
                    message=f"第 {row_no} 列（案例「{cid}」）：欄位「{attr.name}」為空值。",
                )
                if allow_empty:
                    warnings.append(issue)
                else:
                    errors.append(issue)
                continue

            norm_val, err_msg = validate_attribute_value(attr, raw_val)
            if err_msg is not None:
                errors.append(
                    AttributeImportIssue(
                        row_number=row_no,
                        case_id=cid,
                        column=col_name,
                        message=f"第 {row_no} 列（案例「{cid}」）：{err_msg}。",
                    )
                )
            else:
                base_attrs[attr.name] = norm_val

        fallback_name = (
            existing_cases_by_id[cid].name
            if cid in existing_cases_by_id
            else (doc_title_by_id.get(resolved_doc_ids[0], cid) if len(resolved_doc_ids) == 1 else cid)
        )
        imported_cases[cid] = CaseRecord(
            case_id=cid,
            name=cname or fallback_name,
            document_ids=resolved_doc_ids,
            attributes=base_attrs,
        )

    if errors:
        return AttributeImportResult(store=None, errors=errors, warnings=warnings)

    # 合併未被匯入檔覆蓋到的既有案例（但移除已被匯入檔改歸到新案例的文件）
    claimed_doc_set = set(claimed_docs_in_file.keys())
    final_cases: list[CaseRecord] = list(imported_cases.values())
    for old_case in synced.cases:
        if old_case.case_id in imported_cases:
            continue
        remaining_docs = [d for d in old_case.document_ids if d not in claimed_doc_set]
        if remaining_docs:
            final_cases.append(old_case.model_copy(update={"document_ids": remaining_docs}))

    new_store = synced.model_copy(
        update={
            "cases": final_cases,
            "updated_at": datetime.now(timezone.utc),
        }
    )
    # 觸發完整 Pydantic 唯一性驗證
    new_store = CaseAttributesStore.model_validate(new_store.model_dump())
    merged_count = sum(1 for c in new_store.cases if len(c.document_ids) > 1)

    if save and paths is not None:
        save_case_attributes(new_store, paths)
    if logger is not None and save:
        src_fmt = "excel" if Path(filename).suffix.lower() == ".xlsx" else "csv"
        logger.log_case_attributes_imported(
            project_name=new_store.project_name,
            source_format=src_fmt,
            case_count=len(imported_cases),
            attribute_names=[attr.name for attr in attr_by_col.values()],
            merged_case_count=merged_count,
        )

    return AttributeImportResult(
        store=new_store,
        errors=[],
        warnings=warnings,
        updated_case_count=len(imported_cases),
        merged_case_count=merged_count,
    )
