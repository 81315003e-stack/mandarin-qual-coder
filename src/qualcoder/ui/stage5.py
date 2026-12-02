"""⑤ 分析結果與報告（M6）Streamlit 頁面模組。

涵蓋三大核心模組：
A. 純本機分析結果：頻率（含階層彙總與色盲友善長條圖）、案例 × 代碼矩陣、共現矩陣（段落／文件＋Jaccard）、
   代表性引文與釘選持久化、依 ② 方法論卡顯示專屬檢視（主題分析／質性內容分析／紮根理論）。
B. 分析備忘錄：Sonnet 5.5 起草（嚴格結構化輸出、程式引文驗證、代表性抽樣、除錯與重播）＋研究者手寫、
   逐段編輯刪除、版本歷程、狀態流轉（AI 草稿 → 研究者已修改 → 研究者定稿）、Markdown／docx 匯出。
C. 審計軌跡與專案備份：完整審計報告（含中英文論文 AI 使用聲明草稿，匯出 Markdown／docx／Excel）與
   一鍵專案 zip 備份／還原至新專案。
"""

from __future__ import annotations

import html
import json
from typing import Any, Literal

import pandas as pd
import streamlit as st

from qualcoder.analysis import (
    ALL_CODING_SOURCES,
    METHODOLOGY_VIEW_EXPLANATIONS,
    QUALITATIVE_FREQUENCY_REMINDER,
    SOURCE_LABELS_ZH,
    build_audit_trail_report,
    build_case_code_heatmap,
    build_cooccurrence_heatmap,
    build_frequency_chart,
    build_gt_charmaz_view,
    build_qca_mayring_view,
    build_ta_theme_map,
    build_ta_theme_map_chart,
    collect_representative_quotes,
    compute_case_code_matrix,
    compute_code_frequencies,
    compute_cooccurrence_matrix,
    export_audit_report_docx,
    export_audit_report_excel,
    export_audit_report_markdown,
    export_dataframe_csv,
    export_project_backup_zip,
    export_tables_excel,
    frequency_rows_to_dataframe,
    infer_case_unit_label,
    load_pinned_quotes,
    resolve_methodology_view_kind,
    restore_project_backup_zip,
    toggle_pinned_quote,
)
from qualcoder.cards import CardRepository, MethodCard
from qualcoder.cases import (
    ATTRIBUTE_COMPARISON_DISCLAIMER,
    SMALL_N_WARNING_ZH,
    build_attribute_comparison_heatmap,
    build_case_attributes_by_document,
    compute_attribute_comparison,
    export_attribute_comparison_excel,
    load_case_attributes,
    parse_cutpoints_text,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    ManualAnnotationStore,
    annotations_file_path,
    codebook_file_path,
    evaluate_codebook_on_documents,
    list_codebook_projects,
    list_deidentified_documents,
    load_codebook,
    load_manual_annotations,
    safe_project_slug,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_5_ANALYSIS, DecisionLogger
from qualcoder.llm import (
    DEFAULT_MAX_MEMO_SEGMENTS,
    DEFAULT_MEMO_EFFORT,
    EFFORT_HELP_NOTE,
    EFFORT_LEVELS,
    MEMO_MAX_TOKENS,
    MEMO_PROMPT_VERSION,
    MEMO_STATUS_LABELS_ZH,
    MEMO_TYPE_LABELS_ZH,
    PRIVACY_CONSENT_STATEMENT,
    SONNET,
    BudgetExceededError,
    LLMClient,
    LLMError,
    MemoParagraph,
    MemoRecord,
    MemoType,
    build_memo_request_plan,
    create_manual_memo,
    export_memo_docx,
    export_memo_markdown,
    finalize_memo,
    format_citation_bracket,
    generate_ai_memo_draft,
    get_api_key,
    has_privacy_consent,
    list_debug_call_records,
    list_memos,
    record_privacy_consent,
    replay_memo_debug_call,
    update_memo_draft,
)
from qualcoder.models import Document
from qualcoder.project_state import load_project_state
from qualcoder.ui.privacy_ui import (
    render_private_note_controls,
    render_quick_journal_popover,
)

MEMO_EFFORT_LABELS_ZH: dict[str, str] = {
    "low": "低（low・快速省費）",
    "medium": "中（medium・預設・均衡深入）",
    "high": "高（high・最深入、費用較高）",
}


def _load_selected_method_card(
    paths: ProjectPaths,
    method_card_id: str | None,
) -> MethodCard | None:
    if not method_card_id:
        return None
    repo = CardRepository(custom_cards_dir=paths.cards_dir)
    try:
        return repo.get_method_card(method_card_id)
    except KeyError:
        return None


def _render_frequency_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    annotations: ManualAnnotationStore,
    evaluations: dict[str, Any],
    doc_ids: list[str],
    code_ids: list[str],
    sources: list[Literal["rule", "manual", "llm_accepted"]],
) -> None:
    st.subheader("1. 代碼出現頻率與覆蓋範圍")
    st.caption(
        "整理每個代碼在篩選後的已編碼段落數、涵蓋的文件（受訪者／來源）數，以及佔總段落數的比例。"
    )

    rollup = st.checkbox(
        "依代碼階層向上彙總至上層代碼（計算上層代碼時一併納入其所有子代碼的不重複段落）",
        value=False,
        key="s5_freq_rollup_chk",
    )

    filtered_docs = [d for d in documents if d.document_id in set(doc_ids)]
    doc_unit_label = infer_case_unit_label(filtered_docs)

    rows = compute_code_frequencies(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=doc_ids,
        code_ids=code_ids,
        sources=sources,
        rollup_hierarchy=rollup,
    )
    if not rows:
        st.info("目前篩選條件下沒有可統計的代碼。")
        return

    chart = build_frequency_chart(
        rows,
        doc_unit_label=doc_unit_label,
        rollup_hierarchy=rollup,
    )
    st.altair_chart(chart, width="stretch")

    df = frequency_rows_to_dataframe(rows, doc_unit_label=doc_unit_label)
    st.dataframe(df, hide_index=True, width="stretch")

    c1, c2 = st.columns(2)
    c1.download_button(
        "下載頻率統計表 (CSV)",
        data=export_dataframe_csv(df),
        file_name=f"{codebook.project_name}_code_frequencies.csv",
        mime="text/csv; charset=utf-8",
        key="s5_dl_freq_csv",
    )
    c2.download_button(
        "下載頻率統計表 (Excel)",
        data=export_tables_excel([("代碼頻率統計", df)]),
        file_name=f"{codebook.project_name}_code_frequencies.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="s5_dl_freq_xlsx",
    )


def _render_matrices_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    annotations: ManualAnnotationStore,
    evaluations: dict[str, Any],
    doc_ids: list[str],
    code_ids: list[str],
    sources: list[Literal["rule", "manual", "llm_accepted"]],
) -> None:
    # ── 2. 案例 × 代碼矩陣 ─────────────────────────────────────────────────
    st.subheader("2. 案例 × 代碼矩陣（Case-by-Code）")
    st.caption(
        "每一列是一份文件（受訪者或社群來源），每一欄是一個代碼。可用來快速看出哪些概念普遍出現、哪些只出現在特定個案。"
    )

    binary_mode = st.radio(
        "數值顯示方式",
        options=["段落次數", "有／無出現"],
        horizontal=True,
        key="s5_case_code_mode",
    )
    is_binary = binary_mode == "有／無出現"

    matrix = compute_case_code_matrix(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=doc_ids,
        code_ids=code_ids,
        sources=sources,
    )
    if not matrix.document_ids or not matrix.code_ids:
        st.info("至少需要 1 份文件與 1 個代碼才能建立案例 × 代碼矩陣。")
    else:
        st.altair_chart(build_case_code_heatmap(matrix, binary=is_binary), width="stretch")
        case_df = matrix.to_dataframe(binary=is_binary)
        st.dataframe(case_df, hide_index=True, width="stretch")

        c1, c2 = st.columns(2)
        c1.download_button(
            "下載案例 × 代碼矩陣 (CSV)",
            data=export_dataframe_csv(case_df),
            file_name=f"{codebook.project_name}_case_by_code.csv",
            mime="text/csv; charset=utf-8",
            key="s5_dl_case_csv",
        )
        c2.download_button(
            "下載案例 × 代碼矩陣 (Excel，含次數與有無兩頁)",
            data=export_tables_excel(
                [
                    ("案例x代碼(段落數)", matrix.to_dataframe(binary=False)),
                    ("案例x代碼(有無)", matrix.to_dataframe(binary=True)),
                ]
            ),
            file_name=f"{codebook.project_name}_case_by_code.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="s5_dl_case_xlsx",
        )

    st.divider()

    # ── 3. 共現矩陣 ────────────────────────────────────────────────────────
    st.subheader("3. 代碼共現矩陣（Co-occurrence & Jaccard）")
    st.caption(
        "檢視哪兩個代碼經常一起出現。Jaccard 指標（0～1）代表兩代碼重疊程度，越接近 1 代表越常成對出現；"
        "注意：共現只代表一起出現，不等於因果關係。"
    )

    opt_c1, opt_c2 = st.columns(2)
    level_label = opt_c1.radio(
        "共現計算範圍",
        options=["同一段落", "同一文件"],
        horizontal=True,
        key="s5_cooc_level",
    )
    metric_label = opt_c2.radio(
        "熱圖顯示指標",
        options=["共同出現次數", "Jaccard 重疊指標 (0~1)"],
        horizontal=True,
        key="s5_cooc_metric",
    )
    level: Literal["segment", "document"] = "segment" if level_label == "同一段落" else "document"
    metric: Literal["count", "jaccard"] = "count" if metric_label == "共同出現次數" else "jaccard"

    cooc = compute_cooccurrence_matrix(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=doc_ids,
        code_ids=code_ids,
        sources=sources,
        level=level,
    )
    if not cooc.code_ids:
        st.info("請至少篩選 1 個代碼以檢視共現矩陣。")
        return

    st.altair_chart(build_cooccurrence_heatmap(cooc, metric=metric), width="stretch")

    t_cnt, t_jac = st.tabs(["共現次數表", "Jaccard 指標表"])
    count_df = cooc.to_count_dataframe()
    jac_df = cooc.to_jaccard_dataframe()
    with t_cnt:
        st.dataframe(count_df, hide_index=True, width="stretch")
    with t_jac:
        st.dataframe(jac_df, hide_index=True, width="stretch")

    dc1, dc2 = st.columns(2)
    dc1.download_button(
        "下載共現次數表 (CSV)",
        data=export_dataframe_csv(count_df),
        file_name=f"{codebook.project_name}_cooccurrence_{level}.csv",
        mime="text/csv; charset=utf-8",
        key="s5_dl_cooc_csv",
    )
    dc2.download_button(
        "下載共現矩陣 (Excel，含次數與 Jaccard)",
        data=export_tables_excel(
            [
                ("共現次數", count_df),
                ("Jaccard指標", jac_df),
            ]
        ),
        file_name=f"{codebook.project_name}_cooccurrence_{level}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="s5_dl_cooc_xlsx",
    )

    # 點選一格查看共現段落
    st.markdown("#### 檢視指定一格的共現段落原文")
    code_label_map = dict(zip(cooc.code_ids, cooc.code_labels))
    sc1, sc2 = st.columns(2)
    cooc_slug = safe_project_slug(codebook.project_name)
    cooc_a_key = f"s5_cooc_inspect_a_{cooc_slug}"
    cooc_b_key = f"s5_cooc_inspect_b_{cooc_slug}"
    if cooc_a_key in st.session_state and st.session_state[cooc_a_key] not in cooc.code_ids:
        st.session_state[cooc_a_key] = cooc.code_ids[0]
    default_b_idx = 1 if len(cooc.code_ids) > 1 else 0
    if cooc_b_key in st.session_state and st.session_state[cooc_b_key] not in cooc.code_ids:
        st.session_state[cooc_b_key] = cooc.code_ids[default_b_idx]
    sel_a = sc1.selectbox(
        "選擇第一個代碼",
        options=cooc.code_ids,
        format_func=lambda cid: f"{code_label_map.get(cid, cid)} ({cid})",
        key=cooc_a_key,
    )
    sel_b = sc2.selectbox(
        "選擇第二個代碼",
        options=cooc.code_ids,
        index=default_b_idx,
        format_func=lambda cid: f"{code_label_map.get(cid, cid)} ({cid})",
        key=cooc_b_key,
    )
    shared_cnt = cooc.counts.get(sel_a, {}).get(sel_b, 0)
    shared_jac = cooc.jaccard.get(sel_a, {}).get(sel_b, 0.0)
    st.info(
        f"「{code_label_map.get(sel_a, sel_a)}」×「{code_label_map.get(sel_b, sel_b)}」："
        f"於{level_label}層級共現 **{shared_cnt}** 次（Jaccard = **{shared_jac:.3f}**）。"
    )
    seg_items = cooc.get_segments_for_pair(sel_a, sel_b)
    if not seg_items:
        st.caption("這組代碼在目前篩選條件下沒有共同出現的段落。")
    else:
        for item in seg_items:
            speaker_tag = f"｜說話者：{item.speaker}" if item.speaker else ""
            with st.container(border=True):
                st.caption(f"文件：{item.document_title}（`{item.document_id}`）｜段落 `{item.segment_id}`{speaker_tag}")
                st.write(item.text)


def _render_quotes_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    annotations: ManualAnnotationStore,
    evaluations: dict[str, Any],
    paths: ProjectPaths,
    logger: DecisionLogger,
    doc_ids: list[str],
    code_ids: list[str],
    sources: list[Literal["rule", "manual", "llm_accepted"]],
) -> None:
    st.subheader("4. 代表性引文與釘選管理")
    st.caption(
        "各代碼段落依「📌 已釘選 → 代碼卡典型例子 → 人工標記 → AI 候選人工接受 → 規則命中」排序；"
        "釘選後的代表性引文會存於本機 `data/analysis/<專案>/pinned_quotes.json` 並寫入決策紀錄。"
    )

    pinned_store = load_pinned_quotes(paths, codebook.project_name)
    quotes_by_code = collect_representative_quotes(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        pinned_store=pinned_store,
        document_ids=doc_ids,
        code_ids=code_ids,
        sources=sources,
    )

    filtered_codes = [c for c in codebook.codes if c.id in set(code_ids)]
    if not filtered_codes:
        st.info("請至少選擇一個代碼。")
        return

    only_pinned = st.checkbox("只顯示已釘選的代表性引文", value=False, key="s5_quotes_only_pinned")

    export_rows: list[dict[str, Any]] = []
    for code in filtered_codes:
        items = quotes_by_code.get(code.id, [])
        if only_pinned:
            items = [it for it in items if it.is_pinned]
        for it in items:
            export_rows.append(
                {
                    "代碼名稱": it.code_name,
                    "代碼 ID": it.code_id,
                    "是否釘選": "是" if it.is_pinned else "否",
                    "來源優先序": it.source_label_zh,
                    "文件": it.document_title,
                    "段落 ID": it.segment_id,
                    "說話者": it.speaker or "",
                    "引文標示": it.highlight_quote,
                    "段落全文": it.full_text,
                    "備註": it.pinned_note or it.note,
                }
            )

    quote_code_options = [c.id for c in filtered_codes]
    quote_sel_key = f"s5_quote_code_select_{safe_project_slug(codebook.project_name)}"
    if quote_sel_key in st.session_state and st.session_state[quote_sel_key] not in quote_code_options:
        st.session_state[quote_sel_key] = quote_code_options[0]
    selected_code_id = st.selectbox(
        "選擇要檢視引文的代碼",
        options=quote_code_options,
        format_func=lambda cid: f"{codebook.get_code(cid).name}（{len(quotes_by_code.get(cid, []))} 段）",
        key=quote_sel_key,
    )
    target_code = codebook.get_code(selected_code_id)
    code_items = quotes_by_code.get(selected_code_id, [])
    if only_pinned:
        code_items = [it for it in code_items if it.is_pinned]

    if target_code.definition.strip():
        st.caption(f"代碼定義：{target_code.definition.strip()}")

    if not code_items:
        st.info("此代碼在目前篩選條件下尚無可顯示的代表性引文。")
    else:
        for idx, it in enumerate(code_items):
            pin_badge = "📌 已釘選｜" if it.is_pinned else ""
            speaker_tag = f"｜說話者：{it.speaker}" if it.speaker else ""
            with st.container(border=True):
                h1, h2 = st.columns([3.5, 1.5])
                h1.markdown(
                    f"**{pin_badge}{it.source_label_zh}**｜`{it.segment_id}`（{it.document_title}{speaker_tag}）"
                )
                btn_label = "取消釘選" if it.is_pinned else "📌 釘選為代表性引文"
                if h2.button(
                    btn_label,
                    key=f"s5_pin_{target_code.id}_{it.segment_id}_{idx}",
                    type="secondary" if it.is_pinned else "primary",
                ):
                    toggle_pinned_quote(
                        pinned_store,
                        code_id=target_code.id,
                        code_name=target_code.name,
                        segment_id=it.segment_id,
                        document_id=it.document_id,
                        quote=it.highlight_quote or it.full_text[:80],
                        paths=paths,
                        logger=logger,
                    )
                    st.rerun()

                if it.highlight_quote and it.highlight_quote in it.full_text:
                    pos = it.full_text.find(it.highlight_quote)
                    end = pos + len(it.highlight_quote)
                    highlighted = (
                        html.escape(it.full_text[:pos])
                        + "<mark style='background-color:#fff176;padding:1px 3px;border-radius:3px;'>"
                        + html.escape(it.full_text[pos:end])
                        + "</mark>"
                        + html.escape(it.full_text[end:])
                    )
                    st.markdown(
                        f"<div style='padding:8px 10px;background:#fafafa;border-radius:6px;line-height:1.7;'>{highlighted}</div>",
                        unsafe_allow_html=True,
                    )
                else:
                    st.write(it.full_text)
                if it.highlight_quote:
                    st.caption(f"引文標示：「{it.highlight_quote}」")
                if it.note or it.pinned_note:
                    st.caption(f"備註：{it.pinned_note or it.note}")

    if export_rows:
        qdf = pd.DataFrame(export_rows)
        st.divider()
        e1, e2 = st.columns(2)
        e1.download_button(
            "下載全部篩選引文清單 (CSV)",
            data=export_dataframe_csv(qdf),
            file_name=f"{codebook.project_name}_representative_quotes.csv",
            mime="text/csv; charset=utf-8",
            key="s5_dl_quotes_csv",
        )
        e2.download_button(
            "下載全部篩選引文清單 (Excel)",
            data=export_tables_excel([("代表性引文", qdf)]),
            file_name=f"{codebook.project_name}_representative_quotes.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="s5_dl_quotes_xlsx",
        )


def _render_methodology_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    annotations: ManualAnnotationStore,
    evaluations: dict[str, Any],
    paths: ProjectPaths,
    logger: DecisionLogger,
    method_card_id: str | None,
    method_card_name: str | None,
    doc_ids: list[str],
    code_ids: list[str],
    sources: list[Literal["rule", "manual", "llm_accepted"]],
) -> None:
    view_kind = resolve_methodology_view_kind(method_card_id)
    meta = METHODOLOGY_VIEW_EXPLANATIONS[view_kind]

    st.subheader(meta["title"])
    st.info(f"**為什麼這個方法看這張表？**\n\n{meta['why']}")
    if method_card_name:
        st.caption(f"目前套用的方法論卡：**{method_card_name}**（`{method_card_id}`）")

    if view_kind == "generic":
        st.write(
            "您可以在上方「📊 頻率統計」、「🧩 案例 × 代碼與共現矩陣」與「💬 代表性引文」頁籤檢視所有通用分析圖表，"
            "或回到「② 選定方法與理論」切換為內建方法論卡以啟用對應檢視。"
        )
        return

    if view_kind == "ta_braun_clarke":
        theme_map = build_ta_theme_map(
            codebook,
            documents,
            annotations,
            evaluations=evaluations,
            document_ids=doc_ids,
            code_ids=code_ids,
            sources=sources,
        )
        st.markdown("#### 主題 → 子代碼階層樹（文字檢視）")
        st.code(theme_map.tree_text, language="text")

        st.markdown("#### 主題地圖視覺化（各主題與子代碼涵蓋受訪者數）")
        st.altair_chart(build_ta_theme_map_chart(theme_map), width="stretch")

        df = theme_map.to_dataframe()
        st.dataframe(df, hide_index=True, width="stretch")
        c1, c2 = st.columns(2)
        c1.download_button(
            "下載主題地圖表 (CSV)",
            data=export_dataframe_csv(df),
            file_name=f"{codebook.project_name}_ta_theme_map.csv",
            mime="text/csv; charset=utf-8",
            key="s5_dl_ta_csv",
        )
        c2.download_button(
            "下載主題地圖表 (Excel)",
            data=export_tables_excel([("主題地圖", df)]),
            file_name=f"{codebook.project_name}_ta_theme_map.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="s5_dl_ta_xlsx",
        )

    elif view_kind == "qca_mayring":
        qca = build_qca_mayring_view(
            codebook,
            documents,
            annotations,
            evaluations=evaluations,
            document_ids=doc_ids,
            code_ids=code_ids,
            sources=sources,
        )
        st.markdown("#### 1. 類目 × 案例頻率表")
        case_df = qca.case_code_matrix.to_dataframe(binary=False)
        st.dataframe(case_df, hide_index=True, width="stretch")

        st.markdown("#### 2. Mayring 編碼手冊（Coding Agenda：類目定義、錨定例子與編碼規則）")
        agenda_df = qca.agenda_dataframe()
        st.dataframe(agenda_df, hide_index=True, width="stretch")

        c1, c2 = st.columns(2)
        c1.download_button(
            "下載 Coding Agenda (CSV)",
            data=export_dataframe_csv(agenda_df),
            file_name=f"{codebook.project_name}_qca_coding_agenda.csv",
            mime="text/csv; charset=utf-8",
            key="s5_dl_qca_csv",
        )
        c2.download_button(
            "下載 QCA 類目表與 Coding Agenda (Excel)",
            data=export_tables_excel(
                [
                    ("Coding_Agenda", agenda_df),
                    ("類目x案例頻率", case_df),
                ]
            ),
            file_name=f"{codebook.project_name}_qca_mayring.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="s5_dl_qca_xlsx",
        )

    elif view_kind == "gt_charmaz":
        memos = list_memos(paths, codebook.project_name)
        memo_summaries = [
            {
                "備忘錄 ID": m.memo_id,
                "標題": m.title,
                "類型": MEMO_TYPE_LABELS_ZH.get(m.memo_type, m.memo_type),
                "相關代碼": "、".join(m.code_names),
                "狀態": MEMO_STATUS_LABELS_ZH.get(m.status, m.status),
                "版本數": len(m.versions),
                "待追問問題數": len(m.open_questions),
                "最後更新 (UTC)": m.updated_at.strftime("%Y-%m-%d %H:%M:%S"),
            }
            for m in memos
        ]
        gt_view = build_gt_charmaz_view(
            codebook,
            logger.read_all(),
            memo_summaries=memo_summaries,
            project_name=codebook.project_name,
        )

        st.markdown("#### 1. 代碼 → 類別歸併歷程時間軸")
        tl_df = gt_view.timeline_dataframe()
        if tl_df.empty:
            st.info("目前尚無代碼歷程或歸併決策紀錄；當您在 ③ 建立、改名、合併或調整上下層代碼後，將自動顯示於此。")
        else:
            st.dataframe(tl_df, hide_index=True, width="stretch")

        st.markdown("#### 2. 本專案分析備忘錄清單")
        memo_df = gt_view.memos_dataframe()
        if memo_df.empty:
            st.info("目前尚未建立任何分析備忘錄，請切換至「📝 分析備忘錄」頁籤開始撰寫或起草。")
        else:
            st.dataframe(memo_df, hide_index=True, width="stretch")

        c1, c2 = st.columns(2)
        c1.download_button(
            "下載歸併歷程時間軸 (CSV)",
            data=export_dataframe_csv(tl_df),
            file_name=f"{codebook.project_name}_gt_timeline.csv",
            mime="text/csv; charset=utf-8",
            key="s5_dl_gt_csv",
        )
        c2.download_button(
            "下載紮根理論歷程與備忘錄清單 (Excel)",
            data=export_tables_excel(
                [
                    ("代碼歸併歷程", tl_df if not tl_df.empty else pd.DataFrame([{"說明": "尚無紀錄"}])),
                    ("分析備忘錄清單", memo_df if not memo_df.empty else pd.DataFrame([{"說明": "尚無備忘錄"}])),
                ]
            ),
            file_name=f"{codebook.project_name}_gt_charmaz.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="s5_dl_gt_xlsx",
        )


def _render_attribute_comparison_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    annotations: ManualAnnotationStore,
    evaluations: dict[str, Any],
    paths: ProjectPaths,
    doc_ids: list[str],
    code_ids: list[str],
    sources: list[Literal["rule", "manual", "llm_accepted"]],
) -> None:
    st.subheader("依案例屬性比較編碼分布")
    st.info(ATTRIBUTE_COMPARISON_DISCLAIMER)

    try:
        case_store = load_case_attributes(paths, codebook.project_name)
    except Exception as exc:
        st.error(f"讀取案例屬性檔失敗：{exc}")
        return

    comparable_attrs = [a for a in case_store.attributes if a.attr_type in ("categorical", "numeric")]
    if not comparable_attrs:
        st.warning(
            "此專案尚未建立可供分組比較的「類別」或「數值」屬性（文字屬性僅作備註用途）。"
            "請先前往側邊欄「👥 案例與屬性」新增屬性並填寫或匯入案例資料。"
        )
        if st.button("前往「👥 案例與屬性」設定屬性", key="s5_attr_goto_cases_btn"):
            st.session_state["_nav_target_page"] = "👥 案例與屬性"
            st.rerun()
        return

    proj_slug = safe_project_slug(codebook.project_name)
    attr_ids = [a.id for a in comparable_attrs]
    attr_map = {a.id: a for a in comparable_attrs}
    sel_attr_key = f"s5_attr_comp_select_{proj_slug}"
    if sel_attr_key in st.session_state and st.session_state[sel_attr_key] not in attr_ids:
        st.session_state[sel_attr_key] = attr_ids[0]

    sel_attr_id = st.selectbox(
        "選擇要比較的屬性（類別屬性直接分組；數值屬性可切換為區間）",
        options=attr_ids,
        format_func=lambda aid: f"{attr_map[aid].name}（{'類別' if attr_map[aid].attr_type == 'categorical' else '數值'}）",
        key=sel_attr_key,
    )
    selected_attr = attr_map[sel_attr_id]

    cutpoints: list[float] | None = None
    num_bins = 3
    if selected_attr.attr_type == "numeric":
        b1, b2 = st.columns([1.4, 2.2])
        bin_mode = b1.radio(
            "數值切區間方式",
            options=["自動等寬切區間", "自訂切點"],
            horizontal=True,
            key=f"s5_attr_bin_mode_{proj_slug}_{selected_attr.id}",
        )
        if bin_mode == "自動等寬切區間":
            num_bins = b2.slider(
                "區間數量",
                min_value=2,
                max_value=6,
                value=3,
                key=f"s5_attr_num_bins_{proj_slug}_{selected_attr.id}",
            )
        else:
            raw_cuts = b2.text_input(
                "輸入切點數值（以逗號分隔，例：3, 5, 10 → 切為 <3、3～<5、5～<10、≥10）",
                value="",
                key=f"s5_attr_cutpoints_{proj_slug}_{selected_attr.id}",
            )
            if raw_cuts.strip():
                try:
                    cutpoints = parse_cutpoints_text(raw_cuts)
                except ValueError as exc:
                    st.error(f"切點格式錯誤：{exc}")
                    return

    metric_label = st.radio(
        "熱圖顯示數值",
        options=["描述性比例 (%)", "涵蓋案例數"],
        horizontal=True,
        key=f"s5_attr_metric_{proj_slug}",
    )
    metric: Literal["proportion", "count"] = "proportion" if metric_label == "描述性比例 (%)" else "count"

    comp = compute_attribute_comparison(
        codebook,
        documents,
        case_store,
        selected_attr.id,
        annotations,
        evaluations=evaluations,
        document_ids=doc_ids,
        code_ids=code_ids,
        sources=sources,
        cutpoints=cutpoints,
        num_bins=num_bins,
    )
    if not comp.groups or not comp.code_ids:
        st.info("目前篩選條件下沒有可比較的案例或代碼。")
        return

    st.caption(f"分組方式：{comp.bin_description}")

    # 明確標示 n < 3 的小樣本警示
    if comp.small_n_groups:
        warn_items = "、".join(f"「{g.category}」（n={g.case_count_n}）" for g in comp.small_n_groups)
        st.warning(f"⚠ {SMALL_N_WARNING_ZH}：下列類別案例數少於 3 人 — {warn_items}。")

    # 各類別案例數 n 總覽
    with st.expander("檢視各屬性類別案例數 (n) 與分組明細", expanded=False):
        st.dataframe(comp.groups_dataframe(), hide_index=True, width="stretch")

    st.altair_chart(build_attribute_comparison_heatmap(comp, metric=metric), width="stretch")

    t_comb, t_cnt, t_pct = st.tabs(["案例數與比例總表", "案例數表", "描述性比例 (%)"])
    with t_comb:
        st.dataframe(comp.to_combined_dataframe(), hide_index=True, width="stretch")
    with t_cnt:
        st.dataframe(comp.to_count_dataframe(), hide_index=True, width="stretch")
    with t_pct:
        st.dataframe(comp.to_proportion_dataframe(), hide_index=True, width="stretch")

    st.download_button(
        "下載依屬性比較表 (Excel .xlsx)",
        data=export_attribute_comparison_excel(comp),
        file_name=f"{proj_slug}_compare_by_{selected_attr.id}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"s5_dl_attr_comp_xlsx_{proj_slug}_{selected_attr.id}",
    )

    st.divider()
    st.markdown("#### 點選一格檢視對應段落原文")
    code_label_map = dict(zip(comp.code_ids, comp.code_labels))
    cat_options = [g.category for g in comp.groups]
    group_label_map = {g.category: g.display_label for g in comp.groups}

    ic1, ic2 = st.columns(2)
    cell_code_key = f"s5_attr_cell_code_{proj_slug}"
    cell_cat_key = f"s5_attr_cell_cat_{proj_slug}_{selected_attr.id}"
    if cell_code_key in st.session_state and st.session_state[cell_code_key] not in comp.code_ids:
        st.session_state[cell_code_key] = comp.code_ids[0]
    if cell_cat_key in st.session_state and st.session_state[cell_cat_key] not in cat_options:
        st.session_state[cell_cat_key] = cat_options[0]

    sel_cid = ic1.selectbox(
        "選擇代碼",
        options=comp.code_ids,
        format_func=lambda cid: f"{code_label_map[cid]} ({cid})",
        key=cell_code_key,
    )
    sel_cat = ic2.selectbox(
        f"選擇屬性「{selected_attr.name}」類別／區間",
        options=cat_options,
        format_func=lambda cat: group_label_map[cat],
        key=cell_cat_key,
    )

    cell = comp.get_cell(sel_cid, sel_cat)
    if cell is not None:
        small_txt = f"｜⚠ {SMALL_N_WARNING_ZH}" if cell.is_small_n else ""
        st.info(
            f"「{cell.code_name}」×「{cell.category}」：**{cell.case_count} / {cell.group_n}** 個案例"
            f"（描述性比例 **{cell.proportion_pct:.1f}%**，共 **{cell.segment_count}** 段）{small_txt}"
        )

    segs = comp.get_segments(sel_cid, sel_cat)
    if not segs:
        st.caption("這個格子在目前篩選條件下沒有對應的已編碼段落。")
    else:
        for seg_it in segs:
            speaker_tag = f"｜說話者：{seg_it.speaker}" if seg_it.speaker else ""
            with st.container(border=True):
                st.caption(
                    f"案例：{seg_it.case_name}（`{seg_it.case_id}`）｜"
                    f"文件：{seg_it.document_title}（`{seg_it.document_id}`）｜"
                    f"段落 `{seg_it.segment_id}`{speaker_tag}｜來源：`{seg_it.source}`"
                )
                st.write(seg_it.text)


def _render_memo_tab(
    *,
    codebook: Codebook,
    documents: list[Document],
    evaluations: dict[str, Any],
    paths: ProjectPaths,
    logger: DecisionLogger,
    method_card: MethodCard | None,
) -> None:
    st.subheader("分析備忘錄（Sonnet 草稿輔助・研究者主導與手寫）")
    st.caption(
        "您可以完全手寫備忘錄（不需 API 金鑰），或由 Claude Sonnet 5.5 依據您的代碼定義與已去識別化段落起草初稿；"
        "AI 引用的每一段原文都會由程式逐字驗證，未通過驗證者會標示「⚠ 引用無法驗證」。"
    )

    pinned_store = load_pinned_quotes(paths, codebook.project_name)
    api_key = get_api_key(base_dir=paths.base_dir)
    llm_client = LLMClient(paths=paths)

    create_col, manage_col = st.tabs(["✍️ 建立新備忘錄（AI 草稿／手寫）", "📂 編輯、定稿與匯出備忘錄"])

    with create_col:
        mode = st.radio(
            "建立方式",
            options=["AI 起草初稿（Sonnet 5.5，需 API 金鑰）", "研究者完全手寫（純本機離線）"],
            horizontal=True,
            key="s5_memo_create_mode",
        )
        memo_type: MemoType = st.selectbox(
            "選擇備忘錄類型",
            options=list(MEMO_TYPE_LABELS_ZH.keys()),
            format_func=lambda k: MEMO_TYPE_LABELS_ZH[k],
            key="s5_memo_type_select",
        )
        memo_title = st.text_input(
            "備忘錄標題（留白將自動依類型與代碼命名）",
            placeholder="例：慣習在不同受訪者家庭背景間的比較",
            key="s5_memo_title_input",
        )

        code_options = [c.id for c in codebook.codes]
        code_name_map = {c.id: c.name for c in codebook.codes}
        selected_codes: list[Code] = []

        memo_slug = safe_project_slug(codebook.project_name)
        if not code_options:
            st.warning("編碼簿尚無代碼，請先於 ③ 建立代碼。")
        elif memo_type == "relation_memo":
            if len(code_options) < 2:
                st.warning("關係備忘錄需要至少 2 個代碼。")
            else:
                r1, r2 = st.columns(2)
                rel_a_key = f"s5_memo_rel_a_{memo_slug}"
                rel_b_key = f"s5_memo_rel_b_{memo_slug}"
                if rel_a_key in st.session_state and st.session_state[rel_a_key] not in code_options:
                    st.session_state[rel_a_key] = code_options[0]
                cid_a = r1.selectbox(
                    "代碼 A",
                    options=code_options,
                    format_func=lambda cid: f"{code_name_map[cid]} ({cid})",
                    key=rel_a_key,
                )
                rel_b_options = [c for c in code_options if c != cid_a]
                if rel_b_key in st.session_state and st.session_state[rel_b_key] not in rel_b_options:
                    st.session_state[rel_b_key] = rel_b_options[0]
                cid_b = r2.selectbox(
                    "代碼 B",
                    options=rel_b_options,
                    format_func=lambda cid: f"{code_name_map[cid]} ({cid})",
                    key=rel_b_key,
                )
                selected_codes = [codebook.get_code(cid_a), codebook.get_code(cid_b)]
        else:
            single_key = f"s5_memo_single_code_{memo_slug}"
            if single_key in st.session_state and st.session_state[single_key] not in code_options:
                st.session_state[single_key] = code_options[0]
            cid_one = st.selectbox(
                "目標代碼",
                options=code_options,
                format_func=lambda cid: f"{code_name_map[cid]} ({cid})",
                key=single_key,
            )
            selected_codes = [codebook.get_code(cid_one)]

        if mode.startswith("研究者完全手寫"):
            manual_body = st.text_area(
                "備忘錄初稿內容（可用空行分隔多個段落；##### 之後為私人筆記）",
                height=180,
                placeholder="寫下您對這個代碼的觀察、比較或反思提問……\n\n#####\n只給自己看的私人筆記",
                key="s5_manual_memo_body",
            )
            render_private_note_controls(
                manual_body,
                target_state_key="s5_manual_memo_body",
                button_key="s5_manual_memo_insert_priv_btn",
                show_empty_preview=True,
            )
            manual_qs = st.text_area(
                "待追問問題（每行一題，選填）",
                height=80,
                key="s5_manual_memo_qs",
            )
            if st.button("儲存手寫備忘錄", type="primary", key="s5_create_manual_memo_btn"):
                paras = [p.strip() for p in manual_body.split("\n\n") if p.strip()]
                qs = [q.strip() for q in manual_qs.splitlines() if q.strip()]
                created = create_manual_memo(
                    project_name=codebook.project_name,
                    title=memo_title,
                    memo_type=memo_type,
                    codes=selected_codes,
                    initial_paragraphs=paras,
                    open_questions=qs,
                    method_card=method_card,
                    paths=paths,
                    logger=logger,
                )
                st.session_state["s5_active_memo_id"] = created.memo_id
                st.success(f"已建立手寫備忘錄「{created.title}」（`{created.memo_id}`）！")
                st.rerun()
        else:
            # AI 起草初稿區塊
            if not api_key:
                st.warning(
                    "尚未設定 Claude API 金鑰，因此暫時無法使用 AI 起草備忘錄；"
                    "您仍可改選上方「研究者完全手寫」離線撰寫，或先前往設定金鑰。"
                )
                if st.button("前往「⚙ AI 設定（Claude API）」", key="s5_goto_ai_settings_btn"):
                    st.session_state["_nav_target_page"] = "⚙ AI 設定（Claude API）"
                    st.rerun()
            elif selected_codes:
                include_rule = st.checkbox(
                    "包含規則命中段落（rule）（預設只送人工確認過的 manual + llm_accepted 段落）",
                    value=False,
                    key="s5_memo_include_rule_chk",
                )

                # 案例屬性選擇性納入（預設關閉，不送給 AI）
                try:
                    case_store_for_memo = load_case_attributes(paths, codebook.project_name)
                except Exception:
                    case_store_for_memo = None

                selected_attr_names: list[str] = []
                case_attrs_by_doc: dict[str, dict[str, Any]] | None = None
                send_attrs = st.checkbox(
                    "讓 AI 知道各段落所屬案例的屬性（預設關閉；僅送您勾選的欄位）",
                    value=False,
                    key=f"s5_memo_include_attrs_chk_{memo_slug}",
                )
                if send_attrs:
                    if case_store_for_memo is None or not case_store_for_memo.attributes:
                        st.info("目前專案尚未定義任何案例屬性，本次請求不會附帶屬性。")
                    else:
                        avail_attr_names = [a.name for a in case_store_for_memo.attributes]
                        attr_sel_key = f"s5_memo_selected_attrs_{memo_slug}"
                        if attr_sel_key in st.session_state:
                            st.session_state[attr_sel_key] = [
                                n for n in st.session_state[attr_sel_key] if n in avail_attr_names
                            ]
                        selected_attr_names = st.multiselect(
                            "勾選要送給 AI 的屬性欄位（未勾選者絕不送出）",
                            options=avail_attr_names,
                            key=attr_sel_key,
                        )
                        if selected_attr_names:
                            case_attrs_by_doc = build_case_attributes_by_document(
                                case_store_for_memo,
                                documents,
                                selected_attribute_names=selected_attr_names,
                            )

                # 選填：帶入既有備忘錄內容（自動經過 split_private_section 去除 ##### 私人筆記）
                existing_memo_list = list_memos(paths, codebook.project_name)
                ref_memos: list[MemoRecord] = []
                if existing_memo_list:
                    em_map = {m.memo_id: m for m in existing_memo_list}
                    ref_key = f"s5_memo_ref_existing_{memo_slug}"
                    if ref_key in st.session_state:
                        st.session_state[ref_key] = [
                            mid for mid in st.session_state[ref_key] if mid in em_map
                        ]
                    picked_ref_ids = st.multiselect(
                        "參考既有備忘錄內容（選填；系統會自動移除 ##### 之後的私人筆記，絕不送給 AI）",
                        options=list(em_map.keys()),
                        format_func=lambda mid: f"{em_map[mid].title} ({mid})",
                        key=ref_key,
                    )
                    ref_memos = [em_map[mid] for mid in picked_ref_ids]

                with st.expander("進階設定（思考深度 effort、抽樣上限與除錯模式）", expanded=False):
                    st.caption(EFFORT_HELP_NOTE)
                    effort: Literal["low", "medium", "high"] = st.selectbox(
                        "思考深度（effort）",
                        options=list(EFFORT_LEVELS),
                        index=list(EFFORT_LEVELS).index(DEFAULT_MEMO_EFFORT),
                        format_func=lambda e: MEMO_EFFORT_LABELS_ZH[e],
                        key="s5_memo_effort_sel",
                    )
                    max_segs = st.slider(
                        "最多送出段落數（超過時依代表性跨文件抽樣）",
                        min_value=5,
                        max_value=60,
                        value=DEFAULT_MAX_MEMO_SEGMENTS,
                        step=5,
                        key="s5_memo_max_segs",
                    )
                    debug_mode = st.checkbox(
                        "開啟除錯模式（呼叫前預覽實際送出內容、呼叫後存檔於 data/logs/llm_debug/ 並可重播）",
                        value=False,
                        key="s5_memo_debug_chk",
                    )

                plan, _segs = build_memo_request_plan(
                    memo_type=memo_type,
                    codes=selected_codes,
                    documents=documents,
                    evaluations=evaluations,
                    method_card=method_card,
                    include_rule=include_rule,
                    max_segments=max_segs,
                    pinned_store=pinned_store,
                    effort=effort,
                    case_attributes_by_doc=case_attrs_by_doc,
                    selected_attribute_names=selected_attr_names,
                    existing_memos=ref_memos,
                )
                if plan.total_available_segments == 0:
                    st.warning(
                        "目前符合條件的已編碼段落為 0 段（預設只含 manual + llm_accepted）。"
                        "若要納入規則命中段落，請勾選上方「包含規則命中段落（rule）」。"
                    )
                else:
                    sample_note = (
                        f"（段落過多，已依代表性跨文件抽樣送出 {len(plan.sent_segment_ids)} 段）"
                        if plan.was_sampled
                        else "（全部送出）"
                    )
                    st.info(
                        f"共找到 **{plan.total_available_segments}** 段符合條件的去識別化段落，"
                        f"本次預計送出 **{len(plan.sent_segment_ids)}** 段 {sample_note}。"
                        f"模型：`{SONNET}`｜effort=`{effort}`｜max_tokens=`{MEMO_MAX_TOKENS}`｜prompt=`{MEMO_PROMPT_VERSION}`。"
                    )

                # 送出前顯示將送出的屬性預覽（隱私透明）
                if send_attrs and plan.case_attribute_preview:
                    with st.expander(
                        f"🔒 送出前屬性預覽（僅含您勾選的 {len(plan.included_attribute_names)} 個欄位，請確認無可回推身分細節）",
                        expanded=True,
                    ):
                        st.dataframe(pd.DataFrame(plan.case_attribute_preview), hide_index=True, width="stretch")

                if debug_mode and plan.total_available_segments > 0:
                    with st.expander("除錯預覽：呼叫前檢視實際送出之請求內容（不含金鑰）", expanded=True):
                        st.json(
                            {
                                "model": plan.model,
                                "max_tokens": plan.max_tokens,
                                "output_config": plan.output_config,
                                "sent_segment_count": len(plan.sent_segment_ids),
                                "included_attribute_names": plan.included_attribute_names,
                                "system": plan.system,
                                "messages": plan.messages,
                            }
                        )

                # 首次隱私與去識別化確認守門
                consented = has_privacy_consent(paths.decision_log_path)
                if not consented:
                    st.warning("首次呼叫外部 AI 服務前，請先完成以下研究倫理與去識別化確認：")
                    chk = st.checkbox(PRIVACY_CONSENT_STATEMENT, key="s5_memo_privacy_consent_chk")
                    if st.button("確認並記錄至決策紀錄", disabled=not chk, key="s5_memo_privacy_confirm_btn"):
                        record_privacy_consent(paths.decision_log_path)
                        st.success("已記錄研究倫理與去識別化同意確認！")
                        st.rerun()

                # 預算狀態檢查
                budget = llm_client.get_budget_status()
                if budget.warning_message:
                    if budget.allowed:
                        st.warning(budget.warning_message)
                    else:
                        st.error(budget.warning_message)

                gen_disabled = (not consented) or (not budget.allowed) or (plan.total_available_segments == 0)
                if st.button(
                    "由 Sonnet 5.5 產生備忘錄草稿",
                    type="primary",
                    disabled=gen_disabled,
                    key="s5_generate_ai_memo_btn",
                ):
                    try:
                        created_memo = generate_ai_memo_draft(
                            project_name=codebook.project_name,
                            memo_type=memo_type,
                            codes=selected_codes,
                            documents=documents,
                            evaluations=evaluations,
                            llm_client=llm_client,
                            paths=paths,
                            logger=logger,
                            method_card=method_card,
                            include_rule=include_rule,
                            max_segments=max_segs,
                            pinned_store=pinned_store,
                            effort=effort,
                            debug_mode=debug_mode,
                            title=memo_title,
                            case_attributes_by_doc=case_attrs_by_doc,
                            selected_attribute_names=selected_attr_names,
                            existing_memos=ref_memos,
                        )
                        st.session_state["s5_active_memo_id"] = created_memo.memo_id
                        if created_memo.parse_error:
                            st.warning(
                                f"草稿已建立，但模型回應解析異常（未崩潰，請切換至「編輯、定稿與匯出備忘錄」檢視原始回應）：{created_memo.parse_error}"
                            )
                        else:
                            st.success(
                                f"已產生 AI 備忘錄草稿「{created_memo.title}」！共 {len(created_memo.paragraphs)} 段，"
                                f"引用驗證通過 {created_memo.verified_citations_count}/{created_memo.total_citations} 筆。"
                            )
                        st.rerun()
                    except (BudgetExceededError, LLMError, ValueError) as exc:
                        st.error(f"產生備忘錄草稿失敗：{exc}")

    with manage_col:
        memos = list_memos(paths, codebook.project_name)
        if not memos:
            st.info("此專案尚無分析備忘錄，請於左側頁籤建立 AI 草稿或手寫備忘錄。")
            return

        memo_map = {m.memo_id: m for m in memos}
        active_id = st.session_state.get("s5_active_memo_id")
        if active_id not in memo_map:
            active_id = memos[0].memo_id

        sel_id = st.selectbox(
            "選擇要檢視或編輯的備忘錄",
            options=[m.memo_id for m in memos],
            index=[m.memo_id for m in memos].index(active_id),
            format_func=lambda mid: (
                f"{memo_map[mid].title}｜[{MEMO_STATUS_LABELS_ZH.get(memo_map[mid].status, memo_map[mid].status)}]｜"
                f"v{len(memo_map[mid].versions)}"
            ),
            key="s5_select_memo_id",
        )
        memo: MemoRecord = memo_map[sel_id]

        # 狀態與引文驗證計數列
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("目前狀態", MEMO_STATUS_LABELS_ZH.get(memo.status, memo.status))
        m2.metric("版本數", len(memo.versions))
        m3.metric("已驗證引用", f"{memo.verified_citations_count} / {memo.total_citations}")
        m4.metric("⚠ 無法驗證引用", memo.unverified_citations_count)

        if memo.parse_error:
            st.error(f"回應解析警告（JSON 格式異常，已安全攔截）：{memo.parse_error}")
            if memo.raw_response_text:
                with st.expander("檢視模型原始回應文字", expanded=False):
                    st.code(memo.raw_response_text, language="text")

        if memo.unverified_citations_count > 0:
            st.warning(
                f"⚠ 引用無法驗證：本備忘錄有 **{memo.unverified_citations_count}** 筆引用未能於送出的去識別化段落中逐字找到，"
                "請核對標示處並自行修訂或刪除。"
            )

        edit_title = st.text_input("備忘錄標題", value=memo.title, key=f"s5_edit_title_{memo.memo_id}")

        # 逐段可編輯 text_area 與刪除勾選
        updated_paras: list[MemoParagraph] = []
        for idx, para in enumerate(memo.paragraphs):
            with st.container(border=True):
                ph1, ph2 = st.columns([3.5, 1.2])
                origin_tag = "🤖 AI 協助段落" if para.ai_assisted else "✍️ 研究者手寫段落"
                warn_tag = "｜⚠ 引用無法驗證" if para.has_unverified_citations else ""
                ph1.markdown(f"**段落 {idx + 1}**（{origin_tag}{warn_tag}）")
                delete_this = ph2.checkbox("刪除此段", value=False, key=f"s5_del_p_{memo.memo_id}_{para.paragraph_id}")

                txt_key = f"s5_txt_p_{memo.memo_id}_{para.paragraph_id}"
                new_text = st.text_area(
                    f"段落 {idx + 1} 內容",
                    value=para.text,
                    height=130,
                    label_visibility="collapsed",
                    key=txt_key,
                )
                render_private_note_controls(
                    new_text,
                    target_state_key=txt_key,
                    button_key=f"s5_insert_priv_p_{memo.memo_id}_{para.paragraph_id}",
                )
                if para.citations:
                    for cit in para.citations:
                        ref = format_citation_bracket(cit)
                        if cit.verified:
                            st.caption(f"✅ {ref}「{cit.quote}」")
                        else:
                            st.warning(f"⚠ 引用無法驗證 {ref}「{cit.quote}」——{cit.verification_error or ''}")
                if not delete_this and new_text.strip():
                    updated_paras.append(para.model_copy(update={"text": new_text.strip()}))

        add_p_key = f"s5_add_p_{memo.memo_id}"
        new_para_text = st.text_area(
            "新增一段研究者手寫分析（選填，按下儲存修改後加入；##### 之後為私人筆記）",
            value="",
            height=90,
            key=add_p_key,
        )
        render_private_note_controls(
            new_para_text,
            target_state_key=add_p_key,
            button_key=f"s5_insert_priv_add_{memo.memo_id}",
        )
        if new_para_text.strip():
            updated_paras.append(MemoParagraph(text=new_para_text.strip(), citations=[], ai_assisted=False))

        oq_text = st.text_area(
            "待追問之開放性問題（每行一題）",
            value="\n".join(memo.open_questions),
            height=90,
            key=f"s5_oq_{memo.memo_id}",
        )
        lim_text = st.text_area(
            "資料與推論限制（每行一項）",
            value="\n".join(memo.limitations),
            height=90,
            key=f"s5_lim_{memo.memo_id}",
        )
        edit_note = st.text_input(
            "本次修改／定稿說明（選填，寫入版本歷程與決策紀錄，不含全文）",
            placeholder="例：刪去無法驗證的推論句，補充反例說明。",
            key=f"s5_edit_note_{memo.memo_id}",
        )

        act1, act2 = st.columns(2)
        if act1.button("💾 儲存修改（研究者已修改）", type="primary", key=f"s5_save_memo_{memo.memo_id}"):
            update_memo_draft(
                memo,
                title=edit_title,
                paragraphs=updated_paras,
                open_questions=[x.strip() for x in oq_text.splitlines() if x.strip()],
                limitations=[x.strip() for x in lim_text.splitlines() if x.strip()],
                paths=paths,
                logger=logger,
                edit_note=edit_note,
            )
            st.success("已儲存為新版本並更新決策紀錄！")
            st.rerun()

        if act2.button("✅ 確認定稿（研究者定稿）", key=f"s5_finalize_memo_{memo.memo_id}"):
            edited_first = update_memo_draft(
                memo,
                title=edit_title,
                paragraphs=updated_paras,
                open_questions=[x.strip() for x in oq_text.splitlines() if x.strip()],
                limitations=[x.strip() for x in lim_text.splitlines() if x.strip()],
                paths=paths,
                logger=None,
                edit_note=edit_note or "定稿前修訂",
            )
            finalize_memo(edited_first, paths=paths, logger=logger, reason=edit_note)
            st.success("此備忘錄已標記為「研究者定稿」！")
            st.rerun()

        # 匯出 Markdown / Word（預設不含私人筆記）
        st.divider()
        memo_export_include_priv = st.checkbox(
            "匯出時包含私人筆記（##### 之後的內容；預設不含）",
            value=False,
            key=f"s5_memo_export_priv_{memo.memo_id}",
        )
        ex1, ex2 = st.columns(2)
        ex1.download_button(
            "匯出備忘錄 Markdown (.md)",
            data=export_memo_markdown(memo, include_private=memo_export_include_priv).encode("utf-8"),
            file_name=f"{memo.memo_id}.md",
            mime="text/markdown; charset=utf-8",
            key=f"s5_dl_memo_md_{memo.memo_id}",
        )
        ex2.download_button(
            "匯出備忘錄 Word (.docx)",
            data=export_memo_docx(memo, include_private=memo_export_include_priv),
            file_name=f"{memo.memo_id}.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            key=f"s5_dl_memo_docx_{memo.memo_id}",
        )

        # 版本歷程與除錯重播
        with st.expander(f"版本歷程（共 {len(memo.versions)} 版，保留 AI 原稿與每次修訂）", expanded=False):
            for ver in reversed(memo.versions):
                st.markdown(
                    f"- **v{ver.version_number}**｜{ver.timestamp.strftime('%Y-%m-%d %H:%M:%S')} UTC｜"
                    f"作者：`{ver.author}`｜狀態：`{MEMO_STATUS_LABELS_ZH.get(ver.status, ver.status)}`｜"
                    f"段落數：{len(ver.paragraphs)}｜說明：{ver.note}"
                )

        if memo.ai_usage and memo.ai_usage.debug_run_id:
            dbg_records = list_debug_call_records(paths, memo.ai_usage.debug_run_id)
            if dbg_records:
                with st.expander("除錯紀錄與重播（僅本機保存，不含金鑰）", expanded=False):
                    for dbg_path, rec in dbg_records:
                        st.markdown(
                            f"**{dbg_path.name}**｜stop_reason=`{rec.stop_reason}`｜"
                            f"tokens={rec.input_tokens}/{rec.output_tokens}｜"
                            f"cache={rec.cache_creation_input_tokens}/{rec.cache_read_input_tokens}｜"
                            f"費用=${rec.estimated_cost_usd:.5f}"
                        )
                        if rec.response_text:
                            st.code(rec.response_text, language="json")
                        if api_key and st.button(
                            f"重播此請求（{dbg_path.name}，會計費）",
                            key=f"s5_replay_memo_{memo.memo_id}_{dbg_path.stem}",
                        ):
                            try:
                                new_rec, _p, saved_p = replay_memo_debug_call(
                                    debug_file_path_obj=dbg_path,
                                    llm_client=llm_client,
                                    paths=paths,
                                    documents=documents,
                                )
                                st.success(f"重播完成並存檔至 `{saved_p.name}`（stop_reason={new_rec.stop_reason}）。")
                                st.rerun()
                            except (BudgetExceededError, LLMError, ValueError) as exc:
                                st.error(f"重播失敗：{exc}")


def _render_audit_and_backup_tab(
    *,
    paths: ProjectPaths,
    project_name: str,
    codebook: Codebook | None,
    logger: DecisionLogger,
) -> None:
    st.subheader("審計軌跡與 AI 使用揭露報告")
    st.caption(
        "自動整合研究流程時間軸、去識別化摘要、編碼簿演變、決策點與 AI 使用揭露；"
        "報告絕不包含 API 金鑰、去識別化替換對照表內容或未去識別化原文。"
    )

    report = build_audit_trail_report(
        paths,
        project_name=project_name,
        codebook=codebook,
    )
    ai = report.ai_disclosure

    a1, a2, a3, a4, a5, a6 = st.columns(6)
    a1.metric("時間軸事件數", len(report.timeline))
    a2.metric("編碼簿演變紀錄", len(report.codebook_evolution))
    a3.metric("AI 呼叫總次數", ai.total_calls)
    a4.metric("估計 AI 費用 (USD)", f"${ai.total_estimated_cost_usd:.4f}")
    a5.metric("案例屬性數", len(report.attributes_summary.attributes))
    a6.metric("研究日誌條目", report.journal_summary.total_entries)

    st.markdown("#### 論文方法章節「AI 使用聲明」草稿（可直接複製修改，純模板組裝）")
    s_zh, s_en = st.tabs(["繁體中文版", "English Version"])
    with s_zh:
        st.text_area(
            "繁體中文 AI 使用聲明草稿",
            value=ai.disclosure_statement_zh,
            height=150,
            key="s5_audit_disclosure_zh",
        )
    with s_en:
        st.text_area(
            "English AI Use Disclosure Draft",
            value=ai.disclosure_statement_en,
            height=150,
            key="s5_audit_disclosure_en",
        )

    md_text = export_audit_report_markdown(report)
    docx_bytes = export_audit_report_docx(report)
    xlsx_bytes = export_audit_report_excel(report)

    d1, d2, d3 = st.columns(3)
    d1.download_button(
        "匯出審計軌跡報告 (Markdown)",
        data=md_text.encode("utf-8"),
        file_name=f"{project_name}_audit_trail.md",
        mime="text/markdown; charset=utf-8",
        key="s5_dl_audit_md",
    )
    d2.download_button(
        "匯出審計軌跡報告 (Word .docx)",
        data=docx_bytes,
        file_name=f"{project_name}_audit_trail.docx",
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        key="s5_dl_audit_docx",
    )
    d3.download_button(
        "匯出審計軌跡報告 (Excel .xlsx)",
        data=xlsx_bytes,
        file_name=f"{project_name}_audit_trail.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="s5_dl_audit_xlsx",
    )

    with st.expander("預覽完整審計軌跡 Markdown 內容", expanded=False):
        st.markdown(md_text)

    st.divider()

    # ── 專案備份與還原 ───────────────────────────────────────────────────────
    st.subheader("專案備份與還原（.zip）")
    b_col, r_col = st.columns(2)

    with b_col:
        st.markdown("#### 一鍵匯出專案備份")
        st.caption(
            "打包編碼簿、決策紀錄、人工標記、語意擴增紀錄、分析備忘錄、釘選引文、案例屬性、研究日誌與去識別化後文本；"
            "預設**不含** `data/private/` 去識別化對照表、`llm_debug/` 與 `.env` 金鑰檔。"
        )
        want_private = st.checkbox(
            "額外包含 `data/private/` 去識別化替換對照表（預設關閉）",
            value=False,
            key="s5_backup_want_private",
        )
        confirm_private = False
        if want_private:
            st.error(
                "⚠ 高機密警告：`data/private/` 含有原始受訪者個資與替換對照表！"
                "匯出後請務必妥善加密保存於離線安全位置，切勿分享給他人或上傳至雲端／GitHub。"
            )
            confirm_private = st.checkbox(
                "我已了解上述隱私風險，仍確認要將 `data/private/` 對照表打包進備份檔",
                value=False,
                key="s5_backup_confirm_private",
            )

        include_private_final = want_private and confirm_private
        if want_private and not confirm_private:
            st.warning("請先勾選上方的二次確認方塊，才會包含對照表（目前僅匯出不含對照表的安全備份）。")

        zip_bytes, manifest = export_project_backup_zip(
            paths,
            project_name=project_name,
            include_private_mapping=include_private_final,
        )
        suffix = "_WITH_PRIVATE_MAPPING" if include_private_final else ""
        st.download_button(
            f"下載專案備份檔 (.zip)（共 {len(manifest.files)} 個檔案）",
            data=zip_bytes,
            file_name=f"qualcoder_backup_{project_name}{suffix}.zip",
            mime="application/zip",
            key="s5_dl_backup_zip",
        )

    with r_col:
        st.markdown("#### 從備份檔還原至新專案（不覆蓋既有專案）")
        uploaded_zip = st.file_uploader(
            "選擇 qual-coder 匯出的備份 .zip 檔",
            type=["zip"],
            key="s5_restore_zip_uploader",
        )
        target_name = st.text_input(
            "還原後的新專案名稱（不可與現有專案重複）",
            placeholder="例：default_restored_2026",
            key="s5_restore_target_name",
        )
        if st.button(
            "執行還原至新專案",
            type="primary",
            disabled=(uploaded_zip is None or not target_name.strip()),
            key="s5_restore_zip_btn",
        ):
            assert uploaded_zip is not None
            try:
                summary = restore_project_backup_zip(
                    uploaded_zip.getvalue(),
                    paths,
                    target_project_name=target_name,
                    logger=logger,
                )
                st.success(
                    f"還原成功！已從「{summary.source_project}」建立新專案「{summary.target_project}」"
                    f"（共還原 {len(summary.restored_files)} 個檔案，略過既有共用檔案 {len(summary.skipped_existing_files)} 個）。"
                )
                st.rerun()
            except (FileExistsError, ValueError) as exc:
                st.error(f"還原失敗：{exc}")


def render_stage_5(paths: ProjectPaths) -> None:
    """渲染「⑤ 分析結果與報告」完整頁面。"""
    logger = DecisionLogger(paths.decision_log_path)
    state = load_project_state(paths.project_state_path)
    projects = list_codebook_projects(paths)
    deid_pairs = list_deidentified_documents(paths.processed_dir)
    all_docs = [doc for _p, doc in deid_pairs]

    # 先取得當前專案（供右上角快速日誌入口帶入）
    preview_proj = st.session_state.get("s5_project_select") or (projects[0] if projects else "default")
    preview_codes: list[Code] = []
    preview_active_code: str | None = None
    if preview_proj in projects:
        try:
            _cb_tmp = load_codebook(codebook_file_path(paths, preview_proj))
            preview_codes = list(_cb_tmp.codes)
            _sel_codes_key = f"s5_filter_codes_{safe_project_slug(preview_proj)}"
            _sel_list = st.session_state.get(_sel_codes_key) or []
            if _sel_list:
                preview_active_code = _sel_list[0]
            elif preview_codes:
                preview_active_code = preview_codes[0].id
        except Exception:
            preview_codes = []

    hdr_l, hdr_r = st.columns([4.2, 1.2])
    with hdr_l:
        st.title("⑤ 分析結果與報告")
        st.caption(
            "本機計算頻率、案例 × 代碼矩陣、共現矩陣、依屬性比較、代表性引文與方法論專屬檢視；"
            "另提供 Sonnet 備忘錄草稿（可完全手寫）、審計軌跡報告與專案備份還原。"
        )
    with hdr_r:
        render_quick_journal_popover(
            paths=paths,
            project_name=preview_proj,
            current_stage=STAGE_5_ANALYSIS,
            active_code_id=preview_active_code,
            available_codes=preview_codes,
            logger=logger,
            key_prefix="s5_quick_journal",
        )

    # 無資料情境：仍保留審計軌跡與備份還原入口，絕不拋出例外
    if not projects or not all_docs:
        st.info(
            "目前尚未偵測到完整的去識別化文件或編碼簿，無法顯示頻率與矩陣分析。"
            "請先完成「① 匯入與去識別化」並於「③ 建立編碼表」建立至少一個代碼；"
            "若您已有專案備份檔，可直接於下方還原。"
        )
        _render_audit_and_backup_tab(
            paths=paths,
            project_name=projects[0] if projects else "default",
            codebook=None,
            logger=logger,
        )
        return

    project_name = st.selectbox("選擇分析專案", options=projects, index=0, key="s5_project_select")
    try:
        codebook = load_codebook(codebook_file_path(paths, project_name))
    except Exception as exc:
        st.error(f"讀取編碼簿失敗：{exc}")
        return
    annotations = load_manual_annotations(annotations_file_path(paths, project_name), project_name=project_name)

    method_card_id = (
        state.stage2_selection.method_card_id
        if state.stage2_selection is not None
        else codebook.method_card_id
    )
    method_card_name = (
        state.stage2_selection.method_card_name
        if state.stage2_selection is not None
        else codebook.method_card_name
    )
    method_card = _load_selected_method_card(paths, method_card_id)

    # ── 頁面頂端共用篩選列 ──────────────────────────────────────────────────
    st.warning(QUALITATIVE_FREQUENCY_REMINDER)

    with st.container(border=True):
        st.markdown("**頂端篩選條件（同時套用於頻率、矩陣、共現、引文與方法論檢視）**")
        f1, f2, f3 = st.columns([1.4, 1.4, 1.4])

        proj_slug = safe_project_slug(project_name)
        doc_options = [d.document_id for d in all_docs]
        doc_map = {d.document_id: d for d in all_docs}
        default_doc_ids = [
            did for did in codebook.selected_document_ids if did in doc_map
        ] or doc_options
        filter_docs_key = f"s5_filter_docs_{proj_slug}"
        if filter_docs_key not in st.session_state:
            st.session_state[filter_docs_key] = list(default_doc_ids)
        else:
            st.session_state[filter_docs_key] = [
                did for did in st.session_state[filter_docs_key] if did in doc_map
            ]

        selected_doc_ids = f1.multiselect(
            "篩選文件／受訪者",
            options=doc_options,
            format_func=lambda did: f"{doc_map[did].title} ({did})",
            key=filter_docs_key,
        )

        code_options_all = [c.id for c in codebook.codes]
        code_map = {c.id: c for c in codebook.codes}
        filter_codes_key = f"s5_filter_codes_{proj_slug}"
        if filter_codes_key not in st.session_state:
            st.session_state[filter_codes_key] = list(code_options_all)
        else:
            st.session_state[filter_codes_key] = [
                cid for cid in st.session_state[filter_codes_key] if cid in code_map
            ]
        selected_code_ids = f2.multiselect(
            "篩選代碼",
            options=code_options_all,
            format_func=lambda cid: f"{code_map[cid].name} ({cid})",
            key=filter_codes_key,
        )

        only_human_confirmed = f3.checkbox(
            "快速篩選：只看人工確認過的（manual + llm_accepted）",
            value=False,
            key="s5_only_human_chk",
        )
        if (
            "s5_filter_sources" not in st.session_state
            or st.session_state.get("s5_prev_only_human_chk") != only_human_confirmed
        ):
            st.session_state["s5_filter_sources"] = (
                ["manual", "llm_accepted"] if only_human_confirmed else list(ALL_CODING_SOURCES)
            )
        st.session_state["s5_prev_only_human_chk"] = only_human_confirmed
        selected_sources: list[Literal["rule", "manual", "llm_accepted"]] = f3.multiselect(
            "篩選編碼來源",
            options=list(ALL_CODING_SOURCES),
            format_func=lambda s: SOURCE_LABELS_ZH[s],
            key="s5_filter_sources",
        )

    active_docs = [doc_map[did] for did in selected_doc_ids if did in doc_map]
    evaluations = evaluate_codebook_on_documents(codebook, active_docs, annotations)

    tab_freq, tab_mat, tab_attr, tab_quote, tab_method, tab_memo, tab_audit = st.tabs(
        [
            "📊 頻率統計",
            "🧩 案例 × 代碼與共現矩陣",
            "⚖️ 依屬性比較",
            "💬 代表性引文",
            "🧭 方法論專屬檢視",
            "📝 分析備忘錄",
            "📋 審計軌跡與備份",
        ]
    )

    with tab_freq:
        _render_frequency_tab(
            codebook=codebook,
            documents=active_docs,
            annotations=annotations,
            evaluations=evaluations,
            doc_ids=selected_doc_ids,
            code_ids=selected_code_ids,
            sources=selected_sources,
        )

    with tab_mat:
        _render_matrices_tab(
            codebook=codebook,
            documents=active_docs,
            annotations=annotations,
            evaluations=evaluations,
            doc_ids=selected_doc_ids,
            code_ids=selected_code_ids,
            sources=selected_sources,
        )

    with tab_attr:
        _render_attribute_comparison_tab(
            codebook=codebook,
            documents=active_docs,
            annotations=annotations,
            evaluations=evaluations,
            paths=paths,
            doc_ids=selected_doc_ids,
            code_ids=selected_code_ids,
            sources=selected_sources,
        )

    with tab_quote:
        _render_quotes_tab(
            codebook=codebook,
            documents=active_docs,
            annotations=annotations,
            evaluations=evaluations,
            paths=paths,
            logger=logger,
            doc_ids=selected_doc_ids,
            code_ids=selected_code_ids,
            sources=selected_sources,
        )

    with tab_method:
        _render_methodology_tab(
            codebook=codebook,
            documents=active_docs,
            annotations=annotations,
            evaluations=evaluations,
            paths=paths,
            logger=logger,
            method_card_id=method_card_id,
            method_card_name=method_card_name,
            doc_ids=selected_doc_ids,
            code_ids=selected_code_ids,
            sources=selected_sources,
        )

    with tab_memo:
        _render_memo_tab(
            codebook=codebook,
            documents=active_docs,
            evaluations=evaluations,
            paths=paths,
            logger=logger,
            method_card=method_card,
        )

    with tab_audit:
        _render_audit_and_backup_tab(
            paths=paths,
            project_name=project_name,
            codebook=codebook,
            logger=logger,
        )
