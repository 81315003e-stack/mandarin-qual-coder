"""③ 建立編碼表：引導模式精靈（M4，步驟 1/6 ～ 6/6，對應 SPEC §3.2）。

重用 `stage3.py` 的規則積木編輯器、命中／漏抓／誤抓清單與匯出元件，不重複實作既有功能。
"""

from __future__ import annotations

import re
from typing import Callable

import pandas as pd
import streamlit as st

from qualcoder.analysis.metrics import (
    remap_pinned_quotes_for_merge,
    remove_pinned_quotes_for_code,
)
from qualcoder.cards import CardRepository, FrameworkCard, MethodCard
from qualcoder.codebook import (
    CODE_CARD_GUIDED_PROMPTS,
    BorderlineCandidate,
    Code,
    Codebook,
    CodebookValidationError,
    CodeEvaluationResult,
    CodeExample,
    GuidedWorkflowState,
    ManualAnnotationStore,
    PilotRoundRecord,
    apply_rule_suggestion,
    code_hierarchy_path,
    compute_inter_coder_agreement,
    compute_intra_coder_agreement,
    create_code_with_history,
    delete_code_from_codebook,
    descendant_code_ids,
    detect_decision_points,
    determine_starting_approach,
    draft_codes_from_framework_card,
    export_second_coder_pack_excel,
    find_similar_code_names,
    guided_state_file_path,
    load_guided_state,
    merge_codes,
    ordered_codes_hierarchy,
    parse_second_coder_pack_excel,
    remove_annotations_for_code,
    safe_project_slug,
    sample_segments_for_retest,
    save_guided_state,
    set_code_parent,
    set_manual_annotation,
    split_code,
    stratified_sample_segments,
    suggest_rule_modifications,
    update_code_with_history,
    validate_example_quote,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.llm import (
    PRIVACY_CONSENT_STATEMENT,
    LLMClient,
    LLMError,
    extract_method_card_questions,
    get_api_key,
    has_privacy_consent,
    record_privacy_consent,
    request_coding_hint,
)
from qualcoder.models import Document, Segment
from qualcoder.project_state import Stage2Selection
from qualcoder.ui.privacy_ui import render_code_card_private_notice

GUIDED_STEPS: list[tuple[int, str, str, str]] = [
    (
        1,
        "起點",
        "確認編碼簿要從理論框架出發，或從空白開始歸納。",
        "避免一開始漫無目的，也確保理論概念與資料觀察分層清楚（系統不自動產生關鍵詞）。",
    ),
    (
        2,
        "抽樣試編",
        "分層抽出約 10% 段落逐段閱讀，標記既有代碼、建立新代碼或記錄猶豫段落。",
        "先用小量且具代表性的段落測試想法，比一次讀完整批資料更能早點發現模糊點。",
    ),
    (
        3,
        "代碼卡",
        "逐一檢查每個代碼的名稱、定義、納入／排除條件與典型／邊界例子。",
        "清楚的代碼卡（MacQueen 結構）能確保自己隔天或他人接手時，判讀標準不會飄移。",
    ),
    (
        4,
        "建立規則",
        "用規則積木把判斷標準轉成可自動比對的規則，並依誤抓／漏抓清單調整。",
        "不用會寫 regex，也能讓電腦幫你快速檢查整批資料中可能遺漏或誤判的段落。",
    ),
    (
        5,
        "決策點",
        "系統自動檢查高共現、過大／過少代碼、缺排除條件與飽和狀態，由你拍板並寫下理由。",
        "每一個修訂決定都留下理由與歷程，未來寫論文方法章節時就有完整審計軌跡。",
    ),
    (
        6,
        "編碼者一致性（選用）與匯出",
        "可進行自我重編（Intra-coder）或第二位編碼者一致性（κ / α）檢核，並匯出編碼簿與決策紀錄。",
        "檢驗編碼簿是否穩定可靠，並輸出 Excel / YAML / Markdown / REFI-QDA (.qdc) 檔案。",
    ),
]


def _slugify_new_code_id(name: str, existing_ids: set[str]) -> str:
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_-").lower()
    base = ascii_part if (ascii_part and ascii_part[0].isalnum()) else "code"
    idx = 1
    candidate = base if base != "code" else f"code_{idx}"
    while candidate in existing_ids:
        idx += 1
        candidate = f"{base}_{idx}"
    return candidate[:64]


def _save_gstate(paths: ProjectPaths, state: GuidedWorkflowState) -> GuidedWorkflowState:
    save_guided_state(state, paths)
    st.session_state["s3_guided_state"] = state
    return state


def _load_cards(
    paths: ProjectPaths,
    selection: Stage2Selection,
) -> tuple[MethodCard | None, list[FrameworkCard]]:
    repo = CardRepository(custom_cards_dir=paths.cards_dir)
    method_card: MethodCard | None = None
    try:
        method_card = repo.get_method_card(selection.method_card_id)
    except KeyError:
        method_card = None

    fw_cards: list[FrameworkCard] = []
    for fid in selection.framework_card_ids:
        try:
            fw_cards.append(repo.get_framework_card(fid))
        except KeyError:
            continue
    return method_card, fw_cards


def _render_stepper_header(
    paths: ProjectPaths,
    gstate: GuidedWorkflowState,
) -> GuidedWorkflowState:
    step_num = gstate.current_step
    _, title, what_desc, why_desc = GUIDED_STEPS[step_num - 1]

    st.markdown(f"### 步驟 {step_num}/6：{title}")
    st.progress(step_num / 6.0, text=f"引導模式進度：步驟 {step_num} / 6 — {title}")

    with st.container(border=True):
        st.markdown(f"**這一步要做什麼**：{what_desc}")
        st.caption(f"**為什麼要做這一步**：{why_desc}")

    nav_cols = st.columns(6)
    for idx, (num, label, _, _) in enumerate(GUIDED_STEPS):
        btn_type = "primary" if num == step_num else "secondary"
        if nav_cols[idx].button(
            f"{num}. {label.split('（')[0]}",
            type=btn_type,
            key=f"s3g_step_btn_{num}",
            use_container_width=True,
        ):
            gstate = _save_gstate(paths, gstate.model_copy(update={"current_step": num}))
            st.rerun()

    return gstate


# ── 步驟 1：起點 ──────────────────────────────────────────────────────────


def _render_step_1_origin(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    selection: Stage2Selection,
    method_card: MethodCard | None,
    framework_cards: list[FrameworkCard],
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
) -> None:
    approach = determine_starting_approach(method_card, selection.framework_card_ids)
    approach_labels = {
        "deductive": "演繹起點（先從理論框架概念出發）",
        "inductive": "歸納起點（從空白開始，直接從資料浮現代碼）",
        "hybrid": "混合起點（先確認理論框架初始概念，再從資料歸納補充新代碼）",
    }
    st.info(f"依 ② 的方法論與理論框架設定，您的起點為：**{approach_labels[approach]}**")

    if approach == "inductive":
        st.markdown(
            "您沒有選定理論框架，因此我們將從**空白編碼簿**開始：\n"
            "- 不需要現在就憑空想好全部代碼。\n"
            "- 請直接點「下一步：抽樣試編」，邊讀代表性段落、邊從資料中建立初始代碼。"
        )
        if codebook.codes:
            st.success(f"目前編碼簿已有 {len(codebook.codes)} 個代碼，可直接前往下一步抽樣試編。")
        return

    # 演繹或混合：逐張框架卡確認概念（只帶名稱與定義，絕不產生關鍵詞建議）
    st.caption(
        "設計原則：只帶入框架卡的「概念名稱」與「定義」作為初始代碼起點，系統不從框架卡自動產生任何關鍵詞或規則。"
    )

    existing_origins = {c.origin for c in codebook.codes}
    existing_ids = {c.id for c in codebook.codes}

    selected_to_import: list[Code] = []
    for card in framework_cards:
        st.markdown(f"#### 框架卡：{card.name}")
        drafts = draft_codes_from_framework_card(card, existing_ids=existing_ids)
        for d in drafts:
            existing_ids.add(d.id)

        for idx, draft in enumerate(drafts):
            already_in = draft.origin in existing_origins
            with st.container(border=True):
                c_chk, c_body = st.columns([0.4, 4.6])
                checked = c_chk.checkbox(
                    "納入",
                    value=not already_in,
                    disabled=already_in,
                    key=f"s3g_step1_chk_{card.id}_{idx}_{draft.id}",
                    label_visibility="collapsed",
                )
                status_note = "（已加入編碼簿）" if already_in else ""
                c_body.markdown(f"**{draft.name}**（`{draft.id}`）{status_note}")
                c_body.caption(f"定義：{draft.definition or '（無定義，可於步驟 3 補寫）'}")
                if checked and not already_in:
                    selected_to_import.append(draft)

    reason_text = st.text_input(
        "帶入初始代碼理由（選填，將寫入決策紀錄）",
        value="依 ② 所選理論框架概念作為初始編碼起點（僅帶入名稱與定義）。",
        key="s3g_step1_import_reason",
    )

    if st.button(
        f"確認帶入所選 {len(selected_to_import)} 個框架概念",
        type="primary",
        disabled=len(selected_to_import) == 0,
        key="s3g_step1_confirm_import_btn",
    ):
        new_codes = list(codebook.codes)
        imported_ids: list[str] = []
        for draft in selected_to_import:
            with_hist = create_code_with_history(
                draft,
                reason=reason_text,
                action="imported_from_framework",
            )
            new_codes.append(with_hist)
            imported_ids.append(with_hist.id)

        updated_cb = codebook.model_copy(update={"codes": new_codes})
        try:
            persist_codebook_fn(paths, updated_cb, segments_by_id)
        except CodebookValidationError as exc:
            st.error(str(exc))
            return

        logger.log_framework_concepts_imported(
            project_name=updated_cb.project_name,
            framework_card_ids=list(selection.framework_card_ids),
            imported_code_ids=imported_ids,
            reason=reason_text,
        )
        st.success(f"已帶入 {len(imported_ids)} 個初始代碼！接著請前往步驟 2 抽樣試編。")
        st.rerun()


# ── 步驟 2：抽樣試編 ──────────────────────────────────────────────────────


def _render_step_2_pilot_coding(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    gstate: GuidedWorkflowState,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    method_card: MethodCard | None,
    framework_cards: list[FrameworkCard],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
    persist_annotations_fn: Callable[[ProjectPaths, ManualAnnotationStore], None],
) -> GuidedWorkflowState:
    doc_by_id = {d.document_id: d for d in selected_docs}
    total_segs = sum(len(d.segments) for d in selected_docs)

    # 抽樣控制列
    with st.container(border=True):
        st.markdown("**抽樣設定（分層抽樣：每位受訪者／每個來源至少抽 1 段，固定 seed 可重現）**")
        s1, s2, s3 = st.columns([1.4, 1.2, 1.4])
        ratio_pct = s1.slider(
            "抽樣比例（%）",
            min_value=5,
            max_value=100,
            value=max(5, int(round(gstate.pilot_ratio * 100))),
            step=5,
            key="s3g_pilot_ratio_slider",
        )
        seed_val = int(
            s2.number_input(
                "隨機種子（Random Seed）",
                min_value=0,
                max_value=999999,
                value=int(gstate.pilot_seed),
                step=1,
                key="s3g_pilot_seed_input",
            )
        )
        s3.write("")
        s3.write("")
        if s3.button("開始／重新抽樣本輪段落", type="primary", key="s3g_resample_btn"):
            prior_ids = {
                sid
                for rnd in gstate.pilot_rounds
                for sid in rnd.sampled_segment_ids
            }
            sampled = stratified_sample_segments(
                selected_docs,
                ratio=ratio_pct / 100.0,
                seed=seed_val,
                exclude_segment_ids=prior_ids if prior_ids else None,
            )
            # 若所有段落先前皆已抽過，則允許重抽
            if not sampled:
                sampled = stratified_sample_segments(
                    selected_docs,
                    ratio=ratio_pct / 100.0,
                    seed=seed_val,
                )
            gstate = _save_gstate(
                paths,
                gstate.model_copy(
                    update={
                        "pilot_ratio": ratio_pct / 100.0,
                        "pilot_seed": seed_val,
                        "current_sample_segment_ids": [s.segment_id for s in sampled],
                        "current_sample_index": 0,
                        "current_round_new_code_ids": [],
                    }
                ),
            )
            st.success(f"已依 seed={seed_val} 分層抽出 {len(sampled)} 段（共 {total_segs} 段）！")
            st.rerun()

    # 若尚未抽樣，自動依預設 seed 產生第一輪樣本方便新手直接開始
    valid_sample_ids = [sid for sid in gstate.current_sample_segment_ids if sid in segments_by_id]
    if not valid_sample_ids and selected_docs:
        initial_sampled = stratified_sample_segments(
            selected_docs,
            ratio=gstate.pilot_ratio,
            seed=gstate.pilot_seed,
        )
        valid_sample_ids = [s.segment_id for s in initial_sampled]
        gstate = _save_gstate(
            paths,
            gstate.model_copy(
                update={
                    "current_sample_segment_ids": valid_sample_ids,
                    "current_sample_index": 0,
                }
            ),
        )

    if not valid_sample_ids:
        st.warning("目前所選文件沒有可抽樣的段落。")
        return gstate

    cur_idx = max(0, min(gstate.current_sample_index, len(valid_sample_ids) - 1))
    cur_seg_id = valid_sample_ids[cur_idx]
    cur_seg = segments_by_id[cur_seg_id]
    cur_doc = doc_by_id.get(cur_seg.document_id)

    main_col, side_col = st.columns([2.2, 1.3])

    with main_col:
        st.markdown(
            f"#### 試編段落 {cur_idx + 1} / {len(valid_sample_ids)}（第 {len(gstate.pilot_rounds) + 1} 輪｜seed={gstate.pilot_seed}）"
        )
        speaker_str = f"｜說話者：{cur_seg.speaker}" if cur_seg.speaker else ""
        doc_title = cur_doc.title if cur_doc else cur_seg.document_id
        with st.container(border=True):
            st.caption(f"文件：{doc_title}｜段落 #{cur_seg.index + 1} (`{cur_seg.segment_id}`){speaker_str}")
            st.markdown(f"> {cur_seg.text}")

        # 標記既有代碼
        st.markdown("**1. 為這段選擇適用的既有代碼**")
        existing_pos_for_seg = {
            a.code_id
            for a in annotations.annotations
            if a.segment_id == cur_seg.segment_id and a.label == "should_code"
        }
        code_id_list = [c.id for c in codebook.codes]
        codes_by_id = {c.id: c for c in codebook.codes}

        if code_id_list:
            chosen_codes = st.multiselect(
                "選擇符合這段文字的代碼（可多選）",
                options=code_id_list,
                default=[cid for cid in code_id_list if cid in existing_pos_for_seg],
                format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
                key=f"s3g_pilot_codes_{cur_seg.segment_id}",
            )
            if st.button("儲存本段標記", key=f"s3g_pilot_save_marks_{cur_seg.segment_id}"):
                updated_store = annotations
                chosen_set = set(chosen_codes)
                for cid in code_id_list:
                    if cid in chosen_set and cid not in existing_pos_for_seg:
                        updated_store = set_manual_annotation(
                            updated_store,
                            code_id=cid,
                            document_id=cur_seg.document_id,
                            segment_id=cur_seg.segment_id,
                            label="should_code",
                            note="引導模式步驟 2 試編標記",
                        )
                    elif cid not in chosen_set and cid in existing_pos_for_seg:
                        updated_store = set_manual_annotation(
                            updated_store,
                            code_id=cid,
                            document_id=cur_seg.document_id,
                            segment_id=cur_seg.segment_id,
                            label=None,
                        )
                persist_annotations_fn(paths, updated_store)
                st.success("已儲存此段落的代碼標記！")
                st.rerun()
        else:
            st.caption("目前尚無既有代碼，請於下方直接建立新代碼。")

        # 建立新代碼（必填定義）
        with st.expander("2. 從這段浮現新想法？建立新代碼（建立時須填寫定義）", expanded=(len(codebook.codes) == 0)):
            new_name = st.text_input(
                "新代碼名稱",
                placeholder="例：家庭預設期待",
                key=f"s3g_pilot_new_code_name_{cur_seg.segment_id}",
            )
            new_def = st.text_area(
                "代碼定義（必填，一兩句話說明什麼意思）",
                placeholder="例：受訪者將家庭原有的教育或生涯路徑視為自然、無須討論的選項。",
                height=70,
                key=f"s3g_pilot_new_code_def_{cur_seg.segment_id}",
            )
            if st.button("建立新代碼並標記到本段", key=f"s3g_pilot_create_code_btn_{cur_seg.segment_id}"):
                if not new_name.strip():
                    st.error("請輸入新代碼名稱。")
                elif not new_def.strip():
                    st.error("建立新代碼時請先寫下一兩句「定義」，避免之後忘記意思。")
                else:
                    existing_ids = {c.id for c in codebook.codes}
                    new_id = _slugify_new_code_id(new_name, existing_ids)
                    raw_code = Code(
                        id=new_id,
                        name=new_name.strip(),
                        definition=new_def.strip(),
                        origin="inductive",
                    )
                    created = create_code_with_history(
                        raw_code,
                        reason=f"步驟 2 抽樣試編時自段落 {cur_seg.segment_id} 建立",
                    )
                    updated_cb = codebook.model_copy(update={"codes": [*codebook.codes, created]})
                    persist_codebook_fn(paths, updated_cb, segments_by_id)
                    updated_store = set_manual_annotation(
                        annotations,
                        code_id=created.id,
                        document_id=cur_seg.document_id,
                        segment_id=cur_seg.segment_id,
                        label="should_code",
                        note="引導模式步驟 2 建立並標記",
                    )
                    persist_annotations_fn(paths, updated_store)
                    logger.log_code_created(
                        project_name=updated_cb.project_name,
                        code_id=created.id,
                        code_name=created.name,
                        origin=created.origin,
                        reason=f"步驟 2 抽樣試編自段落 {cur_seg.segment_id} 歸納建立",
                    )
                    gstate = _save_gstate(
                        paths,
                        gstate.model_copy(
                            update={
                                "current_round_new_code_ids": [
                                    *gstate.current_round_new_code_ids,
                                    created.id,
                                ]
                            }
                        ),
                    )
                    st.success(f"已建立代碼「{created.name}」並標記到這一段！")
                    st.rerun()

        # 邊界例子候選、跳過與上下段切換
        b1, b2, b3, b4 = st.columns([1.4, 1.0, 1.0, 1.0])
        if b1.button("這段很難判斷（存成邊界候選）", key=f"s3g_mark_borderline_{cur_seg.segment_id}"):
            already_saved = any(c.segment_id == cur_seg.segment_id for c in gstate.borderline_candidates)
            if not already_saved:
                cand = BorderlineCandidate(
                    segment_id=cur_seg.segment_id,
                    document_id=cur_seg.document_id,
                    text=cur_seg.text,
                    note="步驟 2 標記為難以判斷",
                )
                gstate = _save_gstate(
                    paths,
                    gstate.model_copy(
                        update={"borderline_candidates": [*gstate.borderline_candidates, cand]}
                    ),
                )
                st.success("已存成邊界例子候選！可在步驟 3 代碼卡中一鍵帶入。")
                st.rerun()
            else:
                st.info("這一段已經在邊界例子候選清單中。")

        if b2.button("上一段", disabled=(cur_idx == 0), key="s3g_pilot_prev_seg"):
            gstate = _save_gstate(paths, gstate.model_copy(update={"current_sample_index": cur_idx - 1}))
            st.rerun()

        if b3.button("跳過這段", disabled=(cur_idx >= len(valid_sample_ids) - 1), key="s3g_pilot_skip_seg"):
            gstate = _save_gstate(paths, gstate.model_copy(update={"current_sample_index": cur_idx + 1}))
            st.rerun()

        if b4.button("下一段", disabled=(cur_idx >= len(valid_sample_ids) - 1), key="s3g_pilot_next_seg"):
            gstate = _save_gstate(paths, gstate.model_copy(update={"current_sample_index": cur_idx + 1}))
            st.rerun()

        # 完成本輪試編（記錄本輪新增幾個代碼供步驟 5 飽和判斷）
        st.divider()
        new_cnt = len(set(gstate.current_round_new_code_ids))
        r_col1, r_col2 = st.columns([2.5, 1.5])
        r_col1.caption(
            f"本輪（第 {len(gstate.pilot_rounds) + 1} 輪）目前已新增 **{new_cnt}** 個新代碼；"
            f"歷史已完成 **{len(gstate.pilot_rounds)}** 輪試編。"
        )
        if r_col2.button("完成本輪試編（記錄輪次）", key="s3g_complete_round_btn"):
            next_round_num = len(gstate.pilot_rounds) + 1
            round_rec = PilotRoundRecord(
                round_number=next_round_num,
                seed=gstate.pilot_seed,
                ratio=gstate.pilot_ratio,
                sampled_segment_ids=list(valid_sample_ids),
                new_codes_count=new_cnt,
            )
            gstate = _save_gstate(
                paths,
                gstate.model_copy(
                    update={
                        "pilot_rounds": [*gstate.pilot_rounds, round_rec],
                        "current_round_new_code_ids": [],
                    }
                ),
            )
            logger.log_pilot_round_completed(
                project_name=codebook.project_name,
                round_number=next_round_num,
                seed=gstate.pilot_seed,
                ratio=gstate.pilot_ratio,
                sampled_count=len(valid_sample_ids),
                new_codes_count=new_cnt,
            )
            st.success(
                f"已記錄第 {next_round_num} 輪試編完成（新增 {new_cnt} 個代碼）！"
                "後續步驟 5 會依輪次紀錄自動協助判斷是否接近飽和。"
            )
            st.rerun()

    # ── 右側面板：方法論卡提問 ＋ AI「給我提示」 ──────────────────────────
    with side_col:
        st.markdown("#### 方法論提問參考")
        method_title = method_card.name if method_card else "一般質性分析"
        st.caption(f"依據所選方法論卡：{method_title}")
        for q in extract_method_card_questions(method_card):
            st.markdown(f"- {q}")

        st.divider()
        st.markdown("#### 思考卡住了？AI 提問助手")
        st.caption("AI 只會用 2–3 個問題幫你思考，不會給你代碼名稱或答案（使用 Claude Sonnet 5.5）。")

        api_key = get_api_key(base_dir=paths.base_dir)
        if not api_key:
            st.button(
                "給我提示（需先設定 Claude API 金鑰）",
                disabled=True,
                key="s3g_hint_btn_disabled",
            )
            st.caption("尚未設定 Claude API 金鑰。設定後即可在此取得反思提問（其餘功能皆不需金鑰）。")
            if st.button("前往「⚙ AI 設定（Claude API）」", key="s3g_goto_ai_settings_btn"):
                st.session_state["_nav_target_page"] = "⚙ AI 設定（Claude API）"
                st.rerun()
        else:
            consent_ok = has_privacy_consent(paths.decision_log_path)
            if not consent_ok:
                st.warning("首次呼叫 AI 前，請先完成一次性的去識別化與研究倫理確認：")
                chk = st.checkbox(
                    PRIVACY_CONSENT_STATEMENT,
                    value=False,
                    key="s3g_inline_privacy_chk",
                )
                if st.button(
                    "確認同意並啟用「給我提示」",
                    disabled=not chk,
                    key="s3g_inline_privacy_confirm_btn",
                ):
                    record_privacy_consent(paths.decision_log_path)
                    st.success("已寫入決策紀錄，現在可以使用「給我提示」了！")
                    st.rerun()

            if st.button(
                "給我提示",
                type="secondary",
                disabled=(not consent_ok or cur_doc is None),
                key=f"s3g_hint_btn_{cur_seg.segment_id}",
            ):
                assert cur_doc is not None
                client = LLMClient(paths=paths)
                try:
                    hint_res = request_coding_hint(
                        llm_client=client,
                        document=cur_doc,
                        segment=cur_seg,
                        method_card=method_card,
                        framework_cards=framework_cards,
                        existing_code_names=[c.name for c in codebook.codes],
                        project_name=codebook.project_name,
                        logger=logger,
                    )
                    st.session_state[f"s3g_last_hint_{cur_seg.segment_id}"] = hint_res
                except LLMError as exc:
                    st.error(str(exc))

            saved_hint = st.session_state.get(f"s3g_last_hint_{cur_seg.segment_id}")
            if saved_hint is not None:
                with st.container(border=True):
                    st.markdown("**AI 思考提問：**")
                    st.markdown(saved_hint.text)
                    st.caption(
                        f"本次用量：輸入 {saved_hint.response.input_tokens} / "
                        f"輸出 {saved_hint.response.output_tokens} tokens（約 ${saved_hint.response.estimated_cost_usd:.5f} USD）"
                    )
                    if saved_hint.response.budget_warning:
                        st.warning(saved_hint.response.budget_warning)
                    if saved_hint.mentioned_names:
                        st.warning(
                            "AI 提到了代碼名稱（"
                            + "、".join(saved_hint.mentioned_names)
                            + "），請自行判斷是否採用，不要被 AI 帶著走。"
                        )

    return gstate


# ── 步驟 3：代碼卡 ────────────────────────────────────────────────────────


def _render_step_3_code_cards(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    gstate: GuidedWorkflowState,
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
    replace_code_fn: Callable[[Codebook, Code], Codebook],
) -> None:
    if not codebook.codes:
        st.info("目前編碼簿還沒有任何代碼。請先回到步驟 1 帶入框架概念，或在步驟 2 試編建立代碼。")
        return

    ordered = ordered_codes_hierarchy(codebook.codes)
    codes_by_id = {c.id: c for c in codebook.codes}
    code_ids = [c.id for c, _ in ordered]

    selected_id = st.selectbox(
        "選擇要逐項檢查的代碼卡",
        options=code_ids,
        format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
        key="s3g_step3_code_select",
    )
    code = codes_by_id[selected_id]

    # 名稱相似度提醒
    similar = find_similar_code_names(code, codebook.codes)
    if similar:
        sim_lines = "；".join(f"「{other.name}」（{reason}）" for other, reason in similar)
        st.warning(f"名稱相似提醒：此代碼名稱與下列代碼很接近 — {sim_lines}。建議確認是否需改名或合併。")

    st.caption(f"階層路徑：{code_hierarchy_path(code, codes_by_id)} ｜ 來源：`{code.origin}`")

    # 依 SPEC 表格逐欄呈現新手引導問句
    c1, c2 = st.columns(2)
    with c1:
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['name']['prompt']}")
        edit_name = st.text_input("名稱", value=code.name, key=f"s3g_s3_name_{code.id}")
    with c2:
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['parent_id']['prompt']}")
        forbidden = {code.id} | descendant_code_ids(code.id, codebook.codes)
        allowed_parents = [None, *[c.id for c, _ in ordered if c.id not in forbidden]]
        cur_p_idx = allowed_parents.index(code.parent_id) if code.parent_id in allowed_parents else 0
        edit_parent = st.selectbox(
            "上層代碼（選填）",
            options=allowed_parents,
            index=cur_p_idx,
            format_func=lambda pid: "（無，頂層代碼）"
            if pid is None
            else f"{codes_by_id[pid].name} ({pid})",
            key=f"s3g_s3_parent_{code.id}",
        )

    st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['definition']['prompt']}")
    edit_def = st.text_area("定義", value=code.definition, height=75, key=f"s3g_s3_def_{code.id}")

    ic, ec = st.columns(2)
    with ic:
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['inclusion']['prompt']}")
        edit_inc = st.text_area("納入條件", value=code.inclusion, height=80, key=f"s3g_s3_inc_{code.id}")
    with ec:
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['exclusion']['prompt']}")
        edit_exc = st.text_area("排除條件", value=code.exclusion, height=80, key=f"s3g_s3_exc_{code.id}")

    render_code_card_private_notice(edit_def, edit_inc, edit_exc)

    edit_reason = st.text_input(
        "修改理由（引導模式建議填寫一句話，留作研究審計紀錄）",
        key=f"s3g_s3_reason_{code.id}",
    )

    if st.button("儲存這張代碼卡", type="primary", key=f"s3g_s3_save_btn_{code.id}"):
        try:
            candidate = code.model_copy(
                update={
                    "name": edit_name.strip(),
                    "parent_id": edit_parent,
                    "definition": edit_def.strip(),
                    "inclusion": edit_inc.strip(),
                    "exclusion": edit_exc.strip(),
                }
            )
            updated_code, diffs = update_code_with_history(code, candidate, reason=edit_reason)
            if not diffs:
                st.info("欄位內容沒有變動。")
            else:
                updated_cb = replace_code_fn(codebook, updated_code)
                updated_cb = Codebook.model_validate(updated_cb.model_dump())
                persist_codebook_fn(paths, updated_cb, segments_by_id)
                logger.log_code_updated(
                    project_name=updated_cb.project_name,
                    code_id=updated_code.id,
                    code_name=updated_code.name,
                    diffs=diffs,
                    reason=edit_reason,
                )
                st.success("已儲存代碼卡修改並更新歷程！")
                st.rerun()
        except Exception as exc:
            st.error(f"儲存失敗：{exc}")

    st.divider()
    ex_col1, ex_col2 = st.columns(2)

    # 典型例子：從已手動標記的段落一鍵挑選（沿用逐字驗證機制）
    with ex_col1:
        st.markdown("**典型例子**")
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['typical_examples']['prompt']}")
        for ex in code.typical_examples:
            st.markdown(f"- `{ex.segment_id}`：「{ex.quote}」")

        coded_seg_ids = [
            a.segment_id
            for a in annotations.annotations
            if a.code_id == code.id and a.label == "should_code" and a.segment_id in segments_by_id
        ]
        existing_typ_sids = {e.segment_id for e in code.typical_examples}
        pickable = [sid for sid in coded_seg_ids if sid not in existing_typ_sids]

        if pickable:
            pick_sid = st.selectbox(
                "從已標記段落一鍵挑選典型例子",
                options=pickable,
                format_func=lambda sid: f"{sid}：{segments_by_id[sid].text[:36]}…",
                key=f"s3g_pick_typ_{code.id}",
            )
            if st.button("一鍵加入典型例子", key=f"s3g_pick_typ_btn_{code.id}"):
                seg = segments_by_id[pick_sid]
                example = CodeExample(
                    segment_id=seg.segment_id,
                    document_id=seg.document_id,
                    quote=seg.text,
                    note="從步驟 2 已標記段落一鍵帶入",
                )
                err = validate_example_quote(example, segments_by_id)
                if err:
                    st.error(err)
                else:
                    cand = code.model_copy(
                        update={"typical_examples": [*code.typical_examples, example]}
                    )
                    updated_code, diffs = update_code_with_history(code, cand, reason="從已標段落挑入典型例子")
                    updated_cb = replace_code_fn(codebook, updated_code)
                    persist_codebook_fn(paths, updated_cb, segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason="從已標段落挑入典型例子",
                        )
                    st.success("已通過逐字驗證並加入典型例子！")
                    st.rerun()
        else:
            st.caption("（尚無可帶入的新已標段落；可先於步驟 2 標記此代碼，或至專家模式手動選段。）")

    # 邊界例子：從步驟 2「這段很難判斷」帶入
    with ex_col2:
        st.markdown("**邊界例子**")
        st.caption(f"💡 {CODE_CARD_GUIDED_PROMPTS['borderline_examples']['prompt']}")
        for ex in code.borderline_examples:
            st.markdown(f"- `{ex.segment_id}`：「{ex.quote}」")

        existing_bdr_sids = {e.segment_id for e in code.borderline_examples}
        valid_cands = [
            c
            for c in gstate.borderline_candidates
            if c.segment_id in segments_by_id and c.segment_id not in existing_bdr_sids
        ]
        if valid_cands:
            cand_map = {c.segment_id: c for c in valid_cands}
            chosen_bdr_sid = st.selectbox(
                "從步驟 2「這段很難判斷」帶入邊界例子",
                options=list(cand_map.keys()),
                format_func=lambda sid: f"{sid}：{cand_map[sid].text[:36]}…",
                key=f"s3g_pick_bdr_{code.id}",
            )
            bdr_note = st.text_input(
                "邊界說明（為何猶豫／最終是否納入）",
                value=cand_map[chosen_bdr_sid].note,
                key=f"s3g_pick_bdr_note_{code.id}",
            )
            if st.button("帶入為邊界例子", key=f"s3g_pick_bdr_btn_{code.id}"):
                seg = segments_by_id[chosen_bdr_sid]
                example = CodeExample(
                    segment_id=seg.segment_id,
                    document_id=seg.document_id,
                    quote=seg.text,
                    note=bdr_note.strip(),
                )
                err = validate_example_quote(example, segments_by_id)
                if err:
                    st.error(err)
                else:
                    cand = code.model_copy(
                        update={"borderline_examples": [*code.borderline_examples, example]}
                    )
                    updated_code, diffs = update_code_with_history(code, cand, reason="從步驟 2 帶入邊界例子")
                    updated_cb = replace_code_fn(codebook, updated_code)
                    persist_codebook_fn(paths, updated_cb, segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason="從步驟 2 帶入邊界例子",
                        )
                    st.success("已通過逐字驗證並帶入邊界例子！")
                    st.rerun()
        else:
            st.caption("（步驟 2 尚無新的「這段很難判斷」候選段落。）")


# ── 步驟 4：建立規則（重用專家模式元件 ＋ 純本機規則建議） ────────────────


def _render_step_4_rules(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
    replace_code_fn: Callable[[Codebook, Code], Codebook],
    render_rule_editor_fn: Callable[..., None],
    render_hits_tab_fn: Callable[..., None],
) -> None:
    if not codebook.codes:
        st.info("請先在步驟 1 或步驟 2 建立至少一個代碼，再建立比對規則。")
        return

    ordered = ordered_codes_hierarchy(codebook.codes)
    codes_by_id = {c.id: c for c in codebook.codes}
    code_ids = [c.id for c, _ in ordered]

    selected_id = st.selectbox(
        "選擇要設定規則的代碼",
        options=code_ids,
        format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
        key="s3g_step4_code_select",
    )
    st.session_state["s3_active_code_id"] = selected_id
    code = codes_by_id[selected_id]
    ev = evaluations[selected_id]

    # 本機計算的規則修改建議（純本機、不用 AI，僅源自使用者標記的誤抓與漏抓段落）
    suggestions = suggest_rule_modifications(code, ev)
    if suggestions:
        st.markdown("#### 本機規則調整建議（依您標記的誤抓／漏抓段落計算，不呼叫 AI）")
        for idx, sug in enumerate(suggestions):
            with st.container(border=True):
                c_msg, c_act = st.columns([3.5, 1.0])
                c_msg.markdown(f"**{sug.message}**")
                c_msg.caption(
                    f"類型：{'新增排除詞' if sug.suggestion_type == 'add_exclude' else '新增納入詞'} ｜ "
                    f"出現比例：{sug.count}/{sug.total}（{sug.ratio * 100:.0f}%）"
                )
                if c_act.button("採用", key=f"s3g_adopt_sug_{code.id}_{idx}_{sug.term}"):
                    updated_code, diffs = apply_rule_suggestion(code, sug)
                    updated_cb = replace_code_fn(codebook, updated_code)
                    persist_codebook_fn(paths, updated_cb, segments_by_id)
                    logger.log_rule_suggestion_adopted(
                        project_name=updated_cb.project_name,
                        code_id=updated_code.id,
                        code_name=updated_code.name,
                        suggestion_type=sug.suggestion_type,
                        term=sug.term,
                    )
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason=f"採用本機規則建議：{sug.term}",
                            action="code_rules_updated",
                        )
                    st.success(f"已採用建議並更新規則（「{sug.term}」）！")
                    st.rerun()
    else:
        st.caption(
            "💡 當您標記足夠的「這是誤抓」或「應該編這個代碼（漏抓）」段落時，系統會在此純本機計算常見排除詞／納入詞建議。"
        )

    st.divider()
    render_rule_editor_fn(paths, codebook, code, segments_by_id, logger)

    st.divider()
    st.markdown("#### 即時命中／漏抓／誤抓清單")
    render_hits_tab_fn(paths, codebook, annotations, selected_docs, evaluations)


# ── 步驟 5：決策點 ────────────────────────────────────────────────────────


def _render_step_5_decision_points(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    gstate: GuidedWorkflowState,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
    persist_annotations_fn: Callable[[ProjectPaths, ManualAnnotationStore], None],
    replace_code_fn: Callable[[Codebook, Code], Codebook],
) -> GuidedWorkflowState:
    total_segs = sum(len(d.segments) for d in selected_docs)
    points = detect_decision_points(
        codebook,
        evaluations,
        total_segments=total_segs,
        pilot_rounds=gstate.pilot_rounds,
    )

    flash_msg = st.session_state.pop("s3g_dp_flash_success", None)
    if flash_msg:
        st.success(flash_msg)

    pending_points = [p for p in points if p.key not in gstate.resolved_decision_keys]
    st.metric("待判斷的決策點數量", len(pending_points))

    if not pending_points:
        st.success("目前沒有尚未處理的決策點！您可以前往步驟 6 進行編碼者一致性檢核或匯出編碼簿。")
        return gstate

    codes_by_id = {c.id: c for c in codebook.codes}

    for dp in pending_points:
        with st.container(border=True):
            st.markdown(f"#### {dp.title}")
            st.markdown(f"**系統提問：{dp.question}**")
            st.caption(dp.detail)

            choice = st.radio(
                "您的決定",
                options=dp.options,
                horizontal=True,
                key=f"s3g_dp_choice_{dp.key}",
            )

            # 依不同選項顯示必要的補充欄位
            extra_keep_id: str | None = None
            extra_parent_id: str | None = None
            extra_target_merge_id: str | None = None
            extra_exclusion_text: str = ""
            split_specs: list[tuple[str, str, str]] = []
            keep_source_parent = True

            if dp.detection_type == "cooccurrence_high" and len(dp.code_ids) == 2:
                c_a, c_b = dp.code_ids[0], dp.code_ids[1]
                if choice == "合併":
                    extra_keep_id = st.selectbox(
                        "保留哪一個代碼？（另一個將合併進來）",
                        options=[c_a, c_b],
                        format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
                        key=f"s3g_dp_keep_{dp.key}",
                    )
                elif choice == "改成上下層":
                    extra_parent_id = st.selectbox(
                        "哪一個作為上層代碼？",
                        options=[c_a, c_b],
                        format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
                        key=f"s3g_dp_parent_{dp.key}",
                    )

            elif dp.detection_type == "hit_rate_high" and dp.code_ids and choice == "拆分":
                src_id = dp.code_ids[0]
                st.caption("請填寫拆出的 2 個子代碼（會保留原代碼歷程）：")
                sc1, sc2 = st.columns(2)
                s1_id = sc1.text_input("子代碼 1 ID", value=f"{src_id}_a", key=f"s3g_dp_sp1_id_{dp.key}")
                s1_name = sc1.text_input("子代碼 1 名稱", key=f"s3g_dp_sp1_name_{dp.key}")
                s1_def = sc1.text_input("子代碼 1 定義", key=f"s3g_dp_sp1_def_{dp.key}")
                s2_id = sc2.text_input("子代碼 2 ID", value=f"{src_id}_b", key=f"s3g_dp_sp2_id_{dp.key}")
                s2_name = sc2.text_input("子代碼 2 名稱", key=f"s3g_dp_sp2_name_{dp.key}")
                s2_def = sc2.text_input("子代碼 2 定義", key=f"s3g_dp_sp2_def_{dp.key}")
                keep_source_parent = st.checkbox(
                    "保留原代碼作為上層代碼",
                    value=True,
                    key=f"s3g_dp_sp_keep_{dp.key}",
                )
                split_specs = [(s1_id, s1_name, s1_def), (s2_id, s2_name, s2_def)]

            elif dp.detection_type == "hit_count_low" and dp.code_ids and choice == "併入其他代碼":
                src_id = dp.code_ids[0]
                other_ids = [c.id for c in codebook.codes if c.id != src_id]
                if other_ids:
                    extra_target_merge_id = st.selectbox(
                        "併入哪一個既有代碼？",
                        options=other_ids,
                        format_func=lambda cid: f"{codes_by_id[cid].name}（{cid}）",
                        key=f"s3g_dp_merge_into_{dp.key}",
                    )
                else:
                    st.warning("目前沒有其他代碼可供併入。")

            elif dp.detection_type == "missing_exclusion" and dp.code_ids and choice == "補上":
                extra_exclusion_text = st.text_area(
                    "請補寫此代碼的排除條件（什麼情況不要編？）",
                    height=70,
                    key=f"s3g_dp_excl_text_{dp.key}",
                )

            reason = st.text_input(
                "請寫下一句決定理由（引導模式必填，將寫入決策紀錄）*",
                placeholder="例：兩個概念在理論上層次不同，保留為上下層關係較能保留細節。",
                key=f"s3g_dp_reason_{dp.key}",
            )

            if st.button("確認決定並執行", type="primary", key=f"s3g_dp_apply_{dp.key}"):
                if not reason.strip():
                    st.error("引導模式的每個決策點都必須填寫一句理由，請補充後再確認。")
                    continue

                try:
                    updated_cb = codebook
                    updated_ann = annotations
                    details: dict[str, object] = {}

                    if dp.detection_type == "cooccurrence_high" and len(dp.code_ids) == 2:
                        c_a, c_b = dp.code_ids[0], dp.code_ids[1]
                        if choice == "合併":
                            keep_id = extra_keep_id or c_a
                            merge_id = c_b if keep_id == c_a else c_a
                            updated_cb, updated_ann = merge_codes(
                                codebook,
                                annotations,
                                keep_code_id=keep_id,
                                merge_code_id=merge_id,
                                reason=reason,
                            )
                            remap_pinned_quotes_for_merge(
                                paths,
                                codebook.project_name,
                                keep_code_id=keep_id,
                                merge_code_id=merge_id,
                            )
                            details = {"keep_code_id": keep_id, "merged_code_id": merge_id}
                        elif choice == "改成上下層":
                            parent_id = extra_parent_id or c_a
                            child_id = c_b if parent_id == c_a else c_a
                            updated_cb = set_code_parent(
                                codebook,
                                child_code_id=child_id,
                                parent_code_id=parent_id,
                                reason=reason,
                            )
                            details = {"parent_code_id": parent_id, "child_code_id": child_id}

                    elif dp.detection_type == "hit_rate_high" and dp.code_ids and choice == "拆分":
                        updated_cb = split_code(
                            codebook,
                            source_code_id=dp.code_ids[0],
                            new_subcodes=split_specs,
                            keep_source_as_parent=keep_source_parent,
                            reason=reason,
                        )
                        if not keep_source_parent:
                            updated_ann = remove_annotations_for_code(annotations, dp.code_ids[0])
                            remove_pinned_quotes_for_code(paths, codebook.project_name, dp.code_ids[0])
                        details = {"new_subcode_ids": [s[0].strip() for s in split_specs]}

                    elif dp.detection_type == "hit_count_low" and dp.code_ids:
                        src_id = dp.code_ids[0]
                        if choice == "併入其他代碼":
                            if not extra_target_merge_id:
                                st.error("請選擇要併入的目標代碼。")
                                continue
                            updated_cb, updated_ann = merge_codes(
                                codebook,
                                annotations,
                                keep_code_id=extra_target_merge_id,
                                merge_code_id=src_id,
                                reason=reason,
                            )
                            remap_pinned_quotes_for_merge(
                                paths,
                                codebook.project_name,
                                keep_code_id=extra_target_merge_id,
                                merge_code_id=src_id,
                            )
                            details = {"keep_code_id": extra_target_merge_id, "merged_code_id": src_id}
                        elif choice == "刪除":
                            updated_cb, updated_ann = delete_code_from_codebook(
                                codebook, annotations, code_id=src_id
                            )
                            remove_pinned_quotes_for_code(paths, codebook.project_name, src_id)
                            details = {"deleted_code_id": src_id}

                    elif dp.detection_type == "missing_exclusion" and dp.code_ids and choice == "補上":
                        if not extra_exclusion_text.strip():
                            st.error("請輸入要補上的排除條件內容。")
                            continue
                        target = codebook.get_code(dp.code_ids[0])
                        cand = target.model_copy(update={"exclusion": extra_exclusion_text.strip()})
                        updated_code, _ = update_code_with_history(target, cand, reason=reason)
                        updated_cb = replace_code_fn(codebook, updated_code)

                    if updated_cb is not codebook:
                        persist_codebook_fn(paths, updated_cb, segments_by_id)
                    if updated_ann is not annotations:
                        persist_annotations_fn(paths, updated_ann)

                    logger.log_decision_point_resolved(
                        project_name=codebook.project_name,
                        detection_type=dp.detection_type,
                        code_ids=dp.code_ids,
                        choice=choice,
                        reason=reason,
                        details=details,
                    )

                    new_resolved = [*gstate.resolved_decision_keys, dp.key]
                    next_step = gstate.current_step
                    next_seed = gstate.pilot_seed
                    if dp.detection_type == "saturation_reached" and choice == "再試編一輪":
                        next_step = 2
                        next_seed = gstate.pilot_seed + 1

                    gstate = _save_gstate(
                        paths,
                        gstate.model_copy(
                            update={
                                "resolved_decision_keys": new_resolved,
                                "current_step": next_step,
                                "pilot_seed": next_seed,
                            }
                        ),
                    )
                    st.session_state["s3g_dp_flash_success"] = f"已完成決策「{choice}」並寫入決策紀錄！"
                    st.rerun()
                except Exception as exc:
                    st.error(f"執行失敗：{exc}")

    return gstate


# ── 步驟 6：編碼者一致性（選用）與匯出 ───────────────────────────────────


def _render_step_6_agreement_and_export(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
    render_export_tab_fn: Callable[..., None],
) -> None:
    tab_intra, tab_inter, tab_export = st.tabs(
        [
            "自我一致性（Intra-coder）",
            "第二位編碼者（Inter-coder）",
            "匯出編碼簿與決策紀錄",
        ]
    )

    code_names = {c.id: c.name for c in codebook.codes}
    slug = safe_project_slug(codebook.project_name)

    # ── 1. 自我一致性：從已人工標記段落隨機抽 10 段隱藏先前標記重編 ────────
    with tab_intra:
        st.caption(
            "從您已人工標記的段落隨機抽最多 10 段，隱藏先前的標記讓您重新判斷，計算前後百分比一致與每個代碼的 Cohen's κ。"
        )
        original_by_seg: dict[str, set[str]] = {}
        for ann in annotations.annotations:
            if ann.label == "should_code" and ann.segment_id in segments_by_id:
                original_by_seg.setdefault(ann.segment_id, set()).add(ann.code_id)

        if not original_by_seg or not codebook.codes:
            st.info("目前尚無已人工標記的段落（或編碼簿無代碼）。可先於步驟 2 試編標記段落後再進行自我一致性檢核。")
        else:
            retest_seed = int(
                st.number_input("自我重編抽樣種子（seed）", min_value=0, max_value=999999, value=101, key="s3g_intra_seed")
            )
            retest_ids = sample_segments_for_retest(list(original_by_seg.keys()), count=10, seed=retest_seed)
            st.markdown(f"已抽出 **{len(retest_ids)}** 段（已隱藏您先前的標記），請逐段重編：")

            retest_codings: dict[str, set[str]] = {}
            for idx, sid in enumerate(retest_ids, start=1):
                seg = segments_by_id[sid]
                with st.container(border=True):
                    st.caption(f"重編段落 #{idx} (`{sid}`)")
                    st.write(seg.text)
                    picked = st.multiselect(
                        "您現在會編哪些代碼？",
                        options=list(code_names.keys()),
                        format_func=lambda cid: f"{code_names[cid]}（{cid}）",
                        key=f"s3g_intra_retest_{retest_seed}_{sid}",
                    )
                    retest_codings[sid] = set(picked)

            if st.button("計算自我一致性（百分比一致 & Cohen's κ）", type="primary", key="s3g_calc_intra_btn"):
                report = compute_intra_coder_agreement(
                    code_names=code_names,
                    segment_ids=retest_ids,
                    original_codings=original_by_seg,
                    retest_codings=retest_codings,
                )
                m1, m2 = st.columns(2)
                m1.metric("平均百分比一致率", f"{report.mean_percent_agreement * 100:.1f}%")
                m2.metric("平均 Cohen's κ", f"{report.mean_cohens_kappa:.3f}")
                rows = [
                    {
                        "代碼 ID": m.code_id,
                        "代碼名稱": m.code_name,
                        "比較段數": m.segment_count,
                        "百分比一致率": f"{m.percent_agreement * 100:.1f}%",
                        "Cohen's κ": round(m.cohens_kappa, 4),
                    }
                    for m in report.per_code
                ]
                st.dataframe(pd.DataFrame(rows), hide_index=True)

    # ── 2. 第二位編碼者：匯出待編碼段落包 Excel → 匯入計算 κ 與 Krippendorff's α ──
    with tab_inter:
        st.caption(
            "匯出一份不含您先前標記的「待編碼段落包（.xlsx）」給第二位編碼者填寫（符合填 1，不符合填 0 或留白），"
            "收回匯入後自動計算每個代碼的 Cohen's κ 與整體 Krippendorff's α（nominal）。"
        )
        all_segments = [seg for doc in selected_docs for seg in doc.segments]
        if not codebook.codes or not all_segments:
            st.info("請先建立至少一個代碼並納入去識別化文件。")
        else:
            pack_bytes = export_second_coder_pack_excel(codebook, all_segments)
            st.download_button(
                "下載「待編碼段落包」給第二位編碼者 (.xlsx)",
                data=pack_bytes,
                file_name=f"{slug}_second_coder_pack.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="s3g_dl_second_coder_pack",
            )

            uploaded_pack = st.file_uploader(
                "匯入第二位編碼者填寫完成的 Excel (.xlsx)",
                type=["xlsx"],
                key="s3g_upload_second_coder_pack",
            )
            if uploaded_pack is not None:
                try:
                    seg_ids, coder2_codings = parse_second_coder_pack_excel(
                        uploaded_pack.getvalue(),
                        known_code_ids=list(code_names.keys()),
                    )
                    # 第一位編碼者結果取目前最終編碼結果（規則 − 誤抓 ＋ 人工）
                    coder1_codings: dict[str, set[str]] = {}
                    for cid, ev in evaluations.items():
                        for entry in ev.final_codings:
                            coder1_codings.setdefault(entry.segment_id, set()).add(cid)

                    report = compute_inter_coder_agreement(
                        code_names=code_names,
                        segment_ids=seg_ids,
                        coder1_codings=coder1_codings,
                        coder2_codings=coder2_codings,
                    )
                    m1, m2, m3 = st.columns(3)
                    m1.metric("比較段落數", report.segment_count)
                    m2.metric("平均 Cohen's κ", f"{report.mean_cohens_kappa:.3f}")
                    m3.metric(
                        "整體 Krippendorff's α (nominal)",
                        f"{(report.krippendorffs_alpha or 0.0):.3f}",
                    )
                    rows = [
                        {
                            "代碼 ID": m.code_id,
                            "代碼名稱": m.code_name,
                            "百分比一致率": f"{m.percent_agreement * 100:.1f}%",
                            "Cohen's κ": round(m.cohens_kappa, 4),
                        }
                        for m in report.per_code
                    ]
                    st.dataframe(pd.DataFrame(rows), hide_index=True)
                except Exception as exc:
                    st.error(f"匯入或計算失敗：{exc}")

    # ── 3. 匯出編碼簿（含 REFI-QDA .qdc）與決策紀錄 ─────────────────────────
    with tab_export:
        render_export_tab_fn(paths, codebook, selected_docs, segments_by_id, evaluations, logger)


def render_stage_3_guided(
    *,
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    selection: Stage2Selection,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
    persist_codebook_fn: Callable[[ProjectPaths, Codebook, dict[str, Segment] | None], None],
    persist_annotations_fn: Callable[[ProjectPaths, ManualAnnotationStore], None],
    replace_code_fn: Callable[[Codebook, Code], Codebook],
    render_rule_editor_fn: Callable[..., None],
    render_hits_tab_fn: Callable[..., None],
    render_export_tab_fn: Callable[..., None],
) -> None:
    """渲染 ③ 引導模式 6 步驟精靈。"""
    gs_path = guided_state_file_path(paths, codebook.project_name)
    gs_stat = gs_path.stat() if gs_path.exists() else None
    state_cache_key = (
        f"{paths.base_dir}:{codebook.project_name}:"
        f"{gs_stat.st_mtime_ns if gs_stat else 0}:{gs_stat.st_size if gs_stat else 0}"
    )
    if (
        st.session_state.get("s3_guided_state_key") != state_cache_key
        or "s3_guided_state" not in st.session_state
    ):
        st.session_state["s3_guided_state"] = load_guided_state(paths, codebook.project_name)
        st.session_state["s3_guided_state_key"] = state_cache_key

    gstate: GuidedWorkflowState = st.session_state["s3_guided_state"]
    method_card, framework_cards = _load_cards(paths, selection)

    gstate = _render_stepper_header(paths, gstate)
    st.divider()

    step = gstate.current_step
    if step == 1:
        _render_step_1_origin(
            paths=paths,
            codebook=codebook,
            selection=selection,
            method_card=method_card,
            framework_cards=framework_cards,
            segments_by_id=segments_by_id,
            logger=logger,
            persist_codebook_fn=persist_codebook_fn,
        )
    elif step == 2:
        gstate = _render_step_2_pilot_coding(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            gstate=gstate,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            method_card=method_card,
            framework_cards=framework_cards,
            logger=logger,
            persist_codebook_fn=persist_codebook_fn,
            persist_annotations_fn=persist_annotations_fn,
        )
    elif step == 3:
        _render_step_3_code_cards(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            gstate=gstate,
            segments_by_id=segments_by_id,
            logger=logger,
            persist_codebook_fn=persist_codebook_fn,
            replace_code_fn=replace_code_fn,
        )
    elif step == 4:
        _render_step_4_rules(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            evaluations=evaluations,
            logger=logger,
            persist_codebook_fn=persist_codebook_fn,
            replace_code_fn=replace_code_fn,
            render_rule_editor_fn=render_rule_editor_fn,
            render_hits_tab_fn=render_hits_tab_fn,
        )
    elif step == 5:
        gstate = _render_step_5_decision_points(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            gstate=gstate,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            evaluations=evaluations,
            logger=logger,
            persist_codebook_fn=persist_codebook_fn,
            persist_annotations_fn=persist_annotations_fn,
            replace_code_fn=replace_code_fn,
        )
    else:
        _render_step_6_agreement_and_export(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            evaluations=evaluations,
            logger=logger,
            render_export_tab_fn=render_export_tab_fn,
        )

    st.divider()
    foot_l, _, foot_r = st.columns([1.2, 3.6, 1.2])
    if foot_l.button("← 上一步", disabled=(step <= 1), key="s3g_footer_prev_btn"):
        _save_gstate(paths, gstate.model_copy(update={"current_step": step - 1}))
        st.rerun()
    if foot_r.button("下一步 →", type="primary", disabled=(step >= 6), key="s3g_footer_next_btn"):
        _save_gstate(paths, gstate.model_copy(update={"current_step": step + 1}))
        st.rerun()
