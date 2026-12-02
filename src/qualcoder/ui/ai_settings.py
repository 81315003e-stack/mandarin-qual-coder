"""⚙ AI 設定（Claude API）Streamlit 頁面。

設計對象：完全不會寫程式的文科研究生。
功能：
- 白話說明 Claude API 金鑰用途、申請連結、費用估算與離線可用範圍
- 直接於介面貼上金鑰（密碼遮罩），選擇「僅本次使用」或「存於本機 .env」，測試通過才儲存
- 顯示目前金鑰狀態（來源、遮罩後金鑰）與移除金鑰（環境變數來源提示無法於介面移除）
- 設定每月預算上限（MONTHLY_BUDGET_USD）與預算週期起始日（BUDGET_RESET_DAY，預設每月 15 日）
- 顯示本週期已用金額／預算進度條與最近 10 筆用量紀錄（不含文本與金鑰）
- 管理研究倫理與去識別化送出同意確認
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from qualcoder.config import ProjectPaths
from qualcoder.llm import (
    HAIKU,
    MODEL_PRICING_USD_PER_MTOK,
    PRIVACY_CONSENT_STATEMENT,
    SONNET,
    LLMClient,
    clear_session_api_key,
    estimate_cost_usd,
    get_api_key,
    get_budget_reset_day,
    get_monthly_budget_usd,
    has_privacy_consent,
    key_source,
    mask_key,
    read_usage_records,
    record_privacy_consent,
    remove_key_from_dotenv,
    save_budget_reset_day,
    save_key_to_dotenv,
    save_monthly_budget_usd,
    set_session_api_key,
)

SOURCE_LABELS_ZH: dict[str, str] = {
    "env": "系統環境變數（ANTHROPIC_API_KEY）",
    "dotenv": "本機設定檔（專案資料夾 .env）",
    "session": "本次瀏覽工作階段（僅暫存於記憶體，關掉瀏覽器就會清除）",
}

FEATURE_LABELS_ZH: dict[str, str] = {
    "stage3_guided_hint": "③ 引導模式：試編「給我提示」",
    "stage4_semantic": "④ 語意擴增",
    "stage5_memo": "⑤ 分析備忘錄（Sonnet 草稿）",
}

STORAGE_SESSION_LABEL = "只在這次使用（關掉瀏覽器就忘記）"
STORAGE_DOTENV_LABEL = "記在這台電腦（存在專案資料夾的 .env，不會上傳到 GitHub）"


def render_ai_settings_page(paths: ProjectPaths) -> None:
    """渲染「⚙ AI 設定（Claude API）」頁面。"""
    st.title("⚙ AI 設定（Claude API）")
    st.caption("不用寫程式、不用手動編輯設定檔，直接在此貼上金鑰並管理預算上限。")

    # ── 1. 白話說明區塊 ──────────────────────────────────────────────────
    sonnet_price = MODEL_PRICING_USD_PER_MTOK[SONNET]
    haiku_price = MODEL_PRICING_USD_PER_MTOK[HAIKU]
    sample_hint_cost = estimate_cost_usd(SONNET, input_tokens=900, output_tokens=250)

    with st.expander("第一次使用？點這裡看白話說明（這是什麼／去哪申請／大概花多少錢）", expanded=True):
        st.markdown(
            f"""
**1. 這是什麼？**
Claude API 金鑰就像是您個人的「按量計費 AI 通行證」，讓本工具在您需要時，透過您自己的 Anthropic 帳戶呼叫 Claude 模型。您的金鑰只留在自己的電腦或這次瀏覽器工作階段中，絕不會上傳到 GitHub 或寫入決策紀錄。

**2. 沒有金鑰也可以用嗎？**
**完全可以！** 不設定金鑰也能正常使用 **① 匯入與去識別化**、**② 選定方法與理論**、以及 **③ 建立編碼表**（包含演繹帶入、抽樣試編、代碼卡、規則積木、決策點、一致性檢核與全部格式匯出）。

**3. 哪些功能會用到 AI 金鑰？**
- ③ 引導模式步驟 2 的 **「給我提示」**（AI 只提問、不給代碼名稱）。
- **④ 語意擴增**（由 Claude Haiku 5.5 提出候選段落，附原文引文驗證，由研究者逐筆確認）。
- **⑤ 分析備忘錄草稿**（由 Claude Sonnet 5.5 依據您的代碼定義與去識別化段落起草初稿，每段引用經程式逐字驗證，由研究者修訂定稿；亦可完全手寫離線使用）。

**4. 去哪裡申請？**
1. 前往 Anthropic 開發者控制台：[https://console.anthropic.com/](https://console.anthropic.com/) 註冊或登入。
2. 在左側 **Billing** 儲值少量金額（例如 5 美元就能用很久）。
3. 到 **API Keys** 按 **Create Key**，複製以 `sk-ant-` 開頭的金鑰，貼到下方欄位即可。

**5. 費用大概多少？（價格可能變動，以 Anthropic 官網為準）**
- **Claude Sonnet 5.5**（用於引導提問與判斷）：輸入約 **${sonnet_price['input']:.2f} / 百萬 tokens**、輸出約 **${sonnet_price['output']:.2f} / 百萬 tokens**。
  - 舉例：在 ③ 試編按一次「給我提示」（約 900 輸入 tokens ＋ 250 輸出 tokens），大約只需 **${sample_hint_cost:.4f} 美元**（約幾分之一美分，不到台幣 0.2 元）。
- **Claude Haiku 5.5**（用於大量比對，輸入 ≤ 100K tokens）：輸入約 **${haiku_price['input']:.2f} / 百萬 tokens**、輸出約 **${haiku_price['output']:.2f} / 百萬 tokens**（超過 100K 時為 ${haiku_price['long_input']:.2f} / ${haiku_price['long_output']:.2f}）。
"""
        )

    st.divider()

    # ── 2. 目前金鑰狀態與移除 ────────────────────────────────────────────
    st.subheader("1. 目前 API 金鑰狀態")
    current_key = get_api_key(base_dir=paths.base_dir)
    current_source = key_source(base_dir=paths.base_dir)

    s_col1, s_col2, s_col3 = st.columns([1.2, 2.0, 1.5])
    if current_key and current_source:
        s_col1.metric("連線狀態", "已設定")
        s_col2.metric("金鑰來源", SOURCE_LABELS_ZH.get(current_source, current_source))
        s_col3.metric("遮罩後金鑰", mask_key(current_key))

        if current_source == "env":
            st.info(
                "目前的金鑰來自「系統環境變數（ANTHROPIC_API_KEY）」，優先序最高，無法直接於此介面移除。"
                "若要停用或更換，請關閉終端機中的環境變數設定（例如 `unset ANTHROPIC_API_KEY`）後重新啟動本工具。"
            )
            st.button(
                "移除金鑰（環境變數來源無法於介面移除）",
                disabled=True,
                key="ai_remove_key_btn",
            )
        else:
            if st.button("移除金鑰", key="ai_remove_key_btn"):
                if current_source == "dotenv":
                    remove_key_from_dotenv(base_dir=paths.base_dir)
                clear_session_api_key()
                st.success("已移除本機／本次工作階段的 Claude API 金鑰。")
                st.rerun()
    else:
        s_col1.metric("連線狀態", "尚未設定")
        s_col2.metric("金鑰來源", "無")
        s_col3.metric("遮罩後金鑰", "—")
        st.info("目前尚未設定 Claude API 金鑰；您仍可完整使用所有離線功能。")

    # ── 3. 貼上、測試並儲存金鑰 ──────────────────────────────────────────
    st.divider()
    st.subheader("2. 設定或更新 Claude API 金鑰")

    if st.session_state.pop("ai_clear_key_input", False):
        st.session_state["ai_api_key_input"] = ""

    pasted_key = st.text_input(
        "請貼上您的 Claude API 金鑰（以 sk-ant- 開頭，畫面會自動隱藏字元）",
        type="password",
        placeholder="sk-ant-api03-...",
        key="ai_api_key_input",
    )

    storage_choice = st.radio(
        "儲存方式",
        options=[STORAGE_SESSION_LABEL, STORAGE_DOTENV_LABEL],
        index=0,
        key="ai_key_storage_choice",
    )

    if st.button("測試並儲存", type="primary", key="ai_test_and_save_btn"):
        cleaned = pasted_key.strip()
        if not cleaned:
            st.error("請先貼上 Claude API 金鑰再按「測試並儲存」。")
        else:
            client = LLMClient(paths=paths)
            ok, msg = client.validate_key(cleaned)
            if not ok:
                st.error(f"驗證未通過，金鑰尚未儲存：{msg}")
            else:
                if storage_choice == STORAGE_DOTENV_LABEL:
                    save_key_to_dotenv(cleaned, base_dir=paths.base_dir)
                    # 若原本 session 有舊金鑰，一併清除避免混淆
                    clear_session_api_key()
                    st.success(
                        f"{msg} 已安全存至本機 `.env`（檔案權限 600，已由 `.gitignore` 排除，不會上傳到 GitHub）。"
                    )
                else:
                    set_session_api_key(cleaned)
                    st.success(f"{msg} 已暫存於本次瀏覽工作階段（關掉瀏覽器即清除）。")
                st.session_state["ai_clear_key_input"] = True
                st.rerun()

    # ── 4. 預算上限與週期設定 ────────────────────────────────────────────
    st.divider()
    st.subheader("3. 每月預算上限與週期用量")

    current_budget = get_monthly_budget_usd(base_dir=paths.base_dir)
    current_reset_day = get_budget_reset_day(base_dir=paths.base_dir)

    b_col1, b_col2, b_col3 = st.columns([1.5, 1.5, 1.2])
    new_budget = b_col1.number_input(
        "每月預算上限（美元 USD）",
        min_value=0.5,
        max_value=1000.0,
        value=float(current_budget),
        step=1.0,
        key="ai_monthly_budget_input",
    )
    new_reset_day = int(
        b_col2.number_input(
            "預算週期起始日（每月幾號重置，預設 15 日）",
            min_value=1,
            max_value=28,
            value=int(current_reset_day),
            step=1,
            key="ai_budget_reset_day_input",
        )
    )
    b_col3.write("")
    b_col3.write("")
    if b_col3.button("儲存預算設定", key="ai_save_budget_btn"):
        save_monthly_budget_usd(float(new_budget), base_dir=paths.base_dir)
        save_budget_reset_day(new_reset_day, base_dir=paths.base_dir)
        st.success(f"已更新預算設定：每週期上限 ${new_budget:.2f} USD，每月 {new_reset_day} 日重置。")
        st.rerun()

    client = LLMClient(paths=paths)
    status = client.get_budget_status()
    m1, m2, m3 = st.columns(3)
    m1.metric("本週期已估算花費", f"${status.spent_usd:.4f} USD")
    m2.metric("本週期預算上限", f"${status.budget_usd:.2f} USD")
    m3.metric(
        "本預算週期（UTC）",
        f"{status.cycle_start.strftime('%Y-%m-%d')} ～ {status.cycle_end.strftime('%Y-%m-%d')}",
    )

    progress_val = min(1.0, max(0.0, status.ratio))
    st.progress(progress_val, text=f"預算使用比例：{status.ratio * 100:.1f}%")
    if not status.allowed and status.warning_message:
        st.error(status.warning_message)
    elif status.warning_message:
        st.warning(status.warning_message)

    # 最近 10 筆用量
    st.markdown("**最近 10 筆 API 用量紀錄**（僅記模型、token 數與估算費用，絕不記錄文本或金鑰）")
    records = read_usage_records(paths.llm_usage_log_path)
    if records:
        recent_rows = [
            {
                "時間 (UTC)": r.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                "功能": FEATURE_LABELS_ZH.get(r.feature, r.feature),
                "模型": r.model,
                "輸入 Tokens": r.input_tokens,
                "Cache 寫入": r.cache_creation_input_tokens,
                "Cache 讀取": r.cache_read_input_tokens,
                "輸出 Tokens": r.output_tokens,
                "估算費用 (USD)": f"${r.estimated_cost_usd:.6f}",
            }
            for r in reversed(records[-10:])
        ]
        st.dataframe(pd.DataFrame(recent_rows), hide_index=True)
    else:
        st.caption("目前尚無任何 API 呼叫紀錄。")

    # ── 5. 隱私與研究倫理送出確認 ────────────────────────────────────────
    st.divider()
    st.subheader("4. 資料去識別化與研究倫理確認")
    st.caption("系統只允許傳送來自 `data/processed/` 的已去識別化段落；首次呼叫 AI 前需完成一次確認，並寫入決策紀錄。")

    if has_privacy_consent(paths.decision_log_path):
        st.success("已完成一次性的去識別化與研究同意確認（已寫入決策紀錄，不含金鑰）。")
    else:
        consent_checked = st.checkbox(
            PRIVACY_CONSENT_STATEMENT,
            value=False,
            key="ai_privacy_consent_chk",
        )
        if st.button(
            "確認並寫入決策紀錄",
            disabled=not consent_checked,
            key="ai_privacy_consent_btn",
        ):
            record_privacy_consent(paths.decision_log_path)
            st.success("已記錄您的去識別化與研究倫理確認！")
            st.rerun()
