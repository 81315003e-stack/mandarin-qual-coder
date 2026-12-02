"""M6 ⑤ 分析結果與報告 Streamlit AppTest 整合測試（無資料、有資料無金鑰、Mock API 與全頁面無例外）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.analysis import load_pinned_quotes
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
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import SONNET, list_memos, record_privacy_consent
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def _seed_stage5_workspace(
    base_dir: Path,
    *,
    method_card_id: str = "ta_braun_clarke",
    method_card_name: str = "主題分析（Braun & Clarke）",
) -> ProjectPaths:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    doc1 = Document(
        document_id="doc_u1",
        title="訪談一（去識別化）",
        source="u1.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="a\nb",
        segments=[
            Segment(
                segment_id="doc_u1:seg_001",
                document_id="doc_u1",
                index=0,
                text="我們家從小就覺得念大學是理所當然的選擇。",
                speaker="[受訪者1]",
                source="u1.txt",
                char_start=0,
                char_end=20,
            ),
            Segment(
                segment_id="doc_u1:seg_002",
                document_id="doc_u1",
                index=1,
                text="進到新環境時其實很格格不入，不太敢主動發言。",
                speaker="[受訪者1]",
                source="u1.txt",
                char_start=21,
                char_end=43,
            ),
        ],
    )
    doc2 = Document(
        document_id="doc_u2",
        title="訪談二（去識別化）",
        source="u2.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="c",
        segments=[
            Segment(
                segment_id="doc_u2:seg_001",
                document_id="doc_u2",
                index=0,
                text="因為周遭朋友都在工作，本來完全沒想過再進修，後來靠學長姐人脈介紹。",
                speaker="[受訪者2]",
                source="u2.txt",
                char_start=0,
                char_end=34,
            ),
        ],
    )
    save_deidentified_document(doc1, paths)
    save_deidentified_document(doc2, paths)

    cb = Codebook(
        project_name="default",
        method_card_id=method_card_id,
        method_card_name=method_card_name,
        selected_document_ids=["doc_u1", "doc_u2"],
        codes=[
            Code(
                id="habitus",
                name="慣習",
                definition="由過往背景內化而成的自然傾向。",
                inclusion="覺得某條路理所當然或沒想過其他選項。",
                exclusion="單純日常瑣事。",
                rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])],
            ),
            Code(
                id="gap",
                name="場域落差",
                definition="進入新場域的不適應感。",
                inclusion="出現格格不入或猶豫發言。",
                exclusion="設備問題。",
                parent_id="habitus",
                rules=[],
            ),
        ],
    )
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(code_id="habitus", document_id="doc_u2", segment_id="doc_u2:seg_001", label="should_code", source="manual"),
            ManualAnnotation(code_id="gap", document_id="doc_u1", segment_id="doc_u1:seg_002", label="should_code", source="llm_accepted"),
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_manual_annotations(ann, annotations_file_path(paths, "default"))
    save_project_state(
        ProjectState(
            last_document_id="doc_u1",
            stage2_selection=Stage2Selection(
                mode="guided",
                method_card_id=method_card_id,
                method_card_name=method_card_name,
                framework_card_ids=[],
                framework_card_names=[],
                selection_reason="測試方法論專屬檢視",
            ),
        ),
        paths.project_state_path,
    )
    return paths


def test_stage5_empty_workspace_renders_without_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    assert not at.exception
    assert any("⑤ 分析結果與報告" in t.value for t in at.title)
    assert any("尚未偵測到" in i.value for i in at.info)


def test_stage5_with_data_no_api_key_local_analysis_pinning_and_manual_memo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_stage5_workspace(tmp_path, method_card_id="ta_braun_clarke")
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    assert not at.exception

    # 頻率不等於重要性提醒存在
    assert any("頻率不等於重要性" in w.value for w in at.warning)
    # 主題分析方法論專屬檢視存在
    assert any("主題地圖" in s.value for s in at.subheader)

    # 釘選代表性引文
    pin_btns = [b for b in at.button if (b.key or "").startswith("s5_pin_habitus_")]
    assert pin_btns
    pin_btns[0].click().run()
    assert not at.exception
    assert len(load_pinned_quotes(paths, "default").items) == 1

    # 離線建立手寫備忘錄
    at.radio(key="s5_memo_create_mode").set_value("研究者完全手寫（純本機離線）").run()
    assert not at.exception
    at.text_area(key="s5_manual_memo_body").input("這是一段離線手寫分析備忘錄。").run()
    at.button(key="s5_create_manual_memo_btn").click().run()
    assert not at.exception
    memos = list_memos(paths, "default")
    assert len(memos) == 1
    assert memos[0].is_ai_assisted is False


def test_stage5_mock_api_memo_draft_verification_and_all_pages_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_stage5_workspace(tmp_path, method_card_id="qca_mayring", method_card_name="質性內容分析（Mayring）")
    record_privacy_consent(paths.decision_log_path)

    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-stage5-ui-5555")

    captured: list[dict[str, Any]] = []

    class FakeStage5Anthropic:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            self.messages = self

        def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            assert kwargs["model"] == SONNET
            assert "temperature" not in kwargs
            payload = {
                "paragraphs": [
                    {
                        "text": "訪談顯示環境影響升學想法，人脈促成轉變。",
                        "citations": [
                            {"segment_id": "doc_u2:seg_001", "quote": "本來完全沒想過再進修"},
                            {"segment_id": "doc_u2:seg_001", "quote": "完全捏造不存在的話"},
                        ],
                    }
                ],
                "open_questions": ["人脈角色在其他受訪者身上是否類似？"],
                "limitations": ["僅 1 段確認標記。"],
            }
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=600,
                    output_tokens=200,
                    cache_creation_input_tokens=300,
                    cache_read_input_tokens=0,
                ),
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeStage5Anthropic)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    assert not at.exception
    assert any("Coding Agenda" in s.value for s in at.subheader)

    # 點擊由 Sonnet 5.5 產生備忘錄草稿
    at.button(key="s5_generate_ai_memo_btn").click().run()
    assert not at.exception
    assert len(captured) == 1
    assert any("引用無法驗證" in w.value for w in at.warning)
    assert any("⚠ 引用無法驗證" in m.value for m in at.markdown)

    memos = list_memos(paths, "default")
    assert len(memos) == 1
    assert memos[0].verified_citations_count == 1
    assert memos[0].unverified_citations_count == 1

    # 測試全部 6 個側邊欄頁面皆無任何例外
    for page_label in (
        "① 匯入與去識別化",
        "② 選定方法與理論",
        "③ 建立編碼表",
        "④ 語意擴增",
        "⑤ 分析結果與報告",
        "⚙ AI 設定（Claude API）",
    ):
        at.sidebar.radio[0].set_value(page_label).run()
        assert not at.exception, f"頁面「{page_label}」發生例外：{at.exception}"
