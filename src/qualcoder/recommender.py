"""規則式方法論推薦引擎（純規則、可重現、不呼叫 AI）。

對應規格 §2.3：
- 接收 5 題決策問卷（研究問題類型、分析目標、是否有理論框架、資料特性、知識論立場［可略過］）。
- 規則集中在透明的資料結構 `RECOMMENDATION_RULES` 與 `GLOBAL_WARNING_RULES`，方便日後檢視與調校。
- 回傳 1～3 張推薦方法論卡，每張皆附「推薦理由」與「不適合之處／注意事項」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from qualcoder.cards.loader import CardRepository
from qualcoder.cards.schemas import MethodCard
from qualcoder.models import DataType, Document

QuestionType = Literal["describe_what", "understand_how", "explain_why", "test_framework"]
AnalysisGoal = Literal["describe_phenomenon", "find_themes", "build_theory", "compare_extend_theory"]
FrameworkChoice = Literal["yes_deductive", "yes_flexible", "no"]
DataSourceKind = Literal["interview", "social", "mixed"]
DocCountLevel = Literal["small", "medium", "large"]
TextLengthLevel = Literal["short", "medium", "long"]
EpistemologyStance = Literal["skip", "realist", "constructivist"]

QUESTION_TYPE_LABELS: dict[QuestionType, str] = {
    "describe_what": "描述「是什麼」（現象樣貌、經驗、觀點）",
    "understand_how": "理解「如何發生」（過程、互動、意義建構）",
    "explain_why": "解釋「為什麼」（成因、條件、關聯機制）",
    "test_framework": "檢驗或套用「既有框架」（驗證／對照既有理論概念）",
}

GOAL_LABELS: dict[AnalysisGoal, str] = {
    "describe_phenomenon": "描述現象並進行系統化分類",
    "find_themes": "找出跨資料的核心主題與意義模式",
    "build_theory": "從資料建構新理論或歷程模型",
    "compare_extend_theory": "對照、應用或擴充既有理論",
}

FRAMEWORK_LABELS: dict[FrameworkChoice, str] = {
    "yes_deductive": "有，打算作為主要演繹分析架構",
    "yes_flexible": "有，作為參考起點並保留資料浮現的新概念（混合取向）",
    "no": "沒有，採純歸納探索",
}

DATA_SOURCE_LABELS: dict[DataSourceKind, str] = {
    "interview": "訪談逐字稿",
    "social": "社群貼文／留言",
    "mixed": "兩者兼具或其他文本",
}

DOC_COUNT_LABELS: dict[DocCountLevel, str] = {
    "small": "少量（約 1–5 份文件或少量段落）",
    "medium": "中等（約 6–20 份文件或數十則段落）",
    "large": "大量（20 份以上或數百則貼文／留言）",
}

TEXT_LENGTH_LABELS: dict[TextLengthLevel, str] = {
    "short": "短文本（平均每段少於 80 字，如短貼文、簡短留言）",
    "medium": "中等篇幅（平均每段約 80–250 字）",
    "long": "長文本／深度敘述（平均每段超過 250 字）",
}

EPISTEMOLOGY_LABELS: dict[EpistemologyStance, str] = {
    "skip": "略過／尚未確定",
    "realist": "意義主要存在於資料中，等待研究者以規則系統發現（偏現實主義／後實證）",
    "constructivist": "意義是研究者與參與者在脈絡中共同建構的（偏建構主義／詮釋取向）",
}


class DocumentDataProfile(BaseModel):
    """從 ① 匯入文件自動萃取的資料特性摘要（供預填第 4 題）。"""

    document_id: str
    source: str
    data_source: DataSourceKind
    segment_count: int
    avg_segment_length: float
    inferred_text_length: TextLengthLevel
    inferred_doc_count_level: DocCountLevel


def extract_data_profile_from_document(doc: Document) -> DocumentDataProfile:
    """從 ① 匯入的 Document 計算資料類型與平均段落長度，供問卷第 4 題自動帶入。"""
    data_source: DataSourceKind = "interview" if doc.data_type == DataType.INTERVIEW else "social"
    seg_count = len(doc.segments)
    if seg_count > 0:
        avg_len = sum(len(s.text.strip()) for s in doc.segments) / seg_count
    else:
        avg_len = float(len(doc.raw_text.strip()))

    if avg_len < 80:
        text_len: TextLengthLevel = "short"
    elif avg_len <= 250:
        text_len = "medium"
    else:
        text_len = "long"

    if seg_count <= 25:
        count_level: DocCountLevel = "small"
    elif seg_count <= 100:
        count_level = "medium"
    else:
        count_level = "large"

    return DocumentDataProfile(
        document_id=doc.document_id,
        source=doc.source,
        data_source=data_source,
        segment_count=seg_count,
        avg_segment_length=round(avg_len, 1),
        inferred_text_length=text_len,
        inferred_doc_count_level=count_level,
    )


class QuestionnaireAnswers(BaseModel):
    """SPEC §2.3 五題決策問卷的結構化回答。"""

    question_type: QuestionType = "describe_what"
    goal: AnalysisGoal = "find_themes"
    has_framework: FrameworkChoice = "no"
    data_source: DataSourceKind = "interview"
    doc_count_level: DocCountLevel = "medium"
    text_length: TextLengthLevel = "medium"
    epistemology: EpistemologyStance = "skip"


@dataclass(frozen=True)
class RecommendationRule:
    """單條透明推薦規則：所有 `when` 條件同時滿足時觸發。"""

    rule_id: str
    method_id: str
    when: dict[str, tuple[str, ...]]
    score_delta: int
    reason: str | None = None
    caveat: str | None = None
    is_warning: bool = False


@dataclass(frozen=True)
class GlobalWarningRule:
    """跨方法論的整體研究設計提醒規則。"""

    rule_id: str
    when: dict[str, tuple[str, ...]]
    message: str


# ── 透明規則表（所有計分與提醒條件集中管理，方便後續微調與審計）──────────────

RECOMMENDATION_RULES: tuple[RecommendationRule, ...] = (
    # 1. 研究問題類型（question_type）
    RecommendationRule(
        rule_id="q_describe_ta",
        method_id="ta_braun_clarke",
        when={"question_type": ("describe_what",)},
        score_delta=2,
        reason="適合探索並呈現參與者的經驗、觀點與跨資料意義模式。",
    ),
    RecommendationRule(
        rule_id="q_describe_qca",
        method_id="qca_mayring",
        when={"question_type": ("describe_what",)},
        score_delta=2,
        reason="能系統化歸納文本中出現的現象類別與分布樣貌。",
    ),
    RecommendationRule(
        rule_id="q_describe_gt",
        method_id="gt_charmaz",
        when={"question_type": ("describe_what",)},
        score_delta=-1,
        caveat="紮根理論著重歷程與概念理論建構；若問題僅止於描述現象樣貌，容易殺雞用牛刀。",
    ),
    RecommendationRule(
        rule_id="q_how_gt",
        method_id="gt_charmaz",
        when={"question_type": ("understand_how",)},
        score_delta=3,
        reason="擅長以動名詞與持續比較捕捉「過程如何發生」及參與者建構意義的歷程。",
    ),
    RecommendationRule(
        rule_id="q_how_ta",
        method_id="ta_braun_clarke",
        when={"question_type": ("understand_how",)},
        score_delta=2,
        reason="可透過潛在層與語意層主題，呈現參與者如何理解與詮釋經驗。",
    ),
    RecommendationRule(
        rule_id="q_why_gt",
        method_id="gt_charmaz",
        when={"question_type": ("explain_why",)},
        score_delta=2,
        reason="可透過範疇比較與理論編碼梳理行動條件、互動與成因機制。",
    ),
    RecommendationRule(
        rule_id="q_why_qca",
        method_id="qca_mayring",
        when={"question_type": ("explain_why",)},
        score_delta=1,
        reason="能系統化整理不同成因或條件類別在文本中的呈現情形。",
    ),
    RecommendationRule(
        rule_id="q_why_ta",
        method_id="ta_braun_clarke",
        when={"question_type": ("explain_why",)},
        score_delta=1,
        reason="可從參與者敘事中歸納背後隱含的動機與脈絡因素。",
    ),
    RecommendationRule(
        rule_id="q_test_qca",
        method_id="qca_mayring",
        when={"question_type": ("test_framework",)},
        score_delta=4,
        reason="特別適合檢驗與套用既有理論框架，將概念直接轉化為明確的演繹類目與編碼規則。",
    ),
    RecommendationRule(
        rule_id="q_test_ta",
        method_id="ta_braun_clarke",
        when={"question_type": ("test_framework",)},
        score_delta=1,
        reason="可採理論導向（演繹）主題分析對照既有概念，同時保有詮釋彈性。",
        caveat="若研究需要高度標準化的演繹檢驗與類目信度，質性內容分析通常比反思性主題分析更直接。",
    ),
    RecommendationRule(
        rule_id="q_test_gt",
        method_id="gt_charmaz",
        when={"question_type": ("test_framework",)},
        score_delta=-3,
        caveat="建構主義紮根理論以歸納發展理論為核心，不適合直接用於演繹檢驗既有框架。",
        is_warning=True,
    ),
    # 2. 分析目標（goal）
    RecommendationRule(
        rule_id="g_describe_qca",
        method_id="qca_mayring",
        when={"goal": ("describe_phenomenon",)},
        score_delta=3,
        reason="規則導向的類目系統能清晰、系統化地描繪現象結構。",
    ),
    RecommendationRule(
        rule_id="g_describe_ta",
        method_id="ta_braun_clarke",
        when={"goal": ("describe_phenomenon",)},
        score_delta=2,
        reason="可整理出具體且有組織的主題以呈現現象全貌。",
    ),
    RecommendationRule(
        rule_id="g_themes_ta",
        method_id="ta_braun_clarke",
        when={"goal": ("find_themes",)},
        score_delta=4,
        reason="核心強項即為發展具內在一致性的跨資料主題與次主題。",
    ),
    RecommendationRule(
        rule_id="g_themes_qca",
        method_id="qca_mayring",
        when={"goal": ("find_themes",)},
        score_delta=1,
        reason="可透過歸納類目形成彙整主要議題，適合重視明確定義與分布統計的情境。",
    ),
    RecommendationRule(
        rule_id="g_theory_gt",
        method_id="gt_charmaz",
        when={"goal": ("build_theory",)},
        score_delta=5,
        reason="專為從質性資料出發、透過持續比較與備忘錄建構中層理論而設計。",
    ),
    RecommendationRule(
        rule_id="g_theory_ta",
        method_id="ta_braun_clarke",
        when={"goal": ("build_theory",)},
        score_delta=0,
        caveat="主題分析以呈現跨資料的意義模式為主，不以建構形式理論或歷程模型為目標。",
    ),
    RecommendationRule(
        rule_id="g_theory_qca",
        method_id="qca_mayring",
        when={"goal": ("build_theory",)},
        score_delta=-2,
        caveat="質性內容分析重在系統化類目歸類與規則一致，較不適合以從零建構新理論為主要目標。",
    ),
    RecommendationRule(
        rule_id="g_compare_qca",
        method_id="qca_mayring",
        when={"goal": ("compare_extend_theory",)},
        score_delta=4,
        reason="非常適合將既有理論概念轉成初始類目，再透過試編修訂擴充新類目。",
    ),
    RecommendationRule(
        rule_id="g_compare_ta",
        method_id="ta_braun_clarke",
        when={"goal": ("compare_extend_theory",)},
        score_delta=2,
        reason="可在既有理論視角下發展並延伸新的詮釋性主題。",
    ),
    RecommendationRule(
        rule_id="g_compare_gt",
        method_id="gt_charmaz",
        when={"goal": ("compare_extend_theory",)},
        score_delta=-2,
        caveat="紮根理論強調避免過早套用既有理論；若欲對照既有理論，通常在理論浮現後才回頭對話。",
    ),
    # 3. 是否有理論框架（has_framework）
    RecommendationRule(
        rule_id="fw_deductive_qca",
        method_id="qca_mayring",
        when={"has_framework": ("yes_deductive",)},
        score_delta=4,
        reason="對演繹取向高度友善：可直接由理論框架卡匯入類目，搭配錨點例句與排除規則編碼。",
    ),
    RecommendationRule(
        rule_id="fw_deductive_ta",
        method_id="ta_braun_clarke",
        when={"has_framework": ("yes_deductive",)},
        score_delta=1,
        reason="支援演繹式主題分析，能以理論概念作為解讀資料的透鏡。",
        caveat="演繹套用時須留意勿僅將理論維度直接當成主題名稱，仍應提煉資料中的意義模式。",
    ),
    RecommendationRule(
        rule_id="fw_deductive_gt",
        method_id="gt_charmaz",
        when={"has_framework": ("yes_deductive",)},
        score_delta=-4,
        caveat="警示：已有預設演繹框架時不建議採用紮根理論，以免與其由資料浮現理論的核心精神衝突。",
        is_warning=True,
    ),
    RecommendationRule(
        rule_id="fw_flexible_qca",
        method_id="qca_mayring",
        when={"has_framework": ("yes_flexible",)},
        score_delta=3,
        reason="天然支援演繹＋歸納混合設計：先以框架建立初始類目，並於試編中增補資料浮現的新類目。",
    ),
    RecommendationRule(
        rule_id="fw_flexible_ta",
        method_id="ta_braun_clarke",
        when={"has_framework": ("yes_flexible",)},
        score_delta=3,
        reason="彈性極高，適合一邊參照既有理論框架、一邊容許資料中浮現新的主題。",
    ),
    RecommendationRule(
        rule_id="fw_flexible_gt",
        method_id="gt_charmaz",
        when={"has_framework": ("yes_flexible",)},
        score_delta=-1,
        caveat="若採建構主義紮根理論，既有框架僅可作為「敏感化概念（sensitizing concepts）」記錄於備忘錄，不宜直接轉成預設代碼。",
    ),
    RecommendationRule(
        rule_id="fw_none_ta",
        method_id="ta_braun_clarke",
        when={"has_framework": ("no",)},
        score_delta=2,
        reason="沒有預設理論框架時，純歸納主題分析能自然從資料中提煉核心意義。",
    ),
    RecommendationRule(
        rule_id="fw_none_gt",
        method_id="gt_charmaz",
        when={"has_framework": ("no",)},
        score_delta=3,
        reason="無預設框架正契合紮根理論從資料出發、開放探索的歸納精神。",
    ),
    RecommendationRule(
        rule_id="fw_none_qca",
        method_id="qca_mayring",
        when={"has_framework": ("no",)},
        score_delta=1,
        reason="亦支援純歸納類目形成，可逐步建立結構化的類目與編碼指引。",
    ),
    # 4. 資料特性（data_source / text_length / doc_count_level）
    RecommendationRule(
        rule_id="data_social_short_qca",
        method_id="qca_mayring",
        when={"data_source": ("social",), "text_length": ("short",)},
        score_delta=3,
        reason="社群短文本非常適合以明確的類目定義與規則進行系統化質性內容分析。",
    ),
    RecommendationRule(
        rule_id="data_social_short_ta",
        method_id="ta_braun_clarke",
        when={"data_source": ("social",), "text_length": ("short",)},
        score_delta=2,
        reason="可跨越大量社群短貼文與留言，整合出反覆出現的共通主題。",
    ),
    RecommendationRule(
        rule_id="data_social_short_gt",
        method_id="gt_charmaz",
        when={"data_source": ("social",), "text_length": ("short",)},
        score_delta=-5,
        caveat="警示：紮根理論的逐行編碼不適合社群短文本，短貼文缺乏連續脈絡與深層行動敘事，建議改用質性內容分析或主題分析。",
        is_warning=True,
    ),
    RecommendationRule(
        rule_id="data_non_social_short_gt",
        method_id="gt_charmaz",
        when={"data_source": ("interview", "mixed"), "text_length": ("short",)},
        score_delta=-3,
        caveat="警示：平均段落偏短，紮根理論的逐行編碼較難捕捉完整行動脈絡，建議審慎評估或改用質性內容分析／主題分析。",
        is_warning=True,
    ),
    RecommendationRule(
        rule_id="data_non_social_short_qca",
        method_id="qca_mayring",
        when={"data_source": ("interview", "mixed"), "text_length": ("short",)},
        score_delta=2,
        reason="編碼單位與脈絡單位區分明確，能有效處理簡短段落或開放式回應。",
    ),
    RecommendationRule(
        rule_id="data_interview_long_gt",
        method_id="gt_charmaz",
        when={"data_source": ("interview",), "text_length": ("long",)},
        score_delta=3,
        reason="深度訪談長文本具備豐富情境脈絡，十分適合紮根理論的逐行／事件編碼與持續比較。",
    ),
    RecommendationRule(
        rule_id="data_interview_long_ta",
        method_id="ta_braun_clarke",
        when={"data_source": ("interview",), "text_length": ("long",)},
        score_delta=2,
        reason="深度訪談長文本能支持細緻的語意與潛在層主題詮釋。",
    ),
    RecommendationRule(
        rule_id="data_interview_medium_ta",
        method_id="ta_braun_clarke",
        when={"data_source": ("interview",), "text_length": ("medium",)},
        score_delta=2,
        reason="訪談逐字稿是主題分析最常見且適配度高的資料型態。",
    ),
    RecommendationRule(
        rule_id="data_interview_medium_qca",
        method_id="qca_mayring",
        when={"data_source": ("interview",), "text_length": ("medium",)},
        score_delta=1,
        reason="可依說話輪次與脈絡單位進行一致性的類目分析。",
    ),
    RecommendationRule(
        rule_id="data_interview_medium_gt",
        method_id="gt_charmaz",
        when={"data_source": ("interview",), "text_length": ("medium",)},
        score_delta=1,
        reason="訪談資料可進行行動導向編碼；若部分回答較簡短，建議以事件或完整輪次為單位。",
    ),
    RecommendationRule(
        rule_id="data_large_qca",
        method_id="qca_mayring",
        when={"doc_count_level": ("large",)},
        score_delta=2,
        reason="面對大量文本時，明確的編碼指引與抽樣試編機制最利於維持全量編碼一致性。",
    ),
    RecommendationRule(
        rule_id="data_large_gt",
        method_id="gt_charmaz",
        when={"doc_count_level": ("large",)},
        score_delta=-1,
        caveat="資料份數龐大時，逐行編碼與反覆撰寫備忘錄的時間成本極高，須搭配理論抽樣分批進行。",
    ),
    RecommendationRule(
        rule_id="data_small_interview_ta",
        method_id="ta_braun_clarke",
        when={"data_source": ("interview",), "doc_count_level": ("small",)},
        score_delta=1,
        reason="少量深度訪談即可進行細緻的跨個案意義模式分析。",
    ),
    # 5. 知識論立場（epistemology；略過時不觸發）
    RecommendationRule(
        rule_id="epi_realist_qca",
        method_id="qca_mayring",
        when={"epistemology": ("realist",)},
        score_delta=2,
        reason="強調規則透明、系統化與編碼一致性，契合偏現實主義／後實證的研究立場。",
    ),
    RecommendationRule(
        rule_id="epi_realist_gt",
        method_id="gt_charmaz",
        when={"epistemology": ("realist",)},
        score_delta=-2,
        caveat="Charmaz 建構主義紮根理論強調意義是共同建構而非客觀等待發現，與偏現實主義立場有張力。",
    ),
    RecommendationRule(
        rule_id="epi_constructivist_gt",
        method_id="gt_charmaz",
        when={"epistemology": ("constructivist",)},
        score_delta=3,
        reason="明確立足於建構主義知識論，正視研究者與參與者共同建構意義的歷程。",
    ),
    RecommendationRule(
        rule_id="epi_constructivist_ta",
        method_id="ta_braun_clarke",
        when={"epistemology": ("constructivist",)},
        score_delta=2,
        reason="反思性主題分析高度契合建構主義立場，鼓勵研究者反思自身視角如何參與意義建構。",
    ),
    RecommendationRule(
        rule_id="epi_constructivist_qca",
        method_id="qca_mayring",
        when={"epistemology": ("constructivist",)},
        score_delta=-1,
        caveat="質性內容分析偏向規則化與一致分類，若採建構主義立場須特別留意保留脈絡詮釋，避免流於機械式歸類。",
    ),
)

GLOBAL_WARNING_RULES: tuple[GlobalWarningRule, ...] = (
    GlobalWarningRule(
        rule_id="warn_social_short_text_gt",
        when={"data_source": ("social",), "text_length": ("short",)},
        message=(
            "資料特性提醒：社群短文本通常篇幅精簡、缺少深層脈絡，"
            "紮根理論的「逐行編碼」不適合短文本，建議優先考慮質性內容分析（Mayring）或主題分析（Braun & Clarke）。"
        ),
    ),
    GlobalWarningRule(
        rule_id="warn_deductive_without_framework",
        when={"question_type": ("test_framework",), "has_framework": ("no",)},
        message=(
            "邏輯一致性提醒：您選擇了「檢驗或套用既有框架」，但第 3 題選擇「沒有理論框架」；"
            "建議於下方挑選一張理論框架卡，或前往「自訂理論卡片」建立框架。"
        ),
    ),
    GlobalWarningRule(
        rule_id="warn_compare_theory_without_framework",
        when={"goal": ("compare_extend_theory",), "has_framework": ("no",)},
        message=(
            "邏輯一致性提醒：您的目標包含「對照或擴充既有理論」，但目前未設定理論框架；"
            "建議挑選既有框架卡或自訂框架卡作為對照基礎。"
        ),
    ),
)


class MethodRecommendation(BaseModel):
    """單張方法論卡的規則評估與推薦結果。"""

    card_id: str
    card_name: str
    score: int
    fit_level: Literal["高度推薦", "適合參考", "謹慎評估"]
    reasons: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    matched_rule_ids: list[str] = Field(default_factory=list)


class RecommendationResult(BaseModel):
    """規則推薦引擎的完整輸出（1～3 張推薦卡＋全部卡片透明評估＋整體提醒）。"""

    answers: QuestionnaireAnswers
    recommended: list[MethodRecommendation]
    all_evaluations: list[MethodRecommendation]
    global_warnings: list[str] = Field(default_factory=list)


def _matches_when(answers_dict: dict[str, str], when: dict[str, tuple[str, ...]]) -> bool:
    return all(answers_dict.get(key) in allowed for key, allowed in when.items())


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _classify_fit_level(score: int, has_warning: bool) -> Literal["高度推薦", "適合參考", "謹慎評估"]:
    if score >= 6 and not has_warning:
        return "高度推薦"
    if score >= 1 and not has_warning:
        return "適合參考"
    return "謹慎評估"


def recommend_methods(
    answers: QuestionnaireAnswers,
    method_cards: list[MethodCard] | None = None,
    *,
    rules: tuple[RecommendationRule, ...] = RECOMMENDATION_RULES,
    warning_rules: tuple[GlobalWarningRule, ...] = GLOBAL_WARNING_RULES,
) -> RecommendationResult:
    """根據 5 題問卷與透明規則表，推薦 1～3 張方法論卡。

    每張推薦卡保證附帶至少一條「推薦理由」與至少一條「不適合之處／注意事項」。
    """
    cards = method_cards if method_cards is not None else CardRepository().list_method_cards(include_custom=False)
    # 規則引擎預設針對內建方法論卡評估（若傳入自訂卡且其 based_on 對應內建卡，亦可繼承規則）
    answers_dict = answers.model_dump()

    evaluations: list[MethodRecommendation] = []
    for card in cards:
        rule_target_id = card.id
        # 若為複製衍生卡，規則比對其原始方法論 ID
        known_rule_targets = {r.method_id for r in rules}
        if rule_target_id not in known_rule_targets and card.based_on in known_rule_targets:
            rule_target_id = card.based_on

        score = 0
        reasons: list[str] = []
        caveats: list[str] = []
        warnings: list[str] = []
        matched_ids: list[str] = []

        for rule in rules:
            if rule.method_id != rule_target_id:
                continue
            if _matches_when(answers_dict, rule.when):
                score += rule.score_delta
                matched_ids.append(rule.rule_id)
                if rule.reason:
                    reasons.append(rule.reason)
                if rule.caveat:
                    caveats.append(rule.caveat)
                    if rule.is_warning:
                        warnings.append(rule.caveat)

        # 補齊通用理由與卡片本身的不適合之處，確保每張卡都有清楚說明
        if not reasons:
            reasons.append(f"可支援「{card.logic}」取向，適用分析單位包含：{'、'.join(card.unit_of_analysis[:3])}。")
        if not caveats:
            if card.not_suitable_for:
                caveats.extend(card.not_suitable_for[:2])
            elif card.pitfalls:
                caveats.append(f"實作時須留意：{card.pitfalls[0]}")
            else:
                caveats.append("選用前請確認其知識論立場與分析單位是否符合本研究設計。")

        evaluations.append(
            MethodRecommendation(
                card_id=card.id,
                card_name=card.name,
                score=score,
                fit_level=_classify_fit_level(score, bool(warnings)),
                reasons=_dedupe_preserve_order(reasons),
                caveats=_dedupe_preserve_order(caveats),
                warnings=_dedupe_preserve_order(warnings),
                matched_rule_ids=matched_ids,
            )
        )

    # 排序：高分優先；同分時無警示者優先；再依卡片 ID 維持完全可重現順序
    evaluations.sort(key=lambda e: (-e.score, len(e.warnings), e.card_id))

    # 選出 1～3 張推薦卡：優先取分數 > 0 者（最多 3 張），若全部 <= 0 則至少保留最高分 1 張
    positive = [e for e in evaluations if e.score > 0]
    recommended = positive[:3] if positive else evaluations[:1]

    global_warnings = [
        wr.message for wr in warning_rules if _matches_when(answers_dict, wr.when)
    ]

    return RecommendationResult(
        answers=answers,
        recommended=recommended,
        all_evaluations=evaluations,
        global_warnings=global_warnings,
    )
