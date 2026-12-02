"""③ 建立編碼表：無規則提醒、納入條件轉規則、框架帶入行為與純函式單元測試。"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.codebook import (
    NormalizationOptions,
    RegexSyntaxError,
    RuleSpec,
    build_keyword_rule,
    codebook_file_path,
    has_enabled_rules,
    load_codebook,
    parse_inclusion_keywords,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.importers import import_file
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")
FIXTURE_INTERVIEW = Path(__file__).resolve().parent / "fixtures" / "sample_interview.txt"


# ── 純函式單元測試 ──────────────────────────────────────────────────────────


def test_build_keyword_rule_strips_dedups_and_uses_default_normalization() -> None:
    rule = build_keyword_rule(["  習慣 ", "", "費用", "習慣", "\t開銷\n", "   "])
    assert rule.kind == "any_of"
    assert rule.enabled is True
    assert rule.is_raw is False
    assert rule.terms == ["習慣", "費用", "開銷"]
    assert rule.normalization == NormalizationOptions()


def test_build_keyword_rule_raises_on_empty_terms() -> None:
    with pytest.raises((ValueError, RegexSyntaxError)):
        build_keyword_rule([])

    with pytest.raises((ValueError, RegexSyntaxError)):
        build_keyword_rule(["", "   ", "\n\t"])


def test_parse_inclusion_keywords_separators_dedup_and_length_filter() -> None:
    assert parse_inclusion_keywords("習慣、費用") == ["習慣", "費用"]
    assert parse_inclusion_keywords("習慣，費用, 習慣 / 開銷／成本 預算\n支出") == [
        "習慣",
        "費用",
        "開銷",
        "成本",
        "預算",
        "支出",
    ]
    assert parse_inclusion_keywords("「習慣」、「費用」") == ["習慣", "費用"]
    assert parse_inclusion_keywords("12345678") == ["12345678"]

    # 空白、超過 8 字或含句子標點者不視為短關鍵詞
    assert parse_inclusion_keywords("") == []
    assert parse_inclusion_keywords("   \n\t ") == []
    assert parse_inclusion_keywords("123456789") == []
    assert parse_inclusion_keywords("習慣、這是一段超過八個字的條件說明") == []
    assert parse_inclusion_keywords("當受訪者提到日常開銷時皆須編入。") == []
    assert parse_inclusion_keywords("提到就編。") == []


def test_has_enabled_rules() -> None:
    assert has_enabled_rules([]) is False
    assert has_enabled_rules([RuleSpec(kind="any_of", terms=["習慣"], enabled=False)]) is False
    assert (
        has_enabled_rules(
            [
                RuleSpec(kind="any_of", terms=["習慣"], enabled=False),
                RuleSpec(kind="any_of", terms=["費用"], enabled=True),
            ]
        )
        is True
    )


# ── AppTest 整合測試 ───────────────────────────────────────────────────────


def _seed_stage1_and_stage2_from_fixture(base_dir: Path) -> ProjectPaths:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    doc = import_file(FIXTURE_INTERVIEW)
    save_deidentified_document(doc, paths)

    state = ProjectState(
        last_document_id=doc.document_id,
        stage2_selection=Stage2Selection(
            mode="expert",
            method_card_id="qca_mayring",
            method_card_name="質性內容分析（Mayring）",
            framework_card_ids=["fw_bourdieu_practice"],
            framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
            selection_reason="測試無規則提醒與納入條件建立規則流程。",
        ),
    )
    save_project_state(state, paths.project_state_path)
    return paths


def _radio_formatted_labels(at: AppTest, key: str) -> list[str]:
    radio = at.radio(key=key)
    return list(radio.proto.options)


def test_stage3_no_rule_warning_prefix_and_inclusion_to_rule_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_stage1_and_stage2_from_fixture(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception

    # 建立一個無規則代碼，且在納入條件填入短關鍵詞「學歷、理所當然」
    at.text_input(key="s3_create_code_id").input("habit_edu").run()
    at.text_input(key="s3_create_code_name").input("學歷慣習").run()
    at.text_input(key="s3_create_code_inc").input("學歷、理所當然").run()
    at.button(key="s3_create_code_btn").click().run()
    assert not at.exception

    # ①-1：無規則代碼出現明確 warning，並偵測納入條件中的短關鍵詞
    assert any(
        "還沒有啟用的規則" in w.value
        and "『納入／排除條件』只是寫給人看的說明" in w.value
        and "『規則積木』" in w.value
        for w in at.warning
    )
    assert any("你在納入條件寫了：學歷、理所當然" in info.value for info in at.info)

    # 尚未按下「用這些詞建立規則」前，不應顯示確認區塊
    assert all(ta.key != "s3_kw_terms_area_habit_edu" for ta in at.text_area)

    # ①-2：左側清單上方有 ⚠ 說明 caption，且該代碼標籤含「⚠」
    assert any("⚠ = 尚未設定規則，不會自動比對" in c.value for c in at.caption)
    labels_before = _radio_formatted_labels(at, "s3_code_list_radio")
    assert any("⚠ 學歷慣習" in lb and "0規則" in lb for lb in labels_before)

    # ①-3：「命中與標記」頁籤也顯示簡短 st.info 說明無啟用規則
    assert any(
        "還沒有啟用的規則" in info.value and "規則命中 0 筆" in info.value
        for info in at.info
    )

    # 點擊「用這些詞建立規則」→ 顯示確認流程（可編輯 text_area 與預覽，但尚未存檔）
    at.button(key="s3_inc_to_rule_btn_habit_edu").click().run()
    assert not at.exception

    cb_path = codebook_file_path(paths, "default")
    assert load_codebook(cb_path).get_code("habit_edu").rules == []
    assert at.text_area(key="s3_kw_terms_area_habit_edu").value == "學歷\n理所當然"
    assert all(not (chk.key or "").startswith("s3_kw_chk_") for chk in at.checkbox)
    assert at.text_input(key="s3_kw_rule_reason_habit_edu").value == "由納入條件的詞建立規則"
    assert at.button(key="s3_kw_create_rule_btn_habit_edu").disabled is False
    assert any("出現『學歷／理所當然』" in m.value and "會命中 **1** 段" in m.value for m in at.markdown)

    # 在 text_area 編輯詞彙後仍不會自動存檔，按「建立規則」才存檔
    at.text_area(key="s3_kw_terms_area_habit_edu").set_value("學歷\n理所當然\n念研究所").run()
    assert not at.exception
    assert load_codebook(cb_path).get_code("habit_edu").rules == []

    # 按下「建立規則」→ 存檔、warning 消失、標籤不再含「⚠」
    at.button(key="s3_kw_create_rule_btn_habit_edu").click().run()
    assert not at.exception

    cb_after = load_codebook(cb_path)
    code_after = cb_after.get_code("habit_edu")
    assert len(code_after.rules) == 1
    assert code_after.rules[0].kind == "any_of"
    assert code_after.rules[0].terms == ["學歷", "理所當然", "念研究所"]
    assert not any("還沒有啟用的規則" in w.value for w in at.warning)

    labels_after = _radio_formatted_labels(at, "s3_code_list_radio")
    habit_label = next(lb for lb in labels_after if "學歷慣習" in lb)
    assert "⚠" not in habit_label

    # 停用該規則 → warning 與「⚠」前綴應重新出現
    rule_id = code_after.rules[0].id
    at.button(key=f"s3_rule_toggle_habit_edu_{rule_id}").click().run()
    assert not at.exception
    assert any("還沒有啟用的規則" in w.value for w in at.warning)
    labels_disabled = _radio_formatted_labels(at, "s3_code_list_radio")
    assert any("⚠ 學歷慣習" in lb for lb in labels_disabled)

    # 驗證決策紀錄有記錄 code_rules_updated 與預設理由
    logger = DecisionLogger(paths.decision_log_path)
    recs = logger.filter(stage=STAGE_3_CODEBOOK, action="code_rules_updated")
    assert any(r.reason == "由納入條件的詞建立規則" for r in recs)


def test_stage3_framework_import_does_not_generate_suggested_keywords_or_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_stage1_and_stage2_from_fixture(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception

    # 框架帶入區塊說明僅帶入名稱與定義，不顯示任何建議關鍵詞預覽
    assert any(
        "只帶入概念名稱與定義作為代碼起點" in c.value for c in at.caption
    )
    assert all("建議關鍵詞" not in c.value for c in at.caption)

    # 帶入布迪厄框架卡概念
    at.button(key="s3_fw_import_confirm_btn").click().run()
    assert not at.exception

    cb_path = codebook_file_path(paths, "default")
    cb = load_codebook(cb_path)
    habitus = cb.get_code("habitus")
    assert habitus.rules == []
    assert habitus.suggested_keywords == []
    assert all(c.rules == [] and c.suggested_keywords == [] for c in cb.codes)

    # 代碼卡不顯示任何建議關鍵詞區塊或 checkbox，僅顯示無規則 warning 與 ⚠ 標示
    assert all("建議關鍵詞" not in m.value for m in at.markdown)
    assert all(not (chk.key or "").startswith("s3_kw_chk_") for chk in at.checkbox)
    assert any("還沒有啟用的規則" in w.value for w in at.warning)
    labels = _radio_formatted_labels(at, "s3_code_list_radio")
    assert any("⚠ 慣習 [" in lb for lb in labels)


def test_all_app_pages_render_without_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_stage1_and_stage2_from_fixture(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    assert not at.exception

    for page_label in (
        "① 匯入與去識別化",
        "② 選定方法與理論",
        "③ 建立編碼表",
        "④ 語意擴增",
        "⑤ 分析結果與報告",
    ):
        at.sidebar.radio[0].set_value(page_label).run()
        assert not at.exception, f"頁面「{page_label}」發生例外：{at.exception}"
