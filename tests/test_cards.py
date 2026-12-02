"""卡片庫 Schema 驗證、品質門檻、自訂存取與複製差異紀錄測試。"""

from __future__ import annotations

from pathlib import Path

import pytest

from qualcoder.cards import (
    DRAFT_REVIEW_STATUS,
    CardLoadError,
    CardRepository,
    FrameworkCard,
    FrameworkConstruct,
    MethodCard,
    MethodStage,
    compute_card_diff,
    evaluate_card_quality,
    get_framework_card,
    get_method_card,
    list_framework_cards,
    list_method_cards,
    load_method_card_file,
)
from qualcoder.decision_log import STAGE_2_METHOD_THEORY, DecisionLogger


def test_all_builtin_method_cards_pass_schema_and_quality_gate() -> None:
    cards = list_method_cards()
    ids = [c.id for c in cards]
    assert ids == ["ta_braun_clarke", "qca_mayring", "gt_charmaz"]

    for card in cards:
        assert isinstance(card, MethodCard)
        assert card.review_status == DRAFT_REVIEW_STATUS
        assert card.source_type == "builtin"
        assert len(card.stages) >= 3
        assert all(s.ai_role.strip() for s in card.stages)
        assert len(card.fits_questions) >= 2
        assert len(card.fits_data) >= 2
        assert len(card.not_suitable_for) >= 1
        assert len(card.code_levels) >= 2
        assert len(card.memo_prompts) >= 2
        assert len(card.quality_criteria) >= 2
        assert len(card.pitfalls) >= 2
        assert len(card.references) >= 2

        quality = evaluate_card_quality(card)
        assert quality.passed is True
        assert quality.blocking_issues == []


def test_all_builtin_framework_cards_pass_schema_and_quality_gate() -> None:
    cards = list_framework_cards()
    ids = [c.id for c in cards]
    assert ids == ["fw_bourdieu_practice", "fw_srl_zimmerman"]

    bourdieu = get_framework_card("fw_bourdieu_practice")
    assert bourdieu.review_status == DRAFT_REVIEW_STATUS
    assert bourdieu.core_formula == "[(慣習)(資本)] + 場域 = 實踐"
    assert [c.id for c in bourdieu.constructs] == [
        "habitus",
        "capital_economic",
        "capital_cultural",
        "capital_social",
        "capital_symbolic",
        "field",
        "doxa",
        "symbolic_violence",
    ]
    assert len(bourdieu.references) == 4
    assert evaluate_card_quality(bourdieu).passed is True

    srl = get_framework_card("fw_srl_zimmerman")
    assert srl.review_status == DRAFT_REVIEW_STATUS
    assert srl.discipline == "教育心理學"
    phases = {c.phase for c in srl.constructs}
    assert phases == {"forethought", "performance", "self_reflection"}
    assert len(srl.constructs) == 6
    assert all(c.indicators for c in srl.constructs)
    assert evaluate_card_quality(srl).passed is True


def test_get_card_by_id_raises_key_error_for_unknown() -> None:
    assert get_method_card("gt_charmaz").name == "建構主義紮根理論（Charmaz）"
    with pytest.raises(KeyError):
        get_method_card("nonexistent_method")
    with pytest.raises(KeyError):
        get_framework_card("nonexistent_framework")


def test_invalid_yaml_raises_card_load_error(tmp_path: Path) -> None:
    bad_file = tmp_path / "broken_method.yaml"
    bad_file.write_text("id: broken_card\nname: 缺少核心欄位\n", encoding="utf-8")
    with pytest.raises(CardLoadError):
        load_method_card_file(bad_file)


def test_quality_gate_flags_missing_definition_and_missing_references() -> None:
    draft_card = FrameworkCard(
        id="fw_incomplete_draft",
        name="尚未完成之自訂框架",
        discipline="教育學",
        constructs=[
            FrameworkConstruct(id="c1", name="有定義概念", definition="清楚的界定。"),
            FrameworkConstruct(id="c2", name="缺定義概念", definition="   "),
        ],
        references=[],
        source_type="custom",
    )
    quality = evaluate_card_quality(draft_card)
    assert quality.passed is False
    codes = {issue.code for issue in quality.blocking_issues}
    assert "missing_references" in codes
    assert "missing_construct_definition" in codes
    missing_def_issue = next(i for i in quality.blocking_issues if i.code == "missing_construct_definition")
    assert missing_def_issue.construct_id == "c2"


def test_custom_card_entry_b_save_load_and_protect_builtin_ids(tmp_path: Path) -> None:
    repo = CardRepository(custom_cards_dir=tmp_path / "data" / "cards")
    custom_fw = FrameworkCard(
        id="fw_info_literacy_demo",
        name="資訊判讀實踐框架",
        discipline="圖書資訊學",
        constructs=[
            FrameworkConstruct(
                id="source_check",
                name="來源查核",
                definition="評估資訊發布者背景與證據來源可信度之行動。",
                indicators=["提到查證作者身分", "比對多個獨立來源"],
            )
        ],
        relations=["來源查核有助於降低誤信不實訊息的風險"],
        references=["Demo, A. (2024). Information literacy practice. Example Press."],
        source_type="custom",
    )
    saved_card, saved_path = repo.save_custom_framework_card(custom_fw)
    assert saved_path.exists()
    assert saved_card.source_type == "custom"
    assert saved_card.review_status == DRAFT_REVIEW_STATUS

    reloaded = repo.get_framework_card("fw_info_literacy_demo")
    assert reloaded.name == "資訊判讀實踐框架"
    assert reloaded.source_type == "custom"

    # 不可覆寫內建卡片保留 ID
    collision = custom_fw.model_copy(update={"id": "fw_bourdieu_practice"})
    with pytest.raises(ValueError, match="內建卡片保留名稱"):
        repo.save_custom_framework_card(collision, overwrite=True)


def test_clone_card_entry_c_records_structured_diff_and_decision_log(tmp_path: Path) -> None:
    repo = CardRepository(custom_cards_dir=tmp_path / "data" / "cards")
    logger = DecisionLogger(tmp_path / "data" / "logs" / "decisions.jsonl")

    # 1. 複製並修改方法論卡（移除理論編碼階段、新增一則備忘錄提問）
    orig_gt = repo.get_method_card("gt_charmaz")
    modified_gt = orig_gt.model_copy(
        update={
            "id": "gt_charmaz_abbreviated",
            "name": "精簡版建構主義紮根理論（Charmaz）",
            "stages": [s for s in orig_gt.stages if s.id != "theoretical"],
            "memo_prompts": [*orig_gt.memo_prompts, "受訪者在華人家庭脈絡下如何協商角色期待？"],
        }
    )
    saved_m, saved_m_path, m_diffs = repo.clone_and_save_card(
        orig_gt,
        modified_gt,
        modification_reason="本研究為單次探索性訪談，僅進行初始與聚焦編碼，不發展形式理論編碼。",
    )
    assert saved_m_path.exists()
    assert saved_m.based_on == "gt_charmaz"
    assert "單次探索性訪談" in saved_m.modification_reason
    diff_fields = {d.field: d.change_type for d in m_diffs}
    assert diff_fields["stages.theoretical"] == "removed"
    assert diff_fields["memo_prompts"] == "modified"
    assert diff_fields["name"] == "modified"

    # 重新由磁碟讀取，確認差異紀錄完整保存於 YAML
    reloaded_m = repo.get_method_card("gt_charmaz_abbreviated")
    assert reloaded_m.based_on == "gt_charmaz"
    assert any(d.field == "stages.theoretical" and d.change_type == "removed" for d in reloaded_m.modifications)

    # 寫入決策紀錄
    rec = logger.log_custom_card_cloned(
        card_kind="method",
        source_card_id=orig_gt.id,
        new_card_id=saved_m.id,
        new_card_name=saved_m.name,
        diffs=m_diffs,
        modification_reason=saved_m.modification_reason,
        saved_path=str(saved_m_path),
    )
    assert rec.stage == STAGE_2_METHOD_THEORY
    assert rec.action == "custom_card_cloned"
    assert rec.content["based_on"] == "gt_charmaz"
    assert rec.content["diff_count"] == len(m_diffs)
    assert any(d["field"] == "stages.theoretical" for d in rec.content["modifications"])

    # 2. 複製並修改框架卡（新增概念、修改定義、移除概念）
    orig_fw = repo.get_framework_card("fw_bourdieu_practice")
    kept = [c for c in orig_fw.constructs if c.id != "doxa"]
    kept[0] = kept[0].model_copy(update={"definition": "調整後的慣習操作化定義（專注於數位學習慣習）。"})
    kept.append(
        FrameworkConstruct(
            id="digital_capital",
            name="數位資本",
            definition="行動者掌握數位工具、資訊檢索與線上協作之累積能力與資源。",
            indicators=["熟練運用生成式工具輔助學習"],
        )
    )
    modified_fw = orig_fw.model_copy(
        update={
            "id": "fw_bourdieu_digital",
            "name": "布迪厄實踐理論（數位擴充版）",
            "constructs": kept,
        }
    )
    fw_diffs = compute_card_diff(orig_fw, modified_fw)
    fw_diff_map = {d.field: d.change_type for d in fw_diffs}
    assert fw_diff_map["constructs.doxa"] == "removed"
    assert fw_diff_map["constructs.habitus"] == "modified"
    assert fw_diff_map["constructs.digital_capital"] == "added"
