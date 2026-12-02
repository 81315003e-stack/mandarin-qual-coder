"""M7 私人筆記區段（#####）、研究日誌（反思日誌）、審計報告與備份還原測試（對應 Done Means #4, #5, #6）。"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from docx import Document as DocxDocument

from qualcoder.analysis import (
    build_audit_trail_report,
    export_audit_report_docx,
    export_audit_report_excel,
    export_audit_report_markdown,
    export_project_backup_zip,
    restore_project_backup_zip,
)
from qualcoder.cards import MethodCard, MethodStage
from qualcoder.cases import (
    AttributeDefinition,
    CaseAttributesStore,
    CaseRecord,
    load_case_attributes,
    save_case_attributes,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    CodeExample,
    ManualAnnotation,
    ManualAnnotationStore,
    codebook_file_path,
    evaluate_codebook_on_documents,
    save_codebook,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.journal import (
    create_journal_entry,
    create_journal_entry_from_decision,
    delete_journal_entry,
    export_journal_docx,
    export_journal_markdown,
    filter_journal_entries,
    journal_file_path,
    list_notable_decisions_for_reflection,
    load_journal_entries,
    update_journal_entry,
)
from qualcoder.llm import (
    LLMClient,
    create_manual_memo,
    export_memo_docx,
    export_memo_markdown,
    generate_ai_memo_draft,
    record_privacy_consent,
    request_coding_hint,
    run_semantic_expansion,
    split_private_section,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _docx_all_text(docx_bytes: bytes) -> str:
    d = DocxDocument(io.BytesIO(docx_bytes))
    return "\n".join(p.text for p in d.paragraphs)


# ── Done means #4：split_private_section 邊界與所有 LLM 路徑防洩漏 ────────────


@pytest.mark.parametrize(
    ("raw", "expected_vis", "expected_priv"),
    [
        (None, "", ""),
        ("", "", ""),
        ("沒有標記的一般文字", "沒有標記的一般文字", ""),
        ("## 二級標題\n### 三級標題\n#### 四級標題", "## 二級標題\n### 三級標題\n#### 四級標題", ""),
        ("#####全部都是私人筆記", "", "全部都是私人筆記"),
        ("公開內容\n#####\n私人筆記內容", "公開內容", "私人筆記內容"),
        ("公開內容\n＃＃＃＃＃\n全形私人筆記", "公開內容", "全形私人筆記"),
        ("公開\n#＃#＃#\n混用標記私人筆記", "公開", "混用標記私人筆記"),
        ("公開段\n#####\n第一段私人\n#####\n第二段私人", "公開段", "第一段私人\n#####\n第二段私人"),
    ],
)
def test_split_private_section_boundaries(
    raw: str | None,
    expected_vis: str,
    expected_priv: str,
) -> None:
    vis, priv = split_private_section(raw)
    assert vis == expected_vis
    assert priv == expected_priv


def test_all_llm_prompt_paths_and_debug_logs_strip_private_section(tmp_path: Path) -> None:
    """Done means #4：hints、semantic、memo 三條 LLM 路徑之請求 payload、llm_debug 與 llm_usage 皆絕不含私人段落字串。"""
    sentinel = "PRIVATE_SENTINEL_XYZ_999"
    sentinel_fw = "FULLWIDTH_SECRET_ABC_888"

    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    record_privacy_consent(paths.decision_log_path)

    doc = Document(
        document_id="doc_priv",
        title="去識別化訪談",
        source="priv.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="我們家一向如此，大家都很習慣這樣安排。",
        segments=[
            Segment(
                segment_id="doc_priv:seg_001",
                document_id="doc_priv",
                index=0,
                text="我們家一向如此，大家都很習慣這樣安排。",
                speaker="[受訪者1]",
                source="priv.txt",
                char_start=0,
                char_end=19,
            )
        ],
        metadata={"deidentified": True},
    )
    save_deidentified_document(doc, paths)

    method_card = MethodCard(
        id="m_custom",
        name=f"主題分析 ##### {sentinel}",
        lineage="主題分析",
        epistemology="建構主義",
        logic="歸納",
        stages=[MethodStage(id="s1", name="初始", description=f"說明 ##### {sentinel}", ai_role="只提問")],
        memo_prompts=[f"這段呈現什麼意義？\n＃＃＃＃＃\n{sentinel_fw}"],
    )

    code = Code(
        id="habitus",
        name="慣習",
        definition=f"內化傾向。\n#####\n{sentinel}",
        inclusion=f"理所當然的說法。\n＃＃＃＃＃\n{sentinel_fw}",
        exclusion=f"純粹客觀行程。\n#####\n{sentinel}",
        typical_examples=[
            CodeExample(
                segment_id="doc_priv:seg_001",
                document_id="doc_priv",
                quote="我們家一向如此",
                note=f"典型說明 ##### {sentinel}",
            )
        ],
        borderline_examples=[
            CodeExample(
                segment_id="doc_priv:seg_001",
                document_id="doc_priv",
                quote="大家都很習慣",
                note=f"邊界說明 ＃＃＃＃＃ {sentinel_fw}",
            )
        ],
    )
    cb = Codebook(project_name="default", codes=[code])
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(code_id="habitus", document_id="doc_priv", segment_id="doc_priv:seg_001", label="should_code", source="manual")
        ],
    )
    evals = evaluate_codebook_on_documents(cb, [doc], ann)

    # 既有備忘錄含有私人筆記，將作為 memo 起草參考傳入
    existing_memo = create_manual_memo(
        project_name="default",
        title=f"先前備忘錄 ##### {sentinel}",
        memo_type="code_memo",
        codes=[code],
        initial_paragraphs=[f"公開的先前觀察。\n#####\n{sentinel}\n＃＃＃＃＃\n{sentinel_fw}"],
        open_questions=[f"公開問題？ ##### {sentinel}"],
        limitations=[f"公開限制 ##### {sentinel_fw}"],
        paths=paths,
    )

    captured: list[dict[str, Any]] = []

    class FakeAllLLM:
        def __init__(self, _key: str) -> None:
            self.messages = self

        def count_tokens(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(input_tokens=150)

        def create(self, **kwargs: Any) -> Any:
            captured.append(kwargs)
            out_fmt = (kwargs.get("output_config") or {}).get("format")
            if out_fmt is None:
                # hints 路徑
                txt = "1. 這段話背後隱含哪些不被質疑的日常預設？"
            elif "judgments" in json.dumps(out_fmt):
                # semantic 路徑
                txt = json.dumps(
                    {
                        "judgments": [
                            {
                                "segment_id": "doc_priv:seg_001",
                                "match": True,
                                "confidence": "high",
                                "quote": "我們家一向如此",
                                "reason": "符合慣習定義。",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            else:
                # memo 路徑
                txt = json.dumps(
                    {
                        "paragraphs": [
                            {
                                "text": "受訪者自然接受家庭安排。",
                                "citations": [{"segment_id": "doc_priv:seg_001", "quote": "我們家一向如此"}],
                            }
                        ],
                        "open_questions": ["其他受訪者如何看待？"],
                        "limitations": ["僅一段。"],
                    },
                    ensure_ascii=False,
                )
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=txt)],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=120, output_tokens=60, cache_creation_input_tokens=0, cache_read_input_tokens=0),
            )

    client = LLMClient(api_key="sk-ant-mock-priv-0002", paths=paths, client_factory=FakeAllLLM)

    # 1. Hints 路徑
    request_coding_hint(
        llm_client=client,
        document=doc,
        segment=doc.segments[0],
        method_card=method_card,
        existing_code_names=[f"慣習 ##### {sentinel}"],
        researcher_note=f"公開思考\n#####\n{sentinel}\n＃＃＃＃＃\n{sentinel_fw}",
        project_name="default",
    )

    # 2. Semantic 路徑（含 debug_mode=True）
    run_semantic_expansion(
        project_name="default",
        codebook=cb,
        documents=[doc],
        annotations=ann,
        llm_client=client,
        paths=paths,
        selected_code_ids=["habitus"],
        scope="all",
        debug_mode=True,
    )

    # 3. Memo 路徑（含 debug_mode=True ＋ 帶入既有備忘錄與補充文字）
    generate_ai_memo_draft(
        project_name="default",
        memo_type="code_memo",
        codes=[code],
        documents=[doc],
        evaluations=evals,
        llm_client=client,
        paths=paths,
        method_card=method_card,
        debug_mode=True,
        existing_memos=[existing_memo],
        existing_memo_text=f"公開補充脈絡。\n＃＃＃＃＃\n{sentinel_fw}",
    )

    assert len(captured) == 3
    for idx, req in enumerate(captured):
        serialized = json.dumps(req, ensure_ascii=False)
        assert sentinel not in serialized, f"請求 #{idx} 洩漏半形私人筆記！"
        assert sentinel_fw not in serialized, f"請求 #{idx} 洩漏全形私人筆記！"

    # 驗證公開文字確實有進到 memo 請求
    memo_req_str = json.dumps(captured[2], ensure_ascii=False)
    assert "公開的先前觀察" in memo_req_str
    assert "公開補充脈絡" in memo_req_str

    # 驗證 llm_debug 檔案全部不含私人段落
    debug_files = list(paths.llm_debug_dir.rglob("*.json"))
    assert len(debug_files) >= 2
    for df in debug_files:
        raw = df.read_text(encoding="utf-8")
        assert sentinel not in raw
        assert sentinel_fw not in raw

    # 驗證 llm_usage.jsonl 不含私人段落
    usage_raw = paths.llm_usage_log_path.read_text(encoding="utf-8")
    assert sentinel not in usage_raw
    assert sentinel_fw not in usage_raw


# ── Done means #5 & #6：匯出、審計報告、研究日誌 CRUD、決策連結與備份還原 ────────


def test_memo_journal_export_and_audit_private_section_rules(tmp_path: Path) -> None:
    """Done means #5：備忘錄與日誌匯出預設不含私人段落，勾選後才含；審計報告永遠不含。"""
    secret_memo = "MEMO_PRIVATE_ONLY_777"
    secret_journal = "JOURNAL_PRIVATE_ONLY_666"
    secret_dec = "DECISION_PRIVATE_ONLY_555"

    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    logger = DecisionLogger(paths.decision_log_path)
    logger.log(
        stage=STAGE_3_CODEBOOK,
        action="code_created",
        content={"project_name": "default", "code_id": "c1", "code_name": "主題甲"},
        reason=f"公開理由 ##### {secret_dec}",
    )

    code = Code(id="c1", name="主題甲", definition="公開定義")
    memo = create_manual_memo(
        project_name="default",
        title="分析備忘錄一",
        memo_type="code_memo",
        codes=[code],
        initial_paragraphs=[f"這是公開的分析段落。\n#####\n{secret_memo}"],
        open_questions=[f"公開問題？\n＃＃＃＃＃\n{secret_memo}"],
        paths=paths,
    )

    # 備忘錄匯出：預設不含私人筆記
    md_default = export_memo_markdown(memo)
    docx_default = _docx_all_text(export_memo_docx(memo))
    assert "這是公開的分析段落" in md_default
    assert secret_memo not in md_default
    assert secret_memo not in docx_default

    # 備忘錄匯出：勾選包含私人筆記後才含
    md_priv = export_memo_markdown(memo, include_private=True)
    docx_priv = _docx_all_text(export_memo_docx(memo, include_private=True))
    assert secret_memo in md_priv
    assert secret_memo in docx_priv

    # 研究日誌：勾選納入審計報告但內含私人筆記
    entry = create_journal_entry(
        paths=paths,
        project_name="default",
        title="方法反思一",
        content=f"今天重新審視主題邊界。\n#####\n{secret_journal}",
        tags=["方法決策", "理論想法"],
        stage=STAGE_3_CODEBOOK,
        include_in_audit=True,
    )

    # 日誌匯出：預設不含，勾選才含
    j_md_def = export_journal_markdown([entry])
    j_docx_def = _docx_all_text(export_journal_docx([entry]))
    assert "今天重新審視主題邊界" in j_md_def
    assert secret_journal not in j_md_def
    assert secret_journal not in j_docx_def

    j_md_priv = export_journal_markdown([entry], include_private=True)
    j_docx_priv = _docx_all_text(export_journal_docx([entry], include_private=True))
    assert secret_journal in j_md_priv
    assert secret_journal in j_docx_priv

    # 審計報告（Markdown / Word / Excel）：包含勾選日誌的公開內容，但永遠不含任何私人筆記
    report = build_audit_trail_report(paths, project_name="default")
    assert report.journal_summary.total_entries == 1
    assert report.journal_summary.tag_counts["方法決策"] == 1
    assert len(report.journal_summary.included_entries) == 1
    assert "今天重新審視主題邊界" in report.journal_summary.included_entries[0].content_public
    assert secret_journal not in report.journal_summary.included_entries[0].content_public

    audit_md = export_audit_report_markdown(report)
    audit_docx_txt = _docx_all_text(export_audit_report_docx(report))
    audit_xlsx_bytes = export_audit_report_excel(report)
    assert "研究日誌摘要" in audit_md
    assert "今天重新審視主題邊界" in audit_md
    for secret_str in (secret_memo, secret_journal, secret_dec):
        assert secret_str not in audit_md
        assert secret_str not in audit_docx_txt

    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(audit_xlsx_bytes))
    assert "研究日誌摘要" in wb.sheetnames
    all_xlsx_text = "\n".join(
        str(v)
        for name in wb.sheetnames
        for row in wb[name].iter_rows(values_only=True)
        for v in row
        if v is not None
    )
    for secret_str in (secret_memo, secret_journal, secret_dec):
        assert secret_str not in all_xlsx_text


def test_journal_crud_filter_decision_link_and_backup_restore(tmp_path: Path) -> None:
    """Done means #6：日誌新增、編輯、刪除、篩選、從決策紀錄建立連結條目；備份 zip 含日誌與屬性且還原正確。"""
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    logger = DecisionLogger(paths.decision_log_path)

    # 建立編碼簿、屬性與決策紀錄
    cb = Codebook(project_name="study1", codes=[Code(id="c1", name="主題甲", definition="定義")])
    save_codebook(cb, codebook_file_path(paths, "study1"))

    attr_store = CaseAttributesStore(
        project_name="study1",
        attributes=[AttributeDefinition(id="role", name="角色", attr_type="categorical", options=["主管", "員工"])],
        cases=[CaseRecord(case_id="doc_1", name="訪談1", document_ids=["doc_1"], attributes={"角色": "員工"})],
    )
    save_case_attributes(attr_store, paths)

    dec = logger.log_decision_point_resolved(
        project_name="study1",
        detection_type="high_cooccurrence",
        code_ids=["c1", "c2"],
        choice="merge",
        reason="兩代碼語意高度重疊決定合併",
    )

    # 1. 新增、編輯、篩選、刪除
    e1 = create_journal_entry(
        paths=paths,
        project_name="study1",
        title="初讀訪談感受",
        content="對資料的初步感受記錄。",
        tags=["對資料的感受"],
        stage=STAGE_3_CODEBOOK,
        linked_code_ids=["c1"],
        created_at=datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc),
    )
    e2 = create_journal_entry(
        paths=paths,
        project_name="study1",
        title="與指導教授討論",
        content="教授建議釐清慣習與策略的界線。",
        tags=["與指導教授討論", "理論想法"],
        stage="⑤ 分析結果與報告",
        created_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        include_in_audit=True,
    )
    assert journal_file_path(paths, "study1").exists()

    e1_updated = update_journal_entry(
        paths=paths,
        project_name="study1",
        entry_id=e1.entry_id,
        title="初讀訪談感受（修訂）",
        content="更新後的感受記錄。",
        tags=["對資料的感受", "編碼反思"],
    )
    assert e1_updated.title == "初讀訪談感受（修訂）"

    # 從決策紀錄建立連結條目
    notable = list_notable_decisions_for_reflection(logger.read_all(), project_name="study1")
    assert len(notable) == 1
    e3 = create_journal_entry_from_decision(
        dec,
        paths=paths,
        project_name="study1",
        logger=logger,
    )
    assert e3.linked_decision_id == dec.decision_id
    assert "c1" in e3.linked_code_ids and "c2" in e3.linked_code_ids
    assert "方法決策" in e3.tags

    all_entries = load_journal_entries(paths, "study1")
    assert len(all_entries) == 3

    # 篩選：標籤、關卡、日期範圍
    assert len(filter_journal_entries(all_entries, tags=["理論想法"])) == 1
    assert len(filter_journal_entries(all_entries, stage=STAGE_3_CODEBOOK)) == 2
    assert len(filter_journal_entries(all_entries, date_from=date(2026, 12, 1))) == 2
    assert len(filter_journal_entries(all_entries, keyword="指導教授")) == 1

    # 刪除一筆
    assert delete_journal_entry(paths=paths, project_name="study1", entry_id=e1.entry_id) is True
    assert len(load_journal_entries(paths, "study1")) == 2

    # 2. 備份 zip 必含屬性與日誌，且還原至新專案正確
    zip_bytes, manifest = export_project_backup_zip(paths, project_name="study1")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
        names = set(zf.namelist())
    assert "data/cases/study1/attributes.yaml" in names
    assert "data/journal/study1/entries.jsonl" in names
    assert all(not n.startswith("data/private/") for n in names)

    summary = restore_project_backup_zip(zip_bytes, paths, target_project_name="study1_copy")
    assert summary.target_slug == "study1_copy"

    restored_attrs = load_case_attributes(paths, "study1_copy")
    assert restored_attrs.project_name == "study1_copy"
    assert len(restored_attrs.attributes) == 1
    assert restored_attrs.cases[0].attributes["角色"] == "員工"

    restored_journal = load_journal_entries(paths, "study1_copy")
    assert len(restored_journal) == 2
    assert all(e.project_name == "study1_copy" for e in restored_journal)
    assert any(e.linked_decision_id == dec.decision_id for e in restored_journal)


def test_transcript_text_with_hashes_is_not_treated_as_private_note() -> None:
    """##### 規則只適用研究者筆記；受訪者原文（例如社群貼文的分隔線）必須完整送出。"""
    from qualcoder.llm.hints import build_hint_user_message

    text = "前半段內容 ##### 後半段也是受訪者說的話"
    msg = build_hint_user_message(segment_text=text, method_card=None, existing_code_names=[])
    assert "後半段也是受訪者說的話" in msg
