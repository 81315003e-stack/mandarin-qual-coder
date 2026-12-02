"""編碼簿資料模型、框架帶入、例子引文驗證、命中／漏抓／誤抓、最終編碼、YAML/Excel/MD 匯出與決策紀錄測試。"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from openpyxl import load_workbook

from qualcoder.cards import CardRepository
from qualcoder.codebook import (
    CODEBOOK_SCHEMA_VERSION,
    DEIDENTIFIED_SHARE_REMINDER,
    Code,
    Codebook,
    CodebookValidationError,
    CodeExample,
    ManualAnnotationStore,
    RuleSpec,
    annotations_file_path,
    build_segments_index,
    codebook_file_path,
    create_code_with_history,
    draft_codes_from_framework_card,
    evaluate_code_on_documents,
    evaluate_codebook_on_documents,
    export_codebook_excel,
    export_codebook_markdown,
    export_codebook_yaml,
    load_codebook,
    load_manual_annotations,
    parse_codebook_yaml,
    save_codebook,
    save_manual_annotations,
    set_manual_annotation,
    update_code_with_history,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _make_sample_docs() -> list[Document]:
    doc1 = Document(
        document_id="doc_interview_a",
        title="訪談甲（去識別化）",
        source="interview_a.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id="doc_interview_a:seg_001",
                document_id="doc_interview_a",
                index=0,
                text="我們家從小就覺得念研究所是理所當然的事。",
                speaker="[受訪者1]",
                source="interview_a.txt",
                char_start=0,
                char_end=21,
            ),
            Segment(
                segment_id="doc_interview_a:seg_002",
                document_id="doc_interview_a",
                index=1,
                text="那段新聞講的是理所當然的假廣告，跟我的經驗無關。",
                speaker="[受訪者1]",
                source="interview_a.txt",
                char_start=22,
                char_end=46,
            ),
            Segment(
                segment_id="doc_interview_a:seg_003",
                document_id="doc_interview_a",
                index=2,
                text="當時我根本沒思考過別條路，就照著家裡步調走。",
                speaker="[受訪者1]",
                source="interview_a.txt",
                char_start=47,
                char_end=69,
            ),
        ],
    )
    doc2 = Document(
        document_id="doc_interview_b",
        title="訪談乙（去識別化）",
        source="interview_b.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id="doc_interview_b:seg_001",
                document_id="doc_interview_b",
                index=0,
                text="在這個領域裡，學歷證照跟人脈都很關鍵。",
                speaker="[受訪者2]",
                source="interview_b.txt",
                char_start=0,
                char_end=19,
            ),
            Segment(
                segment_id="doc_interview_b:seg_002",
                document_id="doc_interview_b",
                index=1,
                text="對我們來說出國交換本來就是理所當然的選項。",
                speaker="[受訪者2]",
                source="interview_b.txt",
                char_start=20,
                char_end=41,
            ),
        ],
    )
    return [doc1, doc2]


def test_framework_card_concepts_draft_initial_codes_without_auto_enabling_rules() -> None:
    repo = CardRepository()
    bourdieu = repo.get_framework_card("fw_bourdieu_practice")
    drafts = draft_codes_from_framework_card(bourdieu)

    assert len(drafts) == len(bourdieu.constructs)
    habitus = next(c for c in drafts if c.id == "habitus")
    assert habitus.name == "慣習"
    assert "內化" in habitus.definition
    assert habitus.origin == "framework:fw_bourdieu_practice/habitus"
    # 只帶入概念 id、名稱、定義與 origin；不自動產生建議關鍵詞，規則清單保持空白
    assert habitus.suggested_keywords == []
    assert habitus.rules == []
    assert all(d.suggested_keywords == [] and d.rules == [] for d in drafts)


def test_hits_missed_false_positives_and_final_coding_formula_with_separate_storage(
    tmp_path: Path,
) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _make_sample_docs()

    code = create_code_with_history(
        Code(
            id="habitus",
            name="慣習",
            definition="內化而成的理所當然傾向",
            origin="framework:fw_bourdieu_practice/habitus",
            rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])],
        )
    )

    # 人工標記獨立於規則儲存：
    # - doc_interview_a:seg_002 規則抓到但為誤抓（false_positive）
    # - doc_interview_a:seg_003 規則未抓但人工標為應編（should_code -> 漏抓）
    # - doc_interview_a:seg_001 規則抓到且人工也標為應編（不應重複計入最終編碼）
    ann_store = ManualAnnotationStore(project_name="bourdieu_demo")
    ann_store = set_manual_annotation(
        ann_store,
        code_id="habitus",
        document_id="doc_interview_a",
        segment_id="doc_interview_a:seg_002",
        label="false_positive",
        note="只是談新聞廣告",
    )
    ann_store = set_manual_annotation(
        ann_store,
        code_id="habitus",
        document_id="doc_interview_a",
        segment_id="doc_interview_a:seg_003",
        label="should_code",
        note="隱含未曾質疑的慣習",
    )
    ann_store = set_manual_annotation(
        ann_store,
        code_id="habitus",
        document_id="doc_interview_a",
        segment_id="doc_interview_a:seg_001",
        label="should_code",
    )

    ann_path = annotations_file_path(paths, "bourdieu_demo")
    save_manual_annotations(ann_store, ann_path)
    reloaded_ann = load_manual_annotations(ann_path, project_name="bourdieu_demo")
    assert len(reloaded_ann.annotations) == 3

    ev = evaluate_code_on_documents(code, docs, reloaded_ann)
    # 原始規則命中 3 段（a:001, a:002, b:002）
    assert [h.segment_id for h in ev.rule_hits] == [
        "doc_interview_a:seg_001",
        "doc_interview_a:seg_002",
        "doc_interview_b:seg_002",
    ]
    # 有效命中 = R - M_fp = a:001, b:002
    assert [h.segment_id for h in ev.hits] == [
        "doc_interview_a:seg_001",
        "doc_interview_b:seg_002",
    ]
    # 漏抓 = M_pos - R = a:003
    assert [h.segment_id for h in ev.missed] == ["doc_interview_a:seg_003"]
    # 可能誤抓 = R ∩ M_fp = a:002
    assert [h.segment_id for h in ev.false_positives] == ["doc_interview_a:seg_002"]

    # 最終編碼結果 = (R - M_fp) + M_pos，含來源 rule / manual
    final_by_seg = {f.segment_id: f for f in ev.final_codings}
    assert set(final_by_seg.keys()) == {
        "doc_interview_a:seg_001",
        "doc_interview_a:seg_003",
        "doc_interview_b:seg_002",
    }
    assert final_by_seg["doc_interview_a:seg_001"].source == "rule"
    assert final_by_seg["doc_interview_a:seg_001"].manual_confirmed is True
    assert final_by_seg["doc_interview_b:seg_002"].source == "rule"
    assert final_by_seg["doc_interview_a:seg_003"].source == "manual"
    assert ev.rule_source_count == 2
    assert ev.manual_source_count == 1
    assert ev.doc_distribution == {"doc_interview_a": 2, "doc_interview_b": 1}


def test_example_quote_verbatim_validation_on_save(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _make_sample_docs()
    segments_by_id = build_segments_index(docs)
    cb_path = codebook_file_path(paths, "quote_check")

    # 1. 合法逐字引文：存檔成功
    valid_code = Code(
        id="habitus",
        name="慣習",
        typical_examples=[
            CodeExample(
                segment_id="doc_interview_a:seg_001",
                document_id="doc_interview_a",
                quote="覺得念研究所是理所當然的事",
                note="典型案例",
            )
        ],
    )
    cb_ok = Codebook(project_name="quote_check", codes=[valid_code])
    save_codebook(cb_ok, cb_path, segments_by_id=segments_by_id)
    assert cb_path.exists()

    # 2. 改寫或非逐字引文：存檔必須報錯
    bad_quote_code = Code(
        id="habitus",
        name="慣習",
        borderline_examples=[
            CodeExample(
                segment_id="doc_interview_a:seg_001",
                quote="覺得念研究所非常理所當然",  # 原文是「是理所當然」，非逐字
            )
        ],
    )
    cb_bad_quote = Codebook(project_name="quote_check", codes=[bad_quote_code])
    with pytest.raises(CodebookValidationError) as exc_info:
        save_codebook(cb_bad_quote, cb_path, segments_by_id=segments_by_id)
    assert len(exc_info.value.issues) == 1
    assert "逐字引文" in exc_info.value.issues[0].message

    # 3. 不存在的 segment_id：存檔必須報錯
    bad_seg_code = Code(
        id="habitus",
        name="慣習",
        typical_examples=[
            CodeExample(segment_id="nonexistent:seg_999", quote="隨便一段話")
        ],
    )
    cb_bad_seg = Codebook(project_name="quote_check", codes=[bad_seg_code])
    with pytest.raises(CodebookValidationError) as exc_info2:
        save_codebook(cb_bad_seg, cb_path, segments_by_id=segments_by_id)
    assert "找不到指定段落" in exc_info2.value.issues[0].message


def test_codebook_yaml_storage_roundtrip_and_excel_markdown_export(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _make_sample_docs()
    segments_by_id = build_segments_index(docs)

    parent_code = create_code_with_history(
        Code(
            id="capital",
            name="資本",
            definition="行動者在場域中可動員的資源",
            inclusion="提及各類資源、學歷、金錢或人脈",
            exclusion="單純描述心情而無資源動員",
            origin="inductive",
        ),
        reason="建立資本上層分類",
    )
    child_code = create_code_with_history(
        Code(
            id="capital_cultural",
            name="文化資本",
            definition="知識、技能、學歷與證照",
            inclusion="提及學歷、證照、讀書資源",
            exclusion="純金錢開支改編經濟資本",
            parent_id="capital",
            origin="framework:fw_bourdieu_practice/capital_cultural",
            typical_examples=[
                CodeExample(
                    segment_id="doc_interview_b:seg_001",
                    document_id="doc_interview_b",
                    quote="學歷證照跟人脈都很關鍵",
                    note="制度化文化資本",
                )
            ],
            rules=[
                RuleSpec(
                    id="r_cc_1",
                    kind="any_of",
                    terms=["學歷", "證照"],
                    exclude_terms=["假學歷"],
                    exclude_distance=10,
                )
            ],
        )
    )
    child_code, diffs = update_code_with_history(
        child_code,
        child_code.model_copy(update={"name": "文化資本（含學歷證照）"}),
        reason="更明確標示指標",
    )
    assert len(diffs) == 1
    assert len(child_code.history) == 2

    cb = Codebook(
        project_name="bourdieu_study",
        method_card_id="qca_mayring",
        method_card_name="質性內容分析（Mayring）",
        framework_card_ids=["fw_bourdieu_practice"],
        framework_card_names=["布迪厄實踐理論（Theory of Practice）"],
        selected_document_ids=[d.document_id for d in docs],
        codes=[parent_code, child_code],
    )

    # 存檔至 data/codebook/<專案>/codebook.yaml 並重讀
    cb_path = codebook_file_path(paths, "bourdieu_study")
    save_codebook(cb, cb_path, segments_by_id=segments_by_id)
    assert cb_path == tmp_path / "data" / "codebook" / "bourdieu_study" / "codebook.yaml"

    loaded = load_codebook(cb_path)
    assert loaded.schema_version == CODEBOOK_SCHEMA_VERSION
    assert loaded.project_name == "bourdieu_study"
    assert [c.id for c in loaded.codes] == ["capital", "capital_cultural"]
    assert loaded.codes[1].parent_id == "capital"
    assert len(loaded.codes[1].history) == 2

    # YAML 匯出與再匯入一致
    exported_yaml = export_codebook_yaml(loaded)
    reimported = parse_codebook_yaml(exported_yaml)
    assert reimported.model_dump(mode="json") == loaded.model_dump(mode="json")

    # 評估命中並匯出 Excel 與 Markdown
    ann = set_manual_annotation(
        ManualAnnotationStore(project_name="bourdieu_study"),
        code_id="capital_cultural",
        document_id="doc_interview_a",
        segment_id="doc_interview_a:seg_001",
        label="should_code",
    )
    evaluations = evaluate_codebook_on_documents(loaded, docs, ann)

    xlsx_bytes = export_codebook_excel(loaded, evaluations=evaluations, documents=docs)
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert wb.sheetnames == ["編碼簿", "編碼結果統計"]

    ws_codes = wb["編碼簿"]
    headers = [cell.value for cell in ws_codes[1]]
    assert "定義" in headers
    assert "納入條件" in headers
    assert "排除條件" in headers
    assert "典型例子" in headers
    assert "規則白話說明" in headers
    assert "規則 Regex" in headers
    assert "來源 (origin)" in headers
    assert "階層路徑" in headers

    rows_codes = list(ws_codes.iter_rows(min_row=2, values_only=True))
    assert len(rows_codes) == 2
    child_row = dict(zip(headers, rows_codes[1]))
    assert child_row["代碼 ID"] == "capital_cultural"
    assert child_row["階層路徑"] == "資本 > 文化資本（含學歷證照）"
    assert child_row["來源 (origin)"] == "framework:fw_bourdieu_practice/capital_cultural"
    assert "學歷證照跟人脈都很關鍵" in child_row["典型例子"]
    assert "出現『學歷／證照』，但前後 10 字內沒有『假學歷』" in child_row["規則白話說明"]
    assert "學歷" in child_row["規則 Regex"]

    ws_stats = wb["編碼結果統計"]
    stats_headers = [cell.value for cell in ws_stats[1]]
    stats_rows = [dict(zip(stats_headers, r)) for r in ws_stats.iter_rows(min_row=2, values_only=True)]
    cc_stats = next(r for r in stats_rows if r["代碼 ID"] == "capital_cultural")
    assert cc_stats["規則有效命中數"] == 1
    assert cc_stats["漏抓（人工補標）數"] == 1
    assert cc_stats["最終編碼總數"] == 2
    assert cc_stats["來源：規則 (rule)"] == 1
    assert cc_stats["來源：人工 (manual)"] == 1

    # Markdown 匯出內容驗證
    md = export_codebook_markdown(loaded, evaluations=evaluations)
    assert DEIDENTIFIED_SHARE_REMINDER in md
    assert "質性內容分析（Mayring）" in md
    assert "布迪厄實踐理論（Theory of Practice）" in md
    assert "資本 > 文化資本（含學歷證照）" in md
    assert "doc_interview_b:seg_001" in md
    assert "學歷證照跟人脈都很關鍵" in md
    assert "出現『學歷／證照』，但前後 10 字內沒有『假學歷』" in md


def test_stage3_decision_log_records_all_actions_with_optional_reason(tmp_path: Path) -> None:
    logger = DecisionLogger(tmp_path / "data" / "logs" / "decisions.jsonl")

    c1 = Code(id="c1", name="初始名")
    c2, diffs_rename = update_code_with_history(c1, c1.model_copy(update={"name": "新名稱"}))
    c3, diffs_rules = update_code_with_history(
        c2,
        c2.model_copy(update={"rules": [RuleSpec(id="r1", kind="any_of", terms=["關鍵詞"])]}),
    )

    logger.log_code_created(project_name="p1", code_id="c1", code_name="初始名")  # 理由選填
    logger.log_code_updated(project_name="p1", code_id="c1", code_name="新名稱", diffs=diffs_rename)
    logger.log_code_updated(
        project_name="p1",
        code_id="c1",
        code_name="新名稱",
        diffs=diffs_rules,
        reason="新增關鍵詞規則",
    )
    logger.log_codebook_exported(
        project_name="p1",
        export_format="excel",
        code_count=1,
        document_ids=["doc_1"],
    )
    logger.log_code_deleted(project_name="p1", code_id="c1", code_name="新名稱", reason="合併後移除")

    recs = logger.filter(stage=STAGE_3_CODEBOOK)
    actions = [r.action for r in recs]
    assert actions == [
        "code_created",
        "code_renamed",
        "code_rules_updated",
        "codebook_exported",
        "code_deleted",
    ]
    assert recs[0].reason == ""
    assert recs[2].reason == "新增關鍵詞規則"
    assert recs[3].content["export_format"] == "excel"


def test_legacy_codebook_yaml_with_suggested_keywords_loads_and_exports_cleanly() -> None:
    legacy_yaml = """\
schema_version: '0.3'
project_name: legacy_project
codes:
  - id: habitus
    name: 慣習
    definition: 內化的行動傾向
    inclusion: 理所當然
    exclusion: ''
    origin: framework:fw_bourdieu_practice/habitus
    suggested_keywords:
      - 我們家就是這樣
      - 理所當然
    rules: []
    history: []
"""
    loaded = parse_codebook_yaml(legacy_yaml)
    assert loaded.project_name == "legacy_project"
    assert len(loaded.codes) == 1
    assert loaded.codes[0].id == "habitus"
    assert loaded.codes[0].rules == []

    # 匯出 YAML、Markdown、Excel 皆不得包含「建議關鍵詞」或 suggested_keywords
    exported_yaml = export_codebook_yaml(loaded)
    assert "建議關鍵詞" not in exported_yaml
    assert "suggested_keywords" not in exported_yaml

    exported_md = export_codebook_markdown(loaded)
    assert "建議關鍵詞" not in exported_md
    assert "suggested_keywords" not in exported_md

    xlsx_bytes = export_codebook_excel(loaded)
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        for row in ws.iter_rows(values_only=True):
            for cell_val in row:
                if cell_val is not None:
                    text = str(cell_val)
                    assert "建議關鍵詞" not in text
                    assert "suggested_keywords" not in text
