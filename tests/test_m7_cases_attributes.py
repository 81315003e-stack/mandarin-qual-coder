"""M7 案例與屬性（cases + attributes）完整測試（對應 Done Means #1, #2, #3）。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import load_workbook

from qualcoder.analysis import (
    build_audit_trail_report,
    export_audit_report_docx,
    export_audit_report_excel,
    export_audit_report_markdown,
)
from qualcoder.cases import (
    SMALL_N_WARNING_ZH,
    AttributeDefinition,
    CaseAttributesStore,
    CaseRecord,
    assign_documents_to_cases,
    attributes_file_path,
    bin_numeric_values,
    build_attribute_comparison_heatmap,
    build_case_attributes_by_document,
    compute_attribute_comparison,
    export_attribute_comparison_excel,
    export_attribute_template_csv,
    export_attribute_template_excel,
    load_case_attributes,
    save_case_attributes,
    validate_and_import_attributes_file,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    ManualAnnotation,
    ManualAnnotationStore,
    RuleSpec,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import (
    LLMClient,
    build_memo_request_plan,
    generate_ai_memo_draft,
    record_privacy_consent,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _make_doc(doc_id: str, title: str, texts: list[str], speaker: str = "[受訪者]") -> Document:
    segs: list[Segment] = []
    pos = 0
    for idx, t in enumerate(texts):
        segs.append(
            Segment(
                segment_id=f"{doc_id}:seg_{idx + 1:03d}",
                document_id=doc_id,
                index=idx,
                text=t,
                speaker=speaker,
                source=f"{doc_id}.txt",
                char_start=pos,
                char_end=pos + len(t),
            )
        )
        pos += len(t) + 1
    return Document(
        document_id=doc_id,
        title=title,
        source=f"{doc_id}.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="\n".join(texts),
        segments=segs,
        metadata={"deidentified": True},
    )


def _seed_docs(paths: ProjectPaths) -> list[Document]:
    paths.ensure_dirs()
    docs = [
        _make_doc("doc_p1_a", "受訪者1首次", ["我們家從小覺得念大學是理所當然的。"], "[受訪者1]"),
        _make_doc("doc_p1_b", "受訪者1追蹤", ["第二次訪談仍覺得走這條路理所當然。"], "[受訪者1]"),
        _make_doc("doc_p2", "受訪者2", ["剛進公司覺得很格格不入，但靠學長姐幫忙。"], "[受訪者2]"),
        _make_doc("doc_p3", "受訪者3", ["這段理所當然地延續家庭期待。"], "[受訪者3]"),
        _make_doc("doc_p4", "受訪者4", ["這裡沒有命中慣習，但有格格不入的感覺。"], "[受訪者4]"),
        _make_doc("doc_p5", "受訪者5", ["平凡的一天，聊聊日常通勤。"], "[受訪者5]"),
    ]
    for d in docs:
        save_deidentified_document(d, paths)
    return docs


def test_attribute_types_excel_template_roundtrip_and_multi_doc_case(tmp_path: Path) -> None:
    """Done means #1：建立類別／數值／文字屬性、多文件歸併同案例、Excel/CSV 範本匯出→填寫→匯入成功。"""
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _seed_docs(paths)
    logger = DecisionLogger(paths.decision_log_path)

    store = CaseAttributesStore(
        project_name="proj_a",
        attributes=[
            AttributeDefinition(
                id="family_bg",
                name="家庭背景",
                attr_type="categorical",
                options=["勞工家庭", "中產家庭"],
                description="粗分類背景",
            ),
            AttributeDefinition(
                id="seniority",
                name="年資",
                attr_type="numeric",
                description="工作年數",
            ),
            AttributeDefinition(
                id="note",
                name="備註",
                attr_type="text",
                description="不作分組之備註",
            ),
        ],
    )
    save_case_attributes(store, paths)
    assert attributes_file_path(paths, "proj_a").exists()

    # 下載 Excel 範本，填寫並將 doc_p1_a 與 doc_p1_b 歸為同一案例 case_p1
    tpl_bytes = export_attribute_template_excel(store, docs)
    wb = load_workbook(io.BytesIO(tpl_bytes))
    assert "案例屬性表" in wb.sheetnames
    assert "屬性填寫說明" in wb.sheetnames

    ws = wb["案例屬性表"]
    ws.delete_rows(2, ws.max_row)
    ws.append(["case_p1", "受訪者1（兩次訪談）", "doc_p1_a, doc_p1_b", "勞工家庭", 2, "兩次訪談合併"])
    ws.append(["doc_p2", "受訪者2", "doc_p2", "勞工家庭", 4, ""])
    ws.append(["doc_p3", "受訪者3", "doc_p3", "中產家庭", 8, "穩定"])
    ws.append(["doc_p4", "受訪者4", "doc_p4", "中產家庭", 10, ""])
    ws.append(["doc_p5", "受訪者5", "doc_p5", "中產家庭", 12, ""])

    filled_buf = io.BytesIO()
    wb.save(filled_buf)

    res = validate_and_import_attributes_file(
        filled_buf.getvalue(),
        "filled.xlsx",
        store,
        docs,
        paths=paths,
        logger=logger,
        save=True,
    )
    assert res.ok
    assert res.store is not None
    assert res.updated_case_count == 5
    assert res.merged_case_count == 1

    reloaded = load_case_attributes(paths, "proj_a")
    assert len(reloaded.cases) == 5
    p1 = reloaded.get_case("case_p1")
    assert p1.document_ids == ["doc_p1_a", "doc_p1_b"]
    assert p1.attributes["家庭背景"] == "勞工家庭"
    assert p1.attributes["年資"] == 2
    assert p1.attributes["備註"] == "兩次訪談合併"

    # 決策紀錄必須記錄匯入事件，但絕不可含任何個案屬性值
    dec_text = paths.decision_log_path.read_text(encoding="utf-8")
    assert "case_attributes_imported" in dec_text
    assert "勞工家庭" not in dec_text
    assert "兩次訪談合併" not in dec_text

    # CSV 範本也能正常往返匯入
    csv_bytes = export_attribute_template_csv(reloaded, docs)
    csv_res = validate_and_import_attributes_file(csv_bytes, "template.csv", reloaded, docs, save=False)
    assert csv_res.ok


def test_attribute_import_rejects_errors_row_by_row_without_writing(tmp_path: Path) -> None:
    """Done means #1：錯誤列（未知案例、型別錯、類別不在選項、文件重複歸屬）逐列回報且不寫入。"""
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _seed_docs(paths)
    store = CaseAttributesStore(
        project_name="default",
        attributes=[
            AttributeDefinition(id="bg", name="家庭背景", attr_type="categorical", options=["勞工", "中產"]),
            AttributeDefinition(id="years", name="年資", attr_type="numeric"),
        ],
    )
    save_case_attributes(store, paths)
    before_yaml = attributes_file_path(paths, "default").read_text(encoding="utf-8")

    csv_content = (
        "案例 ID,案例名稱,包含文件 ID（多份以逗號分隔）,家庭背景,年資\n"
        "unknown_case_999,不明案例,,勞工,3\n"
        "doc_p2,受訪者2,doc_p2,貴族家庭,3\n"
        "doc_p3,受訪者3,doc_p3,中產,不是數字\n"
        "case_dup,重複文件,doc_p2,勞工,5\n"
    ).encode("utf-8-sig")

    res = validate_and_import_attributes_file(
        csv_content,
        "bad.csv",
        store,
        docs,
        paths=paths,
        save=True,
    )
    assert not res.ok
    assert res.store is None
    assert len(res.errors) >= 4
    joined_msgs = "\n".join(e.message for e in res.errors)
    assert "第 2 列" in joined_msgs and "未知案例" in joined_msgs
    assert "第 3 列" in joined_msgs and "不在允許選項中" in joined_msgs
    assert "第 4 列" in joined_msgs and "應為數值" in joined_msgs
    assert "第 5 列" in joined_msgs and "重複屬於兩個案例" in joined_msgs

    # 磁碟檔案完全未被寫入修改
    after_yaml = attributes_file_path(paths, "default").read_text(encoding="utf-8")
    assert after_yaml == before_yaml


def test_attribute_comparison_exact_math_small_n_and_numeric_binning(tmp_path: Path) -> None:
    """Done means #2：手算比較表數字、多文件同一案例不重複計數、n < 3 警示、數值切區間與 Excel 匯出。"""
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _seed_docs(paths)

    # 5 個案例（6 份文件，doc_p1_a + doc_p1_b 合併為 case_p1）：
    # - 勞工家庭 (n=2 -> <3 警示): case_p1 (2 份文件都含「理所當然」), doc_p2 (含「格格不入」)
    # - 中產家庭 (n=3 -> 無警示): doc_p3 (含「理所當然」), doc_p4 (含「格格不入」), doc_p5 (皆無)
    store = CaseAttributesStore(
        project_name="default",
        attributes=[
            AttributeDefinition(id="bg", name="家庭背景", attr_type="categorical", options=["勞工家庭", "中產家庭"]),
            AttributeDefinition(id="years", name="年資", attr_type="numeric"),
        ],
        cases=[
            CaseRecord(case_id="case_p1", name="受訪者1", document_ids=["doc_p1_a", "doc_p1_b"], attributes={"家庭背景": "勞工家庭", "年資": 2}),
            CaseRecord(case_id="doc_p2", name="受訪者2", document_ids=["doc_p2"], attributes={"家庭背景": "勞工家庭", "年資": 4}),
            CaseRecord(case_id="doc_p3", name="受訪者3", document_ids=["doc_p3"], attributes={"家庭背景": "中產家庭", "年資": 6}),
            CaseRecord(case_id="doc_p4", name="受訪者4", document_ids=["doc_p4"], attributes={"家庭背景": "中產家庭", "年資": 9}),
            CaseRecord(case_id="doc_p5", name="受訪者5", document_ids=["doc_p5"], attributes={"家庭背景": "中產家庭", "年資": 12}),
        ],
    )

    cb = Codebook(
        project_name="default",
        codes=[
            Code(id="habitus", name="慣習", definition="理所當然", rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])]),
            Code(id="gap", name="落差感", definition="格格不入", rules=[RuleSpec(id="r2", kind="any_of", terms=["格格不入"])]),
        ],
    )
    ann = ManualAnnotationStore(project_name="default")

    comp = compute_attribute_comparison(cb, docs, store, "家庭背景", ann)
    assert len(comp.groups) == 2

    g_labor = next(g for g in comp.groups if g.category == "勞工家庭")
    g_mid = next(g for g in comp.groups if g.category == "中產家庭")
    assert g_labor.case_count_n == 2
    assert g_labor.is_small_n is True
    assert SMALL_N_WARNING_ZH in g_labor.warning_text
    assert g_mid.case_count_n == 3
    assert g_mid.is_small_n is False

    # 手算檢查：case_p1 兩份文件都命中 habitus，但只計 1 個案例（2 個段落）！
    c_hab_labor = comp.get_cell("habitus", "勞工家庭")
    assert c_hab_labor is not None
    assert c_hab_labor.case_count == 1
    assert c_hab_labor.group_n == 2
    assert c_hab_labor.proportion == pytest.approx(0.5)
    assert c_hab_labor.segment_count == 2
    assert len(comp.get_segments("habitus", "勞工家庭")) == 2

    c_hab_mid = comp.get_cell("habitus", "中產家庭")
    assert c_hab_mid is not None
    assert c_hab_mid.case_count == 1
    assert c_hab_mid.group_n == 3
    assert c_hab_mid.proportion == pytest.approx(1 / 3, abs=1e-4)

    c_gap_labor = comp.get_cell("gap", "勞工家庭")
    assert c_gap_labor is not None and c_gap_labor.case_count == 1 and c_gap_labor.proportion == pytest.approx(0.5)

    # 熱圖與 Excel 匯出
    chart = build_attribute_comparison_heatmap(comp, metric="proportion")
    chart_dict = chart.to_dict()
    assert chart_dict.get("mark") or "layer" in chart_dict

    xlsx_bytes = export_attribute_comparison_excel(comp)
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert "案例數與比例總表" in wb.sheetnames
    assert "各類別案例數(n)" in wb.sheetnames

    # 數值切區間（自訂切點 [5, 10] -> < 5 (2,4 -> n=2), 5～<10 (6,9 -> n=2), ≥ 10 (12 -> n=1)）
    num_comp = compute_attribute_comparison(cb, docs, store, "年資", ann, cutpoints=[5, 10])
    group_n_map = {g.category: g.case_count_n for g in num_comp.groups}
    assert group_n_map == {"< 5": 2, "5～<10": 2, "≥ 10": 1}
    assert num_comp.get_cell("habitus", "< 5").case_count == 1
    assert num_comp.get_cell("habitus", "5～<10").case_count == 1
    assert num_comp.get_cell("habitus", "≥ 10").case_count == 0

    # 自動等寬切區間
    assigned, labels, _desc = bin_numeric_values({"a": 0, "b": 5, "c": 10, "d": None}, num_bins=2)
    assert assigned["a"] == "0～<5"
    assert assigned["b"] == "5～10"
    assert assigned["c"] == "5～10"
    assert assigned["d"] == "（未填寫）"
    assert labels == ["0～<5", "5～10", "（未填寫）"]


def test_case_attributes_not_sent_to_ai_by_default_and_audit_hides_values(tmp_path: Path) -> None:
    """Done means #3：備忘錄預設不送屬性值；勾選後只含勾選欄位；審計報告只列屬性名與類別數。"""
    paths = ProjectPaths(base_dir=tmp_path)
    docs = _seed_docs(paths)[:2]
    record_privacy_consent(paths.decision_log_path)

    store = CaseAttributesStore(
        project_name="default",
        attributes=[
            AttributeDefinition(id="bg", name="家庭背景", attr_type="categorical", options=["高文化資本", "低文化資本"]),
            AttributeDefinition(id="job", name="職業領域", attr_type="categorical", options=["科技業", "服務業"]),
        ],
        cases=[
            CaseRecord(
                case_id="case_p1",
                name="受訪者1",
                document_ids=["doc_p1_a", "doc_p1_b"],
                attributes={"家庭背景": "高文化資本", "職業領域": "科技業"},
            )
        ],
    )
    save_case_attributes(store, paths)

    cb = Codebook(
        project_name="default",
        codes=[Code(id="habitus", name="慣習", definition="理所當然", rules=[])],
    )
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(code_id="habitus", document_id="doc_p1_a", segment_id="doc_p1_a:seg_001", label="should_code", source="manual"),
        ],
    )
    from qualcoder.codebook import evaluate_codebook_on_documents

    evals = evaluate_codebook_on_documents(cb, docs, ann)

    captured_payloads: list[dict[str, Any]] = []

    class FakeSDK:
        def __init__(self, _key: str) -> None:
            self.messages = self

        def create(self, **kwargs: Any) -> Any:
            captured_payloads.append(kwargs)
            body = {"paragraphs": [{"text": "觀察", "citations": [{"segment_id": "doc_p1_a:seg_001", "quote": "理所當然"}]}], "open_questions": [], "limitations": []}
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=json.dumps(body, ensure_ascii=False))],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=100, output_tokens=50, cache_creation_input_tokens=0, cache_read_input_tokens=0),
            )

    client = LLMClient(api_key="sk-ant-mock-attr-0001", paths=paths, client_factory=FakeSDK)

    # 1) 預設呼叫：不帶入任何屬性
    generate_ai_memo_draft(
        project_name="default",
        memo_type="code_memo",
        codes=cb.codes,
        documents=docs,
        evaluations=evals,
        llm_client=client,
        paths=paths,
    )
    payload_default = json.dumps(captured_payloads[-1], ensure_ascii=False)
    assert "高文化資本" not in payload_default
    assert "科技業" not in payload_default
    assert "案例屬性" not in payload_default

    # 2) 僅勾選「家庭背景」，不勾選「職業領域」
    attrs_by_doc = build_case_attributes_by_document(store, docs, selected_attribute_names=["家庭背景"])
    plan, _ = build_memo_request_plan(
        memo_type="code_memo",
        codes=cb.codes,
        documents=docs,
        evaluations=evals,
        case_attributes_by_doc=attrs_by_doc,
        selected_attribute_names=["家庭背景"],
    )
    assert plan.included_attribute_names == ["家庭背景"]
    assert len(plan.case_attribute_preview) == 1
    assert plan.case_attribute_preview[0]["家庭背景"] == "高文化資本"

    generate_ai_memo_draft(
        project_name="default",
        memo_type="code_memo",
        codes=cb.codes,
        documents=docs,
        evaluations=evals,
        llm_client=client,
        paths=paths,
        case_attributes_by_doc=attrs_by_doc,
        selected_attribute_names=["家庭背景"],
    )
    payload_opted = json.dumps(captured_payloads[-1], ensure_ascii=False)
    assert "高文化資本" in payload_opted
    assert "科技業" not in payload_opted

    # 3) 審計報告只列屬性名稱與類別數，絕不列個案值
    report = build_audit_trail_report(paths, project_name="default", codebook=cb)
    assert len(report.attributes_summary.attributes) == 2
    assert report.attributes_summary.attributes[0].category_count == 2
    audit_md = export_audit_report_markdown(report)
    assert "家庭背景" in audit_md
    assert "職業領域" in audit_md
    assert "高文化資本" not in audit_md
    assert "科技業" not in audit_md

    audit_docx = export_audit_report_docx(report)
    assert len(audit_docx) > 100
    audit_xlsx = export_audit_report_excel(report)
    wb = load_workbook(io.BytesIO(audit_xlsx))
    assert "案例屬性摘要" in wb.sheetnames
    sheet_text = "\n".join(str(v) for row in wb["案例屬性摘要"].iter_rows(values_only=True) for v in row if v is not None)
    assert "家庭背景" in sheet_text
    assert "高文化資本" not in sheet_text
    assert "科技業" not in sheet_text


def test_assign_documents_to_cases_preserves_existing_attributes() -> None:
    store = CaseAttributesStore(
        project_name="default",
        attributes=[AttributeDefinition(id="role", name="角色", attr_type="categorical", options=["學生", "老師"])],
        cases=[
            CaseRecord(case_id="doc_1", name="訪談1", document_ids=["doc_1"], attributes={"角色": "學生"}),
            CaseRecord(case_id="doc_2", name="訪談2", document_ids=["doc_2"], attributes={}),
        ],
    )
    merged = assign_documents_to_cases(
        store,
        [("doc_1", "P01", "受訪者01"), ("doc_2", "P01", "受訪者01")],
    )
    assert len(merged.cases) == 1
    assert merged.cases[0].case_id == "P01"
    assert merged.cases[0].document_ids == ["doc_1", "doc_2"]
    assert merged.cases[0].attributes["角色"] == "學生"
