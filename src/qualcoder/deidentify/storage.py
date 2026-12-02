"""本機去識別化輸出與替換對照表儲存模組。

替換對照表一律儲存於 data/private/<document_id>.mapping.json，
並由 .gitignore 排除，避免敏感資料進入版本控制。
"""

from __future__ import annotations

import re
from pathlib import Path

from qualcoder.config import ProjectPaths
from qualcoder.deidentify.engine import DeidentificationResult, MappingTable
from qualcoder.models import Document


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", name).strip("_") or "document"


def save_mapping_table(mapping_table: MappingTable, paths: ProjectPaths) -> Path:
    """將替換對照表儲存至本機 data/private/。"""
    paths.ensure_dirs()
    filename = f"{_safe_filename(mapping_table.document_id)}.mapping.json"
    out_path = paths.private_dir / filename
    out_path.write_text(
        mapping_table.model_dump_json(indent=2),
        encoding="utf-8",
    )
    return out_path


def load_mapping_table(path: Path | str) -> MappingTable:
    """讀取本機替換對照表。"""
    content = Path(path).read_text(encoding="utf-8")
    return MappingTable.model_validate_json(content)


def save_deidentified_document(document: Document, paths: ProjectPaths) -> tuple[Path, Path]:
    """將確認後的去識別化文件存為 JSON 快照與純文字閱讀版於 data/processed/。"""
    paths.ensure_dirs()
    stem = _safe_filename(document.document_id)
    json_path = paths.processed_dir / f"{stem}.deidentified.json"
    txt_path = paths.processed_dir / f"{stem}.deidentified.txt"

    json_path.write_text(document.model_dump_json(indent=2), encoding="utf-8")
    txt_path.write_text(format_deidentified_text(document), encoding="utf-8")
    return json_path, txt_path


def load_deidentified_document(path: Path | str) -> Document:
    """讀取已儲存的去識別化 Document JSON。"""
    return Document.model_validate_json(Path(path).read_text(encoding="utf-8"))


def save_deidentification_outputs(
    result: DeidentificationResult,
    paths: ProjectPaths,
) -> dict[str, Path]:
    """同時儲存去識別化輸出（data/processed/）與替換對照表（data/private/）。"""
    mapping_path = save_mapping_table(result.mapping_table, paths)
    json_path, txt_path = save_deidentified_document(result.deidentified_document, paths)
    return {
        "mapping_path": mapping_path,
        "document_json_path": json_path,
        "document_txt_path": txt_path,
    }


def format_deidentified_text(document: Document) -> str:
    """將去識別化 Document 格式化為易讀純文字版本。"""
    lines: list[str] = []
    for seg in document.segments:
        header_parts: list[str] = []
        if seg.timestamp:
            header_parts.append(f"[{seg.timestamp}]")
        if seg.item_id:
            if seg.parent_id:
                header_parts.append(f"({seg.item_id} 回覆 {seg.parent_id})")
            else:
                header_parts.append(f"({seg.item_id})")
        if seg.speaker:
            header_parts.append(f"{seg.speaker}：")
        prefix = " ".join(header_parts)
        if prefix and not prefix.endswith("："):
            prefix += " "
        lines.append(f"{prefix}{seg.text}")
    return "\n\n".join(lines) + ("\n" if lines else "")


def export_mapping_summary_rows(mapping_table: MappingTable) -> list[dict[str, str | int]]:
    """產生可供表格預覽的對照表摘要列。"""
    counts: dict[str, int] = {}
    for occ in mapping_table.occurrences:
        counts[occ.replacement] = counts.get(occ.replacement, 0) + 1

    rows: list[dict[str, str | int]] = []
    for placeholder, original in mapping_table.placeholder_to_original.items():
        variants = mapping_table.placeholder_to_variants.get(placeholder, [original])
        cat = mapping_table.placeholder_categories.get(placeholder)
        rows.append(
            {
                "代號": placeholder,
                "類別": cat.value if cat else "",
                "代表原文": original,
                "涵蓋原文寫法": " / ".join(variants),
                "替換次數": counts.get(placeholder, 0),
            }
        )
    return rows
