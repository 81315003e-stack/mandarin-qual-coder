"""規則積木編譯、詞形正規化、白話說明與安全正規表達式比對（M3，純函式）。

功能要點：
- 積木類型：`any_of`（包含任一詞）、`co_occur`（兩組詞在 N 字以內同時出現）、
  `exclude`（前後 N 字內出現某些詞就不算；可附掛於正向積木或作為獨立排除積木）、
  `raw`（專家手動編輯的 regex 原文，白話說明固定顯示「已手動編輯」）。
- 詞形變化與正規化：
  - 繁簡轉換：`opencc-python-reimplemented`（`s2tw`，並保留原文 offset 對應）。
  - 全形／半形：沿用 `qualcoder.normalize.normalize_for_matching`。
  - 康熙部首／相容表意字：沿用 `qualcoder.importers.pdf.fix_radical_lookalikes`。
- 安全執行：使用 `regex` 套件並設定 `timeout`，防止災難性回溯卡死；無效語法回報清楚錯誤。
- 比對在正規化後的文字上進行，回報精確的「原文 offset」與「原文引句」。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
import re

import regex
from opencc import OpenCC
from pydantic import BaseModel

from qualcoder.codebook.models import NormalizationOptions, RuleSpec
from qualcoder.importers.pdf import fix_radical_lookalikes
from qualcoder.normalize import normalize_for_matching

DEFAULT_REGEX_TIMEOUT_SECONDS = 0.5


class RuleError(ValueError):
    """規則編譯或比對錯誤的基底例外。"""


class RegexSyntaxError(RuleError):
    """正規表達式語法無效或規則積木缺少必要欄位。"""


class RegexTimeoutError(RuleError):
    """正規表達式比對逾時（保護系統免於災難性回溯卡死）。"""


@dataclass(frozen=True)
class NormalizedText:
    """保存原文、正規化後文字與每個正規化字元對應回原文的 (start, end) 區間。"""

    original: str
    normalized: str
    char_map: tuple[tuple[int, int], ...]

    def map_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """將正規化文字上的 [norm_start, norm_end) 對應回原文精確 offset。"""
        if not self.char_map:
            return 0, 0
        n = len(self.char_map)
        clamped_start = max(0, min(norm_start, n))
        clamped_end = max(clamped_start, min(norm_end, n))
        if clamped_start == clamped_end:
            if clamped_start < n:
                pos = self.char_map[clamped_start][0]
            else:
                pos = len(self.original)
            return pos, pos
        orig_start = self.char_map[clamped_start][0]
        orig_end = self.char_map[clamped_end - 1][1]
        return orig_start, orig_end


class RuleMatchSpan(BaseModel):
    """單筆規則命中（回報原文 offset 與原文引句）。"""

    rule_id: str
    start: int
    end: int
    matched_text: str
    context: str = ""


class RuleValidationResult(BaseModel):
    """規則驗證結果，供 UI 與測試在不當機的前提下檢視編譯狀態。"""

    valid: bool
    pattern: str = ""
    explanation: str = ""
    error: str | None = None


class RuleExecutionError(BaseModel):
    """單條規則執行失敗時的結構化錯誤資訊（語法錯誤或逾時）。"""

    rule_id: str
    error_type: str
    message: str


@lru_cache(maxsize=2)
def _get_opencc(config: str = "s2tw") -> OpenCC:
    return OpenCC(config)


def normalize_text(
    text: str,
    options: NormalizationOptions | None = None,
) -> NormalizedText:
    """依規則選項對文字進行正規化，同時維護每個字元對應回原文的 offset 映射。"""
    opts = options or NormalizationOptions()
    cur = text

    if opts.fix_radicals:
        cur, _ = fix_radical_lookalikes(cur)
    if opts.normalize_fullwidth:
        cur = normalize_for_matching(cur)

    if not opts.convert_simplified:
        char_map = tuple((i, i + 1) for i in range(len(cur)))
        return NormalizedText(original=text, normalized=cur, char_map=char_map)

    cc = _get_opencc("s2tw")
    converted = cc.convert(cur)
    if len(converted) == len(cur):
        char_map = tuple((i, i + 1) for i in range(len(cur)))
        return NormalizedText(original=text, normalized=converted, char_map=char_map)

    # 防禦性後備：若 OpenCC 對極少數序列產生非 1:1 長度，改以逐字轉換確保 offset 不位移
    out_chars: list[str] = []
    mapping: list[tuple[int, int]] = []
    for idx, ch in enumerate(cur):
        rep = cc.convert(ch)
        if not rep:
            continue
        for sub_ch in rep:
            out_chars.append(sub_ch)
            mapping.append((idx, idx + 1))
    return NormalizedText(original=text, normalized="".join(out_chars), char_map=tuple(mapping))


def _normalize_terms(terms: list[str], options: NormalizationOptions) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for term in terms:
        raw = term.strip()
        if not raw:
            continue
        norm = normalize_text(raw, options).normalized
        if norm and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    # 較長的詞排在前面，避免短詞搶先命中
    cleaned.sort(key=len, reverse=True)
    return cleaned


def _alt_group(terms: list[str]) -> str:
    return "(?:" + "|".join(regex.escape(t) for t in terms) + ")"


def _wrap_exclusion(core_pattern: str, exclude_terms: list[str], distance: int) -> str:
    if not exclude_terms:
        return core_pattern
    excl_group = _alt_group(exclude_terms)
    return (
        f"(?<!{excl_group}.{{0,{distance}}})"
        f"(?!{excl_group})"
        f"{core_pattern}"
        f"(?<!{excl_group})"
        f"(?!.{{0,{distance}}}{excl_group})"
    )


def compile_rule_pattern(rule: RuleSpec) -> str:
    """將 RuleSpec 編譯為 regex 字串（不驗證語法合法性以外之執行）。"""
    if rule.is_raw or rule.kind == "raw":
        pat = (rule.raw_pattern or "").strip()
        if not pat:
            raise RegexSyntaxError("手動編輯的正規表達式（raw regex）不可為空。")
        return pat

    opts = rule.normalization

    if rule.kind == "any_of":
        norm_terms = _normalize_terms(rule.terms, opts)
        if not norm_terms:
            raise RegexSyntaxError("「包含任一詞」規則至少需要輸入一個關鍵詞。")
        core = _alt_group(norm_terms)
        norm_excl = _normalize_terms(rule.exclude_terms, opts)
        return _wrap_exclusion(core, norm_excl, rule.exclude_distance)

    if rule.kind == "co_occur":
        norm_a = _normalize_terms(rule.terms, opts)
        norm_b = _normalize_terms(rule.co_terms, opts)
        if not norm_a or not norm_b:
            raise RegexSyntaxError("「兩組詞距離內同時出現」規則需要同時填寫第一組詞與第二組詞。")
        a_grp = _alt_group(norm_a)
        b_grp = _alt_group(norm_b)
        d = rule.co_distance
        core = f"(?:{a_grp}(?=.{{0,{d}}}{b_grp})|(?<={b_grp}.{{0,{d}}}){a_grp})"
        norm_excl = _normalize_terms(rule.exclude_terms, opts)
        return _wrap_exclusion(core, norm_excl, rule.exclude_distance)

    if rule.kind == "exclude":
        norm_excl = _normalize_terms(rule.exclude_terms, opts)
        if not norm_excl:
            raise RegexSyntaxError("「排除」規則至少需要輸入一個排除詞。")
        excl_grp = _alt_group(norm_excl)
        d = rule.exclude_distance
        return f"(?<!{excl_grp}.{{0,{d}}})(?!.{{0,{d}}}{excl_grp})"

    raise RegexSyntaxError(f"不支援的規則類型：{rule.kind}")


def _regex_flags(rule: RuleSpec) -> int:
    flags = regex.DOTALL
    if rule.normalization.case_insensitive:
        flags |= regex.IGNORECASE
    return flags


def compile_regex_for_rule(rule: RuleSpec) -> regex.Pattern[str]:
    """編譯規則為 `regex.Pattern`，無效語法時拋出清楚的 `RegexSyntaxError`。"""
    pattern_str = compile_rule_pattern(rule)
    try:
        return regex.compile(pattern_str, flags=_regex_flags(rule))
    except regex.error as exc:
        raise RegexSyntaxError(f"正規表達式語法錯誤：{exc}") from exc


def explain_rule(rule: RuleSpec) -> str:
    """產生規則積木的白話中文說明；手動編輯過的 raw 規則固定顯示「已手動編輯」。"""
    if rule.is_raw or rule.kind == "raw":
        return "已手動編輯"

    if rule.kind == "any_of":
        terms_text = "／".join(rule.terms) if rule.terms else "（未設定）"
        base = f"出現『{terms_text}』"
        if rule.exclude_terms:
            excl_text = "／".join(rule.exclude_terms)
            base += f"，但前後 {rule.exclude_distance} 字內沒有『{excl_text}』"
        return base

    if rule.kind == "co_occur":
        a_text = "／".join(rule.terms) if rule.terms else "（未設定）"
        b_text = "／".join(rule.co_terms) if rule.co_terms else "（未設定）"
        base = f"出現『{a_text}』，而且前後 {rule.co_distance} 字內有『{b_text}』"
        if rule.exclude_terms:
            excl_text = "／".join(rule.exclude_terms)
            base += f"，但前後 {rule.exclude_distance} 字內沒有『{excl_text}』"
        return base

    if rule.kind == "exclude":
        excl_text = "／".join(rule.exclude_terms) if rule.exclude_terms else "（未設定）"
        return f"排除：前後 {rule.exclude_distance} 字內出現『{excl_text}』就不算"

    return "未知規則類型"


def explain_normalization(options: NormalizationOptions) -> str:
    """回傳詞形變化選項的簡短說明。"""
    enabled: list[str] = []
    if options.convert_simplified:
        enabled.append("繁簡轉換")
    if options.normalize_fullwidth:
        enabled.append("全形半形")
    if options.fix_radicals:
        enabled.append("康熙部首異體")
    if options.case_insensitive:
        enabled.append("忽略英文大小寫")
    return "、".join(enabled) if enabled else "完全逐字比對（未啟用詞形正規化）"


def validate_rule(rule: RuleSpec) -> RuleValidationResult:
    """安全驗證單條規則是否可編譯，回傳結構化結果（不拋出未處理例外）。"""
    explanation = explain_rule(rule)
    try:
        pattern_str = compile_rule_pattern(rule)
        compile_regex_for_rule(rule)
        return RuleValidationResult(valid=True, pattern=pattern_str, explanation=explanation)
    except RegexSyntaxError as exc:
        return RuleValidationResult(
            valid=False,
            pattern=(rule.raw_pattern or "") if (rule.is_raw or rule.kind == "raw") else "",
            explanation=explanation,
            error=str(exc),
        )


def make_raw_rule_from_edit(rule: RuleSpec, edited_pattern: str) -> RuleSpec:
    """當專家展開並手動修改 regex 原文時，回傳標記為 raw 的新規則物件。"""
    return rule.model_copy(
        update={
            "kind": "raw",
            "is_raw": True,
            "raw_pattern": edited_pattern.strip(),
        }
    )


def _extract_context(text: str, start: int, end: int, radius: int) -> str:
    ctx_start = max(0, start - radius)
    ctx_end = min(len(text), end + radius)
    prefix = "…" if ctx_start > 0 else ""
    suffix = "…" if ctx_end < len(text) else ""
    return f"{prefix}{text[ctx_start:ctx_end]}{suffix}"


def match_rule_on_text(
    rule: RuleSpec,
    text: str,
    *,
    timeout: float = DEFAULT_REGEX_TIMEOUT_SECONDS,
    context_radius: int = 25,
) -> list[RuleMatchSpan]:
    """在正規化文字上執行單條正向規則比對，並回報原文 offset 與原文引句。

    注意：獨立的 `exclude` 規則不會單獨產生正向命中，請搭配 `match_code_rules_on_text` 使用。
    """
    if not rule.enabled or rule.kind == "exclude":
        return []

    compiled = compile_regex_for_rule(rule)
    norm_text = normalize_text(text, rule.normalization)

    spans: list[RuleMatchSpan] = []
    try:
        for match in compiled.finditer(norm_text.normalized, timeout=timeout):
            orig_start, orig_end = norm_text.map_span(match.start(), match.end())
            spans.append(
                RuleMatchSpan(
                    rule_id=rule.id,
                    start=orig_start,
                    end=orig_end,
                    matched_text=text[orig_start:orig_end],
                    context=_extract_context(text, orig_start, orig_end, context_radius),
                )
            )
    except TimeoutError as exc:
        raise RegexTimeoutError(
            f"規則「{rule.id}」比對逾時（超過 {timeout:.2f} 秒），請簡化正規表達式以避免災難性回溯。"
        ) from exc
    except regex.error as exc:
        raise RegexSyntaxError(f"規則「{rule.id}」執行失敗：{exc}") from exc

    return spans


def _is_excluded_by_standalone_rule(
    span: RuleMatchSpan,
    text: str,
    excl_rule: RuleSpec,
    *,
    timeout: float,
) -> bool:
    """判斷某個正向命中是否在獨立排除規則的「前後 N 字」範圍內出現排除詞。"""
    norm_excl = _normalize_terms(excl_rule.exclude_terms, excl_rule.normalization)
    if not norm_excl:
        return False

    window_start = max(0, span.start - excl_rule.exclude_distance)
    window_end = min(len(text), span.end + excl_rule.exclude_distance)
    window_norm = normalize_text(text[window_start:window_end], excl_rule.normalization).normalized

    pattern = regex.compile(_alt_group(norm_excl), flags=_regex_flags(excl_rule))
    try:
        return pattern.search(window_norm, timeout=timeout) is not None
    except TimeoutError as exc:
        raise RegexTimeoutError(
            f"排除規則「{excl_rule.id}」比對逾時（超過 {timeout:.2f} 秒）。"
        ) from exc


def match_code_rules_on_text(
    rules: list[RuleSpec],
    text: str,
    *,
    timeout: float = DEFAULT_REGEX_TIMEOUT_SECONDS,
    context_radius: int = 25,
) -> tuple[list[RuleMatchSpan], list[RuleExecutionError]]:
    """對同一代碼的所有啟用規則執行比對，套用獨立排除規則，並安全收集錯誤而不中斷。"""
    positive_rules = [r for r in rules if r.enabled and r.kind != "exclude"]
    exclude_rules = [r for r in rules if r.enabled and r.kind == "exclude"]

    all_spans: list[RuleMatchSpan] = []
    errors: list[RuleExecutionError] = []

    # 先檢查獨立排除規則是否有效
    valid_exclude_rules: list[RuleSpec] = []
    for er in exclude_rules:
        check = validate_rule(er)
        if not check.valid:
            errors.append(
                RuleExecutionError(
                    rule_id=er.id,
                    error_type="syntax",
                    message=check.error or "排除規則無效",
                )
            )
        else:
            valid_exclude_rules.append(er)

    for rule in positive_rules:
        try:
            matched = match_rule_on_text(
                rule,
                text,
                timeout=timeout,
                context_radius=context_radius,
            )
        except RegexSyntaxError as exc:
            errors.append(
                RuleExecutionError(rule_id=rule.id, error_type="syntax", message=str(exc))
            )
            continue
        except RegexTimeoutError as exc:
            errors.append(
                RuleExecutionError(rule_id=rule.id, error_type="timeout", message=str(exc))
            )
            continue

        for span in matched:
            excluded = False
            for er in valid_exclude_rules:
                try:
                    if _is_excluded_by_standalone_rule(span, text, er, timeout=timeout):
                        excluded = True
                        break
                except RegexTimeoutError as exc:
                    errors.append(
                        RuleExecutionError(rule_id=er.id, error_type="timeout", message=str(exc))
                    )
            if not excluded:
                all_spans.append(span)

    all_spans.sort(key=lambda s: (s.start, s.end, s.rule_id))
    return all_spans, errors


_INCLUSION_SENTENCE_PUNCT_RE = re.compile(r"[。！？?!；;]")
_INCLUSION_SPLIT_RE = re.compile(r"[、，,／/\s]+")
_OUTER_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (
    ("「", "」"),
    ("『", "』"),
    ('"', '"'),
    ("'", "'"),
)


def has_enabled_rules(rules: Sequence[RuleSpec]) -> bool:
    """檢查規則清單中是否至少有一條啟用中（enabled=True）的規則。"""
    return any(r.enabled for r in rules)


def _strip_outer_quotes(token: str) -> str:
    cur = token.strip()
    changed = True
    while changed and len(cur) >= 2:
        changed = False
        for left, right in _OUTER_QUOTE_PAIRS:
            if cur.startswith(left) and cur.endswith(right):
                cur = cur[len(left) : -len(right)].strip()
                changed = True
                break
    return cur


def parse_inclusion_keywords(text: str, *, max_term_length: int = 8) -> list[str]:
    """判斷「納入條件」文字是否像一組短關鍵詞；若是則回傳去空白、去重後的詞清單，否則回傳空清單。

    以「、，,／/」或空白切分後，只要有一段超過 `max_term_length`（預設 8 字），
    或含句號／問號／驚嘆號／分號等句子標點，即視為自然語言說明而回傳 `[]`。
    """
    stripped = text.strip()
    if not stripped:
        return []
    if _INCLUSION_SENTENCE_PUNCT_RE.search(stripped):
        return []

    parts = _INCLUSION_SPLIT_RE.split(stripped)
    seen: set[str] = set()
    keywords: list[str] = []
    for raw_part in parts:
        token = _strip_outer_quotes(raw_part)
        if not token:
            continue
        if len(token) > max_term_length:
            return []
        if token not in seen:
            seen.add(token)
            keywords.append(token)
    return keywords


def build_keyword_rule(
    terms: Sequence[str],
    *,
    normalization: NormalizationOptions | None = None,
) -> RuleSpec:
    """由關鍵詞清單建立一條 `any_of` 規則（自動去空白、去重、沿用預設正規化選項）。

    若去空白後為空清單則拋出 `RegexSyntaxError`（同時為 `ValueError` 子類別）。
    """
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in terms:
        item = str(raw).strip()
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)

    if not cleaned:
        raise RegexSyntaxError("「包含任一詞」規則至少需要輸入一個非空白關鍵詞。")

    return RuleSpec(
        kind="any_of",
        terms=cleaned,
        normalization=normalization or NormalizationOptions(),
        enabled=True,
    )
