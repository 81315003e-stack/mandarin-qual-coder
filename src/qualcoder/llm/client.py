"""Claude API 封裝客戶端（LLMClient）：金鑰驗證、價格估算、預算守門、用量紀錄與隱私守門。

設計規範：
- 模型常數直接寫字串：HAIKU = "claude-haiku-5-5"、SONNET = "claude-sonnet-5-5"。
- 呼叫 messages.create 時不傳 temperature / top_p / thinking / assistant prefill。
- 回應文字只取 content 中 type == "text" 的 block。
- 每次呼叫記錄 model、input_tokens、output_tokens、估算費用、時間、feature 至 data/logs/llm_usage.jsonl
  （絕不寫入金鑰、絕不寫入文本內容）。
- 隱私守門：只接受來自 data/processed/ 的去識別化文件，且首次呼叫前必須先完成研究倫理與去識別化確認。
"""

from __future__ import annotations

import calendar
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, MutableMapping, Sequence

import anthropic
from pydantic import BaseModel, Field

from qualcoder.config import ProjectPaths, get_default_paths
from qualcoder.decision_log import DecisionLogger, DecisionRecord
from qualcoder.llm.settings import (
    get_api_key,
    get_budget_reset_day,
    get_monthly_budget_usd,
    sanitize_secret,
)
from qualcoder.models import Document

# 模型名稱常數（直接以字串維護，不依賴 SDK 內建列舉）
HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"

# 價格可能變動，以 Anthropic 官網為準（單位：USD / 百萬 tokens）
MODEL_PRICING_USD_PER_MTOK: dict[str, dict[str, float]] = {
    SONNET: {
        "input": 2.00,
        "output": 10.00,
    },
    HAIKU: {
        "input": 0.10,
        "output": 0.50,
        "long_input_threshold": 100_000,
        "long_input": 0.50,
        "long_output": 2.50,
    },
}

BUDGET_WARNING_RATIO = 0.80
PRIVACY_CONSENT_ACTION = "ai_privacy_consent_confirmed"
PRIVACY_CONSENT_STATEMENT = (
    "我確認送出的資料已去識別化，且資料提供者／研究同意書允許傳送至第三方 AI 服務（Anthropic）"
)


class LLMError(RuntimeError):
    """LLM 模組基底例外（訊息一律經過金鑰遮罩處理）。"""


class MissingAPIKeyError(LLMError):
    """尚未設定 Claude API 金鑰。"""


class BudgetExceededError(LLMError):
    """本週期 API 花費已達預算上限。"""


class PrivacyConsentRequiredError(LLMError):
    """尚未完成首次呼叫前的去識別化與研究倫理同意確認。"""


class UntrustedDocumentError(LLMError):
    """拒絕傳送非來自 data/processed/ 之去識別化文件。"""


CACHE_WRITE_PRICE_MULTIPLIER = 1.25
CACHE_READ_PRICE_MULTIPLIER = 0.10


class LLMAPIError(LLMError):
    """呼叫 Anthropic API 時發生錯誤（訊息已清理，不含金鑰）。"""

    def __init__(
        self,
        message: str,
        *,
        stop_reason: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        elapsed_seconds: float = 0.0,
        raw_content_blocks: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.stop_reason = stop_reason
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_creation_input_tokens = cache_creation_input_tokens
        self.cache_read_input_tokens = cache_read_input_tokens
        self.estimated_cost_usd = estimated_cost_usd
        self.elapsed_seconds = elapsed_seconds
        self.raw_content_blocks = raw_content_blocks or []


class UsageRecord(BaseModel):
    """單次 API 呼叫用量紀錄（僅含數值與用途，絕不含金鑰或文本內容）。"""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    feature: str
    model: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_creation_input_tokens: int = Field(default=0, ge=0)
    cache_read_input_tokens: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(ge=0.0)


class BudgetStatus(BaseModel):
    """本週期預算使用狀態摘要。"""

    cycle_start: datetime
    cycle_end: datetime
    spent_usd: float
    budget_usd: float
    ratio: float
    allowed: bool
    warning_message: str | None = None


class LLMResponse(BaseModel):
    """LLMClient.create_message 回傳結果。"""

    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    estimated_cost_usd: float
    stop_reason: str | None = None
    elapsed_seconds: float = 0.0
    raw_content_blocks: list[dict[str, Any]] = Field(default_factory=list)
    budget_warning: str | None = None


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> float:
    """依價格表估算單次呼叫費用（USD），含 prompt caching 寫入（×1.25）與讀取（×0.1）。"""
    pricing = MODEL_PRICING_USD_PER_MTOK.get(model)
    if pricing is None:
        # 未知模型改採 Sonnet 價格做保守估算
        pricing = MODEL_PRICING_USD_PER_MTOK[SONNET]

    safe_in = max(0, int(input_tokens))
    safe_out = max(0, int(output_tokens))
    safe_cache_write = max(0, int(cache_creation_input_tokens))
    safe_cache_read = max(0, int(cache_read_input_tokens))
    total_input = safe_in + safe_cache_write + safe_cache_read

    threshold = pricing.get("long_input_threshold")
    if threshold is not None and total_input > threshold:
        in_rate = pricing["long_input"]
        out_rate = pricing["long_output"]
    else:
        in_rate = pricing["input"]
        out_rate = pricing["output"]

    cost = (
        (safe_in / 1_000_000.0) * in_rate
        + (safe_cache_write / 1_000_000.0) * (in_rate * CACHE_WRITE_PRICE_MULTIPLIER)
        + (safe_cache_read / 1_000_000.0) * (in_rate * CACHE_READ_PRICE_MULTIPLIER)
        + (safe_out / 1_000_000.0) * out_rate
    )
    return round(cost, 8)


def get_current_cycle_bounds(
    reset_day: int = 15,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """依預算重置日（預設每月 15 日）計算目前週期的 [cycle_start, cycle_end)（UTC）。"""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)

    safe_day = max(1, min(int(reset_day), 31))
    this_month_reset_day = min(safe_day, calendar.monthrange(ref.year, ref.month)[1])

    if ref.day >= this_month_reset_day:
        start_year, start_month = ref.year, ref.month
    else:
        if ref.month == 1:
            start_year, start_month = ref.year - 1, 12
        else:
            start_year, start_month = ref.year, ref.month - 1

    if start_month == 12:
        end_year, end_month = start_year + 1, 1
    else:
        end_year, end_month = start_year, start_month + 1

    start_day = min(safe_day, calendar.monthrange(start_year, start_month)[1])
    end_day = min(safe_day, calendar.monthrange(end_year, end_month)[1])

    cycle_start = datetime(start_year, start_month, start_day, 0, 0, 0, tzinfo=timezone.utc)
    cycle_end = datetime(end_year, end_month, end_day, 0, 0, 0, tzinfo=timezone.utc)
    return cycle_start, cycle_end


def read_usage_records(log_path: Path | str) -> list[UsageRecord]:
    """讀取所有 API 用量紀錄（JSONL）。"""
    path = Path(log_path)
    if not path.exists():
        return []
    records: list[UsageRecord] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                records.append(UsageRecord.model_validate(json.loads(stripped)))
            except Exception:
                continue
    return records


def append_usage_record(log_path: Path | str, record: UsageRecord) -> None:
    """附加寫入單筆 API 用量紀錄至 JSONL。"""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(record.model_dump_json() + "\n")


def compute_cycle_spend(
    log_path: Path | str,
    *,
    reset_day: int = 15,
    now: datetime | None = None,
) -> float:
    """計算本預算週期內已累計估算花費（USD）。"""
    cycle_start, cycle_end = get_current_cycle_bounds(reset_day=reset_day, now=now)
    total = 0.0
    for rec in read_usage_records(log_path):
        ts = rec.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        else:
            ts = ts.astimezone(timezone.utc)
        if cycle_start <= ts < cycle_end:
            total += rec.estimated_cost_usd
    return round(total, 8)


def has_privacy_consent(decision_log_path: Path | str) -> bool:
    """檢查使用者是否已完成首次呼叫前的去識別化與研究同意確認。"""
    logger = DecisionLogger(decision_log_path)
    recs = logger.filter(action=PRIVACY_CONSENT_ACTION)
    return len(recs) > 0


def record_privacy_consent(
    decision_log_path: Path | str,
    *,
    reason: str = PRIVACY_CONSENT_STATEMENT,
) -> DecisionRecord:
    """將去識別化與研究同意確認寫入決策紀錄（絕不含金鑰）。"""
    logger = DecisionLogger(decision_log_path)
    return logger.log_ai_privacy_consent(reason=reason)


def verify_deidentified_document(document: Document, processed_dir: Path | str) -> Path:
    """驗證送出的 Document 確實來自本機 data/processed/ 內的 *.deidentified.json 檔且內容一致。"""
    if document.metadata.get("deidentified") is False:
        raise UntrustedDocumentError(
            f"文件「{document.document_id}」標記為未去識別化；"
            "為保護受訪者隱私，系統拒絕傳送未確認去識別化的文本。"
        )

    proc_root = Path(processed_dir).resolve()
    if not proc_root.exists():
        raise UntrustedDocumentError(
            "找不到已確認的去識別化資料夾（data/processed/），無法送出文本至 AI。"
        )

    doc_segments_sig = [(s.segment_id, s.text, s.speaker) for s in document.segments]

    for candidate_path in sorted(proc_root.glob("*.deidentified.json")):
        resolved = candidate_path.resolve()
        try:
            resolved.relative_to(proc_root)
        except ValueError:
            continue
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8"))
        except Exception:
            continue
        if payload.get("document_id") == document.document_id:
            saved_segments_raw = payload.get("segments")
            if not isinstance(saved_segments_raw, list):
                continue
            saved_segments_sig = [
                (seg.get("segment_id"), seg.get("text"), seg.get("speaker"))
                for seg in saved_segments_raw
                if isinstance(seg, dict)
            ]
            if saved_segments_sig != doc_segments_sig or payload.get("raw_text", "") != document.raw_text:
                raise UntrustedDocumentError(
                    f"文件「{document.document_id}」的記憶體內容與 data/processed/ 已儲存的去識別化版本不一致；"
                    "為防止誤傳未去識別化原文，系統拒絕送出。"
                )
            return resolved

    raise UntrustedDocumentError(
        f"文件「{document.document_id}」不是來自 data/processed/ 的已去識別化檔案；"
        "為保護受訪者隱私，系統拒絕傳送未確認去識別化的文本。"
    )


def _extract_text_blocks(content: Any, *, first_only: bool = False) -> str:
    """只取出回應 content 中 type == 'text' 的文字區塊（結構化輸出可指定 first_only=True）。"""
    if not content:
        return ""
    texts: list[str] = []
    for block in content:
        block_type = getattr(block, "type", None)
        if block_type is None and isinstance(block, dict):
            block_type = block.get("type")
        if block_type == "text":
            text_val = getattr(block, "text", None)
            if text_val is None and isinstance(block, dict):
                text_val = block.get("text")
            if isinstance(text_val, str):
                if first_only:
                    return text_val.strip()
                texts.append(text_val)
    return "\n".join(texts).strip()


def _serialize_content_blocks(content: Any) -> list[dict[str, Any]]:
    """將 SDK 回應 content blocks 轉為可安全序列化 JSON 的 dict 清單（供除錯檢視）。"""
    if not content:
        return []
    result: list[dict[str, Any]] = []
    for block in content:
        if isinstance(block, dict):
            result.append(dict(block))
            continue
        if hasattr(block, "model_dump"):
            try:
                dumped = block.model_dump(mode="json")
                if isinstance(dumped, dict):
                    result.append(dumped)
                    continue
            except Exception:
                pass
        btype = getattr(block, "type", "unknown")
        item: dict[str, Any] = {"type": str(btype)}
        if btype == "text":
            item["text"] = str(getattr(block, "text", "") or "")
        elif btype == "thinking":
            item["thinking"] = str(getattr(block, "thinking", "") or "")
        result.append(item)
    return result


def build_cached_system_blocks(system_text: str) -> list[dict[str, Any]]:
    """將穩定系統提示詞包成啟用 Anthropic ephemeral prompt caching 的 system block 清單。"""
    return [
        {
            "type": "text",
            "text": system_text,
            "cache_control": {"type": "ephemeral"},
        }
    ]


def _normalize_system_param(
    system: str | list[dict[str, Any]],
    *,
    cache_system: bool = False,
) -> str | list[dict[str, Any]]:
    if isinstance(system, list):
        return system
    if cache_system:
        return build_cached_system_blocks(system)
    return system


class LLMClient:
    """封裝 Anthropic Claude API 呼叫，內建金鑰驗證、預算守門、用量追蹤與隱私守門。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        paths: ProjectPaths | None = None,
        client_factory: Callable[[str], Any] | None = None,
        session_state: MutableMapping[str, Any] | None = None,
    ) -> None:
        self.paths = paths or get_default_paths()
        self._explicit_api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        self._client_factory = client_factory
        self._session_state = session_state

    def _resolve_key(self, override_key: str | None = None) -> str | None:
        if override_key and override_key.strip():
            return override_key.strip()
        if self._explicit_api_key:
            return self._explicit_api_key
        return get_api_key(base_dir=self.paths.base_dir, session_state=self._session_state)

    def _build_sdk_client(self, key: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(key)
        return anthropic.Anthropic(api_key=key)

    def validate_key(self, key: str | None = None) -> tuple[bool, str]:
        """以免費的 count_tokens 呼叫驗證 API 金鑰是否有效。回傳 (成功與否, 繁中訊息)。"""
        target_key = self._resolve_key(override_key=key)
        if not target_key:
            return False, "請先貼上 Claude API 金鑰。"

        try:
            sdk_client = self._build_sdk_client(target_key)
            sdk_client.messages.count_tokens(
                model=HAIKU,
                messages=[{"role": "user", "content": "測試"}],
            )
            return True, "金鑰驗證成功！已可正常連線至 Claude API。"
        except anthropic.AuthenticationError:
            return False, "金鑰無效，請確認是否完整複製（應以 sk-ant- 開頭，且尚未過期或停用）。"
        except anthropic.PermissionDeniedError:
            return False, "金鑰權限不足，請到 Anthropic 控制台確認帳戶權限與額度狀態。"
        except anthropic.APIConnectionError:
            return False, "連不上網路，請確認您的網路連線是否正常後再試一次。"
        except anthropic.RateLimitError:
            return False, "目前請求過於頻繁（已達速率限制），請稍候幾秒後再試。"
        except Exception as exc:
            safe_msg = sanitize_secret(str(exc), secret=target_key)
            return False, f"金鑰驗證失敗：{safe_msg}"

    def get_budget_status(self, *, now: datetime | None = None) -> BudgetStatus:
        """取得本預算週期的花費、上限、比例與是否允許繼續呼叫。"""
        budget = get_monthly_budget_usd(base_dir=self.paths.base_dir)
        reset_day = get_budget_reset_day(base_dir=self.paths.base_dir)
        cycle_start, cycle_end = get_current_cycle_bounds(reset_day=reset_day, now=now)
        spent = compute_cycle_spend(
            self.paths.llm_usage_log_path,
            reset_day=reset_day,
            now=now,
        )
        ratio = (spent / budget) if budget > 0 else 1.0
        allowed = spent < budget

        warning_msg: str | None = None
        if not allowed:
            warning_msg = (
                f"本週期 AI 費用已達預算上限（已用 ${spent:.4f} / 上限 ${budget:.2f} USD），"
                "已暫停呼叫；如需繼續，請至「⚙ AI 設定」調整每月預算上限。"
            )
        elif ratio >= BUDGET_WARNING_RATIO:
            pct = int(round(ratio * 100))
            warning_msg = (
                f"預算提醒：本週期已使用約 {pct}% 預算（${spent:.4f} / ${budget:.2f} USD）。"
            )

        return BudgetStatus(
            cycle_start=cycle_start,
            cycle_end=cycle_end,
            spent_usd=spent,
            budget_usd=budget,
            ratio=ratio,
            allowed=allowed,
            warning_message=warning_msg,
        )

    def count_tokens(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        system: str | list[dict[str, Any]] | None = None,
        cache_system: bool = False,
        effort: str | None = None,
        output_format: dict[str, Any] | None = None,
    ) -> int:
        """呼叫免費的 messages.count_tokens 估算輸入 token 數（不計費、不傳 temperature/top_p/top_k）。"""
        key = self._resolve_key()
        if not key:
            raise MissingAPIKeyError("尚未設定 Claude API 金鑰，請先至側邊欄「⚙ AI 設定（Claude API）」完成設定。")

        sdk_client = self._build_sdk_client(key)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if system is not None:
            kwargs["system"] = _normalize_system_param(system, cache_system=cache_system)

        output_config: dict[str, Any] = {}
        if effort:
            output_config["effort"] = effort
        if output_format is not None:
            output_config["format"] = output_format
        if output_config:
            kwargs["output_config"] = output_config

        try:
            resp = sdk_client.messages.count_tokens(**kwargs)
            return int(getattr(resp, "input_tokens", 0) or 0)
        except anthropic.AuthenticationError as exc:
            raise LLMAPIError("金鑰無效，請到「⚙ AI 設定」重新檢查您的 Claude API 金鑰。") from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMAPIError("金鑰權限不足，請確認 Anthropic 控制台設定與帳戶狀態。") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMAPIError("連不上網路，請確認網路連線後再試。") from exc
        except anthropic.RateLimitError as exc:
            raise LLMAPIError("目前請求過於頻繁（已達速率限制），請稍候再試。") from exc
        except Exception as exc:
            safe_msg = sanitize_secret(str(exc), secret=key)
            raise LLMAPIError(f"估算 token 數失敗：{safe_msg}") from exc

    def create_message(
        self,
        *,
        model: str,
        max_tokens: int,
        system: str | list[dict[str, Any]],
        messages: list[dict[str, Any]],
        feature: str,
        effort: str | None = None,
        output_format: dict[str, Any] | None = None,
        cache_system: bool = False,
        source_document: Document | None = None,
        source_documents: Sequence[Document] | None = None,
        require_deidentified_doc: bool = True,
        require_consent: bool = True,
        now: datetime | None = None,
    ) -> LLMResponse:
        """呼叫 Claude Messages API（經隱私守門、預算守門、結構化輸出、prompt caching 與用量紀錄）。"""
        key = self._resolve_key()
        if not key:
            raise MissingAPIKeyError("尚未設定 Claude API 金鑰，請先至側邊欄「⚙ AI 設定（Claude API）」完成設定。")

        if require_consent and not has_privacy_consent(self.paths.decision_log_path):
            raise PrivacyConsentRequiredError(
                "首次使用 AI 功能前，請先勾選確認送出資料已去識別化且符合研究同意書規定。"
            )

        if require_deidentified_doc:
            docs_to_verify: list[Document] = []
            if source_document is not None:
                docs_to_verify.append(source_document)
            if source_documents:
                docs_to_verify.extend(source_documents)
            if not docs_to_verify:
                raise UntrustedDocumentError(
                    "為保護受訪者隱私，必須提供來自 data/processed/ 的已去識別化文件才能呼叫 AI。"
                )
            verified_ids: set[str] = set()
            for doc_item in docs_to_verify:
                if doc_item.document_id not in verified_ids:
                    verify_deidentified_document(doc_item, self.paths.processed_dir)
                    verified_ids.add(doc_item.document_id)

        budget_status = self.get_budget_status(now=now)
        if not budget_status.allowed:
            raise BudgetExceededError(
                budget_status.warning_message
                or "本週期 AI 費用已達預算上限，已拒絕本次呼叫。"
            )

        system_param = _normalize_system_param(system, cache_system=cache_system)
        sdk_client = self._build_sdk_client(key)
        started_at = time.monotonic()
        try:
            # 依規格：不傳 temperature、top_p、top_k、thinking、assistant prefill；
            # 5.5 系列預設開啟 adaptive thinking，思考 tokens 計入 max_tokens；
            # effort 與結構化輸出 format 一併合併於 output_config 中傳送。
            extra: dict[str, Any] = {}
            output_config: dict[str, Any] = {}
            if effort:
                output_config["effort"] = effort
            if output_format is not None:
                output_config["format"] = output_format
            if output_config:
                extra["output_config"] = output_config

            raw_response = sdk_client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_param,
                messages=messages,
                **extra,
            )
        except anthropic.AuthenticationError as exc:
            raise LLMAPIError("金鑰無效，請到「⚙ AI 設定」重新檢查您的 Claude API 金鑰。") from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMAPIError("金鑰權限不足，請確認 Anthropic 控制台設定與帳戶狀態。") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMAPIError("連不上網路，請確認網路連線後再試。") from exc
        except anthropic.RateLimitError as exc:
            raise LLMAPIError("目前請求過於頻繁（已達速率限制），請稍候再試。") from exc
        except Exception as exc:
            safe_msg = sanitize_secret(str(exc), secret=key)
            raise LLMAPIError(f"呼叫 Claude API 失敗：{safe_msg}") from exc
        elapsed = round(time.monotonic() - started_at, 4)

        raw_content = getattr(raw_response, "content", None)
        text = _extract_text_blocks(raw_content, first_only=(output_format is not None))
        raw_blocks = _serialize_content_blocks(raw_content)
        stop_reason = getattr(raw_response, "stop_reason", None)
        usage = getattr(raw_response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        cache_creation_input_tokens = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        cache_read_input_tokens = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cost = estimate_cost_usd(
            model,
            input_tokens,
            output_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
        )

        record = UsageRecord(
            timestamp=now or datetime.now(timezone.utc),
            feature=feature,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            estimated_cost_usd=cost,
        )
        append_usage_record(self.paths.llm_usage_log_path, record)

        if stop_reason == "refusal":
            raise LLMAPIError(
                "模型拒絕回應這段內容，請改用其他段落或自行思考。",
                stop_reason=stop_reason,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_creation_input_tokens=cache_creation_input_tokens,
                cache_read_input_tokens=cache_read_input_tokens,
                estimated_cost_usd=cost,
                elapsed_seconds=elapsed,
                raw_content_blocks=raw_blocks,
            )
        if not text.strip():
            raise LLMAPIError(
                "模型這次沒有產生文字回覆（可能是輸出長度上限不夠），已記錄用量，請再試一次。",
                stop_reason=stop_reason,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_creation_input_tokens=cache_creation_input_tokens,
                cache_read_input_tokens=cache_read_input_tokens,
                estimated_cost_usd=cost,
                elapsed_seconds=elapsed,
                raw_content_blocks=raw_blocks,
            )

        post_status = self.get_budget_status(now=now)
        return LLMResponse(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            estimated_cost_usd=cost,
            stop_reason=stop_reason,
            elapsed_seconds=elapsed,
            raw_content_blocks=raw_blocks,
            budget_warning=post_status.warning_message,
        )
