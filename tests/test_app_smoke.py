"""Streamlit M1–M2 介面煙霧測試（驗證 ①、② 主功能頁與後續佔位頁面皆可無錯誤載入與互動）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.decision_log import STAGE_2_METHOD_THEORY, DecisionLogger
from qualcoder.project_state import load_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def test_streamlit_app_renders_stage_1_and_placeholders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert any("① 匯入與去識別化" in t.value for t in at.title)

    # 切換至 ② 選定方法與理論（M2 正式頁面）
    at.sidebar.radio[0].set_value("② 選定方法與理論").run()
    assert not at.exception
    assert any("② 選定方法與理論" in t.value for t in at.title)

    # 切換至 ③ 建立編碼表（M3 專家模式頁面）
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    assert any("③ 建立編碼表" in t.value for t in at.title)

    # 切換至 ④ 語意擴增（M5 正式頁面）
    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception
    assert any("④ 語意擴增" in t.value for t in at.title)


def test_stage2_guided_questionnaire_and_confirm_writes_state_and_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    at.sidebar.radio[0].set_value("② 選定方法與理論").run()
    assert not at.exception

    # 情境測試：社群短文本 → 頁面上應顯示「逐行編碼不適合短文本」警示
    at.selectbox(key="s2_q4_data_source").set_value("social").run()
    at.selectbox(key="s2_q4_text_length").set_value("short").run()
    assert not at.exception
    assert any("逐行編碼" in w.value and "短文本" in w.value for w in at.warning)

    # 切換為演繹框架情境並確認選定「質性內容分析＋布迪厄」
    at.selectbox(key="s2_q1_question_type").set_value("test_framework").run()
    at.selectbox(key="s2_q2_goal").set_value("compare_extend_theory").run()
    at.selectbox(key="s2_q3_has_framework").set_value("yes_deductive").run()
    assert not at.exception

    at.selectbox(key="s2_select_method_guided").set_value("qca_mayring").run()
    at.multiselect(key="s2_select_frameworks_guided").select("fw_bourdieu_practice").run()
    at.text_area(key="s2_selection_reason_input").input(
        "本研究欲以布迪厄資本與場域概念檢視資料並保有修訂彈性，選用質性內容分析。"
    ).run()
    at.button(key="s2_confirm_selection_btn").click().run()
    assert not at.exception

    # 驗證寫入 tmp_path/data/project_state.json 與 decisions.jsonl
    state = load_project_state(tmp_path / "data" / "project_state.json")
    assert state.stage2_selection is not None
    assert state.stage2_selection.method_card_id == "qca_mayring"
    assert state.stage2_selection.framework_card_ids == ["fw_bourdieu_practice"]
    assert "布迪厄" in state.stage2_selection.selection_reason

    logger = DecisionLogger(tmp_path / "data" / "logs" / "decisions.jsonl")
    recs = logger.filter(stage=STAGE_2_METHOD_THEORY, action="stage2_method_theory_confirm")
    assert len(recs) == 1


def test_stage2_expert_mode_card_browser_and_custom_entries_render_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    at.sidebar.radio[0].set_value("② 選定方法與理論").run()
    assert not at.exception

    # 切至專家模式
    at.radio(key="s2_mode_radio").set_value("專家模式（跳過問卷直接選卡）").run()
    assert not at.exception

    # 方法論卡與理論框架卡分成兩個獨立頁籤，各自有說明與選單
    tab_labels = [t.label for t in at.tabs]
    assert "方法論卡（分析流程）" in tab_labels
    assert "理論框架卡（分析概念）" in tab_labels
    assert "卡片庫瀏覽（全部欄位）" not in tab_labels
    at.selectbox(key="s2_browse_framework_id").set_value("fw_bourdieu_practice").run()
    assert not at.exception
    at.selectbox(key="s2_browse_method_id").set_value("gt_charmaz").run()
    assert not at.exception

    # 自訂理論入口 A 應顯示「即將推出」
    assert any("即將推出" in info.value for info in at.info)

    # 切換至入口 B 與入口 C 皆無例外
    at.radio(key="s2_custom_entry_radio").set_value("B. 從零建立框架卡（表單）").run()
    assert not at.exception
    at.radio(key="s2_custom_entry_radio").set_value("C. 複製現有卡片修改（自動記錄差異）").run()
    assert not at.exception
    at.radio(key="s2_custom_entry_radio").set_value("D. 匯入卡片檔（.yaml）").run()
    assert not at.exception
    # 卡片頁籤有下載按鈕
    assert any("下載這張卡片" in str(getattr(el, "label", "")) for el in at.get("download_button"))


def test_stage2_quality_gate_blocks_until_skipped_and_auto_fills_from_stage1_doc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qualcoder.cards import CardRepository, FrameworkCard, FrameworkConstruct
    from qualcoder.importers import import_file

    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    # 預先於 tmp_path/data/cards 建立一張缺定義與缺出處的自訂框架卡
    repo = CardRepository(custom_cards_dir=tmp_path / "data" / "cards")
    repo.save_custom_framework_card(
        FrameworkCard(
            id="fw_incomplete_ui_test",
            name="未完成自訂框架",
            discipline="教育學",
            constructs=[FrameworkConstruct(id="c1", name="概念甲", definition="")],
            references=[],
            source_type="custom",
        )
    )

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    # 模擬 ① 已匯入一份社群短文本（虛構 fixture）
    social_doc = import_file(Path(__file__).resolve().parent / "fixtures" / "sample_social.csv")
    at.session_state["current_doc"] = social_doc
    at.run()
    at.sidebar.radio[0].set_value("② 選定方法與理論").run()
    assert not at.exception

    # 確認第 4 題自動帶入社群與短文本
    assert at.selectbox(key="s2_q4_data_source").value == "social"
    assert at.selectbox(key="s2_q4_text_length").value == "short"

    # 選定未完成的自訂框架卡 → 確認按鈕應被鎖定（disabled=True）
    at.multiselect(key="s2_select_frameworks_guided").select("fw_incomplete_ui_test").run()
    assert not at.exception
    assert at.button(key="s2_confirm_selection_btn").disabled is True
    assert any("品質門檻未通過" in w.value for w in at.warning)

    # 按下「略過品質門檻檢查」 → 記錄於決策紀錄並解鎖確認按鈕
    at.text_input(key="s2_quality_override_reason_input").input("試編前先暫用草稿").run()
    at.button(key="s2_quality_override_btn").click().run()
    assert not at.exception
    assert at.button(key="s2_confirm_selection_btn").disabled is False

    logger = DecisionLogger(tmp_path / "data" / "logs" / "decisions.jsonl")
    skip_recs = logger.filter(
        stage=STAGE_2_METHOD_THEORY,
        action="custom_card_quality_gate_skipped",
    )
    assert len(skip_recs) == 1
    assert skip_recs[0].reason == "試編前先暫用草稿"

