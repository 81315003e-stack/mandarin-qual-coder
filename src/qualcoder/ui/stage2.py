"""② 選定方法與理論（M2）Streamlit 介面。

包含：
- 引導模式（SPEC §2.3 五題決策問卷 + 規則式透明推薦，支援自動帶入 ① 資料特性）
- 專家模式（跳過問卷直接選卡）
- 卡片庫完整瀏覽（含方法論卡 stages 與 ai_role、框架卡 constructs 與品質標示）
- 自訂理論（入口 A 即將推出、入口 B 從零建立框架卡、入口 C 複製現有卡片修改並記錄差異）
- 品質門檻（缺少定義或出處標黃警示，除非明確按「略過」並寫入決策紀錄）
- 最終選定確認（寫入決策紀錄與 `data/project_state.json`）
"""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from qualcoder.cards import (
    DRAFT_REVIEW_STATUS,
    CardRepository,
    FrameworkCard,
    FrameworkConstruct,
    MethodCard,
    MethodStage,
    QualityCheckResult,
    evaluate_card_quality,
)
from qualcoder.cards.loader import CardLoadError
from qualcoder.cards.transfer import (
    PromotionError,
    card_kind,
    existing_ids,
    export_card_yaml,
    import_card,
    parse_card_yaml,
    promote_card_to_builtin,
)
from qualcoder.config import ProjectPaths, get_default_paths
from qualcoder.decision_log import STAGE_2_METHOD_THEORY, DecisionLogger
from qualcoder.models import Document
from qualcoder.project_state import (
    ProjectState,
    Stage2Selection,
    load_project_state,
    save_project_state,
)
from qualcoder.recommender import (
    DATA_SOURCE_LABELS,
    DOC_COUNT_LABELS,
    EPISTEMOLOGY_LABELS,
    FRAMEWORK_LABELS,
    GOAL_LABELS,
    QUESTION_TYPE_LABELS,
    TEXT_LENGTH_LABELS,
    DocumentDataProfile,
    QuestionnaireAnswers,
    RecommendationResult,
    extract_data_profile_from_document,
    recommend_methods,
)

PHASE_LABELS_ZH: dict[str, str] = {
    "forethought": "前瞻階段（Forethought）",
    "performance": "表現階段（Performance）",
    "self_reflection": "自我反思階段（Self-Reflection）",
}


def _lines_to_list(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _list_to_lines(items: list[str]) -> str:
    return "\n".join(items)


def _clean_editor_cell(val: Any) -> str:
    """安全轉換 data_editor 儲存格文字，避免 pandas NaN／NA 轉為字串 'nan'。"""
    if val is None or pd.isna(val):
        return ""
    return str(val).strip()


def _init_stage2_state() -> None:
    defaults: dict[str, Any] = {
        "s2_custom_b_construct_count": 3,
        "s2_quality_override_sig": None,
        "s2_quality_override_reason": "",
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


def _format_card_label(card: MethodCard | FrameworkCard) -> str:
    tag = "自訂" if card.source_type == "custom" else "內建"
    return f"[{tag}] {card.name} ({card.id})"


def _render_quality_banner(check: QualityCheckResult) -> None:
    """以黃色警示呈現品質門檻未通過項目（缺少定義或出處）。"""
    if check.passed:
        st.success(f"品質門檻通過：{check.card_name}（所有概念皆具定義且附有文獻出處）")
    else:
        bullet_lines = "\n".join(f"- {issue.message}" for issue in check.blocking_issues)
        st.warning(
            f"**品質門檻未通過（標黃待補）— {check.card_name} (`{check.card_id}`)**\n\n"
            f"{bullet_lines}"
        )
    if check.advisory_notes:
        with st.expander(f"補充建議（{len(check.advisory_notes)} 項，不阻擋進入下一關）", expanded=False):
            for note in check.advisory_notes:
                st.markdown(f"- {note}")


def _render_method_card_detail(card: MethodCard) -> None:
    """完整且易讀地呈現方法論卡所有欄位（含 stages 與 ai_role）。"""
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("卡片 ID", card.id)
    c2.metric("方法學脈絡", card.lineage)
    c3.metric("來源", "使用者自訂" if card.source_type == "custom" else "系統內建")
    c4.metric("審校狀態", card.review_status)

    st.markdown(f"**知識論立場（Epistemology）**：{card.epistemology}")
    st.markdown(f"**推理邏輯（Logic）**：{card.logic}")

    if card.based_on:
        st.info(
            f"衍生自卡片：`{card.based_on}`"
            + (f"｜修改理由：{card.modification_reason}" if card.modification_reason else "")
        )

    col_left, col_right = st.columns(2)
    with col_left:
        st.markdown("**適合的研究問題（fits_questions）**")
        for item in card.fits_questions:
            st.markdown(f"- {item}")

        st.markdown("**適合的資料型態（fits_data）**")
        for item in card.fits_data:
            st.markdown(f"- {item}")

        st.markdown("**分析單位（unit_of_analysis）**")
        for item in card.unit_of_analysis:
            st.markdown(f"- {item}")

    with col_right:
        st.markdown("**不適合的情境（not_suitable_for）**")
        if card.not_suitable_for:
            for item in card.not_suitable_for:
                st.markdown(f"- {item}")
        else:
            st.caption("（未填寫）")

        st.markdown("**編碼層級（code_levels）**")
        st.markdown(" → ".join(card.code_levels) if card.code_levels else "（未填寫）")

        st.markdown("**品質判準（quality_criteria）**")
        for item in card.quality_criteria:
            st.markdown(f"- {item}")

    st.markdown("**分析階段與 AI 角色規範（stages & ai_role）**")
    stage_rows = [
        {
            "順序": idx + 1,
            "階段 ID": stage.id,
            "階段名稱": stage.name,
            "階段說明": stage.description,
            "AI 角色界線（ai_role）": stage.ai_role,
        }
        for idx, stage in enumerate(card.stages)
    ]
    st.dataframe(pd.DataFrame(stage_rows), hide_index=True)

    col_m, col_p = st.columns(2)
    with col_m:
        st.markdown("**分析備忘錄提問（memo_prompts）**")
        for item in card.memo_prompts:
            st.markdown(f"- {item}")
    with col_p:
        st.markdown("**常見誤區（pitfalls）**")
        for item in card.pitfalls:
            st.markdown(f"- {item}")

    st.markdown("**參考文獻（references）**")
    if card.references:
        for ref in card.references:
            st.markdown(f"- {ref}")
    else:
        st.warning("尚未填寫參考文獻（品質門檻缺漏）")

    if card.modifications:
        with st.expander(f"修改差異紀錄（共 {len(card.modifications)} 項）", expanded=False):
            diff_rows = [
                {
                    "欄位": d.field,
                    "變更類型": d.change_type,
                    "摘要": d.summary,
                    "修改前": json.dumps(d.before, ensure_ascii=False),
                    "修改後": json.dumps(d.after, ensure_ascii=False),
                }
                for d in card.modifications
            ]
            st.dataframe(pd.DataFrame(diff_rows), hide_index=True)


def _render_framework_card_detail(card: FrameworkCard) -> None:
    """完整且易讀地呈現理論框架卡所有欄位，缺少定義或出處的概念以黃色標記。"""
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("卡片 ID", card.id)
    c2.metric("學科領域", card.discipline)
    c3.metric("核心概念數", len(card.constructs))
    c4.metric("審校狀態", card.review_status)

    if card.core_formula:
        st.markdown(f"**核心公式／架構**：`{card.core_formula}`")
    if card.summary:
        st.markdown(f"**理論摘要**：{card.summary}")
    if card.based_on:
        st.info(
            f"衍生自卡片：`{card.based_on}`"
            + (f"｜修改理由：{card.modification_reason}" if card.modification_reason else "")
        )

    quality = evaluate_card_quality(card)
    if not quality.passed:
        _render_quality_banner(quality)

    st.markdown("**核心概念清單（constructs）**")
    if not card.constructs:
        st.warning("尚未建立任何核心概念（品質門檻缺漏）")
    else:
        for construct in card.constructs:
            phase_text = f"｜{PHASE_LABELS_ZH.get(construct.phase, construct.phase)}" if construct.phase else ""
            header = f"**{construct.name}** (`{construct.id}`){phase_text}"
            if not construct.definition.strip():
                st.warning(f"{header}\n\n定義：⚠️ 缺少定義（標黃待補）")
            else:
                st.markdown(header)
                st.markdown(f"- **定義**：{construct.definition}")
                if construct.indicators:
                    st.markdown(
                        f"- **概念判讀說明（供研究者參考，系統不會拿來比對）**：{'；'.join(construct.indicators)}"
                    )
                else:
                    st.caption("- 概念判讀說明（供研究者參考，系統不會拿來比對）：（尚未填寫，選填）")

    col_r, col_p = st.columns(2)
    with col_r:
        st.markdown("**概念間關係（relations）**")
        if card.relations:
            for rel in card.relations:
                st.markdown(f"- {rel}")
        else:
            st.caption("（未填寫）")

    with col_p:
        st.markdown("**編碼常見誤區（pitfalls）**")
        if card.pitfalls:
            for pit in card.pitfalls:
                st.markdown(f"- {pit}")
        else:
            st.caption("（未填寫）")

    st.markdown("**參考文獻（references）**")
    if card.references:
        for ref in card.references:
            st.markdown(f"- {ref}")
    else:
        st.warning("⚠️ 尚未填寫參考文獻出處（標黃待補）")

    if card.modifications:
        with st.expander(f"修改差異紀錄（共 {len(card.modifications)} 項）", expanded=False):
            diff_rows = [
                {
                    "欄位": d.field,
                    "變更類型": d.change_type,
                    "摘要": d.summary,
                    "修改前": json.dumps(d.before, ensure_ascii=False),
                    "修改後": json.dumps(d.after, ensure_ascii=False),
                }
                for d in card.modifications
            ]
            st.dataframe(pd.DataFrame(diff_rows), hide_index=True)


def _render_questionnaire_and_recommendations(
    method_cards: list[MethodCard],
    doc_profile: DocumentDataProfile | None,
) -> RecommendationResult:
    """渲染引導模式 5 題決策問卷與純規則推薦結果。"""
    st.subheader("步驟 1：回答 5 題決策問卷（純規則推薦，不呼叫 AI）")

    if doc_profile is not None:
        st.info(
            f"已偵測 ① 匯入文件 `{doc_profile.source}`："
            f"資料類型 **{DATA_SOURCE_LABELS[doc_profile.data_source]}**、"
            f"共 **{doc_profile.segment_count}** 段、平均段落長度 **{doc_profile.avg_segment_length}** 字"
            f"（系統已自動帶入第 4 題預設值，您仍可依完整研究資料手動調整）。"
        )
    else:
        st.caption("提示：若您先在「① 匯入與去識別化」匯入文本，第 4 題會自動帶入資料類型與平均段落長度。")

    q_keys = list(QUESTION_TYPE_LABELS.keys())
    g_keys = list(GOAL_LABELS.keys())
    fw_keys = list(FRAMEWORK_LABELS.keys())
    ds_keys = list(DATA_SOURCE_LABELS.keys())
    dc_keys = list(DOC_COUNT_LABELS.keys())
    tl_keys = list(TEXT_LENGTH_LABELS.keys())
    ep_keys = list(EPISTEMOLOGY_LABELS.keys())

    default_ds_idx = ds_keys.index(doc_profile.data_source) if doc_profile else 0
    default_dc_idx = dc_keys.index(doc_profile.inferred_doc_count_level) if doc_profile else 1
    default_tl_idx = tl_keys.index(doc_profile.inferred_text_length) if doc_profile else 1

    col1, col2 = st.columns(2)
    with col1:
        q1 = st.selectbox(
            "1. 您的研究問題屬於哪一種類型？",
            options=q_keys,
            format_func=lambda k: QUESTION_TYPE_LABELS[k],
            key="s2_q1_question_type",
        )
        q2 = st.selectbox(
            "2. 您這次分析的核心目標是什麼？",
            options=g_keys,
            format_func=lambda k: GOAL_LABELS[k],
            key="s2_q2_goal",
        )
        q3 = st.selectbox(
            "3. 您有沒有一個打算採用的理論框架？",
            options=fw_keys,
            format_func=lambda k: FRAMEWORK_LABELS[k],
            key="s2_q3_has_framework",
        )
    with col2:
        q4_source = st.selectbox(
            "4a. 資料特性：主要資料類型",
            options=ds_keys,
            index=default_ds_idx,
            format_func=lambda k: DATA_SOURCE_LABELS[k],
            key="s2_q4_data_source",
        )
        q4_count = st.selectbox(
            "4b. 資料特性：整體資料份數規模",
            options=dc_keys,
            index=default_dc_idx,
            format_func=lambda k: DOC_COUNT_LABELS[k],
            key="s2_q4_doc_count",
        )
        q4_length = st.selectbox(
            "4c. 資料特性：平均段落／貼文篇幅",
            options=tl_keys,
            index=default_tl_idx,
            format_func=lambda k: TEXT_LENGTH_LABELS[k],
            key="s2_q4_text_length",
        )

    q5 = st.selectbox(
        "5. 知識論立場（可略過）：您比較偏向哪種對「意義」的假設？",
        options=ep_keys,
        format_func=lambda k: EPISTEMOLOGY_LABELS[k],
        help="若尚未確定，保留「略過／尚未確定」即可，系統將不會依知識論立場加減分。",
        key="s2_q5_epistemology",
    )

    answers = QuestionnaireAnswers(
        question_type=q1,
        goal=q2,
        has_framework=q3,
        data_source=q4_source,
        doc_count_level=q4_count,
        text_length=q4_length,
        epistemology=q5,
    )
    rec_result = recommend_methods(answers, method_cards=method_cards)

    st.divider()
    st.subheader(f"步驟 2：規則推薦結果（推薦 {len(rec_result.recommended)} 張方法論卡）")

    for warn in rec_result.global_warnings:
        st.warning(warn)

    card_by_id = {c.id: c for c in method_cards}
    for rank, rec in enumerate(rec_result.recommended, start=1):
        with st.container(border=True):
            h1, h2 = st.columns([4, 1])
            h1.markdown(f"#### #{rank} {rec.card_name} (`{rec.card_id}`)")
            h2.metric("適配等級 / 分數", f"{rec.fit_level} ({rec.score:+d})")

            for warn in rec.warnings:
                st.warning(warn)

            r_col, c_col = st.columns(2)
            with r_col:
                st.markdown("**為什麼推薦（推薦理由）**")
                for reason in rec.reasons:
                    st.markdown(f"- {reason}")
            with c_col:
                st.markdown("**不適合之處與注意事項**")
                for caveat in rec.caveats:
                    st.markdown(f"- {caveat}")

            card_obj = card_by_id.get(rec.card_id)
            if card_obj is not None:
                with st.expander("展開檢視此卡片的分析階段、AI 角色與誤區", expanded=False):
                    _render_method_card_detail(card_obj)

    with st.expander("檢視全部方法論卡的透明計分與未推薦卡片警示", expanded=False):
        eval_rows = [
            {
                "方法論卡": ev.card_name,
                "ID": ev.card_id,
                "總分": ev.score,
                "等級": ev.fit_level,
                "警示數": len(ev.warnings),
                "警示／不適合重點": "；".join(ev.warnings or ev.caveats[:1]),
                "命中規則 ID": ", ".join(ev.matched_rule_ids),
            }
            for ev in rec_result.all_evaluations
        ]
        st.dataframe(pd.DataFrame(eval_rows), hide_index=True)

    return rec_result


def _render_selection_and_confirmation(
    *,
    mode: str,
    method_cards: list[MethodCard],
    framework_cards: list[FrameworkCard],
    rec_result: RecommendationResult | None,
    paths: ProjectPaths,
    logger: DecisionLogger,
    project_state: ProjectState,
) -> None:
    """渲染最終選卡、品質門檻檢查、必填選擇理由與存檔確認區。"""
    st.divider()
    step_title = "步驟 3：確認選定方法論與理論框架" if mode == "guided" else "直接選定方法論與理論框架（專家模式）"
    st.subheader(step_title)

    method_by_id = {c.id: c for c in method_cards}
    framework_by_id = {c.id: c for c in framework_cards}
    method_ids = [c.id for c in method_cards]
    framework_ids = [c.id for c in framework_cards]

    # 預選邏輯：引導模式預設帶入第 1 推薦；否則若有既有專案狀態則沿用
    default_method_idx = 0
    if rec_result is not None and rec_result.recommended:
        top_id = rec_result.recommended[0].card_id
        if top_id in method_ids:
            default_method_idx = method_ids.index(top_id)
    elif project_state.stage2_selection and project_state.stage2_selection.method_card_id in method_ids:
        default_method_idx = method_ids.index(project_state.stage2_selection.method_card_id)

    default_fw_ids = []
    if project_state.stage2_selection:
        default_fw_ids = [
            fid for fid in project_state.stage2_selection.framework_card_ids if fid in framework_ids
        ]

    sel_col1, sel_col2 = st.columns(2)
    with sel_col1:
        selected_method_id = st.selectbox(
            "選擇 1 張方法論卡（必選）",
            options=method_ids,
            index=default_method_idx,
            format_func=lambda cid: _format_card_label(method_by_id[cid]),
            key=f"s2_select_method_{mode}",
        )
    with sel_col2:
        selected_framework_ids = st.multiselect(
            "選擇 0～多張理論框架卡（選填；不選即為純歸納）",
            options=framework_ids,
            default=default_fw_ids,
            format_func=lambda cid: _format_card_label(framework_by_id[cid]),
            key=f"s2_select_frameworks_{mode}",
        )

    selected_method = method_by_id[selected_method_id]
    selected_frameworks = [framework_by_id[fid] for fid in selected_framework_ids]

    # 若選了紮根理論同時搭配框架，給予溫和提醒
    if selected_method.id == "gt_charmaz" and selected_frameworks:
        st.info(
            "提醒：您同時選擇了「建構主義紮根理論（Charmaz）」與理論框架卡；"
            "於 Charmaz 傳統中，既有理論概念應作為「敏感化概念（sensitizing concepts）」記錄於備忘錄，避免過早套用。"
        )

    # ── 品質門檻檢查（SPEC §2.4）────────────────────────────────────
    quality_checks = [evaluate_card_quality(selected_method)] + [
        evaluate_card_quality(fw) for fw in selected_frameworks
    ]
    failed_checks = [q for q in quality_checks if not q.passed]
    failed_sig = json.dumps(
        [(q.card_id, [i.code + ":" + i.field for i in q.blocking_issues]) for q in failed_checks],
        ensure_ascii=False,
    )

    quality_blocked = False
    skipped_details: list[dict[str, Any]] = []
    if failed_checks:
        st.markdown("#### 自訂卡片品質門檻檢查")
        for chk in failed_checks:
            _render_quality_banner(chk)

        already_overridden = st.session_state.get("s2_quality_override_sig") == failed_sig
        if already_overridden:
            st.info(
                "已記錄略過品質門檻（寫入決策紀錄），您可以繼續確認選定；建議日後仍補齊缺漏定義與出處。"
            )
            skipped_details = [
                {
                    "card_id": q.card_id,
                    "card_name": q.card_name,
                    "issues": [i.model_dump(mode="json") for i in q.blocking_issues],
                    "override_reason": st.session_state.get("s2_quality_override_reason", ""),
                }
                for q in failed_checks
            ]
        else:
            quality_blocked = True
            override_reason = st.text_input(
                "略過品質門檻理由（選填，將一併寫入決策紀錄）",
                placeholder="例：此自訂框架尚在探索草稿階段，將於試編後補齊操作化定義與文獻出處。",
                key="s2_quality_override_reason_input",
            )
            if st.button(
                "略過品質門檻檢查（寫入決策紀錄並允許進入下一關）",
                key="s2_quality_override_btn",
            ):
                logger.log_quality_gate_override(
                    quality_results=failed_checks,
                    reason=override_reason or "使用者選擇略過自訂卡片品質門檻檢查",
                )
                st.session_state["s2_quality_override_sig"] = failed_sig
                st.session_state["s2_quality_override_reason"] = (
                    override_reason.strip() or "使用者選擇略過自訂卡片品質門檻檢查"
                )
                st.success("已將「略過品質門檻」寫入決策紀錄，現在可以確認選定。")
                st.rerun()

    selection_reason = st.text_area(
        "請填寫一句選擇理由（必填，將寫入決策紀錄與論文方法審計軌跡）",
        value=project_state.stage2_selection.selection_reason if project_state.stage2_selection else "",
        placeholder="例：本研究欲以布迪厄資本與場域概念檢視深度訪談並保留新興類目，故選用 Mayring 質性內容分析搭配布迪厄實踐理論。",
        height=90,
        key="s2_selection_reason_input",
    )

    if quality_blocked:
        st.warning("所選卡片尚未通過品質門檻（缺少定義或出處），請先補齊卡片內容或按上方「略過」後再確認。")

    confirm_clicked = st.button(
        "確認選定方法與理論並儲存專案狀態",
        type="primary",
        disabled=quality_blocked,
        key="s2_confirm_selection_btn",
    )

    if confirm_clicked:
        if not selection_reason.strip():
            st.error("請先填寫至少一句「選擇理由」，才能完成本關卡確認。")
            return

        current_doc: Document | None = st.session_state.get("current_doc")
        selection = Stage2Selection(
            mode="guided" if mode == "guided" else "expert",
            method_card_id=selected_method.id,
            method_card_name=selected_method.name,
            framework_card_ids=[fw.id for fw in selected_frameworks],
            framework_card_names=[fw.name for fw in selected_frameworks],
            selection_reason=selection_reason.strip(),
            questionnaire_answers=rec_result.answers.model_dump() if rec_result else None,
            recommended_method_ids=[r.card_id for r in rec_result.recommended] if rec_result else [],
            quality_gate_skipped_cards=skipped_details,
        )
        updated_state = project_state.model_copy(
            update={
                "last_document_id": current_doc.document_id if current_doc else project_state.last_document_id,
                "stage2_selection": selection,
            }
        )
        saved_state_path = save_project_state(updated_state, paths.project_state_path)
        logger.log_stage2_selection(
            mode=selection.mode,
            method_card_id=selection.method_card_id,
            method_card_name=selection.method_card_name,
            framework_card_ids=selection.framework_card_ids,
            framework_card_names=selection.framework_card_names,
            selection_reason=selection.selection_reason,
            questionnaire_answers=selection.questionnaire_answers,
            recommended_method_ids=selection.recommended_method_ids,
            project_state_path=str(saved_state_path),
        )
        st.success(
            f"已完成「② 選定方法與理論」確認！專案狀態已儲存至 `{saved_state_path}`，並寫入決策紀錄。"
        )


def _render_method_browser(
    method_cards: list[MethodCard],
    repo: CardRepository | None = None,
    logger: DecisionLogger | None = None,
) -> None:
    """方法論卡瀏覽分頁：決定分析「流程」。"""
    st.subheader("方法論卡（Method Cards）")
    st.info(
        "**方法論卡決定「怎麼分析」**：分析單位、編碼要分幾個階段、歸納或演繹、"
        "品質判準，以及每個階段 AI 能做什麼。\n\n"
        "每個研究**必須選一張**。它和「理論框架卡」是不同層次的東西：方法論是流程，框架是內容。"
    )
    if not method_cards:
        st.caption("目前沒有方法論卡。")
        return
    method_by_id = {c.id: c for c in method_cards}
    selected_id = st.selectbox(
        "選擇要檢視的方法論卡",
        options=[c.id for c in method_cards],
        format_func=lambda cid: _format_card_label(method_by_id[cid]),
        key="s2_browse_method_id",
    )
    _render_method_card_detail(method_by_id[selected_id])
    _render_card_actions(method_by_id[selected_id], repo, logger)


def _render_framework_browser(
    framework_cards: list[FrameworkCard],
    repo: CardRepository | None = None,
    logger: DecisionLogger | None = None,
) -> None:
    """理論框架卡瀏覽分頁：提供分析「內容」的既有概念。"""
    st.subheader("理論框架卡（Framework Cards）")
    st.info(
        "**理論框架卡決定「用什麼概念看資料」**：某個理論事先定義好的概念、概念之間的關係，"
        "以及在資料裡辨認它們的線索，可以當作演繹編碼的起點。\n\n"
        "**可以不選**（純歸納），也可以選一張以上。它要搭配一張方法論卡使用，不能單獨決定分析流程。"
    )
    if not framework_cards:
        st.caption("目前沒有理論框架卡。")
        return
    fw_by_id = {c.id: c for c in framework_cards}
    selected_id = st.selectbox(
        "選擇要檢視的理論框架卡",
        options=[c.id for c in framework_cards],
        format_func=lambda cid: _format_card_label(fw_by_id[cid]),
        key="s2_browse_framework_id",
    )
    _render_framework_card_detail(fw_by_id[selected_id])
    _render_card_actions(fw_by_id[selected_id], repo, logger)


def _render_card_actions(
    card: MethodCard | FrameworkCard,
    repo: CardRepository | None,
    logger: DecisionLogger | None,
) -> None:
    """卡片下方的動作：下載卡片檔；自訂卡可以升級成內建卡。"""
    st.divider()
    filename, text = export_card_yaml(card)
    st.download_button(
        "⬇ 下載這張卡片（.yaml）",
        data=text.encode("utf-8"),
        file_name=filename,
        mime="text/yaml",
        key=f"s2_export_{card_kind(card)}_{card.id}",
        help="下載後可以傳給別人，對方在「自訂理論卡片 → D. 匯入卡片檔」上傳即可使用。",
    )

    if card.source_type != "custom" or repo is None or logger is None:
        return

    with st.expander("⬆ 升級成內建卡（之後會跟著程式碼公開）"):
        st.warning(
            "升級後，這張卡會移到程式碼的內建卡資料夾（`src/qualcoder/cards/builtin/`），"
            "**會被 git 追蹤，推上 GitHub 後所有人都看得到**。"
            "請確認卡片裡沒有任何研究資料或受訪者資訊，而且內容已經過審閱。\n\n"
            "原本的自訂卡檔案會改名保留成備份（`.yaml.promoted`），不會被刪除。"
        )
        quality = evaluate_card_quality(card)
        _render_quality_banner(quality)
        reviewed = st.checkbox(
            "我確認這張卡的內容已經過審閱，而且不含研究資料",
            key=f"s2_promote_ok_{card_kind(card)}_{card.id}",
        )
        reason = st.text_input(
            "升級理由（例如：誰審閱過、為什麼適合當內建卡）",
            key=f"s2_promote_reason_{card_kind(card)}_{card.id}",
        )
        disabled = not (quality.passed and reviewed and reason.strip())
        if st.button(
            "升級成內建卡",
            key=f"s2_promote_btn_{card_kind(card)}_{card.id}",
            disabled=disabled,
        ):
            try:
                dest, backup, _ = promote_card_to_builtin(repo, card_kind(card), card.id)
            except PromotionError as exc:
                st.error(str(exc))
            else:
                logger.log(
                    stage=STAGE_2_METHOD_THEORY,
                    action="card_promoted_to_builtin",
                    content={
                        "card_kind": card_kind(card),
                        "card_id": card.id,
                        "card_name": card.name,
                        "builtin_path": str(dest),
                        "custom_backup": str(backup),
                    },
                    reason=reason.strip(),
                )
                st.success(f"已升級成內建卡：`{dest.name}`。記得之後存一個 git 版本。")
                st.rerun()


def _render_custom_entry_d(repo: CardRepository, logger: DecisionLogger) -> None:
    """入口 D：匯入別人給的卡片檔（.yaml）。"""
    st.markdown("#### 入口 D：匯入卡片檔（.yaml）")
    st.caption(
        "上傳別人分享的卡片檔，系統會先檢查格式，再存成你的本機自訂卡（`data/cards/`，不會被 git 追蹤）。"
        "只讀取卡片內容，不會執行檔案裡的任何東西。"
    )
    uploaded = st.file_uploader("選擇卡片檔", type=["yaml", "yml"], key="s2_import_file")
    if uploaded is None:
        return
    try:
        card = parse_card_yaml(uploaded.getvalue())
    except CardLoadError as exc:
        st.error(f"無法匯入：{exc}")
        return

    kind = card_kind(card)
    kind_label = "方法論卡（分析流程）" if kind == "method" else "理論框架卡（分析概念）"
    st.info(f"偵測到 **{kind_label}**：{card.name}（`{card.id}`）")
    _render_quality_banner(evaluate_card_quality(card))
    if kind == "method":
        _render_method_card_detail(card)
    else:
        _render_framework_card_detail(card)

    taken = existing_ids(repo, kind)
    new_id = card.id
    if card.id in taken:
        st.warning(f"已經有一張 ID 為「{card.id}」的卡片，請替匯入的卡片取一個新的 ID。")
        new_id = st.text_input("新的卡片 ID", value=f"{card.id}_imported", key="s2_import_new_id").strip()
    reason = st.text_input("匯入理由（例如：誰給的、要用在哪個研究）", key="s2_import_reason")

    can_import = bool(new_id) and new_id not in taken and bool(reason.strip())
    if st.button("匯入這張卡片", key="s2_import_btn", type="primary", disabled=not can_import):
        try:
            saved, path = import_card(repo, card, new_id=new_id)
        except (ValueError, FileExistsError) as exc:
            st.error(str(exc))
            return
        logger.log(
            stage=STAGE_2_METHOD_THEORY,
            action="custom_card_imported",
            content={
                "entry": "D_import_file",
                "card_kind": kind,
                "card_id": saved.id,
                "original_id": card.id,
                "card_name": saved.name,
                "source_filename": uploaded.name,
                "saved_path": str(path),
            },
            reason=reason.strip(),
        )
        st.success(f"已匯入：{saved.name}（`{saved.id}`）。")
        st.rerun()


def _render_custom_entry_b(repo: CardRepository, logger: DecisionLogger) -> None:
    """入口 B：從零建立自訂理論框架卡（SPEC §2.4）。"""
    st.markdown("#### 入口 B：以表單從零建立理論框架卡")
    st.caption(
        "儲存後會寫入本機 `data/cards/frameworks/`（已於 `.gitignore` 排除）。"
        "缺少定義或出處的概念將標黃警示，需補齊或明確略過方可進入下一關。"
    )

    c_add, c_rem, _ = st.columns([1, 1, 4])
    if c_add.button("＋ 新增一個概念欄位", key="s2_b_add_construct"):
        st.session_state["s2_custom_b_construct_count"] += 1
    if c_rem.button("－ 移除最後一個概念欄位", key="s2_b_rem_construct"):
        st.session_state["s2_custom_b_construct_count"] = max(
            1, st.session_state["s2_custom_b_construct_count"] - 1
        )

    construct_count = st.session_state["s2_custom_b_construct_count"]

    b1, b2, b3 = st.columns(3)
    fw_id = b1.text_input("框架 ID（英數、底線或連字號）", placeholder="例：fw_my_theory", key="s2_b_id")
    fw_name = b2.text_input("框架名稱", placeholder="例：資訊素養實踐框架", key="s2_b_name")
    fw_discipline = b3.text_input("學科領域", placeholder="例：圖書資訊學／教育學", key="s2_b_discipline")
    fw_formula = st.text_input("核心公式或關係主軸（選填）", placeholder="例：情境脈絡 → 資訊行動 → 反思調整", key="s2_b_formula")

    st.markdown("**核心概念清單（Constructs）**")
    constructs_draft: list[dict[str, Any]] = []
    for idx in range(construct_count):
        with st.container(border=True):
            st.markdown(f"概念 #{idx + 1}")
            r1c1, r1c2, r1c3 = st.columns([2, 2, 2])
            cid = r1c1.text_input("概念 ID", value=f"concept_{idx + 1}", key=f"s2_b_cid_{idx}")
            cname = r1c2.text_input("概念名稱", placeholder="例：批判檢核", key=f"s2_b_cname_{idx}")
            cphase = r1c3.text_input("所屬階段（選填）", placeholder="例：forethought", key=f"s2_b_cphase_{idx}")
            cdef = st.text_area(
                "定義（缺少定義將標黃警示）",
                placeholder="請用一兩句清楚說明此概念的界定...",
                height=70,
                key=f"s2_b_cdef_{idx}",
            )
            cind = st.text_area(
                "概念判讀說明（每行一條，選填；供研究者參考，系統不會拿來比對）",
                placeholder="例：提到查證多方來源\n質疑單一說法的可信度",
                height=65,
                key=f"s2_b_cind_{idx}",
            )
            if cname.strip():
                constructs_draft.append(
                    {
                        "id": cid.strip() or f"concept_{idx + 1}",
                        "name": cname.strip(),
                        "definition": cdef.strip(),
                        "indicators": _lines_to_list(cind),
                        "phase": cphase.strip() or None,
                    }
                )

    rel_text = st.text_area("概念之間的關係（每行一條）", height=80, key="s2_b_relations")
    pit_text = st.text_area("常見編碼誤區（每行一條，選填）", height=80, key="s2_b_pitfalls")
    ref_text = st.text_area(
        "參考文獻／理論出處（APA 格式，每行一條；缺少出處將標黃警示）",
        height=85,
        key="s2_b_references",
    )
    overwrite_b = st.checkbox("若相同 ID 的自訂卡已存在則覆寫", value=False, key="s2_b_overwrite")

    if st.button("儲存自訂理論框架卡（入口 B）", type="primary", key="s2_b_save_btn"):
        try:
            card = FrameworkCard(
                id=fw_id,
                name=fw_name,
                discipline=fw_discipline,
                core_formula=fw_formula.strip() or None,
                constructs=[FrameworkConstruct.model_validate(c) for c in constructs_draft],
                relations=_lines_to_list(rel_text),
                pitfalls=_lines_to_list(pit_text),
                references=_lines_to_list(ref_text),
                review_status=DRAFT_REVIEW_STATUS,
                source_type="custom",
            )
            saved_card, saved_path = repo.save_custom_framework_card(card, overwrite=overwrite_b)
        except Exception as exc:
            st.error(f"儲存失敗：{exc}")
            return

        logger.log_custom_card_created(
            card_kind="framework",
            card_id=saved_card.id,
            card_name=saved_card.name,
            saved_path=str(saved_path),
            reason=f"由表單從零建立自訂框架卡「{saved_card.name}」",
        )
        st.success(f"已儲存自訂框架卡 `{saved_card.id}` 至 `{saved_path}`，並寫入決策紀錄！")
        quality = evaluate_card_quality(saved_card)
        _render_quality_banner(quality)


def _render_custom_entry_c(
    repo: CardRepository,
    logger: DecisionLogger,
    method_cards: list[MethodCard],
    framework_cards: list[FrameworkCard],
) -> None:
    """入口 C：複製現有卡片修改，並自動記錄修改差異與理由（SPEC §2.4）。"""
    st.markdown("#### 入口 C：複製現有卡片並修改（自動記錄修改差異與理由）")
    st.caption("適合「沿用現有方法論或框架，但針對本研究微調階段、概念或編碼規則」的情境。")

    kind = st.radio(
        "要複製的卡片類型",
        ["理論框架卡", "方法論卡"],
        horizontal=True,
        key="s2_c_kind",
    )

    if kind == "理論框架卡":
        fw_by_id = {c.id: c for c in framework_cards}
        src_id = st.selectbox(
            "選擇來源框架卡",
            options=[c.id for c in framework_cards],
            format_func=lambda cid: _format_card_label(fw_by_id[cid]),
            key="s2_c_fw_source",
        )
        orig = fw_by_id[src_id]

        c1, c2, c3 = st.columns(3)
        new_id = c1.text_input("新卡片 ID", value=f"{orig.id}_custom", key=f"s2_c_fw_id_{src_id}")
        new_name = c2.text_input("新卡片名稱", value=f"{orig.name}（自訂版）", key=f"s2_c_fw_name_{src_id}")
        new_disc = c3.text_input("學科領域", value=orig.discipline, key=f"s2_c_fw_disc_{src_id}")
        new_formula = st.text_input(
            "核心公式（選填）",
            value=orig.core_formula or "",
            key=f"s2_c_fw_formula_{src_id}",
        )

        st.markdown("**編輯概念（可新增、刪除或修改定義與概念判讀說明；每筆以分號 `；` 分隔）**")
        orig_rows = [
            {
                "id": c.id,
                "name": c.name,
                "phase": c.phase or "",
                "definition": c.definition,
                "indicators": "；".join(c.indicators),
            }
            for c in orig.constructs
        ]
        edited_df = st.data_editor(
            pd.DataFrame(orig_rows),
            num_rows="dynamic",
            hide_index=True,
            key=f"s2_c_fw_constructs_{src_id}",
        )

        new_relations = st.text_area(
            "概念關係（每行一條）",
            value=_list_to_lines(orig.relations),
            height=90,
            key=f"s2_c_fw_rel_{src_id}",
        )
        new_pitfalls = st.text_area(
            "常見誤區（每行一條）",
            value=_list_to_lines(orig.pitfalls),
            height=90,
            key=f"s2_c_fw_pit_{src_id}",
        )
        new_refs = st.text_area(
            "參考文獻（每行一條）",
            value=_list_to_lines(orig.references),
            height=90,
            key=f"s2_c_fw_ref_{src_id}",
        )
        mod_reason = st.text_area(
            "修改理由（必填，將與差異清單一併寫入卡片與決策紀錄）",
            placeholder="例：本研究為線上學習情境，新增「數位自我監控」概念並精簡不適用之概念。",
            height=75,
            key=f"s2_c_fw_reason_{src_id}",
        )
        overwrite_c = st.checkbox("若相同 ID 已存在則覆寫", value=False, key=f"s2_c_fw_overwrite_{src_id}")

        if st.button("儲存複製修改後的框架卡（入口 C）", type="primary", key=f"s2_c_fw_save_{src_id}"):
            if not mod_reason.strip():
                st.error("請填寫「修改理由」，系統才能完整記錄修改依據。")
                return
            try:
                parsed_constructs: list[FrameworkConstruct] = []
                for row in edited_df.to_dict(orient="records"):
                    rid = _clean_editor_cell(row.get("id"))
                    rname = _clean_editor_cell(row.get("name"))
                    if not rid and not rname:
                        continue
                    raw_ind = _clean_editor_cell(row.get("indicators"))
                    ind_list = [
                        seg.strip()
                        for seg in raw_ind.replace(";", "；").split("；")
                        if seg.strip()
                    ]
                    rphase = _clean_editor_cell(row.get("phase")) or None
                    rdef = _clean_editor_cell(row.get("definition"))
                    parsed_constructs.append(
                        FrameworkConstruct(
                            id=rid,
                            name=rname,
                            definition=rdef,
                            indicators=ind_list,
                            phase=rphase,
                        )
                    )
                modified_card = FrameworkCard(
                    id=new_id,
                    name=new_name,
                    discipline=new_disc,
                    core_formula=new_formula.strip() or None,
                    summary=orig.summary,
                    constructs=parsed_constructs,
                    relations=_lines_to_list(new_relations),
                    pitfalls=_lines_to_list(new_pitfalls),
                    references=_lines_to_list(new_refs),
                    review_status=DRAFT_REVIEW_STATUS,
                    source_type="custom",
                )
                saved_card, saved_path, diffs = repo.clone_and_save_card(
                    orig,
                    modified_card,
                    modification_reason=mod_reason,
                    overwrite=overwrite_c,
                )
            except Exception as exc:
                st.error(f"儲存失敗：{exc}")
                return

            logger.log_custom_card_cloned(
                card_kind="framework",
                source_card_id=orig.id,
                new_card_id=saved_card.id,
                new_card_name=saved_card.name,
                diffs=diffs,
                modification_reason=mod_reason,
                saved_path=str(saved_path),
            )
            st.success(
                f"已複製並儲存自訂框架卡 `{saved_card.id}`（共記錄 {len(diffs)} 項修改差異）至 `{saved_path}`！"
            )
            _render_quality_banner(evaluate_card_quality(saved_card))
            if diffs:
                st.markdown("**已自動記錄的差異摘要**")
                for d in diffs:
                    st.markdown(f"- `{d.field}` ({d.change_type})：{d.summary}")

    else:
        method_by_id = {c.id: c for c in method_cards}
        src_id = st.selectbox(
            "選擇來源方法論卡",
            options=[c.id for c in method_cards],
            format_func=lambda cid: _format_card_label(method_by_id[cid]),
            key="s2_c_m_source",
        )
        orig_m = method_by_id[src_id]

        c1, c2 = st.columns(2)
        new_id = c1.text_input("新方法論卡 ID", value=f"{orig_m.id}_custom", key=f"s2_c_m_id_{src_id}")
        new_name = c2.text_input("新方法論卡名稱", value=f"{orig_m.name}（自訂版）", key=f"s2_c_m_name_{src_id}")
        c3, c4 = st.columns(2)
        new_epi = c3.text_input("知識論立場", value=orig_m.epistemology, key=f"s2_c_m_epi_{src_id}")
        new_logic = c4.text_input("推理邏輯", value=orig_m.logic, key=f"s2_c_m_logic_{src_id}")

        st.markdown("**編輯分析階段與 AI 角色（可新增、刪除或調整階段）**")
        stage_rows = [
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "ai_role": s.ai_role,
            }
            for s in orig_m.stages
        ]
        edited_stages_df = st.data_editor(
            pd.DataFrame(stage_rows),
            num_rows="dynamic",
            hide_index=True,
            key=f"s2_c_m_stages_{src_id}",
        )

        col_a, col_b = st.columns(2)
        new_units = col_a.text_area(
            "分析單位（每行一條）",
            value=_list_to_lines(orig_m.unit_of_analysis),
            height=80,
            key=f"s2_c_m_units_{src_id}",
        )
        new_levels = col_b.text_area(
            "編碼層級（每行一條）",
            value=_list_to_lines(orig_m.code_levels),
            height=80,
            key=f"s2_c_m_levels_{src_id}",
        )
        new_prompts = st.text_area(
            "備忘錄提問（每行一條）",
            value=_list_to_lines(orig_m.memo_prompts),
            height=85,
            key=f"s2_c_m_prompts_{src_id}",
        )
        new_pitfalls = st.text_area(
            "常見誤區（每行一條）",
            value=_list_to_lines(orig_m.pitfalls),
            height=85,
            key=f"s2_c_m_pit_{src_id}",
        )
        new_refs = st.text_area(
            "參考文獻（每行一條）",
            value=_list_to_lines(orig_m.references),
            height=85,
            key=f"s2_c_m_ref_{src_id}",
        )
        mod_reason = st.text_area(
            "修改理由（必填，將與差異清單一併寫入卡片與決策紀錄）",
            placeholder="例：本研究為小規模探索訪談，簡化理論編碼步驟並新增中文脈絡備忘錄提問。",
            height=75,
            key=f"s2_c_m_reason_{src_id}",
        )
        overwrite_m = st.checkbox("若相同 ID 已存在則覆寫", value=False, key=f"s2_c_m_overwrite_{src_id}")

        if st.button("儲存複製修改後的方法論卡（入口 C）", type="primary", key=f"s2_c_m_save_{src_id}"):
            if not mod_reason.strip():
                st.error("請填寫「修改理由」，系統才能完整記錄修改依據。")
                return
            try:
                parsed_stages: list[MethodStage] = []
                for row in edited_stages_df.to_dict(orient="records"):
                    sid = _clean_editor_cell(row.get("id"))
                    sname = _clean_editor_cell(row.get("name"))
                    if not sid and not sname:
                        continue
                    sdesc = _clean_editor_cell(row.get("description"))
                    sai = _clean_editor_cell(row.get("ai_role"))
                    parsed_stages.append(
                        MethodStage(
                            id=sid,
                            name=sname,
                            description=sdesc,
                            ai_role=sai,
                        )
                    )
                modified_method = orig_m.model_copy(
                    update={
                        "id": new_id.strip(),
                        "name": new_name.strip(),
                        "epistemology": new_epi.strip(),
                        "logic": new_logic.strip(),
                        "stages": parsed_stages,
                        "unit_of_analysis": _lines_to_list(new_units),
                        "code_levels": _lines_to_list(new_levels),
                        "memo_prompts": _lines_to_list(new_prompts),
                        "pitfalls": _lines_to_list(new_pitfalls),
                        "references": _lines_to_list(new_refs),
                        "review_status": DRAFT_REVIEW_STATUS,
                        "source_type": "custom",
                    }
                )
                # 透過完整驗證確保所有欄位符合 schema
                validated_method = MethodCard.model_validate(modified_method.model_dump())
                saved_card, saved_path, diffs = repo.clone_and_save_card(
                    orig_m,
                    validated_method,
                    modification_reason=mod_reason,
                    overwrite=overwrite_m,
                )
            except Exception as exc:
                st.error(f"儲存失敗：{exc}")
                return

            logger.log_custom_card_cloned(
                card_kind="method",
                source_card_id=orig_m.id,
                new_card_id=saved_card.id,
                new_card_name=saved_card.name,
                diffs=diffs,
                modification_reason=mod_reason,
                saved_path=str(saved_path),
            )
            st.success(
                f"已複製並儲存自訂方法論卡 `{saved_card.id}`（共記錄 {len(diffs)} 項修改差異）至 `{saved_path}`！"
            )
            _render_quality_banner(evaluate_card_quality(saved_card))
            if diffs:
                st.markdown("**已自動記錄的差異摘要**")
                for d in diffs:
                    st.markdown(f"- `{d.field}` ({d.change_type})：{d.summary}")


def render_stage_2(paths: ProjectPaths | None = None) -> None:
    """渲染「② 選定方法與理論」完整頁面。"""
    _init_stage2_state()
    resolved_paths = paths if paths is not None else get_default_paths()
    repo = CardRepository(custom_cards_dir=resolved_paths.cards_dir)
    logger = DecisionLogger(resolved_paths.decision_log_path)
    project_state = load_project_state(resolved_paths.project_state_path)

    method_cards = repo.list_method_cards(include_custom=True)
    framework_cards = repo.list_framework_cards(include_custom=True)

    st.title("② 選定方法與理論")
    st.caption(
        "拆分為兩層：**方法論卡（必選 1 張，決定分析流程）**＋**理論框架卡（選填 0～多張，提供既有概念起點）**。"
        "本階段完全本機規則運算，不呼叫任何外部 API。"
    )

    if project_state.stage2_selection is not None:
        sel = project_state.stage2_selection
        fw_text = "、".join(sel.framework_card_names) if sel.framework_card_names else "無（純歸納）"
        st.success(
            f"**目前專案已確認選定**：方法論「{sel.method_card_name}」＋ 理論框架「{fw_text}」\n\n"
            f"選擇理由：{sel.selection_reason}"
        )

    tab_select, tab_methods, tab_frameworks, tab_custom = st.tabs(
        [
            "選擇與推薦（引導／專家模式）",
            "方法論卡（分析流程）",
            "理論框架卡（分析概念）",
            "自訂理論卡片（A／B／C）",
        ]
    )

    with tab_select:
        mode_choice = st.radio(
            "操作模式",
            ["引導模式（決策問卷與規則推薦）", "專家模式（跳過問卷直接選卡）"],
            horizontal=True,
            key="s2_mode_radio",
        )
        is_guided = mode_choice.startswith("引導模式")

        rec_result: RecommendationResult | None = None
        if is_guided:
            current_doc: Document | None = st.session_state.get("current_doc")
            doc_profile = (
                extract_data_profile_from_document(current_doc) if current_doc is not None else None
            )
            rec_result = _render_questionnaire_and_recommendations(method_cards, doc_profile)

        _render_selection_and_confirmation(
            mode="guided" if is_guided else "expert",
            method_cards=method_cards,
            framework_cards=framework_cards,
            rec_result=rec_result,
            paths=resolved_paths,
            logger=logger,
            project_state=project_state,
        )

    with tab_methods:
        _render_method_browser(method_cards, repo, logger)

    with tab_frameworks:
        _render_framework_browser(framework_cards, repo, logger)

    with tab_custom:
        st.subheader("自訂理論卡片（SPEC §2.4）")
        entry = st.radio(
            "選擇建立方式",
            [
                "A. 從論文 PDF 擷取（即將推出）",
                "B. 從零建立框架卡（表單）",
                "C. 複製現有卡片修改（自動記錄差異）",
                "D. 匯入卡片檔（.yaml）",
            ],
            horizontal=True,
            key="s2_custom_entry_radio",
        )
        if entry.startswith("A."):
            st.info(
                "**即將推出（入口 A：上傳論文 PDF 由 AI 擷取概念與頁碼引句）**\n\n"
                "此功能將於後續支援 AI 輔助的里程碑中開放，透過本機解析 PDF 並比對原文引句，"
                "再交由研究者逐項審核後存為框架卡。本階段（M2）完全離線運作，不呼叫任何外部 API。"
            )
        elif entry.startswith("B."):
            _render_custom_entry_b(repo, logger)
        elif entry.startswith("D."):
            _render_custom_entry_d(repo, logger)
        else:
            _render_custom_entry_c(repo, logger, method_cards, framework_cards)
