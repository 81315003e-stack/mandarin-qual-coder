"""M5 語意擴增核心單元測試（LLMClient 結構化輸出／快取計費、解析、引文驗證、審閱、預算、持久化、除錯與重播）。"""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import load_workbook

from qualcoder.codebook import (
    Code,
    Codebook,
    CodeExample,
    ManualAnnotationStore,
    RuleSpec,
    annotations_file_path,
    build_segments_index,
    codebook_file_path,
    evaluate_code_on_documents,
    export_codebook_excel,
    load_codebook,
    load_manual_annotations,
    save_codebook,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_4_SEMANTIC, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import (
    HAIKU,
    SEMANTIC_OUTPUT_FORMAT,
    SEMANTIC_PROMPT_VERSION,
    BudgetExceededError,
    LLMClient,
    UsageRecord,
    adopt_semantic_rule_suggestion,
    append_usage_record,
    apply_semantic_review_decision,
    build_semantic_system_blocks,
    compute_semantic_comparison,
    estimate_cost_usd,
    estimate_semantic_expansion_cost,
    export_semantic_comparison_excel,
    list_debug_call_records,
    list_semantic_runs,
    load_semantic_run,
    parse_semantic_response,
    read_usage_records,
    record_privacy_consent,
    replay_debug_call,
    run_semantic_expansion,
    save_monthly_budget_usd,
    suggest_rules_from_accepted_candidates,
    verify_quote_in_segment,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _seed_doc_and_codebook(paths: ProjectPaths) -> tuple[Document, Codebook]:
    paths.ensure_dirs()
    segments_text = [
        "我們家從小就覺得念大學是理所當然的事情，沒想過別條路。",
        "那時候自然而然就往商科走，家人也沒特別逼我，就是習慣這樣。",
        "其實我根本沒思考過打工度日，從小耳濡目染就是先拿到文憑。",
        "那天只是去超市買日常用品，跟升學完全沒關係。",
        "朋友常說你們家書櫃都是原文書，對我而言只是日常擺設。",
        "後來申請交換學生時，學長姐介紹了幾位老師給我認識。",
        "我覺得這個選擇完全是本能反應，好像原本就該如此。",
    ]
    segments: list[Segment] = []
    cursor = 0
    for idx, txt in enumerate(segments_text, start=1):
        segments.append(
            Segment(
                segment_id=f"doc_sem_01:seg_{idx:03d}",
                document_id="doc_sem_01",
                index=idx - 1,
                text=txt,
                speaker="[受訪者1]" if idx % 2 == 1 else "[受訪者2]",
                source="sem_interview.txt",
                char_start=cursor,
                char_end=cursor + len(txt),
            )
        )
        cursor += len(txt) + 1

    doc = Document(
        document_id="doc_sem_01",
        title="語意測試訪談（去識別化）",
        source="sem_interview.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="\n".join(segments_text),
        segments=segments,
    )
    save_deidentified_document(doc, paths)

    code = Code(
        id="habitus",
        name="慣習",
        definition="由過往家庭與社會位置內化而成的自然行動傾向，讓人把某些選擇視為理所當然。",
        inclusion="提及自然而然、沒思考過別條路、耳濡目染、本能反應等內化傾向。",
        exclusion="單純描述生活瑣事（如買菜、天氣）且未涉及內化選擇傾向。",
        typical_examples=[
            CodeExample(
                segment_id="doc_sem_01:seg_001",
                document_id="doc_sem_01",
                quote="覺得念大學是理所當然的事情",
                note="典型慣習敘述",
            )
        ],
        rules=[RuleSpec(id="r_hab_1", kind="any_of", terms=["理所當然"])],
    )
    cb = Codebook(
        project_name="default",
        selected_document_ids=[doc.document_id],
        codes=[code],
    )
    save_codebook(cb, codebook_file_path(paths, "default"), segments_by_id=build_segments_index([doc]))
    return doc, cb


def test_llm_client_output_config_merge_caching_no_temp_and_cache_pricing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc, cb = _seed_doc_and_codebook(paths)
    record_privacy_consent(paths.decision_log_path)

    captured: list[dict[str, Any]] = []

    class FakeMessages:
        def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            return SimpleNamespace(
                content=[
                    SimpleNamespace(type="thinking", thinking="先比對定義"),
                    SimpleNamespace(type="text", text='{"judgments": []}'),
                    SimpleNamespace(type="text", text="多餘文字不應被串進第一段 JSON"),
                ],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=1_000_000,
                    output_tokens=1_000_000,
                    cache_creation_input_tokens=1_000_000,
                    cache_read_input_tokens=1_000_000,
                ),
            )

    client = LLMClient(
        api_key="sk-ant-mock-cache-9999",
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeMessages()),
    )

    sys_blocks = build_semantic_system_blocks(cb.codes[0])
    resp = client.create_message(
        model=HAIKU,
        max_tokens=4000,
        system=sys_blocks,
        messages=[{"role": "user", "content": "測試段落"}],
        feature="stage4_semantic",
        effort="medium",
        output_format=SEMANTIC_OUTPUT_FORMAT,
        source_document=doc,
    )

    assert len(captured) == 1
    call = captured[0]
    # effort 與 format 合併在同一個 output_config
    assert call["output_config"] == {
        "effort": "medium",
        "format": SEMANTIC_OUTPUT_FORMAT,
    }
    # 絕不傳 temperature / top_p / top_k / thinking
    assert "temperature" not in call
    assert "top_p" not in call
    assert "top_k" not in call
    assert "thinking" not in call
    # system 帶 ephemeral cache_control
    assert isinstance(call["system"], list)
    assert call["system"][0]["type"] == "text"
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    # 結構化輸出只取第一個 type == "text" block
    assert resp.text == '{"judgments": []}'
    assert resp.stop_reason == "end_turn"
    assert resp.cache_creation_input_tokens == 1_000_000
    assert resp.cache_read_input_tokens == 1_000_000

    # Cache 價格驗證：Haiku <= 100K: in=0.10, out=0.50, cache_write=0.125, cache_read=0.01
    # 測試 <= 100K 精準計算
    c_small = estimate_cost_usd(
        HAIKU,
        input_tokens=10_000,
        output_tokens=10_000,
        cache_creation_input_tokens=20_000,
        cache_read_input_tokens=50_000,
    )
    expected_small = (
        (10_000 / 1_000_000) * 0.10
        + (20_000 / 1_000_000) * (0.10 * 1.25)
        + (50_000 / 1_000_000) * (0.10 * 0.10)
        + (10_000 / 1_000_000) * 0.50
    )
    assert c_small == pytest.approx(expected_small)

    # UsageRecord 正確保存 cache tokens
    recs = read_usage_records(paths.llm_usage_log_path)
    assert len(recs) == 1
    assert recs[0].cache_creation_input_tokens == 1_000_000
    assert recs[0].cache_read_input_tokens == 1_000_000


def test_parse_semantic_response_valid_broken_unknown_and_missing_fields() -> None:
    expected = ["doc:s1", "doc:s2", "doc:s3"]

    # 1. 正常 JSON
    ok_json = json.dumps(
        {
            "judgments": [
                {
                    "segment_id": "doc:s1",
                    "match": True,
                    "confidence": "high",
                    "quote": "理所當然",
                    "reason": "符合定義。",
                },
                {
                    "segment_id": "doc:s2",
                    "match": False,
                    "confidence": "medium",
                    "quote": "",
                    "reason": "符合排除條件。",
                },
                {
                    "segment_id": "doc:s3",
                    "match": True,
                    "confidence": "low",
                    "quote": "習慣這樣",
                    "reason": "邊界案例。",
                },
            ]
        },
        ensure_ascii=False,
    )
    res_ok = parse_semantic_response(ok_json, expected)
    assert res_ok.parse_error is None
    assert len(res_ok.judgments) == 3
    assert res_ok.missing_segment_ids == []
    assert res_ok.dropped_unknown_segment_ids == []

    # 2. JSON 壞掉（不崩潰）
    res_bad = parse_semantic_response("{not valid json!!!", expected)
    assert res_bad.parse_error is not None
    assert res_bad.judgments == []
    assert res_bad.missing_segment_ids == expected

    # 3. 非本批 segment_id 丟棄並記錄 + 缺欄位跳過 + 缺漏 segment_id 記錄
    mixed_json = json.dumps(
        {
            "judgments": [
                {
                    "segment_id": "doc:s1",
                    "match": True,
                    "confidence": "high",
                    "quote": "原句",
                    "reason": "符合納入條件。",
                },
                {
                    "segment_id": "doc:HALLUCINATED_999",
                    "match": True,
                    "confidence": "high",
                    "quote": "捏造",
                    "reason": "不屬於本批。",
                },
                {
                    # 缺少 confidence 與 reason 欄位
                    "segment_id": "doc:s2",
                    "match": True,
                    "quote": "缺欄位",
                },
            ]
        },
        ensure_ascii=False,
    )
    res_mixed = parse_semantic_response(mixed_json, expected)
    assert res_mixed.parse_error is None
    assert [j.segment_id for j in res_mixed.judgments] == ["doc:s1"]
    assert res_mixed.dropped_unknown_segment_ids == ["doc:HALLUCINATED_999"]
    assert res_mixed.invalid_items_count == 1
    assert res_mixed.missing_segment_ids == ["doc:s2", "doc:s3"]


def test_verify_quote_exact_normalized_and_fabricated() -> None:
    seg_text = "對我們來說，ＡＢＣ　123 選擇體制內升學其實是非常自然的事。"

    # 1. 逐字命中
    v_exact = verify_quote_in_segment("選擇體制內升學其實是非常自然的事", seg_text)
    assert v_exact.verified is True
    assert v_exact.method == "exact"
    assert v_exact.matched_original_text == "選擇體制內升學其實是非常自然的事"
    assert seg_text[v_exact.match_start : v_exact.match_end] == "選擇體制內升學其實是非常自然的事"

    # 2. 繁簡 + 全形半形差異命中（簡體「选择体制内升学」+ 半形「ABC 123」）
    v_norm = verify_quote_in_segment("ABC 123 选择体制内升学", seg_text)
    assert v_norm.verified is True
    assert v_norm.method == "normalized"
    assert v_norm.matched_original_text == "ＡＢＣ　123 選擇體制內升學"

    # 3. 模型捏造引文 → 失敗
    v_fake = verify_quote_in_segment("我覺得體制內升學超級理所當然", seg_text)
    assert v_fake.verified is False
    assert v_fake.method == "not_found"


def test_semantic_run_review_llm_accepted_log_export_rules_rerun_and_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc, cb = _seed_doc_and_codebook(paths)
    record_privacy_consent(paths.decision_log_path)

    create_calls: list[dict[str, Any]] = []
    count_calls: list[dict[str, Any]] = []

    class FakeMessages:
        def count_tokens(self, **kwargs: Any) -> Any:
            count_calls.append(kwargs)
            return SimpleNamespace(input_tokens=600)

        def create(self, **kwargs: Any) -> Any:
            create_calls.append(kwargs)
            user_text = kwargs["messages"][0]["content"]
            # 依送入的 segment_id 回傳對應判斷
            judgments = []
            if "doc_sem_01:seg_002" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_002",
                        "match": True,
                        "confidence": "high",
                        "quote": "自然而然就往商科走",
                        "reason": "符合納入條件「自然而然」。",
                    }
                )
            if "doc_sem_01:seg_003" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_003",
                        "match": True,
                        "confidence": "medium",
                        "quote": "模型自己捏造的不存在句子",
                        "reason": "表達從小耳濡目染。",
                    }
                )
            if "doc_sem_01:seg_004" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_004",
                        "match": False,
                        "confidence": "high",
                        "quote": "",
                        "reason": "生活瑣事符合排除條件。",
                    }
                )
            if "doc_sem_01:seg_005" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_005",
                        "match": True,
                        "confidence": "low",
                        "quote": "對我而言只是日常擺設",
                        "reason": "可能反映家庭環境自然化。",
                    }
                )
            if "doc_sem_01:seg_006" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_006",
                        "match": False,
                        "confidence": "high",
                        "quote": "",
                        "reason": "偏社會資本人脈，非慣習。",
                    }
                )
            if "doc_sem_01:seg_007" in user_text:
                judgments.append(
                    {
                        "segment_id": "doc_sem_01:seg_007",
                        "match": True,
                        "confidence": "high",
                        "quote": "這個選擇完全是本能反應",
                        "reason": "符合納入條件「本能反應」。",
                    }
                )
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps({"judgments": judgments}, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=600,
                    output_tokens=220,
                    cache_creation_input_tokens=400,
                    cache_read_input_tokens=0,
                ),
            )

    client = LLMClient(
        api_key="sk-ant-secret-m5-test-7777",
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeMessages()),
    )

    # 1. 費用估算使用免費 count_tokens
    ann_store = load_manual_annotations(annotations_file_path(paths, "default"), project_name="default")
    evals = {"habitus": evaluate_code_on_documents(cb.codes[0], [doc], ann_store)}
    est = estimate_semantic_expansion_cost(
        llm_client=client,
        codes=cb.codes,
        documents=[doc],
        evaluations=evals,
        scope="unmatched_by_rule",
        pilot_limit=5,
        effort="low",
    )
    assert est.used_count_tokens_api is True
    assert est.total_calls == 1
    assert est.total_pairs == 5  # seg_001 已被規則命中，故跳過，取 seg_002..seg_006
    assert est.within_budget is True
    assert len(count_calls) == 1

    # 2. 執行試跑 5 段（debug_mode=False 不得寫入 debug 檔）
    run1 = run_semantic_expansion(
        llm_client=client,
        paths=paths,
        project_name="default",
        codebook=cb,
        selected_code_ids=["habitus"],
        documents=[doc],
        annotations=ann_store,
        scope="unmatched_by_rule",
        pilot_limit=5,
        debug_mode=False,
    )
    assert run1.config.prompt_version == SEMANTIC_PROMPT_VERSION
    assert len(run1.judgments) == 5
    # seg_003 捏造引文 → 3 筆 match 中有 1 筆失敗（33.3% > 30%）→ 觸發引文失敗率警告
    assert any(w.warning_type == "high_quote_failure_rate" for w in run1.warnings)
    # 除錯模式關閉時不寫任何 debug 檔
    assert not paths.llm_debug_dir.exists() or list(paths.llm_debug_dir.rglob("*.json")) == []

    # run 紀錄持久化且可重新載入
    runs_loaded = list_semantic_runs(paths, "default")
    assert len(runs_loaded) == 1
    reloaded_run = load_semantic_run(
        paths.semantic_dir / "default" / "runs" / f"{run1.run_id}.json"
    )
    assert reloaded_run.run_id == run1.run_id
    assert len(reloaded_run.judgments) == 5

    # 3. 審閱：未驗證引文（seg_003）直接接受必須被阻擋；核對後可接受；接受 seg_002、拒絕 seg_005
    logger = DecisionLogger(paths.decision_log_path)
    with pytest.raises(ValueError, match="引文無法在原文"):
        apply_semantic_review_decision(
            run=run1,
            annotations=ann_store,
            paths=paths,
            logger=logger,
            code_id="habitus",
            segment_id="doc_sem_01:seg_003",
            decision="accepted",
            override_unverified=False,
        )

    run1, ann_store = apply_semantic_review_decision(
        run=run1,
        annotations=ann_store,
        paths=paths,
        logger=logger,
        code_id="habitus",
        segment_id="doc_sem_01:seg_002",
        decision="accepted",
        reason="確實為內化自然傾向",
    )
    run1, ann_store = apply_semantic_review_decision(
        run=run1,
        annotations=ann_store,
        paths=paths,
        logger=logger,
        code_id="habitus",
        segment_id="doc_sem_01:seg_003",
        decision="accepted",
        reason="人工核對原文確認符合",
        override_unverified=True,
    )
    run1, ann_store = apply_semantic_review_decision(
        run=run1,
        annotations=ann_store,
        paths=paths,
        logger=logger,
        code_id="habitus",
        segment_id="doc_sem_01:seg_005",
        decision="rejected",
        reason="僅談書櫃擺設，證據不足",
    )

    # 最終編碼來源應含 llm_accepted（seg_002, seg_003）與 rule（seg_001）
    ev_after = evaluate_code_on_documents(cb.codes[0], [doc], ann_store)
    by_seg = {f.segment_id: f for f in ev_after.final_codings}
    assert by_seg["doc_sem_01:seg_001"].source == "rule"
    assert by_seg["doc_sem_01:seg_002"].source == "llm_accepted"
    assert by_seg["doc_sem_01:seg_003"].source == "llm_accepted"
    assert "doc_sem_01:seg_005" not in by_seg
    assert ev_after.rule_source_count == 1
    assert ev_after.llm_accepted_source_count == 2

    # 決策紀錄不含段落全文
    stage4_recs = logger.filter(stage=STAGE_4_SEMANTIC)
    assert [r.action for r in stage4_recs] == [
        "semantic_candidate_accepted",
        "semantic_candidate_accepted",
        "semantic_candidate_rejected",
    ]
    log_blob = paths.decision_log_path.read_text(encoding="utf-8")
    for seg in doc.segments:
        assert seg.text not in log_blob

    # 匯出（編碼簿 Excel 與語意比較 Excel）皆含來源欄 llm_accepted
    cb_xlsx = export_codebook_excel(cb, evaluations={"habitus": ev_after}, documents=[doc])
    wb_cb = load_workbook(io.BytesIO(cb_xlsx))
    ws_stats = wb_cb["編碼結果統計"]
    stats_headers = [c.value for c in ws_stats[1]]
    assert "來源：AI 接受 (llm_accepted)" in stats_headers
    stats_row = dict(zip(stats_headers, list(ws_stats.iter_rows(min_row=2, values_only=True))[0]))
    assert stats_row["來源：AI 接受 (llm_accepted)"] == 2

    comparisons, cmp_evals = compute_semantic_comparison(
        codebook=cb,
        documents=[doc],
        annotations=ann_store,
        runs=[run1],
    )
    assert len(comparisons) == 1
    c0 = comparisons[0]
    assert c0.regex_hit_count == 1
    assert c0.ai_candidate_count == 3
    assert c0.accepted_count == 2
    assert c0.rejected_count == 1
    assert c0.final_count == 3
    assert c0.acceptance_rate == pytest.approx(2 / 3, abs=1e-3)

    cmp_xlsx = export_semantic_comparison_excel(comparisons=comparisons, evaluations=cmp_evals)
    wb_cmp = load_workbook(io.BytesIO(cmp_xlsx))
    assert wb_cmp.sheetnames == ["語意擴增比較報告", "最終編碼明細"]
    ws_final = wb_cmp["最終編碼明細"]
    final_headers = [c.value for c in ws_final[1]]
    assert "來源" in final_headers
    sources_in_excel = [
        dict(zip(final_headers, r))["來源"]
        for r in ws_final.iter_rows(min_row=2, values_only=True)
    ]
    assert "rule" in sources_in_excel
    assert "llm_accepted" in sources_in_excel

    # 4. 回寫規則建議（從已接受候選抽出常見詞並手動採用，記錄 code_rules_updated）
    segs_idx = build_segments_index([doc])
    # 讓 seg_002 與 seg_003 的共同詞或高頻詞可建議；這裡補一段含「自然而然」做共同詞驗證
    suggestions = suggest_rules_from_accepted_candidates(cb.codes[0], run1, segs_idx)
    if suggestions:
        cb = adopt_semantic_rule_suggestion(
            codebook=cb,
            code_id="habitus",
            suggestion=suggestions[0],
            paths=paths,
            logger=logger,
            segments_by_id=segs_idx,
        )
        assert suggestions[0].term in load_codebook(codebook_file_path(paths, "default")).codes[0].rules[0].terms
        assert len(logger.filter(action="code_rules_updated")) >= 1

    # 5. 重跑預設跳過已判斷段落（seg_002..seg_006 跳過，只跑尚未跑過的 seg_007）
    prev_create_count = len(create_calls)
    run2 = run_semantic_expansion(
        llm_client=client,
        paths=paths,
        project_name="default",
        codebook=cb,
        selected_code_ids=["habitus"],
        documents=[doc],
        annotations=ann_store,
        scope="unmatched_by_rule",
        pilot_limit=None,
        force_rerun=False,
        debug_mode=False,
    )
    assert run2.skipped_already_judged_count == 5
    assert [j.segment_id for j in run2.judgments] == ["doc_sem_01:seg_007"]
    assert len(create_calls) == prev_create_count + 1

    # 6. 預算守門：超過預算時不送出 API 呼叫
    save_monthly_budget_usd(0.01, base_dir=tmp_path)
    append_usage_record(
        paths.llm_usage_log_path,
        UsageRecord(
            timestamp=datetime.now(timezone.utc),
            feature="test_budget",
            model=HAIKU,
            input_tokens=100,
            output_tokens=100,
            estimated_cost_usd=0.02,
        ),
    )
    calls_before_block = len(create_calls)
    with pytest.raises(BudgetExceededError):
        run_semantic_expansion(
            llm_client=client,
            paths=paths,
            project_name="default",
            codebook=cb,
            selected_code_ids=["habitus"],
            documents=[doc],
            annotations=ann_store,
            scope="all",
            force_rerun=True,
        )
    assert len(create_calls) == calls_before_block


def test_debug_mode_writes_sanitized_logs_and_supports_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc, cb = _seed_doc_and_codebook(paths)
    record_privacy_consent(paths.decision_log_path)

    secret_key = "sk-ant-debug-secret-must-never-appear-5555"
    call_counter = {"n": 0}

    class FakeMessages:
        def count_tokens(self, **kwargs: Any) -> Any:
            return SimpleNamespace(input_tokens=500)

        def create(self, **kwargs: Any) -> Any:
            call_counter["n"] += 1
            # 刻意在回應中夾帶一次金鑰字串測試遮罩是否有效
            payload = {
                "judgments": [
                    {
                        "segment_id": "doc_sem_01:seg_002",
                        "match": True,
                        "confidence": "high",
                        "quote": "自然而然就往商科走",
                        "reason": f"符合納入條件（測試遮罩 {secret_key}）。",
                    }
                ]
            }
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=500,
                    output_tokens=120,
                    cache_creation_input_tokens=300,
                    cache_read_input_tokens=0,
                ),
            )

    client = LLMClient(
        api_key=secret_key,
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeMessages()),
    )

    run = run_semantic_expansion(
        llm_client=client,
        paths=paths,
        project_name="default",
        codebook=cb,
        selected_code_ids=["habitus"],
        documents=[doc],
        scope="unmatched_by_rule",
        pilot_limit=1,
        debug_mode=True,
    )
    assert call_counter["n"] == 1

    dbg_files = list_debug_call_records(paths, run.run_id)
    assert len(dbg_files) == 1
    dbg_path, dbg_rec = dbg_files[0]
    raw_dbg_text = dbg_path.read_text(encoding="utf-8")
    assert "勿外流" in raw_dbg_text
    assert secret_key not in raw_dbg_text
    assert dbg_rec.stop_reason == "end_turn"
    assert dbg_rec.cache_creation_input_tokens == 300
    assert dbg_rec.request["model"] == HAIKU
    assert "temperature" not in dbg_rec.request

    # 重播同一除錯紀錄
    replay_rec, parse_res, replay_path = replay_debug_call(
        debug_file_path=dbg_path,
        llm_client=client,
        paths=paths,
        documents=[doc],
    )
    assert call_counter["n"] == 2
    assert replay_rec.is_replay is True
    assert parse_res is not None and parse_res.parse_error is None
    assert replay_path.exists()
    assert secret_key not in replay_path.read_text(encoding="utf-8")


def test_broken_json_in_run_records_warning_and_debug_raw_text_without_crashing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    paths = ProjectPaths(base_dir=tmp_path)
    doc, cb = _seed_doc_and_codebook(paths)
    record_privacy_consent(paths.decision_log_path)

    class BrokenJsonMessages:
        def count_tokens(self, **kwargs: Any) -> Any:
            return SimpleNamespace(input_tokens=400)

        def create(self, **kwargs: Any) -> Any:
            # 模擬 usage 缺少 cache_creation / cache_read 欄位且回傳壞掉的 JSON
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="{broken json output")],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=400, output_tokens=80),
            )

    client = LLMClient(
        api_key="sk-ant-broken-json-1111",
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=BrokenJsonMessages()),
    )

    run = run_semantic_expansion(
        llm_client=client,
        paths=paths,
        project_name="default",
        codebook=cb,
        selected_code_ids=["habitus"],
        documents=[doc],
        scope="unmatched_by_rule",
        pilot_limit=2,
        debug_mode=True,
    )
    assert run.parse_error_count == 1
    assert any(w.warning_type == "json_parse_error" for w in run.warnings)
    assert len(run.missing_segment_ids) == 2
    assert run.total_cache_creation_input_tokens == 0
    assert run.total_cache_read_input_tokens == 0

    dbg_files = list_debug_call_records(paths, run.run_id)
    assert len(dbg_files) == 1
    _, dbg_rec = dbg_files[0]
    assert dbg_rec.response_text == "{broken json output"
    assert dbg_rec.parse_error is not None


def test_repeated_same_review_decision_is_idempotent(tmp_path) -> None:
    """連點同一個「接受」不應重複寫入決策紀錄。"""
    from datetime import datetime, timezone

    from qualcoder.codebook.models import ManualAnnotationStore
    from qualcoder.config import ProjectPaths
    from qualcoder.decision_log import DecisionLogger
    from qualcoder.llm import semantic as sm

    paths = ProjectPaths(base_dir=tmp_path)
    logger = DecisionLogger(paths.decision_log_path)
    run = sm.SemanticRunRecord.model_construct(
        run_id="r1", project_name="default", judgments=[], created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    fields = sm.SemanticRunRecord.model_fields["judgments"].annotation.__args__[0]
    j = fields.model_construct(code_id="c1", segment_id="s1", document_id="d1", match=True,
                               confidence="high", quote="q", reason="r", quote_verified=True,
                               review_status="accepted", review_reason="")
    run = run.model_copy(update={"judgments": [j]})
    ann = ManualAnnotationStore()
    out_run, out_ann = sm.apply_semantic_review_decision(
        run=run, annotations=ann, paths=paths, logger=logger,
        code_id="c1", segment_id="s1", decision="accepted",
    )
    assert out_run is run and out_ann is ann
    assert not paths.decision_log_path.exists() or paths.decision_log_path.read_text(encoding="utf-8").strip() == ""
