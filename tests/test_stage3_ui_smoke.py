"""③ 建立編碼表（M3 專家模式）Streamlit AppTest 煙霧與互動測試（全於 tmp_path 執行）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.codebook import codebook_file_path, load_codebook
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def _seed_stage1_and_stage2(base_dir: Path) -> ProjectPaths:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    doc = Document(
        document_id="doc_fake_01",
        title="虛構訪談甲",
        source="fake_01.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id="doc_fake_01:seg_001",
                document_id="doc_fake_01",
                index=0,
                text="我們家從小就覺得讀大學是理所當然的事情。",
                speaker="[受訪者1]",
                source="fake_01.txt",
                char_start=0,
                char_end=20,
            ),
            Segment(
                segment_id="doc_fake_01:seg_002",
                document_id="doc_fake_01",
                index=1,
                text="那篇報導提到托育補助，但和長輩照顧無關。",
                speaker="[受訪者1]",
                source="fake_01.txt",
                char_start=21,
                char_end=41,
            ),
        ],
    )
    save_deidentified_document(doc, paths)

    state = ProjectState(
        last_document_id=doc.document_id,
        stage2_selection=Stage2Selection(
            mode="expert",
            method_card_id="qca_mayring",
            method_card_name="質性內容分析（Mayring）",
            framework_card_ids=["fw_bourdieu_practice"],
            framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
            selection_reason="以布迪厄框架進行演繹＋歸納編碼測試。",
        ),
    )
    save_project_state(state, paths.project_state_path)
    return paths


def test_stage3_prompts_when_stage1_and_stage2_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    assert any("③ 建立編碼表" in t.value for t in at.title)
    assert any("② 選定方法與理論" in w.value for w in at.warning)
    assert any("① 匯入與去識別化" in w.value for w in at.warning)


def test_stage3_expert_workflow_framework_import_rules_hits_and_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_stage1_and_stage2(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception

    # 頁面上方應顯示 ② 選擇的方法論與框架
    metric_values = [m.value for m in at.metric]
    assert any("質性內容分析" in str(v) for v in metric_values)
    assert any("布迪厄實踐理論" in str(v) for v in metric_values)

    # 一鍵確認帶入布迪厄框架卡概念為初始代碼
    at.button(key="s3_fw_import_confirm_btn").click().run()
    assert not at.exception

    cb_path = codebook_file_path(paths, "default")
    assert cb_path.exists()
    cb = load_codebook(cb_path)
    assert len(cb.codes) == 8
    assert cb.codes[0].id == "habitus"
    assert cb.codes[0].suggested_keywords == []
    assert cb.codes[0].rules == []  # 規則預設空白，不自動啟用

    # 為 habitus 新增一條規則積木（「包含任一詞：理所當然」）
    at.text_input(key="s3_new_rule_terms_habitus").input("理所當然").run()
    assert not at.exception
    at.button(key="s3_add_rule_btn_habitus").click().run()
    assert not at.exception

    cb_after_rule = load_codebook(cb_path)
    habitus = cb_after_rule.get_code("habitus")
    assert len(habitus.rules) == 1
    assert habitus.rules[0].terms == ["理所當然"]
    rule_id = habitus.rules[0].id

    # 測試專家手動編輯無效 raw regex：顯示清楚錯誤訊息且不當機
    at.text_input(key=f"s3_raw_regex_input_habitus_{rule_id}").set_value("[unclosed").run()
    at.button(key=f"s3_raw_regex_apply_habitus_{rule_id}").click().run()
    assert not at.exception
    assert any("語法錯誤" in e.value for e in at.error)

    # 測試專家手動編輯有效 raw regex：標記為 raw、白話說明顯示「已手動編輯」
    at.text_input(key=f"s3_raw_regex_input_habitus_{rule_id}").set_value("理所當然|從小就覺得").run()
    at.button(key=f"s3_raw_regex_apply_habitus_{rule_id}").click().run()
    assert not at.exception
    cb_after_raw = load_codebook(cb_path)
    assert cb_after_raw.get_code("habitus").rules[0].is_raw is True

    # 測試即時命中頁面手動標記「這是誤抓」與「應該編這個代碼」
    at.button(key="s3_mark_fp_habitus_doc_fake_01:seg_001").click().run()
    assert not at.exception
    at.button(key="s3_ann_pos_habitus_doc_fake_01:seg_002").click().run()
    assert not at.exception

    # 新增一個歸納代碼，再測試需確認之刪除流程
    at.text_input(key="s3_create_code_id").input("care_support").run()
    at.text_input(key="s3_create_code_name").input("照顧支持").run()
    at.button(key="s3_create_code_btn").click().run()
    assert not at.exception

    cb_after_create = load_codebook(cb_path)
    assert cb_after_create.get_code("care_support").origin == "inductive"

    # 刪除未勾選確認前應為停用，勾選後可刪除並寫入決策紀錄
    assert at.button(key="s3_del_confirm_btn_care_support").disabled is True
    at.checkbox(key="s3_del_confirm_chk_care_support").check().run()
    at.button(key="s3_del_confirm_btn_care_support").click().run()
    assert not at.exception
    assert "care_support" not in {c.id for c in load_codebook(cb_path).codes}

    # 確認匯出頁籤呈現去識別化提醒與三個格式下載按鈕
    assert any("去識別化" in w.value for w in at.warning)
    dl_labels = [str(getattr(el, "label", "")) for el in at.get("download_button")]
    assert any("Excel" in lb for lb in dl_labels)
    assert any("YAML" in lb for lb in dl_labels)
    assert any("Markdown" in lb for lb in dl_labels)

    # 驗證決策紀錄有記錄框架帶入、規則變更、新增與刪除代碼
    logger = DecisionLogger(paths.decision_log_path)
    s3_recs = logger.filter(stage=STAGE_3_CODEBOOK)
    actions = {r.action for r in s3_recs}
    assert "framework_concepts_imported" in actions
    assert "code_rules_updated" in actions
    assert "code_created" in actions
    assert "code_deleted" in actions
