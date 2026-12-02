"""規則積木編譯、詞形變化（繁簡／全形／康熙部首）、白話說明、raw regex 與 timeout 防護測試。"""

from __future__ import annotations

import pytest

from qualcoder.codebook.models import NormalizationOptions, RuleSpec
from qualcoder.codebook.rules import (
    RegexSyntaxError,
    RegexTimeoutError,
    compile_rule_pattern,
    explain_rule,
    make_raw_rule_from_edit,
    match_code_rules_on_text,
    match_rule_on_text,
    validate_rule,
)


def test_any_of_rule_compile_explain_and_match() -> None:
    rule = RuleSpec(id="r1", kind="any_of", terms=["喘息", "喘口氣"])
    assert explain_rule(rule) == "出現『喘息／喘口氣』"
    pat = compile_rule_pattern(rule)
    assert "喘息" in pat and "喘口氣" in pat

    text = "照顧了半年，總算能喘口氣，希望之後申請喘息服務。"
    spans = match_rule_on_text(rule, text)
    assert len(spans) == 2
    assert spans[0].matched_text == "喘口氣"
    assert text[spans[0].start : spans[0].end] == "喘口氣"
    assert spans[1].matched_text == "喘息"
    assert text[spans[1].start : spans[1].end] == "喘息"


def test_co_occur_and_inline_exclude_plain_explanation_and_matching() -> None:
    rule = RuleSpec(
        id="r_co",
        kind="co_occur",
        terms=["喘息"],
        co_terms=["長照", "長輩"],
        co_distance=20,
        exclude_terms=["托育"],
        exclude_distance=30,
    )
    assert (
        explain_rule(rule)
        == "出現『喘息』，而且前後 20 字內有『長照／長輩』，但前後 30 字內沒有『托育』"
    )

    # 正向命中：A 在 B 後面，距離 20 字內且無「托育」
    t_hit_1 = "家裡照顧長輩真的需要一點喘息空間。"
    s1 = match_rule_on_text(rule, t_hit_1)
    assert len(s1) == 1
    assert s1[0].matched_text == "喘息"
    assert t_hit_1[s1[0].start : s1[0].end] == "喘息"

    # 正向命中：A 在 B 前面，距離 20 字內
    t_hit_2 = "喘息服務對長照家庭幫助很大。"
    s2 = match_rule_on_text(rule, t_hit_2)
    assert len(s2) == 1
    assert s2[0].matched_text == "喘息"

    # 超過距離 20 字：不命中
    t_far = "長輩" + "甲" * 25 + "需要喘息。"
    assert match_rule_on_text(rule, t_far) == []

    # 前後 30 字內出現排除詞「托育」：不算
    t_excl_before = "托育補助讓家屬照顧長輩時有喘息時間。"
    assert match_rule_on_text(rule, t_excl_before) == []

    t_excl_after = "照顧長輩需要喘息，但隔壁在談托育。"
    assert match_rule_on_text(rule, t_excl_after) == []

    # 排除詞超過 30 字外：應正常命中
    t_excl_far = "托育" + "乙" * 35 + "照顧長輩需要喘息空間。"
    s_far = match_rule_on_text(rule, t_excl_far)
    assert len(s_far) == 1
    assert s_far[0].matched_text == "喘息"


def test_standalone_exclude_rule_filters_positive_rules() -> None:
    pos = RuleSpec(id="r_pos", kind="any_of", terms=["喘息"])
    excl = RuleSpec(id="r_excl", kind="exclude", exclude_terms=["托育", "寶寶"], exclude_distance=15)
    assert explain_rule(excl) == "排除：前後 15 字內出現『托育／寶寶』就不算"

    # 單獨執行 exclude 不會產生正向命中
    assert match_rule_on_text(excl, "照顧長輩需要喘息空間") == []

    # 組合比對：含寶寶被排除、不含則命中
    spans_excl, errs1 = match_code_rules_on_text([pos, excl], "照顧寶寶需要喘息一下")
    assert errs1 == []
    assert spans_excl == []

    spans_ok, errs2 = match_code_rules_on_text([pos, excl], "照顧長輩需要喘息一下")
    assert errs2 == []
    assert len(spans_ok) == 1
    assert spans_ok[0].matched_text == "喘息"


def test_normalization_simplified_fullwidth_and_kangxi_radicals_preserve_original_offsets() -> None:
    # 1. 繁簡轉換（OpenCC）
    rule_simp_on = RuleSpec(
        id="r_simp_on",
        kind="any_of",
        terms=["長輩"],
        normalization=NormalizationOptions(convert_simplified=True),
    )
    rule_simp_off = RuleSpec(
        id="r_simp_off",
        kind="any_of",
        terms=["長輩"],
        normalization=NormalizationOptions(convert_simplified=False),
    )
    simp_text = "每天照顾长辈很辛苦，但家人互相支持。"
    spans = match_rule_on_text(rule_simp_on, simp_text)
    assert len(spans) == 1
    assert spans[0].matched_text == "长辈"  # 回報原文引句
    assert simp_text[spans[0].start : spans[0].end] == "长辈"  # 回報原文 offset
    assert match_rule_on_text(rule_simp_off, simp_text) == []

    # 2. 全形／半形統一
    rule_fw_on = RuleSpec(
        id="r_fw_on",
        kind="any_of",
        terms=["AI"],
        normalization=NormalizationOptions(normalize_fullwidth=True),
    )
    rule_fw_off = RuleSpec(
        id="r_fw_off",
        kind="any_of",
        terms=["AI"],
        normalization=NormalizationOptions(normalize_fullwidth=False),
    )
    fw_text = "我們討論了ＡＩ在教學上的應用。"
    fw_spans = match_rule_on_text(rule_fw_on, fw_text)
    assert len(fw_spans) == 1
    assert fw_spans[0].matched_text == "ＡＩ"
    assert fw_text[fw_spans[0].start : fw_spans[0].end] == "ＡＩ"
    assert match_rule_on_text(rule_fw_off, fw_text) == []

    # 3. 康熙部首異體（U+2F00 ⼀ -> 一、U+2F63 ⽣ -> 生）
    rule_rad_on = RuleSpec(
        id="r_rad_on",
        kind="any_of",
        terms=["一生"],
        normalization=NormalizationOptions(fix_radicals=True),
    )
    rule_rad_off = RuleSpec(
        id="r_rad_off",
        kind="any_of",
        terms=["一生"],
        normalization=NormalizationOptions(fix_radicals=False),
    )
    rad_text = "這是我\u2f00\u2f63難忘的經歷。"
    rad_spans = match_rule_on_text(rule_rad_on, rad_text)
    assert len(rad_spans) == 1
    assert rad_spans[0].matched_text == "\u2f00\u2f63"
    assert rad_text[rad_spans[0].start : rad_spans[0].end] == "\u2f00\u2f63"
    assert match_rule_on_text(rule_rad_off, rad_text) == []


def test_raw_regex_manual_edit_and_invalid_regex_error_handling() -> None:
    base = RuleSpec(id="r_base", kind="any_of", terms=["慣習"])
    edited = make_raw_rule_from_edit(base, r"理所當然|想都沒想過")
    assert edited.is_raw is True
    assert edited.kind == "raw"
    assert explain_rule(edited) == "已手動編輯"

    spans = match_rule_on_text(edited, "我們家覺得這件事理所當然。")
    assert len(spans) == 1
    assert spans[0].matched_text == "理所當然"

    # 無效 regex 應清楚回報錯誤而不當掉
    invalid = RuleSpec(id="r_bad", kind="raw", is_raw=True, raw_pattern="[unclosed(")
    check = validate_rule(invalid)
    assert check.valid is False
    assert check.error is not None and "語法錯誤" in check.error

    with pytest.raises(RegexSyntaxError):
        match_rule_on_text(invalid, "測試文字")

    # 在多規則比對中，無效規則回報錯誤但不影響其他有效規則
    good = RuleSpec(id="r_good", kind="any_of", terms=["測試"])
    spans2, errors = match_code_rules_on_text([invalid, good], "這是一段測試文字")
    assert len(spans2) == 1
    assert spans2[0].matched_text == "測試"
    assert len(errors) == 1
    assert errors[0].rule_id == "r_bad"
    assert errors[0].error_type == "syntax"


def test_catastrophic_backtracking_triggers_timeout_protection() -> None:
    evil = RuleSpec(id="r_evil", kind="raw", is_raw=True, raw_pattern=r"(a|aa)+b")
    payload = "a" * 35 + "c"

    with pytest.raises(RegexTimeoutError):
        match_rule_on_text(evil, payload, timeout=0.02)

    spans, errors = match_code_rules_on_text([evil], payload, timeout=0.02)
    assert spans == []
    assert len(errors) == 1
    assert errors[0].rule_id == "r_evil"
    assert errors[0].error_type == "timeout"
    assert "逾時" in errors[0].message
