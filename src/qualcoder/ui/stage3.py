"""③ 建立編碼表（M3 專家模式＋匯出編碼簿）Streamlit 介面。

功能範圍（M3）：
- 資料來源：僅讀取 ① 確認產出之去識別化文件（`data/processed/*.deidentified.json`），
  並讀取 ② 儲存的 `data/project_state.json`（頁面上方顯示方法論與框架）。
- 演繹起點：可一鍵預覽並逐一確認將所選框架卡的概念帶入為初始代碼
  （只帶入概念名稱與定義作為起點，不自動產生關鍵詞或規則）。
- 代碼表管理：階層顯示、新增／編輯／刪除（刪除需確認）、代碼卡完整表單、
  典型／邊界例子（存檔前驗證引文逐字存在於對應去識別化段落）、修改歷程。
- 規則積木編輯器：包含任一詞、兩組詞 N 字內同時出現、排除規則、繁簡／全形／康熙部首選項、
  即時白話說明與 regex 預覽、專家展開手動編輯 raw regex（標記為 raw 並顯示「已手動編輯」）、
  語法錯誤與逾時保護。
- 即時命中與人工標記：三個清單（命中、漏抓、可能誤抓）、各文件分布、
  最終編碼結果（規則命中 − 誤抓 ＋ 人工標記，含 rule / manual 來源）。
- 匯出編碼簿：Excel（雙工作表）、YAML（可重新匯入）、Markdown（論文附錄），附去識別化提醒。
- 決策紀錄：新增、刪除、改名、規則變更、框架帶入與匯出皆寫入 JSONL（專家模式理由選填）。
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd
import streamlit as st

from qualcoder.analysis.metrics import remove_pinned_quotes_for_code
from qualcoder.cards import CardRepository, FrameworkCard
from qualcoder.codebook import (
    DEIDENTIFIED_SHARE_REMINDER,
    Code,
    Codebook,
    CodebookLoadError,
    CodebookValidationError,
    CodeEvaluationResult,
    CodeExample,
    ManualAnnotationStore,
    NormalizationOptions,
    RuleSpec,
    annotations_file_path,
    build_keyword_rule,
    build_segments_index,
    code_hierarchy_path,
    codebook_file_path,
    create_code_with_history,
    descendant_code_ids,
    draft_codes_from_framework_cards,
    evaluate_code_on_documents,
    evaluate_codebook_on_documents,
    explain_normalization,
    explain_rule,
    export_codebook_excel,
    export_codebook_markdown,
    export_codebook_qdc,
    export_codebook_yaml,
    has_enabled_rules,
    highlight_segment_html,
    list_codebook_projects,
    list_deidentified_documents,
    load_codebook,
    load_manual_annotations,
    make_raw_rule_from_edit,
    ordered_codes_hierarchy,
    parse_codebook_yaml,
    parse_inclusion_keywords,
    remove_annotations_for_code,
    safe_project_slug,
    save_codebook,
    save_manual_annotations,
    set_manual_annotation,
    update_code_with_history,
    validate_example_quote,
    validate_rule,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.models import Document, Segment
from qualcoder.project_state import Stage2Selection, load_project_state
from qualcoder.ui.privacy_ui import (
    render_code_card_private_notice,
    render_quick_journal_popover,
)
from qualcoder.ui.stage3_guided import render_stage_3_guided


def _split_terms(raw_text: str) -> list[str]:
    """依換行、逗號、頓號或直線符號切分使用者輸入的關鍵詞清單。"""
    parts = re.split(r"[\n,，、｜|]+", raw_text)
    seen: set[str] = set()
    terms: list[str] = []
    for p in parts:
        cleaned = p.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            terms.append(cleaned)
    return terms


def _load_or_init_codebook(
    paths: ProjectPaths,
    project_name: str,
    selection: Stage2Selection,
    available_doc_ids: list[str],
) -> tuple[Codebook, ManualAnnotationStore]:
    cb_path = codebook_file_path(paths, project_name)
    ann_path = annotations_file_path(paths, project_name)

    if cb_path.exists():
        cb = load_codebook(cb_path)
        # 同步 ② 最新的方法論與框架資訊（不覆蓋已有代碼）
        cb = cb.model_copy(
            update={
                "method_card_id": selection.method_card_id,
                "method_card_name": selection.method_card_name,
                "framework_card_ids": list(selection.framework_card_ids),
                "framework_card_names": list(selection.framework_card_names),
            }
        )
    else:
        cb = Codebook(
            project_name=project_name,
            method_card_id=selection.method_card_id,
            method_card_name=selection.method_card_name,
            framework_card_ids=list(selection.framework_card_ids),
            framework_card_names=list(selection.framework_card_names),
            selected_document_ids=list(available_doc_ids),
        )

    ann_store = load_manual_annotations(ann_path, project_name=project_name)
    return cb, ann_store


def _project_disk_sig(paths: ProjectPaths, project_name: str) -> str:
    """回傳專案編碼簿與人工標記檔案的磁碟指紋，用於偵測其他頁面（如 ④）的更新。"""
    cb_path = codebook_file_path(paths, project_name)
    ann_path = annotations_file_path(paths, project_name)
    cb_stat = cb_path.stat() if cb_path.exists() else None
    ann_stat = ann_path.stat() if ann_path.exists() else None
    return (
        f"{paths.base_dir}:{project_name}:"
        f"{cb_stat.st_mtime_ns if cb_stat else 0}:{cb_stat.st_size if cb_stat else 0}:"
        f"{ann_stat.st_mtime_ns if ann_stat else 0}:{ann_stat.st_size if ann_stat else 0}"
    )


def _persist_codebook(
    paths: ProjectPaths,
    codebook: Codebook,
    segments_by_id: dict[str, Segment] | None = None,
) -> None:
    cb_path = codebook_file_path(paths, codebook.project_name)
    save_codebook(codebook, cb_path, segments_by_id=segments_by_id)
    st.session_state["s3_codebook"] = codebook
    st.session_state["s3_loaded_disk_sig"] = _project_disk_sig(paths, codebook.project_name)


def _persist_annotations(paths: ProjectPaths, store: ManualAnnotationStore) -> None:
    ann_path = annotations_file_path(paths, store.project_name)
    save_manual_annotations(store, ann_path)
    st.session_state["s3_annotations"] = store
    st.session_state["s3_loaded_disk_sig"] = _project_disk_sig(paths, store.project_name)


def _replace_code_in_codebook(codebook: Codebook, updated_code: Code) -> Codebook:
    new_codes = [updated_code if c.id == updated_code.id else c for c in codebook.codes]
    return codebook.model_copy(update={"codes": new_codes})


def _set_active_code(code_id: str | None) -> None:
    st.session_state["s3_active_code_id"] = code_id
    st.session_state.pop("s3_code_list_radio", None)
    st.session_state.pop("s3_hits_code_select", None)


def _render_stage2_banner(selection: Stage2Selection) -> None:
    c1, c2, c3 = st.columns([2, 3, 1])
    c1.metric("目前方法論（②）", selection.method_card_name)
    fw_display = (
        "、".join(selection.framework_card_names)
        if selection.framework_card_names
        else "無（純歸納起點）"
    )
    c2.metric("目前理論框架（②）", fw_display)
    c3.metric("② 選擇模式", "引導模式" if selection.mode == "guided" else "專家模式")


def _render_framework_import_section(
    paths: ProjectPaths,
    codebook: Codebook,
    selection: Stage2Selection,
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
) -> None:
    if not selection.framework_card_ids:
        return

    repo = CardRepository(custom_cards_dir=paths.cards_dir)
    loaded_cards: list[FrameworkCard] = []
    missing_ids: list[str] = []
    for fid in selection.framework_card_ids:
        try:
            loaded_cards.append(repo.get_framework_card(fid))
        except KeyError:
            missing_ids.append(fid)

    if missing_ids:
        st.warning(f"找不到下列框架卡：{', '.join(missing_ids)}，無法帶入其概念。")
    if not loaded_cards:
        return

    existing_origins = {c.origin for c in codebook.codes}
    existing_ids = {c.id for c in codebook.codes}
    drafts = draft_codes_from_framework_cards(loaded_cards, existing_ids=existing_ids)

    pending_count = sum(1 for d in drafts if d.origin not in existing_origins)
    label = (
        f"演繹起點：從所選框架卡帶入初始代碼（尚有 {pending_count} 個概念待帶入）"
        if pending_count > 0
        else "演繹起點：所選框架卡的概念皆已帶入（可展開檢視）"
    )

    with st.expander(label, expanded=(len(codebook.codes) == 0 and pending_count > 0)):
        st.caption(
            "只帶入概念名稱與定義作為代碼起點。要用哪些字詞比對，由你自己決定並建立規則。"
        )
        selected_drafts: list[Code] = []
        for idx, draft in enumerate(drafts):
            already_exists = draft.origin in existing_origins
            checked = st.checkbox(
                f"{draft.name}（`{draft.id}`）" + (" — 已存在於編碼簿" if already_exists else ""),
                value=not already_exists,
                disabled=already_exists,
                key=f"s3_fw_import_chk_{codebook.project_name}_{idx}_{draft.origin}",
            )
            if draft.definition:
                st.caption(f"定義：{draft.definition}")
            if checked and not already_exists:
                selected_drafts.append(draft)

        import_reason = st.text_input(
            "帶入理由（專家模式選填）",
            placeholder="例：以布迪厄實踐理論核心概念作為演繹編碼起點。",
            key="s3_fw_import_reason",
        )
        if st.button(
            f"確認帶入所選 {len(selected_drafts)} 個初始代碼",
            type="primary",
            disabled=len(selected_drafts) == 0,
            key="s3_fw_import_confirm_btn",
        ):
            new_codes = list(codebook.codes)
            imported_ids: list[str] = []
            for d in selected_drafts:
                with_hist = create_code_with_history(
                    d,
                    reason=import_reason or "從 ② 所選框架卡帶入演繹初始代碼",
                    action="imported_from_framework",
                )
                new_codes.append(with_hist)
                imported_ids.append(with_hist.id)

            updated_cb = codebook.model_copy(update={"codes": new_codes})
            try:
                _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
            except CodebookValidationError as exc:
                st.error(str(exc))
                return

            logger.log_framework_concepts_imported(
                project_name=updated_cb.project_name,
                framework_card_ids=list(selection.framework_card_ids),
                imported_code_ids=imported_ids,
                reason=import_reason,
            )
            if imported_ids:
                _set_active_code(imported_ids[0])
            st.success(f"已帶入 {len(imported_ids)} 個框架初始代碼並存檔！")
            st.rerun()


def _render_rule_editor(
    paths: ProjectPaths,
    codebook: Codebook,
    code: Code,
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
) -> None:
    st.subheader("規則積木與正規表達式（Regex）")
    st.caption(
        "積木會編譯成正規表達式並自動產生白話說明；專家可展開任意規則直接編輯 regex 原文（標記為 raw）。"
    )

    if not code.rules:
        st.info("此代碼目前尚未設定任何規則積木。可於下方新增規則。")
    else:
        for idx, rule in enumerate(code.rules):
            val_res = validate_rule(rule)
            status_tag = "啟用" if rule.enabled else "停用"
            raw_badge = " [RAW]" if rule.is_raw else ""
            header_title = f"規則 #{idx + 1}（{status_tag}{raw_badge}）：{val_res.explanation}"

            with st.container(border=True):
                top_l, top_r1, top_r2 = st.columns([5, 1.3, 1])
                top_l.markdown(f"**{header_title}**")
                top_l.caption(f"詞形正規化：{explain_normalization(rule.normalization)}")

                if val_res.valid:
                    top_l.code(val_res.pattern, language="text")
                else:
                    top_l.error(f"規則無效：{val_res.error}")

                toggle_label = "停用" if rule.enabled else "啟用"
                if top_r1.button(
                    toggle_label,
                    key=f"s3_rule_toggle_{code.id}_{rule.id}",
                ):
                    new_rules = [
                        r.model_copy(update={"enabled": not r.enabled}) if r.id == rule.id else r
                        for r in code.rules
                    ]
                    candidate = code.model_copy(update={"rules": new_rules})
                    updated_code, diffs = update_code_with_history(
                        code, candidate, reason=f"{toggle_label}規則 {rule.id}"
                    )
                    updated_cb = _replace_code_in_codebook(codebook, updated_code)
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason=f"{toggle_label}規則 {rule.id}",
                            action="code_rules_updated",
                        )
                    st.rerun()

                if top_r2.button("刪除", key=f"s3_rule_del_{code.id}_{rule.id}"):
                    new_rules = [r for r in code.rules if r.id != rule.id]
                    candidate = code.model_copy(update={"rules": new_rules})
                    updated_code, diffs = update_code_with_history(
                        code, candidate, reason=f"刪除規則 {rule.id}"
                    )
                    updated_cb = _replace_code_in_codebook(codebook, updated_code)
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason=f"刪除規則 {rule.id}",
                            action="code_rules_updated",
                        )
                    st.rerun()

                # 專家展開直接編輯 regex 原文
                with st.expander("展開並手動編輯 Regex 原文（將標記為 raw）", expanded=False):
                    initial_pat = (
                        rule.raw_pattern
                        if (rule.is_raw and rule.raw_pattern is not None)
                        else val_res.pattern
                    )
                    edited_pat = st.text_input(
                        "Regex 原文",
                        value=initial_pat,
                        key=f"s3_raw_regex_input_{code.id}_{rule.id}",
                    )
                    raw_reason = st.text_input(
                        "修改理由（選填）",
                        key=f"s3_raw_regex_reason_{code.id}_{rule.id}",
                    )
                    if st.button(
                        "套用手動編輯 Regex",
                        key=f"s3_raw_regex_apply_{code.id}_{rule.id}",
                    ):
                        raw_rule = make_raw_rule_from_edit(rule, edited_pat)
                        raw_check = validate_rule(raw_rule)
                        if not raw_check.valid:
                            st.error(f"Regex 語法錯誤，未儲存：{raw_check.error}")
                        else:
                            new_rules = [
                                raw_rule if r.id == rule.id else r for r in code.rules
                            ]
                            candidate = code.model_copy(update={"rules": new_rules})
                            updated_code, diffs = update_code_with_history(
                                code, candidate, reason=raw_reason
                            )
                            updated_cb = _replace_code_in_codebook(codebook, updated_code)
                            _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                            if diffs:
                                logger.log_code_updated(
                                    project_name=updated_cb.project_name,
                                    code_id=updated_code.id,
                                    code_name=updated_code.name,
                                    diffs=diffs,
                                    reason=raw_reason,
                                    action="code_rules_updated",
                                )
                            st.success("已更新為手動編輯（raw）規則！")
                            st.rerun()

    # 新增規則積木表單
    with st.expander("＋ 新增規則積木", expanded=(len(code.rules) == 0)):
        kind_options = {
            "any_of": "包含任一詞（例：喘息｜喘口氣）",
            "co_occur": "兩組詞在 N 字以內同時出現（例：喘息 ＋ 20 字內 長照／長輩）",
            "exclude": "獨立排除規則（前後 N 字內出現某些詞就不算）",
            "raw": "直接撰寫 Regex 原文（raw）",
        }
        kind = st.selectbox(
            "積木類型",
            options=list(kind_options.keys()),
            format_func=lambda k: kind_options[k],
            key=f"s3_new_rule_kind_{code.id}",
        )

        terms_in: list[str] = []
        co_terms_in: list[str] = []
        co_dist_in = 20
        excl_terms_in: list[str] = []
        excl_dist_in = 30
        raw_pat_in: str | None = None

        if kind == "any_of":
            raw_terms = st.text_input(
                "包含任一詞（以逗號、頓號或 ｜ 分隔）",
                placeholder="例：喘息、喘口氣、休息一下",
                key=f"s3_new_rule_terms_{code.id}",
            )
            terms_in = _split_terms(raw_terms)
            c_e1, c_e2 = st.columns([3, 1])
            raw_excl = c_e1.text_input(
                "（選填）同時排除詞：前後 N 字內出現以下詞就不算",
                placeholder="例：托育、寶寶",
                key=f"s3_new_rule_inline_excl_{code.id}",
            )
            excl_terms_in = _split_terms(raw_excl)
            excl_dist_in = int(
                c_e2.number_input(
                    "排除距離（字）",
                    min_value=0,
                    max_value=500,
                    value=30,
                    key=f"s3_new_rule_inline_excl_dist_{code.id}",
                )
            )
        elif kind == "co_occur":
            c_a, c_b, c_d = st.columns([2, 2, 1])
            terms_in = _split_terms(
                c_a.text_input(
                    "第一組詞（主詞，逗號／頓號分隔）",
                    placeholder="例：喘息",
                    key=f"s3_new_rule_co_a_{code.id}",
                )
            )
            co_terms_in = _split_terms(
                c_b.text_input(
                    "第二組詞（共現詞，逗號／頓號分隔）",
                    placeholder="例：長照、長輩",
                    key=f"s3_new_rule_co_b_{code.id}",
                )
            )
            co_dist_in = int(
                c_d.number_input(
                    "距離 N 字以內",
                    min_value=0,
                    max_value=500,
                    value=20,
                    key=f"s3_new_rule_co_dist_{code.id}",
                )
            )
            c_e1, c_e2 = st.columns([3, 1])
            excl_terms_in = _split_terms(
                c_e1.text_input(
                    "（選填）排除詞：前後 M 字內出現就不算",
                    placeholder="例：托育",
                    key=f"s3_new_rule_co_excl_{code.id}",
                )
            )
            excl_dist_in = int(
                c_e2.number_input(
                    "排除距離（字）",
                    min_value=0,
                    max_value=500,
                    value=30,
                    key=f"s3_new_rule_co_excl_dist_{code.id}",
                )
            )
        elif kind == "exclude":
            c_e1, c_e2 = st.columns([3, 1])
            excl_terms_in = _split_terms(
                c_e1.text_input(
                    "排除詞（前後 N 字內出現以下詞就不算）",
                    placeholder="例：托育、寶寶",
                    key=f"s3_new_rule_excl_only_{code.id}",
                )
            )
            excl_dist_in = int(
                c_e2.number_input(
                    "前後距離（字）",
                    min_value=0,
                    max_value=500,
                    value=30,
                    key=f"s3_new_rule_excl_only_dist_{code.id}",
                )
            )
        else:
            raw_pat_in = st.text_input(
                "Regex 原文（使用 regex 套件，含 timeout 防護）",
                placeholder="例：理所當然|想都沒想過",
                key=f"s3_new_rule_raw_pat_{code.id}",
            )

        n1, n2, n3, n4 = st.columns(4)
        opt_simp = n1.checkbox("繁簡轉換（OpenCC）", value=True, key=f"s3_opt_simp_{code.id}")
        opt_fw = n2.checkbox("全形／半形統一", value=True, key=f"s3_opt_fw_{code.id}")
        opt_rad = n3.checkbox("康熙部首異體", value=True, key=f"s3_opt_rad_{code.id}")
        opt_ci = n4.checkbox("忽略英文大小寫", value=True, key=f"s3_opt_ci_{code.id}")

        draft_rule = RuleSpec(
            kind=kind,  # type: ignore[arg-type]
            terms=terms_in,
            co_terms=co_terms_in,
            co_distance=co_dist_in,
            exclude_terms=excl_terms_in,
            exclude_distance=excl_dist_in,
            normalization=NormalizationOptions(
                convert_simplified=opt_simp,
                normalize_fullwidth=opt_fw,
                fix_radicals=opt_rad,
                case_insensitive=opt_ci,
            ),
            is_raw=(kind == "raw"),
            raw_pattern=raw_pat_in,
        )
        preview = validate_rule(draft_rule)
        st.markdown(f"**白話說明預覽**：{preview.explanation}")
        if preview.valid:
            st.code(preview.pattern, language="text")
        else:
            st.warning(f"規則尚未完成或語法無效：{preview.error}")

        rule_reason = st.text_input(
            "規則變更理由（專家模式選填）",
            key=f"s3_new_rule_reason_{code.id}",
        )
        if st.button(
            "新增此規則",
            type="primary",
            disabled=not preview.valid,
            key=f"s3_add_rule_btn_{code.id}",
        ):
            candidate = code.model_copy(update={"rules": [*code.rules, draft_rule]})
            updated_code, diffs = update_code_with_history(code, candidate, reason=rule_reason)
            updated_cb = _replace_code_in_codebook(codebook, updated_code)
            _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
            if diffs:
                logger.log_code_updated(
                    project_name=updated_cb.project_name,
                    code_id=updated_code.id,
                    code_name=updated_code.name,
                    diffs=diffs,
                    reason=rule_reason,
                    action="code_rules_updated",
                )
            st.success("已新增規則積木並存檔！")
            st.rerun()


def _render_examples_section(
    paths: ProjectPaths,
    codebook: Codebook,
    code: Code,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
) -> None:
    st.subheader("典型例子與邊界例子（引文須逐字存在於去識別化段落）")

    col_typ, col_bdr = st.columns(2)
    with col_typ:
        st.markdown("**典型例子**")
        if not code.typical_examples:
            st.caption("尚未新增典型例子。")
        for idx, ex in enumerate(code.typical_examples):
            with st.container(border=True):
                st.markdown(f"`{ex.segment_id}`：「{ex.quote}」")
                if ex.note:
                    st.caption(f"備註：{ex.note}")
                if st.button("移除", key=f"s3_rm_typ_{code.id}_{idx}"):
                    new_ex = [e for i, e in enumerate(code.typical_examples) if i != idx]
                    candidate = code.model_copy(update={"typical_examples": new_ex})
                    updated_code, diffs = update_code_with_history(code, candidate, reason="移除典型例子")
                    updated_cb = _replace_code_in_codebook(codebook, updated_code)
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason="移除典型例子",
                        )
                    st.rerun()

    with col_bdr:
        st.markdown("**邊界例子**")
        if not code.borderline_examples:
            st.caption("尚未新增邊界例子。")
        for idx, ex in enumerate(code.borderline_examples):
            with st.container(border=True):
                st.markdown(f"`{ex.segment_id}`：「{ex.quote}」")
                if ex.note:
                    st.caption(f"備註：{ex.note}")
                if st.button("移除", key=f"s3_rm_bdr_{code.id}_{idx}"):
                    new_ex = [e for i, e in enumerate(code.borderline_examples) if i != idx]
                    candidate = code.model_copy(update={"borderline_examples": new_ex})
                    updated_code, diffs = update_code_with_history(code, candidate, reason="移除邊界例子")
                    updated_cb = _replace_code_in_codebook(codebook, updated_code)
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                    if diffs:
                        logger.log_code_updated(
                            project_name=updated_cb.project_name,
                            code_id=updated_code.id,
                            code_name=updated_code.name,
                            diffs=diffs,
                            reason="移除邊界例子",
                        )
                    st.rerun()

    all_segments = [(doc, seg) for doc in selected_docs for seg in doc.segments]
    if not all_segments:
        st.info("請先勾選至少一份去識別化文件以從段落挑選例子。")
        return

    with st.expander("＋ 新增典型／邊界例子", expanded=False):
        seg_options = [seg.segment_id for _, seg in all_segments]
        seg_label_map = {
            seg.segment_id: f"[{doc.title}] #{seg.index + 1} ({seg.segment_id})：{seg.text[:36]}…"
            for doc, seg in all_segments
        }
        ex_kind = st.radio(
            "例子類型",
            options=["typical", "borderline"],
            format_func=lambda k: "典型例子" if k == "typical" else "邊界例子",
            horizontal=True,
            key=f"s3_add_ex_kind_{code.id}",
        )
        chosen_seg_id = st.selectbox(
            "來源段落（去識別化）",
            options=seg_options,
            format_func=lambda sid: seg_label_map[sid],
            key=f"s3_add_ex_seg_{code.id}",
        )
        chosen_seg = segments_by_id[chosen_seg_id]
        st.caption(f"段落原文：{chosen_seg.text}")
        quote_text = st.text_area(
            "逐字引文（必須完整存在於上方段落中）",
            value=chosen_seg.text,
            height=80,
            key=f"s3_add_ex_quote_{code.id}_{chosen_seg_id}",
        )
        ex_note = st.text_input(
            "備註說明（選填）",
            placeholder="例：說明為何此句為典型／邊界案例",
            key=f"s3_add_ex_note_{code.id}",
        )
        if st.button("驗證並新增例子", key=f"s3_add_ex_btn_{code.id}"):
            if not quote_text.strip():
                st.error("引文不可為空。")
                return
            example = CodeExample(
                segment_id=chosen_seg.segment_id,
                document_id=chosen_seg.document_id,
                quote=quote_text,
                note=ex_note.strip(),
            )
            err = validate_example_quote(example, segments_by_id)
            if err is not None:
                st.error(err)
                return
            if ex_kind == "typical":
                candidate = code.model_copy(
                    update={"typical_examples": [*code.typical_examples, example]}
                )
            else:
                candidate = code.model_copy(
                    update={"borderline_examples": [*code.borderline_examples, example]}
                )
            updated_code, diffs = update_code_with_history(code, candidate, reason="新增例子")
            updated_cb = _replace_code_in_codebook(codebook, updated_code)
            try:
                _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
            except CodebookValidationError as exc:
                st.error(str(exc))
                return
            if diffs:
                logger.log_code_updated(
                    project_name=updated_cb.project_name,
                    code_id=updated_code.id,
                    code_name=updated_code.name,
                    diffs=diffs,
                    reason="新增例子",
                )
            st.success("已驗證引文並新增例子！")
            st.rerun()


def _render_inclusion_keyword_rule_builder(
    paths: ProjectPaths,
    codebook: Codebook,
    code: Code,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    logger: DecisionLogger,
) -> None:
    """由納入條件的短詞建立 any_of 規則的確認流程（只在使用者按下按鈕後顯示，確認後才建立與存檔）。"""
    active_inc_key = f"s3_kw_inc_active_{code.id}"
    pending_inc_key = f"s3_kw_pending_inc_{code.id}"
    reset_key = f"s3_kw_reset_{code.id}"
    ta_key = f"s3_kw_terms_area_{code.id}"
    reason_key = f"s3_kw_rule_reason_{code.id}"

    if st.session_state.pop(reset_key, False):
        st.session_state.pop(ta_key, None)
        st.session_state.pop(active_inc_key, None)
        st.session_state.pop(reason_key, None)

    pending_inc: list[str] | None = st.session_state.pop(pending_inc_key, None)
    if pending_inc:
        st.session_state[active_inc_key] = True
        existing_lines = [
            line.strip()
            for line in str(st.session_state.get(ta_key, "")).splitlines()
            if line.strip()
        ]
        for kw in pending_inc:
            if kw not in existing_lines:
                existing_lines.append(kw)
        st.session_state[ta_key] = "\n".join(existing_lines)

    if not st.session_state.get(active_inc_key, False):
        return

    with st.container(border=True):
        st.markdown("**由納入條件的詞建立規則**")
        st.caption(
            "已帶入納入條件中的短關鍵詞，可自由編輯、刪減或新增"
            "（規則類型固定為「包含任一詞 any_of」，沿用預設詞形正規化）；"
            "未按下「建立規則」前不會自動建立或啟用規則。"
        )

        if ta_key not in st.session_state:
            st.session_state[ta_key] = ""
        terms_text = st.text_area(
            "要比對的詞（每行一個，可修改、可新增）",
            height=100,
            key=ta_key,
        )

        # 去空白、去重（保留輸入順序）
        preview_terms: list[str] = []
        seen_terms: set[str] = set()
        for raw_line in terms_text.splitlines():
            cleaned = raw_line.strip()
            if cleaned and cleaned not in seen_terms:
                seen_terms.add(cleaned)
                preview_terms.append(cleaned)

        draft_rule: RuleSpec | None = None
        can_create = False
        if preview_terms:
            draft_rule = build_keyword_rule(preview_terms)
            val_res = validate_rule(draft_rule)
            if val_res.valid:
                can_create = True
                preview_code = code.model_copy(update={"rules": [draft_rule]})
                preview_eval = evaluate_code_on_documents(preview_code, selected_docs)
                hit_count = len(preview_eval.rule_hits)
                total_segs = sum(len(doc.segments) for doc in selected_docs)
                st.markdown(
                    f"**規則預覽**：{val_res.explanation}  \n"
                    f"在目前所選文件上會命中 **{hit_count}** 段（共 {total_segs} 段；只預覽，不存檔）。"
                )
            else:
                st.warning(f"規則無效：{val_res.error}")
        else:
            st.caption("尚未輸入要比對的詞；每行輸入一個詞後即可預覽命中段數。")

        if reason_key not in st.session_state:
            st.session_state[reason_key] = "由納入條件的詞建立規則"
        kw_reason = st.text_input(
            "規則建立理由（專家模式可改寫）",
            key=reason_key,
        )

        if st.button(
            "建立規則",
            type="primary",
            disabled=not can_create,
            key=f"s3_kw_create_rule_btn_{code.id}",
        ):
            assert draft_rule is not None
            final_reason = kw_reason.strip() or "由納入條件的詞建立規則"
            candidate = code.model_copy(update={"rules": [*code.rules, draft_rule]})
            updated_code, diffs = update_code_with_history(code, candidate, reason=final_reason)
            updated_cb = _replace_code_in_codebook(codebook, updated_code)
            _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
            if diffs:
                logger.log_code_updated(
                    project_name=updated_cb.project_name,
                    code_id=updated_code.id,
                    code_name=updated_code.name,
                    diffs=diffs,
                    reason=final_reason,
                    action="code_rules_updated",
                )
            st.session_state[reset_key] = True
            st.success("已建立規則並存檔！")
            st.rerun()


def _render_tab_codebook_editor(
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
) -> None:
    left_col, right_col = st.columns([1.15, 2.35])
    ordered = ordered_codes_hierarchy(codebook.codes)
    codes_by_id = {c.id: c for c in codebook.codes}

    with left_col:
        st.subheader(f"代碼階層清單（共 {len(codebook.codes)} 個）")

        if ordered:
            st.caption("⚠ = 尚未設定規則，不會自動比對")
            code_ids = [c.id for c, _ in ordered]
            labels: dict[str, str] = {}
            for c, depth in ordered:
                prefix = ("　" * depth + "└─ ") if depth > 0 else ""
                ev = evaluations.get(c.id)
                final_cnt = len(ev.final_codings) if ev else 0
                origin_tag = "框架" if c.origin.startswith("framework:") else "歸納"
                warn_prefix = "⚠ " if not has_enabled_rules(c.rules) else ""
                labels[c.id] = (
                    f"{prefix}{warn_prefix}{c.name} [{origin_tag}｜{len(c.rules)}規則｜{final_cnt}筆]"
                )

            current_active = st.session_state.get("s3_active_code_id")
            if current_active not in code_ids:
                current_active = code_ids[0]
                st.session_state["s3_active_code_id"] = current_active

            chosen_id = st.radio(
                "選擇要檢視／編輯的代碼",
                options=code_ids,
                index=code_ids.index(current_active),
                format_func=lambda cid: labels[cid],
                key="s3_code_list_radio",
            )
            st.session_state["s3_active_code_id"] = chosen_id
        else:
            st.info("目前尚未建立任何代碼。可從上方框架卡帶入，或於下方手動新增代碼。")
            st.session_state["s3_active_code_id"] = None

        st.divider()
        with st.expander("＋ 新增代碼（歸納／手動）", expanded=(len(codebook.codes) == 0)):
            new_id = st.text_input(
                "代碼 ID（英數、底線或連字號）",
                placeholder="例：care_respite",
                key="s3_create_code_id",
            )
            new_name = st.text_input(
                "代碼名稱",
                placeholder="例：喘息需求",
                key="s3_create_code_name",
            )
            parent_options = [None, *[c.id for c, _ in ordered]]
            new_parent = st.selectbox(
                "上層代碼（選填）",
                options=parent_options,
                format_func=lambda pid: "（無，頂層代碼）"
                if pid is None
                else f"{codes_by_id[pid].name} ({pid})",
                key="s3_create_code_parent",
            )
            new_def = st.text_area(
                "定義（一兩句話）",
                height=70,
                key="s3_create_code_def",
            )
            new_inc = st.text_input("納入條件（選填）", key="s3_create_code_inc")
            new_exc = st.text_input("排除條件（選填）", key="s3_create_code_exc")
            create_reason = st.text_input(
                "新增理由（專家模式選填）",
                key="s3_create_code_reason",
            )

            if st.button("建立代碼", type="primary", key="s3_create_code_btn"):
                try:
                    raw_code = Code(
                        id=new_id.strip(),
                        name=new_name.strip(),
                        definition=new_def.strip(),
                        inclusion=new_inc.strip(),
                        exclusion=new_exc.strip(),
                        parent_id=new_parent,
                        origin="inductive",
                    )
                    new_code = create_code_with_history(raw_code, reason=create_reason)
                    updated_cb = codebook.model_copy(update={"codes": [*codebook.codes, new_code]})
                    # 觸發階層與唯一 ID 驗證
                    updated_cb = Codebook.model_validate(updated_cb.model_dump())
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
                except Exception as exc:
                    st.error(f"建立代碼失敗：{exc}")
                    return

                logger.log_code_created(
                    project_name=updated_cb.project_name,
                    code_id=new_code.id,
                    code_name=new_code.name,
                    origin=new_code.origin,
                    parent_id=new_code.parent_id,
                    reason=create_reason,
                )
                _set_active_code(new_code.id)
                st.success(f"已建立代碼「{new_code.name}」（{new_code.id}）！")
                st.rerun()

    with right_col:
        active_id = st.session_state.get("s3_active_code_id")
        if not active_id or active_id not in codes_by_id:
            st.info("請在左側選擇或新增一個代碼。")
            return

        code = codes_by_id[active_id]
        st.subheader(f"代碼卡：{code.name}（`{code.id}`）")
        st.caption(
            f"階層路徑：{code_hierarchy_path(code, codes_by_id)} ｜ 來源（origin）：`{code.origin}`"
        )

        inclusion_keywords = parse_inclusion_keywords(code.inclusion)
        if not has_enabled_rules(code.rules):
            st.warning(
                "⚠ 這個代碼還沒有啟用的規則，所以不會自動比對文本（目前 0 筆是正常的）。"
                "『納入／排除條件』只是寫給人看的說明，不會拿去比對；"
                "要自動找段落，請在下方『規則積木』新增規則，或直接在『命中與標記』頁籤手動標記段落。"
            )
            if inclusion_keywords:
                inc_c1, inc_c2 = st.columns([3.2, 1.3])
                inc_c1.info(
                    f"你在納入條件寫了：{'、'.join(inclusion_keywords)}。要把這些詞變成規則嗎？"
                )
                if inc_c2.button(
                    "用這些詞建立規則",
                    key=f"s3_inc_to_rule_btn_{code.id}",
                ):
                    st.session_state[f"s3_kw_pending_inc_{code.id}"] = inclusion_keywords
                    st.rerun()

        _render_inclusion_keyword_rule_builder(
            paths=paths,
            codebook=codebook,
            code=code,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            logger=logger,
        )

        # 代碼卡基本欄位表單（SPEC §3.2 步驟 3）
        forbidden_parents = {code.id} | descendant_code_ids(code.id, codebook.codes)
        allowed_parents = [None, *[c.id for c, _ in ordered if c.id not in forbidden_parents]]
        cur_parent_idx = allowed_parents.index(code.parent_id) if code.parent_id in allowed_parents else 0

        f_c1, f_c2 = st.columns(2)
        edit_name = f_c1.text_input(
            "名稱",
            value=code.name,
            key=f"s3_edit_name_{code.id}",
        )
        edit_parent = f_c2.selectbox(
            "上層代碼（階層）",
            options=allowed_parents,
            index=cur_parent_idx,
            format_func=lambda pid: "（無，頂層代碼）"
            if pid is None
            else f"{codes_by_id[pid].name} ({pid})",
            key=f"s3_edit_parent_{code.id}",
        )
        edit_def = st.text_area(
            "定義",
            value=code.definition,
            height=80,
            key=f"s3_edit_def_{code.id}",
        )
        inc_col, exc_col = st.columns(2)
        edit_inc = inc_col.text_area(
            "納入條件（什麼情況要編）",
            value=code.inclusion,
            height=80,
            key=f"s3_edit_inc_{code.id}",
        )
        edit_exc = exc_col.text_area(
            "排除條件（什麼情況不編）",
            value=code.exclusion,
            height=80,
            key=f"s3_edit_exc_{code.id}",
        )
        render_code_card_private_notice(edit_def, edit_inc, edit_exc)
        edit_reason = st.text_input(
            "修改理由（專家模式選填，會寫入代碼歷程與決策紀錄）",
            key=f"s3_edit_reason_{code.id}",
        )

        if st.button("儲存代碼卡欄位", type="primary", key=f"s3_save_code_btn_{code.id}"):
            try:
                candidate = Code(
                    id=code.id,
                    name=edit_name.strip(),
                    definition=edit_def.strip(),
                    inclusion=edit_inc.strip(),
                    exclusion=edit_exc.strip(),
                    typical_examples=code.typical_examples,
                    borderline_examples=code.borderline_examples,
                    parent_id=edit_parent,
                    origin=code.origin,
                    rules=code.rules,
                    history=code.history,
                )
                updated_code, diffs = update_code_with_history(
                    code, candidate, reason=edit_reason
                )
                if not diffs:
                    st.info("欄位內容未變動。")
                else:
                    updated_cb = _replace_code_in_codebook(codebook, updated_code)
                    updated_cb = Codebook.model_validate(updated_cb.model_dump())
                    _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)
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
        _render_rule_editor(paths, codebook, code, segments_by_id, logger)

        st.divider()
        _render_examples_section(paths, codebook, code, selected_docs, segments_by_id, logger)

        st.divider()
        with st.expander(f"建立與修改歷程（共 {len(code.history)} 筆）", expanded=False):
            if code.history:
                hist_rows = [
                    {
                        "時間 (UTC)": h.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "動作": h.action,
                        "內容差異": "；".join(d.summary for d in h.changes if d.summary),
                        "理由": h.reason,
                    }
                    for h in reversed(code.history)
                ]
                st.dataframe(pd.DataFrame(hist_rows), hide_index=True)
            else:
                st.caption("尚無歷程紀錄。")

        with st.expander("刪除代碼（需確認）", expanded=False):
            child_codes = [c for c in codebook.codes if c.parent_id == code.id]
            if child_codes:
                st.warning(
                    f"此代碼底下有 {len(child_codes)} 個子代碼（"
                    + "、".join(c.name for c in child_codes)
                    + "）；刪除後子代碼將自動改掛至上層或頂層。"
                )
            confirm_del = st.checkbox(
                f"我確認要刪除代碼「{code.name}」（{code.id}）",
                value=False,
                key=f"s3_del_confirm_chk_{code.id}",
            )
            del_reason = st.text_input(
                "刪除理由（專家模式選填）",
                key=f"s3_del_reason_{code.id}",
            )
            if st.button(
                "確認刪除此代碼",
                disabled=not confirm_del,
                key=f"s3_del_confirm_btn_{code.id}",
            ):
                remaining_codes: list[Code] = []
                for c in codebook.codes:
                    if c.id == code.id:
                        continue
                    if c.parent_id == code.id:
                        c = c.model_copy(update={"parent_id": code.parent_id})
                    remaining_codes.append(c)
                updated_cb = codebook.model_copy(update={"codes": remaining_codes})
                _persist_codebook(paths, updated_cb, segments_by_id=segments_by_id)

                cleaned_ann = remove_annotations_for_code(annotations, code.id)
                _persist_annotations(paths, cleaned_ann)
                remove_pinned_quotes_for_code(paths, updated_cb.project_name, code.id)

                logger.log_code_deleted(
                    project_name=updated_cb.project_name,
                    code_id=code.id,
                    code_name=code.name,
                    reason=del_reason,
                )
                _set_active_code(remaining_codes[0].id if remaining_codes else None)
                st.success(f"已刪除代碼「{code.name}」。")
                st.rerun()


def _render_tab_hits_and_annotations(
    paths: ProjectPaths,
    codebook: Codebook,
    annotations: ManualAnnotationStore,
    selected_docs: list[Document],
    evaluations: dict[str, CodeEvaluationResult],
) -> None:
    if not codebook.codes:
        st.info("請先在「代碼卡與規則積木」建立或帶入至少一個代碼。")
        return
    if not selected_docs:
        st.warning("請先在上方勾選至少一份去識別化文件。")
        return

    ordered = ordered_codes_hierarchy(codebook.codes)
    code_ids = [c.id for c, _ in ordered]
    codes_by_id = {c.id: c for c in codebook.codes}

    cur_id = st.session_state.get("s3_active_code_id")
    if cur_id not in code_ids:
        cur_id = code_ids[0]

    selected_code_id = st.selectbox(
        "檢視即時命中的代碼",
        options=code_ids,
        index=code_ids.index(cur_id),
        format_func=lambda cid: (
            f"{'⚠ ' if not has_enabled_rules(codes_by_id[cid].rules) else ''}"
            f"{codes_by_id[cid].name}（{cid}）"
        ),
        key="s3_hits_code_select",
    )
    selected_code = codes_by_id[selected_code_id]
    ev = evaluations[selected_code_id]

    if ev.rule_errors:
        for err in ev.rule_errors:
            st.error(f"規則執行錯誤（{err.error_type}｜{err.rule_id}）：{err.message}")

    if not has_enabled_rules(selected_code.rules):
        st.info(
            "⚠ 這個代碼目前還沒有啟用的規則，所以不會自動比對文本（規則命中 0 筆是正常的）。"
            "請回到「代碼卡與規則積木」新增或啟用規則，或直接在下方「全部段落人工標記」手動標記段落。"
        )

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("規則有效命中", len(ev.hits))
    m2.metric("漏抓（人工補標）", len(ev.missed))
    m3.metric("可能誤抓（已排除）", len(ev.false_positives))
    m4.metric("最終編碼總數", len(ev.final_codings))
    m5.metric(
        "來源（規則／人工／AI接受）",
        f"{ev.rule_source_count} ／ {ev.manual_source_count} ／ {ev.llm_accepted_source_count}",
    )

    # 各文件分布
    doc_dist_rows = [
        {
            "文件 ID": doc.document_id,
            "文件標題": doc.title,
            "段落總數": len(doc.segments),
            "規則有效命中數": ev.rule_hit_doc_distribution.get(doc.document_id, 0),
            "最終編碼數": ev.doc_distribution.get(doc.document_id, 0),
        }
        for doc in selected_docs
    ]
    with st.expander("各文件命中與編碼分布", expanded=True):
        st.dataframe(pd.DataFrame(doc_dist_rows), hide_index=True)

    sub_hits, sub_missed, sub_fp, sub_browse, sub_final = st.tabs(
        [
            f"命中清單（{len(ev.hits)}）",
            f"漏抓清單（{len(ev.missed)}）",
            f"可能誤抓（{len(ev.false_positives)}）",
            "全部段落人工標記",
            f"最終編碼結果（{len(ev.final_codings)}）",
        ]
    )

    with sub_hits:
        if not ev.hits:
            st.info("目前無規則有效命中段落。")
        for hit in ev.hits:
            with st.container(border=True):
                speaker_part = f"｜說話者：{hit.speaker}" if hit.speaker else ""
                st.caption(
                    f"文件：{hit.document_title}（`{hit.document_id}`）｜段落 #{hit.segment_index + 1} (`{hit.segment_id}`){speaker_part}"
                )
                st.markdown(highlight_segment_html(hit.text, hit.spans), unsafe_allow_html=True)
                span_summary = "、".join(
                    f"「{sp.matched_text}」[{sp.start}:{sp.end}]" for sp in hit.spans
                )
                st.caption(f"原文命中位置：{span_summary}")
                c_b1, c_b2 = st.columns([1.2, 4])
                if c_b1.button(
                    "標為「這是誤抓」",
                    key=f"s3_mark_fp_{selected_code_id}_{hit.segment_id}",
                ):
                    new_store = set_manual_annotation(
                        annotations,
                        code_id=selected_code_id,
                        document_id=hit.document_id,
                        segment_id=hit.segment_id,
                        label="false_positive",
                        note="於命中清單標記為誤抓",
                    )
                    _persist_annotations(paths, new_store)
                    st.rerun()

    with sub_missed:
        st.caption("您手動標記為「應該編這個代碼」，但目前規則尚未抓到的段落（可用來補強規則關鍵詞）。")
        if not ev.missed:
            st.info("目前沒有漏抓段落。")
        for item in ev.missed:
            with st.container(border=True):
                st.caption(
                    f"文件：{item.document_title}（`{item.document_id}`）｜段落 #{item.segment_index + 1} (`{item.segment_id}`)"
                )
                st.write(item.text)
                if item.manual_note:
                    st.caption(f"人工備註：{item.manual_note}")
                if st.button(
                    "取消人工標記",
                    key=f"s3_clear_missed_{selected_code_id}_{item.segment_id}",
                ):
                    new_store = set_manual_annotation(
                        annotations,
                        code_id=selected_code_id,
                        document_id=item.document_id,
                        segment_id=item.segment_id,
                        label=None,
                    )
                    _persist_annotations(paths, new_store)
                    st.rerun()

    with sub_fp:
        st.caption("規則有抓到、但您已手動標記為「這是誤抓」的段落（已自最終編碼結果排除）。")
        if not ev.false_positives:
            st.info("目前沒有標記為誤抓的段落。")
        for item in ev.false_positives:
            with st.container(border=True):
                st.caption(
                    f"文件：{item.document_title}（`{item.document_id}`）｜段落 #{item.segment_index + 1} (`{item.segment_id}`)"
                )
                st.markdown(highlight_segment_html(item.text, item.spans), unsafe_allow_html=True)
                if item.manual_note:
                    st.caption(f"備註：{item.manual_note}")
                if st.button(
                    "取消誤抓標記（恢復命中）",
                    key=f"s3_undo_fp_{selected_code_id}_{item.segment_id}",
                ):
                    new_store = set_manual_annotation(
                        annotations,
                        code_id=selected_code_id,
                        document_id=item.document_id,
                        segment_id=item.segment_id,
                        label=None,
                    )
                    _persist_annotations(paths, new_store)
                    st.rerun()

    with sub_browse:
        st.caption("可對任意去識別化段落手動標記「應該編這個代碼」或「這是誤抓」，人工標記與規則命中分開儲存。")
        f1, f2 = st.columns([1.5, 2.5])
        doc_filter = f1.selectbox(
            "篩選文件",
            options=["__ALL__", *[d.document_id for d in selected_docs]],
            format_func=lambda did: "全部納入文件"
            if did == "__ALL__"
            else next((d.title for d in selected_docs if d.document_id == did), did),
            key="s3_browse_doc_filter",
        )
        search_q = f2.text_input(
            "關鍵字篩選段落（選填）",
            key="s3_browse_search_q",
        ).strip()

        ann_map = {
            a.segment_id: a
            for a in annotations.annotations
            if a.code_id == selected_code_id
        }
        rule_hit_ids = {h.segment_id for h in ev.rule_hits}

        shown = 0
        for doc in selected_docs:
            if doc_filter != "__ALL__" and doc.document_id != doc_filter:
                continue
            for seg in doc.segments:
                if search_q and search_q not in seg.text:
                    continue
                shown += 1
                ann = ann_map.get(seg.segment_id)
                in_rule = seg.segment_id in rule_hit_ids

                status_bits: list[str] = []
                if in_rule:
                    status_bits.append("規則命中")
                if ann is not None:
                    status_bits.append(
                        "人工標記：應該編此代碼" if ann.label == "should_code" else "人工標記：這是誤抓"
                    )
                status_text = " ｜ ".join(status_bits) if status_bits else "未編碼"

                with st.container(border=True):
                    st.caption(
                        f"[{doc.title}] 段落 #{seg.index + 1} (`{seg.segment_id}`) — 狀態：{status_text}"
                    )
                    st.write(seg.text)
                    b1, b2, b3 = st.columns([1.3, 1.1, 1.1])
                    if b1.button(
                        "應該編這個代碼",
                        key=f"s3_ann_pos_{selected_code_id}_{seg.segment_id}",
                    ):
                        new_store = set_manual_annotation(
                            annotations,
                            code_id=selected_code_id,
                            document_id=doc.document_id,
                            segment_id=seg.segment_id,
                            label="should_code",
                        )
                        _persist_annotations(paths, new_store)
                        st.rerun()
                    if b2.button(
                        "這是誤抓",
                        key=f"s3_ann_fp_{selected_code_id}_{seg.segment_id}",
                    ):
                        new_store = set_manual_annotation(
                            annotations,
                            code_id=selected_code_id,
                            document_id=doc.document_id,
                            segment_id=seg.segment_id,
                            label="false_positive",
                        )
                        _persist_annotations(paths, new_store)
                        st.rerun()
                    if b3.button(
                        "清除標記",
                        disabled=(ann is None),
                        key=f"s3_ann_clr_{selected_code_id}_{seg.segment_id}",
                    ):
                        new_store = set_manual_annotation(
                            annotations,
                            code_id=selected_code_id,
                            document_id=doc.document_id,
                            segment_id=seg.segment_id,
                            label=None,
                        )
                        _persist_annotations(paths, new_store)
                        st.rerun()
        if shown == 0:
            st.info("沒有符合篩選條件的段落。")

    with sub_final:
        st.caption("最終編碼結果 ＝ 規則命中 − 誤抓 ＋ 人工標記，保留每一筆編碼的來源（`rule` / `manual` / `llm_accepted`）。")
        if not ev.final_codings:
            st.info("目前此代碼尚無任何最終編碼段落。")
        else:
            final_rows = [
                {
                    "文件": f"{item.document_title} ({item.document_id})",
                    "段落": f"#{item.segment_index + 1} ({item.segment_id})",
                    "說話者": item.speaker or "",
                    "來源": item.source,
                    "人工亦標記": "是" if item.manual_confirmed else "",
                    "命中引句": "／".join(sp.matched_text for sp in item.spans),
                    "段落內容": item.text,
                }
                for item in ev.final_codings
            ]
            st.dataframe(pd.DataFrame(final_rows), hide_index=True)


def _render_tab_export_import(
    paths: ProjectPaths,
    codebook: Codebook,
    selected_docs: list[Document],
    segments_by_id: dict[str, Segment],
    evaluations: dict[str, CodeEvaluationResult],
    logger: DecisionLogger,
) -> None:
    st.subheader("匯出編碼簿（Excel / YAML / Markdown / REFI-QDA）")
    st.warning(DEIDENTIFIED_SHARE_REMINDER)

    export_reason = st.text_input(
        "匯出理由（專家模式選填，將寫入決策紀錄）",
        placeholder="例：送交指導教授審閱第一版編碼簿。",
        key="s3_export_reason",
    )

    slug = safe_project_slug(codebook.project_name)
    doc_ids = [d.document_id for d in selected_docs]

    excel_bytes = export_codebook_excel(
        codebook,
        evaluations=evaluations,
        documents=selected_docs,
    )
    yaml_text = export_codebook_yaml(codebook)
    md_text = export_codebook_markdown(codebook, evaluations=evaluations)
    qdc_text = export_codebook_qdc(codebook)

    def _log_export(fmt: str) -> None:
        logger.log_codebook_exported(
            project_name=codebook.project_name,
            export_format=fmt,
            code_count=len(codebook.codes),
            document_ids=doc_ids,
            reason=export_reason,
        )

    c1, c2, c3, c4 = st.columns(4)
    c1.download_button(
        "下載 Excel 編碼簿 (.xlsx)",
        data=excel_bytes,
        file_name=f"{slug}_codebook.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        on_click=_log_export,
        args=("excel",),
        key="s3_dl_excel",
    )
    c1.caption("含「編碼簿」與「編碼結果統計」兩個工作表，適合給老師、口委審閱。")

    c2.download_button(
        "下載 YAML 編碼簿 (.yaml)",
        data=yaml_text.encode("utf-8"),
        file_name=f"{slug}_codebook.yaml",
        mime="application/x-yaml; charset=utf-8",
        on_click=_log_export,
        args=("yaml",),
        key="s3_dl_yaml",
    )
    c2.caption("含 schema 版本號，可重新匯入本系統或進行版本控制。")

    c3.download_button(
        "下載 Markdown 編碼簿 (.md)",
        data=md_text.encode("utf-8"),
        file_name=f"{slug}_codebook.md",
        mime="text/markdown; charset=utf-8",
        on_click=_log_export,
        args=("markdown",),
        key="s3_dl_markdown",
    )
    c3.caption("可直接貼入論文附錄，含定義、條件、例子、規則與歷程。")

    c4.download_button(
        "下載 REFI-QDA 編碼簿 (.qdc)",
        data=qdc_text.encode("utf-8"),
        file_name=f"{slug}_codebook.qdc",
        mime="application/xml; charset=utf-8",
        on_click=_log_export,
        args=("refi_qda",),
        key="s3_dl_qdc",
    )
    c4.caption("REFI-QDA 標準 XML，可匯入 NVivo、ATLAS.ti、MAXQDA（GUID 固定可重現）。")

    with st.expander("預覽 Markdown 匯出內容", expanded=False):
        st.markdown(md_text)

    st.divider()
    st.subheader("匯出研究決策紀錄（給論文方法章節與審計軌跡用）")
    d_c1, d_c2 = st.columns(2)
    d_c1.download_button(
        "下載決策紀錄 Excel (.xlsx)",
        data=logger.export_excel(),
        file_name=f"{slug}_decision_log.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key="s3_dl_decision_log_excel",
    )
    d_c1.caption("表格形式整理全程所有選擇、修訂與理由，方便篩選與附於論文附錄。")
    d_c2.download_button(
        "下載決策紀錄 Markdown (.md)",
        data=logger.export_markdown().encode("utf-8"),
        file_name=f"{slug}_decision_log.md",
        mime="text/markdown; charset=utf-8",
        key="s3_dl_decision_log_md",
    )
    d_c2.caption("可直接貼進論文方法章節或研究備忘錄。")

    st.divider()
    st.subheader("重新匯入 YAML 編碼簿")
    uploaded_yaml = st.file_uploader(
        "選擇先前匯出的編碼簿 .yaml 檔",
        type=["yaml", "yml"],
        key="s3_import_yaml_uploader",
    )
    if uploaded_yaml is not None:
        try:
            imported_cb = parse_codebook_yaml(uploaded_yaml.getvalue())
            st.success(
                f"解析成功：專案「{imported_cb.project_name}」，共 {len(imported_cb.codes)} 個代碼（schema v{imported_cb.schema_version}）。"
            )
            if st.button("覆寫目前專案編碼簿並儲存", key="s3_import_yaml_apply_btn"):
                merged = imported_cb.model_copy(
                    update={
                        "project_name": codebook.project_name,
                        "selected_document_ids": doc_ids,
                    }
                )
                try:
                    _persist_codebook(paths, merged, segments_by_id=segments_by_id)
                except CodebookValidationError as exc:
                    st.error(str(exc))
                    return
                st.success("已匯入編碼簿並存檔！")
                st.rerun()
        except CodebookLoadError as exc:
            st.error(f"匯入失敗：{exc}")


def render_stage_3(paths: ProjectPaths) -> None:
    """渲染 ③ 建立編碼表（M4 引導模式精靈 ＋ 專家模式 ＋ 匯出編碼簿／REFI-QDA／決策紀錄）。"""
    logger = DecisionLogger(paths.decision_log_path)

    hdr_l, hdr_r = st.columns([4.2, 1.2])
    with hdr_l:
        st.title("③ 建立編碼表")
        st.caption(
            "支援「引導模式」（6 步驟精靈：起點、抽樣試編、代碼卡、規則、決策點、一致性檢核）與「專家模式」自由編輯；"
            "匯出支援 Excel／YAML／Markdown／REFI-QDA (.qdc) 與決策紀錄。"
        )
    with hdr_r:
        quick_cb = st.session_state.get("s3_codebook")
        quick_proj = (
            quick_cb.project_name
            if isinstance(quick_cb, Codebook)
            else (st.session_state.get("s3_project_name") or "default")
        )
        render_quick_journal_popover(
            paths=paths,
            project_name=quick_proj,
            current_stage=STAGE_3_CODEBOOK,
            active_code_id=st.session_state.get("s3_active_code_id"),
            available_codes=quick_cb.codes if isinstance(quick_cb, Codebook) else [],
            logger=logger,
            key_prefix="s3_quick_journal",
        )

    project_state = load_project_state(paths.project_state_path)
    selection = project_state.stage2_selection
    deid_docs_pairs = list_deidentified_documents(paths.processed_dir)
    deid_docs = [doc for _, doc in deid_docs_pairs]

    # 頁面上方顯示 ② 選擇的方法論與框架（若已完成 ②）
    if selection is not None:
        _render_stage2_banner(selection)
    else:
        st.warning(
            "尚未完成「② 選定方法與理論」：目前找不到 `data/project_state.json` 的方法論與框架選擇。"
            "請先前往「② 選定方法與理論」完成選定並確認。"
        )

    if not deid_docs:
        st.warning(
            "尚未找到任何已確認的去識別化文件：③ 只能使用 ① 確認後輸出於 `data/processed/` 的去識別化文件。"
            "請先前往「① 匯入與去識別化」完成審核並確認輸出。"
        )

    if selection is None or not deid_docs:
        return

    st.divider()

    # 模式切換：若 ② 選擇的 mode 是 guided，預設引導模式；否則預設專家模式
    default_mode = "引導模式" if selection.mode == "guided" else "專家模式"
    mode_init_sig = f"{paths.base_dir}:{selection.mode}"
    if st.session_state.get("s3_mode_init_sig") != mode_init_sig:
        st.session_state["s3_last_ui_mode"] = default_mode
        st.session_state["s3_mode_radio"] = default_mode
        st.session_state["s3_mode_init_sig"] = mode_init_sig
    elif "s3_mode_radio" not in st.session_state:
        st.session_state["s3_mode_radio"] = st.session_state.get("s3_last_ui_mode", default_mode)

    ui_mode = st.radio(
        "③ 操作模式切換",
        options=["引導模式", "專家模式"],
        horizontal=True,
        key="s3_mode_radio",
    )
    st.session_state["s3_last_ui_mode"] = ui_mode

    # 專案與納入文件選擇
    existing_projects = list_codebook_projects(paths)
    default_proj = st.session_state.get("s3_project_name") or (
        existing_projects[0] if existing_projects else "default"
    )

    p_col, d_col = st.columns([1.2, 2.8])
    project_name = p_col.text_input(
        "編碼簿專案名稱（存於 data/codebook/<專案>/codebook.yaml）",
        value=default_proj,
        key="s3_project_name_input",
    ).strip() or "default"

    all_doc_ids = [d.document_id for d in deid_docs]
    doc_by_id = {d.document_id: d for d in deid_docs}

    project_key = f"{paths.base_dir}:{project_name}"
    disk_sig = _project_disk_sig(paths, project_name)
    project_changed = st.session_state.get("s3_loaded_project_key") != project_key
    if (
        project_changed
        or st.session_state.get("s3_loaded_disk_sig") != disk_sig
        or "s3_codebook" not in st.session_state
    ):
        try:
            cb, ann_store = _load_or_init_codebook(paths, project_name, selection, all_doc_ids)
        except Exception as exc:
            st.error(f"讀取編碼簿失敗：{exc}")
            return
        st.session_state["s3_codebook"] = cb
        st.session_state["s3_annotations"] = ann_store
        st.session_state["s3_loaded_project_key"] = project_key
        st.session_state["s3_loaded_disk_sig"] = disk_sig
        st.session_state["s3_project_name"] = project_name
        cur_active = st.session_state.get("s3_active_code_id")
        valid_ids = {c.id for c in cb.codes}
        if project_changed or cur_active not in valid_ids:
            st.session_state["s3_active_code_id"] = cb.codes[0].id if cb.codes else None

    codebook: Codebook = st.session_state["s3_codebook"]
    annotations: ManualAnnotationStore = st.session_state["s3_annotations"]

    # 確保預設已選文件都在現有去識別化清單中
    default_selected = [did for did in codebook.selected_document_ids if did in doc_by_id]
    if not default_selected:
        default_selected = list(all_doc_ids)

    selected_doc_ids = d_col.multiselect(
        "納入分析的去識別化文件（可多選）",
        options=all_doc_ids,
        default=default_selected,
        format_func=lambda did: f"{doc_by_id[did].title}（{did}｜{len(doc_by_id[did].segments)} 段）",
        key=f"s3_selected_docs_{safe_project_slug(project_name)}",
    )
    if selected_doc_ids != codebook.selected_document_ids:
        codebook = codebook.model_copy(update={"selected_document_ids": list(selected_doc_ids)})
        st.session_state["s3_codebook"] = codebook

    selected_docs = [doc_by_id[did] for did in selected_doc_ids if did in doc_by_id]
    segments_by_id = build_segments_index(selected_docs)

    # 即時評估所有代碼在所選文件上的命中與人工標記
    evaluations = evaluate_codebook_on_documents(codebook, selected_docs, annotations)

    if ui_mode == "引導模式":
        st.divider()
        render_stage_3_guided(
            paths=paths,
            codebook=codebook,
            annotations=annotations,
            selection=selection,
            selected_docs=selected_docs,
            segments_by_id=segments_by_id,
            evaluations=evaluations,
            logger=logger,
            persist_codebook_fn=_persist_codebook,
            persist_annotations_fn=_persist_annotations,
            replace_code_fn=_replace_code_in_codebook,
            render_rule_editor_fn=_render_rule_editor,
            render_hits_tab_fn=_render_tab_hits_and_annotations,
            render_export_tab_fn=_render_tab_export_import,
        )
        return

    # ── 專家模式（沿用 M3 既有介面與功能） ───────────────────────────────
    _render_framework_import_section(paths, codebook, selection, segments_by_id, logger)

    tab_edit, tab_hits, tab_export = st.tabs(
        [
            "代碼卡與規則積木",
            "即時命中與人工標記",
            "匯出與匯入編碼簿",
        ]
    )

    with tab_edit:
        _render_tab_codebook_editor(
            paths, codebook, annotations, selected_docs, segments_by_id, evaluations, logger
        )

    with tab_hits:
        _render_tab_hits_and_annotations(
            paths, codebook, annotations, selected_docs, evaluations
        )

    with tab_export:
        _render_tab_export_import(
            paths, codebook, selected_docs, segments_by_id, evaluations, logger
        )
