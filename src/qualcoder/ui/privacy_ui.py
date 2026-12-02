"""共用 Streamlit 隱私與反思日誌快速元件（M7）。

提供：
1. 私人筆記（#####）即時雙段預覽（AI 可見 / 私人筆記灰底）與「插入私人筆記分隔線」按鈕。
2. 代碼卡欄位（定義／納入／排除條件）誤用 ##### 時的即時提示。
3. ③ 與 ⑤ 頁面右上角的「＋ 寫一筆日誌」快速入口（popover）。
"""

from __future__ import annotations

from typing import Sequence

import streamlit as st

from qualcoder.codebook.models import Code
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.journal import (
    DEFAULT_JOURNAL_TAGS,
    JOURNAL_STAGE_OPTIONS,
    create_journal_entry,
)
from qualcoder.privacy import (
    PRIVATE_SECTION_CODE_FIELD_HINT,
    PRIVATE_SECTION_HINT,
    PRIVATE_SECTION_MARKER,
    has_private_section,
    render_private_preview_html,
    split_private_section,
)


def _append_private_marker_callback(state_key: str) -> None:
    current = str(st.session_state.get(state_key, "") or "")
    if current and not current.endswith("\n"):
        current += "\n"
    st.session_state[state_key] = f"{current}{PRIVATE_SECTION_MARKER}\n"


def render_private_note_controls(
    text_value: str,
    *,
    target_state_key: str,
    button_key: str,
    show_empty_preview: bool = False,
) -> None:
    """在文字編輯區下方顯示 `#####` 說明、「插入私人筆記分隔線」按鈕與即時雙段預覽（私人段落灰底）。"""
    c_hint, c_btn = st.columns([3.4, 1.4])
    c_hint.caption(f"🔒 {PRIVATE_SECTION_HINT}（亦支援全形 ＃＃＃＃＃）")
    c_btn.button(
        "插入私人筆記分隔線",
        key=button_key,
        on_click=_append_private_marker_callback,
        args=(target_state_key,),
    )

    if not text_value.strip() and not show_empty_preview:
        return

    visible_html, private_html = render_private_preview_html(text_value)
    has_priv = has_private_section(text_value)

    if has_priv or show_empty_preview:
        p1, p2 = st.columns(2)
        with p1:
            st.markdown("**AI 可見／公開區段**")
            body = visible_html or "<span style='color:#888;'>（無公開內容）</span>"
            st.markdown(
                f"<div style='padding:8px 12px;background:#f8fbf8;border:1px solid #d5e6d5;"
                f"border-left:4px solid #2e7d32;border-radius:6px;line-height:1.6;'>{body}</div>",
                unsafe_allow_html=True,
            )
        with p2:
            st.markdown("**🔒 私人筆記（AI 永遠看不到）**")
            pbody = private_html or "<span style='color:#888;'>（尚未輸入私人筆記）</span>"
            st.markdown(
                f"<div style='padding:8px 12px;background:#eceff3;color:#4a5058;"
                f"border:1px solid #cfd5dd;border-left:4px solid #6c757d;border-radius:6px;line-height:1.6;'>"
                f"{pbody}</div>",
                unsafe_allow_html=True,
            )


def render_code_card_private_notice(
    definition: str,
    inclusion: str,
    exclusion: str,
) -> None:
    """在 ③ 代碼卡定義／納入／排除條件旁顯示 ##### 提示；若偵測到 #####，立即顯示過濾預覽。"""
    st.caption(f"🔒 {PRIVATE_SECTION_CODE_FIELD_HINT}")
    detected: list[tuple[str, str, str]] = []
    for label, val in (("定義", definition), ("納入條件", inclusion), ("排除條件", exclusion)):
        if has_private_section(val):
            vis, priv = split_private_section(val)
            detected.append((label, vis, priv))

    if detected:
        lines = [
            f"- **{label}**：AI 只會看到「{vis or '（空白）'}」；私人筆記（{len(priv)} 字）已隔離不送 AI。"
            for label, vis, priv in detected
        ]
        st.info("偵測到私人筆記分隔線 `#####`：\n" + "\n".join(lines))


def render_quick_journal_popover(
    *,
    paths: ProjectPaths,
    project_name: str,
    current_stage: str,
    active_code_id: str | None = None,
    available_codes: Sequence[Code] | None = None,
    logger: DecisionLogger | None = None,
    key_prefix: str = "quick_j",
) -> None:
    """在 ③ 與 ⑤ 頁面右上角提供「＋ 寫一筆日誌」快速入口，預設帶入目前關卡與選取代碼。"""
    codes_list = list(available_codes or ())
    code_options = [c.id for c in codes_list]
    code_map = {c.id: c.name for c in codes_list}

    stage_options = list(JOURNAL_STAGE_OPTIONS)
    if current_stage and current_stage not in stage_options:
        stage_options.insert(0, current_stage)
    default_stage_idx = stage_options.index(current_stage) if current_stage in stage_options else 0

    default_codes = [active_code_id] if (active_code_id and active_code_id in code_map) else []

    with st.popover("＋ 寫一筆日誌", use_container_width=True):
        st.markdown("**快速記錄一筆研究反思日誌**")
        st.caption("日誌僅存本機且絕不送給 AI；在 `#####` 之後寫的內容視為私人筆記。")

        q_title = st.text_input(
            "標題",
            placeholder="例：思考這個代碼的邊界是否太寬",
            key=f"{key_prefix}_title",
        )
        q_stage = st.selectbox(
            "關卡",
            options=stage_options,
            index=default_stage_idx,
            key=f"{key_prefix}_stage",
        )
        q_tags = st.multiselect(
            "標籤",
            options=list(DEFAULT_JOURNAL_TAGS),
            default=["編碼反思"],
            key=f"{key_prefix}_tags",
        )
        q_codes: list[str] = []
        if code_options:
            q_codes = st.multiselect(
                "連結代碼（選填）",
                options=code_options,
                default=default_codes,
                format_func=lambda cid: f"{code_map[cid]} ({cid})",
                key=f"{key_prefix}_codes",
            )
        q_seg_raw = st.text_input(
            "連結段落 ID（選填，多筆以逗號分隔）",
            placeholder="例：doc_u1:seg_001",
            key=f"{key_prefix}_segs",
        )
        q_content = st.text_area(
            "反思內容（支援 ##### 私人筆記）",
            height=110,
            placeholder="記錄當下的感受、方法決定或理論靈感……",
            key=f"{key_prefix}_content",
        )
        q_audit = st.checkbox(
            "納入審計軌跡報告（不含私人筆記）",
            value=False,
            key=f"{key_prefix}_audit",
        )

        if st.button("儲存這筆日誌", type="primary", key=f"{key_prefix}_save_btn"):
            if not q_title.strip():
                st.error("請先填寫日誌標題。")
            elif not q_content.strip():
                st.error("請先填寫日誌內容。")
            else:
                seg_ids = [s.strip() for s in q_seg_raw.replace("，", ",").split(",") if s.strip()]
                entry = create_journal_entry(
                    paths=paths,
                    project_name=project_name,
                    title=q_title.strip(),
                    content=q_content,
                    tags=q_tags,
                    stage=q_stage,
                    linked_code_ids=q_codes,
                    linked_segment_ids=seg_ids,
                    include_in_audit=q_audit,
                    logger=logger,
                )
                st.success(f"已儲存研究日誌「{entry.title}」（`{entry.entry_id}`）！")
