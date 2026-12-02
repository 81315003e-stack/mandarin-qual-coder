"""② 選定方法與理論的專案狀態持久化與決策紀錄測試。"""

from __future__ import annotations

import json
from pathlib import Path

from qualcoder.cards import FrameworkCard, FrameworkConstruct, evaluate_card_quality
from qualcoder.decision_log import STAGE_2_METHOD_THEORY, DecisionLogger
from qualcoder.project_state import (
    ProjectState,
    Stage2Selection,
    load_project_state,
    save_project_state,
)


def test_stage2_selection_persists_project_state_and_decision_log(tmp_path: Path) -> None:
    state_path = tmp_path / "data" / "project_state.json"
    log_path = tmp_path / "data" / "logs" / "decisions.jsonl"

    # 尚未建立檔案時回傳空白狀態
    initial = load_project_state(state_path)
    assert initial.stage2_selection is None

    selection = Stage2Selection(
        mode="guided",
        method_card_id="qca_mayring",
        method_card_name="質性內容分析（Mayring）",
        framework_card_ids=["fw_bourdieu_practice"],
        framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
        selection_reason="欲結合布迪厄資本與場域概念進行演繹＋歸納混合編碼，Mayring 流程最清晰。",
        questionnaire_answers={
            "question_type": "test_framework",
            "goal": "compare_extend_theory",
            "has_framework": "yes_deductive",
            "data_source": "interview",
            "doc_count_level": "medium",
            "text_length": "long",
            "epistemology": "skip",
        },
        recommended_method_ids=["qca_mayring", "ta_braun_clarke"],
    )
    saved_path = save_project_state(
        ProjectState(last_document_id="doc_demo_01", stage2_selection=selection),
        state_path,
    )
    assert saved_path == state_path
    assert state_path.exists()

    # 驗證重新載入與 JSON 內容完整（供 M3 讀取）
    reloaded = load_project_state(state_path)
    assert reloaded.last_document_id == "doc_demo_01"
    assert reloaded.stage2_selection is not None
    assert reloaded.stage2_selection.method_card_id == "qca_mayring"
    assert reloaded.stage2_selection.framework_card_ids == ["fw_bourdieu_practice"]
    assert "布迪厄" in reloaded.stage2_selection.selection_reason

    raw_json = json.loads(state_path.read_text(encoding="utf-8"))
    assert raw_json["stage2_selection"]["method_card_id"] == "qca_mayring"

    # 寫入決策紀錄並驗證 JSONL 與 Markdown 匯出
    logger = DecisionLogger(log_path)
    rec = logger.log_stage2_selection(
        mode=selection.mode,
        method_card_id=selection.method_card_id,
        method_card_name=selection.method_card_name,
        framework_card_ids=selection.framework_card_ids,
        framework_card_names=selection.framework_card_names,
        selection_reason=selection.selection_reason,
        questionnaire_answers=selection.questionnaire_answers,
        recommended_method_ids=selection.recommended_method_ids,
        project_state_path=str(state_path),
    )
    assert rec.stage == STAGE_2_METHOD_THEORY
    assert rec.action == "stage2_method_theory_confirm"

    stage2_recs = logger.filter(stage=STAGE_2_METHOD_THEORY)
    assert len(stage2_recs) == 1
    assert stage2_recs[0].content["framework_card_ids"] == ["fw_bourdieu_practice"]
    md = logger.export_markdown()
    assert "stage2_method_theory_confirm" in md
    assert "布迪厄" in md


def test_quality_gate_override_is_logged_to_decision_log(tmp_path: Path) -> None:
    log_path = tmp_path / "data" / "logs" / "decisions.jsonl"
    logger = DecisionLogger(log_path)

    incomplete = FrameworkCard(
        id="fw_draft_skip_test",
        name="草稿框架",
        discipline="社會學",
        constructs=[FrameworkConstruct(id="k1", name="概念甲", definition="")],
        references=[],
        source_type="custom",
    )
    chk = evaluate_card_quality(incomplete)
    assert chk.passed is False

    rec = logger.log_quality_gate_override(
        quality_results=[chk],
        reason="先進入試編觀察文本後再補齊概念定義與文獻出處",
    )
    assert rec.stage == STAGE_2_METHOD_THEORY
    assert rec.action == "custom_card_quality_gate_skipped"
    assert rec.content["skipped_cards"][0]["card_id"] == "fw_draft_skip_test"
    assert len(rec.content["skipped_cards"][0]["issues"]) == 2
