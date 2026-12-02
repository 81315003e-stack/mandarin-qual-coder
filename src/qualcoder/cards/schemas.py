"""卡片庫 Pydantic Schema、品質門檻檢查與卡片差異比對。

對應規格 §2.1、§2.2、§2.4、§8：
- 方法論卡（MethodCard）：規範分析流程、分析單位、階段與 AI 角色、品質判準與誤區。
- 理論框架卡（FrameworkCard）：規範既有理論的概念、定義、概念判讀說明（indicators）與概念關係。
- 品質門檻：自訂卡片若缺少出處或概念缺少定義，會標黃警示且不可直接進入下一關（除非使用者明確略過並寫入決策紀錄）。
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

DRAFT_REVIEW_STATUS = "draft-needs-expert-review"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _validate_card_id(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("卡片 ID 不可為空")
    if not _SAFE_ID_RE.match(cleaned):
        raise ValueError("卡片 ID 僅能包含英文字母、數字、底線 (_) 與連字號 (-)，且需以英數開頭")
    return cleaned


def _validate_non_empty_text(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label}不可為空")
    return cleaned


class CardDiffEntry(BaseModel):
    """複製並修改現有卡片時的單筆欄位差異紀錄。"""

    field: str
    change_type: Literal["modified", "added", "removed"] = "modified"
    before: Any = None
    after: Any = None
    summary: str = ""


class MethodStage(BaseModel):
    """方法論卡的單一分析階段（含 AI 角色規範）。"""

    id: str
    name: str
    description: str = ""
    ai_role: str

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_non_empty_text(v, "階段 ID")

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _validate_non_empty_text(v, "階段名稱")

    @field_validator("ai_role")
    @classmethod
    def _check_ai_role(cls, v: str) -> str:
        return _validate_non_empty_text(v, "階段 AI 角色")


class MethodCard(BaseModel):
    """方法論卡（Method Card），決定質性分析的流程與判準。"""

    id: str
    name: str
    lineage: str
    epistemology: str
    logic: str
    fits_questions: list[str] = Field(default_factory=list)
    fits_data: list[str] = Field(default_factory=list)
    not_suitable_for: list[str] = Field(default_factory=list)
    unit_of_analysis: list[str] = Field(default_factory=list)
    stages: list[MethodStage] = Field(min_length=1)
    code_levels: list[str] = Field(default_factory=list)
    memo_prompts: list[str] = Field(default_factory=list)
    quality_criteria: list[str] = Field(default_factory=list)
    pitfalls: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    review_status: str = DRAFT_REVIEW_STATUS

    # 來源與衍生追蹤欄位（供自訂／複製卡片 C 入口使用）
    source_type: Literal["builtin", "custom"] = "builtin"
    based_on: str | None = None
    modification_reason: str = ""
    modifications: list[CardDiffEntry] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_card_id(v)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _validate_non_empty_text(v, "方法論名稱")

    @field_validator("lineage", "epistemology", "logic")
    @classmethod
    def _check_core_strings(cls, v: str) -> str:
        return _validate_non_empty_text(v, "核心描述欄位")


class FrameworkConstruct(BaseModel):
    """理論框架卡中的單一核心概念（Construct）。"""

    id: str
    name: str
    definition: str = ""
    indicators: list[str] = Field(default_factory=list)
    phase: str | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_non_empty_text(v, "概念 ID")

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _validate_non_empty_text(v, "概念名稱")


class FrameworkCard(BaseModel):
    """理論框架卡（Framework Card），提供演繹或混合分析的概念與關係。"""

    id: str
    name: str
    discipline: str
    core_formula: str | None = None
    summary: str = ""
    constructs: list[FrameworkConstruct] = Field(default_factory=list)
    relations: list[str] = Field(default_factory=list)
    pitfalls: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    review_status: str = DRAFT_REVIEW_STATUS

    # 來源與衍生追蹤欄位（供自訂／複製卡片 B、C 入口使用）
    source_type: Literal["builtin", "custom"] = "builtin"
    based_on: str | None = None
    modification_reason: str = ""
    modifications: list[CardDiffEntry] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _validate_card_id(v)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        return _validate_non_empty_text(v, "框架名稱")

    @field_validator("discipline")
    @classmethod
    def _check_discipline(cls, v: str) -> str:
        return _validate_non_empty_text(v, "學科領域")


class QualityIssue(BaseModel):
    """品質門檻偵測到的單一缺漏項目（會標黃並阻擋進入下一關，除非略過）。"""

    code: str
    field: str
    message: str
    construct_id: str | None = None
    construct_name: str | None = None


class QualityCheckResult(BaseModel):
    """單張卡片的品質門檻檢查結果。"""

    card_id: str
    card_name: str
    passed: bool
    blocking_issues: list[QualityIssue] = Field(default_factory=list)
    advisory_notes: list[str] = Field(default_factory=list)


def evaluate_card_quality(card: MethodCard | FrameworkCard) -> QualityCheckResult:
    """檢查卡片是否符合 SPEC §2.4 的品質門檻。

    規則：
    - 卡片必須至少有一筆非空白出處（references）。
    - 若為理論框架卡：必須至少有一個概念，且每一個概念皆須有非空白定義（definition）。
    - 概念若缺少概念判讀說明（indicators），列入建議提示（advisory_notes），不阻擋進入下一關。
    """
    blocking: list[QualityIssue] = []
    advisory: list[str] = []

    valid_refs = [r.strip() for r in card.references if r.strip()]
    if not valid_refs:
        blocking.append(
            QualityIssue(
                code="missing_references",
                field="references",
                message="缺少文獻出處（references）：請至少補上一筆理論或方法來源出處。",
            )
        )

    if isinstance(card, FrameworkCard):
        if not card.constructs:
            blocking.append(
                QualityIssue(
                    code="missing_constructs",
                    field="constructs",
                    message="框架卡尚未定義任何核心概念（constructs）。",
                )
            )
        else:
            for c in card.constructs:
                if not c.definition.strip():
                    blocking.append(
                        QualityIssue(
                            code="missing_construct_definition",
                            field=f"constructs.{c.id}.definition",
                            construct_id=c.id,
                            construct_name=c.name,
                            message=f"概念「{c.name}」（{c.id}）缺少定義（definition）。",
                        )
                    )
                valid_ind = [i.strip() for i in c.indicators if i.strip()]
                if not valid_ind:
                    advisory.append(
                        f"概念「{c.name}」（{c.id}）尚未填寫概念判讀說明（indicators，供研究者參考，系統不會拿來比對），可視需要補充。"
                    )

    return QualityCheckResult(
        card_id=card.id,
        card_name=card.name,
        passed=len(blocking) == 0,
        blocking_issues=blocking,
        advisory_notes=advisory,
    )


_TRACKING_FIELDS = {"source_type", "based_on", "modification_reason", "modifications"}


def _diff_string_list(field: str, before: list[str], after: list[str]) -> list[CardDiffEntry]:
    if before == after:
        return []
    added = [x for x in after if x not in before]
    removed = [x for x in before if x not in after]
    parts: list[str] = []
    if added:
        parts.append(f"新增 {len(added)} 項")
    if removed:
        parts.append(f"移除 {len(removed)} 項")
    if not parts:
        parts.append("調整順序")
    return [
        CardDiffEntry(
            field=field,
            change_type="modified",
            before=before,
            after=after,
            summary="、".join(parts),
        )
    ]


def compute_card_diff(
    original: MethodCard | FrameworkCard,
    modified: MethodCard | FrameworkCard,
) -> list[CardDiffEntry]:
    """比對兩張同類型卡片的內容差異，回傳結構化差異清單（用於入口 C 複製修改追蹤）。"""
    if type(original) is not type(modified):
        raise TypeError("只能比對相同類型的卡片（MethodCard 與 MethodCard，或 FrameworkCard 與 FrameworkCard）")

    diffs: list[CardDiffEntry] = []
    orig_data = original.model_dump(exclude=_TRACKING_FIELDS)
    mod_data = modified.model_dump(exclude=_TRACKING_FIELDS)

    for field_name, orig_val in orig_data.items():
        mod_val = mod_data[field_name]
        if orig_val == mod_val:
            continue

        if field_name == "stages" and isinstance(original, MethodCard) and isinstance(modified, MethodCard):
            orig_map = {s.id: s for s in original.stages}
            mod_map = {s.id: s for s in modified.stages}
            for sid, s_obj in orig_map.items():
                if sid not in mod_map:
                    diffs.append(
                        CardDiffEntry(
                            field=f"stages.{sid}",
                            change_type="removed",
                            before=s_obj.model_dump(),
                            after=None,
                            summary=f"移除分析階段「{s_obj.name}」（{sid}）",
                        )
                    )
                elif s_obj.model_dump() != mod_map[sid].model_dump():
                    diffs.append(
                        CardDiffEntry(
                            field=f"stages.{sid}",
                            change_type="modified",
                            before=s_obj.model_dump(),
                            after=mod_map[sid].model_dump(),
                            summary=f"修改分析階段「{mod_map[sid].name}」（{sid}）",
                        )
                    )
            for sid, s_obj in mod_map.items():
                if sid not in orig_map:
                    diffs.append(
                        CardDiffEntry(
                            field=f"stages.{sid}",
                            change_type="added",
                            before=None,
                            after=s_obj.model_dump(),
                            summary=f"新增分析階段「{s_obj.name}」（{sid}）",
                        )
                    )
            # 若僅順序改變
            if [s.id for s in original.stages] != [s.id for s in modified.stages] and not any(
                d.field.startswith("stages.") for d in diffs
            ):
                diffs.append(
                    CardDiffEntry(
                        field="stages",
                        change_type="modified",
                        before=[s.id for s in original.stages],
                        after=[s.id for s in modified.stages],
                        summary="調整分析階段順序",
                    )
                )
        elif (
            field_name == "constructs"
            and isinstance(original, FrameworkCard)
            and isinstance(modified, FrameworkCard)
        ):
            orig_map = {c.id: c for c in original.constructs}
            mod_map = {c.id: c for c in modified.constructs}
            for cid, c_obj in orig_map.items():
                if cid not in mod_map:
                    diffs.append(
                        CardDiffEntry(
                            field=f"constructs.{cid}",
                            change_type="removed",
                            before=c_obj.model_dump(),
                            after=None,
                            summary=f"移除概念「{c_obj.name}」（{cid}）",
                        )
                    )
                elif c_obj.model_dump() != mod_map[cid].model_dump():
                    diffs.append(
                        CardDiffEntry(
                            field=f"constructs.{cid}",
                            change_type="modified",
                            before=c_obj.model_dump(),
                            after=mod_map[cid].model_dump(),
                            summary=f"修改概念「{mod_map[cid].name}」（{cid}）",
                        )
                    )
            for cid, c_obj in mod_map.items():
                if cid not in orig_map:
                    diffs.append(
                        CardDiffEntry(
                            field=f"constructs.{cid}",
                            change_type="added",
                            before=None,
                            after=c_obj.model_dump(),
                            summary=f"新增概念「{c_obj.name}」（{cid}）",
                        )
                    )
            if [c.id for c in original.constructs] != [c.id for c in modified.constructs] and not any(
                d.field.startswith("constructs.") for d in diffs
            ):
                diffs.append(
                    CardDiffEntry(
                        field="constructs",
                        change_type="modified",
                        before=[c.id for c in original.constructs],
                        after=[c.id for c in modified.constructs],
                        summary="調整概念順序",
                    )
                )
        elif isinstance(orig_val, list) and isinstance(mod_val, list):
            diffs.extend(_diff_string_list(field_name, orig_val, mod_val))
        else:
            diffs.append(
                CardDiffEntry(
                    field=field_name,
                    change_type="modified",
                    before=orig_val,
                    after=mod_val,
                    summary=f"修改欄位 `{field_name}`",
                )
            )

    return diffs
