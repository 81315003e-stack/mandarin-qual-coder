"""⑤ 分析備忘錄核心模組（M6：Sonnet 草稿、引文程式驗證、版本歷程、手寫備忘錄、除錯與匯出）。

核心設計原則（SPEC §5 ⑤、§7）：
- 主導權在人：Sonnet 僅起草初稿，每個論點必須附帶可程式驗證的 segment_id 與逐字引文；研究者可逐段編輯、刪除或完全手寫，並定稿。
- 理論中立與資料最小化：送出內容只含使用者編碼簿中的代碼定義／納入／排除條件、已去識別化段落（預設只送 manual + llm_accepted，可選含 rule），以及所選方法論卡名稱與 memo_prompts；絕不送框架卡關鍵詞。
- API 控制：使用 SONNET（claude-sonnet-5-5）、max_tokens=8000、effort 預設 medium（可調 low/medium/high），output_config 合併 effort + json_schema format，system 啟用 ephemeral cache_control；絕不傳 temperature / top_p / top_k。
- 沿用所有守門機制：去識別化文件驗證、首次隱私同意、月預算守門、用量紀錄、除錯存檔與重播（絕不含金鑰）。
"""

from __future__ import annotations

import io
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Sequence

from docx import Document as DocxDocument
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from qualcoder.analysis.metrics import PinnedQuotesStore
from qualcoder.cards.schemas import MethodCard
from qualcoder.codebook.coding import CodeEvaluationResult, FinalCodingEntry
from qualcoder.codebook.models import Code, Codebook
from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.llm.client import (
    SONNET,
    LLMAPIError,
    LLMClient,
    build_cached_system_blocks,
)
from qualcoder.llm.semantic import (
    EFFORT_LEVELS,
    SemanticCallDebugRecord,
    debug_call_file_path,
    list_debug_call_records,
    save_debug_call_record,
    verify_quote_in_segment,
)
from qualcoder.models import Document, Segment
from qualcoder.privacy import format_text_for_export, strip_private_section

# ── 常數與 JSON Schema ───────────────────────────────────────────────────────

MEMO_FEATURE_NAME = "stage5_memo"
MEMO_PROMPT_VERSION = "memo_v1"
MEMO_SCHEMA_VERSION = "1.0"
MEMO_MAX_TOKENS = 8000
DEFAULT_MEMO_EFFORT: Literal["low", "medium", "high"] = "medium"
DEFAULT_MAX_MEMO_SEGMENTS = 30

MemoType = Literal["code_memo", "comparison_memo", "relation_memo", "reflexive_memo"]
MemoStatus = Literal["ai_draft", "researcher_edited", "finalized"]

MEMO_TYPE_LABELS_ZH: dict[MemoType, str] = {
    "code_memo": "代碼備忘錄（整理面向、變異與反例）",
    "comparison_memo": "比較備忘錄（同一代碼跨受訪者／來源異同）",
    "relation_memo": "關係備忘錄（兩高共現代碼之可能關係與待檢驗問題）",
    "reflexive_memo": "反思提問（只提研究者該追問的問題，不下結論）",
}

MEMO_TYPE_INSTRUCTIONS: dict[MemoType, str] = {
    "code_memo": (
        "請撰寫「代碼備忘錄」：針對這個代碼，從提供的已編碼段落整理出資料中呈現的主要面向、內部變異與可能的反例／例外；"
        "切勿發明新代碼名稱，所有觀察都必須附上 segment_id 與逐字引文。"
    ),
    "comparison_memo": (
        "請撰寫「比較備忘錄」：比較這個代碼在不同受訪者／文件來源之間的相似處、差異處與脈絡條件；"
        "若某些受訪者的段落很少或缺乏對照，請明確寫入 limitations 或 open_questions，不可過度推論。"
    ),
    "relation_memo": (
        "請撰寫「關係備忘錄」：檢視這兩個代碼共同出現或相關的段落，只提出「可能的關聯方向」與「需要回到資料檢驗的問題」；"
        "絕對不可將共現直接當成因果關係或下最終理論結論。"
    ),
    "reflexive_memo": (
        "請撰寫「反思提問」：不要對資料下任何分析結論，只依據段落內容與方法論卡的備忘錄提問，"
        "提出研究者應該深入追問、回頭查證或反思自身立場的具體問題（每段提問仍須引用對應的 segment_id 與逐字引文說明為何提出該問題）。"
    ),
}

MEMO_STATUS_LABELS_ZH: dict[MemoStatus, str] = {
    "ai_draft": "AI 草稿",
    "researcher_edited": "研究者已修改",
    "finalized": "研究者定稿",
}

MEMO_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paragraphs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "citations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "segment_id": {"type": "string"},
                                "quote": {"type": "string"},
                            },
                            "required": ["segment_id", "quote"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["text", "citations"],
                "additionalProperties": False,
            },
        },
        "open_questions": {
            "type": "array",
            "items": {"type": "string"},
        },
        "limitations": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["paragraphs", "open_questions", "limitations"],
    "additionalProperties": False,
}

MEMO_OUTPUT_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "schema": MEMO_JSON_SCHEMA,
}

_MEMO_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / f"{MEMO_PROMPT_VERSION}.md"


# ── 資料模型 ─────────────────────────────────────────────────────────────────


class MemoCitation(BaseModel):
    """備忘錄段落的單一引文引用與程式驗證結果。"""

    segment_id: str
    document_id: str = ""
    speaker: str | None = None
    quote: str
    verified: bool = False
    verification_method: Literal["exact", "normalized", "empty", "not_found", "segment_not_sent", "manual"] = (
        "not_found"
    )
    verification_error: str | None = None


class MemoParagraph(BaseModel):
    """備忘錄單一段落（清楚標示是否為 AI 協助產生）。"""

    paragraph_id: str = Field(default_factory=lambda: f"p_{uuid.uuid4().hex[:8]}")
    text: str
    citations: list[MemoCitation] = Field(default_factory=list)
    ai_assisted: bool = True

    @property
    def has_unverified_citations(self) -> bool:
        return any(not c.verified for c in self.citations)


class MemoVersion(BaseModel):
    """備忘錄單一版本快照（保留 AI 原稿與研究者每次修改）。"""

    version_number: int
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    author: Literal["ai", "researcher"] = "researcher"
    status: MemoStatus = "researcher_edited"
    note: str = ""
    paragraphs: list[MemoParagraph] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MemoUsageInfo(BaseModel):
    """備忘錄 AI 起草的呼叫參數與用量紀錄。"""

    model: str = SONNET
    effort: Literal["low", "medium", "high"] = DEFAULT_MEMO_EFFORT
    prompt_version: str = MEMO_PROMPT_VERSION
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    estimated_cost_usd: float = 0.0
    stop_reason: str | None = None
    elapsed_seconds: float = 0.0
    debug_run_id: str | None = None


class MemoRecord(BaseModel):
    """持久化於 data/analysis/<project>/memos/<memo_id>.json 的完整備忘錄。"""

    schema_version: str = MEMO_SCHEMA_VERSION
    memo_id: str = Field(default_factory=lambda: f"memo_{uuid.uuid4().hex[:10]}")
    project_name: str = "default"
    title: str
    memo_type: MemoType = "code_memo"
    code_ids: list[str] = Field(default_factory=list)
    code_names: list[str] = Field(default_factory=list)
    method_card_name: str | None = None
    is_ai_assisted: bool = False
    status: MemoStatus = "researcher_edited"
    include_rule_segments: bool = False
    total_available_segments: int = 0
    sent_segment_ids: list[str] = Field(default_factory=list)
    paragraphs: list[MemoParagraph] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    versions: list[MemoVersion] = Field(default_factory=list)
    ai_usage: MemoUsageInfo | None = None
    parse_error: str | None = None
    raw_response_text: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def total_citations(self) -> int:
        return sum(len(p.citations) for p in self.paragraphs)

    @property
    def unverified_citations_count(self) -> int:
        return sum(1 for p in self.paragraphs for c in p.citations if not c.verified)

    @property
    def verified_citations_count(self) -> int:
        return sum(1 for p in self.paragraphs for c in p.citations if c.verified)


class MemoRequestPlan(BaseModel):
    """備忘錄 AI 呼叫前的完整請求預覽（供除錯模式呼叫前檢視與估算）。"""

    memo_type: MemoType
    code_ids: list[str]
    code_names: list[str]
    model: str = SONNET
    effort: Literal["low", "medium", "high"] = DEFAULT_MEMO_EFFORT
    max_tokens: int = MEMO_MAX_TOKENS
    prompt_version: str = MEMO_PROMPT_VERSION
    output_config: dict[str, Any]
    system: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    total_available_segments: int
    sent_segment_ids: list[str]
    sent_document_ids: list[str]
    was_sampled: bool = False
    included_attribute_names: list[str] = Field(default_factory=list)
    case_attribute_preview: list[dict[str, Any]] = Field(default_factory=list)


class MemoParseResult(BaseModel):
    """解析 Sonnet 結構化備忘錄回應的容錯結果。"""

    paragraphs: list[MemoParagraph] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    parse_error: str | None = None


# ── Prompt 載入、抽樣與請求建構 ───────────────────────────────────────────────


def load_memo_system_prompt_template() -> str:
    """讀取版控的分析備忘錄系統提示詞範本（src/qualcoder/llm/prompts/memo_v1.md）。"""
    if _MEMO_PROMPT_FILE.exists():
        return _MEMO_PROMPT_FILE.read_text(encoding="utf-8").strip()
    return (
        "你是質性研究者的分析備忘錄起草助理。只根據提供的去識別化段落寫；"
        "每個論點都要引用 segment_id 與逐字引文；不可引入外部理論或資料；"
        "不確定時寫成問題而非結論；用繁體中文（台灣用語）；不可提出新代碼名稱。"
    )


def select_representative_memo_segments(
    *,
    codes: Sequence[Code],
    documents: Sequence[Document],
    evaluations: dict[str, CodeEvaluationResult],
    include_rule: bool = False,
    max_segments: int = DEFAULT_MAX_MEMO_SEGMENTS,
    pinned_store: PinnedQuotesStore | None = None,
    memo_type: MemoType = "code_memo",
) -> tuple[list[Segment], int, bool]:
    """為備忘錄選取已編碼的去識別化段落；數量超過上限時依代表性跨文件抽樣。

    - 預設只納入 `manual` + `llm_accepted`；若 `include_rule=True` 才納入 `rule`。
    - 優先權：典型例子 / 已釘選引文 > manual > llm_accepted > rule，並在多文件間輪流抽取以確保跨受訪者代表性。
    - 回傳 `(selected_segments, total_available_count, was_sampled)`。
    """
    allowed_sources = {"manual", "llm_accepted"}
    if include_rule:
        allowed_sources.add("rule")

    seg_by_id: dict[str, Segment] = {}
    seg_order: dict[str, tuple[int, int]] = {}
    for d_idx, doc in enumerate(documents):
        for seg in doc.segments:
            seg_by_id[seg.segment_id] = seg
            seg_order[seg.segment_id] = (d_idx, seg.index)

    typical_sids: set[str] = set()
    pinned_sids: set[str] = set()
    for code in codes:
        for ex in code.typical_examples:
            typical_sids.add(ex.segment_id)
        if pinned_store is not None:
            for item in pinned_store.items:
                if item.code_id == code.id:
                    pinned_sids.add(item.segment_id)

    # 收集候選段落及其最高優先分數（越小越優先）
    source_rank = {"manual": 2, "llm_accepted": 3, "rule": 4}
    candidate_priority: dict[str, int] = {}
    code_hits_by_seg: dict[str, set[str]] = {}

    for code in codes:
        ev = evaluations.get(code.id)
        if ev is None:
            continue
        for entry in ev.final_codings:
            if entry.source not in allowed_sources:
                continue
            if entry.segment_id not in seg_by_id:
                continue
            code_hits_by_seg.setdefault(entry.segment_id, set()).add(code.id)
            rank = source_rank[entry.source]
            if entry.segment_id in typical_sids:
                rank = 0
            elif entry.segment_id in pinned_sids:
                rank = min(rank, 1)
            prev = candidate_priority.get(entry.segment_id, 99)
            if rank < prev:
                candidate_priority[entry.segment_id] = rank

    # 關係備忘錄優先保留同時命中兩個代碼的共現段落
    if memo_type == "relation_memo" and len(codes) >= 2:
        for sid, hit_codes in code_hits_by_seg.items():
            if len(hit_codes) >= 2:
                candidate_priority[sid] = -1

    total_available = len(candidate_priority)
    if total_available == 0:
        return [], 0, False

    safe_limit = max(1, int(max_segments))
    if total_available <= safe_limit:
        ordered_sids = sorted(candidate_priority.keys(), key=lambda s: seg_order.get(s, (999999, 999999)))
        return [seg_by_id[s] for s in ordered_sids], total_available, False

    # 跨文件（受訪者／來源）輪詢分層抽樣：每個文件依優先權排序後輪流取 1 段
    by_doc: dict[str, list[str]] = {}
    for sid in candidate_priority:
        did = seg_by_id[sid].document_id
        by_doc.setdefault(did, []).append(sid)

    for did, sids in by_doc.items():
        sids.sort(key=lambda s: (candidate_priority[s], seg_order.get(s, (999999, 999999))))

    doc_keys = sorted(by_doc.keys())
    selected_sids: list[str] = []
    idx = 0
    while len(selected_sids) < safe_limit:
        progressed = False
        for did in doc_keys:
            bucket = by_doc[did]
            if idx < len(bucket):
                selected_sids.append(bucket[idx])
                progressed = True
                if len(selected_sids) >= safe_limit:
                    break
        if not progressed:
            break
        idx += 1

    selected_sids.sort(key=lambda s: seg_order.get(s, (999999, 999999)))
    return [seg_by_id[s] for s in selected_sids], total_available, True


def build_memo_system_blocks(
    *,
    codes: Sequence[Code],
    method_card: MethodCard | None = None,
) -> list[dict[str, Any]]:
    """組合備忘錄 system prompt（啟用 ephemeral prompt caching；全面過濾 ##### 私人筆記）。

    嚴格遵守 §7：只含系統規範、使用者編碼簿中的代碼定義／納入／排除條件，以及所選方法論卡的名稱與 memo_prompts；
    絕不納入任何理論框架卡關鍵詞或指標。
    """
    parts: list[str] = [load_memo_system_prompt_template()]

    code_lines: list[str] = ["", "【研究者編碼簿中的目標代碼定義】"]
    for code in codes:
        safe_name = strip_private_section(code.name).strip() or code.id
        safe_def = strip_private_section(code.definition).strip()
        safe_inc = strip_private_section(code.inclusion).strip()
        safe_exc = strip_private_section(code.exclusion).strip()
        code_lines.append(f"### 代碼：{safe_name}（id: {code.id}）")
        code_lines.append(f"- 定義：{safe_def or '（未填寫）'}")
        code_lines.append(f"- 納入條件：{safe_inc or '（未填寫）'}")
        code_lines.append(f"- 排除條件：{safe_exc or '（未填寫）'}")
    parts.append("\n".join(code_lines))

    if method_card is not None:
        m_name = strip_private_section(method_card.name).strip()
        m_lines: list[str] = ["", "【所選方法論與備忘錄思考提問】", f"- 方法論名稱：{m_name}"]
        if method_card.memo_prompts:
            m_lines.append("- 方法論建議的備忘錄提問：")
            for q in method_card.memo_prompts:
                cleaned_q = strip_private_section(q).strip()
                if cleaned_q:
                    m_lines.append(f"  - {cleaned_q}")
        parts.append("\n".join(m_lines))

    combined = "\n".join(parts).strip()
    return build_cached_system_blocks(combined)


def _extract_existing_memo_public_text(
    existing_memos: Sequence[MemoRecord] | None = None,
    existing_memo_text: str | None = None,
) -> str:
    """從既有備忘錄物件或研究者補充文字中擷取 AI 可見部分（嚴格剔除 ##### 私人筆記）。"""
    blocks: list[str] = []
    for m in existing_memos or ():
        m_lines: list[str] = []
        safe_title = strip_private_section(m.title).strip()
        for para in m.paragraphs:
            visible = strip_private_section(para.text).strip()
            if visible:
                m_lines.append(visible)
        for q in m.open_questions:
            visible_q = strip_private_section(q).strip()
            if visible_q:
                m_lines.append(f"待追問：{visible_q}")
        for lim in m.limitations:
            visible_l = strip_private_section(lim).strip()
            if visible_l:
                m_lines.append(f"限制：{visible_l}")
        if m_lines:
            header = f"### 既有備忘錄：{safe_title}" if safe_title else "### 既有備忘錄"
            blocks.append(header + "\n" + "\n".join(m_lines))
    if existing_memo_text:
        visible_extra = strip_private_section(existing_memo_text).strip()
        if visible_extra:
            blocks.append(visible_extra)
    return "\n\n".join(blocks).strip()


def build_memo_user_message(
    *,
    memo_type: MemoType,
    codes: Sequence[Code],
    segments: Sequence[Segment],
    code_hits_by_seg: dict[str, list[str]] | None = None,
    case_attributes_by_doc: dict[str, dict[str, Any]] | None = None,
    existing_memos: Sequence[MemoRecord] | None = None,
    existing_memo_text: str | None = None,
) -> str:
    """組裝送給 Sonnet 的去識別化段落清單（含 segment_id、document_id 與說話者代號）。

    隱私守門：
    - `case_attributes_by_doc` 預設為 None（預設完全不送案例屬性）；僅在研究者明確勾選欄位後才附帶已勾選欄位。
    - 既有備忘錄內容與任何研究者文字均經 `strip_private_section` 徹底剔除 `#####` 私人筆記。
    """
    code_desc = "、".join(
        f"「{strip_private_section(c.name).strip() or c.id}」（{c.id}）" for c in codes
    )
    lines: list[str] = [
        f"【任務類型】{MEMO_TYPE_LABELS_ZH[memo_type]}",
        f"【目標代碼】{code_desc}",
        f"【寫作指引】{MEMO_TYPE_INSTRUCTIONS[memo_type]}",
    ]

    public_memo_ctx = _extract_existing_memo_public_text(existing_memos, existing_memo_text)
    if public_memo_ctx:
        lines.extend(
            [
                "",
                "【研究者既有備忘錄參考（已過濾私人筆記，僅供延續脈絡）】",
                public_memo_ctx,
            ]
        )

    lines.extend(["", f"【已去識別化的編碼段落（共 {len(segments)} 段）】"])
    for idx, seg in enumerate(segments, start=1):
        speaker_str = f" | speaker: {seg.speaker}" if seg.speaker else ""
        tags = ""
        if code_hits_by_seg and seg.segment_id in code_hits_by_seg:
            safe_tags = [
                cleaned
                for t in code_hits_by_seg[seg.segment_id]
                if (cleaned := strip_private_section(t).strip())
            ]
            if safe_tags:
                tags = f" | 已標代碼: {', '.join(safe_tags)}"
        attr_str = ""
        if case_attributes_by_doc and seg.document_id in case_attributes_by_doc:
            attrs = case_attributes_by_doc[seg.document_id]
            attr_parts: list[str] = []
            for k, v in attrs.items():
                if v is None or str(v).strip() == "":
                    continue
                safe_k = strip_private_section(str(k)).strip()
                safe_v = strip_private_section(str(v)).strip()
                if safe_k and safe_v:
                    attr_parts.append(f"{safe_k}={safe_v}")
            if attr_parts:
                attr_str = f" | 案例屬性: {'; '.join(attr_parts)}"
        lines.append(
            f"{idx}. [segment_id: {seg.segment_id} | document_id: {seg.document_id}{speaker_str}{tags}{attr_str}]"
        )
        lines.append(seg.text)  # 受訪者原文不套用私人筆記規則
        lines.append("")

    lines.append("請嚴格依據以上段落撰寫備忘錄草稿，並依指定的 JSON Schema 回傳。")
    return "\n".join(lines).strip()


def build_memo_request_plan(
    *,
    memo_type: MemoType,
    codes: Sequence[Code],
    documents: Sequence[Document],
    evaluations: dict[str, CodeEvaluationResult],
    method_card: MethodCard | None = None,
    include_rule: bool = False,
    max_segments: int = DEFAULT_MAX_MEMO_SEGMENTS,
    pinned_store: PinnedQuotesStore | None = None,
    effort: Literal["low", "medium", "high"] = DEFAULT_MEMO_EFFORT,
    case_attributes_by_doc: dict[str, dict[str, Any]] | None = None,
    selected_attribute_names: Sequence[str] | None = None,
    existing_memos: Sequence[MemoRecord] | None = None,
    existing_memo_text: str | None = None,
) -> tuple[MemoRequestPlan, list[Segment]]:
    """建構完整的備忘錄請求預覽與實際送出段落（不呼叫 API，供除錯預覽與正式呼叫共用）。

    隱私預設：除非同時提供 `case_attributes_by_doc` 且 `selected_attribute_names` 非空，
    否則送出的 payload 絕不包含任何案例屬性。
    """
    if not codes:
        raise ValueError("請至少選擇一個代碼。")
    if memo_type == "relation_memo" and len(codes) < 2:
        raise ValueError("關係備忘錄需要選擇兩個代碼。")

    selected_segments, total_available, was_sampled = select_representative_memo_segments(
        codes=codes,
        documents=documents,
        evaluations=evaluations,
        include_rule=include_rule,
        max_segments=max_segments,
        pinned_store=pinned_store,
        memo_type=memo_type,
    )

    allowed_sources = {"manual", "llm_accepted", "rule"} if include_rule else {"manual", "llm_accepted"}
    code_hits_by_seg: dict[str, list[str]] = {}
    for code in codes:
        ev = evaluations.get(code.id)
        if ev is None:
            continue
        safe_cname = strip_private_section(code.name).strip() or code.id
        for entry in ev.final_codings:
            if entry.source in allowed_sources:
                code_hits_by_seg.setdefault(entry.segment_id, [])
                if safe_cname not in code_hits_by_seg[entry.segment_id]:
                    code_hits_by_seg[entry.segment_id].append(safe_cname)

    # 嚴格過濾案例屬性：預設不送；僅在明確指定 selected_attribute_names 時才篩選送出欄位
    chosen_attr_names = [a.strip() for a in (selected_attribute_names or ()) if a and a.strip()]
    filtered_attrs_by_doc: dict[str, dict[str, Any]] | None = None
    attr_preview: list[dict[str, Any]] = []
    sent_doc_ids = list(dict.fromkeys(s.document_id for s in selected_segments))

    if case_attributes_by_doc and chosen_attr_names:
        filtered_attrs_by_doc = {}
        for did in sent_doc_ids:
            raw_doc_attrs = case_attributes_by_doc.get(did) or {}
            kept: dict[str, Any] = {}
            for attr_name in chosen_attr_names:
                if attr_name in raw_doc_attrs:
                    val = raw_doc_attrs[attr_name]
                    if val is not None and str(val).strip() != "":
                        kept[attr_name] = strip_private_section(str(val)).strip()
            if kept:
                filtered_attrs_by_doc[did] = kept
            preview_row: dict[str, Any] = {"文件 ID": did}
            for attr_name in chosen_attr_names:
                preview_row[attr_name] = kept.get(attr_name, "（未填寫）")
            attr_preview.append(preview_row)

    system_blocks = build_memo_system_blocks(codes=codes, method_card=method_card)
    user_msg = build_memo_user_message(
        memo_type=memo_type,
        codes=codes,
        segments=selected_segments,
        code_hits_by_seg=code_hits_by_seg,
        case_attributes_by_doc=filtered_attrs_by_doc,
        existing_memos=existing_memos,
        existing_memo_text=existing_memo_text,
    )
    output_config = {
        "effort": effort,
        "format": MEMO_OUTPUT_FORMAT,
    }
    plan = MemoRequestPlan(
        memo_type=memo_type,
        code_ids=[c.id for c in codes],
        code_names=[strip_private_section(c.name).strip() or c.id for c in codes],
        model=SONNET,
        effort=effort,
        max_tokens=MEMO_MAX_TOKENS,
        prompt_version=MEMO_PROMPT_VERSION,
        output_config=output_config,
        system=system_blocks,
        messages=[{"role": "user", "content": user_msg}],
        total_available_segments=total_available,
        sent_segment_ids=[s.segment_id for s in selected_segments],
        sent_document_ids=sent_doc_ids,
        was_sampled=was_sampled,
        included_attribute_names=chosen_attr_names if filtered_attrs_by_doc is not None else [],
        case_attribute_preview=attr_preview,
    )
    return plan, selected_segments


# ── 回應解析與程式引文驗證 ────────────────────────────────────────────────────


def verify_memo_citation(
    segment_id: str,
    quote: str,
    sent_segments_by_id: dict[str, Segment],
) -> MemoCitation:
    """驗證單筆備忘錄引用：segment_id 必須存在於送出的段落中，且 quote 逐字出現（重用 M5 verify_quote_in_segment）。"""
    clean_sid = (segment_id or "").strip()
    clean_quote = (quote or "").strip()
    seg = sent_segments_by_id.get(clean_sid)
    if seg is None:
        return MemoCitation(
            segment_id=clean_sid,
            document_id="",
            speaker=None,
            quote=clean_quote,
            verified=False,
            verification_method="segment_not_sent",
            verification_error=f"找不到段落 ID「{clean_sid}」（不在本次送出的段落清單中）。",
        )

    qres = verify_quote_in_segment(clean_quote, seg.text)
    if qres.verified:
        return MemoCitation(
            segment_id=seg.segment_id,
            document_id=seg.document_id,
            speaker=seg.speaker,
            quote=clean_quote,
            verified=True,
            verification_method=qres.method,
            verification_error=None,
        )

    return MemoCitation(
        segment_id=seg.segment_id,
        document_id=seg.document_id,
        speaker=seg.speaker,
        quote=clean_quote,
        verified=False,
        verification_method=qres.method,
        verification_error="引文無法在該去識別化段落原文中逐字找到（可能為改寫或捏造）。",
    )


def parse_memo_response(
    raw_text: str,
    sent_segments_by_id: dict[str, Segment],
) -> MemoParseResult:
    """容錯解析 Sonnet 結構化備忘錄 JSON，並立即以程式驗證每一筆 citation（壞 JSON 不崩潰）。"""
    try:
        payload = json.loads(raw_text)
    except Exception as exc:
        return MemoParseResult(parse_error=f"JSON 解析失敗：{exc}")

    if not isinstance(payload, dict):
        return MemoParseResult(parse_error="JSON 根節點必須為物件（object）。")

    raw_paragraphs = payload.get("paragraphs")
    raw_questions = payload.get("open_questions")
    raw_limitations = payload.get("limitations")

    if not isinstance(raw_paragraphs, list):
        return MemoParseResult(parse_error="JSON 缺少 paragraphs 陣列。")

    paragraphs: list[MemoParagraph] = []
    for item in raw_paragraphs:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "") or "").strip()
        if not text:
            continue
        raw_cits = item.get("citations")
        verified_cits: list[MemoCitation] = []
        if isinstance(raw_cits, list):
            for cit in raw_cits:
                if not isinstance(cit, dict):
                    continue
                sid = str(cit.get("segment_id", "") or "")
                q = str(cit.get("quote", "") or "")
                verified_cits.append(verify_memo_citation(sid, q, sent_segments_by_id))
        paragraphs.append(
            MemoParagraph(
                text=text,
                citations=verified_cits,
                ai_assisted=True,
            )
        )

    open_questions = [
        str(q).strip()
        for q in (raw_questions if isinstance(raw_questions, list) else [])
        if str(q).strip()
    ]
    limitations = [
        str(lim).strip()
        for lim in (raw_limitations if isinstance(raw_limitations, list) else [])
        if str(lim).strip()
    ]

    return MemoParseResult(
        paragraphs=paragraphs,
        open_questions=open_questions,
        limitations=limitations,
        parse_error=None,
    )


# ── 持久化（data/analysis/<project>/memos/<memo_id>.json）─────────────────────


def memos_dir(paths: ProjectPaths, project_name: str = "default") -> Path:
    return paths.analysis_dir / safe_project_slug(project_name) / "memos"


def memo_file_path(paths: ProjectPaths, project_name: str, memo_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_\-]+", "_", memo_id.strip()) or "memo"
    return memos_dir(paths, project_name) / f"{safe_id}.json"


def save_memo(memo: MemoRecord, paths: ProjectPaths) -> Path:
    """儲存備忘錄至 data/analysis/<project>/memos/<memo_id>.json。"""
    out_path = memo_file_path(paths, memo.project_name, memo.memo_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = memo.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    out_path.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_memo(path: Path | str) -> MemoRecord:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到備忘錄檔案：{p}")
    return MemoRecord.model_validate(json.loads(p.read_text(encoding="utf-8")))


def list_memos(paths: ProjectPaths, project_name: str = "default") -> list[MemoRecord]:
    """依最後更新時間由新到舊列出某專案的所有分析備忘錄。"""
    root = memos_dir(paths, project_name)
    if not root.exists():
        return []
    memos: list[MemoRecord] = []
    for p in root.glob("*.json"):
        try:
            memos.append(load_memo(p))
        except Exception:
            continue
    memos.sort(key=lambda m: m.updated_at, reverse=True)
    return memos


# ── 產生 AI 草稿、手寫備忘錄、編輯版本與定稿 ──────────────────────────────────


def generate_ai_memo_draft(
    *,
    project_name: str,
    memo_type: MemoType,
    codes: Sequence[Code],
    documents: Sequence[Document],
    evaluations: dict[str, CodeEvaluationResult],
    llm_client: LLMClient,
    paths: ProjectPaths,
    logger: DecisionLogger | None = None,
    method_card: MethodCard | None = None,
    include_rule: bool = False,
    max_segments: int = DEFAULT_MAX_MEMO_SEGMENTS,
    pinned_store: PinnedQuotesStore | None = None,
    effort: Literal["low", "medium", "high"] = DEFAULT_MEMO_EFFORT,
    debug_mode: bool = False,
    title: str = "",
    case_attributes_by_doc: dict[str, dict[str, Any]] | None = None,
    selected_attribute_names: Sequence[str] | None = None,
    existing_memos: Sequence[MemoRecord] | None = None,
    existing_memo_text: str | None = None,
) -> MemoRecord:
    """呼叫 Claude Sonnet 5.5 產生結構化備忘錄草稿，驗證引文、存檔並寫入決策紀錄。"""
    plan, selected_segments = build_memo_request_plan(
        memo_type=memo_type,
        codes=codes,
        documents=documents,
        evaluations=evaluations,
        method_card=method_card,
        include_rule=include_rule,
        max_segments=max_segments,
        pinned_store=pinned_store,
        effort=effort,
        case_attributes_by_doc=case_attributes_by_doc,
        selected_attribute_names=selected_attribute_names,
        existing_memos=existing_memos,
        existing_memo_text=existing_memo_text,
    )
    if not selected_segments:
        raise ValueError(
            "沒有符合條件的已編碼段落可供起草備忘錄（可嘗試勾選「包含規則命中段落」或先在 ③／④ 確認標記）。"
        )

    sent_segments_by_id = {s.segment_id: s for s in selected_segments}
    doc_by_id = {d.document_id: d for d in documents}
    source_docs = [doc_by_id[did] for did in plan.sent_document_ids if did in doc_by_id]

    memo_id = f"memo_{uuid.uuid4().hex[:10]}"
    debug_run_id = f"memo_{memo_id}"

    raw_text = ""
    raw_blocks: list[dict[str, Any]] = []
    stop_reason: str | None = None
    in_tok = out_tok = cache_w = cache_r = 0
    cost = 0.0
    elapsed = 0.0
    api_err_msg: str | None = None

    try:
        resp = llm_client.create_message(
            model=SONNET,
            max_tokens=MEMO_MAX_TOKENS,
            system=plan.system,
            messages=plan.messages,
            feature=MEMO_FEATURE_NAME,
            effort=effort,
            output_format=MEMO_OUTPUT_FORMAT,
            source_documents=source_docs,
            require_deidentified_doc=True,
            require_consent=True,
        )
        raw_text = resp.text
        raw_blocks = resp.raw_content_blocks
        stop_reason = resp.stop_reason
        in_tok = resp.input_tokens
        out_tok = resp.output_tokens
        cache_w = resp.cache_creation_input_tokens
        cache_r = resp.cache_read_input_tokens
        cost = resp.estimated_cost_usd
        elapsed = resp.elapsed_seconds
    except LLMAPIError as exc:
        api_err_msg = str(exc)
        raw_blocks = exc.raw_content_blocks
        stop_reason = exc.stop_reason
        in_tok = exc.input_tokens
        out_tok = exc.output_tokens
        cache_w = exc.cache_creation_input_tokens
        cache_r = exc.cache_read_input_tokens
        cost = exc.estimated_cost_usd
        elapsed = exc.elapsed_seconds

    if api_err_msg is not None:
        parsed = MemoParseResult(parse_error=f"API 回應異常：{api_err_msg}")
    else:
        parsed = parse_memo_response(raw_text, sent_segments_by_id)

    if debug_mode:
        dbg_rec = SemanticCallDebugRecord(
            run_id=debug_run_id,
            call_idx=0,
            code_id=",".join(plan.code_ids),
            code_name=" / ".join(plan.code_names),
            document_ids=plan.sent_document_ids,
            segment_ids=plan.sent_segment_ids,
            request={
                "model": plan.model,
                "max_tokens": plan.max_tokens,
                "output_config": plan.output_config,
                "system": plan.system,
                "messages": plan.messages,
            },
            response_text=raw_text,
            raw_content_blocks=raw_blocks,
            stop_reason=stop_reason,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_creation_input_tokens=cache_w,
            cache_read_input_tokens=cache_r,
            elapsed_seconds=elapsed,
            estimated_cost_usd=cost,
            parse_error=parsed.parse_error,
            api_error=api_err_msg,
        )
        save_debug_call_record(dbg_rec, paths, secret=llm_client._resolve_key())

    default_title = title.strip() or f"{MEMO_TYPE_LABELS_ZH[memo_type].split('（')[0]}：{' × '.join(plan.code_names)}"
    v1 = MemoVersion(
        version_number=1,
        author="ai",
        status="ai_draft",
        note=f"AI 初稿（{SONNET}, effort={effort}, {MEMO_PROMPT_VERSION}）",
        paragraphs=parsed.paragraphs,
        open_questions=parsed.open_questions,
        limitations=parsed.limitations,
    )
    memo = MemoRecord(
        memo_id=memo_id,
        project_name=project_name,
        title=default_title,
        memo_type=memo_type,
        code_ids=plan.code_ids,
        code_names=plan.code_names,
        method_card_name=method_card.name if method_card else None,
        is_ai_assisted=True,
        status="ai_draft",
        include_rule_segments=include_rule,
        total_available_segments=plan.total_available_segments,
        sent_segment_ids=plan.sent_segment_ids,
        paragraphs=parsed.paragraphs,
        open_questions=parsed.open_questions,
        limitations=parsed.limitations,
        versions=[v1],
        ai_usage=MemoUsageInfo(
            model=SONNET,
            effort=effort,
            prompt_version=MEMO_PROMPT_VERSION,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_creation_input_tokens=cache_w,
            cache_read_input_tokens=cache_r,
            estimated_cost_usd=cost,
            stop_reason=stop_reason,
            elapsed_seconds=elapsed,
            debug_run_id=debug_run_id if debug_mode else None,
        ),
        parse_error=parsed.parse_error,
        raw_response_text=raw_text,
    )
    save_memo(memo, paths)

    if logger is not None:
        logger.log_memo_created(
            project_name=project_name,
            memo_id=memo.memo_id,
            memo_type=memo_type,
            code_ids=plan.code_ids,
            is_ai_assisted=True,
            model=SONNET,
            effort=effort,
            prompt_version=MEMO_PROMPT_VERSION,
            sent_segment_count=len(selected_segments),
        )
    return memo


def create_manual_memo(
    *,
    project_name: str,
    title: str,
    memo_type: MemoType,
    codes: Sequence[Code],
    initial_paragraphs: Sequence[str] | None = None,
    open_questions: Sequence[str] | None = None,
    limitations: Sequence[str] | None = None,
    method_card: MethodCard | None = None,
    paths: ProjectPaths,
    logger: DecisionLogger | None = None,
    reason: str = "",
) -> MemoRecord:
    """由研究者完全手寫建立分析備忘錄（完全離線，不呼叫 AI）。"""
    cleaned_title = title.strip() or f"手寫{MEMO_TYPE_LABELS_ZH[memo_type].split('（')[0]}"
    paras = [
        MemoParagraph(text=t.strip(), citations=[], ai_assisted=False)
        for t in (initial_paragraphs or [""])
        if t.strip()
    ]
    if not paras:
        paras = [MemoParagraph(text="（請於此撰寫您的分析觀察與反思）", citations=[], ai_assisted=False)]

    qs = [q.strip() for q in (open_questions or []) if q.strip()]
    lims = [x.strip() for x in (limitations or []) if x.strip()]

    v1 = MemoVersion(
        version_number=1,
        author="researcher",
        status="researcher_edited",
        note=reason.strip() or "研究者手動建立備忘錄",
        paragraphs=paras,
        open_questions=qs,
        limitations=lims,
    )
    memo = MemoRecord(
        project_name=project_name,
        title=cleaned_title,
        memo_type=memo_type,
        code_ids=[c.id for c in codes],
        code_names=[c.name for c in codes],
        method_card_name=method_card.name if method_card else None,
        is_ai_assisted=False,
        status="researcher_edited",
        paragraphs=paras,
        open_questions=qs,
        limitations=lims,
        versions=[v1],
    )
    save_memo(memo, paths)
    if logger is not None:
        logger.log_memo_created(
            project_name=project_name,
            memo_id=memo.memo_id,
            memo_type=memo_type,
            code_ids=memo.code_ids,
            is_ai_assisted=False,
            reason=reason,
        )
    return memo


def update_memo_draft(
    memo: MemoRecord,
    *,
    title: str | None = None,
    paragraphs: list[MemoParagraph],
    open_questions: list[str],
    limitations: list[str],
    paths: ProjectPaths,
    logger: DecisionLogger | None = None,
    edit_note: str = "",
) -> MemoRecord:
    """保存研究者對備忘錄的修改（保留舊版本歷程，狀態轉為 researcher_edited，寫決策紀錄）。"""
    next_ver = (memo.versions[-1].version_number + 1) if memo.versions else 1
    new_version = MemoVersion(
        version_number=next_ver,
        author="researcher",
        status="researcher_edited",
        note=edit_note.strip() or f"研究者修改（第 {next_ver} 版）",
        paragraphs=paragraphs,
        open_questions=open_questions,
        limitations=limitations,
    )
    updated = memo.model_copy(
        update={
            "title": (title.strip() if title is not None and title.strip() else memo.title),
            "status": "researcher_edited",
            "paragraphs": paragraphs,
            "open_questions": open_questions,
            "limitations": limitations,
            "versions": [*memo.versions, new_version],
            "updated_at": datetime.now(timezone.utc),
        }
    )
    save_memo(updated, paths)
    if logger is not None:
        logger.log_memo_updated(
            project_name=updated.project_name,
            memo_id=updated.memo_id,
            status=updated.status,
            version_number=next_ver,
            paragraph_count=len(paragraphs),
            reason=edit_note,
        )
    return updated


def finalize_memo(
    memo: MemoRecord,
    *,
    paths: ProjectPaths,
    logger: DecisionLogger | None = None,
    reason: str = "",
) -> MemoRecord:
    """將備忘錄標記為「研究者定稿」，追加定稿版本快照並寫入決策紀錄。"""
    next_ver = (memo.versions[-1].version_number + 1) if memo.versions else 1
    final_version = MemoVersion(
        version_number=next_ver,
        author="researcher",
        status="finalized",
        note=reason.strip() or "研究者確認定稿",
        paragraphs=memo.paragraphs,
        open_questions=memo.open_questions,
        limitations=memo.limitations,
    )
    updated = memo.model_copy(
        update={
            "status": "finalized",
            "versions": [*memo.versions, final_version],
            "updated_at": datetime.now(timezone.utc),
        }
    )
    save_memo(updated, paths)
    if logger is not None:
        logger.log_memo_finalized(
            project_name=updated.project_name,
            memo_id=updated.memo_id,
            version_number=next_ver,
            reason=reason,
        )
    return updated


def replay_memo_debug_call(
    *,
    debug_file_path_obj: Path | str,
    llm_client: LLMClient,
    paths: ProjectPaths,
    documents: Sequence[Document],
) -> tuple[SemanticCallDebugRecord, MemoParseResult, Path]:
    """重播先前存於 data/logs/llm_debug/<run_id>/ 的備忘錄 API 請求（沿用 M5 除錯重播機制）。"""
    src_path = Path(debug_file_path_obj)
    orig = SemanticCallDebugRecord.model_validate(json.loads(src_path.read_text(encoding="utf-8")))
    req = orig.request
    doc_by_id = {d.document_id: d for d in documents}
    source_docs = [doc_by_id[did] for did in orig.document_ids if did in doc_by_id]
    seg_by_id: dict[str, Segment] = {}
    for doc in source_docs:
        for seg in doc.segments:
            if seg.segment_id in set(orig.segment_ids):
                seg_by_id[seg.segment_id] = seg

    out_cfg = req.get("output_config") or {}
    raw_text = ""
    raw_blocks: list[dict[str, Any]] = []
    stop_reason: str | None = None
    in_tok = out_tok = cache_w = cache_r = 0
    cost = 0.0
    elapsed = 0.0
    api_err: str | None = None

    try:
        resp = llm_client.create_message(
            model=str(req.get("model") or SONNET),
            max_tokens=int(req.get("max_tokens") or MEMO_MAX_TOKENS),
            system=req.get("system") or [],
            messages=req.get("messages") or [],
            feature=MEMO_FEATURE_NAME,
            effort=out_cfg.get("effort"),
            output_format=out_cfg.get("format"),
            source_documents=source_docs,
            require_deidentified_doc=True,
            require_consent=True,
        )
        raw_text = resp.text
        raw_blocks = resp.raw_content_blocks
        stop_reason = resp.stop_reason
        in_tok = resp.input_tokens
        out_tok = resp.output_tokens
        cache_w = resp.cache_creation_input_tokens
        cache_r = resp.cache_read_input_tokens
        cost = resp.estimated_cost_usd
        elapsed = resp.elapsed_seconds
    except LLMAPIError as exc:
        api_err = str(exc)
        raw_blocks = exc.raw_content_blocks
        stop_reason = exc.stop_reason
        in_tok = exc.input_tokens
        out_tok = exc.output_tokens
        cache_w = exc.cache_creation_input_tokens
        cache_r = exc.cache_read_input_tokens
        cost = exc.estimated_cost_usd
        elapsed = exc.elapsed_seconds

    parsed = (
        MemoParseResult(parse_error=f"API 錯誤：{api_err}")
        if api_err
        else parse_memo_response(raw_text, seg_by_id)
    )
    replay_stem = f"{src_path.stem}_replay_{uuid.uuid4().hex[:6]}"
    new_rec = SemanticCallDebugRecord(
        run_id=orig.run_id,
        call_idx=orig.call_idx,
        code_id=orig.code_id,
        code_name=orig.code_name,
        document_ids=orig.document_ids,
        segment_ids=orig.segment_ids,
        request=req,
        response_text=raw_text,
        raw_content_blocks=raw_blocks,
        stop_reason=stop_reason,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cache_creation_input_tokens=cache_w,
        cache_read_input_tokens=cache_r,
        elapsed_seconds=elapsed,
        estimated_cost_usd=cost,
        parse_error=parsed.parse_error,
        api_error=api_err,
        is_replay=True,
        replayed_from=src_path.name,
    )
    saved = save_debug_call_record(
        new_rec,
        paths,
        secret=llm_client._resolve_key(),
        file_stem=replay_stem,
    )
    return new_rec, parsed, saved


# ── 匯出 Markdown 與 Word (.docx) ─────────────────────────────────────────────


def format_citation_bracket(cit: MemoCitation) -> str:
    """以 `[受訪者/文件 id, segment_id]` 格式呈現引用標示。"""
    actor = (cit.speaker or "").strip()
    doc_part = (cit.document_id or "").strip()
    if actor and doc_part and actor != doc_part:
        source_label = f"{actor}/{doc_part}"
    else:
        source_label = actor or doc_part or "未知來源"
    return f"[{source_label}, {cit.segment_id}]"


def _paragraph_provenance_badge(para: MemoParagraph, memo_status: MemoStatus) -> str:
    if not para.ai_assisted:
        return "【研究者手寫】"
    if memo_status == "ai_draft":
        return "【AI 協助草稿】"
    if memo_status == "finalized":
        return "【AI 協助草稿，研究者審修定稿】"
    return "【AI 協助草稿，研究者已修改】"


def export_memo_markdown(
    memo: MemoRecord,
    *,
    include_private: bool = False,
) -> str:
    """匯出分析備忘錄為 Markdown（預設不含 ##### 私人筆記，勾選 include_private=True 才包含）。"""
    status_zh = MEMO_STATUS_LABELS_ZH.get(memo.status, memo.status)
    type_zh = MEMO_TYPE_LABELS_ZH.get(memo.memo_type, memo.memo_type)
    title_out = format_text_for_export(memo.title, include_private=include_private) or memo.memo_id
    lines: list[str] = [
        f"# {title_out}",
        "",
        f"- **備忘錄編號**：`{memo.memo_id}`",
        f"- **類型**：{type_zh}",
        f"- **相關代碼**：{'、'.join(memo.code_names) or '（未指定）'}",
        f"- **狀態**：{status_zh}",
        f"- **是否使用 AI 協助**：{'是（AI 草稿輔助，由研究者審修）' if memo.is_ai_assisted else '否（研究者完全手寫）'}",
        f"- **版本數**：共 {len(memo.versions)} 版（最後更新：{memo.updated_at.strftime('%Y-%m-%d %H:%M:%S')} UTC）",
        f"- **私人筆記（##### 之後）**：{'已包含' if include_private else '已排除（預設）'}",
    ]
    if memo.method_card_name:
        lines.append(f"- **方法論**：{memo.method_card_name}")
    if memo.ai_usage is not None:
        lines.append(
            f"- **AI 模型與設定**：`{memo.ai_usage.model}` / effort=`{memo.ai_usage.effort}` / "
            f"prompt=`{memo.ai_usage.prompt_version}`（估算費用 ${memo.ai_usage.estimated_cost_usd:.5f} USD）"
        )
    if memo.unverified_citations_count > 0:
        lines.append(
            f"- **⚠ 引用驗證提醒**：本備忘錄共有 {memo.unverified_citations_count} 筆引用未通過自動原文比對，請研究者再次核對。"
        )

    lines.extend(["", "## 分析內容", ""])
    for idx, para in enumerate(memo.paragraphs, start=1):
        rendered_text = format_text_for_export(para.text, include_private=include_private).strip()
        if not rendered_text and not para.citations:
            continue
        badge = _paragraph_provenance_badge(para, memo.status)
        lines.append(f"### 段落 {idx} {badge}")
        lines.append("")
        if rendered_text:
            lines.append(rendered_text)
            lines.append("")
        if para.citations:
            lines.append("**引用依據：**")
            for cit in para.citations:
                ref = format_citation_bracket(cit)
                warn = "" if cit.verified else " ⚠ 引用無法驗證"
                lines.append(f"- {ref}「{cit.quote}」{warn}")
            lines.append("")

    exported_qs = [
        formatted
        for q in memo.open_questions
        if (formatted := format_text_for_export(q, include_private=include_private).strip())
    ]
    if exported_qs:
        lines.extend(["## 待追問之開放性問題（Open Questions）", ""])
        for q in exported_qs:
            lines.append(f"- {q}")
        lines.append("")

    exported_lims = [
        formatted
        for lim in memo.limitations
        if (formatted := format_text_for_export(lim, include_private=include_private).strip())
    ]
    if exported_lims:
        lines.extend(["## 資料與推論限制（Limitations）", ""])
        for lim in exported_lims:
            lines.append(f"- {lim}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def export_memo_docx(
    memo: MemoRecord,
    *,
    include_private: bool = False,
) -> bytes:
    """匯出分析備忘錄為 Word（.docx）檔案（預設不含 ##### 私人筆記，勾選 include_private=True 才包含）。"""
    doc = DocxDocument()
    status_zh = MEMO_STATUS_LABELS_ZH.get(memo.status, memo.status)
    type_zh = MEMO_TYPE_LABELS_ZH.get(memo.memo_type, memo.memo_type)
    title_out = format_text_for_export(memo.title, include_private=include_private) or memo.memo_id

    doc.add_heading(title_out, level=1)
    meta_items = [
        f"備忘錄編號：{memo.memo_id}",
        f"類型：{type_zh}",
        f"相關代碼：{'、'.join(memo.code_names) or '（未指定）'}",
        f"狀態：{status_zh}",
        f"AI 協助：{'是（AI 協助草稿，研究者審修）' if memo.is_ai_assisted else '否（研究者完全手寫）'}",
        f"版本數：共 {len(memo.versions)} 版（更新時間：{memo.updated_at.strftime('%Y-%m-%d %H:%M:%S')} UTC）",
        f"私人筆記（##### 之後）：{'已包含' if include_private else '已排除（預設）'}",
    ]
    if memo.method_card_name:
        meta_items.append(f"方法論：{memo.method_card_name}")
    if memo.ai_usage is not None:
        meta_items.append(
            f"模型與設定：{memo.ai_usage.model}（effort={memo.ai_usage.effort}, prompt={memo.ai_usage.prompt_version}）"
        )
    for m in meta_items:
        doc.add_paragraph(m, style="List Bullet")

    doc.add_heading("分析內容", level=2)
    for idx, para in enumerate(memo.paragraphs, start=1):
        rendered_text = format_text_for_export(para.text, include_private=include_private).strip()
        if not rendered_text and not para.citations:
            continue
        badge = _paragraph_provenance_badge(para, memo.status)
        doc.add_heading(f"段落 {idx} {badge}", level=3)
        if rendered_text:
            doc.add_paragraph(rendered_text)
        if para.citations:
            for cit in para.citations:
                ref = format_citation_bracket(cit)
                warn = "" if cit.verified else " ⚠ 引用無法驗證"
                doc.add_paragraph(f"引用 {ref}：「{cit.quote}」{warn}", style="List Bullet")

    exported_qs = [
        formatted
        for q in memo.open_questions
        if (formatted := format_text_for_export(q, include_private=include_private).strip())
    ]
    if exported_qs:
        doc.add_heading("待追問之開放性問題", level=2)
        for q in exported_qs:
            doc.add_paragraph(q, style="List Bullet")

    exported_lims = [
        formatted
        for lim in memo.limitations
        if (formatted := format_text_for_export(lim, include_private=include_private).strip())
    ]
    if exported_lims:
        doc.add_heading("資料與推論限制", level=2)
        for lim in exported_lims:
            doc.add_paragraph(lim, style="List Bullet")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
