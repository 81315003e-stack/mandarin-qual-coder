"""M7 Streamlit AppTest 整合測試（對應 Done Means #7：全頁面無例外、空專案不崩潰、核心 M7 互動）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.cases import (
    SMALL_N_WARNING_ZH,
    AttributeDefinition,
    CaseAttributesStore,
    CaseRecord,
    load_case_attributes,
    save_case_attributes,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    ManualAnnotation,
    ManualAnnotationStore,
    RuleSpec,
    annotations_file_path,
    codebook_file_path,
    save_codebook,
    save_manual_annotations,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.journal import load_journal_entries
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")

ALL_SIDEBAR_PAGES = (
    "① 匯入與去識別化",
    "② 選定方法與理論",
    "③ 建立編碼表",
    "④ 語意擴增",
    "⑤ 分析結果與報告",
    "👥 案例與屬性",
    "📓 研究日誌",
    "⚙ AI 設定（Claude API）",
)


def _seed_m7_workspace(base_dir: Path) -> ProjectPaths:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    doc1 = Document(
        document_id="doc_u1",
        title="訪談一（去識別化）",
        source="u1.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="我們家從小就覺得念大學是理所當然的。",
        segments=[
            Segment(
                segment_id="doc_u1:seg_001",
                document_id="doc_u1",
                index=0,
                text="我們家從小就覺得念大學是理所當然的。",
                speaker="[受訪者1]",
                source="u1.txt",
                char_start=0,
                char_end=18,
            )
        ],
        metadata={"deidentified": True},
    )
    doc2 = Document(
        document_id="doc_u2",
        title="訪談二（去識別化）",
        source="u2.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="進到新環境時覺得格格不入。",
        segments=[
            Segment(
                segment_id="doc_u2:seg_001",
                document_id="doc_u2",
                index=0,
                text="進到新環境時覺得格格不入。",
                speaker="[受訪者2]",
                source="u2.txt",
                char_start=0,
                char_end=13,
            )
        ],
        metadata={"deidentified": True},
    )
    save_deidentified_document(doc1, paths)
    save_deidentified_document(doc2, paths)

    cb = Codebook(
        project_name="default",
        method_card_id="ta_braun_clarke",
        method_card_name="主題分析（Braun & Clarke）",
        selected_document_ids=["doc_u1", "doc_u2"],
        codes=[
            Code(
                id="habitus",
                name="慣習",
                definition="由過往背景內化而成的自然傾向。\n#####\n代碼卡私人備註",
                inclusion="理所當然",
                exclusion="日常瑣事",
                rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])],
            ),
        ],
    )
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(code_id="habitus", document_id="doc_u2", segment_id="doc_u2:seg_001", label="should_code", source="manual")
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_manual_annotations(ann, annotations_file_path(paths, "default"))
    save_project_state(
        ProjectState(
            last_document_id="doc_u1",
            stage2_selection=Stage2Selection(
                mode="expert",
                method_card_id="ta_braun_clarke",
                method_card_name="主題分析（Braun & Clarke）",
                framework_card_ids=[],
                framework_card_names=[],
                selection_reason="測試 M7",
            ),
        ),
        paths.project_state_path,
    )

    store = CaseAttributesStore(
        project_name="default",
        attributes=[
            AttributeDefinition(
                id="bg",
                name="家庭背景",
                attr_type="categorical",
                options=["勞工家庭", "中產家庭"],
                description="粗分類",
            )
        ],
        cases=[
            CaseRecord(case_id="doc_u1", name="受訪者1", document_ids=["doc_u1"], attributes={"家庭背景": "勞工家庭"}),
            CaseRecord(case_id="doc_u2", name="受訪者2", document_ids=["doc_u2"], attributes={"家庭背景": "中產家庭"}),
        ],
    )
    save_case_attributes(store, paths)

    logger = DecisionLogger(paths.decision_log_path)
    logger.log_decision_point_resolved(
        project_name="default",
        detection_type="high_cooccurrence",
        code_ids=["habitus"],
        choice="keep_separate",
        reason="決定保留作為獨立代碼",
    )
    return paths


def test_m7_all_pages_empty_project_no_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done means #7：完全空白專案（沒有任何資料）切換全部 8 個側邊欄頁面皆不崩潰。"""
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception

    for page_label in ALL_SIDEBAR_PAGES:
        at.sidebar.radio[0].set_value(page_label).run()
        assert not at.exception, f"空專案頁面「{page_label}」發生例外：{at.exception}"


def test_m7_seeded_workspace_cases_journal_and_stage5_compare_ui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done means #7：完整資料下測試 👥 案例與屬性、📓 研究日誌、③ 與 ⑤（含依屬性比較與私人筆記預覽）。"""
    paths = _seed_m7_workspace(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    assert not at.exception

    # 1. 👥 案例與屬性頁面：顯示隱私提醒並可新增數值屬性
    at.sidebar.radio[0].set_value("👥 案例與屬性").run()
    assert not at.exception
    assert any("避免可回推身分的細節" in w.value for w in at.warning)

    at.text_input(key="cases_new_attr_name").input("年資").run()
    at.selectbox(key="cases_new_attr_type").set_value("numeric").run()
    at.button(key="cases_add_attr_btn").click().run()
    assert not at.exception
    loaded_store = load_case_attributes(paths, "default")
    assert any(a.name == "年資" and a.attr_type == "numeric" for a in loaded_store.attributes)

    # 2. 📓 研究日誌頁面：測試「插入私人筆記分隔線」按鈕、新增含私人筆記之日誌，並從決策紀錄一鍵寫反思
    at.sidebar.radio[0].set_value("📓 研究日誌").run()
    assert not at.exception
    at.text_input(key="journal_new_title_default").input("第一筆反思日誌").run()
    at.text_area(key="journal_new_content_default").input("公開的反思想法。").run()
    at.button(key="journal_new_insert_priv_default").click().run()
    assert not at.exception
    assert "#####" in at.text_area(key="journal_new_content_default").value
    at.text_area(key="journal_new_content_default").input("公開的反思想法。\n#####\n私人筆記不可外流").run()
    at.button(key="journal_new_save_btn_default").click().run()
    assert not at.exception

    reflect_btns = [b for b in at.button if (b.key or "").startswith("journal_reflect_dec_")]
    assert reflect_btns
    reflect_btns[0].click().run()
    assert not at.exception

    entries = load_journal_entries(paths, "default")
    assert len(entries) == 2
    assert any(e.title == "第一筆反思日誌" for e in entries)
    assert any(e.linked_decision_id is not None for e in entries)

    # 3. ⑤ 分析結果與報告：依屬性比較頁籤有 n<3 警示、備忘錄有私人筆記說明
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    assert not at.exception
    assert any(SMALL_N_WARNING_ZH in w.value for w in at.warning)
    assert any("不做任何統計檢定" in i.value for i in at.info)

    # 4. ③ 建立編碼表：偵測到代碼定義中的 ##### 私人筆記並顯示隔離提醒
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    assert any("偵測到私人筆記分隔線" in i.value for i in at.info)

    # 5. 全部 8 個側邊欄頁面皆無例外
    for page_label in ALL_SIDEBAR_PAGES:
        at.sidebar.radio[0].set_value(page_label).run()
        assert not at.exception, f"頁面「{page_label}」發生例外：{at.exception}"
