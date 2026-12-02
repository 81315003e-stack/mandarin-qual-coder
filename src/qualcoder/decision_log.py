"""決策紀錄模組（Decision Log，JSONL 格式）。

對應規格 §1：貫穿全程記錄每次選擇、確認、修改與拒絕的時間、關卡、動作、內容與理由，
供後續匯出作為審計軌跡與論文方法章節素材。
為保護受訪者隱私，去識別化候選確認紀錄只記錄代號、類別、位置與處置狀態，不將原始敏感個資寫入決策紀錄。
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from qualcoder.cards.schemas import CardDiffEntry, QualityCheckResult
    from qualcoder.codebook.models import CodeDiffEntry
    from qualcoder.deidentify.engine import RedactionCandidate


STAGE_1_DEIDENTIFY = "① 匯入與去識別化"
STAGE_2_METHOD_THEORY = "② 選定方法與理論"
STAGE_3_CODEBOOK = "③ 建立編碼表"
STAGE_4_SEMANTIC = "④ 語意擴增"
STAGE_5_ANALYSIS = "⑤ 分析結果與報告"
STAGE_CASES = "👥 案例與屬性"
STAGE_JOURNAL = "📓 研究日誌"
STAGE_AI_SETTINGS = "⚙ AI 設定"


class DecisionRecord(BaseModel):
    """單筆決策紀錄。"""

    decision_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    stage: str
    action: str
    content: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    actor: str = "user"


class DecisionLogger:
    """以 JSONL 格式附加寫入與查詢決策紀錄。"""

    def __init__(self, log_path: Path | str) -> None:
        self.log_path = Path(log_path)

    def _append_records(self, records: list[DecisionRecord]) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            for rec in records:
                fh.write(rec.model_dump_json() + "\n")

    def log(
        self,
        stage: str,
        action: str,
        content: dict[str, Any],
        reason: str = "",
        actor: str = "user",
    ) -> DecisionRecord:
        """寫入單筆決策紀錄至 JSONL。"""
        record = DecisionRecord(
            stage=stage,
            action=action,
            content=content,
            reason=reason,
            actor=actor,
        )
        self._append_records([record])
        return record

    def log_deidentification_confirmation(
        self,
        document_id: str,
        source: str,
        candidates: list[RedactionCandidate],
        overall_reason: str = "",
        output_files: dict[str, str] | None = None,
    ) -> list[DecisionRecord]:
        """記錄去識別化關卡的每一筆候選處置決定與最終關卡確認點。"""
        records: list[DecisionRecord] = []
        counts = {"accepted": 0, "modified": 0, "rejected": 0, "pending": 0}

        for cand in candidates:
            status_val = cand.status.value
            counts[status_val] = counts.get(status_val, 0) + 1
            if status_val == "pending":
                continue

            action_name = f"deidentify_candidate_{status_val}"
            records.append(
                DecisionRecord(
                    stage=STAGE_1_DEIDENTIFY,
                    action=action_name,
                    content={
                        "document_id": document_id,
                        "segment_id": cand.segment_id,
                        "candidate_id": cand.candidate_id,
                        "field": cand.field,
                        "category": cand.category.value,
                        "source": cand.source,
                        "rule_name": cand.rule_name,
                        "suggested_replacement": cand.suggested_replacement,
                        "final_replacement": cand.replacement if status_val != "rejected" else None,
                        "span": [cand.start, cand.end],
                        "original_length": len(cand.original_text),
                        "status": status_val,
                    },
                    reason=cand.reason or overall_reason,
                    actor="user",
                )
            )

        summary_content: dict[str, Any] = {
            "document_id": document_id,
            "source": source,
            "total_candidates": len(candidates),
            "counts": counts,
        }
        if output_files:
            summary_content["output_files"] = output_files

        records.append(
            DecisionRecord(
                stage=STAGE_1_DEIDENTIFY,
                action="deidentify_stage_confirm",
                content=summary_content,
                reason=overall_reason or "確認去識別化結果並輸出本機檔案",
                actor="user",
            )
        )

        self._append_records(records)
        return records

    def log_stage2_selection(
        self,
        *,
        mode: str,
        method_card_id: str,
        method_card_name: str,
        framework_card_ids: list[str],
        framework_card_names: list[str],
        selection_reason: str,
        questionnaire_answers: dict[str, Any] | None = None,
        recommended_method_ids: list[str] | None = None,
        project_state_path: str | None = None,
    ) -> DecisionRecord:
        """記錄 ② 選定方法與理論的關卡確認決定。"""
        content: dict[str, Any] = {
            "mode": mode,
            "method_card_id": method_card_id,
            "method_card_name": method_card_name,
            "framework_card_ids": framework_card_ids,
            "framework_card_names": framework_card_names,
        }
        if questionnaire_answers is not None:
            content["questionnaire_answers"] = questionnaire_answers
        if recommended_method_ids:
            content["recommended_method_ids"] = recommended_method_ids
        if project_state_path:
            content["project_state_path"] = project_state_path

        return self.log(
            stage=STAGE_2_METHOD_THEORY,
            action="stage2_method_theory_confirm",
            content=content,
            reason=selection_reason.strip(),
            actor="user",
        )

    def log_custom_card_created(
        self,
        *,
        card_kind: str,
        card_id: str,
        card_name: str,
        saved_path: str,
        reason: str = "由表單從零建立自訂框架卡",
    ) -> DecisionRecord:
        """記錄入口 B（從零建立自訂卡片）。"""
        return self.log(
            stage=STAGE_2_METHOD_THEORY,
            action="custom_card_created",
            content={
                "entry": "B_from_scratch",
                "card_kind": card_kind,
                "card_id": card_id,
                "card_name": card_name,
                "saved_path": saved_path,
            },
            reason=reason.strip() or "由表單從零建立自訂框架卡",
            actor="user",
        )

    def log_custom_card_cloned(
        self,
        *,
        card_kind: str,
        source_card_id: str,
        new_card_id: str,
        new_card_name: str,
        diffs: list[CardDiffEntry],
        modification_reason: str,
        saved_path: str,
    ) -> DecisionRecord:
        """記錄入口 C（複製現有卡片修改），包含結構化差異清單與修改理由。"""
        return self.log(
            stage=STAGE_2_METHOD_THEORY,
            action="custom_card_cloned",
            content={
                "entry": "C_clone_and_modify",
                "card_kind": card_kind,
                "based_on": source_card_id,
                "card_id": new_card_id,
                "card_name": new_card_name,
                "diff_count": len(diffs),
                "modifications": [d.model_dump(mode="json") for d in diffs],
                "saved_path": saved_path,
            },
            reason=modification_reason.strip(),
            actor="user",
        )

    def log_quality_gate_override(
        self,
        *,
        quality_results: list[QualityCheckResult],
        reason: str = "使用者選擇略過自訂卡片品質門檻檢查",
    ) -> DecisionRecord:
        """記錄使用者略過自訂卡片品質門檻（缺少定義或出處）之決定。"""
        skipped_details = [
            {
                "card_id": qr.card_id,
                "card_name": qr.card_name,
                "issues": [issue.model_dump(mode="json") for issue in qr.blocking_issues],
            }
            for qr in quality_results
            if not qr.passed
        ]
        return self.log(
            stage=STAGE_2_METHOD_THEORY,
            action="custom_card_quality_gate_skipped",
            content={"skipped_cards": skipped_details},
            reason=reason.strip() or "使用者選擇略過自訂卡片品質門檻檢查",
            actor="user",
        )

    def log_code_created(
        self,
        *,
        project_name: str,
        code_id: str,
        code_name: str,
        origin: str = "inductive",
        parent_id: str | None = None,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 新增代碼（專家模式理由選填）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="code_created",
            content={
                "project_name": project_name,
                "code_id": code_id,
                "code_name": code_name,
                "origin": origin,
                "parent_id": parent_id,
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_code_updated(
        self,
        *,
        project_name: str,
        code_id: str,
        code_name: str,
        diffs: list[CodeDiffEntry],
        reason: str = "",
        action: str | None = None,
    ) -> DecisionRecord:
        """記錄 ③ 代碼改名、規則變更或欄位修改（自動依差異分類動作，專家模式理由選填）。"""
        changed_fields = {d.field for d in diffs}
        resolved_action = action
        if resolved_action is None:
            if "name" in changed_fields and len(changed_fields) == 1:
                resolved_action = "code_renamed"
            elif "rules" in changed_fields and len(changed_fields) == 1:
                resolved_action = "code_rules_updated"
            elif "name" in changed_fields:
                resolved_action = "code_renamed"
            elif "rules" in changed_fields:
                resolved_action = "code_rules_updated"
            else:
                resolved_action = "code_updated"

        return self.log(
            stage=STAGE_3_CODEBOOK,
            action=resolved_action,
            content={
                "project_name": project_name,
                "code_id": code_id,
                "code_name": code_name,
                "changed_fields": sorted(changed_fields),
                "changes": [d.model_dump(mode="json") for d in diffs],
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_code_deleted(
        self,
        *,
        project_name: str,
        code_id: str,
        code_name: str,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 刪除代碼（專家模式理由選填）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="code_deleted",
            content={
                "project_name": project_name,
                "code_id": code_id,
                "code_name": code_name,
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_framework_concepts_imported(
        self,
        *,
        project_name: str,
        framework_card_ids: list[str],
        imported_code_ids: list[str],
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 從框架卡帶入初始代碼。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="framework_concepts_imported",
            content={
                "project_name": project_name,
                "framework_card_ids": framework_card_ids,
                "imported_code_ids": imported_code_ids,
                "imported_count": len(imported_code_ids),
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_codebook_exported(
        self,
        *,
        project_name: str,
        export_format: str,
        code_count: int,
        document_ids: list[str] | None = None,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 匯出編碼簿（Excel / YAML / Markdown / REFI-QDA；專家模式理由選填）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="codebook_exported",
            content={
                "project_name": project_name,
                "export_format": export_format,
                "code_count": code_count,
                "document_ids": document_ids or [],
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_ai_privacy_consent(
        self,
        *,
        reason: str = "使用者確認送出資料已去識別化，且受訪者／研究同意書允許傳送至第三方 AI 服務（Anthropic）。",
    ) -> DecisionRecord:
        """記錄使用者首次呼叫外部 AI 前的去識別化與研究倫理同意確認（不含任何金鑰）。"""
        return self.log(
            stage=STAGE_AI_SETTINGS,
            action="ai_privacy_consent_confirmed",
            content={
                "provider": "Anthropic",
                "deidentified_confirmed": True,
                "research_consent_confirmed": True,
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_hint_requested(
        self,
        *,
        project_name: str,
        segment_id: str,
        document_id: str = "",
        method_card_id: str | None = None,
    ) -> DecisionRecord:
        """記錄 ③ 引導模式請求 AI 提示（僅記段落 ID 與元資料，絕不記錄文本或金鑰）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="requested_hint",
            content={
                "project_name": project_name,
                "segment_id": segment_id,
                "document_id": document_id,
                "method_card_id": method_card_id,
            },
            reason="引導模式抽樣試編請求 AI 提問輔助思考",
            actor="user",
        )

    def log_pilot_round_completed(
        self,
        *,
        project_name: str,
        round_number: int,
        seed: int,
        ratio: float,
        sampled_count: int,
        new_codes_count: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 引導模式完成一輪抽樣試編（含隨機種子與本輪新增代碼數）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="pilot_round_completed",
            content={
                "project_name": project_name,
                "round_number": round_number,
                "seed": seed,
                "ratio": ratio,
                "sampled_count": sampled_count,
                "new_codes_count": new_codes_count,
            },
            reason=reason.strip() or f"完成第 {round_number} 輪抽樣試編（新增 {new_codes_count} 個代碼）",
            actor="user",
        )

    def log_rule_suggestion_adopted(
        self,
        *,
        project_name: str,
        code_id: str,
        code_name: str,
        suggestion_type: str,
        term: str,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ③ 採用本機計算的規則修改建議（新增納入詞或排除詞）。"""
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="rule_suggestion_adopted",
            content={
                "project_name": project_name,
                "code_id": code_id,
                "code_name": code_name,
                "suggestion_type": suggestion_type,
                "term": term,
            },
            reason=reason.strip() or f"採用本機規則建議：{suggestion_type}（{term}）",
            actor="user",
        )

    def log_decision_point_resolved(
        self,
        *,
        project_name: str,
        detection_type: str,
        code_ids: list[str],
        choice: str,
        reason: str,
        details: dict[str, Any] | None = None,
    ) -> DecisionRecord:
        """記錄 ③ 步驟 5 決策點處理結果（引導模式理由必填）。"""
        content: dict[str, Any] = {
            "project_name": project_name,
            "detection_type": detection_type,
            "code_ids": list(code_ids),
            "choice": choice,
        }
        if details:
            content["details"] = details
        return self.log(
            stage=STAGE_3_CODEBOOK,
            action="decision_point_resolved",
            content=content,
            reason=reason.strip(),
            actor="user",
        )

    def log_semantic_candidate_decision(
        self,
        *,
        project_name: str,
        run_id: str,
        code_id: str,
        code_name: str,
        segment_id: str,
        document_id: str = "",
        decision: str,
        confidence: str,
        quote_verified: bool,
        override_unverified: bool = False,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ④ 語意擴增候選段落的人工接受或拒絕決定（絕不寫入段落全文或金鑰）。"""
        if decision == "accepted":
            action = "semantic_candidate_accepted"
        elif decision == "rejected":
            action = "semantic_candidate_rejected"
        else:
            raise ValueError(f"不支援的語意候選決策類型：{decision}")

        return self.log(
            stage=STAGE_4_SEMANTIC,
            action=action,
            content={
                "project_name": project_name,
                "run_id": run_id,
                "code_id": code_id,
                "code_name": code_name,
                "segment_id": segment_id,
                "document_id": document_id,
                "confidence": confidence,
                "quote_verified": bool(quote_verified),
                "override_unverified": bool(override_unverified),
            },
            reason=reason.strip(),
            actor="user",
        )

    def log_quote_pinned(
        self,
        *,
        project_name: str,
        code_id: str,
        code_name: str,
        segment_id: str,
        document_id: str = "",
        pinned: bool = True,
        note: str = "",
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 釘選或取消釘選代表性引文（不含段落全文）。"""
        action = "quote_pinned" if pinned else "quote_unpinned"
        default_reason = (
            f"將段落 {segment_id} 釘選為代碼「{code_name}」的代表性引文"
            if pinned
            else f"取消釘選代碼「{code_name}」段落 {segment_id}"
        )
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action=action,
            content={
                "project_name": project_name,
                "code_id": code_id,
                "code_name": code_name,
                "segment_id": segment_id,
                "document_id": document_id,
                "pinned": bool(pinned),
                "has_note": bool(note.strip()),
            },
            reason=reason.strip() or default_reason,
            actor="user",
        )

    def log_memo_created(
        self,
        *,
        project_name: str,
        memo_id: str,
        memo_type: str,
        code_ids: list[str],
        is_ai_assisted: bool,
        model: str | None = None,
        effort: str | None = None,
        prompt_version: str | None = None,
        sent_segment_count: int = 0,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 建立分析備忘錄（AI 草稿或研究者手寫，絕不含全文或金鑰）。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="memo_created",
            content={
                "project_name": project_name,
                "memo_id": memo_id,
                "memo_type": memo_type,
                "code_ids": list(code_ids),
                "is_ai_assisted": bool(is_ai_assisted),
                "model": model,
                "effort": effort,
                "prompt_version": prompt_version,
                "sent_segment_count": int(sent_segment_count),
            },
            reason=reason.strip()
            or ("由 Sonnet 產生分析備忘錄草稿" if is_ai_assisted else "研究者手動建立分析備忘錄"),
            actor="user",
        )

    def log_memo_updated(
        self,
        *,
        project_name: str,
        memo_id: str,
        status: str,
        version_number: int,
        paragraph_count: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 修改分析備忘錄（絕不含全文）。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="memo_updated",
            content={
                "project_name": project_name,
                "memo_id": memo_id,
                "status": status,
                "version_number": int(version_number),
                "paragraph_count": int(paragraph_count),
            },
            reason=reason.strip() or f"研究者修訂分析備忘錄（第 {version_number} 版）",
            actor="user",
        )

    def log_memo_finalized(
        self,
        *,
        project_name: str,
        memo_id: str,
        version_number: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 定稿分析備忘錄（絕不含全文）。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="memo_finalized",
            content={
                "project_name": project_name,
                "memo_id": memo_id,
                "version_number": int(version_number),
            },
            reason=reason.strip() or f"研究者確認定稿分析備忘錄（第 {version_number} 版）",
            actor="user",
        )

    def log_audit_report_exported(
        self,
        *,
        project_name: str,
        export_format: str,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 匯出審計軌跡與 AI 使用揭露報告。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="audit_report_exported",
            content={
                "project_name": project_name,
                "export_format": export_format,
            },
            reason=reason.strip() or f"匯出審計軌跡報告（{export_format}）",
            actor="user",
        )

    def log_project_backup_exported(
        self,
        *,
        project_name: str,
        include_private_mapping: bool,
        file_count: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 匯出專案備份 zip。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="project_backup_exported",
            content={
                "project_name": project_name,
                "include_private_mapping": bool(include_private_mapping),
                "file_count": int(file_count),
            },
            reason=reason.strip() or "匯出專案備份檔 (.zip)",
            actor="user",
        )

    def log_project_backup_restored(
        self,
        *,
        source_project: str,
        target_project: str,
        restored_file_count: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄 ⑤ 從備份 zip 還原至新專案。"""
        return self.log(
            stage=STAGE_5_ANALYSIS,
            action="project_backup_restored",
            content={
                "source_project": source_project,
                "target_project": target_project,
                "restored_file_count": int(restored_file_count),
            },
            reason=reason.strip() or f"從備份還原至新專案「{target_project}」",
            actor="user",
        )

    def log_attribute_definition_changed(
        self,
        *,
        project_name: str,
        change_kind: str,
        attribute_id: str,
        attribute_name: str,
        attr_type: str,
        option_count: int = 0,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄新增／修改／刪除案例屬性定義（絕不記錄任何個案屬性值）。"""
        action_map = {
            "created": "attribute_definition_created",
            "updated": "attribute_definition_updated",
            "deleted": "attribute_definition_deleted",
        }
        action = action_map.get(change_kind, "attribute_definition_updated")
        label_map = {"created": "新增", "updated": "修改", "deleted": "刪除"}
        label = label_map.get(change_kind, "更新")
        return self.log(
            stage=STAGE_CASES,
            action=action,
            content={
                "project_name": project_name,
                "attribute_id": attribute_id,
                "attribute_name": attribute_name,
                "attr_type": attr_type,
                "option_count": int(option_count),
            },
            reason=reason.strip() or f"{label}案例屬性定義「{attribute_name}」（類型：{attr_type}）",
            actor="user",
        )

    def log_case_attributes_imported(
        self,
        *,
        project_name: str,
        source_format: str,
        case_count: int,
        attribute_names: list[str],
        merged_case_count: int = 0,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄匯入或批次更新案例屬性（僅記錄欄位名稱與案例數，絕不記錄任何個案屬性值）。"""
        return self.log(
            stage=STAGE_CASES,
            action="case_attributes_imported",
            content={
                "project_name": project_name,
                "source_format": source_format,
                "case_count": int(case_count),
                "attribute_names": list(attribute_names),
                "attribute_count": len(attribute_names),
                "merged_case_count": int(merged_case_count),
            },
            reason=reason.strip()
            or f"從 {source_format} 匯入／更新 {case_count} 個案例之屬性（欄位：{len(attribute_names)} 項）",
            actor="user",
        )

    def log_case_mapping_updated(
        self,
        *,
        project_name: str,
        case_count: int,
        document_count: int,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄案例與文件對應關係更新（例如將多份文件歸屬同一案例，絕不記錄屬性值）。"""
        return self.log(
            stage=STAGE_CASES,
            action="case_mapping_updated",
            content={
                "project_name": project_name,
                "case_count": int(case_count),
                "document_count": int(document_count),
            },
            reason=reason.strip() or f"更新案例與文件對應（{document_count} 份文件歸屬為 {case_count} 個案例）",
            actor="user",
        )

    def log_journal_entry_created(
        self,
        *,
        project_name: str,
        entry_id: str,
        tags: list[str],
        stage: str = "",
        linked_code_ids: list[str] | None = None,
        linked_decision_id: str | None = None,
        include_in_audit: bool = False,
        reason: str = "",
    ) -> DecisionRecord:
        """記錄新增研究日誌條目（僅記錄元資料與連結關係，絕不寫入日誌全文或私人筆記）。"""
        return self.log(
            stage=stage or STAGE_JOURNAL,
            action="journal_entry_created",
            content={
                "project_name": project_name,
                "entry_id": entry_id,
                "tags": list(tags),
                "linked_code_ids": list(linked_code_ids or []),
                "linked_decision_id": linked_decision_id,
                "include_in_audit": bool(include_in_audit),
            },
            reason=reason.strip() or f"新增研究日誌條目 `{entry_id}`",
            actor="user",
        )

    def read_all(self) -> list[DecisionRecord]:
        """讀取所有決策紀錄。"""
        if not self.log_path.exists():
            return []
        records: list[DecisionRecord] = []
        with self.log_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                records.append(DecisionRecord.model_validate(json.loads(stripped)))
        return records

    def filter(
        self,
        stage: str | None = None,
        action: str | None = None,
    ) -> list[DecisionRecord]:
        """依關卡或動作篩選決策紀錄。"""
        results = self.read_all()
        if stage is not None:
            results = [r for r in results if r.stage == stage]
        if action is not None:
            results = [r for r in results if r.action == action]
        return results

    def export_markdown(self) -> str:
        """將決策紀錄輸出為 Markdown 表格，方便附於論文方法章節或研究備忘錄。"""
        records = self.read_all()
        lines = [
            "# 研究決策紀錄（Decision Log）",
            "",
            "| 時間 (UTC) | 關卡 | 動作 | 理由 | 內容摘要 |",
            "|---|---|---|---|---|",
        ]
        for rec in records:
            ts = rec.timestamp.strftime("%Y-%m-%d %H:%M:%S")
            summary = json.dumps(rec.content, ensure_ascii=False)
            if len(summary) > 120:
                summary = summary[:117] + "..."
            reason = rec.reason.replace("|", "\\|").replace("\n", " ")
            summary = summary.replace("|", "\\|")
            lines.append(f"| {ts} | {rec.stage} | `{rec.action}` | {reason} | `{summary}` |")
        return "\n".join(lines) + "\n"

    def export_excel(self) -> bytes:
        """將決策紀錄匯出為 Excel（.xlsx），方便整理為論文研究方法章節與審計軌跡附錄。"""
        records = self.read_all()
        wb = Workbook()
        ws = wb.active
        ws.title = "研究決策紀錄"

        headers = ["編號", "時間 (UTC)", "關卡", "動作", "操作者", "理由", "內容明細 (JSON)"]
        ws.append(headers)

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
        header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
        ws.freeze_panes = "A2"

        body_align = Alignment(vertical="top", wrap_text=True)
        for rec in records:
            ws.append(
                [
                    rec.decision_id,
                    rec.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    rec.stage,
                    rec.action,
                    rec.actor,
                    rec.reason,
                    json.dumps(rec.content, ensure_ascii=False),
                ]
            )
            row_idx = ws.max_row
            for col_idx in range(1, len(headers) + 1):
                ws.cell(row=row_idx, column=col_idx).alignment = body_align

        max_widths = {1: 16, 2: 22, 3: 22, 4: 28, 5: 12, 6: 46, 7: 60}
        for col_idx in range(1, len(headers) + 1):
            col_letter = get_column_letter(col_idx)
            longest = 10
            for row in ws.iter_rows(min_col=col_idx, max_col=col_idx, values_only=True):
                val = row[0]
                if val is None:
                    continue
                for line in str(val).splitlines():
                    width_est = sum(1.8 if ord(ch) > 127 else 1.0 for ch in line)
                    if width_est > longest:
                        longest = int(width_est)
            ws.column_dimensions[col_letter].width = min(max(longest + 3, 12), max_widths.get(col_idx, 48))

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
