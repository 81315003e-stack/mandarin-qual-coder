"""④ 語意擴增核心引擎（M5）：提示詞與快取、結構化輸出解析、引文程式驗證、費用估算、持久化、除錯與比較報告。

核心設計原則（SPEC §0、§5 ④、§7）：
- 主導權在人：AI 只提出候選段落，每一筆都必須由研究者接受／拒絕才會進入最終編碼；拒絕亦留下決策紀錄。
- AI 不新增代碼、不改代碼定義、不自動修改規則。
- 不使用理論框架卡產生關鍵詞；判斷依據只能來自使用者編碼簿中的定義、納入／排除條件與典型／邊界例子。
- 僅送出經 verify_deidentified_document 驗證的已去識別化段落，並沿用首次隱私同意與預算守門。
- 使用 claude-haiku-5-5，透過 output_config={"format": ..., "effort": ...} 傳遞結構化輸出與思考深度；絕不傳送 temperature / top_p / top_k。
"""

from __future__ import annotations

import html
import io
import json
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Sequence

from opencc import OpenCC
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from qualcoder.codebook.coding import (
    CodeEvaluationResult,
    evaluate_codebook_on_documents,
    set_manual_annotation,
)
from qualcoder.codebook.guided import (
    RuleSuggestion,
    apply_rule_suggestion,
    suggest_include_terms_from_texts,
)
from qualcoder.codebook.models import (
    Code,
    Codebook,
    ManualAnnotationStore,
)
from qualcoder.codebook.rules import NormalizedText
from qualcoder.codebook.storage import (
    annotations_file_path,
    codebook_file_path,
    safe_project_slug,
    save_codebook,
    save_manual_annotations,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.importers.pdf import fix_radical_lookalikes
from qualcoder.llm.client import (
    HAIKU,
    BudgetExceededError,
    LLMAPIError,
    LLMClient,
    build_cached_system_blocks,
    estimate_cost_usd,
    verify_deidentified_document,
)
from qualcoder.llm.settings import sanitize_secret
from qualcoder.models import Document, Segment
from qualcoder.normalize import normalize_for_matching
from qualcoder.privacy import strip_private_section

# ── 常數設定 ─────────────────────────────────────────────────────────────────

SEMANTIC_FEATURE_NAME = "stage4_semantic"
SEMANTIC_PROMPT_VERSION = "semantic_v1"
SEMANTIC_RUN_SCHEMA_VERSION = "1.0"

DEFAULT_BATCH_SIZE = 15
DEFAULT_PILOT_SEGMENTS = 5
SEMANTIC_MAX_TOKENS = 4000

EFFORT_LEVELS: tuple[Literal["low", "medium", "high"], ...] = ("low", "medium", "high")
DEFAULT_EFFORT: Literal["low", "medium", "high"] = "low"
EFFORT_HELP_NOTE = (
    "Claude 5.5 系列不支援調整 temperature，改用思考深度控制；深度越高越仔細也越貴。"
)

# 每段預估輸出 tokens（常數，供執行前估算總費用範圍）
ESTIMATED_OUTPUT_TOKENS_PER_SEGMENT_LOW = 70
ESTIMATED_OUTPUT_TOKENS_PER_SEGMENT_HIGH = 150
EFFORT_OUTPUT_MULTIPLIERS: dict[str, float] = {
    "low": 1.0,
    "medium": 1.8,
    "high": 3.0,
}

QUOTE_VERIFICATION_WARNING_FAILURE_RATE = 0.30

DEBUG_FILE_WARNING_HEADER = (
    "【勿外流警告】本除錯紀錄包含去識別化後的研究文本與模型原始回應，"
    "僅供研究者於本機除錯使用，請勿外流或上傳至公開儲存庫（data/ 已由 .gitignore 排除；絕不含 API 金鑰）。"
)

SEMANTIC_JUDGMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "judgments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "segment_id": {"type": "string"},
                    "match": {"type": "boolean"},
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                    },
                    "quote": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["segment_id", "match", "confidence", "quote", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["judgments"],
    "additionalProperties": False,
}

SEMANTIC_OUTPUT_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "schema": SEMANTIC_JUDGMENT_SCHEMA,
}

_PROMPT_FILE_PATH = Path(__file__).resolve().parent / "prompts" / f"{SEMANTIC_PROMPT_VERSION}.md"
_OPENCC_S2TW = OpenCC("s2tw")


# ── 資料模型 ─────────────────────────────────────────────────────────────────


class QuoteVerificationResult(BaseModel):
    """單筆引文的程式驗證結果（絕不信任模型自稱）。"""

    verified: bool
    match_start: int | None = None
    match_end: int | None = None
    matched_original_text: str = ""
    method: Literal["exact", "normalized", "empty", "not_found"] = "not_found"


class ParsedJudgmentItem(BaseModel):
    """從模型 JSON 回應解析出的單筆段落判斷。"""

    segment_id: str
    match: bool
    confidence: Literal["high", "medium", "low"]
    quote: str
    reason: str


class SemanticParseResult(BaseModel):
    """單批模型回應的 JSON 解析與檢查結果。"""

    judgments: list[ParsedJudgmentItem] = Field(default_factory=list)
    dropped_unknown_segment_ids: list[str] = Field(default_factory=list)
    missing_segment_ids: list[str] = Field(default_factory=list)
    invalid_items_count: int = 0
    parse_error: str | None = None


class SemanticJudgment(BaseModel):
    """單一（代碼 × 段落）的 AI 語意擴增判斷、引文驗證與人工審閱狀態。"""

    code_id: str
    code_name: str
    document_id: str
    segment_id: str
    segment_index: int = 0
    speaker: str | None = None
    match: bool
    confidence: Literal["high", "medium", "low"]
    quote: str = ""
    reason: str = ""
    quote_verified: bool = False
    quote_match_start: int | None = None
    quote_match_end: int | None = None
    quote_verification_method: Literal["exact", "normalized", "empty", "not_found"] = "not_found"
    review_status: Literal["pending", "accepted", "rejected", "later"] = "pending"
    review_reason: str = ""
    override_unverified: bool = False
    reviewed_at: datetime | None = None


class SemanticBatchWarning(BaseModel):
    """執行過程中產生的明確警訊（JSON 解析失敗、segment_id 缺漏、引文驗證失敗率過高等）。"""

    code_id: str = ""
    batch_index: int | None = None
    warning_type: Literal[
        "json_parse_error",
        "missing_segments",
        "unexpected_segments",
        "invalid_items",
        "high_quote_failure_rate",
        "api_error",
    ]
    message: str
    count: int = 0


class SemanticCallSummary(BaseModel):
    """單次批次呼叫的輕量統計摘要（存於 run 紀錄，不含請求文本）。"""

    call_idx: int
    code_id: str
    code_name: str
    batch_index: int
    segment_count: int
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    elapsed_seconds: float = 0.0
    estimated_cost_usd: float = 0.0
    parse_error: str | None = None
    api_error: str | None = None
    debug_file: str | None = None


class SemanticCallDebugRecord(BaseModel):
    """除錯模式開啟時寫入 data/logs/llm_debug/<run_id>/<call_idx>.json 的完整請求／回應紀錄。"""

    warning: str = DEBUG_FILE_WARNING_HEADER
    run_id: str
    call_idx: int
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    code_id: str
    code_name: str
    document_ids: list[str] = Field(default_factory=list)
    segment_ids: list[str] = Field(default_factory=list)
    request: dict[str, Any] = Field(default_factory=dict)
    response_text: str = ""
    raw_content_blocks: list[dict[str, Any]] = Field(default_factory=list)
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    elapsed_seconds: float = 0.0
    estimated_cost_usd: float = 0.0
    parse_error: str | None = None
    api_error: str | None = None
    is_replay: bool = False
    replayed_from: str | None = None


class SemanticRunConfig(BaseModel):
    """單次語意擴增執行的設定快照。"""

    model: str = HAIKU
    effort: Literal["low", "medium", "high"] = DEFAULT_EFFORT
    batch_size: int = Field(default=DEFAULT_BATCH_SIZE, ge=1, le=50)
    max_tokens: int = Field(default=SEMANTIC_MAX_TOKENS, ge=500, le=16000)
    code_ids: list[str] = Field(default_factory=list)
    document_ids: list[str] = Field(default_factory=list)
    scope: Literal["unmatched_by_rule", "all"] = "unmatched_by_rule"
    pilot_limit: int | None = None
    force_rerun: bool = False
    debug_mode: bool = False
    prompt_version: str = SEMANTIC_PROMPT_VERSION


class SemanticRunRecord(BaseModel):
    """持久化於 data/semantic/<project>/runs/<run_id>.json 的完整執行與審閱紀錄。"""

    schema_version: str = SEMANTIC_RUN_SCHEMA_VERSION
    run_id: str
    project_name: str = "default"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    config: SemanticRunConfig
    judgments: list[SemanticJudgment] = Field(default_factory=list)
    warnings: list[SemanticBatchWarning] = Field(default_factory=list)
    call_summaries: list[SemanticCallSummary] = Field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_creation_input_tokens: int = 0
    total_cache_read_input_tokens: int = 0
    total_estimated_cost_usd: float = 0.0
    skipped_already_judged_count: int = 0
    dropped_unknown_segment_ids: list[str] = Field(default_factory=list)
    missing_segment_ids: list[str] = Field(default_factory=list)
    parse_error_count: int = 0
    quote_checked_count: int = 0
    quote_failed_count: int = 0


class SemanticBatchPlan(BaseModel):
    """單次預計送出的批次請求預覽（供費用估算與除錯模式呼叫前檢視）。"""

    call_idx: int
    code_id: str
    code_name: str
    batch_index: int
    document_ids: list[str]
    segment_ids: list[str]
    system: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    model: str
    max_tokens: int
    output_config: dict[str, Any]


class SemanticCostEstimate(BaseModel):
    """執行前透過 count_tokens 計算的呼叫次數、token 數與費用範圍估算。"""

    model: str
    effort: Literal["low", "medium", "high"]
    total_calls: int
    total_pairs: int
    skipped_already_judged_count: int
    estimated_input_tokens: int
    estimated_output_tokens_low: int
    estimated_output_tokens_high: int
    estimated_cost_low_usd: float
    estimated_cost_high_usd: float
    budget_remaining_usd: float
    budget_limit_usd: float
    budget_spent_usd: float
    within_budget: bool
    used_count_tokens_api: bool = True
    batches: list[SemanticBatchPlan] = Field(default_factory=list)


class CodeSemanticComparison(BaseModel):
    """單一代碼的 regex 與語意擴增比較統計。"""

    code_id: str
    code_name: str
    regex_hit_count: int
    ai_candidate_count: int
    accepted_count: int
    rejected_count: int
    pending_count: int
    final_count: int
    rule_source_count: int
    manual_source_count: int
    llm_accepted_source_count: int
    acceptance_rate: float | None = None
    researcher_override_count: int = 0


# ── Prompt 載入與建構 ────────────────────────────────────────────────────────


def load_semantic_system_prompt_template() -> str:
    """讀取版控的語意擴增系統提示詞範本（src/qualcoder/llm/prompts/semantic_v1.md）。"""
    if _PROMPT_FILE_PATH.exists():
        return _PROMPT_FILE_PATH.read_text(encoding="utf-8").strip()
    return (
        "你是質性研究的編碼助理；只依研究者提供的代碼定義、納入／排除條件與例子判斷；"
        "quote 必須是該段原文中逐字連續擷取的一小段（≤ 60 字）；"
        "reason 用一兩句繁體中文說明依據哪一條定義或納入條件；"
        "排除條件成立時 match 必須為 false；不確定時用 low；不要發明代碼或改寫定義。"
    )


def build_code_definition_block(code: Code) -> str:
    """只由使用者的編碼簿欄位組出代碼定義區塊（絕不引入框架卡額外關鍵詞；全面過濾 ##### 私人筆記）。"""
    safe_name = strip_private_section(code.name).strip() or code.id
    safe_def = strip_private_section(code.definition).strip()
    safe_inc = strip_private_section(code.inclusion).strip()
    safe_exc = strip_private_section(code.exclusion).strip()
    lines: list[str] = [
        "【研究者編碼簿：目標代碼定義】",
        f"- 代碼 ID：{code.id}",
        f"- 代碼名稱：{safe_name}",
        f"- 定義：{safe_def or '（未填寫）'}",
        f"- 納入條件：{safe_inc or '（未填寫）'}",
        f"- 排除條件：{safe_exc or '（未填寫）'}",
    ]
    if code.typical_examples:
        lines.append("- 典型例子（符合本代碼）：")
        for idx, ex in enumerate(code.typical_examples, start=1):
            safe_quote = strip_private_section(ex.quote).strip()
            safe_note = strip_private_section(ex.note).strip()
            note_part = f"（說明：{safe_note}）" if safe_note else ""
            lines.append(f"  {idx}. 「{safe_quote}」{note_part}")
    else:
        lines.append("- 典型例子：（未提供）")

    if code.borderline_examples:
        lines.append("- 邊界例子（易混淆／需謹慎判斷）：")
        for idx, ex in enumerate(code.borderline_examples, start=1):
            safe_quote = strip_private_section(ex.quote).strip()
            safe_note = strip_private_section(ex.note).strip()
            note_part = f"（說明：{safe_note}）" if safe_note else ""
            lines.append(f"  {idx}. 「{safe_quote}」{note_part}")
    else:
        lines.append("- 邊界例子：（未提供）")

    return "\n".join(lines)


def build_semantic_system_blocks(code: Code) -> list[dict[str, Any]]:
    """組合穩定部分（system prompt + 代碼定義區塊），啟用 Anthropic prompt caching。"""
    base_prompt = load_semantic_system_prompt_template()
    code_block = build_code_definition_block(code)
    combined = f"{base_prompt}\n\n{code_block}"
    return build_cached_system_blocks(combined)


def build_semantic_user_message(code: Code, segments: Sequence[Segment]) -> str:
    """組合送出給模型的 user message（標明代碼資訊與本批去識別化段落，過濾私人筆記）。"""
    safe_name = strip_private_section(code.name).strip() or code.id
    lines: list[str] = [
        f"請依據系統提示中研究者為代碼「{safe_name}」（{code.id}）撰寫的定義、納入／排除條件與例子，"
        f"判斷以下 {len(segments)} 個去識別化段落是否符合該代碼。",
        "",
        "【待判斷段落】",
    ]
    for idx, seg in enumerate(segments, start=1):
        speaker_prefix = f"（說話者：{seg.speaker}）" if seg.speaker else ""
        lines.append(f"{idx}. [segment_id: {seg.segment_id}]{speaker_prefix}")
        lines.append(seg.text)  # 受訪者原文不套用私人筆記規則
        lines.append("")
    lines.append("請嚴格依 JSON schema 回傳每個 segment_id 的判斷結果。")
    return "\n".join(lines).strip()


# ── 引文驗證（程式驗證，不信任模型） ──────────────────────────────────────────


def _normalize_for_quote_verification(text: str) -> NormalizedText:
    """對文字依序執行 NFKC、康熙部首異體修正、全形半形統一、繁簡轉換（s2tw）與英文小寫，
    同時精確保留每個字元對應回原文的 (start, end) offset。
    """
    nfkc_chars: list[str] = []
    nfkc_map: list[tuple[int, int]] = []
    for idx, ch in enumerate(text):
        norm_ch = unicodedata.normalize("NFKC", ch)
        norm_ch, _ = fix_radical_lookalikes(norm_ch)
        norm_ch = normalize_for_matching(norm_ch)
        for sub in norm_ch:
            nfkc_chars.append(sub)
            nfkc_map.append((idx, idx + 1))

    stage1 = "".join(nfkc_chars)
    converted = _OPENCC_S2TW.convert(stage1)
    if len(converted) == len(stage1):
        return NormalizedText(
            original=text,
            normalized=converted.lower(),
            char_map=tuple(nfkc_map),
        )

    out_chars: list[str] = []
    out_map: list[tuple[int, int]] = []
    for idx, ch in enumerate(stage1):
        rep = _OPENCC_S2TW.convert(ch)
        if not rep:
            continue
        span = nfkc_map[idx]
        for sub in rep:
            out_chars.append(sub.lower())
            out_map.append(span)
    return NormalizedText(
        original=text,
        normalized="".join(out_chars),
        char_map=tuple(out_map),
    )


def verify_quote_in_segment(quote: str, segment_text: str) -> QuoteVerificationResult:
    """驗證 AI 回傳的引文是否逐字存在於該段原文中（支援 NFKC／全形半形／繁簡正規化）。"""
    cleaned = (quote or "").strip()
    if not cleaned:
        return QuoteVerificationResult(verified=False, method="empty")

    exact_idx = segment_text.find(cleaned)
    if exact_idx >= 0:
        end_idx = exact_idx + len(cleaned)
        return QuoteVerificationResult(
            verified=True,
            match_start=exact_idx,
            match_end=end_idx,
            matched_original_text=segment_text[exact_idx:end_idx],
            method="exact",
        )

    norm_seg = _normalize_for_quote_verification(segment_text)
    norm_quote = _normalize_for_quote_verification(cleaned).normalized
    if not norm_quote:
        return QuoteVerificationResult(verified=False, method="empty")

    norm_idx = norm_seg.normalized.find(norm_quote)
    if norm_idx >= 0:
        orig_start, orig_end = norm_seg.map_span(norm_idx, norm_idx + len(norm_quote))
        return QuoteVerificationResult(
            verified=True,
            match_start=orig_start,
            match_end=orig_end,
            matched_original_text=segment_text[orig_start:orig_end],
            method="normalized",
        )

    return QuoteVerificationResult(verified=False, method="not_found")


def highlight_quote_html(
    segment_text: str,
    start: int | None,
    end: int | None,
) -> str:
    """在原文中以安全 HTML `<mark>` 螢光標示已驗證的引文片段。"""
    if start is None or end is None or end <= start:
        return html.escape(segment_text)
    safe_start = max(0, min(start, len(segment_text)))
    safe_end = max(safe_start, min(end, len(segment_text)))
    if safe_end <= safe_start:
        return html.escape(segment_text)
    return (
        html.escape(segment_text[:safe_start])
        + "<mark style='background-color:#fff176;padding:1px 3px;border-radius:3px;'>"
        + html.escape(segment_text[safe_start:safe_end])
        + "</mark>"
        + html.escape(segment_text[safe_end:])
    )


# ── 回應解析（防禦壞 JSON、未知 segment_id、缺欄位） ────────────────────────


def parse_semantic_response(
    raw_text: str,
    expected_segment_ids: Sequence[str],
) -> SemanticParseResult:
    """解析模型結構化 JSON 回應；容錯處理壞 JSON、缺欄位與非本批 segment_id。"""
    expected_list = list(expected_segment_ids)
    expected_set = set(expected_list)

    try:
        payload = json.loads(raw_text)
    except Exception as exc:
        return SemanticParseResult(
            missing_segment_ids=expected_list,
            parse_error=f"JSON 解析失敗：{exc}",
        )

    if not isinstance(payload, dict) or not isinstance(payload.get("judgments"), list):
        return SemanticParseResult(
            missing_segment_ids=expected_list,
            parse_error="JSON 根結構不符規格（缺少 judgments 陣列）。",
        )

    parsed: list[ParsedJudgmentItem] = []
    dropped_unknown: list[str] = []
    seen_ids: set[str] = set()
    invalid_count = 0

    for item in payload["judgments"]:
        if not isinstance(item, dict):
            invalid_count += 1
            continue

        required_keys = ("segment_id", "match", "confidence", "quote", "reason")
        if any(k not in item for k in required_keys):
            invalid_count += 1
            continue

        seg_id = item.get("segment_id")
        match_val = item.get("match")
        conf_val = item.get("confidence")
        quote_val = item.get("quote")
        reason_val = item.get("reason")

        if (
            not isinstance(seg_id, str)
            or not seg_id.strip()
            or not isinstance(match_val, bool)
            or conf_val not in ("high", "medium", "low")
            or not isinstance(quote_val, str)
            or not isinstance(reason_val, str)
        ):
            invalid_count += 1
            continue

        seg_id_clean = seg_id.strip()
        if seg_id_clean not in expected_set:
            dropped_unknown.append(seg_id_clean)
            continue
        if seg_id_clean in seen_ids:
            continue

        seen_ids.add(seg_id_clean)
        parsed.append(
            ParsedJudgmentItem(
                segment_id=seg_id_clean,
                match=match_val,
                confidence=conf_val,
                quote=quote_val.strip(),
                reason=reason_val.strip(),
            )
        )

    missing = [sid for sid in expected_list if sid not in seen_ids]
    return SemanticParseResult(
        judgments=parsed,
        dropped_unknown_segment_ids=dropped_unknown,
        missing_segment_ids=missing,
        invalid_items_count=invalid_count,
        parse_error=None,
    )


# ── 持久化（data/semantic/<project>/runs/<run_id>.json 與 debug logs） ───────


def semantic_runs_dir(paths: ProjectPaths, project_name: str = "default") -> Path:
    return paths.semantic_dir / safe_project_slug(project_name) / "runs"


def semantic_run_file_path(
    paths: ProjectPaths,
    project_name: str,
    run_id: str,
) -> Path:
    safe_run = re.sub(r"[^A-Za-z0-9_\-]+", "_", run_id.strip()) or "run"
    return semantic_runs_dir(paths, project_name) / f"{safe_run}.json"


def save_semantic_run(run: SemanticRunRecord, paths: ProjectPaths) -> Path:
    """保存語意擴增執行與審閱紀錄至 data/semantic/<project>/runs/<run_id>.json。"""
    out_path = semantic_run_file_path(paths, run.project_name, run.run_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = run.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    out_path.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
    return out_path


def load_semantic_run(path: Path | str) -> SemanticRunRecord:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"找不到語意擴增執行紀錄：{p}")
    return SemanticRunRecord.model_validate(json.loads(p.read_text(encoding="utf-8")))


def list_semantic_runs(paths: ProjectPaths, project_name: str = "default") -> list[SemanticRunRecord]:
    """依建立時間由新到舊列出某專案的所有語意擴增執行紀錄。"""
    root = semantic_runs_dir(paths, project_name)
    if not root.exists():
        return []
    runs: list[SemanticRunRecord] = []
    for p in root.glob("*.json"):
        try:
            runs.append(load_semantic_run(p))
        except Exception:
            continue
    runs.sort(key=lambda r: r.created_at, reverse=True)
    return runs


def collect_existing_judged_pairs(
    paths: ProjectPaths,
    project_name: str = "default",
) -> set[tuple[str, str]]:
    """收集過去所有執行紀錄中已經判斷過的 (code_id, segment_id) 組合，供重跑預設跳過。"""
    judged: set[tuple[str, str]] = set()
    for run in list_semantic_runs(paths, project_name):
        for j in run.judgments:
            judged.add((j.code_id, j.segment_id))
    return judged


def debug_call_file_path(
    paths: ProjectPaths,
    run_id: str,
    call_idx: int | str,
) -> Path:
    safe_run = re.sub(r"[^A-Za-z0-9_\-]+", "_", run_id.strip()) or "run"
    safe_call = re.sub(r"[^A-Za-z0-9_\-]+", "_", str(call_idx).strip()) or "0"
    return paths.llm_debug_dir / safe_run / f"{safe_call}.json"


def _sanitize_for_debug(obj: Any, secret: str | None) -> Any:
    if isinstance(obj, str):
        return sanitize_secret(obj, secret=secret)
    if isinstance(obj, list):
        return [_sanitize_for_debug(item, secret) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _sanitize_for_debug(v, secret) for k, v in obj.items()}
    return obj


def save_debug_call_record(
    record: SemanticCallDebugRecord,
    paths: ProjectPaths,
    *,
    secret: str | None = None,
    file_stem: int | str | None = None,
) -> Path:
    """只在除錯模式開啟時寫入單次 API 請求／回應紀錄（嚴格清除任何金鑰字串）。"""
    out_path = debug_call_file_path(
        paths,
        record.run_id,
        file_stem if file_stem is not None else record.call_idx,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dumped = _sanitize_for_debug(record.model_dump(mode="json"), secret)
    serialized = sanitize_secret(json.dumps(dumped, ensure_ascii=False, indent=2), secret=secret)
    out_path.write_text(serialized + "\n", encoding="utf-8")
    return out_path


def list_debug_call_records(
    paths: ProjectPaths,
    run_id: str,
) -> list[tuple[Path, SemanticCallDebugRecord]]:
    """讀取指定 run_id 底下的除錯紀錄檔。"""
    safe_run = re.sub(r"[^A-Za-z0-9_\-]+", "_", run_id.strip()) or "run"
    run_dir = paths.llm_debug_dir / safe_run
    if not run_dir.exists():
        return []
    records: list[tuple[Path, SemanticCallDebugRecord]] = []
    for p in sorted(run_dir.glob("*.json"), key=lambda x: x.name):
        try:
            rec = SemanticCallDebugRecord.model_validate(json.loads(p.read_text(encoding="utf-8")))
            records.append((p, rec))
        except Exception:
            continue
    return records


# ── 目標段落規劃與費用估算 ────────────────────────────────────────────────────


def eligible_codes_for_semantic(codebook: Codebook) -> list[Code]:
    """回傳編碼簿中已有非空白公開定義（扣除 ##### 私人筆記後）的代碼。"""
    return [c for c in codebook.codes if strip_private_section(c.definition).strip()]


def build_semantic_batch_plans(
    *,
    codes: Sequence[Code],
    documents: Sequence[Document],
    evaluations: dict[str, CodeEvaluationResult],
    scope: Literal["unmatched_by_rule", "all"] = "unmatched_by_rule",
    existing_judged_pairs: set[tuple[str, str]] | None = None,
    force_rerun: bool = False,
    pilot_limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    model: str = HAIKU,
    effort: Literal["low", "medium", "high"] = DEFAULT_EFFORT,
    max_tokens: int = SEMANTIC_MAX_TOKENS,
) -> tuple[list[SemanticBatchPlan], int]:
    """規劃每個代碼要送出的批次清單，並回傳 (批次清單, 跳過的已判斷數)。"""
    judged = existing_judged_pairs or set()
    safe_batch = max(1, int(batch_size))
    skipped = 0
    plans: list[SemanticBatchPlan] = []
    call_idx = 0

    output_config = {
        "effort": effort,
        "format": SEMANTIC_OUTPUT_FORMAT,
    }

    for code in codes:
        if not strip_private_section(code.definition).strip():
            continue
        ev = evaluations.get(code.id)
        rule_hit_ids = {h.segment_id for h in ev.rule_hits} if ev is not None else set()

        candidate_segments: list[Segment] = []
        for doc in documents:
            for seg in doc.segments:
                if scope == "unmatched_by_rule" and seg.segment_id in rule_hit_ids:
                    continue
                if not force_rerun and (code.id, seg.segment_id) in judged:
                    skipped += 1
                    continue
                candidate_segments.append(seg)

        if pilot_limit is not None and pilot_limit > 0:
            candidate_segments = candidate_segments[:pilot_limit]

        if not candidate_segments:
            continue

        system_blocks = build_semantic_system_blocks(code)
        for batch_i in range(0, len(candidate_segments), safe_batch):
            chunk = candidate_segments[batch_i : batch_i + safe_batch]
            user_msg = build_semantic_user_message(code, chunk)
            doc_ids = list(dict.fromkeys(s.document_id for s in chunk))
            plans.append(
                SemanticBatchPlan(
                    call_idx=call_idx,
                    code_id=code.id,
                    code_name=strip_private_section(code.name).strip() or code.id,
                    batch_index=batch_i // safe_batch,
                    document_ids=doc_ids,
                    segment_ids=[s.segment_id for s in chunk],
                    system=system_blocks,
                    messages=[{"role": "user", "content": user_msg}],
                    model=model,
                    max_tokens=max_tokens,
                    output_config=output_config,
                )
            )
            call_idx += 1

    return plans, skipped


def _fallback_estimate_tokens(text: str) -> int:
    # 中文約 1 字 ≈ 1.5 tokens（僅作 count_tokens 不可用時的保守退回）
    return max(1, int(len(text) * 1.5))


def estimate_semantic_expansion_cost(
    *,
    llm_client: LLMClient,
    codes: Sequence[Code],
    documents: Sequence[Document],
    evaluations: dict[str, CodeEvaluationResult],
    scope: Literal["unmatched_by_rule", "all"] = "unmatched_by_rule",
    existing_judged_pairs: set[tuple[str, str]] | None = None,
    force_rerun: bool = False,
    pilot_limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    model: str = HAIKU,
    effort: Literal["low", "medium", "high"] = DEFAULT_EFFORT,
    max_tokens: int = SEMANTIC_MAX_TOKENS,
    now: datetime | None = None,
) -> SemanticCostEstimate:
    """使用免費 count_tokens 估算輸入 token 與預估費用範圍，並對照本週期剩餘預算。"""
    plans, skipped = build_semantic_batch_plans(
        codes=codes,
        documents=documents,
        evaluations=evaluations,
        scope=scope,
        existing_judged_pairs=existing_judged_pairs,
        force_rerun=force_rerun,
        pilot_limit=pilot_limit,
        batch_size=batch_size,
        model=model,
        effort=effort,
        max_tokens=max_tokens,
    )

    budget_status = llm_client.get_budget_status(now=now)
    remaining = max(0.0, round(budget_status.budget_usd - budget_status.spent_usd, 8))

    total_pairs = sum(len(p.segment_ids) for p in plans)
    total_input_tokens = 0
    used_api = True

    for plan in plans:
        try:
            tok = llm_client.count_tokens(
                model=plan.model,
                system=plan.system,
                messages=plan.messages,
                effort=effort,
                output_format=SEMANTIC_OUTPUT_FORMAT,
            )
            total_input_tokens += tok
        except Exception:
            used_api = False
            sys_text = "".join(str(b.get("text", "")) for b in plan.system)
            usr_text = "".join(str(m.get("content", "")) for m in plan.messages)
            total_input_tokens += _fallback_estimate_tokens(sys_text + usr_text)

    mult = EFFORT_OUTPUT_MULTIPLIERS.get(effort, 1.0)
    est_out_low = int(round(total_pairs * ESTIMATED_OUTPUT_TOKENS_PER_SEGMENT_LOW * mult))
    est_out_high = int(round(total_pairs * ESTIMATED_OUTPUT_TOKENS_PER_SEGMENT_HIGH * mult))

    # 逐批累加費用（同代碼第 2 批起以較保守估計計算，不低估費用）
    cost_low = estimate_cost_usd(model, total_input_tokens, est_out_low)
    cost_high = estimate_cost_usd(model, total_input_tokens, est_out_high)

    within_budget = budget_status.allowed and (cost_low <= remaining)
    return SemanticCostEstimate(
        model=model,
        effort=effort,
        total_calls=len(plans),
        total_pairs=total_pairs,
        skipped_already_judged_count=skipped,
        estimated_input_tokens=total_input_tokens,
        estimated_output_tokens_low=est_out_low,
        estimated_output_tokens_high=est_out_high,
        estimated_cost_low_usd=cost_low,
        estimated_cost_high_usd=cost_high,
        budget_remaining_usd=remaining,
        budget_limit_usd=budget_status.budget_usd,
        budget_spent_usd=budget_status.spent_usd,
        within_budget=within_budget,
        used_count_tokens_api=used_api,
        batches=plans,
    )


# ── 核心執行與重播 ────────────────────────────────────────────────────────────


def run_semantic_expansion(
    *,
    llm_client: LLMClient,
    paths: ProjectPaths,
    project_name: str,
    codebook: Codebook,
    selected_code_ids: Sequence[str],
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    scope: Literal["unmatched_by_rule", "all"] = "unmatched_by_rule",
    pilot_limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    model: str = HAIKU,
    effort: Literal["low", "medium", "high"] = DEFAULT_EFFORT,
    max_tokens: int = SEMANTIC_MAX_TOKENS,
    force_rerun: bool = False,
    debug_mode: bool = False,
    check_estimated_budget: bool = True,
    now: datetime | None = None,
) -> SemanticRunRecord:
    """執行 ④ 語意擴增：批次呼叫 Claude Haiku 5.5、程式驗證引文、保存執行與（選用）除錯紀錄。"""
    if not documents:
        raise ValueError("請至少選擇一份已去識別化文件。")

    # 送出前先行驗證所有文件皆來自 data/processed/
    for doc in documents:
        verify_deidentified_document(doc, paths.processed_dir)

    selected_id_set = set(selected_code_ids)
    selected_codes = [c for c in codebook.codes if c.id in selected_id_set and c.definition.strip()]
    if not selected_codes:
        raise ValueError("請至少選擇一個已填寫「定義」的代碼。")

    evaluations = evaluate_codebook_on_documents(codebook, list(documents), annotations)
    existing_judged = (
        set() if force_rerun else collect_existing_judged_pairs(paths, project_name)
    )

    plans, skipped_count = build_semantic_batch_plans(
        codes=selected_codes,
        documents=documents,
        evaluations=evaluations,
        scope=scope,
        existing_judged_pairs=existing_judged,
        force_rerun=force_rerun,
        pilot_limit=pilot_limit,
        batch_size=batch_size,
        model=model,
        effort=effort,
        max_tokens=max_tokens,
    )

    # 預算守門（執行前檢查）
    budget_status = llm_client.get_budget_status(now=now)
    if not budget_status.allowed:
        raise BudgetExceededError(
            budget_status.warning_message or "本週期 AI 費用已達預算上限，已暫停語意擴增。"
        )
    if check_estimated_budget and plans:
        est = estimate_semantic_expansion_cost(
            llm_client=llm_client,
            codes=selected_codes,
            documents=documents,
            evaluations=evaluations,
            scope=scope,
            existing_judged_pairs=existing_judged,
            force_rerun=force_rerun,
            pilot_limit=pilot_limit,
            batch_size=batch_size,
            model=model,
            effort=effort,
            max_tokens=max_tokens,
            now=now,
        )
        if not est.within_budget:
            raise BudgetExceededError(
                f"預估最低費用（約 ${est.estimated_cost_low_usd:.4f} USD）將超過本週期剩餘預算"
                f"（剩餘 ${est.budget_remaining_usd:.4f} USD），已停止送出請求。"
            )

    run_ts = now or datetime.now(timezone.utc)
    run_id = f"sem_{run_ts.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    docs_by_id = {d.document_id: d for d in documents}
    segments_by_id: dict[str, Segment] = {
        seg.segment_id: seg for doc in documents for seg in doc.segments
    }

    judgments: list[SemanticJudgment] = []
    warnings: list[SemanticBatchWarning] = []
    call_summaries: list[SemanticCallSummary] = []

    total_in = 0
    total_out = 0
    total_cache_create = 0
    total_cache_read = 0
    total_cost = 0.0
    all_dropped_ids: list[str] = []
    all_missing_ids: list[str] = []
    parse_error_count = 0
    quote_checked_count = 0
    quote_failed_count = 0

    resolved_key = llm_client._resolve_key()  # 僅用於除錯紀錄遮罩，絕不寫入檔案

    for plan in plans:
        batch_docs = [docs_by_id[did] for did in plan.document_ids if did in docs_by_id]
        request_snapshot = {
            "model": plan.model,
            "max_tokens": plan.max_tokens,
            "output_config": plan.output_config,
            "system": plan.system,
            "messages": plan.messages,
        }

        debug_file_str: str | None = None
        try:
            resp = llm_client.create_message(
                model=plan.model,
                max_tokens=plan.max_tokens,
                system=plan.system,
                messages=plan.messages,
                feature=SEMANTIC_FEATURE_NAME,
                effort=effort,
                output_format=SEMANTIC_OUTPUT_FORMAT,
                source_documents=batch_docs,
                require_deidentified_doc=True,
                require_consent=True,
                now=now,
            )
        except BudgetExceededError:
            raise
        except LLMAPIError as exc:
            total_in += exc.input_tokens
            total_out += exc.output_tokens
            total_cache_create += exc.cache_creation_input_tokens
            total_cache_read += exc.cache_read_input_tokens
            total_cost += exc.estimated_cost_usd
            parse_error_count += 1
            all_missing_ids.extend(plan.segment_ids)

            err_msg = str(exc)
            warnings.append(
                SemanticBatchWarning(
                    code_id=plan.code_id,
                    batch_index=plan.batch_index,
                    warning_type="api_error",
                    message=f"代碼「{plan.code_name}」第 {plan.batch_index + 1} 批呼叫失敗：{err_msg}",
                    count=len(plan.segment_ids),
                )
            )
            if debug_mode:
                dbg_path = save_debug_call_record(
                    SemanticCallDebugRecord(
                        run_id=run_id,
                        call_idx=plan.call_idx,
                        code_id=plan.code_id,
                        code_name=plan.code_name,
                        document_ids=plan.document_ids,
                        segment_ids=plan.segment_ids,
                        request=request_snapshot,
                        raw_content_blocks=exc.raw_content_blocks,
                        stop_reason=exc.stop_reason,
                        input_tokens=exc.input_tokens,
                        output_tokens=exc.output_tokens,
                        cache_creation_input_tokens=exc.cache_creation_input_tokens,
                        cache_read_input_tokens=exc.cache_read_input_tokens,
                        elapsed_seconds=exc.elapsed_seconds,
                        estimated_cost_usd=exc.estimated_cost_usd,
                        api_error=err_msg,
                    ),
                    paths,
                    secret=resolved_key,
                )
                debug_file_str = str(dbg_path)

            call_summaries.append(
                SemanticCallSummary(
                    call_idx=plan.call_idx,
                    code_id=plan.code_id,
                    code_name=plan.code_name,
                    batch_index=plan.batch_index,
                    segment_count=len(plan.segment_ids),
                    stop_reason=exc.stop_reason,
                    input_tokens=exc.input_tokens,
                    output_tokens=exc.output_tokens,
                    cache_creation_input_tokens=exc.cache_creation_input_tokens,
                    cache_read_input_tokens=exc.cache_read_input_tokens,
                    elapsed_seconds=exc.elapsed_seconds,
                    estimated_cost_usd=exc.estimated_cost_usd,
                    api_error=err_msg,
                    debug_file=debug_file_str,
                )
            )
            continue

        total_in += resp.input_tokens
        total_out += resp.output_tokens
        total_cache_create += resp.cache_creation_input_tokens
        total_cache_read += resp.cache_read_input_tokens
        total_cost += resp.estimated_cost_usd

        parse_res = parse_semantic_response(resp.text, plan.segment_ids)

        if debug_mode:
            dbg_path = save_debug_call_record(
                SemanticCallDebugRecord(
                    run_id=run_id,
                    call_idx=plan.call_idx,
                    code_id=plan.code_id,
                    code_name=plan.code_name,
                    document_ids=plan.document_ids,
                    segment_ids=plan.segment_ids,
                    request=request_snapshot,
                    response_text=resp.text,
                    raw_content_blocks=resp.raw_content_blocks,
                    stop_reason=resp.stop_reason,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    cache_creation_input_tokens=resp.cache_creation_input_tokens,
                    cache_read_input_tokens=resp.cache_read_input_tokens,
                    elapsed_seconds=resp.elapsed_seconds,
                    estimated_cost_usd=resp.estimated_cost_usd,
                    parse_error=parse_res.parse_error,
                ),
                paths,
                secret=resolved_key,
            )
            debug_file_str = str(dbg_path)

        call_summaries.append(
            SemanticCallSummary(
                call_idx=plan.call_idx,
                code_id=plan.code_id,
                code_name=plan.code_name,
                batch_index=plan.batch_index,
                segment_count=len(plan.segment_ids),
                stop_reason=resp.stop_reason,
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                cache_creation_input_tokens=resp.cache_creation_input_tokens,
                cache_read_input_tokens=resp.cache_read_input_tokens,
                elapsed_seconds=resp.elapsed_seconds,
                estimated_cost_usd=resp.estimated_cost_usd,
                parse_error=parse_res.parse_error,
                debug_file=debug_file_str,
            )
        )

        if parse_res.parse_error:
            parse_error_count += 1
            warnings.append(
                SemanticBatchWarning(
                    code_id=plan.code_id,
                    batch_index=plan.batch_index,
                    warning_type="json_parse_error",
                    message=(
                        f"代碼「{plan.code_name}」第 {plan.batch_index + 1} 批回應 JSON 解析失敗："
                        f"{parse_res.parse_error}"
                    ),
                    count=len(plan.segment_ids),
                )
            )
        if parse_res.dropped_unknown_segment_ids:
            all_dropped_ids.extend(parse_res.dropped_unknown_segment_ids)
            warnings.append(
                SemanticBatchWarning(
                    code_id=plan.code_id,
                    batch_index=plan.batch_index,
                    warning_type="unexpected_segments",
                    message=(
                        f"代碼「{plan.code_name}」第 {plan.batch_index + 1} 批丟棄了 "
                        f"{len(parse_res.dropped_unknown_segment_ids)} 筆不屬於本批的 segment_id。"
                    ),
                    count=len(parse_res.dropped_unknown_segment_ids),
                )
            )
        if parse_res.invalid_items_count > 0:
            warnings.append(
                SemanticBatchWarning(
                    code_id=plan.code_id,
                    batch_index=plan.batch_index,
                    warning_type="invalid_items",
                    message=(
                        f"代碼「{plan.code_name}」第 {plan.batch_index + 1} 批有 "
                        f"{parse_res.invalid_items_count} 筆回應缺少必要欄位或格式不符，已略過。"
                    ),
                    count=parse_res.invalid_items_count,
                )
            )
        if parse_res.missing_segment_ids:
            all_missing_ids.extend(parse_res.missing_segment_ids)
            warnings.append(
                SemanticBatchWarning(
                    code_id=plan.code_id,
                    batch_index=plan.batch_index,
                    warning_type="missing_segments",
                    message=(
                        f"代碼「{plan.code_name}」第 {plan.batch_index + 1} 批缺漏 "
                        f"{len(parse_res.missing_segment_ids)} 個段落的判斷結果。"
                    ),
                    count=len(parse_res.missing_segment_ids),
                )
            )

        for item in parse_res.judgments:
            seg = segments_by_id[item.segment_id]
            qv = verify_quote_in_segment(item.quote, seg.text)
            if item.match:
                quote_checked_count += 1
                if not qv.verified:
                    quote_failed_count += 1

            judgments.append(
                SemanticJudgment(
                    code_id=plan.code_id,
                    code_name=plan.code_name,
                    document_id=seg.document_id,
                    segment_id=seg.segment_id,
                    segment_index=seg.index,
                    speaker=seg.speaker,
                    match=item.match,
                    confidence=item.confidence,
                    quote=item.quote,
                    reason=item.reason,
                    quote_verified=qv.verified,
                    quote_match_start=qv.match_start,
                    quote_match_end=qv.match_end,
                    quote_verification_method=qv.method,
                )
            )

    if quote_checked_count > 0:
        fail_rate = quote_failed_count / quote_checked_count
        if fail_rate > QUOTE_VERIFICATION_WARNING_FAILURE_RATE:
            warnings.append(
                SemanticBatchWarning(
                    code_id="",
                    batch_index=None,
                    warning_type="high_quote_failure_rate",
                    message=(
                        f"引文驗證警告：AI 判為符合的 {quote_checked_count} 筆候選中，"
                        f"有 {quote_failed_count} 筆（{fail_rate * 100:.1f}%）無法在原文逐字找到，"
                        "已超過 30% 門檻；建議開啟除錯模式檢查提示詞或調高思考深度。"
                    ),
                    count=quote_failed_count,
                )
            )

    run_record = SemanticRunRecord(
        run_id=run_id,
        project_name=project_name,
        created_at=run_ts,
        updated_at=run_ts,
        config=SemanticRunConfig(
            model=model,
            effort=effort,
            batch_size=batch_size,
            max_tokens=max_tokens,
            code_ids=[c.id for c in selected_codes],
            document_ids=[d.document_id for d in documents],
            scope=scope,
            pilot_limit=pilot_limit,
            force_rerun=force_rerun,
            debug_mode=debug_mode,
            prompt_version=SEMANTIC_PROMPT_VERSION,
        ),
        judgments=judgments,
        warnings=warnings,
        call_summaries=call_summaries,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_cache_creation_input_tokens=total_cache_create,
        total_cache_read_input_tokens=total_cache_read,
        total_estimated_cost_usd=round(total_cost, 8),
        skipped_already_judged_count=skipped_count,
        dropped_unknown_segment_ids=all_dropped_ids,
        missing_segment_ids=all_missing_ids,
        parse_error_count=parse_error_count,
        quote_checked_count=quote_checked_count,
        quote_failed_count=quote_failed_count,
    )
    save_semantic_run(run_record, paths)
    return run_record


def replay_debug_call(
    *,
    debug_file_path: Path | str,
    llm_client: LLMClient,
    paths: ProjectPaths,
    documents: Sequence[Document],
    now: datetime | None = None,
) -> tuple[SemanticCallDebugRecord, SemanticParseResult | None, Path]:
    """從既有的除錯紀錄檔重新送出完全相同的 API 請求（仍經隱私與預算守門，會再次計費）。"""
    src_path = Path(debug_file_path)
    if not src_path.exists():
        raise FileNotFoundError(f"找不到除錯紀錄檔：{src_path}")

    orig = SemanticCallDebugRecord.model_validate(json.loads(src_path.read_text(encoding="utf-8")))
    req = orig.request
    docs_by_id = {d.document_id: d for d in documents}
    batch_docs = [docs_by_id[did] for did in orig.document_ids if did in docs_by_id]
    if not batch_docs:
        raise ValueError("找不到該除錯紀錄對應的已去識別化文件，無法重播請求。")

    output_config = req.get("output_config") or {}
    effort = output_config.get("effort")
    output_format = output_config.get("format")
    resolved_key = llm_client._resolve_key()

    replay_ts = now or datetime.now(timezone.utc)
    replay_stem = f"{orig.call_idx}_replay_{replay_ts.strftime('%Y%m%d_%H%M%S')}"

    try:
        resp = llm_client.create_message(
            model=str(req.get("model") or HAIKU),
            max_tokens=int(req.get("max_tokens") or SEMANTIC_MAX_TOKENS),
            system=req["system"],
            messages=req["messages"],
            feature=SEMANTIC_FEATURE_NAME,
            effort=effort,
            output_format=output_format,
            source_documents=batch_docs,
            require_deidentified_doc=True,
            require_consent=True,
            now=now,
        )
    except LLMAPIError as exc:
        replay_rec = SemanticCallDebugRecord(
            run_id=orig.run_id,
            call_idx=orig.call_idx,
            timestamp=replay_ts,
            code_id=orig.code_id,
            code_name=orig.code_name,
            document_ids=orig.document_ids,
            segment_ids=orig.segment_ids,
            request=req,
            raw_content_blocks=exc.raw_content_blocks,
            stop_reason=exc.stop_reason,
            input_tokens=exc.input_tokens,
            output_tokens=exc.output_tokens,
            cache_creation_input_tokens=exc.cache_creation_input_tokens,
            cache_read_input_tokens=exc.cache_read_input_tokens,
            elapsed_seconds=exc.elapsed_seconds,
            estimated_cost_usd=exc.estimated_cost_usd,
            api_error=str(exc),
            is_replay=True,
            replayed_from=src_path.name,
        )
        saved_path = save_debug_call_record(
            replay_rec,
            paths,
            secret=resolved_key,
            file_stem=replay_stem,
        )
        return replay_rec, None, saved_path

    parse_res = parse_semantic_response(resp.text, orig.segment_ids)
    replay_rec = SemanticCallDebugRecord(
        run_id=orig.run_id,
        call_idx=orig.call_idx,
        timestamp=replay_ts,
        code_id=orig.code_id,
        code_name=orig.code_name,
        document_ids=orig.document_ids,
        segment_ids=orig.segment_ids,
        request=req,
        response_text=resp.text,
        raw_content_blocks=resp.raw_content_blocks,
        stop_reason=resp.stop_reason,
        input_tokens=resp.input_tokens,
        output_tokens=resp.output_tokens,
        cache_creation_input_tokens=resp.cache_creation_input_tokens,
        cache_read_input_tokens=resp.cache_read_input_tokens,
        elapsed_seconds=resp.elapsed_seconds,
        estimated_cost_usd=resp.estimated_cost_usd,
        parse_error=parse_res.parse_error,
        is_replay=True,
        replayed_from=src_path.name,
    )
    saved_path = save_debug_call_record(
        replay_rec,
        paths,
        secret=resolved_key,
        file_stem=replay_stem,
    )
    return replay_rec, parse_res, saved_path


# ── 審閱處置（接受／拒絕／稍後）與決策紀錄 ────────────────────────────────────


def apply_semantic_review_decision(
    *,
    run: SemanticRunRecord,
    annotations: ManualAnnotationStore,
    paths: ProjectPaths,
    logger: DecisionLogger,
    code_id: str,
    segment_id: str,
    decision: Literal["accepted", "rejected", "later"],
    reason: str = "",
    override_unverified: bool = False,
) -> tuple[SemanticRunRecord, ManualAnnotationStore]:
    """對單一語意擴增候選執行接受／拒絕／稍後，並同步更新持久化 run、人工標記與決策紀錄。"""
    target_idx: int | None = None
    for idx, j in enumerate(run.judgments):
        if j.code_id == code_id and j.segment_id == segment_id:
            target_idx = idx
            break
    if target_idx is None:
        raise KeyError(f"在執行紀錄 {run.run_id} 中找不到 ({code_id}, {segment_id})。")

    target = run.judgments[target_idx]
    # 重複按同一個決定（例如連點「接受」）時不重複寫入標記與決策紀錄
    if target.review_status == decision and (target.review_reason or "") == reason.strip():
        return run, annotations
    if decision == "accepted" and not target.quote_verified and not override_unverified:
        raise ValueError(
            "此候選的引文無法在原文逐字找到，預設不可直接接受；"
            "請先展開檢視原文並勾選「我已核對」後再接受。"
        )

    now_ts = datetime.now(timezone.utc)
    updated_judgment = target.model_copy(
        update={
            "review_status": decision,
            "review_reason": reason.strip(),
            "override_unverified": bool(override_unverified) if decision == "accepted" else False,
            "reviewed_at": now_ts,
        }
    )
    new_judgments = list(run.judgments)
    new_judgments[target_idx] = updated_judgment
    updated_run = run.model_copy(
        update={
            "judgments": new_judgments,
            "updated_at": now_ts,
        }
    )

    updated_ann = annotations
    if decision == "accepted":
        note_parts = [f"④ 語意擴增接受（信心：{target.confidence}）"]
        if reason.strip():
            note_parts.append(reason.strip())
        updated_ann = set_manual_annotation(
            annotations,
            code_id=target.code_id,
            document_id=target.document_id,
            segment_id=target.segment_id,
            label="should_code",
            source="llm_accepted",
            note="；".join(note_parts),
        )
        save_manual_annotations(updated_ann, annotations_file_path(paths, run.project_name))
    elif decision == "rejected":
        # 若先前曾經由此流程接受為 llm_accepted，改判拒絕時一併移除該標記（不動其他手工標記）
        existing_ann = next(
            (
                a
                for a in annotations.annotations
                if a.code_id == target.code_id and a.segment_id == target.segment_id
            ),
            None,
        )
        if existing_ann is not None and existing_ann.source == "llm_accepted":
            updated_ann = set_manual_annotation(
                annotations,
                code_id=target.code_id,
                document_id=target.document_id,
                segment_id=target.segment_id,
                label=None,
            )
            save_manual_annotations(updated_ann, annotations_file_path(paths, run.project_name))

    save_semantic_run(updated_run, paths)

    if decision in ("accepted", "rejected"):
        logger.log_semantic_candidate_decision(
            project_name=run.project_name,
            run_id=run.run_id,
            code_id=target.code_id,
            code_name=target.code_name,
            segment_id=target.segment_id,
            document_id=target.document_id,
            decision=decision,
            confidence=target.confidence,
            quote_verified=target.quote_verified,
            override_unverified=bool(override_unverified) if decision == "accepted" else False,
            reason=reason.strip(),
        )

    return updated_run, updated_ann


# ── 回寫規則建議（純本機 n-gram，使用者按採用才修改） ─────────────────────────


def suggest_rules_from_accepted_candidates(
    code: Code,
    run: SemanticRunRecord,
    segments_by_id: dict[str, Segment],
    *,
    max_items: int = 5,
) -> list[RuleSuggestion]:
    """從「已接受的 AI 候選」段落抽出常見 2–4 字詞，建議是否加入代碼規則（不自動修改）。"""
    accepted_texts: list[str] = []
    for j in run.judgments:
        if j.code_id != code.id or j.review_status != "accepted":
            continue
        seg = segments_by_id.get(j.segment_id)
        if seg is not None and seg.text.strip():
            accepted_texts.append(seg.text)
    return suggest_include_terms_from_texts(
        code,
        accepted_texts,
        max_items=max_items,
        source_label="已接受的 AI 候選",
    )


def adopt_semantic_rule_suggestion(
    *,
    codebook: Codebook,
    code_id: str,
    suggestion: RuleSuggestion,
    paths: ProjectPaths,
    logger: DecisionLogger,
    segments_by_id: dict[str, Segment] | None = None,
    reason: str = "",
) -> Codebook:
    """將使用者明確按下「採用」的詞彙建議回寫至代碼規則，並沿用 code_rules_updated 決策紀錄。"""
    target_code = codebook.get_code(code_id)
    final_reason = reason.strip() or f"④ 語意擴增回寫規則：採用詞彙「{suggestion.term}」"
    updated_code, diffs = apply_rule_suggestion(
        target_code,
        suggestion,
        reason=final_reason,
    )
    if not diffs:
        return codebook

    new_codes = [updated_code if c.id == code_id else c for c in codebook.codes]
    updated_cb = codebook.model_copy(update={"codes": new_codes})
    save_codebook(
        updated_cb,
        codebook_file_path(paths, updated_cb.project_name),
        segments_by_id=segments_by_id,
    )
    logger.log_code_updated(
        project_name=updated_cb.project_name,
        code_id=updated_code.id,
        code_name=updated_code.name,
        diffs=diffs,
        reason=final_reason,
        action="code_rules_updated",
    )
    return updated_cb


# ── 比較報告與 Excel 匯出 ────────────────────────────────────────────────────


def compute_semantic_comparison(
    *,
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore,
    runs: Sequence[SemanticRunRecord],
    code_ids: Sequence[str] | None = None,
) -> tuple[list[CodeSemanticComparison], dict[str, CodeEvaluationResult]]:
    """彙整每個代碼的只用 regex 命中數、AI 候選數、接受／拒絕數、接受率與擴增後最終編碼數。"""
    evaluations = evaluate_codebook_on_documents(codebook, list(documents), annotations)

    # 依時間由舊到新合併多輪執行紀錄，使同一 (code_id, segment_id) 以最新審閱狀態為準
    latest_by_pair: dict[tuple[str, str], SemanticJudgment] = {}
    for run in sorted(runs, key=lambda r: r.created_at):
        for j in run.judgments:
            latest_by_pair[(j.code_id, j.segment_id)] = j

    target_ids = set(code_ids) if code_ids is not None else {c.id for c in codebook.codes}
    rows: list[CodeSemanticComparison] = []

    for code in codebook.codes:
        if code.id not in target_ids:
            continue
        ev = evaluations[code.id]
        code_judgments = [j for (cid, _sid), j in latest_by_pair.items() if cid == code.id]
        ai_candidates = [j for j in code_judgments if j.match]
        accepted = sum(1 for j in ai_candidates if j.review_status == "accepted")
        rejected = sum(1 for j in ai_candidates if j.review_status == "rejected")
        pending = sum(1 for j in ai_candidates if j.review_status in ("pending", "later"))
        overrides = sum(
            1 for j in code_judgments if (not j.match) and j.review_status == "accepted"
        )

        reviewed_total = accepted + rejected
        rate = round(accepted / reviewed_total, 4) if reviewed_total > 0 else None

        rows.append(
            CodeSemanticComparison(
                code_id=code.id,
                code_name=code.name,
                regex_hit_count=len(ev.hits),
                ai_candidate_count=len(ai_candidates),
                accepted_count=accepted,
                rejected_count=rejected,
                pending_count=pending,
                final_count=len(ev.final_codings),
                rule_source_count=ev.rule_source_count,
                manual_source_count=ev.manual_source_count,
                llm_accepted_source_count=ev.llm_accepted_source_count,
                acceptance_rate=rate,
                researcher_override_count=overrides,
            )
        )
    return rows, evaluations


def export_semantic_comparison_excel(
    *,
    comparisons: Sequence[CodeSemanticComparison],
    evaluations: dict[str, CodeEvaluationResult],
) -> bytes:
    """匯出 ④ 語意擴增比較報告 Excel（含比較總表與最終編碼明細［含來源欄］兩張工作表）。"""
    wb = Workbook()

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    body_align = Alignment(vertical="top", wrap_text=True)

    def _style_sheet(ws, headers: list[str]) -> None:
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
        ws.freeze_panes = "A2"

    def _autofit(ws) -> None:
        for col_idx in range(1, ws.max_column + 1):
            col_letter = get_column_letter(col_idx)
            longest = 10
            for row in ws.iter_rows(min_col=col_idx, max_col=col_idx, values_only=True):
                val = row[0]
                if val is None:
                    continue
                for line in str(val).splitlines():
                    width_est = sum(1.8 if ord(ch) > 127 else 1.0 for ch in line)
                    if width_est > longest:
                        longest = int(width_est)
            ws.column_dimensions[col_letter].width = min(max(longest + 3, 12), 54)

    # 工作表 1：語意擴增比較報告
    ws_cmp = wb.active
    ws_cmp.title = "語意擴增比較報告"
    cmp_headers = [
        "代碼 ID",
        "代碼名稱",
        "只用 regex 命中數",
        "AI 候選數",
        "使用者接受數",
        "使用者拒絕數",
        "待審閱數",
        "接受率",
        "擴增後最終編碼數",
        "來源：規則 (rule)",
        "來源：人工 (manual)",
        "來源：AI 接受 (llm_accepted)",
    ]
    _style_sheet(ws_cmp, cmp_headers)

    for item in comparisons:
        rate_str = f"{item.acceptance_rate * 100:.1f}%" if item.acceptance_rate is not None else "—"
        ws_cmp.append(
            [
                item.code_id,
                item.code_name,
                item.regex_hit_count,
                item.ai_candidate_count,
                item.accepted_count,
                item.rejected_count,
                item.pending_count,
                rate_str,
                item.final_count,
                item.rule_source_count,
                item.manual_source_count,
                item.llm_accepted_source_count,
            ]
        )
        row_idx = ws_cmp.max_row
        for col_idx in range(1, len(cmp_headers) + 1):
            ws_cmp.cell(row=row_idx, column=col_idx).alignment = body_align
    _autofit(ws_cmp)

    # 工作表 2：最終編碼明細（含來源）
    ws_final = wb.create_sheet(title="最終編碼明細")
    final_headers = [
        "代碼 ID",
        "代碼名稱",
        "文件 ID",
        "文件標題",
        "段落 ID",
        "說話者",
        "來源",
        "去識別化段落文字",
        "備註",
    ]
    _style_sheet(ws_final, final_headers)

    included_ids = [c.code_id for c in comparisons]
    for cid in included_ids:
        ev = evaluations.get(cid)
        if ev is None:
            continue
        for entry in ev.final_codings:
            ws_final.append(
                [
                    entry.code_id,
                    entry.code_name,
                    entry.document_id,
                    entry.document_title,
                    entry.segment_id,
                    entry.speaker or "",
                    entry.source,
                    entry.text,
                    entry.note,
                ]
            )
            row_idx = ws_final.max_row
            for col_idx in range(1, len(final_headers) + 1):
                ws_final.cell(row=row_idx, column=col_idx).alignment = body_align
    _autofit(ws_final)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
