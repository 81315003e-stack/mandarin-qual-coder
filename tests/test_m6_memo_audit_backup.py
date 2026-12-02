"""M6 備忘錄（Sonnet 結構化輸出、引文驗證、版本、匯出）、審計軌跡安全性、專案備份還原與公開檢查腳本測試。"""

from __future__ import annotations

import io
import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from docx import Document as DocxDocument

from qualcoder.analysis import (
    BACKUP_MANIFEST_NAME,
    build_audit_trail_report,
    export_audit_report_docx,
    export_audit_report_excel,
    export_audit_report_markdown,
    export_project_backup_zip,
    restore_project_backup_zip,
)
from qualcoder.cards import CardRepository
from qualcoder.codebook import (
    Code,
    Codebook,
    ManualAnnotation,
    ManualAnnotationStore,
    RuleSpec,
    annotations_file_path,
    codebook_file_path,
    evaluate_codebook_on_documents,
    load_codebook,
    save_codebook,
    save_manual_annotations,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_5_ANALYSIS, DecisionLogger
from qualcoder.deidentify import (
    CandidateStatus,
    UserEntityLists,
    apply_redactions,
    generate_candidates,
    save_deidentification_outputs,
)
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import (
    MEMO_JSON_SCHEMA,
    MEMO_MAX_TOKENS,
    MEMO_PROMPT_VERSION,
    SONNET,
    LLMClient,
    build_memo_request_plan,
    create_manual_memo,
    export_memo_docx,
    export_memo_markdown,
    finalize_memo,
    generate_ai_memo_draft,
    list_debug_call_records,
    load_memo,
    memo_file_path,
    parse_memo_response,
    record_privacy_consent,
    replay_memo_debug_call,
    update_memo_draft,
    verify_memo_citation,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state


def _seed_project_with_deid(tmp_path: Path) -> tuple[ProjectPaths, list[Document], Codebook, ManualAnnotationStore]:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()

    doc1 = Document(
        document_id="doc_m6_1",
        title="訪談 P01（去識別化）",
        source="p01.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="seg1\nseg2\nseg3",
        segments=[
            Segment(
                segment_id="doc_m6_1:seg_001",
                document_id="doc_m6_1",
                index=0,
                text="我們家從小就認為念大學是理所當然的決定。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=0,
                char_end=20,
            ),
            Segment(
                segment_id="doc_m6_1:seg_002",
                document_id="doc_m6_1",
                index=1,
                text="走進那個空間時突然覺得格格不入，好像不知道該怎麼開口。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=21,
                char_end=48,
            ),
            Segment(
                segment_id="doc_m6_1:seg_003",
                document_id="doc_m6_1",
                index=2,
                text="這段只是規則關鍵詞「理所當然」自動命中但未人工確認。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=49,
                char_end=75,
            ),
        ],
    )
    doc2 = Document(
        document_id="doc_m6_2",
        title="訪談 P02（去識別化）",
        source="p02.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="seg1",
        segments=[
            Segment(
                segment_id="doc_m6_2:seg_001",
                document_id="doc_m6_2",
                index=0,
                text="家裡沒人念研究所，所以原本完全沒想過進修這條路。",
                speaker="[受訪者2]",
                source="p02.txt",
                char_start=0,
                char_end=24,
            ),
        ],
    )
    save_deidentified_document(doc1, paths)
    save_deidentified_document(doc2, paths)

    cb = Codebook(
        project_name="default",
        method_card_id="qca_mayring",
        method_card_name="質性內容分析（Mayring）",
        framework_card_ids=["fw_bourdieu_practice"],
        framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
        selected_document_ids=["doc_m6_1", "doc_m6_2"],
        codes=[
            Code(
                id="habitus",
                name="慣習",
                definition="由過往社會位置內化而成的自然傾向。",
                inclusion="把特定選擇視為理所當然或從未想過其他選項。",
                exclusion="單純描述行程安排。",
                origin="framework:fw_bourdieu_practice/habitus",
                rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])],
            ),
            Code(
                id="field_gap",
                name="場域落差",
                definition="進入新場域時感到的不適應。",
                inclusion="提及格格不入或不知如何互動。",
                exclusion="純粹設備問題。",
                rules=[],
            ),
        ],
    )
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(
                code_id="habitus",
                document_id="doc_m6_1",
                segment_id="doc_m6_1:seg_002",
                label="should_code",
                source="manual",
            ),
            ManualAnnotation(
                code_id="habitus",
                document_id="doc_m6_2",
                segment_id="doc_m6_2:seg_001",
                label="should_code",
                source="llm_accepted",
            ),
            ManualAnnotation(
                code_id="field_gap",
                document_id="doc_m6_1",
                segment_id="doc_m6_1:seg_002",
                label="should_code",
                source="manual",
            ),
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_manual_annotations(ann, annotations_file_path(paths, "default"))
    save_project_state(
        ProjectState(
            last_document_id="doc_m6_1",
            stage2_selection=Stage2Selection(
                mode="guided",
                method_card_id="qca_mayring",
                method_card_name="質性內容分析（Mayring）",
                framework_card_ids=["fw_bourdieu_practice"],
                framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
                selection_reason="本研究採用布迪厄概念做系統性內容分析。",
            ),
        ),
        paths.project_state_path,
    )
    return paths, [doc1, doc2], cb, ann


def test_memo_schema_strict_additional_properties_and_payload_filtering(tmp_path: Path) -> None:
    paths, docs, cb, ann = _seed_project_with_deid(tmp_path)
    evals = evaluate_codebook_on_documents(cb, docs, ann)
    method_card = CardRepository().get_method_card("qca_mayring")

    # 檢查 JSON Schema 每個 object 皆為 additionalProperties=False 且所有欄位 required
    assert MEMO_JSON_SCHEMA["additionalProperties"] is False
    assert set(MEMO_JSON_SCHEMA["required"]) == {"paragraphs", "open_questions", "limitations"}
    para_schema = MEMO_JSON_SCHEMA["properties"]["paragraphs"]["items"]
    assert para_schema["additionalProperties"] is False
    assert set(para_schema["required"]) == {"text", "citations"}
    cit_schema = para_schema["properties"]["citations"]["items"]
    assert cit_schema["additionalProperties"] is False
    assert set(cit_schema["required"]) == {"segment_id", "quote"}

    # 預設只送 manual + llm_accepted（不含 rule 命中的 seg_001 與 seg_003）
    plan_default, segs_default = build_memo_request_plan(
        memo_type="code_memo",
        codes=[cb.get_code("habitus")],
        documents=docs,
        evaluations=evals,
        method_card=method_card,
        include_rule=False,
    )
    assert [s.segment_id for s in segs_default] == ["doc_m6_1:seg_002", "doc_m6_2:seg_001"]
    assert "doc_m6_1:seg_003" not in plan_default.sent_segment_ids

    # 勾選 include_rule=True 才包含 rule 命中段落
    plan_with_rule, segs_with_rule = build_memo_request_plan(
        memo_type="code_memo",
        codes=[cb.get_code("habitus")],
        documents=docs,
        evaluations=evals,
        method_card=method_card,
        include_rule=True,
    )
    assert len(segs_with_rule) == 4
    assert "doc_m6_1:seg_003" in plan_with_rule.sent_segment_ids

    # 確認 system prompt 只含編碼簿定義與方法論名稱/memo_prompts，絕不含框架卡 indicators 關鍵詞
    sys_text = plan_default.system[0]["text"]
    assert plan_default.system[0]["cache_control"] == {"type": "ephemeral"}
    assert "質性內容分析（Mayring）" in sys_text
    assert method_card.memo_prompts[0] in sys_text
    assert "「我們家就是這樣」" not in sys_text  # 框架卡 indicator 不可被送出
    assert "品味與好惡的說法" not in sys_text

    # 測試代表性抽樣上限
    plan_sampled, segs_sampled = build_memo_request_plan(
        memo_type="code_memo",
        codes=[cb.get_code("habitus")],
        documents=docs,
        evaluations=evals,
        method_card=method_card,
        include_rule=True,
        max_segments=2,
    )
    assert plan_sampled.was_sampled is True
    assert plan_sampled.total_available_segments == 4
    assert len(segs_sampled) == 2
    # 跨文件輪詢抽樣：兩份文件各抽 1 段
    assert {s.document_id for s in segs_sampled} == {"doc_m6_1", "doc_m6_2"}


def test_memo_citation_verification_cases() -> None:
    seg = Segment(
        segment_id="doc_1:seg_001",
        document_id="doc_1",
        index=0,
        text="我們家從小就認為念大學是理所當然的決定（１００％如此）。",
        speaker="[受訪者1]",
        source="p01.txt",
        char_start=0,
        char_end=29,
    )
    sent_map = {seg.segment_id: seg}

    # 1. 逐字存在
    c_exact = verify_memo_citation("doc_1:seg_001", "念大學是理所當然的決定", sent_map)
    assert c_exact.verified is True
    assert c_exact.verification_method == "exact"

    # 2. 正規化後逐字存在（簡體＋半形）
    c_norm = verify_memo_citation("doc_1:seg_001", "认为念大学是理所当然的决定(100%如此)", sent_map)
    assert c_norm.verified is True
    assert c_norm.verification_method == "normalized"

    # 3. 捏造引文
    c_fake = verify_memo_citation("doc_1:seg_001", "模型自己編造的句子", sent_map)
    assert c_fake.verified is False
    assert c_fake.verification_error is not None

    # 4. segment_id 不存在於送出的段落中
    c_missing = verify_memo_citation("doc_999:seg_999", "念大學是理所當然", sent_map)
    assert c_missing.verified is False
    assert c_missing.verification_method == "segment_not_sent"

    # 5. 壞 JSON 解析不崩潰
    bad = parse_memo_response("{broken json!!!", sent_map)
    assert bad.parse_error is not None
    assert bad.paragraphs == []


def test_memo_sonnet_call_versions_debug_replay_and_exports(tmp_path: Path) -> None:
    paths, docs, cb, ann = _seed_project_with_deid(tmp_path)
    evals = evaluate_codebook_on_documents(cb, docs, ann)
    logger = DecisionLogger(paths.decision_log_path)
    record_privacy_consent(paths.decision_log_path)
    method_card = CardRepository().get_method_card("qca_mayring")

    captured_kwargs: list[dict[str, Any]] = []

    class FakeSonnetMessages:
        def create(self, **kwargs: Any) -> Any:
            captured_kwargs.append(kwargs)
            payload = {
                "paragraphs": [
                    {
                        "text": "受訪者展現跨世代延續的升學預設，但也出現新舊場域落差。",
                        "citations": [
                            {"segment_id": "doc_m6_1:seg_002", "quote": "突然覺得格格不入"},
                            {"segment_id": "doc_m6_2:seg_001", "quote": "這句是捏造的引文"},
                        ],
                    }
                ],
                "open_questions": ["是否與家庭經濟條件有關？"],
                "limitations": ["目前僅納入 2 份訪談，代表性有限。"],
            }
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=800,
                    output_tokens=320,
                    cache_creation_input_tokens=400,
                    cache_read_input_tokens=0,
                ),
            )

    client = LLMClient(
        api_key="sk-ant-mock-memo-secret-9999",
        paths=paths,
        client_factory=lambda _k: SimpleNamespace(messages=FakeSonnetMessages()),
    )

    memo = generate_ai_memo_draft(
        project_name="default",
        memo_type="comparison_memo",
        codes=[cb.get_code("habitus")],
        documents=docs,
        evaluations=evals,
        llm_client=client,
        paths=paths,
        logger=logger,
        method_card=method_card,
        include_rule=False,
        effort="high",
        debug_mode=True,
    )

    # 驗證 API 參數：SONNET、max_tokens=8000、output_config 合併 effort+format、無 temperature/top_p/top_k、cache_control
    assert len(captured_kwargs) == 1
    kw = captured_kwargs[0]
    assert kw["model"] == SONNET
    assert kw["max_tokens"] == MEMO_MAX_TOKENS == 8000
    assert kw["output_config"]["effort"] == "high"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in kw
    assert "top_p" not in kw
    assert "top_k" not in kw
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"}

    # 驗證引用驗證計數（1 筆通過、1 筆捏造失敗）
    assert memo.status == "ai_draft"
    assert memo.verified_citations_count == 1
    assert memo.unverified_citations_count == 1
    assert memo.ai_usage is not None
    assert memo.ai_usage.prompt_version == MEMO_PROMPT_VERSION
    assert memo_file_path(paths, "default", memo.memo_id).exists()

    # 除錯紀錄已存檔且不含金鑰，並可重播
    assert memo.ai_usage.debug_run_id is not None
    dbg_recs = list_debug_call_records(paths, memo.ai_usage.debug_run_id)
    assert len(dbg_recs) == 1
    assert "sk-ant-mock-memo-secret-9999" not in dbg_recs[0][0].read_text(encoding="utf-8")
    replay_rec, replay_parsed, replay_path = replay_memo_debug_call(
        debug_file_path_obj=dbg_recs[0][0],
        llm_client=client,
        paths=paths,
        documents=docs,
    )
    assert replay_rec.is_replay is True
    assert replay_path.exists()
    assert len(replay_parsed.paragraphs) == 1

    # 編輯保存版本 2 → 定稿版本 3，保留 AI 原稿版本 1
    edited_paras = [
        memo.paragraphs[0].model_copy(update={"text": "研究者修訂後的分析文字。"}),
    ]
    memo_v2 = update_memo_draft(
        memo,
        paragraphs=edited_paras,
        open_questions=memo.open_questions,
        limitations=memo.limitations,
        paths=paths,
        logger=logger,
        edit_note="刪除無根據推論",
    )
    assert memo_v2.status == "researcher_edited"
    assert len(memo_v2.versions) == 2
    assert memo_v2.versions[0].author == "ai"
    assert "受訪者展現跨世代延續" in memo_v2.versions[0].paragraphs[0].text

    memo_v3 = finalize_memo(memo_v2, paths=paths, logger=logger, reason="確認定稿")
    assert memo_v3.status == "finalized"
    assert len(memo_v3.versions) == 3

    # 重新讀取磁碟版本確認持久化
    reloaded = load_memo(memo_file_path(paths, "default", memo.memo_id))
    assert reloaded.status == "finalized"
    assert len(reloaded.versions) == 3

    # 匯出 Markdown 與 docx：標示 AI 協助與 [受訪者/文件 id, segment_id] 格式
    md = export_memo_markdown(reloaded)
    assert "AI 協助草稿" in md
    assert "[[受訪者1]/doc_m6_1, doc_m6_1:seg_002]" in md
    assert "⚠ 引用無法驗證" in md

    docx_bytes = export_memo_docx(reloaded)
    parsed_docx = DocxDocument(io.BytesIO(docx_bytes))
    docx_text = "\n".join(p.text for p in parsed_docx.paragraphs)
    assert "AI 協助草稿" in docx_text
    assert "[[受訪者1]/doc_m6_1, doc_m6_1:seg_002]" in docx_text

    # 決策紀錄不含段落全文
    log_txt = paths.decision_log_path.read_text(encoding="utf-8")
    assert "研究者修訂後的分析文字" not in log_txt
    assert len(logger.filter(stage=STAGE_5_ANALYSIS, action="memo_created")) == 1
    assert len(logger.filter(stage=STAGE_5_ANALYSIS, action="memo_updated")) == 1
    assert len(logger.filter(stage=STAGE_5_ANALYSIS, action="memo_finalized")) == 1

    # 完全手寫備忘錄
    manual = create_manual_memo(
        project_name="default",
        title="純手寫反思筆記",
        memo_type="reflexive_memo",
        codes=[cb.get_code("field_gap")],
        initial_paragraphs=["這是我自己寫的反思。"],
        paths=paths,
        logger=logger,
    )
    assert manual.is_ai_assisted is False
    assert "【研究者手寫】" in export_memo_markdown(manual)


def test_audit_trail_contains_required_sections_and_never_leaks_secrets_or_private_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, docs, cb, ann = _seed_project_with_deid(tmp_path)
    logger = DecisionLogger(paths.decision_log_path)

    # 刻意放入假金鑰於環境變數，並建立一份含敏感原文的去識別化對照表於 data/private/
    secret_key = "sk-ant-audit-leak-guard-77778888"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret_key)

    raw_doc = Document(
        document_id="doc_sensitive",
        title="敏感訪談",
        source="sensitive.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="王大明機密原文住址台北秘密街99號",
        segments=[
            Segment(
                segment_id="doc_sensitive:seg_001",
                document_id="doc_sensitive",
                index=0,
                text="王大明機密原文住址台北秘密街99號",
                speaker="王大明",
                source="sensitive.txt",
                char_start=0,
                char_end=17,
            )
        ],
    )
    cands = generate_candidates(raw_doc, user_lists=UserEntityLists(persons=["王大明"], locations=["台北秘密街99號"]))
    accepted = [c.model_copy(update={"status": CandidateStatus.ACCEPTED}) for c in cands]
    deid_res = apply_redactions(raw_doc, accepted)
    saved = save_deidentification_outputs(deid_res, paths)
    logger.log_deidentification_confirmation(
        document_id=raw_doc.document_id,
        source=raw_doc.source,
        candidates=accepted,
        overall_reason=f"測試理由（即使誤貼金鑰 {secret_key} 也不應外洩）",
        output_files={k: str(v) for k, v in saved.items()},
    )
    logger.log_stage2_selection(
        mode="guided",
        method_card_id="qca_mayring",
        method_card_name="質性內容分析（Mayring）",
        framework_card_ids=["fw_bourdieu_practice"],
        framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
        selection_reason="系統化分析選擇理由",
    )
    logger.log_code_created(project_name="default", code_id="habitus", code_name="慣習", reason="初始代碼")

    report = build_audit_trail_report(paths, project_name="default", codebook=cb)
    md = export_audit_report_markdown(report)
    docx_bytes = export_audit_report_docx(report)
    xlsx_bytes = export_audit_report_excel(report)

    # 必要段落與中英文 AI 聲明存在
    assert "## 1. 研究流程時間軸" in md
    assert "## 2. 去識別化摘要" in md
    assert "## 3. 編碼簿演變紀錄" in md
    assert "## 4. 決策點與編碼者一致性" in md
    assert "## 5. AI 使用揭露" in md
    assert "AI 使用聲明" in md
    assert "AI Use Disclosure Statement Draft (English)" in md

    # 絕不含金鑰、對照表內容、未去識別化原文
    docx_text = "\n".join(p.text for p in DocxDocument(io.BytesIO(docx_bytes)).paragraphs)
    for output_text in (md, docx_text):
        assert secret_key not in output_text
        assert "王大明" not in output_text
        assert "台北秘密街99號" not in output_text

    # 驗證 Excel 亦不含敏感資訊
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    xlsx_all_text = "\n".join(
        str(cell)
        for ws in wb.worksheets
        for row in ws.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    )
    assert secret_key not in xlsx_all_text
    assert "王大明" not in xlsx_all_text
    assert "台北秘密街99號" not in xlsx_all_text


def test_project_backup_excludes_private_and_debug_by_default_and_restores_safely(tmp_path: Path) -> None:
    paths, docs, cb, ann = _seed_project_with_deid(tmp_path)
    logger = DecisionLogger(paths.decision_log_path)

    # 建立機密對照表、除錯檔與 .env，確認預設備份絕不包含
    (paths.private_dir / "secret.mapping.json").write_text('{"secret": "real_name"}', encoding="utf-8")
    (paths.llm_debug_dir / "run1").mkdir(parents=True, exist_ok=True)
    (paths.llm_debug_dir / "run1" / "0.json").write_text('{"debug": true}', encoding="utf-8")
    (paths.base_dir / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-test-0000\n", encoding="utf-8")

    zip_default, manifest = export_project_backup_zip(paths, "default", include_private_mapping=False, logger=logger)
    with zipfile.ZipFile(io.BytesIO(zip_default), "r") as zf:
        names = set(zf.namelist())
    assert BACKUP_MANIFEST_NAME in names
    assert "data/codebook/default/codebook.yaml" in names
    assert "data/codebook/default/manual_annotations.yaml" in names
    assert not any(n.startswith("data/private/") for n in names)
    assert not any("llm_debug" in n for n in names)
    assert ".env" not in names
    assert manifest.includes_private_mapping is False

    # 勾選 include_private_mapping=True 才納入 data/private/（仍排除 llm_debug 與 .env）
    zip_priv, manifest_priv = export_project_backup_zip(paths, "default", include_private_mapping=True)
    with zipfile.ZipFile(io.BytesIO(zip_priv), "r") as zf:
        names_priv = set(zf.namelist())
    assert "data/private/secret.mapping.json" in names_priv
    assert not any("llm_debug" in n for n in names_priv)
    assert manifest_priv.includes_private_mapping is True

    # 嘗試還原到既有專案名稱 → 必須拒絕覆蓋
    with pytest.raises(FileExistsError):
        restore_project_backup_zip(zip_default, paths, target_project_name="default")

    # 還原到新專案名稱 → 成功且 project_name 已更新、不覆蓋原專案
    summary = restore_project_backup_zip(zip_default, paths, target_project_name="restored_v2", logger=logger)
    assert summary.target_project == "restored_v2"
    restored_cb = load_codebook(codebook_file_path(paths, "restored_v2"))
    assert restored_cb.project_name == "restored_v2"
    assert len(restored_cb.codes) == len(cb.codes)
    # 原專案完好無損
    assert load_codebook(codebook_file_path(paths, "default")).project_name == "default"


def test_check_public_release_passes_on_clean_repo_and_flags_dirty_temp_repo(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "scripts" / "check_public_release.py"

    # 1. 對目前乾淨的 repo 應通過（exit 0）
    clean_proc = subprocess.run(
        ["python3", str(script_path), "--repo-root", str(repo_root)],
        capture_output=True,
        text=True,
    )
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr

    # 2. 在暫存 git repo 刻意放入 .env 與假身分證字號 → 應報錯（exit 1）
    dirty_repo = tmp_path / "dirty_repo"
    dirty_repo.mkdir()
    subprocess.run(["git", "-C", str(dirty_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(dirty_repo), "config", "user.email", "test@example.test"], check=True)
    subprocess.run(["git", "-C", str(dirty_repo), "config", "user.name", "Test"], check=True)

    fake_leaked_key = "".join(["sk-ant-", "api03-", "randomValue99887766"])
    fake_national_id = "B" + "123456789"
    (dirty_repo / ".env").write_text(f"ANTHROPIC_API_KEY={fake_leaked_key}\n", encoding="utf-8")
    (dirty_repo / "notes.txt").write_text(f"受訪者身分證字號：{fake_national_id}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(dirty_repo), "add", "-f", ".env", "notes.txt"], check=True)

    dirty_proc = subprocess.run(
        ["python3", str(script_path), "--repo-root", str(dirty_repo)],
        capture_output=True,
        text=True,
    )
    assert dirty_proc.returncode == 1
    assert ".env" in dirty_proc.stdout
    assert fake_national_id in dirty_proc.stdout


def test_audit_separates_ai_candidates_from_researcher_overrides() -> None:
    """AI 判為不符合、但研究者自行改判納入者，不應算進 AI 候選的接受數與接受率。"""
    from qualcoder.analysis.audit import AIDisclosureSummary, build_ai_disclosure_statements
    ai = AIDisclosureSummary(
        total_calls=2, models_used=["claude-haiku-5-5"], features_used=["stage4_semantic_expansion"],
        semantic_candidates_total=1, semantic_accepted=1, semantic_rejected=0,
        semantic_researcher_overrides=2, semantic_acceptance_rate=1.0,
    )
    zh, en = build_ai_disclosure_statements(method_card_name="質性內容分析（Mayring）", ai=ai)
    text = zh + " " + en
    assert "共提出 1 筆候選段落" in text and "接受 1 筆" in text
    assert "另有 2 筆段落 AI 判斷為不符合" in text
    assert "2 segments judged non-matching" in text
