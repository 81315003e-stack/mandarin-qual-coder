"""M5 ④ 語意擴增 Streamlit AppTest 整合測試（無金鑰、有金鑰 mock 試跑 5 段到審閱與接受、持久化與全頁無例外）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.codebook import (
    Code,
    Codebook,
    RuleSpec,
    annotations_file_path,
    build_segments_index,
    codebook_file_path,
    load_manual_annotations,
    save_codebook,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_4_SEMANTIC, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import (
    EFFORT_HELP_NOTE,
    HAIKU,
    record_privacy_consent,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def _seed_stage4_workspace(base_dir: Path) -> tuple[ProjectPaths, Document]:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    texts = [
        "我們家從小就覺得念大學是理所當然的事情。",
        "自然而然就往設計系發展，從沒覺得有別的選項。",
        "其實一直耳濡目染看著家裡人這樣做，就跟著走了。",
        "那天中午我們只是去巷口吃麵，沒聊到工作。",
        "好像本能反應一樣，看到這種場合我就會自動退後。",
        "我覺得這就是習慣成自然，很難解釋為什麼。",
        "最後一段討論的是下個月的旅遊計畫。",
    ]
    segments: list[Segment] = []
    pos = 0
    for idx, txt in enumerate(texts, start=1):
        segments.append(
            Segment(
                segment_id=f"doc_s4:seg_{idx:03d}",
                document_id="doc_s4",
                index=idx - 1,
                text=txt,
                speaker="[受訪者1]",
                source="s4_test.txt",
                char_start=pos,
                char_end=pos + len(txt),
            )
        )
        pos += len(txt) + 1

    doc = Document(
        document_id="doc_s4",
        title="M5 試跑訪談（去識別化）",
        source="s4_test.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="\n".join(texts),
        segments=segments,
    )
    save_deidentified_document(doc, paths)

    cb = Codebook(
        project_name="default",
        selected_document_ids=[doc.document_id],
        codes=[
            Code(
                id="habitus",
                name="慣習",
                definition="由過往經驗內化而成的自然傾向，把特定選擇視為理所當然。",
                inclusion="出現自然而然、耳濡目染、本能反應、習慣成自然等表達。",
                exclusion="單純描述飲食或旅遊等生活瑣事。",
                rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])],
            )
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"), segments_by_id=build_segments_index([doc]))
    return paths, doc


def test_stage4_page_without_api_key_shows_guidance_and_links_to_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_stage4_workspace(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception
    assert any("④ 語意擴增" in t.value for t in at.title)
    assert any("尚未設定 Claude API 金鑰" in w.value for w in at.warning)

    # 點擊按鈕可導向 ⚙ AI 設定（Claude API）
    at.button(key="s4_goto_ai_settings_btn").click().run()
    assert not at.exception
    assert any("AI 設定" in t.value for t in at.title)


def test_stage4_page_blocks_when_no_code_has_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, doc = _seed_stage4_workspace(tmp_path)
    # 覆寫成只有無定義代碼的編碼簿
    cb_empty_def = Codebook(
        project_name="default",
        selected_document_ids=[doc.document_id],
        codes=[Code(id="no_def", name="無定義代碼", definition="")],
    )
    save_codebook(cb_empty_def, codebook_file_path(paths, "default"))

    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-nodef-0000")

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception
    assert any("定義" in w.value for w in at.warning)


def test_stage4_pilot_5_segments_review_accept_persist_and_all_pages_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, doc = _seed_stage4_workspace(tmp_path)
    record_privacy_consent(paths.decision_log_path)

    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-stage4-ui-1234")

    captured_create: list[dict[str, Any]] = []

    class FakeStage4Anthropic:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            self.messages = self

        def count_tokens(self, **kwargs: Any) -> Any:
            return SimpleNamespace(input_tokens=550)

        def create(self, **kwargs: Any) -> Any:
            captured_create.append(kwargs)
            assert kwargs["model"] == HAIKU
            assert "temperature" not in kwargs
            assert "top_p" not in kwargs
            assert "top_k" not in kwargs
            assert kwargs["output_config"]["effort"] == "low"
            assert kwargs["output_config"]["format"]["type"] == "json_schema"
            assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}

            payload = {
                "judgments": [
                    {
                        "segment_id": "doc_s4:seg_002",
                        "match": True,
                        "confidence": "high",
                        "quote": "自然而然就往設計系發展",
                        "reason": "符合納入條件「自然而然」。",
                    },
                    {
                        "segment_id": "doc_s4:seg_003",
                        "match": True,
                        "confidence": "medium",
                        "quote": "這句是模型捏造的假引文",
                        "reason": "提及耳濡目染。",
                    },
                    {
                        "segment_id": "doc_s4:seg_004",
                        "match": False,
                        "confidence": "high",
                        "quote": "",
                        "reason": "單純描述吃麵，符合排除條件。",
                    },
                    {
                        "segment_id": "doc_s4:seg_005",
                        "match": True,
                        "confidence": "high",
                        "quote": "好像本能反應一樣",
                        "reason": "符合納入條件「本能反應」。",
                    },
                    {
                        "segment_id": "doc_s4:seg_006",
                        "match": True,
                        "confidence": "medium",
                        "quote": "這就是習慣成自然",
                        "reason": "符合納入條件「習慣成自然」。",
                    },
                ]
            }
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=550,
                    output_tokens=260,
                    cache_creation_input_tokens=320,
                    cache_read_input_tokens=0,
                ),
            )

    monkeypatch.setattr(anthropic, "Anthropic", FakeStage4Anthropic)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception

    # 驗證「進階設定」中有 effort 說明文字
    assert any(EFFORT_HELP_NOTE in c.value for c in at.caption)
    # 驗證顯示預計呼叫次數與費用估算
    assert any("預計呼叫 1 次" in c.value for c in at.caption)

    # 執行試跑 5 段
    at.button(key="s4_run_semantic_btn").click().run()
    assert not at.exception
    assert len(captured_create) == 1

    # 未驗證引文（seg_003）的接受按鈕預設應為 disabled
    unverified_accept_btns = [
        b for b in at.button if (b.key or "").endswith("doc_s4:seg_003_accept_btn")
    ]
    assert unverified_accept_btns
    assert unverified_accept_btns[0].disabled is True

    # 接受已驗證引文的候選（seg_002）
    verified_accept_btns = [
        b for b in at.button if (b.key or "").endswith("doc_s4:seg_002_accept_btn")
    ]
    assert verified_accept_btns
    assert verified_accept_btns[0].disabled is False
    verified_accept_btns[0].click().run()
    assert not at.exception

    # 驗證寫入人工標記（source == "llm_accepted"）與決策紀錄（不含原文）
    ann_store = load_manual_annotations(annotations_file_path(paths, "default"), project_name="default")
    acc = next(a for a in ann_store.annotations if a.segment_id == "doc_s4:seg_002")
    assert acc.label == "should_code"
    assert acc.source == "llm_accepted"

    logger = DecisionLogger(paths.decision_log_path)
    s4_logs = logger.filter(stage=STAGE_4_SEMANTIC, action="semantic_candidate_accepted")
    assert len(s4_logs) == 1
    assert s4_logs[0].content["segment_id"] == "doc_s4:seg_002"
    assert doc.segments[1].text not in paths.decision_log_path.read_text(encoding="utf-8")

    # 確認比較報告匯出按鈕存在
    dl_labels = [str(getattr(el, "label", "")) for el in at.get("download_button")]
    assert any("比較報告" in lb for lb in dl_labels)

    # 重新開啟頁面（模擬重新整理）→ 審閱進度仍保留（已接受 = 1）
    at_reloaded = AppTest.from_file(APP_PATH, default_timeout=25)
    at_reloaded.run()
    at_reloaded.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at_reloaded.exception
    accepted_metrics = [m for m in at_reloaded.metric if m.label == "已接受"]
    assert accepted_metrics and str(accepted_metrics[0].value) == "1"

    # 全側邊欄頁面皆無 exception
    for page_label in (
        "① 匯入與去識別化",
        "② 選定方法與理論",
        "③ 建立編碼表",
        "④ 語意擴增",
        "⑤ 分析結果與報告",
        "⚙ AI 設定（Claude API）",
    ):
        at_reloaded.sidebar.radio[0].set_value(page_label).run()
        assert not at_reloaded.exception, f"頁面「{page_label}」發生例外：{at_reloaded.exception}"
