"""④ 語意擴增（M5）Streamlit 頁面模組。

核心設計原則：
- 主導權在人：AI 只提出候選段落，每一筆都需使用者明確「接受／拒絕」才會進入最終編碼。
- AI 不新增代碼、不改定義、不自動修改規則；僅以使用者編碼簿中的定義、納入／排除條件與例子作為依據。
- Claude 5.5 系列不支援調整 temperature，於「進階設定」改以思考深度（effort：low / medium / high）控制。
- 提供費用估算（免費 count_tokens）、試跑 5 段、引文程式驗證、結果持久化、回寫規則建議、比較報告與除錯重播模式。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from qualcoder.codebook import (
    Codebook,
    ManualAnnotationStore,
    annotations_file_path,
    build_segments_index,
    codebook_file_path,
    evaluate_codebook_on_documents,
    list_codebook_projects,
    list_deidentified_documents,
    load_codebook,
    load_manual_annotations,
    safe_project_slug,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.llm import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_EFFORT,
    DEFAULT_PILOT_SEGMENTS,
    EFFORT_HELP_NOTE,
    EFFORT_LEVELS,
    HAIKU,
    PRIVACY_CONSENT_STATEMENT,
    SEMANTIC_MAX_TOKENS,
    SEMANTIC_PROMPT_VERSION,
    BudgetExceededError,
    LLMClient,
    LLMError,
    SemanticCostEstimate,
    SemanticJudgment,
    SemanticRunRecord,
    adopt_semantic_rule_suggestion,
    apply_semantic_review_decision,
    collect_existing_judged_pairs,
    compute_semantic_comparison,
    eligible_codes_for_semantic,
    estimate_semantic_expansion_cost,
    export_semantic_comparison_excel,
    get_api_key,
    has_privacy_consent,
    highlight_quote_html,
    list_debug_call_records,
    list_semantic_runs,
    record_privacy_consent,
    replay_debug_call,
    run_semantic_expansion,
    suggest_rules_from_accepted_candidates,
)
from qualcoder.models import Document, Segment

CONFIDENCE_LABELS_ZH: dict[str, str] = {
    "high": "高（high）",
    "medium": "中（medium）",
    "low": "低（low）",
}

REVIEW_STATUS_LABELS_ZH: dict[str, str] = {
    "pending": "待審閱",
    "accepted": "已接受",
    "rejected": "已拒絕",
    "later": "稍後再看",
}

EFFORT_LABELS_ZH: dict[str, str] = {
    "low": "低（low，預設・快速省費）",
    "medium": "中（medium・較仔細）",
    "high": "高（high・最仔細、費用較高）",
}


def _render_no_api_key_page() -> None:
    st.warning("尚未設定 Claude API 金鑰，因此暫時無法執行「④ 語意擴增」。")
    st.markdown(
        """
**為什麼需要 API 金鑰？**
- ④ 語意擴增會透過您自己的 Anthropic 帳戶呼叫 **Claude Haiku 5.5**，幫您檢查規則漏掉、但語意上可能符合代碼定義的段落。
- 沒有金鑰時，**① 匯入與去識別化**、**② 選定方法與理論**、**③ 建立編碼表**（規則積木、人工標記、決策點、一致性與所有匯出格式）仍可完全離線使用。
- 系統只會送出您在 ① 確認過的去識別化段落，且 AI 只提出候選，每一筆都需要您親自確認接受或拒絕。
"""
    )
    if st.button("前往「⚙ AI 設定（Claude API）」設定金鑰", type="primary", key="s4_goto_ai_settings_btn"):
        st.session_state["_nav_target_page"] = "⚙ AI 設定（Claude API）"
        st.rerun()


def _render_warnings_banner(run: SemanticRunRecord) -> None:
    """不論是否開啟除錯模式，皆明確顯示解析失敗、缺漏 segment_id、未知 ID 與引文失敗率過高警告。"""
    has_issues = (
        bool(run.warnings)
        or run.parse_error_count > 0
        or bool(run.missing_segment_ids)
        or bool(run.dropped_unknown_segment_ids)
    )
    if not has_issues:
        return

    summary_parts: list[str] = []
    if run.parse_error_count > 0:
        summary_parts.append(f"JSON／呼叫異常：{run.parse_error_count} 批")
    if run.missing_segment_ids:
        summary_parts.append(f"缺漏段落：{len(run.missing_segment_ids)} 段")
    if run.dropped_unknown_segment_ids:
        summary_parts.append(f"丟棄非本批 segment_id：{len(run.dropped_unknown_segment_ids)} 筆")
    if run.quote_checked_count > 0:
        fail_rate = run.quote_failed_count / run.quote_checked_count
        if fail_rate > 0.30:
            summary_parts.append(
                f"引文驗證失敗率過高：{run.quote_failed_count}/{run.quote_checked_count}（{fail_rate * 100:.1f}%）"
            )

    if summary_parts:
        st.warning("本次語意擴增偵測到以下異常（未默默略過）：" + "；".join(summary_parts))

    for warn in run.warnings:
        if warn.warning_type in ("json_parse_error", "api_error", "high_quote_failure_rate"):
            st.error(warn.message)
        else:
            st.warning(warn.message)


def _render_candidate_card(
    *,
    judgment: SemanticJudgment,
    segment: Segment | None,
    run: SemanticRunRecord,
    annotations: ManualAnnotationStore,
    paths: ProjectPaths,
    logger: DecisionLogger,
    key_prefix: str,
    is_non_match_spotcheck: bool = False,
) -> tuple[SemanticRunRecord, ManualAnnotationStore, bool]:
    """渲染單筆候選段落審閱卡片，回傳 (updated_run, updated_ann, changed)。"""
    changed = False
    seg_text = segment.text if segment is not None else "（找不到對應去識別化段落原文）"
    status_label = REVIEW_STATUS_LABELS_ZH.get(judgment.review_status, judgment.review_status)
    conf_label = CONFIDENCE_LABELS_ZH.get(judgment.confidence, judgment.confidence)
    verify_badge = (
        "✅ 引文已於原文逐字驗證"
        if judgment.quote_verified
        else "⚠ 引文無法在原文找到"
    )

    with st.container(border=True):
        top_c1, top_c2, top_c3, top_c4 = st.columns([2.2, 1.2, 1.8, 1.0])
        speaker_str = f"｜說話者：{judgment.speaker}" if judgment.speaker else ""
        top_c1.markdown(f"**段落 `{judgment.segment_id}`**{speaker_str}")
        top_c2.markdown(f"信心度：**{conf_label}**")
        if judgment.quote_verified:
            top_c3.success(verify_badge)
        else:
            top_c3.warning(verify_badge)
        top_c4.markdown(f"狀態：**{status_label}**")

        # 原文（已驗證引文以螢光標示）
        if judgment.quote_verified and segment is not None:
            highlighted = highlight_quote_html(
                seg_text,
                judgment.quote_match_start,
                judgment.quote_match_end,
            )
            st.markdown(
                f"<div style='padding:8px 10px;background:#fafafa;border-radius:6px;line-height:1.7;'>{highlighted}</div>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                f"<div style='padding:8px 10px;background:#fafafa;border-radius:6px;line-height:1.7;'>{highlight_quote_html(seg_text, None, None)}</div>",
                unsafe_allow_html=True,
            )

        if judgment.quote:
            st.caption(f"AI 擷取引文：「{judgment.quote}」")
        st.markdown(f"**AI 判斷理由**：{judgment.reason or '（未提供理由）'}")

        # 引文未驗證（或非符合清單抽查）時的核對守門
        override_checked = False
        if not judgment.quote_verified:
            with st.expander("展開核對原文（引文未通過自動驗證，核對後才可接受）", expanded=False):
                st.text_area(
                    "去識別化段落全文",
                    value=seg_text,
                    height=110,
                    disabled=True,
                    key=f"{key_prefix}_raw_text",
                )
                override_checked = st.checkbox(
                    "我已核對原文，確認此段落符合代碼定義",
                    value=judgment.override_unverified,
                    key=f"{key_prefix}_override_chk",
                )

        reason_val = st.text_input(
            "研究者審閱備註／理由（選填，寫入決策紀錄，不含原文）",
            value=judgment.review_reason,
            placeholder="例：隱含未曾質疑的家庭期待，符合納入條件。",
            key=f"{key_prefix}_reason",
        )

        accept_disabled = (not judgment.quote_verified) and (not override_checked)
        if is_non_match_spotcheck:
            b1, b2 = st.columns([1.4, 3.6])
            if b1.button(
                "手動改成接受",
                type="primary",
                disabled=accept_disabled,
                key=f"{key_prefix}_manual_accept_btn",
            ):
                run, annotations = apply_semantic_review_decision(
                    run=run,
                    annotations=annotations,
                    paths=paths,
                    logger=logger,
                    code_id=judgment.code_id,
                    segment_id=judgment.segment_id,
                    decision="accepted",
                    reason=reason_val or "抽查 AI 判為不符合段落後手動改成接受",
                    override_unverified=override_checked,
                )
                changed = True
            if accept_disabled:
                b2.caption("請先展開上方原文並勾選「我已核對」，再點擊手動改成接受。")
        else:
            b1, b2, b3, b4 = st.columns([1, 1, 1, 2.5])
            if b1.button(
                "接受",
                type="primary",
                disabled=accept_disabled,
                key=f"{key_prefix}_accept_btn",
            ):
                run, annotations = apply_semantic_review_decision(
                    run=run,
                    annotations=annotations,
                    paths=paths,
                    logger=logger,
                    code_id=judgment.code_id,
                    segment_id=judgment.segment_id,
                    decision="accepted",
                    reason=reason_val,
                    override_unverified=override_checked,
                )
                changed = True
            if b2.button("拒絕", key=f"{key_prefix}_reject_btn"):
                run, annotations = apply_semantic_review_decision(
                    run=run,
                    annotations=annotations,
                    paths=paths,
                    logger=logger,
                    code_id=judgment.code_id,
                    segment_id=judgment.segment_id,
                    decision="rejected",
                    reason=reason_val,
                )
                changed = True
            if b3.button("稍後", key=f"{key_prefix}_later_btn"):
                run, annotations = apply_semantic_review_decision(
                    run=run,
                    annotations=annotations,
                    paths=paths,
                    logger=logger,
                    code_id=judgment.code_id,
                    segment_id=judgment.segment_id,
                    decision="later",
                    reason=reason_val,
                )
                changed = True
            if accept_disabled:
                b4.caption("⚠ 引文未驗證：請展開核對原文並勾選「我已核對」才能接受。")

    return run, annotations, changed


def _render_debug_tab(
    *,
    paths: ProjectPaths,
    active_run: SemanticRunRecord | None,
    llm_client: LLMClient,
    documents: list[Document],
    debug_mode_enabled: bool,
) -> None:
    st.subheader("除錯紀錄檢視與重播")
    st.caption(
        "只在「進階設定」開啟除錯模式時，系統才會將每次 API 呼叫的請求與原始回應寫入 "
        "`data/logs/llm_debug/<run_id>/<call_idx>.json`（含去識別化文本，絕不含 API 金鑰，請勿外流）。"
    )

    if active_run is None:
        st.info("目前尚未選擇任何語意擴增執行紀錄。")
        return

    debug_records = list_debug_call_records(paths, active_run.run_id)
    if not debug_records:
        if not debug_mode_enabled:
            st.info(
                f"執行紀錄 `{active_run.run_id}` 沒有除錯檔（執行時未開啟除錯模式）。"
                "如需檢視每次 API 的完整 prompt 與原始回應，請至「執行語意擴增」分頁的「進階設定」開啟除錯模式。"
            )
        else:
            st.info(f"執行紀錄 `{active_run.run_id}` 尚未產生除錯檔。")
        return

    st.warning("機密提醒：以下除錯紀錄包含去識別化研究文本，僅供本機除錯，請勿外流。")
    for idx, (dbg_path, rec) in enumerate(debug_records):
        replay_tag = f"［重播自 {rec.replayed_from}］" if rec.is_replay else ""
        title = (
            f"Call #{rec.call_idx}{replay_tag}｜代碼：{rec.code_name}（{rec.code_id}）｜"
            f"stop_reason={rec.stop_reason or '—'}｜費用=${rec.estimated_cost_usd:.6f}｜"
            f"檔案：{dbg_path.name}"
        )
        with st.expander(title, expanded=(idx == 0)):
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("輸入 Tokens", rec.input_tokens)
            m2.metric("Cache 寫入 / 讀取", f"{rec.cache_creation_input_tokens} / {rec.cache_read_input_tokens}")
            m3.metric("輸出 Tokens", rec.output_tokens)
            m4.metric("耗時 (秒)", f"{rec.elapsed_seconds:.2f}")
            m5.metric("估算費用 (USD)", f"${rec.estimated_cost_usd:.6f}")

            if rec.api_error:
                st.error(f"API 錯誤：{rec.api_error}")
            if rec.parse_error:
                st.error(f"JSON 解析錯誤：{rec.parse_error}")

            st.markdown("**送出參數（model / max_tokens / output_config）**")
            req_meta = {
                "model": rec.request.get("model"),
                "max_tokens": rec.request.get("max_tokens"),
                "output_config": rec.request.get("output_config"),
            }
            st.json(req_meta)

            with st.expander("實際送出的 system prompt（含 prompt caching 標記）", expanded=False):
                st.json(rec.request.get("system"))

            with st.expander("實際送出的 user message（去識別化段落）", expanded=False):
                st.json(rec.request.get("messages"))

            st.markdown("**原始回應內容**")
            if rec.response_text:
                if rec.parse_error:
                    st.code(rec.response_text, language="text")
                else:
                    try:
                        st.json(json.loads(rec.response_text))
                    except Exception:
                        st.code(rec.response_text, language="text")
            elif rec.raw_content_blocks:
                st.json(rec.raw_content_blocks)
            else:
                st.caption("（無回應文字）")

            if st.button(
                "重播此請求（會再次呼叫 API 並計費）",
                key=f"s4_replay_btn_{active_run.run_id}_{dbg_path.stem}",
            ):
                try:
                    new_rec, _parsed, saved_path = replay_debug_call(
                        debug_file_path=dbg_path,
                        llm_client=llm_client,
                        paths=paths,
                        documents=documents,
                    )
                    st.success(
                        f"重播完成！已存檔至 `{saved_path.name}`（stop_reason={new_rec.stop_reason}，"
                        f"估算費用=${new_rec.estimated_cost_usd:.6f}）。"
                    )
                    st.rerun()
                except (BudgetExceededError, LLMError, ValueError) as exc:
                    st.error(f"重播失敗：{exc}")


def render_stage_4(paths: ProjectPaths) -> None:
    """渲染「④ 語意擴增」完整頁面。"""
    st.title("④ 語意擴增")
    st.caption(
        "由 Claude Haiku 5.5 依您撰寫的代碼定義尋找 regex 可能漏掉的候選段落；"
        "AI 只提出建議、附逐字引文驗證，每一筆都由您親自接受或拒絕。"
    )

    # ── 1. API 金鑰前置檢查 ───────────────────────────────────────────────
    api_key = get_api_key(base_dir=paths.base_dir)
    if not api_key:
        _render_no_api_key_page()
        return

    # ── 2. 去識別化文件與編碼簿前置檢查 ────────────────────────────────────
    deid_docs_pairs = list_deidentified_documents(paths.processed_dir)
    if not deid_docs_pairs:
        st.warning("目前找不到已確認的去識別化文件（`data/processed/*.deidentified.json`）。")
        st.info("請先前往「① 匯入與去識別化」完成文本去識別化確認，再回到本頁進行語意擴增。")
        return

    all_docs: list[Document] = [doc for _path, doc in deid_docs_pairs]
    docs_by_id = {d.document_id: d for d in all_docs}

    projects = list_codebook_projects(paths)
    if not projects:
        st.warning("尚未在 ③ 建立編碼簿，無法進行語意擴增。")
        st.info("請先前往「③ 建立編碼表」建立代碼並填寫至少一個代碼的「定義」。")
        return

    default_proj_idx = projects.index("default") if "default" in projects else 0
    project_name = st.selectbox(
        "選擇編碼簿專案",
        options=projects,
        index=default_proj_idx,
        key="s4_project_select",
    )

    cb_path = codebook_file_path(paths, project_name)
    ann_path = annotations_file_path(paths, project_name)
    try:
        codebook: Codebook = load_codebook(cb_path)
    except Exception as exc:
        st.error(f"讀取編碼簿失敗：{exc}")
        return
    annotations: ManualAnnotationStore = load_manual_annotations(ann_path, project_name=project_name)
    logger = DecisionLogger(paths.decision_log_path)
    proj_slug = safe_project_slug(project_name)

    defined_codes = eligible_codes_for_semantic(codebook)
    if not defined_codes:
        st.warning("目前編碼簿中還沒有任何代碼填寫「定義」。")
        st.info(
            "為確保 AI 嚴格依研究者的操作定義判斷，請先前往「③ 建立編碼表」為至少一個代碼填寫「定義」（建議同時補上納入／排除條件與例子）。"
        )
        return

    undefined_count = len(codebook.codes) - len(defined_codes)
    if undefined_count > 0:
        st.caption(
            f"目前有 {len(defined_codes)} 個代碼已填寫定義可供語意擴增；另有 {undefined_count} 個代碼尚未填寫定義（已自動略過）。"
        )

    # ── 3. 首次隱私同意確認（沿用既有機制） ───────────────────────────────
    consent_ok = has_privacy_consent(paths.decision_log_path)
    if not consent_ok:
        with st.container(border=True):
            st.warning("首次使用 AI 語意擴增前，請先完成一次性的去識別化與研究倫理確認。")
            chk = st.checkbox(
                PRIVACY_CONSENT_STATEMENT,
                value=False,
                key="s4_inline_privacy_chk",
            )
            if st.button(
                "確認送出規範並寫入決策紀錄",
                type="primary",
                disabled=not chk,
                key="s4_inline_privacy_confirm_btn",
            ):
                record_privacy_consent(paths.decision_log_path)
                st.success("已記錄您的研究倫理與去識別化確認！")
                st.rerun()

    llm_client = LLMClient(paths=paths)
    existing_runs = list_semantic_runs(paths, project_name)

    # 取得目前檢視中的 run
    active_run_id = st.session_state.get("s4_active_run_id")
    if existing_runs and (not active_run_id or all(r.run_id != active_run_id for r in existing_runs)):
        active_run_id = existing_runs[0].run_id
        st.session_state["s4_active_run_id"] = active_run_id
    active_run: SemanticRunRecord | None = next(
        (r for r in existing_runs if r.run_id == active_run_id),
        None,
    )

    tab_run, tab_review, tab_report, tab_debug = st.tabs(
        [
            "1. 設定、估費與執行",
            f"2. 審閱候選段落（{len(existing_runs)} 筆紀錄）",
            "3. 回寫規則與比較報告",
            "4. 除錯檢視與重播",
        ]
    )

    # ── Tab 1：設定、估費與執行 ───────────────────────────────────────────
    debug_mode = bool(st.session_state.get("s4_debug_mode", False))
    with tab_run:
        st.subheader("選擇擴增範圍")
        code_options = [c.id for c in defined_codes]
        code_label_map = {c.id: f"{c.name}（{c.id}）" for c in defined_codes}
        codes_key = f"s4_selected_codes_{proj_slug}"
        if codes_key not in st.session_state:
            st.session_state[codes_key] = code_options[:1]
        else:
            st.session_state[codes_key] = [
                cid for cid in st.session_state[codes_key] if cid in code_options
            ]
        selected_code_ids = st.multiselect(
            "要進行語意擴增的代碼（可多選，僅列出已填寫定義的代碼）",
            options=code_options,
            format_func=lambda cid: code_label_map.get(cid, cid),
            key=codes_key,
        )

        doc_options = [d.document_id for d in all_docs]
        doc_label_map = {
            d.document_id: f"{d.title}（{d.document_id}，共 {len(d.segments)} 段）" for d in all_docs
        }
        default_doc_ids = [
            did for did in codebook.selected_document_ids if did in docs_by_id
        ] or doc_options
        docs_key = f"s4_selected_docs_{proj_slug}"
        if docs_key not in st.session_state:
            st.session_state[docs_key] = default_doc_ids
        else:
            st.session_state[docs_key] = [
                did for did in st.session_state[docs_key] if did in doc_options
            ]
        selected_doc_ids = st.multiselect(
            "要檢查的已去識別化文件（僅來自 data/processed/）",
            options=doc_options,
            format_func=lambda did: doc_label_map.get(did, did),
            key=docs_key,
        )

        sc1, sc2 = st.columns(2)
        scope_label = sc1.radio(
            "檢查段落範圍",
            options=["規則沒抓到的段落（建議，找漏抓）", "全部段落"],
            index=0,
            key="s4_scope_radio",
        )
        scope = "unmatched_by_rule" if scope_label.startswith("規則沒抓到") else "all"

        run_mode_label = sc2.radio(
            "執行規模（建議先試跑確認品質再全跑）",
            options=[
                f"試跑 {DEFAULT_PILOT_SEGMENTS} 段（每代碼前 {DEFAULT_PILOT_SEGMENTS} 段）",
                "全部符合範圍的段落",
            ],
            index=0,
            key="s4_run_mode_radio",
        )
        pilot_limit: int | None = (
            DEFAULT_PILOT_SEGMENTS if run_mode_label.startswith("試跑") else None
        )

        force_rerun = st.checkbox(
            "強制重跑已判斷過的（代碼 × 段落）組合（預設會自動跳過先前已跑過的段落）",
            value=False,
            key="s4_force_rerun_chk",
        )

        # 進階設定（含 effort 與除錯模式）
        with st.expander("進階設定（思考深度、批次大小與除錯模式）", expanded=False):
            effort = st.selectbox(
                "思考深度（effort）",
                options=list(EFFORT_LEVELS),
                index=list(EFFORT_LEVELS).index(DEFAULT_EFFORT),
                format_func=lambda e: EFFORT_LABELS_ZH.get(e, e),
                key="s4_effort_select",
            )
            st.caption(EFFORT_HELP_NOTE)

            adv1, adv2 = st.columns(2)
            batch_size = int(
                adv1.number_input(
                    "每批段落數（BATCH_SIZE）",
                    min_value=1,
                    max_value=30,
                    value=DEFAULT_BATCH_SIZE,
                    step=1,
                    key="s4_batch_size_input",
                )
            )
            max_tokens = int(
                adv2.number_input(
                    "每批輸出上限（max_tokens，含內部思考）",
                    min_value=1000,
                    max_value=12000,
                    value=SEMANTIC_MAX_TOKENS,
                    step=500,
                    key="s4_max_tokens_input",
                )
            )

            debug_mode = st.checkbox(
                "開啟除錯模式（呼叫前可檢視實際送出內容；呼叫後寫入 data/logs/llm_debug/ 並支援重播）",
                value=False,
                key="s4_debug_mode",
            )
            if debug_mode:
                st.warning(
                    "除錯模式已開啟：呼叫時會把去識別化後的請求與原始回應寫入本機 "
                    "`data/logs/llm_debug/<run_id>/<call_idx>.json`（絕不含 API 金鑰），請勿外流。"
                )

        # 執行前免費估費（count_tokens）
        st.divider()
        st.subheader("執行前費用估算與預算確認")
        selected_docs = [docs_by_id[did] for did in selected_doc_ids if did in docs_by_id]
        selected_codes = [c for c in defined_codes if c.id in set(selected_code_ids)]

        estimate: SemanticCostEstimate | None = None
        if selected_codes and selected_docs:
            evals = evaluate_codebook_on_documents(codebook, selected_docs, annotations)
            existing_judged = (
                set() if force_rerun else collect_existing_judged_pairs(paths, project_name)
            )
            est_sig = (
                project_name,
                tuple(c.id for c in selected_codes),
                tuple(d.document_id for d in selected_docs),
                scope,
                pilot_limit,
                force_rerun,
                batch_size,
                effort,
                max_tokens,
                len(existing_judged),
            )
            cached_sig = st.session_state.get("s4_last_est_sig")
            cached_est = st.session_state.get("s4_last_est")
            if cached_sig == est_sig and isinstance(cached_est, SemanticCostEstimate):
                estimate = cached_est
            else:
                estimate = estimate_semantic_expansion_cost(
                    llm_client=llm_client,
                    codes=selected_codes,
                    documents=selected_docs,
                    evaluations=evals,
                    scope=scope,
                    existing_judged_pairs=existing_judged,
                    force_rerun=force_rerun,
                    pilot_limit=pilot_limit,
                    batch_size=batch_size,
                    model=HAIKU,
                    effort=effort,
                    max_tokens=max_tokens,
                )
                st.session_state["s4_last_est_sig"] = est_sig
                st.session_state["s4_last_est"] = estimate

            em1, em2, em3, em4 = st.columns(4)
            em1.metric("預計 API 呼叫次數", f"{estimate.total_calls} 次")
            em2.metric("預計判斷（代碼×段落）", f"{estimate.total_pairs} 筆")
            em3.metric(
                "預估總費用範圍 (USD)",
                f"約 US$ {estimate.estimated_cost_low_usd:.4f} ～ {estimate.estimated_cost_high_usd:.4f}",
            )
            em4.metric(
                "本週期剩餘預算 (USD)",
                f"US$ {estimate.budget_remaining_usd:.4f} / {estimate.budget_limit_usd:.2f}",
            )

            st.caption(
                f"預計呼叫 {estimate.total_calls} 次、約 US$ {estimate.estimated_cost_low_usd:.4f}"
                f"（上限約 US$ {estimate.estimated_cost_high_usd:.4f}；"
                f"輸入約 {estimate.estimated_input_tokens:,} tokens、"
                f"輸出估計 {estimate.estimated_output_tokens_low:,}～{estimate.estimated_output_tokens_high:,} tokens；"
                f"模型 `{HAIKU}`，prompt 版本 `{SEMANTIC_PROMPT_VERSION}`）。"
            )
            if estimate.skipped_already_judged_count > 0:
                st.info(
                    f"已自動跳過 {estimate.skipped_already_judged_count} 筆過去已判斷過的（代碼 × 段落）組合；"
                    "若需重跑請勾選上方「強制重跑」。"
                )
            if not estimate.within_budget:
                st.error(
                    f"預估費用超出本週期剩餘預算（剩餘 US$ {estimate.budget_remaining_usd:.4f}），"
                    "已鎖定送出按鈕；請至「⚙ AI 設定」調整預算或縮減範圍。"
                )

            # 除錯模式開啟時：呼叫前展開預覽實際送出的 system prompt、user message 與參數
            if debug_mode and estimate.batches:
                with st.expander(
                    f"除錯預覽：展開檢視即將送出的 {len(estimate.batches)} 批請求內容（呼叫前）",
                    expanded=False,
                ):
                    for plan in estimate.batches:
                        st.markdown(
                            f"**Call #{plan.call_idx}｜代碼：{plan.code_name}（{plan.code_id}）｜"
                            f"{len(plan.segment_ids)} 段**"
                        )
                        st.json(
                            {
                                "model": plan.model,
                                "max_tokens": plan.max_tokens,
                                "output_config": plan.output_config,
                            }
                        )
                        st.markdown("`system`（啟用 prompt caching）：")
                        st.json(plan.system)
                        st.markdown("`messages`（去識別化段落）：")
                        st.json(plan.messages)
                        st.divider()
        else:
            st.info("請先選擇至少一個代碼與一份去識別化文件以估算費用。")

        run_btn_label = (
            f"開始試跑（每代碼前 {pilot_limit} 段）" if pilot_limit else "開始全量語意擴增"
        )
        run_disabled = (
            (not consent_ok)
            or (estimate is None)
            or (estimate.total_calls == 0)
            or (not estimate.within_budget)
        )
        if st.button(run_btn_label, type="primary", disabled=run_disabled, key="s4_run_semantic_btn"):
            try:
                new_run = run_semantic_expansion(
                    llm_client=llm_client,
                    paths=paths,
                    project_name=project_name,
                    codebook=codebook,
                    selected_code_ids=selected_code_ids,
                    documents=selected_docs,
                    annotations=annotations,
                    scope=scope,
                    pilot_limit=pilot_limit,
                    batch_size=batch_size,
                    model=HAIKU,
                    effort=effort,
                    max_tokens=max_tokens,
                    force_rerun=force_rerun,
                    debug_mode=debug_mode,
                    check_estimated_budget=True,
                )
                st.session_state["s4_active_run_id"] = new_run.run_id
                st.session_state.pop("s4_last_est_sig", None)
                match_cnt = sum(1 for j in new_run.judgments if j.match)
                st.success(
                    f"語意擴增完成（`{new_run.run_id}`）！共檢查 {len(new_run.judgments)} 筆，"
                    f"AI 提出 {match_cnt} 筆候選段落，估算費用 US$ {new_run.total_estimated_cost_usd:.6f}。"
                    "請切換至「2. 審閱候選段落」逐筆確認。"
                )
                st.rerun()
            except (BudgetExceededError, LLMError, ValueError) as exc:
                st.error(f"執行失敗：{exc}")

    # ── Tab 2：審閱候選段落 ───────────────────────────────────────────────
    with tab_review:
        if not existing_runs:
            st.info("目前尚無語意擴增紀錄。請先在「1. 設定、估費與執行」進行試跑或全量執行。")
        else:
            run_ids = [r.run_id for r in existing_runs]
            run_labels = {
                r.run_id: (
                    f"{r.run_id}｜{r.created_at.strftime('%Y-%m-%d %H:%M')} UTC｜"
                    f"effort={r.config.effort}｜判斷 {len(r.judgments)} 筆｜"
                    f"候選 {sum(1 for j in r.judgments if j.match)} 筆"
                )
                for r in existing_runs
            }
            cur_idx = run_ids.index(active_run.run_id) if active_run and active_run.run_id in run_ids else 0
            run_sel_key = f"s4_review_run_select_{proj_slug}"
            if run_sel_key in st.session_state and st.session_state[run_sel_key] not in run_ids:
                st.session_state[run_sel_key] = run_ids[cur_idx]
            chosen_run_id = st.selectbox(
                "選擇要審閱的執行紀錄（重新整理頁面後進度會自動保留）",
                options=run_ids,
                index=cur_idx,
                format_func=lambda rid: run_labels.get(rid, rid),
                key=run_sel_key,
            )
            st.session_state["s4_active_run_id"] = chosen_run_id
            active_run = next(r for r in existing_runs if r.run_id == chosen_run_id)

            # 顯示執行摘要與明確警告（不論是否除錯模式）
            rm1, rm2, rm3, rm4, rm5 = st.columns(5)
            match_judgments = [j for j in active_run.judgments if j.match]
            override_accepted_cnt = sum(
                1 for j in active_run.judgments if (not j.match) and j.review_status == "accepted"
            )
            rm1.metric("AI 候選數", len(match_judgments))
            rm2.metric("已接受", sum(1 for j in match_judgments if j.review_status == "accepted"))
            rm3.metric("已拒絕", sum(1 for j in match_judgments if j.review_status == "rejected"))
            rm4.metric(
                "引文驗證通過",
                f"{sum(1 for j in match_judgments if j.quote_verified)} / {len(match_judgments)}",
            )
            rm5.metric("本次估算費用", f"${active_run.total_estimated_cost_usd:.5f}")
            if override_accepted_cnt > 0:
                st.caption(
                    f"另有 {override_accepted_cnt} 筆研究者從「不符合」抽查清單手動改判接受（未計入 AI 候選接受率）。"
                )
            st.caption(
                f"設定：模型 `{active_run.config.model}`｜思考深度 `{active_run.config.effort}`｜"
                f"批次大小 {active_run.config.batch_size}｜Prompt 版本 `{active_run.config.prompt_version}`｜"
                f"Cache 寫入/讀取：{active_run.total_cache_creation_input_tokens}/{active_run.total_cache_read_input_tokens} tokens"
            )

            _render_warnings_banner(active_run)

            # 篩選列
            fc1, fc2 = st.columns(2)
            conf_filter = fc1.multiselect(
                "依信心度篩選",
                options=["high", "medium", "low"],
                default=["high", "medium", "low"],
                format_func=lambda c: CONFIDENCE_LABELS_ZH.get(c, c),
                key=f"s4_conf_filter_{active_run.run_id}",
            )
            status_filter = fc2.multiselect(
                "依審閱狀態篩選",
                options=["pending", "later", "accepted", "rejected"],
                default=["pending", "later", "accepted", "rejected"],
                format_func=lambda s: REVIEW_STATUS_LABELS_ZH.get(s, s),
                key=f"s4_status_filter_{active_run.run_id}",
            )

            segments_by_id = build_segments_index(all_docs)
            code_ids_in_run = list(dict.fromkeys(active_run.config.code_ids + [j.code_id for j in active_run.judgments]))

            for cid in code_ids_in_run:
                code_judgments = [j for j in active_run.judgments if j.code_id == cid]
                code_name = (
                    code_judgments[0].code_name
                    if code_judgments
                    else (codebook.get_code(cid).name if any(c.id == cid for c in codebook.codes) else cid)
                )
                matched_list = [
                    j
                    for j in code_judgments
                    if j.match and j.confidence in conf_filter and j.review_status in status_filter
                ]
                non_matched_list = [j for j in code_judgments if not j.match]

                st.divider()
                st.subheader(
                    f"代碼：{code_name}（`{cid}`）— 符合候選 {len(matched_list)} 筆（不符合 {len(non_matched_list)} 筆）"
                )

                if not matched_list:
                    st.caption("目前篩選條件下沒有 AI 判為符合的候選段落。")
                else:
                    for j_idx, judgment in enumerate(matched_list):
                        active_run, annotations, changed = _render_candidate_card(
                            judgment=judgment,
                            segment=segments_by_id.get(judgment.segment_id),
                            run=active_run,
                            annotations=annotations,
                            paths=paths,
                            logger=logger,
                            key_prefix=f"s4_cand_{active_run.run_id}_{cid}_{j_idx}_{judgment.segment_id}",
                            is_non_match_spotcheck=False,
                        )
                        if changed:
                            st.rerun()

                if non_matched_list:
                    with st.expander(
                        f"抽查：AI 判為「不符合」的段落（共 {len(non_matched_list)} 段，可手動改成接受）",
                        expanded=False,
                    ):
                        for nm_idx, nm_j in enumerate(non_matched_list):
                            active_run, annotations, changed = _render_candidate_card(
                                judgment=nm_j,
                                segment=segments_by_id.get(nm_j.segment_id),
                                run=active_run,
                                annotations=annotations,
                                paths=paths,
                                logger=logger,
                                key_prefix=f"s4_nonmatch_{active_run.run_id}_{cid}_{nm_idx}_{nm_j.segment_id}",
                                is_non_match_spotcheck=True,
                            )
                            if changed:
                                st.rerun()

    # ── Tab 3：回寫規則與比較報告 ─────────────────────────────────────────
    with tab_report:
        st.subheader("1. 回寫規則建議（選用・純本機 n-gram，按下採用才修改規則）")
        segments_by_id = build_segments_index(all_docs)

        if active_run is None:
            st.info("完成至少一次語意擴增並接受候選段落後，系統會在此整理常見 2–4 字詞供您決定是否回寫規則。")
        else:
            any_suggestion = False
            for code in defined_codes:
                sugs = suggest_rules_from_accepted_candidates(code, active_run, segments_by_id)
                if not sugs:
                    continue
                any_suggestion = True
                st.markdown(f"**代碼「{code.name}」（`{code.id}`）的常見新詞建議**")
                for s_idx, sug in enumerate(sugs):
                    sc_msg, sc_btn = st.columns([4, 1.3])
                    sc_msg.write(f"- {sug.message}")
                    if sc_btn.button(
                        f"採用「{sug.term}」",
                        key=f"s4_adopt_sug_{active_run.run_id}_{code.id}_{s_idx}_{sug.term}",
                    ):
                        adopt_semantic_rule_suggestion(
                            codebook=codebook,
                            code_id=code.id,
                            suggestion=sug,
                            paths=paths,
                            logger=logger,
                            segments_by_id=segments_by_id,
                        )
                        st.success(f"已將「{sug.term}」加入代碼「{code.name}」的規則，並記入決策紀錄（code_rules_updated）。")
                        st.rerun()
            if not any_suggestion:
                st.caption("目前尚無新的回寫規則建議（需先接受至少 1 筆 AI 候選段落，且出現尚未在規則中的 2–4 字詞）。")

        st.divider()
        st.subheader("2. 語意擴增比較報告（只用 Regex vs 擴增後最終編碼）")
        comparisons, evaluations = compute_semantic_comparison(
            codebook=codebook,
            documents=all_docs,
            annotations=annotations,
            runs=existing_runs,
        )

        if comparisons:
            cmp_rows = [
                {
                    "代碼 ID": c.code_id,
                    "代碼名稱": c.code_name,
                    "只用 regex 命中數": c.regex_hit_count,
                    "AI 候選數": c.ai_candidate_count,
                    "使用者接受數": c.accepted_count,
                    "使用者拒絕數": c.rejected_count,
                    "待審閱數": c.pending_count,
                    "接受率": f"{c.acceptance_rate * 100:.1f}%" if c.acceptance_rate is not None else "—",
                    "擴增後最終數": c.final_count,
                    "來源：rule": c.rule_source_count,
                    "來源：manual": c.manual_source_count,
                    "來源：llm_accepted": c.llm_accepted_source_count,
                }
                for c in comparisons
            ]
            st.dataframe(pd.DataFrame(cmp_rows), hide_index=True, use_container_width=True)
            st.caption("接受率 ＝ 使用者接受數 ÷（使用者接受數 ＋ 使用者拒絕數）。")

            excel_bytes = export_semantic_comparison_excel(
                comparisons=comparisons,
                evaluations=evaluations,
            )
            st.download_button(
                "匯出比較報告與最終編碼 Excel (.xlsx)",
                data=excel_bytes,
                file_name=f"semantic_comparison_{project_name}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="s4_export_comparison_excel_btn",
            )
        else:
            st.info("目前編碼簿尚無代碼可比較。")

    # ── Tab 4：除錯檢視與重播 ─────────────────────────────────────────────
    with tab_debug:
        _render_debug_tab(
            paths=paths,
            active_run=active_run,
            llm_client=llm_client,
            documents=all_docs,
            debug_mode_enabled=debug_mode,
        )
