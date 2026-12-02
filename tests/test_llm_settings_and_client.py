"""LLM settings、金鑰不外洩、LLMClient（全部 mock）與引導提示防護測試。"""

from __future__ import annotations

import json
import stat
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest

from qualcoder.cards import CardRepository
from qualcoder.codebook import (
    Code,
    Codebook,
    export_codebook_excel,
    export_codebook_markdown,
    export_codebook_qdc,
    export_codebook_yaml,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm.hints import HINT_MAX_TOKENS
from qualcoder.llm import (
    HAIKU,
    SONNET,
    BudgetExceededError,
    LLMAPIError,
    LLMClient,
    PrivacyConsentRequiredError,
    UntrustedDocumentError,
    UsageRecord,
    append_usage_record,
    build_hint_system_prompt,
    estimate_cost_usd,
    get_api_key,
    get_budget_reset_day,
    get_monthly_budget_usd,
    key_source,
    mask_key,
    read_usage_records,
    record_privacy_consent,
    remove_key_from_dotenv,
    request_coding_hint,
    save_budget_reset_day,
    save_key_to_dotenv,
    save_monthly_budget_usd,
    set_session_api_key,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, save_project_state


def _make_deidentified_doc(paths: ProjectPaths) -> Document:
    paths.ensure_dirs()
    doc = Document(
        document_id="doc_deid_01",
        title="去識別化訪談一",
        source="interview_01.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="我們家從小就覺得讀大學是理所當然的事情。",
        segments=[
            Segment(
                segment_id="doc_deid_01:seg_001",
                document_id="doc_deid_01",
                index=0,
                text="我們家從小就覺得讀大學是理所當然的事情。",
                speaker="[受訪者1]",
                source="interview_01.txt",
                char_start=0,
                char_end=20,
            )
        ],
    )
    save_deidentified_document(doc, paths)
    return doc


def test_gitignore_ignores_dotenv() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    gitignore_lines = [
        line.strip()
        for line in (repo_root / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert ".env" in gitignore_lines


def test_settings_key_priority_mask_dotenv_preserve_permissions_and_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("MONTHLY_BUDGET_USD", raising=False)
    monkeypatch.delenv("BUDGET_RESET_DAY", raising=False)

    session: dict[str, Any] = {}
    assert get_api_key(base_dir=tmp_path, session_state=session) is None
    assert key_source(base_dir=tmp_path, session_state=session) is None

    # 3. 僅 session
    set_session_api_key("sk-ant-session-secret-1111", session_state=session)
    assert get_api_key(base_dir=tmp_path, session_state=session) == "sk-ant-session-secret-1111"
    assert key_source(base_dir=tmp_path, session_state=session) == "session"

    # 預先寫入含其他行與註解的 .env
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("# 保留註解\nOTHER_VAR=hello_world\n", encoding="utf-8")

    # 2. .env 優先於 session，且保留其他行並設定權限 0o600
    save_key_to_dotenv("sk-ant-dotenv-secret-2222", base_dir=tmp_path)
    assert get_api_key(base_dir=tmp_path, session_state=session) == "sk-ant-dotenv-secret-2222"
    assert key_source(base_dir=tmp_path, session_state=session) == "dotenv"

    mode = stat.S_IMODE(dotenv_path.stat().st_mode)
    assert mode == 0o600
    content = dotenv_path.read_text(encoding="utf-8")
    assert "# 保留註解" in content
    assert "OTHER_VAR=hello_world" in content
    assert "ANTHROPIC_API_KEY=sk-ant-dotenv-secret-2222" in content

    # 1. 環境變數優先序最高
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-secret-3333")
    assert get_api_key(base_dir=tmp_path, session_state=session) == "sk-ant-env-secret-3333"
    assert key_source(base_dir=tmp_path, session_state=session) == "env"

    # 遮罩只顯示前 7 碼與後 4 碼
    assert mask_key("sk-ant-api03-abcdef9999a1b2") == "sk-ant-…a1b2"

    # 移除 .env 中的金鑰時保留其他行
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert remove_key_from_dotenv(base_dir=tmp_path) is True
    after_rm = dotenv_path.read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY" not in after_rm
    assert "# 保留註解" in after_rm
    assert "OTHER_VAR=hello_world" in after_rm
    # 移除後應退回 session
    assert key_source(base_dir=tmp_path, session_state=session) == "session"

    # 預算與週期起始日（預設 15 日）
    assert get_monthly_budget_usd(base_dir=tmp_path) == 20.0
    assert get_budget_reset_day(base_dir=tmp_path) == 15
    save_monthly_budget_usd(12.5, base_dir=tmp_path)
    save_budget_reset_day(10, base_dir=tmp_path)
    assert get_monthly_budget_usd(base_dir=tmp_path) == 12.5
    assert get_budget_reset_day(base_dir=tmp_path) == 10
    assert "OTHER_VAR=hello_world" in dotenv_path.read_text(encoding="utf-8")


def test_pricing_table_estimates_sonnet_and_haiku() -> None:
    # Sonnet 5.5: $2 / 1M input, $10 / 1M output
    assert estimate_cost_usd(SONNET, 1_000_000, 1_000_000) == pytest.approx(12.0)
    # Haiku 5.5 (<= 100K): $0.10 / 1M input, $0.50 / 1M output
    assert estimate_cost_usd(HAIKU, 100_000, 100_000) == pytest.approx(0.06)
    # Haiku 5.5 (> 100K): $0.50 / 1M input, $2.50 / 1M output
    assert estimate_cost_usd(HAIKU, 200_000, 100_000) == pytest.approx(0.35)


def test_llm_client_mock_success_validation_auth_error_budget_and_privacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc = _make_deidentified_doc(paths)
    fake_secret = "sk-ant-super-secret-do-not-leak-9876"

    captured_kwargs: list[dict[str, Any]] = []

    class FakeMessages:
        def count_tokens(self, **kwargs: Any) -> Any:
            captured_kwargs.append({"op": "count_tokens", **kwargs})
            return SimpleNamespace(input_tokens=5)

        def create(self, **kwargs: Any) -> Any:
            captured_kwargs.append({"op": "create", **kwargs})
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="thinking", thinking="內部思考不應直接輸出"),
                    SimpleNamespace(type="text", text="1. 這段裡受訪者覺得什麼是理所當然的？\n2. 這個想法與誰有關？"),
                ],
                usage=SimpleNamespace(input_tokens=500, output_tokens=120),
            )

    client = LLMClient(
        api_key=fake_secret,
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeMessages()),
    )

    # 驗證金鑰成功（使用 HAIKU count_tokens）
    ok, msg = client.validate_key()
    assert ok is True
    assert "成功" in msg
    assert captured_kwargs[-1]["op"] == "count_tokens"
    assert captured_kwargs[-1]["model"] == HAIKU

    # 尚未同意隱私確認前拒絕呼叫
    with pytest.raises(PrivacyConsentRequiredError):
        client.create_message(
            model=SONNET,
            max_tokens=400,
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            feature="stage3_guided_hint",
            source_document=doc,
        )

    record_privacy_consent(paths.decision_log_path)

    # 非 data/processed/ 的文件拒絕呼叫
    untrusted_doc = doc.model_copy(update={"document_id": "raw_unprocessed_doc"})
    with pytest.raises(UntrustedDocumentError):
        client.create_message(
            model=SONNET,
            max_tokens=400,
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            feature="stage3_guided_hint",
            source_document=untrusted_doc,
        )

    # 成功呼叫：驗證不傳 temperature/top_p/thinking，只取 type=="text" block，寫入用量且無文本無金鑰
    secret_segment_text = "我們家從小就覺得讀大學是理所當然的事情。"
    resp = client.create_message(
        model=SONNET,
        max_tokens=400,
        system="只問問題",
        messages=[{"role": "user", "content": secret_segment_text}],
        feature="stage3_guided_hint",
        source_document=doc,
    )
    assert "內部思考" not in resp.text
    assert "理所當然" in resp.text
    assert resp.input_tokens == 500
    assert resp.output_tokens == 120

    create_call = captured_kwargs[-1]
    assert create_call["op"] == "create"
    assert "temperature" not in create_call
    assert "top_p" not in create_call
    assert "thinking" not in create_call

    usage_raw = paths.llm_usage_log_path.read_text(encoding="utf-8")
    assert fake_secret not in usage_raw
    assert secret_segment_text not in usage_raw
    records = read_usage_records(paths.llm_usage_log_path)
    assert len(records) == 1
    assert records[0].model == SONNET
    assert records[0].feature == "stage3_guided_hint"

    # 預算守門：超過上限時拒絕呼叫
    save_monthly_budget_usd(0.01, base_dir=tmp_path)
    append_usage_record(
        paths.llm_usage_log_path,
        UsageRecord(
            timestamp=datetime.now(timezone.utc),
            feature="test_spend",
            model=SONNET,
            input_tokens=1000,
            output_tokens=1000,
            estimated_cost_usd=0.02,
        ),
    )
    with pytest.raises(BudgetExceededError):
        client.create_message(
            model=SONNET,
            max_tokens=400,
            system="只問問題",
            messages=[{"role": "user", "content": "test"}],
            feature="stage3_guided_hint",
            source_document=doc,
        )


def test_llm_client_auth_error_and_key_never_leaks_in_exceptions_or_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc = _make_deidentified_doc(paths)
    record_privacy_consent(paths.decision_log_path)

    fake_secret = "sk-ant-leakcheck-xyz987654321"
    save_key_to_dotenv(fake_secret, base_dir=tmp_path)

    # 模擬 AuthenticationError
    fake_resp = SimpleNamespace(request=SimpleNamespace(), status_code=401, headers={})
    auth_err = anthropic.AuthenticationError(
        message=f"Invalid key {fake_secret}",
        response=fake_resp,  # type: ignore[arg-type]
        body={"error": {"message": f"Invalid key {fake_secret}"}},
    )

    class FailingMessages:
        def count_tokens(self, **kwargs: Any) -> Any:
            raise auth_err

        def create(self, **kwargs: Any) -> Any:
            raise RuntimeError(f"Unexpected upstream failure with {fake_secret}")

    client = LLMClient(
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FailingMessages()),
    )
    ok, msg = client.validate_key(fake_secret)
    assert ok is False
    assert "金鑰無效" in msg
    assert fake_secret not in msg

    with pytest.raises(LLMAPIError) as exc_info:
        client.create_message(
            model=SONNET,
            max_tokens=400,
            system="sys",
            messages=[{"role": "user", "content": "hi"}],
            feature="stage3_guided_hint",
            source_document=doc,
        )
    assert fake_secret not in str(exc_info.value)

    # 掃描 decision log、project_state.json 與所有匯出檔，確認絕無金鑰
    save_project_state(ProjectState(last_document_id=doc.document_id), paths.project_state_path)
    cb = Codebook(
        project_name="leak_check",
        codes=[Code(id="c1", name="慣習", definition="內化傾向")],
    )
    logger = DecisionLogger(paths.decision_log_path)
    logger.log_hint_requested(project_name="leak_check", segment_id=doc.segments[0].segment_id)

    artifacts: list[str] = [
        paths.decision_log_path.read_text(encoding="utf-8"),
        paths.project_state_path.read_text(encoding="utf-8"),
        export_codebook_yaml(cb),
        export_codebook_markdown(cb),
        export_codebook_qdc(cb),
        logger.export_markdown(),
    ]
    for text_blob in artifacts:
        assert fake_secret not in text_blob

    # Excel 二進位內容也不含金鑰
    assert fake_secret.encode("utf-8") not in export_codebook_excel(cb)
    assert fake_secret.encode("utf-8") not in logger.export_excel()


def test_hint_system_prompt_forbids_code_names_and_detects_violations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc = _make_deidentified_doc(paths)
    record_privacy_consent(paths.decision_log_path)

    repo = CardRepository(custom_cards_dir=paths.cards_dir)
    method_card = repo.get_method_card("gt_charmaz")
    fw_card = repo.get_framework_card("fw_bourdieu_practice")

    sys_prompt = build_hint_system_prompt(method_card)
    assert "禁止" in sys_prompt
    assert "代碼名稱" in sys_prompt
    assert "這段是在講" in sys_prompt

    # Mock 回傳一個不小心提到「慣習」的回覆，確認名稱防護會抓到
    class FakeMessages:
        def create(self, **kwargs: Any) -> Any:
            assert kwargs["model"] == SONNET
            assert kwargs["max_tokens"] == HINT_MAX_TOKENS and kwargs["output_config"] == {"effort": "low"}
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="text",
                        text="1. 受訪者認為這件事自然而然，這是否反映某種慣習？\n2. 誰定義了這個標準？",
                    )
                ],
                usage=SimpleNamespace(input_tokens=400, output_tokens=90),
            )

    client = LLMClient(
        api_key="sk-ant-mock-hint-1234",
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeMessages()),
    )
    logger = DecisionLogger(paths.decision_log_path)

    result = request_coding_hint(
        llm_client=client,
        document=doc,
        segment=doc.segments[0],
        method_card=method_card,
        framework_cards=[fw_card],
        existing_code_names=["家庭期待"],
        project_name="default",
        logger=logger,
    )
    assert "慣習" in result.mentioned_names

    # 決策紀錄只記 requested_hint 與 segment_id，不含原文文字
    hint_recs = logger.filter(action="requested_hint")
    assert len(hint_recs) == 1
    assert hint_recs[0].content["segment_id"] == doc.segments[0].segment_id
    dumped = json.dumps(hint_recs[0].content, ensure_ascii=False)
    assert doc.segments[0].text not in dumped


def test_empty_text_reply_raises_friendly_error_and_still_logs_usage(tmp_path, monkeypatch):
    """5.5 系列預設會思考；若思考用完 max_tokens 而沒有文字，應給友善錯誤且仍記錄用量。"""
    import json as _json
    from types import SimpleNamespace as NS

    import pytest as _pytest

    from qualcoder.config import ProjectPaths
    from qualcoder.llm.client import LLMAPIError, LLMClient

    paths = ProjectPaths(base_dir=tmp_path)

    class _Msgs:
        def create(self, **kwargs):
            return NS(content=[NS(type="thinking", thinking="...")], stop_reason="max_tokens",
                      usage=NS(input_tokens=100, output_tokens=2000))

    client = LLMClient(api_key="sk-ant-test-0000000000000000", paths=paths,
                       client_factory=lambda key: NS(messages=_Msgs()))
    with _pytest.raises(LLMAPIError, match="沒有產生文字回覆"):
        client.create_message(model="claude-haiku-5-5", max_tokens=2000, system="s",
                              messages=[{"role": "user", "content": "x"}], feature="t",
                              require_deidentified_doc=False, require_consent=False)
    lines = paths.llm_usage_log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and _json.loads(lines[0])["output_tokens"] == 2000
