"""③ 引導模式核心邏輯（M4，純函式與狀態持久化）：
- 步驟 1：依 ② 方法論／框架判斷演繹／歸納／混合起點
- 步驟 2：分層抽樣試編（固定 random seed 可重現，每位受訪者／每個來源至少 1 段）與每輪新增代碼追蹤
- 步驟 3：代碼卡新手引導問句與名稱相似度提醒
- 步驟 4：純本機規則修改建議（誤抓段排除詞建議、漏抓段納入詞建議，不呼叫 AI）
- 步驟 5：五種決策點自動偵測與編碼簿實質修訂（合併／改上下層／拆分／刪除，保留歷程）
"""

from __future__ import annotations

import random
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from qualcoder.cards.schemas import MethodCard
from qualcoder.codebook.coding import (
    CodeEvaluationResult,
    remove_annotations_for_code,
    set_manual_annotation,
)
from qualcoder.codebook.models import (
    CODEBOOK_SCHEMA_VERSION,
    Code,
    Codebook,
    CodeDiffEntry,
    CodeHistoryEntry,
    ManualAnnotationStore,
    RuleSpec,
    create_code_with_history,
    descendant_code_ids,
    update_code_with_history,
)
from qualcoder.codebook.rules import build_keyword_rule
from qualcoder.codebook.storage import safe_project_slug
from qualcoder.config import ProjectPaths
from qualcoder.models import Document, Segment

# ── 步驟 5 決策點偵測閾值常數 ─────────────────────────────────────────────
COOCCURRENCE_THRESHOLD = 0.60  # 兩個代碼共現比例 > 60%
HIGH_HIT_RATE_THRESHOLD = 0.30  # 單一代碼命中 > 30% 段落
LOW_HIT_COUNT_THRESHOLD = 2  # 單一代碼命中 < 2 段
SATURATION_CONSECUTIVE_ZERO_ROUNDS = 2  # 連續兩輪試編無新代碼

# ── 步驟 3 名稱相似度閾值 ────────────────────────────────────────────────
SIMILAR_NAME_MAX_EDIT_DISTANCE = 1

# ── 步驟 4 純本機規則修改建議閾值 ────────────────────────────────────────
RULE_SUGGESTION_FP_MIN_RATIO = 0.60  # 詞出現在 ≥ 60% 的誤抓段
RULE_SUGGESTION_HIT_MAX_RATIO = 0.25  # 且在有效命中段出現比例 ≤ 25%
RULE_SUGGESTION_MISSED_MIN_RATIO = 0.50  # 詞出現在 ≥ 50% 的漏抓段（至少 2 段）

# ── 步驟 3 代碼卡新手引導問句（對應 SPEC §3.2 步驟 3 表格） ────────────────
CODE_CARD_GUIDED_PROMPTS: dict[str, dict[str, str]] = {
    "name": {
        "label": "名稱",
        "description": "簡短好記的代碼名稱",
        "prompt": "這個名稱夠簡短清楚嗎？請留意不要和其他代碼名稱太像。",
    },
    "definition": {
        "label": "定義",
        "description": "一兩句話說明核心意義",
        "prompt": "如果另一位研究者只看這兩句話，能準確判斷一段文字該不該編這個代碼嗎？",
    },
    "inclusion": {
        "label": "納入條件",
        "description": "什麼情況要編這個代碼",
        "prompt": "從你剛剛試編的段落歸納：出現哪些特徵、脈絡或說法時要編入？",
    },
    "exclusion": {
        "label": "排除條件",
        "description": "什麼情況不要編這個代碼",
        "prompt": "有沒有看起來很像、但其實不是這個概念的例子？寫下來能避免之後誤判。",
    },
    "typical_examples": {
        "label": "典型例子",
        "description": "一段代表性的去識別化原文",
        "prompt": "從你已標記的段落中挑 1–2 段最能代表這個代碼的原文。",
    },
    "borderline_examples": {
        "label": "邊界例子",
        "description": "容易猶豫、靠近邊界的原文",
        "prompt": "可從步驟 2 標記「這段很難判斷」的段落帶入，並註明最後為何納入或排除。",
    },
    "parent_id": {
        "label": "上層代碼",
        "description": "階層歸屬（選填）",
        "prompt": "這個代碼是否屬於某個較大主題／範疇的子項目？不確定可先留空。",
    },
}


class PilotRoundRecord(BaseModel):
    """單輪抽樣試編的紀錄（含隨機種子與新增代碼數，供步驟 5 飽和判斷使用）。"""

    round_number: int
    seed: int
    ratio: float
    sampled_segment_ids: list[str] = Field(default_factory=list)
    new_codes_count: int = 0
    completed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BorderlineCandidate(BaseModel):
    """步驟 2 標記為「這段很難判斷」的段落候選（可供步驟 3 一鍵帶入邊界例子）。"""

    segment_id: str
    document_id: str
    text: str
    note: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class GuidedWorkflowState(BaseModel):
    """③ 引導模式持久化進度狀態（存於 data/codebook/<專案>/guided_state.yaml）。"""

    schema_version: str = CODEBOOK_SCHEMA_VERSION
    project_name: str = "default"
    current_step: int = Field(default=1, ge=1, le=6)
    pilot_ratio: float = Field(default=0.10, gt=0.0, le=1.0)
    pilot_seed: int = 42
    current_sample_segment_ids: list[str] = Field(default_factory=list)
    current_sample_index: int = 0
    current_round_new_code_ids: list[str] = Field(default_factory=list)
    pilot_rounds: list[PilotRoundRecord] = Field(default_factory=list)
    borderline_candidates: list[BorderlineCandidate] = Field(default_factory=list)
    resolved_decision_keys: list[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def guided_state_file_path(paths: ProjectPaths, project_name: str = "default") -> Path:
    return paths.codebook_dir / safe_project_slug(project_name) / "guided_state.yaml"


def load_guided_state(paths: ProjectPaths, project_name: str = "default") -> GuidedWorkflowState:
    path = guided_state_file_path(paths, project_name)
    if not path.exists():
        return GuidedWorkflowState(project_name=project_name)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return GuidedWorkflowState.model_validate(raw)
    except Exception:
        pass
    return GuidedWorkflowState(project_name=project_name)


def save_guided_state(
    state: GuidedWorkflowState,
    paths: ProjectPaths,
) -> Path:
    out_path = guided_state_file_path(paths, state.project_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    updated = state.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    text = yaml.safe_dump(
        updated.model_dump(mode="json"),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    out_path.write_text(text, encoding="utf-8")
    return out_path


# ── 步驟 1：起點判斷 ─────────────────────────────────────────────────────


def determine_starting_approach(
    method_card: MethodCard | None,
    framework_card_ids: list[str],
) -> Literal["deductive", "inductive", "hybrid"]:
    """依 ② 所選方法論卡與框架卡判斷起點取向（演繹／歸納／混合）。"""
    has_frameworks = len(framework_card_ids) > 0
    if not has_frameworks:
        return "inductive"

    logic_text = (method_card.logic if method_card is not None else "").strip()
    mentions_deductive = "演繹" in logic_text
    mentions_inductive = "歸納" in logic_text or "混合" in logic_text
    if mentions_deductive and not mentions_inductive:
        return "deductive"
    if mentions_inductive:
        return "hybrid"
    return "deductive"


# ── 步驟 2：分層抽樣（固定 seed 可重現） ─────────────────────────────────


def stratified_sample_segments(
    documents: list[Document],
    *,
    ratio: float = 0.10,
    seed: int = 42,
    exclude_segment_ids: set[str] | None = None,
) -> list[Segment]:
    """依受訪者／來源分層抽樣約 `ratio` 比例段落。

    規則：
    - 每一個分層（每位受訪者 speaker 或每個來源文件）至少抽出 1 段（只要該層尚有可用段落）。
    - 使用固定 `random.Random(seed)` 確保完全可重現。
    - 回傳依原文件與段落序號排序後的段落清單，方便研究者順著脈絡閱讀。
    """
    if not documents:
        return []
    clamped_ratio = max(0.01, min(float(ratio), 1.0))
    excluded = set(exclude_segment_ids or set())

    strata: dict[tuple[str, str], list[Segment]] = {}
    order_index: dict[str, tuple[int, int]] = {}

    for doc_idx, doc in enumerate(documents):
        for seg in doc.segments:
            order_index[seg.segment_id] = (doc_idx, seg.index)
            if seg.segment_id in excluded:
                continue
            stratum_label = (seg.speaker or "").strip() or doc.source or doc.document_id
            stratum_key = (doc.document_id, stratum_label)
            strata.setdefault(stratum_key, []).append(seg)

    if not strata:
        return []

    rng = random.Random(seed)
    sampled: list[Segment] = []

    for key in sorted(strata.keys()):
        group = strata[key]
        k = max(1, int(round(len(group) * clamped_ratio)))
        k = min(k, len(group))
        chosen = rng.sample(group, k)
        sampled.extend(chosen)

    sampled.sort(key=lambda s: order_index.get(s.segment_id, (0, s.index)))
    return sampled


# ── 步驟 3：代碼名稱相似度檢查 ───────────────────────────────────────────


def levenshtein_distance(a: str, b: str) -> int:
    """計算兩字串的編輯距離（Levenshtein distance）。"""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)

    prev_row = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        curr_row = [i]
        for j, ch_b in enumerate(b, start=1):
            cost = 0 if ch_a == ch_b else 1
            curr_row.append(
                min(
                    curr_row[-1] + 1,  # insertion
                    prev_row[j] + 1,  # deletion
                    prev_row[j - 1] + cost,  # substitution
                )
            )
        prev_row = curr_row
    return prev_row[-1]


def find_similar_code_names(
    target_code: Code,
    all_codes: list[Code],
    *,
    max_edit_distance: int = SIMILAR_NAME_MAX_EDIT_DISTANCE,
) -> list[tuple[Code, str]]:
    """找出與目標代碼名稱過於相似的其他代碼（編輯距離小或互為子字串）。"""
    target_name = target_code.name.strip()
    if not target_name:
        return []

    similar: list[tuple[Code, str]] = []
    target_low = target_name.lower()

    for other in all_codes:
        if other.id == target_code.id:
            continue
        other_name = other.name.strip()
        if not other_name:
            continue
        other_low = other_name.lower()

        if target_low == other_low:
            similar.append((other, "與此代碼名稱完全相同"))
            continue

        if len(target_low) >= 2 and len(other_low) >= 2:
            if target_low in other_low or other_low in target_low:
                similar.append((other, "兩者名稱互為包含（子字串），容易混淆"))
                continue

        dist = levenshtein_distance(target_low, other_low)
        if dist <= max_edit_distance:
            similar.append((other, f"名稱僅相差 {dist} 個字元，容易混淆"))

    return similar


# ── 步驟 4：純本機規則修改建議（不呼叫 AI） ──────────────────────────────

_CHINESE_STOP_CHARS = set(
    "的了是在我們這那有就也都也很會要說個不一人來去把被給讓跟和與或但而因為所以如果雖然可是卻只才把將從對向於到著過嗎呢吧啊喔啦嘛呀"
    "這段那個什麼怎麼為什麼可以能夠應該已經正在比較非常特別比較還是就是不是沒有"
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_ALPHA_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}")


class RuleSuggestion(BaseModel):
    """純本機計算產生的單筆規則調整建議（僅提示，使用者按採用才修改規則）。"""

    suggestion_type: Literal["add_exclude", "add_include"]
    term: str
    count: int
    total: int
    ratio: float
    message: str


def _extract_candidate_terms(text: str) -> set[str]:
    """從段落文字抽取候選 2–4 字中文詞片段與英數詞（純本機、無外部斷詞相依）。"""
    terms: set[str] = set()

    for run in _CJK_RUN_RE.findall(text):
        # 依高頻停用字切開，降低無意義碎片
        sub_chunks = re.split(f"[{''.join(re.escape(c) for c in _CHINESE_STOP_CHARS)}]+", run)
        for chunk in sub_chunks:
            if len(chunk) < 2:
                continue
            max_n = min(4, len(chunk))
            for n in range(2, max_n + 1):
                for i in range(len(chunk) - n + 1):
                    gram = chunk[i : i + n]
                    if gram[0] in _CHINESE_STOP_CHARS or gram[-1] in _CHINESE_STOP_CHARS:
                        continue
                    terms.add(gram)

    for tok in _ALPHA_TOKEN_RE.findall(text):
        terms.add(tok.lower())

    return terms


def _prune_overlapping_terms(
    ranked: list[tuple[str, int]],
    *,
    max_items: int = 5,
) -> list[tuple[str, int]]:
    """移除被更高頻或同頻較佳詞覆蓋的重複子字串，避免一次跳出過多重複片段。"""
    selected: list[tuple[str, int]] = []
    for term, cnt in ranked:
        redundant = False
        for chosen_term, chosen_cnt in selected:
            if cnt <= chosen_cnt and (term in chosen_term or chosen_term in term):
                redundant = True
                break
        if not redundant:
            selected.append((term, cnt))
        if len(selected) >= max_items:
            break
    return selected


def _existing_code_terms(code: Code) -> tuple[set[str], set[str]]:
    positive: set[str] = set()
    excluded: set[str] = set()
    for rule in code.rules:
        if not rule.enabled:
            continue
        positive.update(t.strip().lower() for t in rule.terms if t.strip())
        positive.update(t.strip().lower() for t in rule.co_terms if t.strip())
        excluded.update(t.strip().lower() for t in rule.exclude_terms if t.strip())
    return positive, excluded


def suggest_rule_modifications(
    code: Code,
    evaluation: CodeEvaluationResult,
    *,
    fp_min_ratio: float = RULE_SUGGESTION_FP_MIN_RATIO,
    hit_max_ratio: float = RULE_SUGGESTION_HIT_MAX_RATIO,
    missed_min_ratio: float = RULE_SUGGESTION_MISSED_MIN_RATIO,
    max_per_type: int = 4,
) -> list[RuleSuggestion]:
    """純本機分析誤抓與漏抓段落，提出規則修改建議（不呼叫 AI，僅源自使用者已標記段落）。

    - 排除詞建議：出現在 ≥ 60% 誤抓段且極少出現在有效命中段（≤ 25%）的詞。
    - 納入詞建議：共同出現在 ≥ 50% 漏抓段（至少 2 段）的詞。
    """
    suggestions: list[RuleSuggestion] = []
    existing_pos, existing_excl = _existing_code_terms(code)

    # 1. 誤抓段 → 排除詞建議
    fps = evaluation.false_positives
    hits = evaluation.hits
    if fps:
        fp_counts: Counter[str] = Counter()
        for seg in fps:
            for term in _extract_candidate_terms(seg.text):
                fp_counts[term] += 1

        hit_counts: Counter[str] = Counter()
        for seg in hits:
            for term in _extract_candidate_terms(seg.text):
                hit_counts[term] += 1

        min_fp_count = 2 if len(fps) >= 2 else 1
        fp_candidates: list[tuple[str, int]] = []
        for term, cnt in fp_counts.items():
            if cnt < min_fp_count:
                continue
            fp_ratio = cnt / len(fps)
            if fp_ratio < fp_min_ratio:
                continue
            hit_ratio = (hit_counts.get(term, 0) / len(hits)) if hits else 0.0
            if hit_ratio > hit_max_ratio:
                continue
            low = term.lower()
            if low in existing_pos or low in existing_excl:
                continue
            # 排除已是現有正向詞的子字串或超字串（避免把主關鍵詞誤當排除詞）
            if any(low in p or p in low for p in existing_pos if len(p) >= 2):
                continue
            fp_candidates.append((term, cnt))

        # 排序：出現次數高 → 詞長適中（偏好 2–3 字實詞）
        fp_candidates.sort(key=lambda x: (-x[1], abs(len(x[0]) - 2), x[0]))
        for term, cnt in _prune_overlapping_terms(fp_candidates, max_items=max_per_type):
            ratio = cnt / len(fps)
            suggestions.append(
                RuleSuggestion(
                    suggestion_type="add_exclude",
                    term=term,
                    count=cnt,
                    total=len(fps),
                    ratio=round(ratio, 4),
                    message=f"這 {cnt} 段誤抓（共 {len(fps)} 段）都含「{term}」，要加排除詞嗎？",
                )
            )

    # 2. 漏抓段 → 納入詞建議
    missed = evaluation.missed
    if len(missed) >= 2:
        missed_counts: Counter[str] = Counter()
        for seg in missed:
            for term in _extract_candidate_terms(seg.text):
                missed_counts[term] += 1

        missed_candidates: list[tuple[str, int]] = []
        for term, cnt in missed_counts.items():
            if cnt < 2:
                continue
            m_ratio = cnt / len(missed)
            if m_ratio < missed_min_ratio:
                continue
            low = term.lower()
            if low in existing_pos or low in existing_excl:
                continue
            missed_candidates.append((term, cnt))

        missed_candidates.sort(key=lambda x: (-x[1], abs(len(x[0]) - 2), x[0]))
        for term, cnt in _prune_overlapping_terms(missed_candidates, max_items=max_per_type):
            ratio = cnt / len(missed)
            suggestions.append(
                RuleSuggestion(
                    suggestion_type="add_include",
                    term=term,
                    count=cnt,
                    total=len(missed),
                    ratio=round(ratio, 4),
                    message=f"有 {cnt} 段漏抓（共 {len(missed)} 段）都出現「{term}」，要不要加入這個詞？",
                )
            )

    return suggestions


def suggest_include_terms_from_texts(
    code: Code,
    texts: list[str],
    *,
    min_ratio: float = RULE_SUGGESTION_MISSED_MIN_RATIO,
    max_items: int = 5,
    source_label: str = "已接受的 AI 候選",
) -> list[RuleSuggestion]:
    """重用本機 2–4 字 n-gram 建議邏輯，從一組段落文字中找出尚未納入規則的常見詞彙。

    - 若有 ≥ 2 段文字，預設要求至少出現在 2 段且達 `min_ratio`（或降階取高頻詞）。
    - 若僅 1 段文字，仍可找出候選實詞（至少 1 段）供研究者參考（使用者按採用才修改規則）。
    """
    cleaned_texts = [t.strip() for t in texts if t and t.strip()]
    if not cleaned_texts:
        return []

    existing_pos, existing_excl = _existing_code_terms(code)
    term_counts: Counter[str] = Counter()
    for txt in cleaned_texts:
        for term in _extract_candidate_terms(txt):
            term_counts[term] += 1

    total = len(cleaned_texts)
    min_count = 2 if total >= 2 else 1
    candidates: list[tuple[str, int]] = []
    for term, cnt in term_counts.items():
        if cnt < min_count:
            continue
        ratio = cnt / total
        if total >= 2 and ratio < min_ratio:
            continue
        low = term.lower()
        if low in existing_pos or low in existing_excl:
            continue
        candidates.append((term, cnt))

    candidates.sort(key=lambda x: (-x[1], abs(len(x[0]) - 2), x[0]))
    suggestions: list[RuleSuggestion] = []
    for term, cnt in _prune_overlapping_terms(candidates, max_items=max_items):
        ratio = cnt / total
        suggestions.append(
            RuleSuggestion(
                suggestion_type="add_include",
                term=term,
                count=cnt,
                total=total,
                ratio=round(ratio, 4),
                message=f"在 {cnt} 段{source_label}（共 {total} 段）都出現「{term}」，要不要把這個詞加進規則？",
            )
        )
    return suggestions


def apply_rule_suggestion(
    code: Code,
    suggestion: RuleSuggestion,
    *,
    reason: str = "",
) -> tuple[Code, list[CodeDiffEntry]]:
    """將使用者明確按下「採用」的規則建議套用至代碼規則中，並更新代碼歷程。"""
    new_rules = list(code.rules)
    term = suggestion.term.strip()

    if suggestion.suggestion_type == "add_exclude":
        # 優先附掛於既有的啟用 exclude 規則，若無則新增獨立排除規則
        updated_existing = False
        for idx, rule in enumerate(new_rules):
            if rule.enabled and rule.kind == "exclude":
                if term not in rule.exclude_terms:
                    new_rules[idx] = rule.model_copy(
                        update={"exclude_terms": [*rule.exclude_terms, term]}
                    )
                updated_existing = True
                break
        if not updated_existing:
            new_rules.append(
                RuleSpec(
                    kind="exclude",
                    exclude_terms=[term],
                    exclude_distance=30,
                    enabled=True,
                )
            )
        final_reason = reason.strip() or f"採用本機建議：加入排除詞「{term}」"
    else:
        # 納入詞：優先加入第一條啟用的 any_of 規則，若無則新建一條 any_of 規則
        updated_existing = False
        for idx, rule in enumerate(new_rules):
            if rule.enabled and rule.kind == "any_of" and not rule.is_raw:
                if term not in rule.terms:
                    new_rules[idx] = rule.model_copy(update={"terms": [*rule.terms, term]})
                updated_existing = True
                break
        if not updated_existing:
            new_rules.append(build_keyword_rule([term]))
        final_reason = reason.strip() or f"採用本機建議：加入納入詞「{term}」"

    candidate = code.model_copy(update={"rules": new_rules})
    return update_code_with_history(code, candidate, reason=final_reason)


# ── 步驟 5：五種決策點偵測與實質編碼簿修改 ───────────────────────────────


class DecisionPoint(BaseModel):
    """步驟 5 偵測到的單一決策點（對應 SPEC §3.2 步驟 5 表格）。"""

    key: str
    detection_type: Literal[
        "cooccurrence_high",
        "hit_rate_high",
        "hit_count_low",
        "missing_exclusion",
        "saturation_reached",
    ]
    title: str
    question: str
    detail: str
    code_ids: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


def detect_decision_points(
    codebook: Codebook,
    evaluations: dict[str, CodeEvaluationResult],
    *,
    total_segments: int,
    pilot_rounds: list[PilotRoundRecord] | None = None,
    cooccurrence_threshold: float = COOCCURRENCE_THRESHOLD,
    high_hit_rate_threshold: float = HIGH_HIT_RATE_THRESHOLD,
    low_hit_count_threshold: int = LOW_HIT_COUNT_THRESHOLD,
    saturation_zero_rounds: int = SATURATION_CONSECUTIVE_ZERO_ROUNDS,
) -> list[DecisionPoint]:
    """偵測 SPEC §3.2 步驟 5 表格中的五種情況。"""
    points: list[DecisionPoint] = []
    codes = codebook.codes
    seg_sets: dict[str, set[str]] = {}
    for code in codes:
        ev = evaluations.get(code.id)
        seg_sets[code.id] = {fc.segment_id for fc in ev.final_codings} if ev else set()

    # 1. 兩個代碼共同出現的比例 > 60%
    for i in range(len(codes)):
        for j in range(i + 1, len(codes)):
            c1, c2 = codes[i], codes[j]
            # 若兩者已是直接上下層關係，不重複提醒
            if c1.parent_id == c2.id or c2.parent_id == c1.id:
                continue
            s1, s2 = seg_sets[c1.id], seg_sets[c2.id]
            if not s1 or not s2:
                continue
            inter = len(s1 & s2)
            min_size = min(len(s1), len(s2))
            overlap_ratio = inter / min_size
            jaccard = inter / len(s1 | s2)
            if overlap_ratio > cooccurrence_threshold:
                pair_ids = sorted([c1.id, c2.id])
                points.append(
                    DecisionPoint(
                        key=f"cooccur:{pair_ids[0]}:{pair_ids[1]}",
                        detection_type="cooccurrence_high",
                        title=f"高共現提醒：「{c1.name}」與「{c2.name}」",
                        question="這兩個是不是同一件事？",
                        detail=(
                            f"共同出現在 {inter} 個段落（重疊比例 {overlap_ratio * 100:.1f}%、"
                            f"Jaccard {jaccard * 100:.1f}%；「{c1.name}」共 {len(s1)} 段、「{c2.name}」共 {len(s2)} 段）。"
                        ),
                        code_ids=[c1.id, c2.id],
                        options=["合併", "維持並寫下區分", "改成上下層"],
                        metrics={
                            "shared_segments": inter,
                            "overlap_ratio": round(overlap_ratio, 4),
                            "jaccard": round(jaccard, 4),
                        },
                    )
                )

    # 2. 一個代碼命中超過 30% 的段落
    if total_segments > 0:
        for code in codes:
            cnt = len(seg_sets[code.id])
            rate = cnt / total_segments
            if rate > high_hit_rate_threshold:
                points.append(
                    DecisionPoint(
                        key=f"high_hit:{code.id}",
                        detection_type="hit_rate_high",
                        title=f"命中比例過高：「{code.name}」",
                        question="這個代碼是不是太大了？",
                        detail=(
                            f"共命中 {cnt} / {total_segments} 段（{rate * 100:.1f}%），"
                            f"超過 {high_hit_rate_threshold * 100:.0f}% 門檻。"
                        ),
                        code_ids=[code.id],
                        options=["拆分", "維持"],
                        metrics={"hit_count": cnt, "total_segments": total_segments, "hit_rate": round(rate, 4)},
                    )
                )

    # 3. 一個代碼命中少於 2 段
    for code in codes:
        cnt = len(seg_sets[code.id])
        if cnt < low_hit_count_threshold:
            points.append(
                DecisionPoint(
                    key=f"low_hit:{code.id}",
                    detection_type="hit_count_low",
                    title=f"命中段數偏少：「{code.name}」",
                    question="要保留嗎？",
                    detail=f"目前僅編碼到 {cnt} 段（少於 {low_hit_count_threshold} 段）。",
                    code_ids=[code.id],
                    options=["保留（罕見但重要）", "併入其他代碼", "刪除"],
                    metrics={"hit_count": cnt},
                )
            )

    # 4. 代碼沒有排除條件
    for code in codes:
        if not code.exclusion.strip():
            points.append(
                DecisionPoint(
                    key=f"no_exclusion:{code.id}",
                    detection_type="missing_exclusion",
                    title=f"尚未填寫排除條件：「{code.name}」",
                    question="有沒有容易混淆的情況？",
                    detail="目前此代碼的「排除條件」為空白，建議補上不應編入的邊界情況。",
                    code_ids=[code.id],
                    options=["補上", "略過"],
                    metrics={},
                )
            )

    # 5. 連續兩輪試編都沒出現新代碼
    rounds = pilot_rounds or []
    if len(rounds) >= saturation_zero_rounds:
        recent = rounds[-saturation_zero_rounds:]
        if all(r.new_codes_count == 0 for r in recent):
            round_nums = [r.round_number for r in recent]
            points.append(
                DecisionPoint(
                    key=f"saturation:r{recent[-1].round_number}",
                    detection_type="saturation_reached",
                    title="試編飽和提醒（連續兩輪無新代碼）",
                    question="可能接近飽和，要開始全量編碼嗎？",
                    detail=(
                        f"第 {'、'.join(str(n) for n in round_nums)} 輪試編皆未新增任何代碼，"
                        "代表目前編碼簿對資料的覆蓋可能已趨近穩定。"
                    ),
                    code_ids=[],
                    options=["開始全量編碼", "再試編一輪"],
                    metrics={"recent_rounds": round_nums},
                )
            )

    return points


def merge_codes(
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    *,
    keep_code_id: str,
    merge_code_id: str,
    reason: str,
) -> tuple[Codebook, ManualAnnotationStore]:
    """將 `merge_code_id` 合併進 `keep_code_id`，保留歷程、轉移規則／例子／子代碼與人工標記。"""
    if keep_code_id == merge_code_id:
        raise ValueError("保留代碼與被合併代碼不可相同。")

    keep = codebook.get_code(keep_code_id)
    merged = codebook.get_code(merge_code_id)

    def _join_text(a: str, b: str) -> str:
        a_s, b_s = a.strip(), b.strip()
        if not b_s or b_s in a_s:
            return a_s
        if not a_s:
            return b_s
        return f"{a_s}\n（合併自「{merged.name}」）：{b_s}"

    # 合併規則（避免重複 id）
    existing_rule_ids = {r.id for r in keep.rules}
    merged_rules = list(keep.rules)
    for r in merged.rules:
        if r.id in existing_rule_ids:
            new_rid = f"{r.id}_m"
            suffix = 2
            while new_rid in existing_rule_ids:
                new_rid = f"{r.id}_m{suffix}"
                suffix += 1
            existing_rule_ids.add(new_rid)
            merged_rules.append(r.model_copy(update={"id": new_rid}))
        else:
            existing_rule_ids.add(r.id)
            merged_rules.append(r)

    # 合併例子（去重）
    seen_typ = {(e.segment_id, e.quote) for e in keep.typical_examples}
    typ_examples = list(keep.typical_examples)
    for ex in merged.typical_examples:
        if (ex.segment_id, ex.quote) not in seen_typ:
            typ_examples.append(ex)
            seen_typ.add((ex.segment_id, ex.quote))

    seen_bdr = {(e.segment_id, e.quote) for e in keep.borderline_examples}
    bdr_examples = list(keep.borderline_examples)
    for ex in merged.borderline_examples:
        if (ex.segment_id, ex.quote) not in seen_bdr:
            bdr_examples.append(ex)
            seen_bdr.add((ex.segment_id, ex.quote))

    hist_entry = CodeHistoryEntry(
        action="merged",
        changes=[
            CodeDiffEntry(
                field="merge",
                before={"merged_code_id": merged.id, "merged_code_name": merged.name},
                after={"keep_code_id": keep.id, "keep_code_name": keep.name},
                summary=f"合併代碼「{merged.name}」（{merged.id}）進入「{keep.name}」",
            )
        ],
        reason=reason.strip(),
    )

    updated_keep = keep.model_copy(
        update={
            "definition": _join_text(keep.definition, merged.definition),
            "inclusion": _join_text(keep.inclusion, merged.inclusion),
            "exclusion": _join_text(keep.exclusion, merged.exclusion),
            "typical_examples": typ_examples,
            "borderline_examples": bdr_examples,
            "rules": merged_rules,
            "history": [*keep.history, hist_entry],
            # 若 keep 的上層正好是被合併代碼，改掛為被合併代碼原本的上層
            "parent_id": merged.parent_id if keep.parent_id == merged.id else keep.parent_id,
        }
    )

    new_codes: list[Code] = []
    for c in codebook.codes:
        if c.id == merge_code_id:
            continue
        if c.id == keep_code_id:
            new_codes.append(updated_keep)
            continue
        if c.parent_id == merge_code_id:
            new_codes.append(c.model_copy(update={"parent_id": keep_code_id}))
        else:
            new_codes.append(c)

    updated_cb = Codebook.model_validate(
        codebook.model_copy(update={"codes": new_codes}).model_dump()
    )

    # 轉移人工標記（不覆蓋 keep 既有標記）
    keep_seg_ids = {a.segment_id for a in annotations.annotations if a.code_id == keep_code_id}
    new_ann_store = annotations
    for ann in list(annotations.annotations):
        if ann.code_id == merge_code_id and ann.segment_id not in keep_seg_ids:
            new_ann_store = set_manual_annotation(
                new_ann_store,
                code_id=keep_code_id,
                document_id=ann.document_id,
                segment_id=ann.segment_id,
                label=ann.label,
                note=ann.note or f"合併自「{merged.name}」",
                source=ann.source,
            )
            keep_seg_ids.add(ann.segment_id)
    new_ann_store = remove_annotations_for_code(new_ann_store, merge_code_id)

    return updated_cb, new_ann_store


def set_code_parent(
    codebook: Codebook,
    *,
    child_code_id: str,
    parent_code_id: str | None,
    reason: str,
) -> Codebook:
    """調整代碼的上下層關係並記錄歷程（自動檢查循環參照）。"""
    child = codebook.get_code(child_code_id)
    if parent_code_id is not None:
        codebook.get_code(parent_code_id)
        if parent_code_id == child_code_id or parent_code_id in descendant_code_ids(
            child_code_id, codebook.codes
        ):
            raise ValueError("無法設定此上下層關係：會造成代碼階層循環參照。")

    candidate = child.model_copy(update={"parent_id": parent_code_id})
    updated_child, _ = update_code_with_history(child, candidate, reason=reason)
    new_codes = [updated_child if c.id == child_code_id else c for c in codebook.codes]
    return Codebook.model_validate(codebook.model_copy(update={"codes": new_codes}).model_dump())


def split_code(
    codebook: Codebook,
    *,
    source_code_id: str,
    new_subcodes: list[tuple[str, str, str]],
    keep_source_as_parent: bool = True,
    reason: str,
) -> Codebook:
    """將一個過大的代碼拆分為多個子代碼（每個 tuple 為 `(id, name, definition)`），保留歷程。"""
    source = codebook.get_code(source_code_id)
    if len(new_subcodes) < 2:
        raise ValueError("拆分代碼至少需要建立 2 個新代碼。")

    existing_ids = {c.id for c in codebook.codes}
    created: list[Code] = []
    for cid, cname, cdef in new_subcodes:
        clean_id = cid.strip()
        clean_name = cname.strip()
        if not clean_id or not clean_name:
            raise ValueError("拆分出的每個代碼都必須填寫 ID 與名稱。")
        if clean_id in existing_ids:
            raise ValueError(f"代碼 ID「{clean_id}」已存在，請改用其他 ID。")
        existing_ids.add(clean_id)
        raw = Code(
            id=clean_id,
            name=clean_name,
            definition=cdef.strip(),
            parent_id=source.id if keep_source_as_parent else source.parent_id,
            origin="inductive",
        )
        created.append(
            create_code_with_history(
                raw,
                reason=reason.strip() or f"自代碼「{source.name}」拆分建立",
                action="created_from_split",
            )
        )

    split_hist = CodeHistoryEntry(
        action="split",
        changes=[
            CodeDiffEntry(
                field="split",
                before=source.id,
                after=[c.id for c in created],
                summary="拆分為：" + "、".join(f"{c.name}({c.id})" for c in created),
            )
        ],
        reason=reason.strip(),
    )
    updated_source = source.model_copy(update={"history": [*source.history, split_hist]})

    new_codes: list[Code] = []
    for c in codebook.codes:
        if c.id == source.id:
            if keep_source_as_parent:
                new_codes.append(updated_source)
                new_codes.extend(created)
            else:
                new_codes.extend(created)
        else:
            if not keep_source_as_parent and c.parent_id == source.id:
                new_codes.append(c.model_copy(update={"parent_id": source.parent_id}))
            else:
                new_codes.append(c)

    return Codebook.model_validate(codebook.model_copy(update={"codes": new_codes}).model_dump())


def delete_code_from_codebook(
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    *,
    code_id: str,
) -> tuple[Codebook, ManualAnnotationStore]:
    """刪除指定代碼，將其子代碼安全掛回上層，並清除對應人工標記。"""
    target = codebook.get_code(code_id)
    remaining: list[Code] = []
    for c in codebook.codes:
        if c.id == code_id:
            continue
        if c.parent_id == code_id:
            remaining.append(c.model_copy(update={"parent_id": target.parent_id}))
        else:
            remaining.append(c)

    updated_cb = Codebook.model_validate(
        codebook.model_copy(update={"codes": remaining}).model_dump()
    )
    cleaned_ann = remove_annotations_for_code(annotations, code_id)
    return updated_cb, cleaned_ann
