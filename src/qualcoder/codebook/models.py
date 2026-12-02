"""編碼簿資料模型（M3，Pydantic）。

對應規格 §3.2 步驟 3 與 M3 需求：
- Code：代碼卡完整欄位（id、name、definition、inclusion、exclusion、
  typical_examples、borderline_examples、parent_id、origin、rules、history）。
- CodeExample：以 segment_id ＋ 逐字引文保存，存檔時驗證引文確實逐字存在於該段落。
- Codebook：存於 data/codebook/<專案>/codebook.yaml，附 schema 版本號。
- ManualAnnotation / ManualAnnotationStore：人工標記（應該編此代碼 / 這是誤抓），
  與規則命中分開儲存。
- 演繹起點：將 ② 所選理論框架卡的概念轉為初始代碼草稿（只帶入概念 id、名稱、
  定義與 origin，rules 保持空白），交由使用者逐一確認。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from qualcoder.cards.schemas import FrameworkCard
from qualcoder.models import Document, Segment

CODEBOOK_SCHEMA_VERSION = "0.3"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_FRAMEWORK_ORIGIN_RE = re.compile(r"^framework:[^/\s]+/[^/\s]+$")


def _clean_terms(values: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


def _slugify_code_id(raw: str, fallback: str = "code") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw.strip()).strip("_-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}_{cleaned}" if cleaned else fallback
    return cleaned[:64]


class NormalizationOptions(BaseModel):
    """規則比對時的詞形變化與正規化選項。"""

    convert_simplified: bool = True
    normalize_fullwidth: bool = True
    fix_radicals: bool = True
    case_insensitive: bool = True


class RuleSpec(BaseModel):
    """單條規則積木（或專家手動編輯的 raw regex）。"""

    id: str = Field(default_factory=lambda: f"r_{uuid.uuid4().hex[:8]}")
    kind: Literal["any_of", "co_occur", "exclude", "raw"] = "any_of"
    terms: list[str] = Field(default_factory=list)
    co_terms: list[str] = Field(default_factory=list)
    co_distance: int = Field(default=20, ge=0, le=5000)
    exclude_terms: list[str] = Field(default_factory=list)
    exclude_distance: int = Field(default=30, ge=0, le=5000)
    normalization: NormalizationOptions = Field(default_factory=NormalizationOptions)
    is_raw: bool = False
    raw_pattern: str | None = None
    enabled: bool = True

    @field_validator("id")
    @classmethod
    def _check_rule_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("規則 ID 不可為空")
        return cleaned

    @field_validator("terms", "co_terms", "exclude_terms")
    @classmethod
    def _normalize_term_lists(cls, v: list[str]) -> list[str]:
        return _clean_terms(v)

    @model_validator(mode="after")
    def _sync_raw_flag(self) -> RuleSpec:
        if self.kind == "raw" and not self.is_raw:
            self.is_raw = True
        elif self.is_raw and self.kind != "raw":
            self.kind = "raw"
        return self


class CodeExample(BaseModel):
    """代碼的典型例子或邊界例子（必須逐字存在於指定 segment_id 的去識別化段落內）。"""

    segment_id: str
    document_id: str = ""
    quote: str
    note: str = ""

    @field_validator("segment_id")
    @classmethod
    def _check_segment_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("例子必須指定 segment_id")
        return cleaned

    @field_validator("quote")
    @classmethod
    def _check_quote(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("例子引文（quote）不可為空")
        return v


class CodeDiffEntry(BaseModel):
    """代碼單次修改的單一欄位差異。"""

    field: str
    before: Any = None
    after: Any = None
    summary: str = ""


class CodeHistoryEntry(BaseModel):
    """代碼建立與每次修改的歷程紀錄。"""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    action: str = "updated"
    changes: list[CodeDiffEntry] = Field(default_factory=list)
    reason: str = ""


class Code(BaseModel):
    """單一代碼卡（對應 SPEC §3.2 步驟 3 與 M3 資料模型）。"""

    id: str
    name: str
    definition: str = ""
    inclusion: str = ""
    exclusion: str = ""
    typical_examples: list[CodeExample] = Field(default_factory=list)
    borderline_examples: list[CodeExample] = Field(default_factory=list)
    parent_id: str | None = None
    origin: str = "inductive"
    # 向下相容保留欄位（deprecated）：供載入舊版 codebook.yaml 不報錯；新建代碼一律為空、UI 不顯示、匯出不輸出
    suggested_keywords: list[str] = Field(
        default_factory=list,
        exclude=True,
        deprecated="向下相容保留欄位；系統不再自動產生關鍵詞，新建代碼一律為空且不輸出。",
    )
    rules: list[RuleSpec] = Field(default_factory=list)
    history: list[CodeHistoryEntry] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("代碼 ID 不可為空")
        if not _SAFE_ID_RE.match(cleaned):
            raise ValueError("代碼 ID 僅能包含英文字母、數字、底線 (_) 與連字號 (-)，且須以英數開頭")
        return cleaned

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("代碼名稱不可為空")
        return cleaned

    @field_validator("parent_id")
    @classmethod
    def _check_parent_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None

    @field_validator("origin")
    @classmethod
    def _check_origin(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned == "inductive" or _FRAMEWORK_ORIGIN_RE.match(cleaned):
            return cleaned
        raise ValueError("origin 必須為 'inductive' 或 'framework:<卡片id>/<概念id>'")


class Codebook(BaseModel):
    """專案編碼簿（存於 data/codebook/<專案>/codebook.yaml）。"""

    schema_version: str = CODEBOOK_SCHEMA_VERSION
    project_name: str = "default"
    method_card_id: str | None = None
    method_card_name: str | None = None
    framework_card_ids: list[str] = Field(default_factory=list)
    framework_card_names: list[str] = Field(default_factory=list)
    selected_document_ids: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    codes: list[Code] = Field(default_factory=list)

    @field_validator("project_name")
    @classmethod
    def _check_project_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("專案名稱不可為空")
        return cleaned

    @model_validator(mode="after")
    def _validate_codes_and_hierarchy(self) -> Codebook:
        by_id: dict[str, Code] = {}
        for code in self.codes:
            if code.id in by_id:
                raise ValueError(f"編碼簿中存在重複的代碼 ID：{code.id}")
            by_id[code.id] = code

        for code in self.codes:
            if code.parent_id is None:
                continue
            if code.parent_id == code.id:
                raise ValueError(f"代碼「{code.id}」的 parent_id 不能指向自己")
            if code.parent_id not in by_id:
                raise ValueError(f"代碼「{code.id}」的 parent_id「{code.parent_id}」不存在於編碼簿中")

        # 檢查階層循環
        for code in self.codes:
            visited: set[str] = {code.id}
            cur = code.parent_id
            while cur is not None:
                if cur in visited:
                    raise ValueError(f"代碼階層出現循環參照：{code.id}")
                visited.add(cur)
                cur = by_id[cur].parent_id

        return self

    def get_code(self, code_id: str) -> Code:
        for code in self.codes:
            if code.id == code_id:
                return code
        raise KeyError(f"找不到代碼：{code_id}")


class ManualAnnotation(BaseModel):
    """使用者針對單一段落對特定代碼的手動標記（與規則命中分開儲存）。"""

    code_id: str
    document_id: str = ""
    segment_id: str
    label: Literal["should_code", "false_positive"]
    source: Literal["manual", "llm_accepted"] = "manual"
    note: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ManualAnnotationStore(BaseModel):
    """本機獨立保存的人工標記集合（與規則命中分離）。"""

    schema_version: str = CODEBOOK_SCHEMA_VERSION
    project_name: str = "default"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    annotations: list[ManualAnnotation] = Field(default_factory=list)


class ExampleValidationIssue(BaseModel):
    """例子引文驗證失敗的明細項目。"""

    code_id: str
    code_name: str
    example_kind: Literal["typical", "borderline"]
    example_index: int
    segment_id: str
    quote: str
    message: str


def build_segments_index(documents: list[Document]) -> dict[str, Segment]:
    """由多份去識別化文件建立 segment_id -> Segment 索引。"""
    index: dict[str, Segment] = {}
    for doc in documents:
        for seg in doc.segments:
            index[seg.segment_id] = seg
    return index


def validate_example_quote(
    example: CodeExample,
    segments_by_id: dict[str, Segment],
) -> str | None:
    """驗證單筆例子引文是否逐字存在於指定的 segment_id 段落。通過回傳 None，否則回傳錯誤訊息。"""
    seg = segments_by_id.get(example.segment_id)
    if seg is None:
        return f"找不到指定段落 segment_id「{example.segment_id}」，請確認該去識別化文件已納入。"
    if example.quote not in seg.text:
        return (
            f"段落「{example.segment_id}」中找不到完全一致的逐字引文「{example.quote[:40]}」，"
            "請直接從去識別化段落原文複製，勿修改字元。"
        )
    return None


def validate_codebook_examples(
    codebook: Codebook,
    segments_by_id: dict[str, Segment],
) -> list[ExampleValidationIssue]:
    """檢查編碼簿內所有代碼的典型與邊界例子引文，回傳所有不符合的驗證錯誤清單。"""
    issues: list[ExampleValidationIssue] = []
    for code in codebook.codes:
        for kind, examples in (
            ("typical", code.typical_examples),
            ("borderline", code.borderline_examples),
        ):
            for idx, ex in enumerate(examples):
                err = validate_example_quote(ex, segments_by_id)
                if err is not None:
                    issues.append(
                        ExampleValidationIssue(
                            code_id=code.id,
                            code_name=code.name,
                            example_kind=kind,  # type: ignore[arg-type]
                            example_index=idx,
                            segment_id=ex.segment_id,
                            quote=ex.quote,
                            message=f"代碼「{code.name}」（{code.id}）的"
                            f"{'典型' if kind == 'typical' else '邊界'}例子 #{idx + 1}：{err}",
                        )
                    )
    return issues


_CODE_TRACKED_FIELDS: tuple[tuple[str, str], ...] = (
    ("name", "名稱"),
    ("definition", "定義"),
    ("inclusion", "納入條件"),
    ("exclusion", "排除條件"),
    ("parent_id", "上層代碼"),
    ("typical_examples", "典型例子"),
    ("borderline_examples", "邊界例子"),
    ("rules", "規則積木"),
)


def compute_code_diff(before: Code, after: Code) -> list[CodeDiffEntry]:
    """計算代碼修改前後的欄位差異。"""
    before_dump = before.model_dump(mode="json", exclude={"history"})
    after_dump = after.model_dump(mode="json", exclude={"history"})
    diffs: list[CodeDiffEntry] = []

    for field_name, label in _CODE_TRACKED_FIELDS:
        old_val = before_dump.get(field_name)
        new_val = after_dump.get(field_name)
        if old_val == new_val:
            continue
        if field_name == "name":
            summary = f"改名：{old_val} → {new_val}"
        elif field_name == "rules":
            summary = f"變更規則（{len(old_val)} 條 → {len(new_val)} 條）"
        elif field_name in ("typical_examples", "borderline_examples"):
            summary = f"更新{label}（{len(old_val)} 筆 → {len(new_val)} 筆）"
        else:
            summary = f"修改{label}"
        diffs.append(
            CodeDiffEntry(
                field=field_name,
                before=old_val,
                after=new_val,
                summary=summary,
            )
        )
    return diffs


def create_code_with_history(
    code: Code,
    *,
    reason: str = "",
    action: str = "created",
) -> Code:
    """為新建立的代碼附加初始歷程紀錄。"""
    entry = CodeHistoryEntry(
        action=action,
        changes=[
            CodeDiffEntry(
                field="code",
                before=None,
                after={"id": code.id, "name": code.name, "origin": code.origin},
                summary=f"建立代碼「{code.name}」（來源：{code.origin}）",
            )
        ],
        reason=reason.strip(),
    )
    return code.model_copy(update={"history": [*code.history, entry]})


def update_code_with_history(
    before: Code,
    after: Code,
    *,
    reason: str = "",
) -> tuple[Code, list[CodeDiffEntry]]:
    """更新代碼並在有實質變動時自動附加歷程紀錄。"""
    diffs = compute_code_diff(before, after)
    if not diffs:
        return before, []

    changed_fields = {d.field for d in diffs}
    if changed_fields == {"name"}:
        action = "renamed"
    elif changed_fields == {"rules"}:
        action = "rules_updated"
    else:
        action = "updated"

    entry = CodeHistoryEntry(
        action=action,
        changes=diffs,
        reason=reason.strip(),
    )
    updated = after.model_copy(update={"history": [*before.history, entry]})
    return updated, diffs


def draft_codes_from_framework_card(
    card: FrameworkCard,
    *,
    existing_ids: set[str] | None = None,
) -> list[Code]:
    """把單張理論框架卡的概念轉成初始代碼草稿。

    - 只帶入概念 id、名稱、定義與 `origin`（`framework:<卡片id>/<概念id>`）。
    - `rules` 保持空白（不自動啟用，要用哪些字詞比對由研究者自行決定）。
    """
    used_ids: set[str] = set(existing_ids or set())
    drafts: list[Code] = []

    for construct in card.constructs:
        base_id = _slugify_code_id(construct.id, fallback="concept")
        candidate_id = base_id
        if candidate_id in used_ids:
            candidate_id = _slugify_code_id(f"{card.id}_{construct.id}", fallback="concept")
        suffix = 2
        while candidate_id in used_ids:
            candidate_id = _slugify_code_id(f"{base_id}_{suffix}", fallback="concept")
            suffix += 1
        used_ids.add(candidate_id)

        draft = Code(
            id=candidate_id,
            name=construct.name,
            definition=construct.definition,
            origin=f"framework:{card.id}/{construct.id}",
            rules=[],
        )
        drafts.append(draft)
    return drafts


def draft_codes_from_framework_cards(
    cards: list[FrameworkCard],
    *,
    existing_ids: set[str] | None = None,
) -> list[Code]:
    """批次把多張框架卡的概念轉為初始代碼草稿（自動避免 ID 碰撞）。"""
    used = set(existing_ids or set())
    all_drafts: list[Code] = []
    for card in cards:
        card_drafts = draft_codes_from_framework_card(card, existing_ids=used)
        for code in card_drafts:
            used.add(code.id)
        all_drafts.extend(card_drafts)
    return all_drafts


def ordered_codes_hierarchy(codes: list[Code]) -> list[tuple[Code, int]]:
    """依階層樹狀順序回傳 (Code, depth) 清單，方便介面縮排顯示與匯出。"""
    by_id = {c.id: c for c in codes}
    children: dict[str | None, list[Code]] = {}
    for code in codes:
        parent = code.parent_id if code.parent_id in by_id else None
        children.setdefault(parent, []).append(code)

    ordered: list[tuple[Code, int]] = []
    visited: set[str] = set()

    def _visit(parent_id: str | None, depth: int) -> None:
        for child in children.get(parent_id, []):
            if child.id in visited:
                continue
            visited.add(child.id)
            ordered.append((child, depth))
            _visit(child.id, depth + 1)

    _visit(None, 0)
    # 防禦性處理（理論上模型驗證已保證無孤立循環）
    for code in codes:
        if code.id not in visited:
            ordered.append((code, 0))
    return ordered


def code_hierarchy_path(code: Code, codes_by_id: dict[str, Code]) -> str:
    """回傳代碼的完整階層路徑字串（例如 `資本 > 文化資本`）。"""
    parts: list[str] = [code.name]
    visited: set[str] = {code.id}
    cur = code.parent_id
    while cur and cur in codes_by_id and cur not in visited:
        visited.add(cur)
        parent = codes_by_id[cur]
        parts.append(parent.name)
        cur = parent.parent_id
    return " > ".join(reversed(parts))


def descendant_code_ids(code_id: str, codes: list[Code]) -> set[str]:
    """回傳指定代碼底下所有子孫代碼 ID（用於避免設定 parent_id 時產生循環）。"""
    children: dict[str, list[str]] = {}
    for c in codes:
        if c.parent_id:
            children.setdefault(c.parent_id, []).append(c.id)

    result: set[str] = set()
    stack = list(children.get(code_id, []))
    while stack:
        cid = stack.pop()
        if cid not in result:
            result.add(cid)
            stack.extend(children.get(cid, []))
    return result
