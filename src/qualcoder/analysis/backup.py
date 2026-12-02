"""⑤ 專案備份與還原模組（M6：一鍵匯出 zip 與還原到新專案）。

安全與隱私規範：
- 預設「不含」`data/private/`（去識別化對照表）、「不含」`data/logs/llm_debug/`、「不含」`.env` 金鑰檔。
- 若使用者明確開啟 `include_private_mapping=True`（介面須二次確認並顯示警示），才額外打包 `data/private/`。
- 還原時只能還原到**新專案名稱**（絕不覆蓋既有專案與既有檔案），並防範 Zip Slip 路徑穿越攻擊。
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger

BACKUP_SCHEMA_VERSION = "1.0"
BACKUP_MANIFEST_NAME = "backup_manifest.json"


class BackupManifest(BaseModel):
    schema_version: str = BACKUP_SCHEMA_VERSION
    project_name: str
    project_slug: str
    exported_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    includes_private_mapping: bool = False
    files: list[str] = Field(default_factory=list)


class RestoreSummary(BaseModel):
    source_project: str
    target_project: str
    target_slug: str
    restored_files: list[str] = Field(default_factory=list)
    skipped_existing_files: list[str] = Field(default_factory=list)
    includes_private_mapping: bool = False


def _add_file_if_exists(
    zf: zipfile.ZipFile,
    src_path: Path,
    arcname: str,
    recorded_files: list[str],
) -> None:
    if src_path.is_file():
        zf.write(src_path, arcname=arcname)
        recorded_files.append(arcname)


def _add_dir_files(
    zf: zipfile.ZipFile,
    src_dir: Path,
    arc_prefix: str,
    recorded_files: list[str],
    *,
    exclude_parts: set[str] | None = None,
) -> None:
    if not src_dir.exists():
        return
    excluded = exclude_parts or set()
    for p in sorted(src_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src_dir)
        if any(part in excluded for part in rel.parts):
            continue
        arcname = f"{arc_prefix}/{rel.as_posix()}"
        zf.write(p, arcname=arcname)
        recorded_files.append(arcname)


def export_project_backup_zip(
    paths: ProjectPaths,
    project_name: str = "default",
    *,
    include_private_mapping: bool = False,
    logger: DecisionLogger | None = None,
) -> tuple[bytes, BackupManifest]:
    """將專案所有分析資產打包成 zip。

    包含：
    - `data/project_state.json`
    - `data/codebook/<project>/`（編碼簿、人工標記、引導進度）
    - `data/semantic/<project>/`（語意擴增 runs）
    - `data/analysis/<project>/`（釘選引文、分析備忘錄、設定）
    - `data/processed/`（去識別化後文本）
    - `data/logs/decisions.jsonl` 與 `data/logs/llm_usage.jsonl`
    - `data/cards/`（自訂卡片）
    預設「絕不含」`data/private/`、`data/logs/llm_debug/` 與 `.env`。
    """
    slug = safe_project_slug(project_name)
    recorded_files: list[str] = []

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 專案狀態
        _add_file_if_exists(zf, paths.project_state_path, "data/project_state.json", recorded_files)

        # 編碼簿、人工標記、引導狀態
        _add_dir_files(zf, paths.codebook_dir / slug, f"data/codebook/{slug}", recorded_files)

        # 語意擴增 runs
        _add_dir_files(zf, paths.semantic_dir / slug, f"data/semantic/{slug}", recorded_files)

        # 分析設定、釘選引文、備忘錄
        _add_dir_files(zf, paths.analysis_dir / slug, f"data/analysis/{slug}", recorded_files)

        # 案例與屬性（M7）
        _add_dir_files(zf, paths.cases_dir / slug, f"data/cases/{slug}", recorded_files)

        # 研究日誌（M7）
        _add_dir_files(zf, paths.journal_dir / slug, f"data/journal/{slug}", recorded_files)

        # 去識別化後文本
        _add_dir_files(zf, paths.processed_dir, "data/processed", recorded_files)

        # 自訂卡片
        _add_dir_files(zf, paths.cards_dir, "data/cards", recorded_files)

        # 決策紀錄與用量紀錄（明確排除 llm_debug/）
        _add_file_if_exists(zf, paths.decision_log_path, "data/logs/decisions.jsonl", recorded_files)
        _add_file_if_exists(zf, paths.llm_usage_log_path, "data/logs/llm_usage.jsonl", recorded_files)

        # 僅在使用者二次確認勾選時，才額外包含去識別化對照表
        if include_private_mapping:
            _add_dir_files(zf, paths.private_dir, "data/private", recorded_files)

        manifest = BackupManifest(
            project_name=project_name,
            project_slug=slug,
            includes_private_mapping=bool(include_private_mapping),
            files=recorded_files,
        )
        zf.writestr(BACKUP_MANIFEST_NAME, manifest.model_dump_json(indent=2))

    if logger is not None:
        logger.log_project_backup_exported(
            project_name=project_name,
            include_private_mapping=include_private_mapping,
            file_count=len(recorded_files),
        )

    return buf.getvalue(), manifest


_ALLOWED_DATA_TOP_ENTRIES = frozenset(
    {
        "project_state.json",
        "codebook",
        "semantic",
        "analysis",
        "cases",
        "journal",
        "processed",
        "cards",
        "logs",
        "private",
    }
)


def _is_safe_zip_member(name: str) -> bool:
    """防範 Zip Slip 路徑穿越、反斜線、非 data/ 路徑與非法絕對路徑，並永遠禁止還原 .env 或 llm_debug。"""
    if not name or name.endswith("/") or "\\" in name or "\x00" in name:
        return False
    p = Path(name)
    if p.is_absolute() or p.drive or ".." in p.parts or "." in p.parts:
        return False
    if len(p.parts) < 2 or p.parts[0] != "data":
        return False
    if p.parts[1] not in _ALLOWED_DATA_TOP_ENTRIES:
        return False
    lower_parts = [part.lower() for part in p.parts]
    if any(part == ".env" or part.startswith(".env.") for part in lower_parts):
        return False
    if "llm_debug" in lower_parts:
        return False
    return True


def _rewrite_project_name_in_bytes(rel_path: str, raw: bytes, new_project_name: str) -> bytes:
    """還原至新專案名稱時，同步更新 YAML/JSON/JSONL 中的 project_name 欄位。"""
    try:
        if rel_path.endswith(".yaml") or rel_path.endswith(".yml"):
            parsed = yaml.safe_load(raw.decode("utf-8"))
            if isinstance(parsed, dict) and "project_name" in parsed:
                parsed["project_name"] = new_project_name
                return yaml.safe_dump(
                    parsed, allow_unicode=True, sort_keys=False, default_flow_style=False
                ).encode("utf-8")
        elif rel_path.endswith(".json"):
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict) and "project_name" in parsed:
                parsed["project_name"] = new_project_name
                return json.dumps(parsed, ensure_ascii=False, indent=2).encode("utf-8")
        elif rel_path.endswith(".jsonl"):
            lines = raw.decode("utf-8").splitlines()
            rewritten: list[str] = []
            changed = False
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                if isinstance(obj, dict) and "project_name" in obj:
                    obj["project_name"] = new_project_name
                    changed = True
                rewritten.append(json.dumps(obj, ensure_ascii=False))
            if changed:
                return ("\n".join(rewritten) + "\n").encode("utf-8")
    except Exception:
        return raw
    return raw


def restore_project_backup_zip(
    zip_bytes: bytes,
    paths: ProjectPaths,
    *,
    target_project_name: str,
    logger: DecisionLogger | None = None,
) -> RestoreSummary:
    """從備份 zip 還原至指定的新專案名稱（絕不覆蓋既有專案與既有檔案）。"""
    clean_target = target_project_name.strip()
    if not clean_target:
        raise ValueError("請輸入新的目標專案名稱。")

    target_slug = safe_project_slug(clean_target)
    # 檢查既有專案目錄是否存在 → 絕不覆蓋既有專案
    for check_dir in (
        paths.codebook_dir / target_slug,
        paths.semantic_dir / target_slug,
        paths.analysis_dir / target_slug,
        paths.cases_dir / target_slug,
        paths.journal_dir / target_slug,
    ):
        if check_dir.exists() and any(check_dir.iterdir()):
            raise FileExistsError(
                f"目標專案「{clean_target}」（目錄 `{target_slug}`）已存在，為避免覆蓋既有資料，請改用新的專案名稱。"
            )

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("上傳的檔案不是有效的 zip 備份檔。") from exc

    with zf:
        if BACKUP_MANIFEST_NAME not in zf.namelist():
            raise ValueError("此 zip 缺少 `backup_manifest.json`，不是由 qual-coder 匯出的專案備份檔。")

        manifest = BackupManifest.model_validate(
            json.loads(zf.read(BACKUP_MANIFEST_NAME).decode("utf-8"))
        )
        src_slug = manifest.project_slug.strip()
        if not src_slug or "/" in src_slug or "\\" in src_slug or ".." in src_slug:
            raise ValueError("備份檔中的 `project_slug` 格式不合法。")

        restored_files: list[str] = []
        skipped_files: list[str] = []

        project_prefixes = (
            (f"data/codebook/{src_slug}/", f"data/codebook/{target_slug}/"),
            (f"data/semantic/{src_slug}/", f"data/semantic/{target_slug}/"),
            (f"data/analysis/{src_slug}/", f"data/analysis/{target_slug}/"),
            (f"data/cases/{src_slug}/", f"data/cases/{target_slug}/"),
            (f"data/journal/{src_slug}/", f"data/journal/{target_slug}/"),
        )

        paths.ensure_dirs()
        base_resolved = paths.base_dir.resolve()
        data_resolved = paths.data_dir.resolve()

        for member in zf.namelist():
            if member == BACKUP_MANIFEST_NAME:
                continue
            if not _is_safe_zip_member(member):
                continue

            raw_data = zf.read(member)
            dest_rel = member
            remapped_project_file = False

            for old_pref, new_pref in project_prefixes:
                if member.startswith(old_pref):
                    dest_rel = new_pref + member[len(old_pref) :]
                    remapped_project_file = True
                    break

            # 共享紀錄檔若本機已存在則不覆蓋，改存於新專案分析目錄的 restored_meta/
            if member in (
                "data/project_state.json",
                "data/logs/decisions.jsonl",
                "data/logs/llm_usage.jsonl",
            ):
                direct_dest = (base_resolved / member).resolve()
                if direct_dest.exists():
                    dest_rel = f"data/analysis/{target_slug}/restored_meta/{Path(member).name}"

            dest_path = (base_resolved / dest_rel).resolve()
            # 嚴格檢查路徑留在 data/ 目錄之內（絕不可寫入專案程式碼或根目錄設定檔）
            try:
                dest_path.relative_to(data_resolved)
            except ValueError:
                continue

            if dest_path.exists():
                skipped_files.append(dest_rel)
                continue

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            payload = (
                _rewrite_project_name_in_bytes(dest_rel, raw_data, clean_target)
                if remapped_project_file
                else raw_data
            )
            dest_path.write_bytes(payload)
            restored_files.append(dest_rel)

    if logger is not None:
        logger.log_project_backup_restored(
            source_project=manifest.project_name,
            target_project=clean_target,
            restored_file_count=len(restored_files),
        )

    return RestoreSummary(
        source_project=manifest.project_name,
        target_project=clean_target,
        target_slug=target_slug,
        restored_files=restored_files,
        skipped_existing_files=skipped_files,
        includes_private_mapping=manifest.includes_private_mapping,
    )
