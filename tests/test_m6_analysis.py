"""M6 純本機分析測試：頻率（含階層彙總）、案例×代碼矩陣、共現矩陣與 Jaccard、代表性引文釘選、方法論專屬檢視與範本驗證。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from qualcoder.analysis import (
    build_case_code_heatmap,
    build_cooccurrence_heatmap,
    build_frequency_chart,
    build_gt_charmaz_view,
    build_qca_mayring_view,
    build_ta_theme_map,
    build_ta_theme_map_chart,
    collect_representative_quotes,
    compute_case_code_matrix,
    compute_code_frequencies,
    compute_cooccurrence_matrix,
    export_dataframe_csv,
    export_tables_excel,
    frequency_rows_to_dataframe,
    load_pinned_quotes,
    pinned_quotes_file_path,
    resolve_methodology_view_kind,
    toggle_pinned_quote,
)
from qualcoder.cards import (
    evaluate_card_quality,
    load_framework_card_file,
    load_method_card_file,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    CodeDiffEntry,
    CodeExample,
    CodeHistoryEntry,
    ManualAnnotation,
    ManualAnnotationStore,
    RuleSpec,
)
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import STAGE_3_CODEBOOK, STAGE_5_ANALYSIS, DecisionLogger
from qualcoder.deidentify import UserEntityLists, apply_redactions, generate_candidates
from qualcoder.importers import import_file
from qualcoder.models import DataType, Document, Segment, SourceFormat


def _build_hand_calculated_dataset() -> tuple[list[Document], Codebook, ManualAnnotationStore]:
    """建立小資料集供手算精確核對頻率、案例×代碼與共現／Jaccard。

    文件共 2 份、總段落數 = 5 段：
    - doc1 (P01):
      - d1:s1: 含「規則A」→ code_parent (rule)
      - d1:s2: 含「子詞B」→ code_child (rule), 同時 manual 標記 code_other (manual)
      - d1:s3: 無規則命中 → llm_accepted 標記 code_parent (llm_accepted) 與 code_other (llm_accepted)
    - doc2 (P02):
      - d2:s1: 含「子詞B」→ code_child (rule) 與 code_parent (manual 同時命中同一段，測試階層彙總去重!)
      - d2:s2: 純背景段落（無任何編碼）
    """
    doc1 = Document(
        document_id="doc1",
        title="訪談 P01",
        source="p01.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="a\nb\nc",
        segments=[
            Segment(
                segment_id="d1:s1",
                document_id="doc1",
                index=0,
                text="這段提到規則A的現象。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=0,
                char_end=11,
            ),
            Segment(
                segment_id="d1:s2",
                document_id="doc1",
                index=1,
                text="這段包含子詞B，也展現另一面向。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=12,
                char_end=28,
            ),
            Segment(
                segment_id="d1:s3",
                document_id="doc1",
                index=2,
                text="自然而然覺得這是理所當然。",
                speaker="[受訪者1]",
                source="p01.txt",
                char_start=29,
                char_end=42,
            ),
        ],
    )
    doc2 = Document(
        document_id="doc2",
        title="訪談 P02",
        source="p02.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="d\ne",
        segments=[
            Segment(
                segment_id="d2:s1",
                document_id="doc2",
                index=0,
                text="這裡出現子詞B並且跨階層重疊。",
                speaker="[受訪者2]",
                source="p02.txt",
                char_start=0,
                char_end=15,
            ),
            Segment(
                segment_id="d2:s2",
                document_id="doc2",
                index=1,
                text="純粹寒暄與結束訪談。",
                speaker="[受訪者2]",
                source="p02.txt",
                char_start=16,
                char_end=26,
            ),
        ],
    )

    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=2)

    code_parent = Code(
        id="parent_theme",
        name="資本與慣習",
        definition="涵蓋家庭背景內化與資源動員的上層主題。",
        inclusion="提及自然而然或家庭背景資源。",
        exclusion="單純日常寒暄。",
        typical_examples=[
            CodeExample(segment_id="d1:s1", document_id="doc1", quote="規則A的現象", note="錨定例句")
        ],
        rules=[RuleSpec(id="r_p", kind="any_of", terms=["規則A"])],
        history=[
            CodeHistoryEntry(
                timestamp=t0,
                action="created",
                changes=[CodeDiffEntry(field="code", summary="建立上層代碼")],
                reason="初期主題",
            ),
            CodeHistoryEntry(
                timestamp=t1,
                action="merged",
                changes=[CodeDiffEntry(field="merge", summary="合併舊代碼「家庭背景」")],
                reason="高度重疊故合併",
            ),
        ],
    )
    code_child = Code(
        id="child_sub",
        name="資源動員",
        definition="透過人際網絡與既有管道取得協助。",
        inclusion="提及子詞B或人脈協助。",
        exclusion="個人獨立作業。",
        parent_id="parent_theme",
        rules=[RuleSpec(id="r_c", kind="any_of", terms=["子詞B"])],
        history=[
            CodeHistoryEntry(
                timestamp=t1,
                action="updated",
                changes=[CodeDiffEntry(field="parent_id", before=None, after="parent_theme", summary="設定上層代碼")],
                reason="歸入上層範疇",
            )
        ],
    )
    code_other = Code(
        id="other_code",
        name="場域落差",
        definition="進入新場域時產生的不適應與猶豫。",
        inclusion="感到格格不入或另類經驗。",
        exclusion="純粹情緒抱怨。",
        rules=[],
    )

    cb = Codebook(
        project_name="test_proj",
        selected_document_ids=["doc1", "doc2"],
        codes=[code_parent, code_child, code_other],
    )
    ann = ManualAnnotationStore(
        project_name="test_proj",
        annotations=[
            ManualAnnotation(code_id="other_code", document_id="doc1", segment_id="d1:s2", label="should_code", source="manual"),
            ManualAnnotation(code_id="parent_theme", document_id="doc1", segment_id="d1:s3", label="should_code", source="llm_accepted"),
            ManualAnnotation(code_id="other_code", document_id="doc1", segment_id="d1:s3", label="should_code", source="llm_accepted"),
            ManualAnnotation(code_id="parent_theme", document_id="doc2", segment_id="d2:s1", label="should_code", source="manual"),
        ],
    )
    return [doc1, doc2], cb, ann


def test_frequencies_exact_counts_source_filter_and_hierarchy_rollup() -> None:
    docs, cb, ann = _build_hand_calculated_dataset()

    # 無彙總、全部來源：
    # parent_theme: d1:s1(rule), d1:s3(llm_accepted), d2:s1(manual) -> 3 segments, 2 docs, 3/5=0.6
    # child_sub: d1:s2(rule), d2:s1(rule) -> 2 segments, 2 docs, 2/5=0.4
    # other_code: d1:s2(manual), d1:s3(llm_accepted) -> 2 segments, 1 doc, 2/5=0.4
    rows = compute_code_frequencies(cb, docs, ann, rollup_hierarchy=False)
    by_id = {r.code_id: r for r in rows}

    assert by_id["parent_theme"].segment_count == 3
    assert by_id["parent_theme"].document_count == 2
    assert by_id["parent_theme"].proportion == pytest.approx(0.6)
    assert by_id["parent_theme"].rule_count == 1
    assert by_id["parent_theme"].manual_count == 1
    assert by_id["parent_theme"].llm_accepted_count == 1

    assert by_id["child_sub"].segment_count == 2
    assert by_id["child_sub"].document_count == 2
    assert by_id["child_sub"].proportion == pytest.approx(0.4)

    assert by_id["other_code"].segment_count == 2
    assert by_id["other_code"].document_count == 1
    assert by_id["other_code"].proportion == pytest.approx(0.4)

    # 階層彙總（去重！d2:s1 同時有 parent_theme 和 child_sub，只算 1 次）：
    # parent_theme union child_sub = {d1:s1, d1:s2, d1:s3, d2:s1} -> 4 segments, 2 docs, 4/5=0.8
    rolled = compute_code_frequencies(cb, docs, ann, rollup_hierarchy=True)
    rolled_by_id = {r.code_id: r for r in rolled}
    assert rolled_by_id["parent_theme"].segment_count == 4
    assert rolled_by_id["parent_theme"].direct_segment_count == 3
    assert rolled_by_id["parent_theme"].proportion == pytest.approx(0.8)

    # 來源篩選：只看 manual + llm_accepted（不含 rule）
    # parent_theme: d1:s3(llm_accepted), d2:s1(manual) -> 2
    # child_sub: 0（全部皆 rule）
    # other_code: d1:s2(manual), d1:s3(llm_accepted) -> 2
    human_only = compute_code_frequencies(cb, docs, ann, sources=["manual", "llm_accepted"])
    human_by_id = {r.code_id: r for r in human_only}
    assert human_by_id["parent_theme"].segment_count == 2
    assert human_by_id["child_sub"].segment_count == 0
    assert human_by_id["other_code"].segment_count == 2

    # 圖表與匯出建置無例外
    chart = build_frequency_chart(rows)
    assert chart.to_dict()
    df = frequency_rows_to_dataframe(rows)
    assert export_dataframe_csv(df).startswith(b"\xef\xbb\xbf")
    assert len(export_tables_excel([("頻率", df)])) > 500


def test_case_by_code_and_cooccurrence_segment_document_jaccard() -> None:
    docs, cb, ann = _build_hand_calculated_dataset()

    # 案例 × 代碼矩陣手算：
    # doc1: parent_theme=2 (s1,s3), child_sub=1 (s2), other_code=2 (s2,s3)
    # doc2: parent_theme=1 (s1), child_sub=1 (s1), other_code=0
    mat = compute_case_code_matrix(cb, docs, ann)
    assert mat.counts["doc1"] == {"parent_theme": 2, "child_sub": 1, "other_code": 2}
    assert mat.counts["doc2"] == {"parent_theme": 1, "child_sub": 1, "other_code": 0}
    assert mat.binary["doc1"] == {"parent_theme": 1, "child_sub": 1, "other_code": 1}
    assert mat.binary["doc2"] == {"parent_theme": 1, "child_sub": 1, "other_code": 0}
    assert build_case_code_heatmap(mat, binary=False).to_dict()
    assert build_case_code_heatmap(mat, binary=True).to_dict()

    # 段落層級共現手算：
    # parent_theme = {d1:s1, d1:s3, d2:s1} (3)
    # child_sub    = {d1:s2, d2:s1} (2)
    # other_code   = {d1:s2, d1:s3} (2)
    # parent & child = {d2:s1} (1), union = {d1:s1, d1:s2, d1:s3, d2:s1} (4) -> Jaccard = 1/4 = 0.25
    # parent & other = {d1:s3} (1), union = {d1:s1, d1:s2, d1:s3, d2:s1} (4) -> Jaccard = 1/4 = 0.25
    # child  & other = {d1:s2} (1), union = {d1:s2, d1:s3, d2:s1} (3) -> Jaccard = 1/3 ≈ 0.333333
    cooc_seg = compute_cooccurrence_matrix(cb, docs, ann, level="segment")
    assert cooc_seg.counts["parent_theme"]["child_sub"] == 1
    assert cooc_seg.jaccard["parent_theme"]["child_sub"] == pytest.approx(0.25)
    assert cooc_seg.counts["parent_theme"]["other_code"] == 1
    assert cooc_seg.jaccard["parent_theme"]["other_code"] == pytest.approx(0.25)
    assert cooc_seg.counts["child_sub"]["other_code"] == 1
    assert cooc_seg.jaccard["child_sub"]["other_code"] == pytest.approx(1 / 3, abs=1e-5)

    # 點選一格查看共現段落
    segs_pc = cooc_seg.get_segments_for_pair("parent_theme", "child_sub")
    assert [s.segment_id for s in segs_pc] == ["d2:s1"]

    # 文件層級共現手算：
    # parent_theme = {doc1, doc2}
    # child_sub    = {doc1, doc2}
    # other_code   = {doc1}
    # parent & child = 2, Jaccard = 2/2 = 1.0
    # parent & other = 1, Jaccard = 1/2 = 0.5
    cooc_doc = compute_cooccurrence_matrix(cb, docs, ann, level="document")
    assert cooc_doc.counts["parent_theme"]["child_sub"] == 2
    assert cooc_doc.jaccard["parent_theme"]["child_sub"] == pytest.approx(1.0)
    assert cooc_doc.counts["parent_theme"]["other_code"] == 1
    assert cooc_doc.jaccard["parent_theme"]["other_code"] == pytest.approx(0.5)
    assert build_cooccurrence_heatmap(cooc_seg, metric="count").to_dict()
    assert build_cooccurrence_heatmap(cooc_doc, metric="jaccard").to_dict()


def test_representative_quotes_priority_and_pinning_persistence(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    logger = DecisionLogger(paths.decision_log_path)
    docs, cb, ann = _build_hand_calculated_dataset()

    # parent_theme:
    # d1:s1 = typical_example (rank 0)
    # d2:s1 = manual (rank 1)
    # d1:s3 = llm_accepted (rank 2)
    quotes = collect_representative_quotes(cb, docs, ann)
    p_quotes = quotes["parent_theme"]
    assert [q.segment_id for q in p_quotes] == ["d1:s1", "d2:s1", "d1:s3"]
    assert [q.priority_source for q in p_quotes] == ["typical_example", "manual", "llm_accepted"]

    # 釘選 d1:s3 → 存於 data/analysis/<project>/pinned_quotes.json、寫決策紀錄且不含原文
    store = load_pinned_quotes(paths, "test_proj")
    store, pinned = toggle_pinned_quote(
        store,
        code_id="parent_theme",
        code_name="資本與慣習",
        segment_id="d1:s3",
        document_id="doc1",
        quote="自然而然覺得這是理所當然",
        paths=paths,
        logger=logger,
    )
    assert pinned is True
    assert pinned_quotes_file_path(paths, "test_proj").exists()

    reloaded = load_pinned_quotes(paths, "test_proj")
    assert reloaded.is_pinned("parent_theme", "d1:s3")

    # 釘選項目排到最前
    quotes_after = collect_representative_quotes(cb, docs, ann, pinned_store=reloaded)
    assert quotes_after["parent_theme"][0].segment_id == "d1:s3"
    assert quotes_after["parent_theme"][0].is_pinned is True

    pin_logs = logger.filter(stage=STAGE_5_ANALYSIS, action="quote_pinned")
    assert len(pin_logs) == 1
    assert "自然而然覺得這是理所當然" not in paths.decision_log_path.read_text(encoding="utf-8")


def test_methodology_specific_views_and_custom_card_fallback(tmp_path: Path) -> None:
    docs, cb, ann = _build_hand_calculated_dataset()
    paths = ProjectPaths(base_dir=tmp_path)
    logger = DecisionLogger(paths.decision_log_path)
    logger.log_decision_point_resolved(
        project_name="test_proj",
        detection_type="cooccurrence_high",
        code_ids=["parent_theme", "child_sub"],
        choice="改成上下層",
        reason="確認子概念隸屬上層範疇",
    )

    # 1. 主題分析 ta_braun_clarke
    assert resolve_methodology_view_kind("ta_braun_clarke") == "ta_braun_clarke"
    ta = build_ta_theme_map(cb, docs, ann)
    assert len(ta.roots) == 2  # parent_theme, other_code
    parent_node = next(n for n in ta.roots if n.code_id == "parent_theme")
    assert parent_node.respondent_count == 2
    assert len(parent_node.children) == 1
    assert parent_node.children[0].code_id == "child_sub"
    assert "資本與慣習" in ta.tree_text and "資源動員" in ta.tree_text
    assert build_ta_theme_map_chart(ta).to_dict()

    # 2. 質性內容分析 qca_mayring
    assert resolve_methodology_view_kind("qca_mayring") == "qca_mayring"
    qca = build_qca_mayring_view(cb, docs, ann)
    assert qca.case_code_matrix.counts["doc1"]["parent_theme"] == 2
    agenda_df = qca.agenda_dataframe()
    assert "錨定例子（Anchor Examples）" in agenda_df.columns
    parent_row = next(r for r in qca.agenda_rows if r.code_id == "parent_theme")
    assert "規則A的現象" in parent_row.anchor_examples

    # 3. 紮根理論 gt_charmaz
    assert resolve_methodology_view_kind("gt_charmaz") == "gt_charmaz"
    gt = build_gt_charmaz_view(
        cb,
        logger.read_all(),
        memo_summaries=[{"標題": "範疇比較備忘錄", "狀態": "研究者定稿"}],
        project_name="test_proj",
    )
    ev_types = [e.event_type for e in gt.timeline]
    assert "merged" in ev_types
    assert "parent_changed" in ev_types
    assert "decision_point_resolved" in ev_types
    assert len(gt.memo_summaries) == 1

    # 4. 自訂或其他方法論卡 → 只顯示通用檢視
    assert resolve_methodology_view_kind("custom_ipa_v1") == "generic"
    assert resolve_methodology_view_kind(None) == "generic"


def test_card_templates_and_second_synthetic_fixture_validate() -> None:
    repo_root = Path(__file__).resolve().parents[1]

    m_card = load_method_card_file(repo_root / "docs" / "card_template_method.yaml")
    assert evaluate_card_quality(m_card).passed

    f_card = load_framework_card_file(repo_root / "docs" / "card_template_framework.yaml")
    assert evaluate_card_quality(f_card).passed

    # 驗證第二份虛構訪談 fixture 可正常匯入與本機去識別化
    p02_path = repo_root / "tests" / "fixtures" / "sample_interview_p02.txt"
    doc = import_file(p02_path)
    assert doc.data_type == DataType.INTERVIEW
    assert len(doc.segments) >= 8
    cands = generate_candidates(
        doc,
        user_lists=UserEntityLists(persons=["張晴嵐"], organizations=["白沙科技大學"], locations=["山城區"]),
    )
    assert len(cands) >= 5
    accepted = [c.model_copy(update={"status": "accepted"}) for c in cands]
    res = apply_redactions(doc, accepted)
    joined = "\n".join(s.text for s in res.deidentified_document.segments)
    assert "張晴嵐" not in joined
    assert "qinglan.chang@example.test" not in joined
