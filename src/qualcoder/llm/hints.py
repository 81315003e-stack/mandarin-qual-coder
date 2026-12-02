"""③ 引導模式步驟 2「給我提示」功能（SPEC §3.2、§7）。

核心設計原則（§7 已決定）：
- 新手模式下的 AI 只能用提問幫助研究者思考，嚴格禁止提出任何代碼名稱、標籤、分類或結論，
  也禁止改寫成「這段是在講 X」。
- 使用 Sonnet 5.5，effort=low，max_tokens = 2000（含內建思考）。
- 送出內容只包含：該段去識別化文字、方法論卡名稱與提問、（若有）使用者目前已建代碼名稱清單。
- 回覆後做名稱防護檢查：若回覆包含任一既有代碼名稱或框架概念名稱，回傳提醒清單供 UI 警示。
- 決策紀錄只記 requested_hint 與 segment_id（不含文本、不含金鑰）。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from qualcoder.cards.schemas import FrameworkCard, MethodCard
from qualcoder.decision_log import DecisionLogger
from qualcoder.llm.client import SONNET, LLMClient, LLMResponse
from qualcoder.models import Document, Segment
from qualcoder.privacy import strip_private_section

# 含模型內建思考的 tokens；effort=low 下實際用量通常遠低於上限
HINT_MAX_TOKENS = 2000
HINT_EFFORT = "low"
HINT_FEATURE_NAME = "stage3_guided_hint"


class HintResult(BaseModel):
    """「給我提示」回傳結果（含防護檢查偵測到的代碼／概念名稱）。"""

    text: str
    mentioned_names: list[str] = Field(default_factory=list)
    response: LLMResponse


def extract_method_card_questions(method_card: MethodCard | None) -> list[str]:
    """從所選方法論卡的 stages 與 memo_prompts 取得引導提問清單。"""
    if method_card is None:
        return [
            "這段文字中，參與者正在表達什麼經驗、行動或觀點？",
            "這段內容是表面描述，還是背後隱含了某種前提或詮釋？",
        ]

    questions: list[str] = []
    seen: set[str] = set()

    # 若階段物件有額外提問欄位（例如 prompts / questions）優先納入
    for stage in method_card.stages:
        extra_prompts = getattr(stage, "prompts", None) or getattr(stage, "questions", None) or []
        for q in extra_prompts:
            cleaned = strip_private_section(str(q)).strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                questions.append(cleaned)

    for q in method_card.memo_prompts:
        cleaned = strip_private_section(q).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            questions.append(cleaned)

    # 若卡片沒有 memo_prompts，從階段描述整理思考焦點
    if not questions:
        for stage in method_card.stages[:3]:
            s_name = strip_private_section(stage.name).strip()
            s_desc = strip_private_section(stage.description).strip()
            focus = f"【{s_name}】{s_desc}".strip()
            if focus and focus not in seen:
                seen.add(focus)
                questions.append(focus)

    return questions


def build_hint_system_prompt(method_card: MethodCard | None) -> str:
    """建構「給我提示」的系統提示詞，嚴格禁止 AI 提出任何代碼名稱、標籤或結論（經私人筆記過濾）。"""
    method_context = ""
    if method_card is not None:
        stage_lines = "\n".join(
            f"- {strip_private_section(s.name).strip()}：{strip_private_section(s.description).strip()}"
            f"（AI 界線：{strip_private_section(s.ai_role).strip()}）"
            for s in method_card.stages[:4]
        )
        m_name = strip_private_section(method_card.name).strip()
        m_epi = strip_private_section(method_card.epistemology).strip()
        m_logic = strip_private_section(method_card.logic).strip()
        method_context = (
            f"\n研究者選用的方法論是「{m_name}」（立場：{m_epi}；"
            f"邏輯：{m_logic}）。\n"
            f"分析階段參考：\n{stage_lines}\n"
        )

    return (
        "你是一位溫和、謹慎的質性研究方法教練，正在協助不會寫程式的文科研究生進行試編思考。\n"
        "【嚴格規則，務必全部遵守】\n"
        "1. 你只能用「提問」幫助研究者自己思考這段資料的意義。\n"
        "2. 嚴格禁止提出任何代碼名稱、標籤、分類、概念名稱或分析結論。\n"
        "3. 嚴格禁止把段落改寫或總結成「這段是在講 X」「這屬於 Y」「可以編碼成 Z」等語句。\n"
        "4. 嚴格禁止從既有代碼清單中點名或暗示應該選哪一個代碼，也不得替使用者命名新代碼。\n"
        "5. 請只提出 2 到 3 個簡短、具體的繁體中文（台灣用語）反思問題，緊扣所選方法論的分析取向。\n"
        "6. 使用編號清單（1. 2. 3.）輸出提問，不要加長篇開場白或結論。"
        f"{method_context}"
    )


def build_hint_user_message(
    *,
    segment_text: str,
    method_card: MethodCard | None,
    existing_code_names: list[str] | None = None,
    researcher_note: str | None = None,
) -> str:
    """組合送出給模型的訊息：僅含去識別化段落文字、方法論名稱與提問、既有代碼名稱清單（全面過濾 ##### 私人筆記）。"""
    method_name = strip_private_section(method_card.name).strip() if method_card is not None else "一般質性分析"
    questions = extract_method_card_questions(method_card)
    questions_block = "\n".join(f"- {q}" for q in questions)

    code_names = [
        cleaned
        for n in (existing_code_names or [])
        if n and (cleaned := strip_private_section(n).strip())
    ]
    codes_block = "、".join(code_names) if code_names else "（目前尚未建立任何代碼）"
    # 段落是受訪者原文（已去識別化），不是研究者筆記，不套用 ##### 私人筆記規則
    safe_segment_text = segment_text
    safe_note = strip_private_section(researcher_note).strip() if researcher_note else ""
    note_section = f"\n\n【研究者目前思考備註】\n{safe_note}" if safe_note else ""

    return (
        f"【所選方法論】\n{method_name}\n\n"
        f"【方法論卡的參考提問】\n{questions_block}\n\n"
        f"【研究者目前已建的代碼名稱清單（僅供了解背景，嚴禁在回覆中提及或推薦任何名稱）】\n"
        f"{codes_block}\n\n"
        f"【待思考的去識別化段落】\n{safe_segment_text}{note_section}\n\n"
        "請依上述方法論取向，提出 2 到 3 個幫助我思考這段文字的問題（不要給我任何代碼名稱或分類結論）。"
    )


def detect_mentioned_code_names(
    hint_text: str,
    *,
    existing_code_names: list[str] | None = None,
    framework_concept_names: list[str] | None = None,
) -> list[str]:
    """檢查 AI 回覆是否不小心提到任何既有代碼名稱或框架概念名稱。"""
    if not hint_text:
        return []

    lowered_hint = hint_text.lower()
    candidates: list[str] = []
    seen: set[str] = set()
    for raw in [*(existing_code_names or []), *(framework_concept_names or [])]:
        name = raw.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        candidates.append(name)

    mentioned: list[str] = []
    for name in candidates:
        if name.lower() in lowered_hint:
            mentioned.append(name)
    return mentioned


def request_coding_hint(
    *,
    llm_client: LLMClient,
    document: Document,
    segment: Segment,
    method_card: MethodCard | None,
    framework_cards: list[FrameworkCard] | None = None,
    existing_code_names: list[str] | None = None,
    researcher_note: str | None = None,
    project_name: str = "default",
    logger: DecisionLogger | None = None,
) -> HintResult:
    """為單一去識別化段落請求 Sonnet 5.5 反思提問，並執行名稱防護與決策紀錄。"""
    system_prompt = build_hint_system_prompt(method_card)
    user_message = build_hint_user_message(
        segment_text=segment.text,
        method_card=method_card,
        existing_code_names=existing_code_names,
        researcher_note=researcher_note,
    )

    response = llm_client.create_message(
        model=SONNET,
        max_tokens=HINT_MAX_TOKENS,
        system=system_prompt,
        messages=[{"role": "user", "content": user_message}],
        feature=HINT_FEATURE_NAME,
        effort=HINT_EFFORT,
        source_document=document,
        require_deidentified_doc=True,
        require_consent=True,
    )

    # 決策紀錄只記 requested_hint 與段落 ID（不含文本與金鑰）
    decision_logger = logger or DecisionLogger(llm_client.paths.decision_log_path)
    decision_logger.log_hint_requested(
        project_name=project_name,
        segment_id=segment.segment_id,
        document_id=document.document_id,
        method_card_id=method_card.id if method_card is not None else None,
    )

    framework_concept_names = [
        construct.name
        for card in (framework_cards or [])
        for construct in card.constructs
    ]
    mentioned = detect_mentioned_code_names(
        response.text,
        existing_code_names=existing_code_names,
        framework_concept_names=framework_concept_names,
    )

    return HintResult(
        text=response.text,
        mentioned_names=mentioned,
        response=response,
    )
