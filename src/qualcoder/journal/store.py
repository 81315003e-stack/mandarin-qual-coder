"""研究日誌（反思日誌）資料模型、JSONL 讀寫、篩選、決策連結與匯出模組（M7）。

設計原則：
- Braun & Clarke 反思性主題分析與 Charmaz 紮根理論皆強調研究者的持續反思；本模組為專案層級、按時間排序的研究日誌。
- 儲存於 `data/journal/<project>/entries.jsonl`。
- 預設完全不送給 AI，目前系統中沒有任何 AI 功能會讀取研究日誌。
- 支援 `#####`（含全形 `＃＃＃＃＃`）私人筆記區段：匯出 Markdown／Word 時預設排除私人筆記，審計軌跡報告永遠不含私人筆記。
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Sequence

from docx import Document as DocxDocument
from pydantic import BaseModel, Field, field_validator

from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import (
    STAGE_1_DEIDENTIFY,
    STAGE_2_METHOD_THEORY,
    STAGE_3_CODEBOOK,
    STAGE_4_SEMANTIC,
    STAGE_5_ANALYSIS,
    STAGE_CASES,
    DecisionLogger,
    DecisionRecord,
)
from qualcoder.privacy import format_text_for_export, strip_private_section

JOURNAL_SCHEMA_VERSION = "1.0"

DEFAULT_JOURNAL_TAGS: tuple[str, ...] = (
    "方法決策",
    "對資料的感受",
    "理論想法",
    "與指導教授討論",
    "編碼反思",
    "研究倫理",
)

JOURNAL_STAGE_OPTIONS: tuple[str, ...] = (
    "一般／跨階段",
    STAGE_1_DEIDENTIFY,
    STAGE_2_METHOD_THEORY,
    STAGE_3_CODEBOOK,
    STAGE_4_SEMANTIC,
    STAGE_5_ANALYSIS,
    STAGE_CASES,
)

# 決策紀錄中適合一鍵「為這個決定寫反思」的重大事件類型
NOTABLE_DECISION_ACTIONS: dict[str, str] = {
    "stage2_method_theory_confirm": "確認方法論與理論框架",
    "custom_card_created": "建立自訂卡片",
    "custom_card_cloned": "複製修改既有卡片",
    "custom_card_quality_gate_skipped": "略過卡片品質門檻",
    "framework_concepts_imported": "從框架卡帶入初始代碼",
    "code_created": "新增代碼",
    "code_renamed": "代碼改名",
    "code_deleted": "刪除代碼",
    "code_merged": "合併代碼",
    "decision_point_resolved": "決策點裁決（合併／拆分／上下層等）",
    "pilot_round_completed": "完成抽樣試編",
    "rule_suggestion_adopted": "採用規則修改建議",
    "semantic_candidate_accepted": "接受 AI 語意擴增候選",
    "semantic_candidate_rejected": "拒絕 AI 語意擴增候選",
    "memo_created": "建立分析備忘錄",
    "memo_finalized": "定稿分析備忘錄",
    "attribute_definition_created": "新增案例屬性定義",
    "attribute_definition_updated": "修改案例屬性定義",
    "case_attributes_imported": "匯入案例屬性",
}


class JournalEntry(BaseModel):
    """單筆研究日誌（反思日誌）條目。"""

    schema_version: str = JOURNAL_SCHEMA_VERSION
    entry_id: str = Field(default_factory=lambda: f"j_{uuid.uuid4().hex[:10]}")
    project_name: str = "default"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    title: str
    content: str
    tags: list[str] = Field(default_factory=list)
    stage: str = "一般／跨階段"
    linked_code_ids: list[str] = Field(default_factory=list)
    linked_segment_ids: list[str] = Field(default_factory=list)
    linked_decision_id: str | None = None
    linked_decision_summary: str = ""
    include_in_audit: bool = False

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("日誌標題不可為空")
        return cleaned

    @field_validator("tags", "linked_code_ids", "linked_segment_ids")
    @classmethod
    def _clean_list(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in v:
            s = str(item).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out


# ── JSONL 持久化（data/journal/<project>/entries.jsonl）──────────────────────


def journal_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    """回傳 `data/journal/<專案>/entries.jsonl` 路徑。"""
    return paths.journal_dir / safe_project_slug(project_name) / "entries.jsonl"


def load_journal_entries(
    paths: ProjectPaths,
    project_name: str = "default",
    *,
    newest_first: bool = True,
) -> list[JournalEntry]:
    """讀取專案所有研究日誌條目並依時間排序。"""
    p = journal_file_path(paths, project_name)
    if not p.exists():
        return []
    entries: list[JournalEntry] = []
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entries.append(JournalEntry.model_validate(json.loads(stripped)))
            except Exception:
                continue
    entries.sort(key=lambda e: e.created_at, reverse=newest_first)
    return entries


def save_journal_entries(
    entries: Sequence[JournalEntry],
    paths: ProjectPaths,
    project_name: str = "default",
) -> Path:
    """將研究日誌條目清單以時間遞增順序寫回 JSONL（供編輯／刪除使用）。"""
    out_path = journal_file_path(paths, project_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(entries, key=lambda e: e.created_at)
    with out_path.open("w", encoding="utf-8") as fh:
        for entry in ordered:
            fh.write(entry.model_dump_json() + "\n")
    return out_path


def create_journal_entry(
    *,
    paths: ProjectPaths,
    project_name: str = "default",
    title: str,
    content: str,
    tags: Sequence[str] | None = None,
    stage: str = "一般／跨階段",
    linked_code_ids: Sequence[str] | None = None,
    linked_segment_ids: Sequence[str] | None = None,
    linked_decision_id: str | None = None,
    linked_decision_summary: str = "",
    include_in_audit: bool = False,
    created_at: datetime | None = None,
    logger: DecisionLogger | None = None,
) -> JournalEntry:
    """新增一筆研究日誌條目並附加寫入 JSONL。"""
    now = created_at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    entry = JournalEntry(
        project_name=project_name,
        created_at=now,
        updated_at=now,
        title=title,
        content=content,
        tags=list(tags or ()),
        stage=stage or "一般／跨階段",
        linked_code_ids=list(linked_code_ids or ()),
        linked_segment_ids=list(linked_segment_ids or ()),
        linked_decision_id=linked_decision_id,
        linked_decision_summary=linked_decision_summary.strip(),
        include_in_audit=bool(include_in_audit),
    )
    out_path = journal_file_path(paths, project_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(entry.model_dump_json() + "\n")

    if logger is not None:
        logger.log_journal_entry_created(
            project_name=project_name,
            entry_id=entry.entry_id,
            tags=entry.tags,
            stage=entry.stage,
            linked_code_ids=entry.linked_code_ids,
            linked_decision_id=entry.linked_decision_id,
            include_in_audit=entry.include_in_audit,
        )
    return entry


def update_journal_entry(
    *,
    paths: ProjectPaths,
    project_name: str,
    entry_id: str,
    title: str | None = None,
    content: str | None = None,
    tags: Sequence[str] | None = None,
    stage: str | None = None,
    linked_code_ids: Sequence[str] | None = None,
    linked_segment_ids: Sequence[str] | None = None,
    include_in_audit: bool | None = None,
) -> JournalEntry:
    """更新指定 entry_id 的研究日誌條目並保存回 JSONL。"""
    entries = load_journal_entries(paths, project_name, newest_first=False)
    updated_entry: JournalEntry | None = None
    new_list: list[JournalEntry] = []

    for item in entries:
        if item.entry_id != entry_id:
            new_list.append(item)
            continue
        updates: dict[str, object] = {"updated_at": datetime.now(timezone.utc)}
        if title is not None:
            updates["title"] = title.strip()
        if content is not None:
            updates["content"] = content
        if tags is not None:
            updates["tags"] = list(tags)
        if stage is not None:
            updates["stage"] = stage
        if linked_code_ids is not None:
            updates["linked_code_ids"] = list(linked_code_ids)
        if linked_segment_ids is not None:
            updates["linked_segment_ids"] = list(linked_segment_ids)
        if include_in_audit is not None:
            updates["include_in_audit"] = bool(include_in_audit)
        updated_entry = JournalEntry.model_validate({**item.model_dump(), **updates})
        new_list.append(updated_entry)

    if updated_entry is None:
        raise KeyError(f"找不到研究日誌條目：{entry_id}")

    save_journal_entries(new_list, paths, project_name)
    return updated_entry


def delete_journal_entry(
    *,
    paths: ProjectPaths,
    project_name: str,
    entry_id: str,
) -> bool:
    """刪除指定 entry_id 的研究日誌條目；有刪除回傳 True，找不到回傳 False。"""
    entries = load_journal_entries(paths, project_name, newest_first=False)
    remaining = [e for e in entries if e.entry_id != entry_id]
    if len(remaining) == len(entries):
        return False
    save_journal_entries(remaining, paths, project_name)
    return True


# ── 篩選 ─────────────────────────────────────────────────────────────────────


def filter_journal_entries(
    entries: Sequence[JournalEntry],
    *,
    tags: Sequence[str] | None = None,
    stage: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    code_id: str | None = None,
    keyword: str | None = None,
) -> list[JournalEntry]:
    """依標籤、關卡、日期範圍、連結代碼或關鍵字篩選日誌條目。"""
    tag_set = {t.strip() for t in (tags or ()) if t and t.strip()}
    kw = (keyword or "").strip().lower()
    out: list[JournalEntry] = []

    for e in entries:
        if tag_set and not (set(e.tags) & tag_set):
            continue
        if stage and stage != "全部" and e.stage != stage:
            continue
        entry_date = e.created_at.date()
        if date_from is not None and entry_date < date_from:
            continue
        if date_to is not None and entry_date > date_to:
            continue
        if code_id and code_id not in e.linked_code_ids:
            continue
        if kw:
            haystack = f"{e.title}\n{e.content}\n{' '.join(e.tags)}\n{e.linked_decision_summary}".lower()
            if kw not in haystack:
                continue
        out.append(e)
    return out


# ── 從決策紀錄一鍵建立連結反思條目 ─────────────────────────────────────────────


def list_notable_decisions_for_reflection(
    records: Sequence[DecisionRecord],
    *,
    project_name: str | None = None,
) -> list[DecisionRecord]:
    """從決策紀錄篩選出適合撰寫研究反思的重大事件（由新到舊）。"""
    out: list[DecisionRecord] = []
    for rec in records:
        if rec.action not in NOTABLE_DECISION_ACTIONS:
            continue
        rec_proj = rec.content.get("project_name")
        if project_name and rec_proj and rec_proj != project_name:
            continue
        out.append(rec)
    out.sort(key=lambda r: r.timestamp, reverse=True)
    return out


def format_decision_reflection_summary(decision: DecisionRecord) -> str:
    """為單筆決策紀錄產生簡短的白話摘要，供日誌預先帶入。"""
    label = NOTABLE_DECISION_ACTIONS.get(decision.action, decision.action)
    c = decision.content
    parts: list[str] = [label]
    if c.get("code_name"):
        parts.append(f"代碼「{c['code_name']}」")
    elif c.get("code_ids"):
        parts.append(f"代碼 {', '.join(str(x) for x in c['code_ids'])}")
    if c.get("choice"):
        parts.append(f"選擇：{c['choice']}")
    if c.get("segment_id"):
        parts.append(f"段落 `{c['segment_id']}`")
    if c.get("method_card_name"):
        parts.append(f"方法論「{c['method_card_name']}」")
    if decision.reason.strip():
        parts.append(f"理由：{decision.reason.strip()[:80]}")
    return "｜".join(parts)


def create_journal_entry_from_decision(
    decision: DecisionRecord,
    *,
    paths: ProjectPaths,
    project_name: str = "default",
    title: str = "",
    content: str = "",
    extra_tags: Sequence[str] | None = None,
    include_in_audit: bool = False,
    logger: DecisionLogger | None = None,
) -> JournalEntry:
    """從決策紀錄中的重大事件一鍵建立預先連結的研究反思條目。"""
    summary = format_decision_reflection_summary(decision)
    action_label = NOTABLE_DECISION_ACTIONS.get(decision.action, decision.action)
    final_title = title.strip() or f"反思：{action_label}"

    code_ids: list[str] = []
    if decision.content.get("code_id"):
        code_ids.append(str(decision.content["code_id"]))
    for cid in decision.content.get("code_ids", []) or []:
        if str(cid) not in code_ids:
            code_ids.append(str(cid))

    seg_ids: list[str] = []
    if decision.content.get("segment_id"):
        seg_ids.append(str(decision.content["segment_id"]))

    default_body = (
        f"針對決策紀錄 `{decision.decision_id}`（{decision.timestamp.strftime('%Y-%m-%d %H:%M')} UTC）的反思：\n"
        f"- 原決定摘要：{summary}\n"
        "- 我的反思與後續考量："
    )
    final_content = content.strip() if content.strip() else default_body
    tags = ["方法決策", *(extra_tags or ())]

    return create_journal_entry(
        paths=paths,
        project_name=project_name,
        title=final_title,
        content=final_content,
        tags=tags,
        stage=decision.stage or "一般／跨階段",
        linked_code_ids=code_ids,
        linked_segment_ids=seg_ids,
        linked_decision_id=decision.decision_id,
        linked_decision_summary=summary,
        include_in_audit=include_in_audit,
        logger=logger,
    )


# ── 匯出 Markdown / Word (.docx) ──────────────────────────────────────────────


def export_journal_markdown(
    entries: Sequence[JournalEntry],
    *,
    project_name: str = "default",
    include_private: bool = False,
) -> str:
    """匯出研究日誌為 Markdown（預設不含 ##### 私人筆記，勾選 include_private=True 才含）。"""
    ordered = sorted(entries, key=lambda e: e.created_at)
    lines: list[str] = [
        f"# 研究日誌（反思日誌）— 專案：{project_name}",
        "",
        f"- **條目總數**：{len(ordered)} 筆",
        f"- **私人筆記（##### 之後）**：{'已包含' if include_private else '已排除（預設）'}",
        "- **隱私備註**：研究日誌預設不送給 AI。",
        "",
    ]
    if not ordered:
        lines.append("（目前尚無研究日誌條目。）")
        return "\n".join(lines).strip() + "\n"

    for idx, entry in enumerate(ordered, start=1):
        title_out = format_text_for_export(entry.title, include_private=include_private) or entry.entry_id
        body_out = format_text_for_export(entry.content, include_private=include_private).strip()
        ts = entry.created_at.strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"## {idx}. {title_out}")
        lines.append("")
        lines.append(f"- **時間**：{ts}｜**關卡**：{entry.stage}")
        lines.append(f"- **標籤**：{'、'.join(entry.tags) or '（無）'}")
        if entry.linked_code_ids:
            lines.append(f"- **連結代碼**：{', '.join(f'`{c}`' for c in entry.linked_code_ids)}")
        if entry.linked_segment_ids:
            lines.append(f"- **連結段落**：{', '.join(f'`{s}`' for s in entry.linked_segment_ids)}")
        if entry.linked_decision_id:
            dec_part = f"`{entry.linked_decision_id}`"
            if entry.linked_decision_summary:
                dec_part += f"（{strip_private_section(entry.linked_decision_summary)}）"
            lines.append(f"- **連結決策紀錄**：{dec_part}")
        lines.append(f"- **納入審計報告**：{'是（不含私人筆記）' if entry.include_in_audit else '否'}")
        lines.append("")
        if body_out:
            lines.append(body_out)
            lines.append("")
        else:
            lines.append("（本條目僅含私人筆記，已依匯出設定省略。）")
            lines.append("")

    return "\n".join(lines).strip() + "\n"


def export_journal_docx(
    entries: Sequence[JournalEntry],
    *,
    project_name: str = "default",
    include_private: bool = False,
) -> bytes:
    """匯出研究日誌為 Word（.docx）（預設不含 ##### 私人筆記，勾選 include_private=True 才含）。"""
    doc = DocxDocument()
    ordered = sorted(entries, key=lambda e: e.created_at)

    doc.add_heading(f"研究日誌（反思日誌）— {project_name}", level=1)
    doc.add_paragraph(
        f"條目總數：{len(ordered)} 筆｜私人筆記（##### 之後）：{'已包含' if include_private else '已排除（預設）'}",
        style="List Bullet",
    )

    if not ordered:
        doc.add_paragraph("（目前尚無研究日誌條目。）")
    else:
        for idx, entry in enumerate(ordered, start=1):
            title_out = format_text_for_export(entry.title, include_private=include_private) or entry.entry_id
            body_out = format_text_for_export(entry.content, include_private=include_private).strip()
            ts = entry.created_at.strftime("%Y-%m-%d %H:%M UTC")

            doc.add_heading(f"{idx}. {title_out}", level=2)
            doc.add_paragraph(f"時間：{ts}｜關卡：{entry.stage}｜標籤：{'、'.join(entry.tags) or '（無）'}", style="List Bullet")
            if entry.linked_code_ids:
                doc.add_paragraph(f"連結代碼：{', '.join(entry.linked_code_ids)}", style="List Bullet")
            if entry.linked_segment_ids:
                doc.add_paragraph(f"連結段落：{', '.join(entry.linked_segment_ids)}", style="List Bullet")
            if entry.linked_decision_id:
                doc.add_paragraph(
                    f"連結決策紀錄：{entry.linked_decision_id}（{strip_private_section(entry.linked_decision_summary)}）",
                    style="List Bullet",
                )
            doc.add_paragraph(body_out or "（本條目僅含私人筆記，已依匯出設定省略。）")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
