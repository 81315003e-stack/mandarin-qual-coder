"""規則式方法論推薦引擎測試（涵蓋 7 種代表性研究情境與 ① 資料特性自動萃取）。"""

from __future__ import annotations

from pathlib import Path

from qualcoder.importers import import_file, import_txt
from qualcoder.recommender import (
    RECOMMENDATION_RULES,
    QuestionnaireAnswers,
    extract_data_profile_from_document,
    recommend_methods,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def test_scenario_1_social_short_text_warns_against_grounded_theory() -> None:
    """情境 1：社群短文本＋無框架＋找主題 → 推薦 TA／QCA，並明確警示紮根理論逐行編碼不適合短文本。"""
    answers = QuestionnaireAnswers(
        question_type="describe_what",
        goal="find_themes",
        has_framework="no",
        data_source="social",
        doc_count_level="medium",
        text_length="short",
        epistemology="skip",
    )
    result = recommend_methods(answers)

    assert 1 <= len(result.recommended) <= 3
    rec_ids = [r.card_id for r in result.recommended]
    assert rec_ids[0] == "ta_braun_clarke"
    assert "qca_mayring" in rec_ids
    assert "gt_charmaz" not in rec_ids

    # 整體提醒與 gt_charmaz 評估皆須含「逐行編碼不適合短文本」警示
    assert any("逐行編碼" in w and "短文本" in w for w in result.global_warnings)
    gt_eval = next(e for e in result.all_evaluations if e.card_id == "gt_charmaz")
    assert gt_eval.warnings
    assert any("逐行編碼" in w and "短文本" in w for w in gt_eval.warnings)


def test_scenario_2_deductive_framework_recommends_qca_first() -> None:
    """情境 2：有既定演繹框架＋檢驗框架 → 優先推薦演繹友善的質性內容分析（Mayring）。"""
    answers = QuestionnaireAnswers(
        question_type="test_framework",
        goal="compare_extend_theory",
        has_framework="yes_deductive",
        data_source="interview",
        doc_count_level="medium",
        text_length="long",
        epistemology="skip",
    )
    result = recommend_methods(answers)

    assert 1 <= len(result.recommended) <= 3
    assert result.recommended[0].card_id == "qca_mayring"
    assert any("演繹" in r for r in result.recommended[0].reasons)

    gt_eval = next(e for e in result.all_evaluations if e.card_id == "gt_charmaz")
    assert gt_eval.score < 0
    assert gt_eval.warnings


def test_scenario_3_inductive_long_interview_build_theory_recommends_charmaz() -> None:
    """情境 3：深度訪談長文本＋理解如何發生＋建構理論＋建構主義＋無框架 → 優先推薦建構主義紮根理論。"""
    answers = QuestionnaireAnswers(
        question_type="understand_how",
        goal="build_theory",
        has_framework="no",
        data_source="interview",
        doc_count_level="medium",
        text_length="long",
        epistemology="constructivist",
    )
    result = recommend_methods(answers)

    assert result.recommended[0].card_id == "gt_charmaz"
    assert result.recommended[0].fit_level == "高度推薦"
    assert result.recommended[0].warnings == []
    assert result.recommended[0].reasons
    assert result.recommended[0].caveats


def test_scenario_4_interview_find_themes_skip_epistemology_recommends_ta() -> None:
    """情境 4：訪談中等篇幅＋找主題＋無框架＋略過知識論立場 → 優先推薦主題分析，且不觸發知識論規則。"""
    answers = QuestionnaireAnswers(
        question_type="describe_what",
        goal="find_themes",
        has_framework="no",
        data_source="interview",
        doc_count_level="small",
        text_length="medium",
        epistemology="skip",
    )
    result = recommend_methods(answers)

    assert result.recommended[0].card_id == "ta_braun_clarke"
    for ev in result.all_evaluations:
        assert not any(rid.startswith("epi_") for rid in ev.matched_rule_ids)


def test_scenario_5_large_social_short_text_realist_recommends_qca_first() -> None:
    """情境 5：大量社群短文本＋描述現象＋偏現實主義 → 優先推薦規則導向的質性內容分析。"""
    answers = QuestionnaireAnswers(
        question_type="describe_what",
        goal="describe_phenomenon",
        has_framework="no",
        data_source="social",
        doc_count_level="large",
        text_length="short",
        epistemology="realist",
    )
    result = recommend_methods(answers)

    assert result.recommended[0].card_id == "qca_mayring"
    assert result.recommended[0].fit_level == "高度推薦"
    assert "gt_charmaz" not in [r.card_id for r in result.recommended]


def test_scenario_6_hybrid_framework_interview_recommends_ta_and_qca_with_sensitizing_note() -> None:
    """情境 6：訪談長文本＋混合框架（如布迪厄）＋對照擴充理論 → TA 與 QCA 居前二，並對紮根理論附敏感化概念提醒。"""
    answers = QuestionnaireAnswers(
        question_type="understand_how",
        goal="compare_extend_theory",
        has_framework="yes_flexible",
        data_source="interview",
        doc_count_level="medium",
        text_length="long",
        epistemology="skip",
    )
    result = recommend_methods(answers)

    top_two = {r.card_id for r in result.recommended[:2]}
    assert top_two == {"ta_braun_clarke", "qca_mayring"}
    gt_eval = next(e for e in result.all_evaluations if e.card_id == "gt_charmaz")
    assert any("敏感化概念" in c for c in gt_eval.caveats)


def test_scenario_7_social_short_text_even_when_building_theory_still_warns_gt() -> None:
    """情境 7：即使目標為建構理論，只要資料是社群短文本，仍警示紮根理論逐行編碼不適合短文本，且無警示方案優先排序。"""
    answers = QuestionnaireAnswers(
        question_type="understand_how",
        goal="build_theory",
        has_framework="no",
        data_source="social",
        doc_count_level="medium",
        text_length="short",
        epistemology="skip",
    )
    result = recommend_methods(answers)

    assert result.recommended[0].card_id == "ta_braun_clarke"
    gt_eval = next(e for e in result.all_evaluations if e.card_id == "gt_charmaz")
    assert gt_eval.fit_level == "謹慎評估"
    assert any("逐行編碼" in w and "短文本" in w for w in gt_eval.warnings)


def test_every_recommendation_always_includes_reasons_and_caveats_and_is_deterministic() -> None:
    """規則表非空、結果可完全重現，且每張推薦卡皆附推薦理由與不適合之處。"""
    assert len(RECOMMENDATION_RULES) >= 20
    answers = QuestionnaireAnswers(
        question_type="explain_why",
        goal="compare_extend_theory",
        has_framework="yes_deductive",
        data_source="mixed",
        doc_count_level="large",
        text_length="medium",
        epistemology="realist",
    )
    r1 = recommend_methods(answers)
    r2 = recommend_methods(answers)
    assert r1.model_dump() == r2.model_dump()
    assert 1 <= len(r1.recommended) <= 3
    for rec in r1.recommended:
        assert len(rec.reasons) >= 1
        assert len(rec.caveats) >= 1


def test_extract_data_profile_from_stage1_documents() -> None:
    """驗證從 ① 匯入的訪談與社群虛構資料可正確萃取資料類型與平均段落長度。"""
    social_doc = import_file(FIXTURES_DIR / "sample_social.csv")
    social_profile = extract_data_profile_from_document(social_doc)
    assert social_profile.data_source == "social"
    assert social_profile.segment_count == len(social_doc.segments)
    assert social_profile.avg_segment_length > 0
    assert social_profile.inferred_text_length == "short"

    long_interview = import_txt(
        "受訪者：" + ("這是一段非常詳細的深度訪談敘事內容，描述成長歷程與學習策略的轉變。" * 10),
        source="long_interview.txt",
    )
    interview_profile = extract_data_profile_from_document(long_interview)
    assert interview_profile.data_source == "interview"
    assert interview_profile.inferred_text_length == "long"
