"""決策紀錄模組（JSONL）測試。"""

from __future__ import annotations

import json
from pathlib import Path

from qualcoder.decision_log import STAGE_1_DEIDENTIFY, DecisionLogger
from qualcoder.deidentify import CandidateStatus, EntityCategory, UserEntityLists, generate_candidates
from qualcoder.importers import import_txt


def test_decision_log_append_read_and_filter(tmp_path: Path) -> None:
    log_path = tmp_path / "data" / "logs" / "decisions.jsonl"
    logger = DecisionLogger(log_path)

    r1 = logger.log(
        stage=STAGE_1_DEIDENTIFY,
        action="import_document",
        content={"document_id": "doc_01", "segment_count": 4},
        reason="匯入測試訪談稿",
    )
    r2 = logger.log(
        stage=STAGE_1_DEIDENTIFY,
        action="deidentify_detect",
        content={"document_id": "doc_01", "candidate_count": 3},
        reason="執行本機規則偵測",
    )

    assert log_path.exists()
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    # 驗證每行皆為合法 JSON 且包含必要欄位
    for raw_line in lines:
        obj = json.loads(raw_line)
        assert {"decision_id", "timestamp", "stage", "action", "content", "reason", "actor"}.issubset(
            obj.keys()
        )

    all_recs = logger.read_all()
    assert [r.decision_id for r in all_recs] == [r1.decision_id, r2.decision_id]

    filtered = logger.filter(stage=STAGE_1_DEIDENTIFY, action="import_document")
    assert len(filtered) == 1
    assert filtered[0].reason == "匯入測試訪談稿"


def test_decision_log_records_every_deidentification_confirmation_without_pii_leak(
    tmp_path: Path,
) -> None:
    doc = import_txt(
        "林小海：我的信箱是 xiaohai.lin@example.test，日期是 2025/03/15。",
        source="privacy_check.txt",
    )
    cands = generate_candidates(
        doc,
        user_lists=UserEntityLists(persons=["林小海"]),
        include_speaker=True,
    )
    assert len(cands) == 3

    reviewed = []
    for c in cands:
        if c.category == EntityCategory.PERSON:
            reviewed.append(c.model_copy(update={"status": CandidateStatus.ACCEPTED, "reason": "人名需隱藏"}))
        elif c.category == EntityCategory.EMAIL:
            reviewed.append(
                c.model_copy(
                    update={
                        "status": CandidateStatus.MODIFIED,
                        "replacement": "[聯絡信箱_A]",
                        "reason": "改用較具語意的標籤",
                    }
                )
            )
        else:
            reviewed.append(c.model_copy(update={"status": CandidateStatus.REJECTED, "reason": "保留日期"}))

    log_path = tmp_path / "decisions.jsonl"
    logger = DecisionLogger(log_path)
    written = logger.log_deidentification_confirmation(
        document_id=doc.document_id,
        source=doc.source,
        candidates=reviewed,
        overall_reason="完成第一份訪談稿去識別化審核",
    )

    # 3 筆候選處置 + 1 筆關卡總確認 = 4 筆
    assert len(written) == 4
    actions = [r.action for r in written]
    assert "deidentify_candidate_accepted" in actions
    assert "deidentify_candidate_modified" in actions
    assert "deidentify_candidate_rejected" in actions
    assert actions[-1] == "deidentify_stage_confirm"

    # 確認 JSONL 檔案本身不外洩受訪者真實姓名與 Email
    raw_log = log_path.read_text(encoding="utf-8")
    assert "林小海" not in raw_log
    assert "xiaohai.lin@example.test" not in raw_log

    # 確認 Markdown 匯出正常
    md = logger.export_markdown()
    assert "# 研究決策紀錄" in md
    assert "deidentify_stage_confirm" in md
