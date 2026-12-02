"""M4 核心邏輯單元測試：分層抽樣、名稱相似、本機規則建議、五種決策點、κ / α 與 REFI-QDA (.qdc)。"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET

import pytest
from openpyxl import load_workbook

from qualcoder.codebook import (
    REFI_QDA_NAMESPACE_URI,
    Code,
    Codebook,
    ManualAnnotationStore,
    PilotRoundRecord,
    RuleSpec,
    apply_rule_suggestion,
    code_guid,
    cohens_kappa,
    compute_inter_coder_agreement,
    compute_intra_coder_agreement,
    create_code_with_history,
    delete_code_from_codebook,
    detect_decision_points,
    evaluate_code_on_documents,
    evaluate_codebook_on_documents,
    export_codebook_qdc,
    export_second_coder_pack_excel,
    find_similar_code_names,
    krippendorffs_alpha_nominal,
    merge_codes,
    parse_second_coder_pack_excel,
    set_code_parent,
    set_manual_annotation,
    split_code,
    stratified_sample_segments,
    suggest_rule_modifications,
)
from qualcoder.decision_log import STAGE_3_CODEBOOK, DecisionLogger
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _build_multi_speaker_docs() -> list[Document]:
    doc1 = Document(
        document_id="doc_a",
        title="訪談甲",
        source="a.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id=f"doc_a:seg_{i:03d}",
                document_id="doc_a",
                index=i,
                text=f"受訪者甲第 {i} 段陳述內容",
                speaker="[受訪者A]" if i < 10 else "[受訪者B]",
                source="a.txt",
                char_start=i * 10,
                char_end=i * 10 + 9,
            )
            for i in range(20)
        ],
    )
    doc2 = Document(
        document_id="doc_b",
        title="訪談乙",
        source="b.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(
                segment_id=f"doc_b:seg_{i:03d}",
                document_id="doc_b",
                index=i,
                text=f"受訪者丙第 {i} 段陳述內容",
                speaker="[受訪者C]",
                source="b.txt",
                char_start=i * 10,
                char_end=i * 10 + 9,
            )
            for i in range(5)
        ],
    )
    return [doc1, doc2]


def test_stratified_sampling_covers_every_speaker_and_is_reproducible() -> None:
    docs = _build_multi_speaker_docs()

    sample_1 = stratified_sample_segments(docs, ratio=0.10, seed=42)
    sample_2 = stratified_sample_segments(docs, ratio=0.10, seed=42)
    assert [s.segment_id for s in sample_1] == [s.segment_id for s in sample_2]

    # 三個受訪者（A:10段, B:10段, C:5段）每人至少 1 段
    speakers = {s.speaker for s in sample_1}
    assert speakers == {"[受訪者A]", "[受訪者B]", "[受訪者C]"}
    assert len(sample_1) == 3

    # 不同 seed 應可產生不同抽樣（提高比例驗證）
    s_seed_1 = stratified_sample_segments(docs, ratio=0.30, seed=1)
    s_seed_2 = stratified_sample_segments(docs, ratio=0.30, seed=99)
    assert [s.segment_id for s in s_seed_1] != [s.segment_id for s in s_seed_2]


def test_find_similar_code_names_detects_edit_distance_and_substring() -> None:
    codes = [
        Code(id="c1", name="文化資本"),
        Code(id="c2", name="文化資本累積"),  # 子字串
        Code(id="c3", name="文學資本"),  # 編輯距離 1
        Code(id="c4", name="社會網絡"),
    ]
    sim = find_similar_code_names(codes[0], codes)
    sim_ids = {c.id for c, _ in sim}
    assert sim_ids == {"c2", "c3"}


def test_local_rule_suggestions_for_false_positives_and_missed() -> None:
    doc = Document(
        document_id="doc_care",
        title="照顧文本",
        source="care.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            # 有效命中
            Segment(segment_id="s1", document_id="doc_care", index=0, text="照顧失智長輩真的需要喘息服務。", source="care.txt", char_start=0, char_end=15),
            Segment(segment_id="s2", document_id="doc_care", index=1, text="長照機構提供的喘息方案幫了大忙。", source="care.txt", char_start=16, char_end=32),
            # 3 段誤抓都含「寶寶」
            Segment(segment_id="s3", document_id="doc_care", index=2, text="帶寶寶托育讓媽媽可以喘息一下。", source="care.txt", char_start=33, char_end=48),
            Segment(segment_id="s4", document_id="doc_care", index=3, text="這家中心專門照顧寶寶，讓新手爸媽喘息。", source="care.txt", char_start=49, char_end=68),
            Segment(segment_id="s5", document_id="doc_care", index=4, text="寶寶睡著後才有一點喘息空間。", source="care.txt", char_start=69, char_end=84),
            # 2 段漏抓都含「放空」
            Segment(segment_id="s6", document_id="doc_care", index=5, text="每天傍晚去公園放空半小時支撐我走下去。", source="care.txt", char_start=85, char_end=104),
            Segment(segment_id="s7", document_id="doc_care", index=6, text="好希望能一個人去喝咖啡放空幾天。", source="care.txt", char_start=105, char_end=121),
        ],
    )
    code = Code(
        id="respite",
        name="長照喘息",
        rules=[RuleSpec(kind="any_of", terms=["喘息"])],
    )
    store = ManualAnnotationStore()
    for fp_sid in ("s3", "s4", "s5"):
        store = set_manual_annotation(store, code_id="respite", document_id="doc_care", segment_id=fp_sid, label="false_positive")
    for miss_sid in ("s6", "s7"):
        store = set_manual_annotation(store, code_id="respite", document_id="doc_care", segment_id=miss_sid, label="should_code")

    ev = evaluate_code_on_documents(code, [doc], store)
    suggestions = suggest_rule_modifications(code, ev)

    excl_sugs = [s for s in suggestions if s.suggestion_type == "add_exclude"]
    incl_sugs = [s for s in suggestions if s.suggestion_type == "add_include"]
    assert any(s.term == "寶寶" for s in excl_sugs)
    assert any(s.term == "放空" for s in incl_sugs)

    # 採用排除詞「寶寶」與納入詞「放空」後，誤抓消失且漏抓被規則抓到
    excl_baby = next(s for s in excl_sugs if s.term == "寶寶")
    incl_blank = next(s for s in incl_sugs if s.term == "放空")
    updated, _ = apply_rule_suggestion(code, excl_baby)
    updated, _ = apply_rule_suggestion(updated, incl_blank)
    ev_after = evaluate_code_on_documents(updated, [doc], store)
    assert len(ev_after.false_positives) == 0
    assert len(ev_after.missed) == 0


def test_detect_all_five_decision_points_and_codebook_mutations() -> None:
    doc = Document(
        document_id="doc_dp",
        title="決策點測試",
        source="dp.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="",
        segments=[
            Segment(segment_id=f"seg_{i}", document_id="doc_dp", index=i, text=f"段落內容 {i}", source="dp.txt", char_start=0, char_end=5)
            for i in range(10)
        ],
    )
    c_a = create_code_with_history(Code(id="code_a", name="代碼甲", definition="定義甲", exclusion="不含乙"))
    c_b = create_code_with_history(Code(id="code_b", name="代碼乙", definition="定義乙", exclusion="不含甲"))
    c_rare = create_code_with_history(Code(id="code_rare", name="罕見代碼", definition="只出現一段", exclusion=""))
    cb = Codebook(project_name="dp_test", codes=[c_a, c_b, c_rare])

    store = ManualAnnotationStore()
    # code_a 標 4 段（40% > 30%）、code_b 與 code_a 重疊 3/3 = 100% > 60%、code_rare 標 1 段（< 2）且無排除條件
    for sid in ("seg_0", "seg_1", "seg_2", "seg_3"):
        store = set_manual_annotation(store, code_id="code_a", document_id="doc_dp", segment_id=sid, label="should_code")
    for sid in ("seg_0", "seg_1", "seg_2"):
        store = set_manual_annotation(store, code_id="code_b", document_id="doc_dp", segment_id=sid, label="should_code")
    store = set_manual_annotation(store, code_id="code_rare", document_id="doc_dp", segment_id="seg_9", label="should_code")

    evals = evaluate_codebook_on_documents(cb, [doc], store)
    rounds = [
        PilotRoundRecord(round_number=1, seed=42, ratio=0.1, new_codes_count=0),
        PilotRoundRecord(round_number=2, seed=43, ratio=0.1, new_codes_count=0),
    ]
    points = detect_decision_points(cb, evals, total_segments=10, pilot_rounds=rounds)
    types = {p.detection_type for p in points}
    assert types == {
        "cooccurrence_high",
        "hit_rate_high",
        "hit_count_low",
        "missing_exclusion",
        "saturation_reached",
    }

    # 測試實質修改編碼簿並保留歷程：合併、改上下層、拆分、刪除
    cb_parent = set_code_parent(cb, child_code_id="code_b", parent_code_id="code_a", reason="乙屬於甲的子概念")
    assert cb_parent.get_code("code_b").parent_id == "code_a"
    assert len(cb_parent.get_code("code_b").history) >= 2

    cb_split = split_code(
        cb,
        source_code_id="code_a",
        new_subcodes=[("code_a1", "甲之一", "子定義1"), ("code_a2", "甲之二", "子定義2")],
        keep_source_as_parent=True,
        reason="甲太大拆為兩個子代碼",
    )
    assert cb_split.get_code("code_a1").parent_id == "code_a"
    assert any(h.action == "split" for h in cb_split.get_code("code_a").history)

    cb_merged, store_merged = merge_codes(
        cb,
        store,
        keep_code_id="code_a",
        merge_code_id="code_b",
        reason="實證高度重疊故合併",
    )
    assert "code_b" not in {c.id for c in cb_merged.codes}
    assert any(h.action == "merged" for h in cb_merged.get_code("code_a").history)
    assert all(a.code_id != "code_b" for a in store_merged.annotations)

    cb_del, store_del = delete_code_from_codebook(cb_merged, store_merged, code_id="code_rare")
    assert "code_rare" not in {c.id for c in cb_del.codes}
    assert all(a.code_id != "code_rare" for a in store_del.annotations)


def test_cohens_kappa_and_krippendorffs_alpha_textbook_examples() -> None:
    # 1. Cohen's κ 教科書 2x2 例子：TP=20, FP=5, FN=10, TN=15 (N=50)
    # p_o = 35/50 = 0.70, p_e = (25/50)*(30/50) + (25/50)*(20/50) = 0.50, κ = 0.40
    r1 = [1] * 20 + [1] * 5 + [0] * 10 + [0] * 15
    r2 = [1] * 20 + [0] * 5 + [1] * 10 + [0] * 15
    pct, kappa = cohens_kappa(r1, r2)
    assert pct == pytest.approx(0.70, abs=1e-6)
    assert kappa == pytest.approx(0.40, abs=1e-6)

    # 完全一致 → κ = 1.0
    assert cohens_kappa([1, 0, 1, 0], [1, 0, 1, 0]) == (1.0, 1.0)

    # 2. Krippendorff's α (nominal) 經典教科書例子（Krippendorff 2011, Computing Krippendorff's Alpha-Reliability）
    # 4 位編碼者、12 個單位（含遺漏值 None，第 6 單位僅 1 人編碼應忽略）
    # 發表參考值：α = 0.743 (精確值 1 - (13/3 / 40) / (1 - (6*5 + 10*9 + 20*19 + 2*1 + 2*1)/(40*39)) = 0.743421...)
    krip_table = [
        [1, 2, 3, 3, 2, 1, 4, 1, 2, None, None, None],
        [1, 2, 3, 3, 2, 2, 4, 1, 2, 5, None, 3],
        [None, 3, 3, 3, 2, 3, 4, 2, 2, 5, 1, None],
        [1, 2, 3, 3, 2, 4, 4, 1, 2, 5, 1, None],
    ]
    alpha = krippendorffs_alpha_nominal(krip_table)
    assert alpha == pytest.approx(0.743421, abs=1e-4)

    # 3. 兩位編碼者二元範例（含匯出與匯入 Excel 段落包）
    cb = Codebook(
        project_name="agr_test",
        codes=[
            Code(id="c1", name="代碼一", definition="定義一"),
            Code(id="c2", name="代碼二", definition="定義二"),
        ],
    )
    segs = [
        Segment(segment_id=f"s{i}", document_id="d1", index=i, text=f"文字{i}", source="d1.txt", char_start=0, char_end=3)
        for i in range(4)
    ]
    pack_bytes = export_second_coder_pack_excel(cb, segs)
    wb = load_workbook(io.BytesIO(pack_bytes))
    ws = wb["待編碼段落"]
    # 模擬第二位編碼者填寫（c1 在第 5 欄，c2 在第 6 欄）
    ws.cell(row=2, column=5, value=1)  # s0: c1
    ws.cell(row=3, column=5, value=1)  # s1: c1
    ws.cell(row=4, column=6, value=1)  # s2: c2
    ws.cell(row=5, column=6, value=0)  # s3: none
    filled_buf = io.BytesIO()
    wb.save(filled_buf)

    parsed_sids, coder2_map = parse_second_coder_pack_excel(filled_buf.getvalue(), known_code_ids=["c1", "c2"])
    assert parsed_sids == ["s0", "s1", "s2", "s3"]
    assert coder2_map == {"s0": {"c1"}, "s1": {"c1"}, "s2": {"c2"}, "s3": set()}

    coder1_map = {"s0": {"c1"}, "s1": {"c1"}, "s2": {"c2"}, "s3": set()}
    inter = compute_inter_coder_agreement(
        code_names={"c1": "代碼一", "c2": "代碼二"},
        segment_ids=parsed_sids,
        coder1_codings=coder1_map,
        coder2_codings=coder2_map,
    )
    assert inter.mean_cohens_kappa == pytest.approx(1.0)
    assert inter.krippendorffs_alpha == pytest.approx(1.0)

    intra = compute_intra_coder_agreement(
        code_names={"c1": "代碼一", "c2": "代碼二"},
        segment_ids=parsed_sids,
        original_codings=coder1_map,
        retest_codings={"s0": {"c1"}, "s1": set(), "s2": {"c2"}, "s3": set()},
    )
    assert intra.segment_count == 4
    assert 0.0 <= intra.mean_percent_agreement <= 1.0


def test_refi_qda_qdc_export_valid_xml_hierarchy_chinese_and_stable_guid(tmp_path) -> None:
    cb = Codebook(
        project_name="qdc_test",
        codes=[
            Code(
                id="capital",
                name="資本",
                definition="行動者在場域中可動員的資源。",
                inclusion="提及金錢、人脈、學歷或名聲。",
                exclusion="單純描述天氣或無關背景。",
                origin="framework:fw_bourdieu_practice/capital",
            ),
            Code(
                id="capital_cultural",
                name="文化資本",
                definition="內化、物化與制度化之文化資源。",
                inclusion="學歷、談吐、藏書。",
                exclusion="單純金錢收入。",
                parent_id="capital",
                origin="framework:fw_bourdieu_practice/capital_cultural",
            ),
            Code(
                id="emergent_hope",
                name="自我期許",
                definition="受訪者對未來的正向期待。",
                origin="inductive",
            ),
        ],
    )

    xml_1 = export_codebook_qdc(cb)
    xml_2 = export_codebook_qdc(cb)
    assert xml_1 == xml_2  # 重複匯出 GUID 與內容完全穩定

    root = ET.fromstring(xml_1)
    ns = {"q": REFI_QDA_NAMESPACE_URI}
    assert root.tag == f"{{{REFI_QDA_NAMESPACE_URI}}}CodeBook"

    codes_el = root.find("q:Codes", ns)
    assert codes_el is not None
    top_codes = codes_el.findall("q:Code", ns)
    assert [el.attrib["name"] for el in top_codes] == ["資本", "自我期許"]

    capital_el = top_codes[0]
    assert capital_el.attrib["guid"] == code_guid("capital")
    assert capital_el.attrib["isCodable"] == "true"

    # Description 應在子 Code 之前且包含定義／納入／排除
    children_tags = [child.tag for child in list(capital_el)]
    assert children_tags[0] == f"{{{REFI_QDA_NAMESPACE_URI}}}Description"
    assert children_tags[1] == f"{{{REFI_QDA_NAMESPACE_URI}}}Code"

    desc_text = capital_el.find("q:Description", ns).text or ""
    assert "定義：行動者在場域中可動員的資源。" in desc_text
    assert "納入條件：提及金錢、人脈、學歷或名聲。" in desc_text
    assert "排除條件：單純描述天氣或無關背景。" in desc_text

    # 階層子代碼正確巢狀且 GUID 穩定
    child_code = capital_el.find("q:Code", ns)
    assert child_code is not None
    assert child_code.attrib["name"] == "文化資本"
    assert child_code.attrib["guid"] == code_guid("capital_cultural")

    # Sets 存在並正確參照 targetGUID
    sets_el = root.find("q:Sets", ns)
    assert sets_el is not None
    all_targets = {m.attrib["targetGUID"] for m in sets_el.findall(".//q:MemberCode", ns)}
    assert all_targets == {
        code_guid("capital"),
        code_guid("capital_cultural"),
        code_guid("emergent_hope"),
    }

    # 測試決策紀錄 Excel 匯出
    logger = DecisionLogger(tmp_path / "decisions.jsonl")
    logger.log_decision_point_resolved(
        project_name="qdc_test",
        detection_type="cooccurrence_high",
        code_ids=["capital", "capital_cultural"],
        choice="改成上下層",
        reason="文化資本為資本的次類目。",
    )
    xlsx_bytes = logger.export_excel()
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    ws = wb["研究決策紀錄"]
    rows = list(ws.iter_rows(values_only=True))
    assert len(rows) == 2
    assert rows[1][2] == STAGE_3_CODEBOOK
    assert rows[1][3] == "decision_point_resolved"
    assert "次類目" in str(rows[1][5])
