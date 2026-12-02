"""M4 Streamlit AppTest 整合測試：AI 設定頁、③ 引導模式步驟 1→6 全流程與全頁面無例外。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest
from streamlit.testing.v1 import AppTest

from qualcoder.codebook import codebook_file_path, load_codebook
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import SONNET, mask_key
from qualcoder.llm.hints import HINT_MAX_TOKENS
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def _seed_guided_project(base_dir: Path) -> ProjectPaths:
    paths = ProjectPaths(base_dir=base_dir)
    paths.ensure_dirs()

    doc = Document(
        document_id="doc_guided_01",
        title="引導測試訪談",
        source="guided_01.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id="doc_guided_01:seg_001",
                document_id="doc_guided_01",
                index=0,
                text="我們家從小就覺得念大學是理所當然的事情，沒想過別條路。",
                speaker="[受訪者1]",
                source="guided_01.txt",
                char_start=0,
                char_end=28,
            ),
            Segment(
                segment_id="doc_guided_01:seg_002",
                document_id="doc_guided_01",
                index=1,
                text="為了準備申請，家裡買了很多參考書也幫我安排家教。",
                speaker="[受訪者1]",
                source="guided_01.txt",
                char_start=29,
                char_end=53,
            ),
            Segment(
                segment_id="doc_guided_01:seg_003",
                document_id="doc_guided_01",
                index=2,
                text="跟學長姐聊過之後，我才知道原來有這些人脈與資訊管道。",
                speaker="[受訪者2]",
                source="guided_01.txt",
                char_start=54,
                char_end=80,
            ),
        ],
    )
    save_deidentified_document(doc, paths)

    state = ProjectState(
        last_document_id=doc.document_id,
        stage2_selection=Stage2Selection(
            mode="guided",
            method_card_id="qca_mayring",
            method_card_name="質性內容分析（Mayring）",
            framework_card_ids=["fw_bourdieu_practice"],
            framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
            selection_reason="以引導模式測試 M4 完整步驟 1 至 6。",
        ),
    )
    save_project_state(state, paths.project_state_path)
    return paths


def test_ai_settings_page_apptest_validate_save_budget_and_no_key_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("MONTHLY_BUDGET_USD", raising=False)
    monkeypatch.delenv("BUDGET_RESET_DAY", raising=False)

    valid_key = "sk-ant-api03-valid-test-key-a1b2"
    invalid_key = "sk-ant-api03-bad-key-0000"

    class FakeAnthropic:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            self.messages = self

        def count_tokens(self, **kwargs: Any) -> Any:
            if self.api_key == invalid_key:
                fake_resp = SimpleNamespace(request=SimpleNamespace(), status_code=401, headers={})
                raise anthropic.AuthenticationError(
                    message="bad key",
                    response=fake_resp,  # type: ignore[arg-type]
                    body={},
                )
            return SimpleNamespace(input_tokens=4)

    monkeypatch.setattr(anthropic, "Anthropic", FakeAnthropic)

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    at.sidebar.radio[0].set_value("⚙ AI 設定（Claude API）").run()
    assert not at.exception
    assert any("AI 設定" in t.value for t in at.title)

    # 1. 貼上無效金鑰 → 顯示「金鑰無效」且不存檔
    at.text_input(key="ai_api_key_input").input(invalid_key).run()
    at.button(key="ai_test_and_save_btn").click().run()
    assert not at.exception
    assert any("金鑰無效" in e.value for e in at.error)
    assert not (tmp_path / ".env").exists()

    # 2. 貼上有效金鑰並存到本機 .env → 成功儲存、顯示遮罩、絕不顯示完整金鑰
    at.text_input(key="ai_api_key_input").set_value(valid_key).run()
    at.radio(key="ai_key_storage_choice").set_value(
        "記在這台電腦（存在專案資料夾的 .env，不會上傳到 GitHub）"
    ).run()
    at.button(key="ai_test_and_save_btn").click().run()
    assert not at.exception
    assert (tmp_path / ".env").exists()

    metric_vals = [str(m.value) for m in at.metric]
    assert mask_key(valid_key) in metric_vals
    assert all(valid_key not in str(m.value) for m in at.metric)
    assert all(valid_key not in str(md.value) for md in at.markdown)

    # 3. 儲存預算與週期起始日
    at.number_input(key="ai_monthly_budget_input").set_value(15.0).run()
    at.number_input(key="ai_budget_reset_day_input").set_value(15).run()
    at.button(key="ai_save_budget_btn").click().run()
    assert not at.exception
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MONTHLY_BUDGET_USD=15" in env_text
    assert "BUDGET_RESET_DAY=15" in env_text

    # 4. 移除金鑰
    at.button(key="ai_remove_key_btn").click().run()
    assert not at.exception
    assert "ANTHROPIC_API_KEY" not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_stage3_guided_mode_steps_1_to_6_and_all_pages_without_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _seed_guided_project(tmp_path)
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception

    # 因 ② 選 guided，預設應為引導模式且停在步驟 1/6
    assert at.radio(key="s3_mode_radio").value == "引導模式"
    assert any("步驟 1/6" in m.value for m in at.markdown)

    # 步驟 1：帶入框架概念（只帶名稱與定義，不產生關鍵詞建議或規則）
    at.button(key="s3g_step1_confirm_import_btn").click().run()
    assert not at.exception
    cb = load_codebook(codebook_file_path(paths, "default"))
    assert len(cb.codes) == 8
    assert all(c.rules == [] for c in cb.codes)

    # 前進步驟 2：抽樣試編
    at.button(key="s3g_footer_next_btn").click().run()
    assert not at.exception
    assert any("步驟 2/6" in m.value for m in at.markdown)

    # 未設定 API key 時「給我提示」按鈕應 disabled
    assert at.button(key="s3g_hint_btn_disabled").disabled is True

    # 建立新代碼（需填定義）、標記「這段很難判斷」、完成本輪試編
    cur_seg_id = "doc_guided_01:seg_001"
    # 找到實際顯示的段落 id（由新代碼輸入欄位 key 推得）
    new_name_inputs = [ti for ti in at.text_input if (ti.key or "").startswith("s3g_pilot_new_code_name_")]
    assert new_name_inputs
    cur_seg_id = new_name_inputs[0].key.replace("s3g_pilot_new_code_name_", "")

    at.text_input(key=f"s3g_pilot_new_code_name_{cur_seg_id}").input("家庭預設期待").run()
    at.text_area(key=f"s3g_pilot_new_code_def_{cur_seg_id}").input("把特定升學路線視為無須討論的自然選擇。").run()
    at.button(key=f"s3g_pilot_create_code_btn_{cur_seg_id}").click().run()
    assert not at.exception

    at.button(key=f"s3g_mark_borderline_{cur_seg_id}").click().run()
    assert not at.exception

    # 測試模擬 API key 下按「給我提示」：先完成隱私同意確認，再呼叫 mock Sonnet 5.5
    class FakeHintAnthropic:
        def __init__(self, api_key: str) -> None:
            self.messages = self

        def create(self, **kwargs: Any) -> Any:
            assert kwargs["model"] == SONNET
            assert kwargs["max_tokens"] == HINT_MAX_TOKENS and kwargs["output_config"] == {"effort": "low"}
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="text",
                        text="1. 這段裡參與者把哪些事視為理所當然？\n2. 這個想法和家庭背景有何連結（留意是否與慣習有關）？",
                    )
                ],
                usage=SimpleNamespace(input_tokens=300, output_tokens=80),
            )

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-guided-5678")
    monkeypatch.setattr(anthropic, "Anthropic", FakeHintAnthropic)
    at.run()
    assert not at.exception

    at.checkbox(key="s3g_inline_privacy_chk").check().run()
    at.button(key="s3g_inline_privacy_confirm_btn").click().run()
    assert not at.exception

    at.button(key=f"s3g_hint_btn_{cur_seg_id}").click().run()
    assert not at.exception
    # AI 回覆提到了框架概念「慣習」，應顯示提醒 warning
    assert any("AI 提到了代碼名稱" in w.value for w in at.warning)

    # 完成本輪試編
    at.button(key="s3g_complete_round_btn").click().run()
    assert not at.exception

    # 前進步驟 3：代碼卡
    at.button(key="s3g_footer_next_btn").click().run()
    assert not at.exception
    assert any("步驟 3/6" in m.value for m in at.markdown)
    # 確認從步驟 2 帶入邊界例子按鈕存在並可執行
    bdr_btns = [b for b in at.button if (b.key or "").startswith("s3g_pick_bdr_btn_")]
    assert bdr_btns
    bdr_btns[0].click().run()
    assert not at.exception

    # 前進步驟 4：建立規則
    at.button(key="s3g_footer_next_btn").click().run()
    assert not at.exception
    assert any("步驟 4/6" in m.value for m in at.markdown)

    # 前進步驟 5：決策點
    at.button(key="s3g_footer_next_btn").click().run()
    assert not at.exception
    assert any("步驟 5/6" in m.value for m in at.markdown)

    # 測試決策點必填理由並執行一筆決定（挑選 low_hit 決策點，預設「保留（罕見但重要）」）
    dp_apply_btns = [b for b in at.button if (b.key or "").startswith("s3g_dp_apply_low_hit:")]
    assert dp_apply_btns
    first_dp_key = dp_apply_btns[0].key.replace("s3g_dp_apply_", "")
    # 空理由應阻擋
    at.button(key=f"s3g_dp_apply_{first_dp_key}").click().run()
    assert not at.exception
    assert any("理由" in e.value for e in at.error)

    # 填寫理由後確認執行
    at.text_input(key=f"s3g_dp_reason_{first_dp_key}").input("保留此代碼以待全量資料再檢視。").run()
    at.button(key=f"s3g_dp_apply_{first_dp_key}").click().run()
    assert not at.exception
    assert any("已完成決策" in s.value for s in at.success)

    # 前進步驟 6：編碼者一致性與匯出
    at.button(key="s3g_footer_next_btn").click().run()
    assert not at.exception
    assert any("步驟 6/6" in m.value for m in at.markdown)

    # 確認下載按鈕含 REFI-QDA (.qdc)、待編碼段落包與決策紀錄 Excel / Markdown
    dl_labels = [str(getattr(el, "label", "")) for el in at.get("download_button")]
    assert any("REFI-QDA" in lb or ".qdc" in lb for lb in dl_labels)
    assert any("待編碼段落包" in lb for lb in dl_labels)
    assert any("決策紀錄 Excel" in lb for lb in dl_labels)
    assert any("決策紀錄 Markdown" in lb for lb in dl_labels)

    # 驗證決策紀錄包含 requested_hint、pilot_round_completed、decision_point_resolved
    logger = DecisionLogger(paths.decision_log_path)
    actions = {r.action for r in logger.filter(stage=STAGE_3_CODEBOOK)}
    assert "requested_hint" in actions
    assert "pilot_round_completed" in actions
    assert "decision_point_resolved" in actions

    # 遍歷所有側邊欄頁面確認無 exception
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
