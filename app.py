"""qual-coder Streamlit 介面（M6 完整版：① 去識別化、② 方法與理論、③ 編碼表、④ 語意擴增、⑤ 分析結果與報告、⚙ AI 設定）。"""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys

# 後備：macOS 可能把 venv 的 .pth 標成 hidden，Python 3.12+ 會略過它，導致找不到套件
_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pandas as pd
import streamlit as st

from qualcoder.config import get_default_paths
from qualcoder.decision_log import STAGE_1_DEIDENTIFY, DecisionLogger
from qualcoder.deidentify import (
    CATEGORY_LABELS_ZH,
    CandidateStatus,
    DeidentificationResult,
    EntityCategory,
    RedactionCandidate,
    UserEntityLists,
    apply_redactions,
    export_mapping_summary_rows,
    format_deidentified_text,
    generate_candidates,
    save_deidentification_outputs,
)
from qualcoder.importers import import_bytes
from qualcoder.llm import get_api_key, key_source, mask_key
from qualcoder.models import DataType, Document
from qualcoder.ui.ai_settings import render_ai_settings_page
from qualcoder.ui.cases import render_cases_page
from qualcoder.ui.journal import render_journal_page
from qualcoder.ui.stage2 import render_stage_2
from qualcoder.ui.stage3 import render_stage_3
from qualcoder.ui.stage4 import render_stage_4
from qualcoder.ui.stage5 import render_stage_5

st.set_page_config(
    page_title="qual-coder｜質性文本分析工具",
    page_icon="📝",
    layout="wide",
)

STATUS_TO_ZH: dict[CandidateStatus, str] = {
    CandidateStatus.PENDING: "待確認",
    CandidateStatus.ACCEPTED: "接受",
    CandidateStatus.MODIFIED: "修改",
    CandidateStatus.REJECTED: "拒絕",
}
ZH_TO_STATUS: dict[str, CandidateStatus] = {v: k for k, v in STATUS_TO_ZH.items()}

RULE_CATEGORIES: list[EntityCategory] = [
    EntityCategory.EMAIL,
    EntityCategory.PHONE_MOBILE,
    EntityCategory.PHONE_LANDLINE,
    EntityCategory.NATIONAL_ID,
    EntityCategory.URL,
    EntityCategory.HANDLE,
    EntityCategory.DATE,
]

PAGES: list[str] = [
    "① 匯入與去識別化",
    "② 選定方法與理論",
    "③ 建立編碼表",
    "④ 語意擴增",
    "⑤ 分析結果與報告",
    "👥 案例與屬性",
    "📓 研究日誌",
    "⚙ AI 設定（Claude API）",
]


def _init_session_state() -> None:
    defaults = {
        "current_doc": None,
        "current_file_sig": None,
        "candidates": [],
        "editor_version": 0,
        "detection_ran": False,
        "deid_result": None,
        "saved_paths": None,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


def _candidates_to_dataframe(candidates: list[RedactionCandidate]) -> pd.DataFrame:
    rows = []
    for c in candidates:
        rows.append(
            {
                "候選編號": c.candidate_id,
                "段落": c.segment_index + 1,
                "欄位": "說話者" if c.field == "speaker" else "文本",
                "類別": CATEGORY_LABELS_ZH.get(c.category, c.category.value),
                "來源": "自訂名單" if c.source == "user_list" else "規則偵測",
                "偵測原文": c.original_text,
                "前後文": c.context,
                "建議代號": c.suggested_replacement,
                "處置": STATUS_TO_ZH[c.status],
                "最終替換文字": c.replacement,
                "理由": c.reason,
            }
        )
    return pd.DataFrame(rows)


def _sync_edited_candidates(
    candidates: list[RedactionCandidate],
    edited_df: pd.DataFrame,
) -> list[RedactionCandidate]:
    by_id = {c.candidate_id: c for c in candidates}
    updated: list[RedactionCandidate] = []

    for row in edited_df.to_dict(orient="records"):
        cid = str(row["候選編號"])
        orig_cand = by_id[cid]
        chosen_status = ZH_TO_STATUS.get(str(row["處置"]), CandidateStatus.PENDING)
        raw_rep = row.get("最終替換文字")
        final_rep = "" if pd.isna(raw_rep) else str(raw_rep).strip()
        if not final_rep:
            final_rep = orig_cand.suggested_replacement
        raw_reason = row.get("理由")
        reason = "" if pd.isna(raw_reason) else str(raw_reason).strip()

        # 若使用者修改了替換文字且非拒絕，自動標記為「修改」
        if (
            chosen_status in (CandidateStatus.PENDING, CandidateStatus.ACCEPTED)
            and final_rep != orig_cand.suggested_replacement
        ):
            chosen_status = CandidateStatus.MODIFIED

        updated.append(
            orig_cand.model_copy(
                update={
                    "status": chosen_status,
                    "replacement": final_rep,
                    "reason": reason,
                }
            )
        )
    return updated


def _render_stage_1() -> None:
    paths = get_default_paths()
    logger = DecisionLogger(paths.decision_log_path)

    st.title("① 匯入與去識別化")
    st.caption("完全於本機執行，不呼叫任何外部 API。替換對照表僅存於本機 `data/private/`。")

    # ── A. 資料匯入 ──────────────────────────────────────────────
    st.header("步驟 A：匯入質性資料")
    uploaded = st.file_uploader(
        "上傳訪談逐字稿（docx、txt、srt、pdf）或社群資料（csv、json）",
        type=["docx", "txt", "srt", "pdf", "csv", "json"],
    )

    if uploaded is not None:
        raw_bytes = uploaded.getvalue()
        file_sig = f"{uploaded.name}:{hashlib.sha1(raw_bytes).hexdigest()}"
        if st.session_state["current_file_sig"] != file_sig:
            try:
                doc = import_bytes(raw_bytes, uploaded.name)
            except Exception as exc:
                st.error(f"匯入失敗：{exc}")
                return
            st.session_state["current_doc"] = doc
            st.session_state["current_file_sig"] = file_sig
            st.session_state["candidates"] = []
            st.session_state["detection_ran"] = False
            st.session_state["deid_result"] = None
            st.session_state["saved_paths"] = None
            st.session_state["editor_version"] += 1

            logger.log(
                stage=STAGE_1_DEIDENTIFY,
                action="import_document",
                content={
                    "document_id": doc.document_id,
                    "source": doc.source,
                    "source_format": doc.source_format.value,
                    "data_type": doc.data_type.value,
                    "segment_count": len(doc.segments),
                },
                reason="使用者匯入原始文本資料",
            )

    doc: Document | None = st.session_state["current_doc"]
    if doc is None:
        st.info("請先上傳一份訪談逐字稿或社群資料檔案以開始流程。")
        return

    # 研究倫理提醒（規格 §4）
    if doc.data_type == DataType.INTERVIEW:
        st.warning(
            "研究倫理提醒（訪談逐字稿）：請確認本資料已符合受訪者知情同意書範圍，"
            "並於後續使用前完成去識別化。"
        )
    else:
        st.warning(
            "研究倫理提醒（社群資料）：公開貼文不等於研究同意；"
            "於論文中引用原文可能被搜尋回原貼文，建議於發表時改寫引文並徹底移除帳號與連結。"
        )

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("文件編號", doc.document_id)
    col2.metric("資料類型", "訪談逐字稿" if doc.data_type == DataType.INTERVIEW else "社群資料")
    col3.metric("來源格式", doc.source_format.value.upper())
    col4.metric("切分單位數（Segments）", len(doc.segments))

    with st.expander("預覽匯入與切分結果（含說話者、時間與原始位置 offset）", expanded=False):
        seg_rows = [
            {
                "序號": s.index + 1,
                "類型": s.segment_type,
                "說話者／作者": s.speaker or "",
                "來源": s.source,
                "時間": s.timestamp or "",
                "貼文／留言 ID": s.item_id or "",
                "回覆對象 (parent_id)": s.parent_id or "",
                "討論串 (thread_id)": s.thread_id or "",
                "Offset": f"{s.char_start}:{s.char_end}",
                "內容": s.text,
            }
            for s in doc.segments
        ]
        st.dataframe(pd.DataFrame(seg_rows), hide_index=True)

    # ── B. 本機偵測設定 ──────────────────────────────────────────
    st.divider()
    st.header("步驟 B：設定本機規則與敏感名詞清單")

    st.subheader("1. 內建規則偵測（可依需求開關）")
    rule_cols = st.columns(len(RULE_CATEGORIES))
    enabled_categories: set[EntityCategory] = set()
    for idx, cat in enumerate(RULE_CATEGORIES):
        checked = rule_cols[idx].checkbox(
            CATEGORY_LABELS_ZH[cat],
            value=True,
            key=f"rule_{cat.value}",
        )
        if checked:
            enabled_categories.add(cat)

    include_speaker = st.checkbox(
        "同時偵測「說話者／作者」欄位（例如逐字稿說話者為真實姓名或社群帳號）",
        value=True,
    )

    st.subheader("2. 自訂敏感名單（支援中文字元比對與全形／半形）")
    list_c1, list_c2, list_c3 = st.columns(3)
    persons_input = list_c1.text_area(
        "人名清單（每行、逗號或頓號分隔）",
        placeholder="例：陳小華\n林志明",
        height=110,
    )
    orgs_input = list_c2.text_area(
        "機構清單（每行、逗號或頓號分隔）",
        placeholder="例：台灣大學\n陽光基金會",
        height=110,
    )
    locs_input = list_c3.text_area(
        "地名清單（每行、逗號或頓號分隔）",
        placeholder="例：大安區\n竹北市",
        height=110,
    )

    if st.button("執行本機偵測，產生候選替換清單", type="primary"):
        user_lists = UserEntityLists.from_text_inputs(
            persons_text=persons_input,
            organizations_text=orgs_input,
            locations_text=locs_input,
        )
        cands = generate_candidates(
            document=doc,
            user_lists=user_lists,
            enabled_categories=enabled_categories,
            include_speaker=include_speaker,
        )
        st.session_state["candidates"] = cands
        st.session_state["detection_ran"] = True
        st.session_state["deid_result"] = None
        st.session_state["saved_paths"] = None
        st.session_state["editor_version"] += 1

        logger.log(
            stage=STAGE_1_DEIDENTIFY,
            action="deidentify_detect",
            content={
                "document_id": doc.document_id,
                "enabled_rules": sorted(c.value for c in enabled_categories),
                "user_list_counts": {
                    "persons": len(user_lists.persons),
                    "organizations": len(user_lists.organizations),
                    "locations": len(user_lists.locations),
                },
                "candidate_count": len(cands),
            },
            reason="執行本機規則與自訂名單偵測",
        )

    # ── C. 逐筆確認候選替換清單 ───────────────────────────────────
    candidates: list[RedactionCandidate] = st.session_state["candidates"]
    if candidates:
        st.divider()
        st.header("步驟 C：逐筆確認候選替換清單")
        st.write(
            "請於下表逐筆選擇 **接受**、**修改**（並編輯「最終替換文字」）或 **拒絕**，"
            "並可視需要填寫理由。所有決定都會寫入決策紀錄。"
        )

        b1, b2, b3 = st.columns([1, 1, 4])
        if b1.button("全部設為「接受」"):
            st.session_state["candidates"] = [
                c.model_copy(update={"status": CandidateStatus.ACCEPTED}) for c in candidates
            ]
            st.session_state["editor_version"] += 1
            st.rerun()
        if b2.button("全部設為「拒絕」"):
            st.session_state["candidates"] = [
                c.model_copy(update={"status": CandidateStatus.REJECTED}) for c in candidates
            ]
            st.session_state["editor_version"] += 1
            st.rerun()

        df = _candidates_to_dataframe(candidates)
        editor_key = f"cand_editor_{st.session_state['editor_version']}"
        edited_df = st.data_editor(
            df,
            key=editor_key,
            hide_index=True,
            disabled=[
                "候選編號",
                "段落",
                "欄位",
                "類別",
                "來源",
                "偵測原文",
                "前後文",
                "建議代號",
            ],
            column_config={
                "處置": st.column_config.SelectboxColumn(
                    "處置",
                    options=["待確認", "接受", "修改", "拒絕"],
                    required=True,
                ),
                "最終替換文字": st.column_config.TextColumn("最終替換文字"),
                "理由": st.column_config.TextColumn("理由（選填）"),
            },
        )

        reviewed_candidates = _sync_edited_candidates(candidates, edited_df)

        cnt_acc = sum(1 for c in reviewed_candidates if c.status == CandidateStatus.ACCEPTED)
        cnt_mod = sum(1 for c in reviewed_candidates if c.status == CandidateStatus.MODIFIED)
        cnt_rej = sum(1 for c in reviewed_candidates if c.status == CandidateStatus.REJECTED)
        cnt_pen = sum(1 for c in reviewed_candidates if c.status == CandidateStatus.PENDING)

        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("候選總數", len(reviewed_candidates))
        m2.metric("接受", cnt_acc)
        m3.metric("修改", cnt_mod)
        m4.metric("拒絕", cnt_rej)
        m5.metric("待確認", cnt_pen)

        # ── D. 確認點與輸出 ──────────────────────────────────────
        st.divider()
        st.header("步驟 D：確認並輸出去識別化版本")

        overall_reason = st.text_input(
            "本關卡確認理由（將寫入決策紀錄）",
            placeholder="例：已完成全部候選項目人工檢視，保留非識別性日期、替換所有真實姓名與聯絡方式。",
        )

        if cnt_pen > 0:
            st.warning(
                f"尚有 {cnt_pen} 筆「待確認」項目。請先將所有候選標記為「接受」、「修改」或「拒絕」，再確認輸出。"
            )

        confirm_disabled = cnt_pen > 0
        if st.button("確認去識別化並儲存至本機", type="primary", disabled=confirm_disabled):
            st.session_state["candidates"] = reviewed_candidates
            result = apply_redactions(doc, reviewed_candidates)
            saved = save_deidentification_outputs(result, paths)
            logger.log_deidentification_confirmation(
                document_id=doc.document_id,
                source=doc.source,
                candidates=reviewed_candidates,
                overall_reason=overall_reason,
                output_files={k: str(v) for k, v in saved.items()},
            )
            st.session_state["deid_result"] = result
            st.session_state["saved_paths"] = saved
            st.success("已完成去識別化確認，檔案與決策紀錄已儲存至本機！")

    elif st.session_state.get("detection_ran", False):
        st.info("本次偵測未發現候選敏感項目。若您確認原文不需替換，仍可直接確認並輸出。")
        overall_reason = st.text_input(
            "本關卡確認理由（將寫入決策紀錄）",
            value="經規則與人工檢視，無需去識別化項目。",
        )
        if st.button("確認無需替換並輸出", type="primary"):
            result = apply_redactions(doc, [])
            saved = save_deidentification_outputs(result, paths)
            logger.log_deidentification_confirmation(
                document_id=doc.document_id,
                source=doc.source,
                candidates=[],
                overall_reason=overall_reason,
                output_files={k: str(v) for k, v in saved.items()},
            )
            st.session_state["deid_result"] = result
            st.session_state["saved_paths"] = saved
            st.success("已完成確認並輸出檔案至本機！")

    # ── 輸出結果檢視 ─────────────────────────────────────────────
    result: DeidentificationResult | None = st.session_state["deid_result"]
    saved_paths: dict[str, Path] | None = st.session_state["saved_paths"]
    if result is not None and saved_paths is not None:
        st.divider()
        st.subheader("輸出結果與本機對照表")
        st.markdown(
            f"- 去識別化 JSON 快照：`{saved_paths['document_json_path']}`\n"
            f"- 去識別化純文字版：`{saved_paths['document_txt_path']}`\n"
            f"- 替換對照表（僅本機保存，`.gitignore` 已排除）：`{saved_paths['mapping_path']}`\n"
            f"- 決策紀錄：`{paths.decision_log_path}`"
        )

        tab_text, tab_mapping, tab_log = st.tabs(
            ["去識別化文本預覽", "本機替換對照表（機密）", "決策紀錄（JSONL）"]
        )

        with tab_text:
            deid_txt = format_deidentified_text(result.deidentified_document)
            st.text_area("去識別化後內容", value=deid_txt, height=320)
            dl1, dl2 = st.columns(2)
            dl1.download_button(
                "下載去識別化純文字 (.txt)",
                data=deid_txt.encode("utf-8"),
                file_name=f"{doc.document_id}.deidentified.txt",
                mime="text/plain; charset=utf-8",
            )
            dl2.download_button(
                "下載去識別化 JSON 快照 (.json)",
                data=result.deidentified_document.model_dump_json(indent=2).encode("utf-8"),
                file_name=f"{doc.document_id}.deidentified.json",
                mime="application/json; charset=utf-8",
            )

        with tab_mapping:
            st.error("機密提醒：以下對照表含原始個資，僅供研究者於本機回查，切勿上傳至公開儲存庫或外部服務。")
            summary_rows = export_mapping_summary_rows(result.mapping_table)
            if summary_rows:
                st.dataframe(pd.DataFrame(summary_rows), hide_index=True)
            else:
                st.info("本次未套用任何替換。")

        with tab_log:
            records = logger.read_all()
            if records:
                log_rows = [
                    {
                        "時間 (UTC)": r.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "關卡": r.stage,
                        "動作": r.action,
                        "理由": r.reason,
                        "內容": str(r.content),
                    }
                    for r in reversed(records[-50:])
                ]
                st.dataframe(pd.DataFrame(log_rows), hide_index=True)
                st.download_button(
                    "匯出決策紀錄 Markdown",
                    data=logger.export_markdown().encode("utf-8"),
                    file_name="decision_log.md",
                    mime="text/markdown; charset=utf-8",
                )
            else:
                st.info("目前尚無決策紀錄。")


def main() -> None:
    _init_session_state()

    pending_nav = st.session_state.pop("_nav_target_page", None)
    if pending_nav in PAGES:
        st.session_state["nav_page"] = pending_nav

    paths = get_default_paths()
    api_key = get_api_key(base_dir=paths.base_dir)
    api_src = key_source(base_dir=paths.base_dir)

    with st.sidebar:
        st.title("qual-coder")
        st.caption("理論中立・人主導・可追溯")
        if api_key and api_src:
            st.success(f"Claude API 已設定（{mask_key(api_key)}）")
        else:
            st.info("本機離線模式（未設定 API 金鑰）")

        page = st.radio("分析流程關卡", PAGES, index=0, key="nav_page")

        st.divider()
        logger = DecisionLogger(paths.decision_log_path)
        st.metric("已累計決策紀錄筆數", len(logger.read_all()))

    if page == PAGES[0]:
        _render_stage_1()
    elif page == PAGES[1]:
        render_stage_2(paths)
    elif page == PAGES[2]:
        render_stage_3(paths)
    elif page == PAGES[3]:
        render_stage_4(paths)
    elif page == PAGES[4]:
        render_stage_5(paths)
    elif page == PAGES[5]:
        render_cases_page(paths)
    elif page == PAGES[6]:
        render_journal_page(paths)
    else:
        render_ai_settings_page(paths)


if __name__ == "__main__":
    main()
