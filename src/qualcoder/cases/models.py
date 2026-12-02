"""案例與屬性資料模型（M7：cases + attributes）。

設計重點：
- 案例預設為每份已去識別化文件（1 文件 = 1 案例），也支援把多份文件歸屬到同一個案例（例如同一受訪者的多次訪談）。
- 屬性定義支援三種類型：類別（categorical）、數值（numeric）、文字（text）。
- 隱私原則：屬性值預設不送給 AI，審計報告僅列屬性名稱與類別數，決策紀錄不記錄任何個案屬性值。
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Literal, Sequence

from pydantic import BaseModel, Field, field_validator, model_validator

from qualcoder.models import Document

CASES_SCHEMA_VERSION = "1.0"

AttributeType = Literal["categorical", "numeric", "text"]

ATTRIBUTE_TYPE_LABELS_ZH: dict[AttributeType, str] = {
    "categorical": "類別（例：家庭背景、職稱群組）",
    "numeric": "數值（例：年資、訪談次數）",
    "text": "文字（簡短備註，不做分組統計）",
}

CASE_ATTRIBUTES_PRIVACY_REMINDER = (
    "【隱私提醒】只填分析需要的屬性，避免可回推身分的細節，"
    "例如精確年齡改用年齡區間、學校名稱改用學校類型。屬性內容預設不會送給 AI。"
)

_SAFE_ATTR_ID_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,64}$")


def slugify_attribute_id(raw: str, fallback: str = "attr") -> str:
    """由屬性名稱產生安全的屬性 ID。"""
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", (raw or "").strip()).strip("_")
    return cleaned[:64] if cleaned else fallback


def clean_option_list(raw_options: Sequence[str] | str) -> list[str]:
    """清理並去重類別選項清單（支援換行、逗號、頓號或直線分隔）。"""
    if isinstance(raw_options, str):
        parts = re.split(r"[\n,，、｜|]+", raw_options)
    else:
        parts = [str(x) for x in raw_options]
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in parts:
        val = item.strip()
        if val and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def is_empty_attr_value(val: Any) -> bool:
    """判斷儲存格值是否為空值（None、空字串、NaN）。"""
    if val is None:
        return True
    if isinstance(val, float) and math.isnan(val):
        return True
    if isinstance(val, str) and not val.strip():
        return True
    # 兼容 pandas.NA / numpy.nan
    try:
        if val != val:  # noqa: PLR0124
            return True
    except Exception:
        pass
    return False


def parse_numeric_value(val: Any) -> int | float:
    """將數值屬性轉為 int 或 float，不合法時拋出 ValueError。"""
    if isinstance(val, bool):
        raise ValueError("布林值不是有效的數值")
    if isinstance(val, (int, float)):
        fval = float(val)
    else:
        s = str(val).strip().replace(",", "")
        if not s:
            raise ValueError("數值不可為空")
        fval = float(s)
    if math.isnan(fval) or math.isinf(fval):
        raise ValueError("數值不可為 NaN 或無限大")
    if fval.is_integer():
        return int(fval)
    return round(fval, 6)


class AttributeDefinition(BaseModel):
    """單一案例屬性定義（名稱、類型、類別選項、說明）。"""

    id: str
    name: str
    attr_type: AttributeType = "categorical"
    options: list[str] = Field(default_factory=list)
    description: str = ""

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        cleaned = slugify_attribute_id(v)
        if not _SAFE_ATTR_ID_RE.match(cleaned):
            raise ValueError("屬性 ID 格式不合法")
        return cleaned

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("屬性名稱不可為空")
        return cleaned

    @field_validator("options")
    @classmethod
    def _validate_options(cls, v: list[str]) -> list[str]:
        return clean_option_list(v)

    @model_validator(mode="after")
    def _validate_type_options(self) -> AttributeDefinition:
        if self.attr_type == "categorical" and not self.options:
            raise ValueError(f"類別屬性「{self.name}」至少需要設定 1 個類別選項。")
        if self.attr_type != "categorical":
            self.options = []
        return self


class CaseRecord(BaseModel):
    """單一分析案例（預設 1 份文件 = 1 個案例；可歸併多份文件為同一案例）。"""

    case_id: str
    name: str = ""
    document_ids: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("case_id")
    @classmethod
    def _validate_case_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("案例 ID 不可為空")
        return cleaned

    @field_validator("document_ids")
    @classmethod
    def _dedupe_doc_ids(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for d in v:
            s = str(d).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    @model_validator(mode="after")
    def _default_name(self) -> CaseRecord:
        if not self.name.strip():
            self.name = self.case_id
        else:
            self.name = self.name.strip()
        return self


class CaseAttributesStore(BaseModel):
    """專案案例與屬性持久化集合（存於 data/cases/<project>/attributes.yaml）。"""

    schema_version: str = CASES_SCHEMA_VERSION
    project_name: str = "default"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    attributes: list[AttributeDefinition] = Field(default_factory=list)
    cases: list[CaseRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_uniqueness(self) -> CaseAttributesStore:
        seen_attr_ids: set[str] = set()
        seen_attr_names: set[str] = set()
        for attr in self.attributes:
            if attr.id in seen_attr_ids:
                raise ValueError(f"屬性 ID 重複：{attr.id}")
            if attr.name in seen_attr_names:
                raise ValueError(f"屬性名稱重複：{attr.name}")
            seen_attr_ids.add(attr.id)
            seen_attr_names.add(attr.name)

        seen_case_ids: set[str] = set()
        seen_doc_ids: dict[str, str] = {}
        for c in self.cases:
            if c.case_id in seen_case_ids:
                raise ValueError(f"案例 ID 重複：{c.case_id}")
            seen_case_ids.add(c.case_id)
            for did in c.document_ids:
                if did in seen_doc_ids:
                    raise ValueError(
                        f"文件「{did}」同時出現在案例「{seen_doc_ids[did]}」與「{c.case_id}」，每份文件僅能歸屬一個案例。"
                    )
                seen_doc_ids[did] = c.case_id
        return self

    def get_attribute(self, name_or_id: str) -> AttributeDefinition:
        key = name_or_id.strip()
        for attr in self.attributes:
            if attr.id == key or attr.name == key:
                return attr
        raise KeyError(f"找不到屬性定義：{name_or_id}")

    def find_attribute(self, name_or_id: str) -> AttributeDefinition | None:
        try:
            return self.get_attribute(name_or_id)
        except KeyError:
            return None

    def get_case(self, case_id: str) -> CaseRecord:
        for c in self.cases:
            if c.case_id == case_id:
                return c
        raise KeyError(f"找不到案例：{case_id}")


class AttributeImportIssue(BaseModel):
    """匯入屬性檔時的單筆驗證錯誤或提醒。"""

    row_number: int | None = None
    case_id: str = ""
    column: str = ""
    message: str


class AttributeImportResult(BaseModel):
    """匯入屬性 Excel／CSV 的驗證與合併結果（有任何 errors 時絕不寫入）。"""

    store: CaseAttributesStore | None = None
    errors: list[AttributeImportIssue] = Field(default_factory=list)
    warnings: list[AttributeImportIssue] = Field(default_factory=list)
    updated_case_count: int = 0
    merged_case_count: int = 0

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0 and self.store is not None


def validate_attribute_value(
    attr: AttributeDefinition,
    raw_value: Any,
) -> tuple[Any, str | None]:
    """依屬性定義驗證並正規化單一儲存格值。

    回傳 `(normalized_value, error_message)`；空值回傳 `(None, None)`。
    """
    if is_empty_attr_value(raw_value):
        return None, None

    if attr.attr_type == "numeric":
        try:
            return parse_numeric_value(raw_value), None
        except ValueError:
            return None, f"欄位「{attr.name}」應為數值，但收到「{raw_value}」"

    text_val = str(raw_value).strip()
    if attr.attr_type == "categorical":
        if text_val not in attr.options:
            allowed = "、".join(attr.options)
            return None, f"欄位「{attr.name}」的值「{text_val}」不在允許選項中（允許：{allowed}）"
        return text_val, None

    return text_val, None


def sync_cases_with_documents(
    store: CaseAttributesStore,
    documents: Sequence[Document],
) -> CaseAttributesStore:
    """確保所有已去識別化文件皆有所屬案例（未歸併的新文件自動建立 1 對 1 預設案例，保留既有多文件案例）。"""
    assigned_docs: set[str] = set()
    updated_cases: list[CaseRecord] = []
    for c in store.cases:
        updated_cases.append(c)
        assigned_docs.update(c.document_ids)

    existing_case_ids = {c.case_id for c in updated_cases}
    for doc in documents:
        if doc.document_id in assigned_docs:
            continue
        # 若剛好存在同名空案例（未綁文件），則補上文件；否則建立預設案例
        matched_empty = next(
            (idx for idx, c in enumerate(updated_cases) if c.case_id == doc.document_id and not c.document_ids),
            None,
        )
        if matched_empty is not None:
            c = updated_cases[matched_empty]
            updated_cases[matched_empty] = c.model_copy(update={"document_ids": [doc.document_id]})
        else:
            cid = doc.document_id
            suffix = 2
            while cid in existing_case_ids:
                cid = f"{doc.document_id}_{suffix}"
                suffix += 1
            existing_case_ids.add(cid)
            updated_cases.append(
                CaseRecord(
                    case_id=cid,
                    name=doc.title or doc.document_id,
                    document_ids=[doc.document_id],
                    attributes={},
                )
            )
        assigned_docs.add(doc.document_id)

    return store.model_copy(update={"cases": updated_cases})


def build_document_to_case_map(
    store: CaseAttributesStore,
    documents: Sequence[Document] | None = None,
) -> dict[str, CaseRecord]:
    """回傳 `document_id -> CaseRecord` 對應表（若有未收錄的文件則以預設 1 對 1 案例補齊）。"""
    effective = sync_cases_with_documents(store, documents) if documents is not None else store
    mapping: dict[str, CaseRecord] = {}
    for c in effective.cases:
        for did in c.document_ids:
            mapping[did] = c
    return mapping


def build_case_attributes_by_document(
    store: CaseAttributesStore,
    documents: Sequence[Document] | None = None,
    *,
    selected_attribute_names: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """將案例屬性展開為 `document_id -> {屬性名稱: 屬性值}`（僅在研究者明確勾選欄位時使用）。"""
    if not selected_attribute_names:
        return {}
    chosen_set = {a.strip() for a in selected_attribute_names if a and a.strip()}
    valid_attrs = [a for a in store.attributes if a.name in chosen_set or a.id in chosen_set]
    if not valid_attrs:
        return {}

    doc_map = build_document_to_case_map(store, documents)
    result: dict[str, dict[str, Any]] = {}
    for did, case in doc_map.items():
        attrs_out: dict[str, Any] = {}
        for attr in valid_attrs:
            val = case.attributes.get(attr.name)
            if val is None and attr.id in case.attributes:
                val = case.attributes.get(attr.id)
            if not is_empty_attr_value(val):
                attrs_out[attr.name] = val
        result[did] = attrs_out
    return result


def assign_documents_to_cases(
    store: CaseAttributesStore,
    doc_assignments: Sequence[tuple[str, str, str]],
) -> CaseAttributesStore:
    """依 `(document_id, case_id, case_name)` 清單重組案例與文件對應關係，保留既有案例的屬性值。"""
    old_by_case = {c.case_id: c for c in store.cases}
    old_by_doc: dict[str, CaseRecord] = {}
    for c in store.cases:
        for did in c.document_ids:
            old_by_doc[did] = c

    grouped_docs: dict[str, list[str]] = {}
    case_names: dict[str, str] = {}
    for doc_id, raw_cid, raw_cname in doc_assignments:
        cid = (raw_cid or "").strip() or doc_id
        cname = (raw_cname or "").strip()
        grouped_docs.setdefault(cid, [])
        if doc_id not in grouped_docs[cid]:
            grouped_docs[cid].append(doc_id)
        if cname and cid not in case_names:
            case_names[cid] = cname

    new_cases: list[CaseRecord] = []
    for cid, doc_ids in grouped_docs.items():
        # 優先沿用原案例 ID 的屬性；若為新合併的案例 ID，沿用第一份文件原案例的屬性
        inherited_attrs: dict[str, Any] = {}
        if cid in old_by_case:
            inherited_attrs = dict(old_by_case[cid].attributes)
        else:
            for did in doc_ids:
                if did in old_by_doc and old_by_doc[did].attributes:
                    inherited_attrs = dict(old_by_doc[did].attributes)
                    break
        fallback_name = old_by_case[cid].name if cid in old_by_case else cid
        new_cases.append(
            CaseRecord(
                case_id=cid,
                name=case_names.get(cid) or fallback_name,
                document_ids=doc_ids,
                attributes=inherited_attrs,
            )
        )

    return store.model_copy(
        update={
            "cases": new_cases,
            "updated_at": datetime.now(timezone.utc),
        }
    )
