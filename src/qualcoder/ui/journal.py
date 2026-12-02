"""📓 研究日誌（反思日誌，M7）Streamlit 獨立頁面模組。

特色：
- 任何研究階段（含完全空白專案）都能使用。
- 支援私人筆記（##### 與全形 ＃＃＃＃＃）即時雙段預覽與一鍵插入分隔線。
- 預設不送給 AI，沒有任何 AI 功能會讀取日誌。
- 可依標籤、關卡、日期範圍與關鍵字篩選，並支援編輯、刪除與 Markdown／Word 匯出（預設不含私人筆記）。
- 可針對決策紀錄中的重大事件（合併代碼、決策點、接受 AI 候選等）一鍵「為這個決定寫反思」。
"""

from __future__ import annotations

from datetime import date

import streamlit as st

from qualcoder.codebook.storage import (
    codebook_file_path,
    list_codebook_projects,
    load_codebook,
    safe_project_slug,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.journal import (
    DEFAULT_JOURNAL_TAGS,
    JOURNAL_STAGE_OPTIONS,
    NOTABLE_DECISION_ACTIONS,
    create_journal_entry,
    create_journal_entry_from_decision,
    delete_journal_entry,
    export_journal_docx,
    export_journal_markdown,
    filter_journal_entries,
    format_decision_reflection_summary,
    list_notable_decisions_for_reflection,
    load_journal_entries,
    update_journal_entry,
)
from qualcoder.privacy import has_private_section, render_private_preview_html
from qualcoder.ui.privacy_ui import render_private_note_controls


def _available_journal_projects(paths: ProjectPaths) -> list[str]:
    names: list[str] = list(list_codebook_projects(paths))
    if paths.journal_dir.exists():
        for child in sorted(paths.journal_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "entries.jsonl").exists() and child.name not in names:
                names.append(child.name)
    if "default" not in names:
        names.insert(0, "default")
    return names


def _load_project_codes(paths: ProjectPaths, project_name: str) -> dict[str, str]:
    cb_path = codebook_file_path(paths, project_name)
    if not cb_path.exists():
        return {}
    try:
        cb = load_codebook(cb_path)
        return {c.id: c.name for c in cb.codes}
    except Exception:
        return {}


def _parse_csv_tokens(raw: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.replace("，", ",").replace("、", ",").split(","):
        s = part.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def render_journal_page(paths: ProjectPaths) -> None:
    """渲染側邊欄「📓 研究日誌」頁面（任何階段與空白專案皆可使用）。"""
    st.title("📓 研究日誌（反思日誌）")
    st.caption(
        "記錄研究歷程中的方法決策、對資料的感受、理論靈感與指導教授討論；"
        "僅存於本機 `data/journal/<專案>/entries.jsonl`，**預設絕不送給 AI，沒有任何 AI 功能讀取日誌**。"
    )

    logger = DecisionLogger(paths.decision_log_path)
    projects = _available_journal_projects(paths)
    project_name = st.selectbox("選擇專案", options=projects, index=0, key="journal_project_select")
    proj_slug = safe_project_slug(project_name)
    code_map = _load_project_codes(paths, project_name)
    entries = load_journal_entries(paths, project_name, newest_first=True)

    m1, m2, m3 = st.columns(3)
    m1.metric("累計日誌條目", len(entries))
    m2.metric("納入審計報告筆數", sum(1 for e in entries if e.include_in_audit))
    m3.metric("含私人筆記條目", sum(1 for e in entries if has_private_section(e.content)))

    tab_write, tab_browse, tab_decisions = st.tabs(
        ["✍️ 撰寫新日誌", "📚 瀏覽、篩選與匯出", "🔗 從決策紀錄寫反思"]
    )

    # ── Tab 1：撰寫新日誌 ────────────────────────────────────────────────────
    with tab_write:
        st.subheader("撰寫一筆新的研究反思日誌")
        w_title = st.text_input(
            "標題",
            placeholder="例：第 2 輪試編後決定拆分「文化資本」的思考",
            key=f"journal_new_title_{proj_slug}",
        )
        c1, c2 = st.columns(2)
        w_stage = c1.selectbox(
            "對應研究關卡",
            options=list(JOURNAL_STAGE_OPTIONS),
            index=0,
            key=f"journal_new_stage_{proj_slug}",
        )
        w_tags = c2.multiselect(
            "標籤（可複選）",
            options=list(DEFAULT_JOURNAL_TAGS),
            default=["方法決策"],
            key=f"journal_new_tags_{proj_slug}",
        )
        w_custom_tags = st.text_input(
            "自訂額外標籤（選填，以逗號分隔）",
            placeholder="例：田野觀察, 自我立場",
            key=f"journal_new_custom_tags_{proj_slug}",
        )

        l1, l2 = st.columns(2)
        if code_map:
            w_linked_codes = l1.multiselect(
                "連結代碼（選填）",
                options=list(code_map.keys()),
                format_func=lambda cid: f"{code_map[cid]} ({cid})",
                key=f"journal_new_codes_{proj_slug}",
            )
        else:
            raw_codes = l1.text_input(
                "連結代碼 ID（選填，以逗號分隔）",
                placeholder="例：habitus, capital_cultural",
                key=f"journal_new_codes_txt_{proj_slug}",
            )
            w_linked_codes = _parse_csv_tokens(raw_codes)
        w_linked_segs_raw = l2.text_input(
            "連結段落 ID（選填，以逗號分隔）",
            placeholder="例：doc_u1:seg_001",
            key=f"journal_new_segs_{proj_slug}",
        )

        content_key = f"journal_new_content_{proj_slug}"
        w_content = st.text_area(
            "日誌內容（在 ##### 之後寫的內容是私人筆記，AI 永遠看不到、預設不匯出且永不進審計報告）",
            height=180,
            placeholder="寫下您的觀察、猶豫、立場反思……\n\n#####\n這裡可以寫只給自己看的私人筆記",
            key=content_key,
        )
        render_private_note_controls(
            w_content,
            target_state_key=content_key,
            button_key=f"journal_new_insert_priv_{proj_slug}",
            show_empty_preview=True,
        )

        w_include_audit = st.checkbox(
            "納入審計軌跡報告（審計報告只會納入標題與公開區段，永遠不含 ##### 之後的私人筆記）",
            value=False,
            key=f"journal_new_audit_{proj_slug}",
        )

        if st.button("💾 儲存這筆研究日誌", type="primary", key=f"journal_new_save_btn_{proj_slug}"):
            if not w_title.strip():
                st.error("請先填寫日誌標題。")
            elif not w_content.strip():
                st.error("請先填寫日誌內容。")
            else:
                all_tags = [*w_tags, *_parse_csv_tokens(w_custom_tags)]
                seg_ids = _parse_csv_tokens(w_linked_segs_raw)
                created = create_journal_entry(
                    paths=paths,
                    project_name=project_name,
                    title=w_title.strip(),
                    content=w_content,
                    tags=all_tags,
                    stage=w_stage,
                    linked_code_ids=w_linked_codes,
                    linked_segment_ids=seg_ids,
                    include_in_audit=w_include_audit,
                    logger=logger,
                )
                st.success(f"已儲存研究日誌「{created.title}」（`{created.entry_id}`）！")
                st.rerun()

    # ── Tab 2：瀏覽、篩選、編輯與匯出 ────────────────────────────────────────
    with tab_browse:
        st.subheader("瀏覽、篩選與匯出研究日誌")

        all_used_tags = sorted({t for e in entries for t in e.tags} | set(DEFAULT_JOURNAL_TAGS))
        f1, f2, f3, f4 = st.columns([1.4, 1.2, 1.0, 1.2])
        sel_tags = f1.multiselect(
            "依標籤篩選",
            options=all_used_tags,
            default=[],
            key=f"journal_filter_tags_{proj_slug}",
        )
        sel_stage = f2.selectbox(
            "依關卡篩選",
            options=["全部", *JOURNAL_STAGE_OPTIONS],
            index=0,
            key=f"journal_filter_stage_{proj_slug}",
        )
        use_date_filter = f3.checkbox("啟用日期篩選", value=False, key=f"journal_filter_date_chk_{proj_slug}")
        kw = f4.text_input("關鍵字搜尋", placeholder="標題或內容關鍵字", key=f"journal_filter_kw_{proj_slug}")

        d_from: date | None = None
        d_to: date | None = None
        if use_date_filter:
            dc1, dc2 = st.columns(2)
            d_from = dc1.date_input("起始日期", value=date.today(), key=f"journal_filter_dfrom_{proj_slug}")
            d_to = dc2.date_input("結束日期", value=date.today(), key=f"journal_filter_dto_{proj_slug}")

        filtered = filter_journal_entries(
            entries,
            tags=sel_tags or None,
            stage=sel_stage,
            date_from=d_from,
            date_to=d_to,
            keyword=kw,
        )

        # 匯出控制（預設不含私人筆記）
        ex_c1, ex_c2, ex_c3 = st.columns([1.8, 1.2, 1.2])
        export_include_private = ex_c1.checkbox(
            "匯出時包含私人筆記（##### 之後的內容；預設不含）",
            value=False,
            key=f"journal_export_include_private_{proj_slug}",
        )
        ex_c2.download_button(
            f"匯出研究日誌 Markdown（{len(filtered)} 筆）",
            data=export_journal_markdown(
                filtered,
                project_name=project_name,
                include_private=export_include_private,
            ).encode("utf-8"),
            file_name=f"{proj_slug}_research_journal.md",
            mime="text/markdown; charset=utf-8",
            key=f"journal_dl_md_{proj_slug}",
        )
        ex_c3.download_button(
            f"匯出研究日誌 Word (.docx)（{len(filtered)} 筆）",
            data=export_journal_docx(
                filtered,
                project_name=project_name,
                include_private=export_include_private,
            ),
            file_name=f"{proj_slug}_research_journal.docx",
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            key=f"journal_dl_docx_{proj_slug}",
        )

        st.divider()
        if not filtered:
            st.info("目前沒有符合條件的研究日誌條目。")
        else:
            for entry in filtered:
                ts_str = entry.created_at.strftime("%Y-%m-%d %H:%M UTC")
                tags_badge = "、".join(entry.tags) or "無標籤"
                audit_badge = "｜📋 納入審計" if entry.include_in_audit else ""
                priv_badge = "｜🔒 含私人筆記" if has_private_section(entry.content) else ""

                with st.expander(
                    f"{ts_str}｜**{entry.title}**（{entry.stage}｜{tags_badge}{audit_badge}{priv_badge}）",
                    expanded=False,
                ):
                    if entry.linked_code_ids:
                        st.caption("連結代碼：" + "、".join(f"`{cid}`" for cid in entry.linked_code_ids))
                    if entry.linked_segment_ids:
                        st.caption("連結段落：" + "、".join(f"`{sid}`" for sid in entry.linked_segment_ids))
                    if entry.linked_decision_id:
                        st.caption(f"🔗 連結決策紀錄：`{entry.linked_decision_id}` — {entry.linked_decision_summary}")

                    # 檢視公開／私人兩段
                    vis_html, priv_html = render_private_preview_html(entry.content)
                    if vis_html:
                        st.markdown(vis_html, unsafe_allow_html=True)
                    if priv_html:
                        st.markdown(
                            "<div style='margin-top:6px;padding:8px 12px;background:#eceff3;color:#4a5058;"
                            "border-left:4px solid #6c757d;border-radius:6px;'>"
                            f"<strong>🔒 私人筆記（AI 永遠看不到）：</strong><br>{priv_html}</div>",
                            unsafe_allow_html=True,
                        )

                    st.divider()
                    st.markdown("**編輯這筆條目**")
                    ed_title = st.text_input(
                        "標題",
                        value=entry.title,
                        key=f"j_ed_title_{entry.entry_id}",
                    )
                    e1, e2 = st.columns(2)
                    stage_opts = list(JOURNAL_STAGE_OPTIONS)
                    if entry.stage not in stage_opts:
                        stage_opts.insert(0, entry.stage)
                    ed_stage = e1.selectbox(
                        "關卡",
                        options=stage_opts,
                        index=stage_opts.index(entry.stage),
                        key=f"j_ed_stage_{entry.entry_id}",
                    )
                    tag_opts = sorted(set(DEFAULT_JOURNAL_TAGS) | set(entry.tags))
                    ed_tags = e2.multiselect(
                        "標籤",
                        options=tag_opts,
                        default=list(entry.tags),
                        key=f"j_ed_tags_{entry.entry_id}",
                    )
                    ed_content_key = f"j_ed_content_{entry.entry_id}"
                    ed_content = st.text_area(
                        "內容",
                        value=entry.content,
                        height=140,
                        key=ed_content_key,
                    )
                    render_private_note_controls(
                        ed_content,
                        target_state_key=ed_content_key,
                        button_key=f"j_ed_insert_priv_{entry.entry_id}",
                    )
                    ed_audit = st.checkbox(
                        "納入審計軌跡報告（不含私人筆記）",
                        value=entry.include_in_audit,
                        key=f"j_ed_audit_{entry.entry_id}",
                    )

                    b_save, b_del = st.columns([2, 1])
                    if b_save.button("儲存修改", type="primary", key=f"j_ed_save_{entry.entry_id}"):
                        try:
                            update_journal_entry(
                                paths=paths,
                                project_name=project_name,
                                entry_id=entry.entry_id,
                                title=ed_title,
                                content=ed_content,
                                tags=ed_tags,
                                stage=ed_stage,
                                include_in_audit=ed_audit,
                            )
                            st.success("已更新研究日誌條目！")
                            st.rerun()
                        except Exception as exc:
                            st.error(f"更新失敗：{exc}")
                    if b_del.button("刪除此條目", key=f"j_ed_del_{entry.entry_id}"):
                        delete_journal_entry(
                            paths=paths,
                            project_name=project_name,
                            entry_id=entry.entry_id,
                        )
                        st.success("已刪除研究日誌條目。")
                        st.rerun()

    # ── Tab 3：從決策紀錄一鍵建立連結反思 ─────────────────────────────────────
    with tab_decisions:
        st.subheader("從決策紀錄中的重大事件一鍵寫反思")
        st.caption(
            "系統列出合併代碼、決策點裁決、接受／拒絕 AI 候選、方法論選定、屬性匯入等重大事件；"
            "按下「為這個決定寫反思」即可立即產生預先連結該筆決策與相關代碼的日誌條目。"
        )
        all_records = logger.read_all()
        notable = list_notable_decisions_for_reflection(all_records, project_name=project_name)
        existing_linked_ids = {e.linked_decision_id for e in entries if e.linked_decision_id}

        if not notable:
            st.info("目前尚未有可連結的重大決策紀錄；當您完成方法選定、代碼編輯、決策點或審閱 AI 候選後，事件會自動出現在這裡。")
        else:
            for rec in notable[:40]:
                summary = format_decision_reflection_summary(rec)
                label_zh = NOTABLE_DECISION_ACTIONS.get(rec.action, rec.action)
                already = rec.decision_id in existing_linked_ids
                with st.container(border=True):
                    c_info, c_act = st.columns([3.5, 1.3])
                    c_info.markdown(
                        f"**{label_zh}**｜`{rec.decision_id}`｜{rec.timestamp.strftime('%Y-%m-%d %H:%M UTC')}｜{rec.stage}"
                    )
                    c_info.caption(summary + ("（✅ 已有連結反思）" if already else ""))
                    if c_act.button(
                        "為這個決定寫反思",
                        key=f"journal_reflect_dec_{rec.decision_id}",
                        type="secondary" if already else "primary",
                    ):
                        created = create_journal_entry_from_decision(
                            rec,
                            paths=paths,
                            project_name=project_name,
                            logger=logger,
                        )
                        st.success(
                            f"已建立連結反思條目「{created.title}」（`{created.entry_id}`），"
                            "請切至「📚 瀏覽、篩選與匯出」頁籤補充您的詳細反思！"
                        )
                        st.rerun()
