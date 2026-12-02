"""編碼簿與人工標記的本機 YAML 讀寫與去識別化文件列舉。

- 編碼簿固定存於 `data/codebook/<專案>/codebook.yaml`（附 schema 版本號）。
- 人工標記獨立存於 `data/codebook/<專案>/manual_annotations.yaml`，與規則命中分離。
- 存檔時若提供去識別化段落索引，會強制驗證所有典型與邊界例子引文逐字存在於對應段落。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import yaml
from pydantic import ValidationError

from qualcoder.codebook.models import (
    CODEBOOK_SCHEMA_VERSION,
    Codebook,
    ExampleValidationIssue,
    ManualAnnotationStore,
    validate_codebook_examples,
)
from qualcoder.config import ProjectPaths
from qualcoder.deidentify.storage import load_deidentified_document
from qualcoder.models import Document, Segment

MAX_CODEBOOK_YAML_BYTES = 2_000_000


class CodebookLoadError(ValueError):
    """編碼簿 YAML 解析或 Schema 驗證失敗。"""


class CodebookValidationError(ValueError):
    """編碼簿存檔前驗證失敗（例如例子引文未逐字存在於指定段落）。"""

    def __init__(self, message: str, issues: list[ExampleValidationIssue] | None = None) -> None:
        super().__init__(message)
        self.issues = issues or []


def safe_project_slug(project_name: str) -> str:
    """將專案名稱轉為安全的目錄名稱。"""
    slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", project_name.strip()).strip("_")
    return slug or "default"


def codebook_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    """回傳 `data/codebook/<專案>/codebook.yaml` 路徑。"""
    return paths.codebook_dir / safe_project_slug(project_name) / "codebook.yaml"


def annotations_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    """回傳 `data/codebook/<專案>/manual_annotations.yaml` 路徑。"""
    return paths.codebook_dir / safe_project_slug(project_name) / "manual_annotations.yaml"


def list_codebook_projects(paths: ProjectPaths) -> list[str]:
    """列出本機 `data/codebook/` 下已建立的專案目錄名稱。"""
    if not paths.codebook_dir.exists():
        return []
    projects: list[str] = []
    for child in sorted(paths.codebook_dir.iterdir(), key=lambda p: p.name):
        if child.is_dir() and (child / "codebook.yaml").exists():
            projects.append(child.name)
    return projects


def list_deidentified_documents(processed_dir: Path | str) -> list[tuple[Path, Document]]:
    """讀取 `data/processed/` 下所有由 ① 確認產出的去識別化文件（`*.deidentified.json`）。"""
    root = Path(processed_dir)
    if not root.exists():
        return []
    results: list[tuple[Path, Document]] = []
    for path in sorted(root.glob("*.deidentified.json"), key=lambda p: p.name):
        try:
            doc = load_deidentified_document(path)
        except Exception:
            continue
        results.append((path, doc))
    return results


def dump_codebook_yaml(codebook: Codebook) -> str:
    """將編碼簿序列化為人類可讀、可重新匯入的 UTF-8 YAML 字串。"""
    payload = codebook.model_dump(mode="json")
    header = (
        f"# qual-coder 編碼簿（Codebook）\n"
        f"# schema_version: {codebook.schema_version}\n"
    )
    body = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return header + body


def parse_codebook_yaml(data: bytes | str) -> Codebook:
    """解析並驗證編碼簿 YAML（使用 yaml.safe_load 確保安全）。"""
    raw_bytes = data.encode("utf-8") if isinstance(data, str) else data
    if len(raw_bytes) > MAX_CODEBOOK_YAML_BYTES:
        raise CodebookLoadError("編碼簿 YAML 檔案過大（超過 2 MB）。")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CodebookLoadError("編碼簿檔案不是有效的 UTF-8 編碼。") from exc
    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CodebookLoadError(f"YAML 格式解析失敗：{exc}") from exc
    if not isinstance(payload, dict):
        raise CodebookLoadError("編碼簿 YAML 根節點必須為鍵值對應表（mapping）。")
    if "schema_version" not in payload:
        raise CodebookLoadError("編碼簿 YAML 缺少 schema_version 欄位。")
    try:
        return Codebook.model_validate(payload)
    except ValidationError as exc:
        raise CodebookLoadError(f"編碼簿格式驗證失敗：{exc}") from exc


def save_codebook(
    codebook: Codebook,
    path: Path | str,
    *,
    segments_by_id: dict[str, Segment] | None = None,
) -> Path:
    """驗證並儲存編碼簿至指定 YAML 路徑（自動更新 updated_at 並建立父目錄）。"""
    if segments_by_id is not None:
        issues = validate_codebook_examples(codebook, segments_by_id)
        if issues:
            summary = "\n".join(f"- {it.message}" for it in issues)
            raise CodebookValidationError(
                f"例子引文驗證未通過，無法儲存編碼簿：\n{summary}",
                issues=issues,
            )

    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = codebook.model_copy(
        update={
            "schema_version": codebook.schema_version or CODEBOOK_SCHEMA_VERSION,
            "updated_at": datetime.now(timezone.utc),
        }
    )
    out_path.write_text(dump_codebook_yaml(updated), encoding="utf-8")
    return out_path


def load_codebook(path: Path | str) -> Codebook:
    """從本機路徑讀取並驗證編碼簿 YAML。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到編碼簿檔案：{p}")
    return parse_codebook_yaml(p.read_bytes())


def save_manual_annotations(store: ManualAnnotationStore, path: Path | str) -> Path:
    """將人工標記獨立存為 YAML 檔案。"""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = store.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    payload = updated.model_dump(mode="json")
    text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    out_path.write_text(text, encoding="utf-8")
    return out_path


def load_manual_annotations(
    path: Path | str,
    *,
    project_name: str = "default",
) -> ManualAnnotationStore:
    """讀取本機人工標記檔；若檔案尚不存在則回傳空白集合。"""
    p = Path(path)
    if not p.exists():
        return ManualAnnotationStore(project_name=project_name)
    try:
        payload = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CodebookLoadError(f"人工標記 YAML 解析失敗：{exc}") from exc
    if not isinstance(payload, dict):
        raise CodebookLoadError("人工標記檔格式錯誤。")
    try:
        return ManualAnnotationStore.model_validate(payload)
    except ValidationError as exc:
        raise CodebookLoadError(f"人工標記 Schema 驗證失敗：{exc}") from exc
