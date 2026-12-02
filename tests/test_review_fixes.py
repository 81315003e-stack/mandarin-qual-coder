"""程式碼審查修正項目的回歸測試（涵蓋正確性、隱私安全、API 預算邊界、資料一致性與公開版品質）。"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from qualcoder import importers
from qualcoder.analysis import (
    BACKUP_MANIFEST_NAME,
    BackupManifest,
    PinnedQuote,
    PinnedQuotesStore,
    build_audit_trail_report,
    load_pinned_quotes,
    remap_pinned_quotes_for_merge,
    remove_pinned_quotes_for_code,
    restore_project_backup_zip,
    save_pinned_quotes,
)
from qualcoder.codebook import (
    Code,
    Codebook,
    ManualAnnotation,
    ManualAnnotationStore,
    RuleSpec,
    annotations_file_path,
    codebook_file_path,
    merge_codes,
    save_codebook,
    save_manual_annotations,
)
from qualcoder.config import ProjectPaths
from qualcoder.deidentify import CandidateStatus, EntityCategory, RedactionCandidate
from qualcoder.deidentify.storage import save_deidentified_document
from qualcoder.llm import (
    HAIKU,
    SemanticJudgment,
    SemanticRunConfig,
    SemanticRunRecord,
    UntrustedDocumentError,
    compute_semantic_comparison,
    get_current_cycle_bounds,
    save_semantic_run,
    verify_deidentified_document,
)
from qualcoder.models import DataType, Document, Segment, SourceFormat
from qualcoder.project_state import ProjectState, Stage2Selection, save_project_state

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_PATH = str(REPO_ROOT / "app.py")


def _make_doc(
    doc_id: str,
    texts: list[str],
    *,
    speaker: str = "[受訪者1]",
    metadata: dict | None = None,
) -> Document:
    segs: list[Segment] = []
    pos = 0
    for idx, txt in enumerate(texts, start=1):
        segs.append(
            Segment(
                segment_id=f"{doc_id}:seg_{idx:03d}",
                document_id=doc_id,
                index=idx - 1,
                text=txt,
                speaker=speaker,
                source=f"{doc_id}.txt",
                char_start=pos,
                char_end=pos + len(txt),
            )
        )
        pos += len(txt) + 1
    return Document(
        document_id=doc_id,
        title=f"文件 {doc_id}",
        source=f"{doc_id}.txt",
        source_format=SourceFormat.TXT,
        data_type=DataType.INTERVIEW,
        raw_text="\n".join(texts),
        segments=segs,
        metadata=metadata or {},
    )


# ── 1. Stage 1：未偵測不可跳過確認 & DataFrame NaN 處理 ───────────────────────


def test_stage1_sync_edited_candidates_handles_pandas_nan() -> None:
    import sys

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import app as root_app

    cand = RedactionCandidate(
        candidate_id="c1",
        document_id="doc_1",
        segment_id="doc_1:seg_001",
        segment_index=0,
        field="text",
        start=0,
        end=3,
        original_text="陳小華",
        normalized_text="陳小華",
        category=EntityCategory.PERSON,
        source="user_list",
        rule_name="user_persons",
        suggested_replacement="[受訪者1]",
        replacement="[受訪者1]",
        status=CandidateStatus.PENDING,
        context="陳小華說",
    )
    edited_df = pd.DataFrame(
        [
            {
                "候選編號": "c1",
                "處置": "接受",
                "最終替換文字": float("nan"),
                "理由": pd.NA,
            }
        ]
    )
    synced = root_app._sync_edited_candidates([cand], edited_df)
    assert len(synced) == 1
    assert synced[0].status == CandidateStatus.ACCEPTED
    assert synced[0].replacement == "[受訪者1]"
    assert synced[0].reason == ""


def test_stage1_blocks_no_redaction_confirm_until_detection_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    doc = _make_doc("raw_clean", ["這是一段沒有個資的測試文字。"])

    at = AppTest.from_file(APP_PATH, default_timeout=20)
    at.run()
    # 模擬剛上傳文件（尚未按「執行本機偵測」），editor_version 已遞增但 detection_ran 為 False
    at.session_state["current_doc"] = doc
    at.session_state["current_file_sig"] = "clean.txt:abc"
    at.session_state["candidates"] = []
    at.session_state["editor_version"] = 1
    at.session_state["detection_ran"] = False
    at.run()
    assert not at.exception
    assert not any("確認無需替換並輸出" in b.label for b in at.button)

    # 按下「執行本機偵測」後，才允許顯示「確認無需替換並輸出」
    detect_btns = [b for b in at.button if "執行本機偵測" in b.label]
    assert detect_btns
    detect_btns[0].click().run()
    assert not at.exception
    assert at.session_state["detection_ran"] is True
    assert any("確認無需替換並輸出" in b.label for b in at.button)


# ── 2. Zip 還原路徑安全：禁止寫入 data/ 以外與反斜線穿越 ───────────────────────


def test_zip_restore_blocks_non_data_paths_and_backslashes(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()

    manifest = BackupManifest(
        project_name="orig",
        project_slug="orig",
        includes_private_mapping=False,
        files=["data/codebook/orig/codebook.yaml"],
    )
    valid_cb = Codebook(project_name="orig", codes=[Code(id="c1", name="代碼一")])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(BACKUP_MANIFEST_NAME, manifest.model_dump_json())
        zf.writestr(
            "data/codebook/orig/codebook.yaml",
            json.dumps(valid_cb.model_dump(mode="json"), ensure_ascii=False),
        )
        # 各種試圖寫入 data/ 以外或違法路徑的成員
        zf.writestr("src/qualcoder/evil.py", "print('pwned')")
        zf.writestr("app.py", "# overwrite attempt")
        zf.writestr("..\\evil.txt", "backslash traversal")
        zf.writestr("data\\codebook\\orig\\evil.yaml", "backslash inside data")
        zf.writestr("data/../outside.txt", "dotdot traversal")
        zf.writestr("data/codebook/orig/.env", "ANTHROPIC_API_KEY=leak")
        zf.writestr("data/llm_debug/dump.json", "{}")
        zf.writestr("data/unknown_dir/payload.txt", "unknown subdir")

    summary = restore_project_backup_zip(
        buf.getvalue(),
        paths,
        target_project_name="restored_safe",
    )
    assert summary.restored_files == ["data/codebook/restored_safe/codebook.yaml"]
    assert not (tmp_path / "src" / "qualcoder" / "evil.py").exists()
    assert not (tmp_path / "app.py").exists()
    assert not (tmp_path / "outside.txt").exists()
    assert not (tmp_path / "data" / "unknown_dir" / "payload.txt").exists()
    assert not (tmp_path / "data" / "llm_debug" / "dump.json").exists()
    assert not (tmp_path / "data" / "codebook" / "restored_safe" / ".env").exists()


def test_zip_restore_rejects_malicious_manifest_project_slug(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    manifest = BackupManifest(
        project_name="bad",
        project_slug="../escape",
        includes_private_mapping=False,
        files=[],
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(BACKUP_MANIFEST_NAME, manifest.model_dump_json())

    with pytest.raises(ValueError, match="project_slug"):
        restore_project_backup_zip(buf.getvalue(), paths, target_project_name="target_proj")


# ── 3. 預算週期邊界（15 日、31 日、2 月平／閏年、時區轉換） ───────────────────


@pytest.mark.parametrize(
    ("reset_day", "now_dt", "expected_start", "expected_end"),
    [
        # 預設 15 日：重置日前與當日
        (15, datetime(2026, 3, 14, 23, 59, tzinfo=timezone.utc), datetime(2026, 2, 15, tzinfo=timezone.utc), datetime(2026, 3, 15, tzinfo=timezone.utc)),
        (15, datetime(2026, 3, 15, 0, 0, tzinfo=timezone.utc), datetime(2026, 3, 15, tzinfo=timezone.utc), datetime(2026, 4, 15, tzinfo=timezone.utc)),
        # 31 日於平年 2 月：2/27 屬 1/31–2/28，2/28 進入 2/28–3/31，3/30 仍在 2/28–3/31
        (31, datetime(2026, 2, 27, 12, 0, tzinfo=timezone.utc), datetime(2026, 1, 31, tzinfo=timezone.utc), datetime(2026, 2, 28, tzinfo=timezone.utc)),
        (31, datetime(2026, 2, 28, 12, 0, tzinfo=timezone.utc), datetime(2026, 2, 28, tzinfo=timezone.utc), datetime(2026, 3, 31, tzinfo=timezone.utc)),
        (31, datetime(2026, 3, 30, 12, 0, tzinfo=timezone.utc), datetime(2026, 2, 28, tzinfo=timezone.utc), datetime(2026, 3, 31, tzinfo=timezone.utc)),
        # 31 日於閏年 2 月：2/28 屬 1/31–2/29，2/29 進入 2/29–3/31
        (31, datetime(2024, 2, 28, 12, 0, tzinfo=timezone.utc), datetime(2024, 1, 31, tzinfo=timezone.utc), datetime(2024, 2, 29, tzinfo=timezone.utc)),
        (31, datetime(2024, 2, 29, 12, 0, tzinfo=timezone.utc), datetime(2024, 2, 29, tzinfo=timezone.utc), datetime(2024, 3, 31, tzinfo=timezone.utc)),
        # 31 日於 30 天月份（4 月）與跨年（12 月 → 1 月）
        (31, datetime(2026, 4, 30, 8, 0, tzinfo=timezone.utc), datetime(2026, 4, 30, tzinfo=timezone.utc), datetime(2026, 5, 31, tzinfo=timezone.utc)),
        (31, datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 31, tzinfo=timezone.utc), datetime(2027, 1, 31, tzinfo=timezone.utc)),
        # UTC+8（台北時間）2026-03-15 02:00+08:00 == 2026-03-14 18:00 UTC → 仍在 2/15–3/15 週期
        (15, datetime(2026, 3, 15, 2, 0, tzinfo=timezone(timedelta(hours=8))), datetime(2026, 2, 15, tzinfo=timezone.utc), datetime(2026, 3, 15, tzinfo=timezone.utc)),
    ],
)
def test_budget_cycle_bounds_month_end_leap_year_and_timezone(
    reset_day: int,
    now_dt: datetime,
    expected_start: datetime,
    expected_end: datetime,
) -> None:
    start, end = get_current_cycle_bounds(reset_day=reset_day, now=now_dt)
    assert start == expected_start
    assert end == expected_end
    ref_utc = now_dt.astimezone(timezone.utc)
    assert start <= ref_utc < end


# ── 4. 隱私守門：同 document_id 的未去識別化原文不可繞過 verify_deidentified_document ─


def test_verify_deidentified_document_blocks_unredacted_doc_with_same_id(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()

    deid_doc = _make_doc(
        "interview_01",
        ["[受訪者1] 說他在 [機構1] 工作。"],
        speaker="[受訪者1]",
        metadata={"deidentified": True},
    )
    save_deidentified_document(deid_doc, paths)

    # 真正的去識別化文件應通過
    verified_path = verify_deidentified_document(deid_doc, paths.processed_dir)
    assert verified_path.exists()

    # 相同 document_id 但內容仍含原始 PII → 必須拒絕
    raw_doc_same_id = _make_doc(
        "interview_01",
        ["陳小華說他在台灣大學工作。"],
        speaker="陳小華",
    )
    with pytest.raises(UntrustedDocumentError, match="不一致"):
        verify_deidentified_document(raw_doc_same_id, paths.processed_dir)

    # metadata 明確標記 deidentified=False → 必須拒絕
    flagged_doc = deid_doc.model_copy(update={"metadata": {"deidentified": False}})
    with pytest.raises(UntrustedDocumentError, match="未去識別化"):
        verify_deidentified_document(flagged_doc, paths.processed_dir)


# ── 5. 資料一致性：④ 比較報告與 ⑤ 審計報告對非符合改判口徑一致 ───────────────


def test_semantic_comparison_matches_audit_when_non_match_overridden(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    doc = _make_doc("d1", ["第一段理所當然。", "第二段自然而然。", "第三段耳濡目染。", "第四段日常聊天。"])
    save_deidentified_document(doc, paths)

    cb = Codebook(
        project_name="default",
        selected_document_ids=["d1"],
        codes=[Code(id="c1", name="慣習", definition="定義", rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])])],
    )
    ann = ManualAnnotationStore(
        project_name="default",
        annotations=[
            ManualAnnotation(code_id="c1", document_id="d1", segment_id="d1:seg_002", label="should_code", source="llm_accepted"),
            ManualAnnotation(code_id="c1", document_id="d1", segment_id="d1:seg_004", label="should_code", source="llm_accepted"),
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_manual_annotations(ann, annotations_file_path(paths, "default"))

    run = SemanticRunRecord(
        run_id="run_test_consistency",
        project_name="default",
        config=SemanticRunConfig(model=HAIKU, code_ids=["c1"], document_ids=["d1"]),
        judgments=[
            SemanticJudgment(code_id="c1", code_name="慣習", document_id="d1", segment_id="d1:seg_002", match=True, confidence="high", quote="自然而然", quote_verified=True, review_status="accepted"),
            SemanticJudgment(code_id="c1", code_name="慣習", document_id="d1", segment_id="d1:seg_003", match=True, confidence="medium", quote="耳濡目染", quote_verified=True, review_status="rejected"),
            # 非符合抽查手動改判接受
            SemanticJudgment(code_id="c1", code_name="慣習", document_id="d1", segment_id="d1:seg_004", match=False, confidence="low", quote="", quote_verified=False, review_status="accepted"),
        ],
    )
    save_semantic_run(run, paths)

    comparisons, _ = compute_semantic_comparison(
        codebook=cb,
        documents=[doc],
        annotations=ann,
        runs=[run],
    )
    audit = build_audit_trail_report(paths, project_name="default")

    assert len(comparisons) == 1
    cmp = comparisons[0]
    assert cmp.ai_candidate_count == 2
    assert cmp.accepted_count == 1
    assert cmp.rejected_count == 1
    assert cmp.acceptance_rate == 0.5
    assert cmp.researcher_override_count == 1

    # 與 ⑤ 審計報告數字完全一致
    assert audit.ai_disclosure.semantic_candidates_total == cmp.ai_candidate_count
    assert audit.ai_disclosure.semantic_accepted == cmp.accepted_count
    assert audit.ai_disclosure.semantic_rejected == cmp.rejected_count
    assert audit.ai_disclosure.semantic_researcher_overrides == cmp.researcher_override_count
    assert audit.ai_disclosure.semantic_acceptance_rate == cmp.acceptance_rate


# ── 6. 代碼合併重複規則 ID 與釘選引文孤兒清理 ────────────────────────────────


def test_merge_codes_handles_repeated_rule_id_collisions() -> None:
    cb = Codebook(
        project_name="default",
        codes=[
            Code(id="c1", name="代碼1", rules=[RuleSpec(id="r1", kind="any_of", terms=["甲"])]),
            Code(id="c2", name="代碼2", rules=[RuleSpec(id="r1", kind="any_of", terms=["乙"])]),
            Code(id="c3", name="代碼3", rules=[RuleSpec(id="r1", kind="any_of", terms=["丙"])]),
        ],
    )
    ann = ManualAnnotationStore(project_name="default")
    cb, ann = merge_codes(cb, ann, keep_code_id="c1", merge_code_id="c2", reason="第一次合併")
    cb, ann = merge_codes(cb, ann, keep_code_id="c1", merge_code_id="c3", reason="第二次合併")

    rule_ids = [r.id for r in cb.get_code("c1").rules]
    assert len(rule_ids) == 3
    assert len(set(rule_ids)) == 3


def test_pinned_quotes_cleanup_on_delete_and_remap_on_merge(tmp_path: Path) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    store = PinnedQuotesStore(
        project_name="default",
        items=[
            PinnedQuote(code_id="c1", segment_id="d1:seg_001", document_id="d1", quote="引文一"),
            PinnedQuote(code_id="c2", segment_id="d1:seg_001", document_id="d1", quote="重複段落"),
            PinnedQuote(code_id="c2", segment_id="d1:seg_002", document_id="d1", quote="引文二"),
            PinnedQuote(code_id="c3", segment_id="d1:seg_003", document_id="d1", quote="引文三"),
        ],
    )
    save_pinned_quotes(store, paths)

    # 合併 c2 -> c1：seg_001 去重，seg_002 轉移為 c1
    remapped = remap_pinned_quotes_for_merge(paths, "default", keep_code_id="c1", merge_code_id="c2")
    assert {(it.code_id, it.segment_id) for it in remapped.items} == {
        ("c1", "d1:seg_001"),
        ("c1", "d1:seg_002"),
        ("c3", "d1:seg_003"),
    }

    # 刪除 c3：移除 c3 釘選引文
    cleaned = remove_pinned_quotes_for_code(paths, "default", "c3")
    assert {(it.code_id, it.segment_id) for it in cleaned.items} == {
        ("c1", "d1:seg_001"),
        ("c1", "d1:seg_002"),
    }
    assert len(load_pinned_quotes(paths, "default").items) == 2


# ── 7. ③ 偵測磁碟更新（④ 接受後回到 ③ 同步顯示並含三來源拆解） ─────────────────


def test_stage3_reloads_disk_changes_from_stage4_and_shows_three_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    doc = _make_doc("d1", ["理所當然的決定。", "自然而然就去了。"])
    save_deidentified_document(doc, paths)
    cb = Codebook(
        project_name="default",
        selected_document_ids=["d1"],
        codes=[Code(id="c1", name="慣習", definition="定義", rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])])],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_project_state(
        ProjectState(
            stage2_selection=Stage2Selection(
                mode="expert",
                method_card_id="ta_braun_clarke",
                method_card_name="主題分析",
                framework_card_ids=[],
                framework_card_names=[],
                selection_reason="test",
            )
        ),
        paths.project_state_path,
    )
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    src_metrics = [m for m in at.metric if "AI接受" in m.label]
    assert src_metrics and src_metrics[0].value == "1 ／ 0 ／ 0"

    # 模擬 ④ 寫入一筆 llm_accepted 標記至磁碟
    save_manual_annotations(
        ManualAnnotationStore(
            project_name="default",
            annotations=[
                ManualAnnotation(
                    code_id="c1",
                    document_id="d1",
                    segment_id="d1:seg_002",
                    label="should_code",
                    source="llm_accepted",
                )
            ],
        ),
        annotations_file_path(paths, "default"),
    )

    # 切離再切回 ③：應自動重新載入磁碟上的 llm_accepted 標記
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    src_metrics_after = [m for m in at.metric if "AI接受" in m.label]
    assert src_metrics_after and src_metrics_after[0].value == "1 ／ 0 ／ 1"


# ── 8. ④ 與 ⑤ 頂端篩選器與多專案切換不崩潰 ──────────────────────────────────


def test_stage5_only_human_checkbox_updates_sources_and_project_switch_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    doc = _make_doc("d1", ["理所當然的決定。", "自然而然就去了。"])
    save_deidentified_document(doc, paths)

    for proj, cid, cname in (("proj_a", "code_a", "代碼A"), ("proj_b", "code_b", "代碼B")):
        save_codebook(
            Codebook(
                project_name=proj,
                selected_document_ids=["d1"],
                codes=[Code(id=cid, name=cname, definition="定義", rules=[RuleSpec(id="r1", kind="any_of", terms=["理所當然"])])],
            ),
            codebook_file_path(paths, proj),
        )
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-switch-0000")

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("⑤ 分析結果與報告").run()
    assert not at.exception

    # 勾選「只看人工確認過的」→ s5_filter_sources 立即切換為 ["manual", "llm_accepted"]
    at.checkbox(key="s5_only_human_chk").set_value(True).run()
    assert not at.exception
    assert at.session_state["s5_filter_sources"] == ["manual", "llm_accepted"]

    # 取消勾選 → 回復全部三種來源
    at.checkbox(key="s5_only_human_chk").set_value(False).run()
    assert not at.exception
    assert at.session_state["s5_filter_sources"] == ["rule", "manual", "llm_accepted"]

    # ⑤ 切換專案（proj_a -> proj_b）不應發生 StreamlitAPIException
    at.selectbox(key="s5_project_select").set_value("proj_b").run()
    assert not at.exception

    # ④ 切換專案（proj_a -> proj_b）同樣不應發生例外
    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception
    at.selectbox(key="s4_project_select").set_value("proj_b").run()
    assert not at.exception


# ── 9. 社群 CSV 額外欄位不崩潰 & import_pdf 匯出 ─────────────────────────────


def test_import_csv_handles_extra_columns_without_crashing() -> None:
    malformed_csv = (
        "id,author,text\n"
        "p1,小明,正常貼文\n"
        "p2,小華,這行多了一個逗號,額外欄位1,額外欄位2\n"
    )
    doc = importers.import_csv(malformed_csv, source="malformed.csv")
    assert len(doc.segments) == 2
    assert doc.segments[0].text == "正常貼文"
    assert doc.segments[1].text == "這行多了一個逗號"
    assert "import_pdf" in importers.__all__


# ── 10. 啟動腳本 Python 版本檢查與 pyproject.toml 一致 ────────────────────────


def test_corrupted_codebook_shows_error_instead_of_crashing_stage3_and_stage4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    doc = _make_doc("d1", ["測試段落。"])
    save_deidentified_document(doc, paths)

    bad_cb_path = codebook_file_path(paths, "broken_proj")
    bad_cb_path.parent.mkdir(parents=True, exist_ok=True)
    bad_cb_path.write_text("codes: [:::invalid_yaml\n", encoding="utf-8")

    save_project_state(
        ProjectState(
            stage2_selection=Stage2Selection(
                mode="expert",
                method_card_id="ta_braun_clarke",
                method_card_name="主題分析",
                framework_card_ids=[],
                framework_card_names=[],
                selection_reason="test",
            )
        ),
        paths.project_state_path,
    )
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-mock-broken-0000")

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception
    assert any("讀取編碼簿失敗" in e.value for e in at.error)

    at.sidebar.radio[0].set_value("④ 語意擴增").run()
    assert not at.exception
    assert any("讀取編碼簿失敗" in e.value for e in at.error)


def test_stage2_clean_editor_cell_handles_nan_and_none() -> None:
    from qualcoder.ui.stage2 import _clean_editor_cell

    assert _clean_editor_cell(None) == ""
    assert _clean_editor_cell(float("nan")) == ""
    assert _clean_editor_cell(pd.NA) == ""
    assert _clean_editor_cell("  慣習  ") == "慣習"


def test_stage3_guided_split_without_parent_cleans_orphan_annotations_and_pins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qualcoder.codebook import (
        GuidedWorkflowState,
        load_manual_annotations,
        save_guided_state,
    )

    paths = ProjectPaths(base_dir=tmp_path)
    paths.ensure_dirs()
    # 5 段全命中 "學習" → 命中率 100% (>= 40%)，觸發 hit_rate_high 決策點
    doc = _make_doc(
        "d1",
        ["學習方法一。", "學習方法二。", "學習方法三。", "學習方法四。", "學習方法五。"],
    )
    save_deidentified_document(doc, paths)
    cb = Codebook(
        project_name="default",
        selected_document_ids=["d1"],
        codes=[
            Code(
                id="big_code",
                name="過大代碼",
                definition="定義",
                exclusion="排除條件",
                rules=[RuleSpec(id="r1", kind="any_of", terms=["學習"])],
            )
        ],
    )
    save_codebook(cb, codebook_file_path(paths, "default"))
    save_manual_annotations(
        ManualAnnotationStore(
            project_name="default",
            annotations=[
                ManualAnnotation(
                    code_id="big_code",
                    document_id="d1",
                    segment_id="d1:seg_001",
                    label="should_code",
                    source="manual",
                )
            ],
        ),
        annotations_file_path(paths, "default"),
    )
    save_pinned_quotes(
        PinnedQuotesStore(
            project_name="default",
            items=[
                PinnedQuote(
                    code_id="big_code",
                    segment_id="d1:seg_001",
                    document_id="d1",
                    quote="學習方法一",
                )
            ],
        ),
        paths,
    )
    save_guided_state(GuidedWorkflowState(project_name="default", current_step=5), paths)
    save_project_state(
        ProjectState(
            stage2_selection=Stage2Selection(
                mode="guided",
                method_card_id="ta_braun_clarke",
                method_card_name="主題分析",
                framework_card_ids=[],
                framework_card_names=[],
                selection_reason="test",
            )
        ),
        paths.project_state_path,
    )
    monkeypatch.setenv("QUALCODER_BASE_DIR", str(tmp_path))

    at = AppTest.from_file(APP_PATH, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("③ 建立編碼表").run()
    assert not at.exception

    dp_key = "high_hit:big_code"
    at.radio(key=f"s3g_dp_choice_{dp_key}").set_value("拆分").run()
    at.text_input(key=f"s3g_dp_sp1_name_{dp_key}").input("子代碼甲").run()
    at.text_input(key=f"s3g_dp_sp2_name_{dp_key}").input("子代碼乙").run()
    at.checkbox(key=f"s3g_dp_sp_keep_{dp_key}").set_value(False).run()
    at.text_input(key=f"s3g_dp_reason_{dp_key}").input("概念過於寬泛，拆為兩個獨立代碼").run()
    at.button(key=f"s3g_dp_apply_{dp_key}").click().run()
    assert not at.exception

    # 舊代碼 big_code 的孤兒人工標記與釘選引文皆應清除
    ann_after = load_manual_annotations(annotations_file_path(paths, "default"), project_name="default")
    assert all(a.code_id != "big_code" for a in ann_after.annotations)
    pins_after = load_pinned_quotes(paths, "default")
    assert all(it.code_id != "big_code" for it in pins_after.items)


def test_launcher_scripts_require_python_312_matching_pyproject() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.12,<3.13"' in pyproject_text

    mac_script = (REPO_ROOT / "start_mac.command").read_text(encoding="utf-8")
    win_script = (REPO_ROOT / "start_windows.bat").read_text(encoding="utf-8")
    assert "sys.version_info[:2] == (3, 12)" in mac_script
    assert "sys.version_info[:2] == (3, 12)" in win_script
