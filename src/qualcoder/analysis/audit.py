"""⑤ 審計軌跡與 AI 使用揭露報告模組（M6，純本機組裝，不呼叫 AI）。

報告涵蓋：
1. 研究流程時間軸（各關卡確認時間、方法論卡、框架卡與選擇理由）
2. 去識別化摘要（啟用規則、各文件處置筆數；絕不含原文與替換對照表內容）
3. 編碼簿演變（新增、合併、拆分、刪除、改名、規則變更與理由）
4. 決策點與理由、編碼者一致性結果（若有）
5. AI 使用揭露（模型、功能、呼叫次數、tokens、估算費用、AI 候選接受／拒絕率、AI 備忘錄修改比例）
   ＋ 可直接貼進論文方法章節的中文與英文「AI 使用聲明」草稿（固定模板組字，不呼叫 AI）
6. 嚴格安全過濾：所有輸出經過金鑰遮罩清理，絕不讀取 data/private/ 對照表或未去識別化原文。
7. 匯出格式：Markdown (.md)、Word (.docx)、Excel (.xlsx)。
"""

from __future__ import annotations

import io
import os
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Sequence

import pandas as pd
from docx import Document as DocxDocument
from pydantic import BaseModel, Field

from qualcoder.analysis.metrics import export_tables_excel
# 直接從子模組匯入，避免 qualcoder.cases（compare.py 會匯入 analysis）造成循環匯入
from qualcoder.cases.models import ATTRIBUTE_TYPE_LABELS_ZH, CaseAttributesStore
from qualcoder.cases.storage import load_case_attributes
from qualcoder.codebook.models import Codebook
from qualcoder.codebook.storage import codebook_file_path, load_codebook
from qualcoder.config import ProjectPaths
from qualcoder.decision_log import DecisionLogger, DecisionRecord
from qualcoder.journal import JournalEntry, load_journal_entries
from qualcoder.llm.client import read_usage_records
from qualcoder.llm.memo import MemoRecord, list_memos
from qualcoder.llm.semantic import SemanticRunRecord, list_semantic_runs
from qualcoder.llm.settings import get_api_key, sanitize_secret
from qualcoder.privacy import strip_private_section
from qualcoder.project_state import ProjectState, load_project_state

FEATURE_LABELS_ZH: dict[str, str] = {
    "stage3_guided_hint": "③ 引導模式「給我提示」（只提問）",
    "stage4_semantic": "④ 語意擴增（提出候選段落）",
    "stage5_memo": "⑤ 分析備忘錄草稿",
}

FEATURE_LABELS_EN: dict[str, str] = {
    "stage3_guided_hint": "Stage 3 guided coding reflection prompts (questions only)",
    "stage4_semantic": "Stage 4 semantic expansion (candidate segment retrieval)",
    "stage5_memo": "Stage 5 analytical memo drafting",
}

# ── 資料模型 ─────────────────────────────────────────────────────────────────


class TimelineEntry(BaseModel):
    timestamp: datetime
    stage: str
    action: str
    summary: str
    reason: str = ""


class DeidentifySummaryItem(BaseModel):
    timestamp: datetime
    document_id: str
    source: str = ""
    enabled_rules: list[str] = Field(default_factory=list)
    total_candidates: int = 0
    accepted: int = 0
    modified: int = 0
    rejected: int = 0
    reason: str = ""


class CodebookEvolutionItem(BaseModel):
    timestamp: datetime
    action: str
    action_label_zh: str
    code_id: str = ""
    code_name: str = ""
    summary: str
    reason: str = ""


class DecisionPointSummaryItem(BaseModel):
    timestamp: datetime
    detection_type: str
    code_ids: list[str] = Field(default_factory=list)
    choice: str
    reason: str = ""


class AgreementSummaryItem(BaseModel):
    timestamp: datetime | None = None
    mode: str
    segment_count: int = 0
    mean_percent_agreement: float | None = None
    mean_cohens_kappa: float | None = None
    krippendorffs_alpha: float | None = None
    note: str = ""


class AIModelFeatureStats(BaseModel):
    model: str
    feature: str
    feature_label_zh: str
    call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    estimated_cost_usd: float = 0.0


class AIDisclosureSummary(BaseModel):
    total_calls: int = 0
    models_used: list[str] = Field(default_factory=list)
    features_used: list[str] = Field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_creation_input_tokens: int = 0
    total_cache_read_input_tokens: int = 0
    total_estimated_cost_usd: float = 0.0
    breakdown: list[AIModelFeatureStats] = Field(default_factory=list)

    semantic_candidates_total: int = 0
    semantic_accepted: int = 0
    semantic_rejected: int = 0
    # 研究者在「AI 判為不符合」抽查清單中自行改判為符合的段落數（不算 AI 候選）
    semantic_researcher_overrides: int = 0
    semantic_acceptance_rate: float | None = None

    ai_memos_total: int = 0
    ai_memos_modified_or_finalized: int = 0
    ai_memos_finalized: int = 0
    ai_memo_modification_rate: float | None = None
    manual_memos_total: int = 0

    disclosure_statement_zh: str = ""
    disclosure_statement_en: str = ""


class AttributeAuditItem(BaseModel):
    """審計報告用屬性摘要（只列屬性名稱、類型與類別數，絕不列個案屬性值）。"""

    name: str
    attr_type: str
    attr_type_label_zh: str
    category_count: int | None = None


class AttributesAuditSummary(BaseModel):
    """審計報告用案例屬性總覽（絕不含任何個案值）。"""

    total_cases: int = 0
    total_documents_mapped: int = 0
    attributes: list[AttributeAuditItem] = Field(default_factory=list)


class JournalAuditEntryItem(BaseModel):
    """研究者主動勾選納入審計報告之日誌條目（永遠已排除 ##### 私人筆記）。"""

    entry_id: str
    timestamp: datetime
    stage: str = ""
    tags: list[str] = Field(default_factory=list)
    title: str
    content_public: str


class JournalAuditSummary(BaseModel):
    """審計報告用研究日誌摘要（條目數、標籤統計、時間分布與勾選納入之公開內容）。"""

    total_entries: int = 0
    tag_counts: dict[str, int] = Field(default_factory=dict)
    date_distribution: dict[str, int] = Field(default_factory=dict)
    included_entries: list[JournalAuditEntryItem] = Field(default_factory=list)


class AuditTrailReport(BaseModel):
    """完整審計軌跡與 AI 使用揭露報告（絕不含金鑰、對照表、未去識別化原文、個案屬性值或私人筆記）。"""

    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    project_name: str = "default"
    method_card_id: str | None = None
    method_card_name: str | None = None
    framework_card_names: list[str] = Field(default_factory=list)
    stage2_reason: str = ""
    timeline: list[TimelineEntry] = Field(default_factory=list)
    deidentification_summary: list[DeidentifySummaryItem] = Field(default_factory=list)
    codebook_evolution: list[CodebookEvolutionItem] = Field(default_factory=list)
    decision_points: list[DecisionPointSummaryItem] = Field(default_factory=list)
    agreement_results: list[AgreementSummaryItem] = Field(default_factory=list)
    ai_disclosure: AIDisclosureSummary = Field(default_factory=AIDisclosureSummary)
    attributes_summary: AttributesAuditSummary = Field(default_factory=AttributesAuditSummary)
    journal_summary: JournalAuditSummary = Field(default_factory=JournalAuditSummary)


# ── 安全清理（金鑰絕不出現在審計報告）────────────────────────────────────────


def _collect_active_secrets(paths: ProjectPaths, extra_secrets: Sequence[str] | None = None) -> list[str]:
    secrets: list[str] = []
    for candidate in (
        os.environ.get("ANTHROPIC_API_KEY"),
        get_api_key(base_dir=paths.base_dir),
        *(extra_secrets or ()),
    ):
        if isinstance(candidate, str) and candidate.strip():
            secrets.append(candidate.strip())
    return list(dict.fromkeys(secrets))


def _scrub(text: str, secrets: Sequence[str]) -> str:
    cleaned = sanitize_secret(strip_private_section(text))
    for sec in secrets:
        cleaned = sanitize_secret(cleaned, secret=sec)
    return cleaned


# ── 固定模板組裝中英文 AI 使用聲明（絕不呼叫 AI）───────────────────────────────


def build_ai_disclosure_statements(
    *,
    method_card_name: str | None,
    ai: AIDisclosureSummary,
) -> tuple[str, str]:
    """以固定模板產生可貼進論文方法章節的繁體中文與英文「AI 使用聲明」草稿（不呼叫 AI）。"""
    method_zh = method_card_name or "質性文本分析"
    method_en = method_card_name or "qualitative text analysis"

    if ai.total_calls == 0 and ai.semantic_candidates_total == 0 and ai.ai_memos_total == 0:
        zh = (
            f"本研究採用 qual-coder 工具輔助進行{method_zh}之資料整理、去識別化、規則編碼與審計軌跡記錄。"
            "全程於本機離線環境完成，未使用任何大型語言模型或外部生成式人工智慧服務進行文本分析、編碼或備忘錄撰寫；"
            "所有編碼表建構、段落判讀與分析詮釋皆由研究者獨立完成並留有完整決策紀錄。"
        )
        en = (
            f"This study used the qual-coder software locally to support {method_en} workflows, "
            "including de-identification, rule-based coding, and audit-trail logging. "
            "All analyses were conducted offline without invoking any external large language models or generative AI services; "
            "all codebook construction, coding decisions, and qualitative interpretations were performed solely by the researcher "
            "with a full decision log."
        )
        return zh, en

    models_zh = "、".join(ai.models_used) if ai.models_used else "Anthropic Claude"
    models_en = ", ".join(ai.models_used) if ai.models_used else "Anthropic Claude"
    features_zh = (
        "、".join(FEATURE_LABELS_ZH.get(f, f) for f in ai.features_used)
        if ai.features_used
        else "研究輔助功能"
    )
    features_en = (
        ", ".join(FEATURE_LABELS_EN.get(f, f) for f in ai.features_used)
        if ai.features_used
        else "analytical assistance features"
    )

    sem_part_zh = ""
    sem_part_en = ""
    if ai.semantic_candidates_total > 0 or (ai.semantic_accepted + ai.semantic_rejected) > 0:
        reviewed = ai.semantic_accepted + ai.semantic_rejected
        rate_zh = (
            f"{ai.semantic_acceptance_rate * 100:.1f}%"
            if ai.semantic_acceptance_rate is not None
            else "尚無已審閱項目"
        )
        sem_part_zh = (
            f"在語意擴增階段，AI 共提出 {ai.semantic_candidates_total} 筆候選段落，"
            f"經研究者逐筆核對原文引句後，接受 {ai.semantic_accepted} 筆、拒絕 {ai.semantic_rejected} 筆"
            f"（於 {reviewed} 筆已審閱候選中，接受率為 {rate_zh}）；所有接受之項目皆標記來源以利追溯。"
        )
        if ai.semantic_researcher_overrides:
            sem_part_zh += (
                f"另有 {ai.semantic_researcher_overrides} 筆段落 AI 判斷為不符合，"
                "經研究者抽查後自行判定納入編碼。"
            )
        rate_en = (
            f"{ai.semantic_acceptance_rate * 100:.1f}%"
            if ai.semantic_acceptance_rate is not None
            else "N/A"
        )
        sem_part_en = (
            f" During semantic expansion, the AI proposed {ai.semantic_candidates_total} candidate segments; "
            f"following paragraph-by-paragraph human verification against verbatim source quotes, "
            f"{ai.semantic_accepted} were accepted and {ai.semantic_rejected} were rejected "
            f"(acceptance rate: {rate_en} across {reviewed} reviewed candidates), with coding provenance retained."
        )
        if ai.semantic_researcher_overrides:
            sem_part_en += (
                f" In addition, {ai.semantic_researcher_overrides} segments judged non-matching by the AI "
                "were coded by the researcher after manual review."
            )

    memo_part_zh = ""
    memo_part_en = ""
    if ai.ai_memos_total > 0:
        mod_rate_zh = (
            f"{ai.ai_memo_modification_rate * 100:.1f}%"
            if ai.ai_memo_modification_rate is not None
            else "0.0%"
        )
        memo_part_zh = (
            f"在分析備忘錄階段，AI 協助起草 {ai.ai_memos_total} 份初稿（每項論點皆經程式驗證對應之去識別化段落與逐字引文），"
            f"其中 {ai.ai_memos_modified_or_finalized} 份（{mod_rate_zh}）經研究者修訂或審定定稿"
            f"（另有 {ai.manual_memos_total} 份由研究者完全手寫）。"
        )
        memo_part_en = (
            f" For analytical memos, the AI drafted {ai.ai_memos_total} initial drafts "
            f"(with programmatic citation verification against de-identified source segments), "
            f"of which {ai.ai_memos_modified_or_finalized} ({mod_rate_zh}) were revised or finalized by the researcher "
            f"(in addition to {ai.manual_memos_total} fully researcher-written memos)."
        )

    zh = (
        f"本研究採用人主導、理論中立之 qual-coder 工具輔助進行{method_zh}。"
        f"在送出任何文本至外部 AI 服務前，所有資料皆已於本機完成規則與人工逐筆確認之去識別化處理（替換對照表僅保留於本機，未曾傳輸）。"
        f"本研究使用 Anthropic API（模型：{models_zh}），僅應用於以下受限之輔助功能：{features_zh}，"
        f"共計呼叫 {ai.total_calls} 次（累計輸入 {ai.total_input_tokens:,} tokens、輸出 {ai.total_output_tokens:,} tokens，"
        f"估算 API 費用約 ${ai.total_estimated_cost_usd:.4f} 美元）。"
        f"{sem_part_zh}{memo_part_zh}"
        "AI 未被用於自動建立代碼名稱、自動修改編碼規則或取代研究者進行最終詮釋；"
        "所有關鍵編碼決定、規則修訂與分析詮釋皆由研究者主導確認，並完整保存於審計軌跡與決策紀錄中。"
    )

    en = (
        f"This study employed the human-led, theory-neutral qual-coder workflow to assist {method_en}. "
        "Prior to any external API transmission, all transcripts/texts underwent local rule-based and human-verified "
        "de-identification (with re-identification mapping tables stored strictly offline and never transmitted). "
        f"We used the Anthropic API (model(s): {models_en}) strictly for bounded assistive tasks ({features_en}), "
        f"totaling {ai.total_calls} API calls ({ai.total_input_tokens:,} input tokens, {ai.total_output_tokens:,} output tokens; "
        f"estimated cost: USD ${ai.total_estimated_cost_usd:.4f})."
        f"{sem_part_en}{memo_part_en} "
        "The AI was not permitted to invent code names, modify coding rules autonomously, or generate final theoretical conclusions; "
        "all coding decisions, revisions, and qualitative interpretations remained under full researcher control and were logged in an auditable decision trail."
    )
    return zh, en


# ── 核心建構函式 ─────────────────────────────────────────────────────────────

_CODEBOOK_EVOLUTION_ACTIONS: dict[str, str] = {
    "framework_concepts_imported": "從框架卡帶入初始代碼",
    "code_created": "新增代碼",
    "code_renamed": "代碼改名",
    "code_rules_updated": "更新規則積木",
    "code_updated": "修改代碼卡欄位",
    "code_deleted": "刪除代碼",
    "rule_suggestion_adopted": "採用本機規則建議",
    "decision_point_resolved": "決策點處理（合併／拆分／上下層等）",
}


def build_audit_trail_report(
    paths: ProjectPaths,
    project_name: str = "default",
    *,
    codebook: Codebook | None = None,
    project_state: ProjectState | None = None,
    decision_records: Sequence[DecisionRecord] | None = None,
    semantic_runs: Sequence[SemanticRunRecord] | None = None,
    memos: Sequence[MemoRecord] | None = None,
    case_store: CaseAttributesStore | None = None,
    journal_entries: Sequence[JournalEntry] | None = None,
    extra_secrets: Sequence[str] | None = None,
) -> AuditTrailReport:
    """從本機紀錄彙整完整審計軌跡與 AI 使用揭露報告（絕不讀取 data/private/、不含個案屬性值與私人筆記）。"""
    secrets = _collect_active_secrets(paths, extra_secrets=extra_secrets)

    state = project_state if project_state is not None else load_project_state(paths.project_state_path)
    if codebook is None:
        cb_path = codebook_file_path(paths, project_name)
        if cb_path.exists():
            try:
                codebook = load_codebook(cb_path)
            except Exception:
                codebook = None

    records = (
        list(decision_records)
        if decision_records is not None
        else DecisionLogger(paths.decision_log_path).read_all()
    )
    runs = list(semantic_runs) if semantic_runs is not None else list_semantic_runs(paths, project_name)
    memo_list = list(memos) if memos is not None else list_memos(paths, project_name)
    usage_records = read_usage_records(paths.llm_usage_log_path)

    if case_store is None:
        try:
            case_store = load_case_attributes(paths, project_name)
        except Exception:
            case_store = CaseAttributesStore(project_name=project_name)

    if journal_entries is None:
        try:
            journal_list = load_journal_entries(paths, project_name, newest_first=False)
        except Exception:
            journal_list = []
    else:
        journal_list = sorted(journal_entries, key=lambda e: e.created_at)

    method_id = state.stage2_selection.method_card_id if state.stage2_selection else (codebook.method_card_id if codebook else None)
    method_name = state.stage2_selection.method_card_name if state.stage2_selection else (codebook.method_card_name if codebook else None)
    fw_names = (
        list(state.stage2_selection.framework_card_names)
        if state.stage2_selection
        else (list(codebook.framework_card_names) if codebook else [])
    )
    stage2_reason = _scrub(state.stage2_selection.selection_reason, secrets) if state.stage2_selection else ""

    # 1. 研究流程時間軸（各關卡重要確認點）
    timeline: list[TimelineEntry] = []
    timeline_actions = {
        "import_document",
        "deidentify_stage_confirm",
        "stage2_method_theory_confirm",
        "custom_card_created",
        "custom_card_cloned",
        "custom_card_quality_gate_skipped",
        "framework_concepts_imported",
        "pilot_round_completed",
        "decision_point_resolved",
        "codebook_exported",
        "ai_privacy_consent_confirmed",
        "memo_created",
        "memo_finalized",
        "audit_report_exported",
        "attribute_definition_created",
        "attribute_definition_updated",
        "attribute_definition_deleted",
        "case_attributes_imported",
        "case_mapping_updated",
    }

    # 預先彙整每個 document_id 最近一次偵測啟用的規則
    enabled_rules_by_doc: dict[str, list[str]] = {}
    for rec in records:
        if rec.action == "deidentify_detect":
            did = str(rec.content.get("document_id", ""))
            rules = [str(r) for r in rec.content.get("enabled_rules", [])]
            if did:
                enabled_rules_by_doc[did] = rules

    deid_items: list[DeidentifySummaryItem] = []
    evolution_items: list[CodebookEvolutionItem] = []
    dp_items: list[DecisionPointSummaryItem] = []
    agreement_items: list[AgreementSummaryItem] = []

    for rec in records:
        rec_proj = rec.content.get("project_name")
        if rec_proj and rec_proj != project_name:
            continue

        clean_reason = _scrub(rec.reason, secrets)

        # 時間軸
        if rec.action in timeline_actions:
            summary = _summarize_timeline_record(rec, secrets)
            timeline.append(
                TimelineEntry(
                    timestamp=rec.timestamp,
                    stage=rec.stage,
                    action=rec.action,
                    summary=summary,
                    reason=clean_reason,
                )
            )

        # 去識別化摘要（只取規則與計數，絕不含原文或對照表）
        if rec.action == "deidentify_stage_confirm":
            did = str(rec.content.get("document_id", ""))
            counts = rec.content.get("counts") if isinstance(rec.content.get("counts"), dict) else {}
            deid_items.append(
                DeidentifySummaryItem(
                    timestamp=rec.timestamp,
                    document_id=_scrub(did, secrets),
                    source=_scrub(str(rec.content.get("source", "")), secrets),
                    enabled_rules=enabled_rules_by_doc.get(did, []),
                    total_candidates=int(rec.content.get("total_candidates", 0) or 0),
                    accepted=int(counts.get("accepted", 0) or 0),
                    modified=int(counts.get("modified", 0) or 0),
                    rejected=int(counts.get("rejected", 0) or 0),
                    reason=clean_reason,
                )
            )

        # 編碼簿演變
        if rec.action in _CODEBOOK_EVOLUTION_ACTIONS:
            cid = str(rec.content.get("code_id", ""))
            cname = str(rec.content.get("code_name", ""))
            if rec.action == "decision_point_resolved":
                cids = [str(x) for x in rec.content.get("code_ids", [])]
                choice = str(rec.content.get("choice", ""))
                det = str(rec.content.get("detection_type", ""))
                cid = ", ".join(cids)
                summary = f"決策點（{det}）→ 選擇：{choice}"
                dp_items.append(
                    DecisionPointSummaryItem(
                        timestamp=rec.timestamp,
                        detection_type=det,
                        code_ids=cids,
                        choice=choice,
                        reason=clean_reason,
                    )
                )
            elif rec.action == "framework_concepts_imported":
                cnt = int(rec.content.get("imported_count", 0) or 0)
                fws = ", ".join(str(x) for x in rec.content.get("framework_card_ids", []))
                summary = f"從框架卡（{fws}）帶入 {cnt} 個初始代碼（僅概念名稱與定義）"
            else:
                changes = rec.content.get("changes", [])
                ch_summary = "；".join(
                    str(c.get("summary", "")) for c in changes if isinstance(c, dict) and c.get("summary")
                )
                summary = ch_summary or f"{_CODEBOOK_EVOLUTION_ACTIONS[rec.action]}：{cname or cid}"
            evolution_items.append(
                CodebookEvolutionItem(
                    timestamp=rec.timestamp,
                    action=rec.action,
                    action_label_zh=_CODEBOOK_EVOLUTION_ACTIONS[rec.action],
                    code_id=_scrub(cid, secrets),
                    code_name=_scrub(cname, secrets),
                    summary=_scrub(summary, secrets),
                    reason=clean_reason,
                )
            )

        # 一致性紀錄（若未來或手動記錄於 decisions.jsonl）
        if "agreement" in rec.action or "coder" in rec.action:
            agreement_items.append(
                AgreementSummaryItem(
                    timestamp=rec.timestamp,
                    mode=str(rec.content.get("mode", rec.action)),
                    segment_count=int(rec.content.get("segment_count", 0) or 0),
                    mean_percent_agreement=rec.content.get("mean_percent_agreement"),
                    mean_cohens_kappa=rec.content.get("mean_cohens_kappa"),
                    krippendorffs_alpha=rec.content.get("krippendorffs_alpha"),
                    note=clean_reason,
                )
            )

    # 補充從 codebook.codes[*].history 中記錄的合併／拆分等（避免早期紀錄遺漏）
    if codebook is not None:
        logged_keys = {(e.timestamp.strftime("%Y-%m-%dT%H:%M"), e.code_id, e.action) for e in evolution_items}
        for code in codebook.codes:
            for h in code.history:
                if h.action == "merged":
                    k = (h.timestamp.strftime("%Y-%m-%dT%H:%M"), code.id, "code_merged")
                    if k not in logged_keys:
                        logged_keys.add(k)
                        ch_summary = "；".join(c.summary for c in h.changes if c.summary) or f"合併進「{code.name}」"
                        evolution_items.append(
                            CodebookEvolutionItem(
                                timestamp=h.timestamp,
                                action="code_merged",
                                action_label_zh="代碼合併",
                                code_id=code.id,
                                code_name=code.name,
                                summary=_scrub(ch_summary, secrets),
                                reason=_scrub(h.reason, secrets),
                            )
                        )
    evolution_items.sort(key=lambda x: x.timestamp)
    timeline.sort(key=lambda x: x.timestamp)

    # 5. AI 使用揭露
    grouped: dict[tuple[str, str], AIModelFeatureStats] = {}
    total_in = total_out = total_cw = total_cr = 0
    total_cost = 0.0
    for u in usage_records:
        key = (u.model, u.feature)
        if key not in grouped:
            grouped[key] = AIModelFeatureStats(
                model=u.model,
                feature=u.feature,
                feature_label_zh=FEATURE_LABELS_ZH.get(u.feature, u.feature),
            )
        st_obj = grouped[key]
        st_obj.call_count += 1
        st_obj.input_tokens += u.input_tokens
        st_obj.output_tokens += u.output_tokens
        st_obj.cache_creation_input_tokens += u.cache_creation_input_tokens
        st_obj.cache_read_input_tokens += u.cache_read_input_tokens
        st_obj.estimated_cost_usd = round(st_obj.estimated_cost_usd + u.estimated_cost_usd, 8)

        total_in += u.input_tokens
        total_out += u.output_tokens
        total_cw += u.cache_creation_input_tokens
        total_cr += u.cache_read_input_tokens
        total_cost += u.estimated_cost_usd

    breakdown = sorted(grouped.values(), key=lambda x: (x.feature, x.model))
    models_used = sorted({b.model for b in breakdown})
    features_used = list(dict.fromkeys(b.feature for b in breakdown))

    # 語意擴增候選接受／拒絕統計（以各 run 最新審閱狀態去重）
    latest_judgment: dict[tuple[str, str], tuple[bool, str]] = {}
    for run in sorted(runs, key=lambda r: r.created_at):
        for j in run.judgments:
            latest_judgment[(j.code_id, j.segment_id)] = (j.match, j.review_status)

    # 接受率只計算「AI 判為符合」的候選；AI 判為不符合但研究者自行改判者另計為 overrides
    sem_candidates = sum(1 for match, _st in latest_judgment.values() if match)
    sem_accepted = sum(1 for m, st_val in latest_judgment.values() if m and st_val == "accepted")
    sem_rejected = sum(1 for m, st_val in latest_judgment.values() if m and st_val == "rejected")
    sem_overrides = sum(
        1 for m, st_val in latest_judgment.values() if (not m) and st_val == "accepted"
    )
    sem_reviewed = sem_accepted + sem_rejected
    sem_acc_rate = round(sem_accepted / sem_reviewed, 4) if sem_reviewed > 0 else None

    # 備忘錄統計
    ai_memos = [m for m in memo_list if m.is_ai_assisted]
    manual_memos = [m for m in memo_list if not m.is_ai_assisted]
    ai_memos_mod = sum(1 for m in ai_memos if m.status in ("researcher_edited", "finalized"))
    ai_memos_fin = sum(1 for m in ai_memos if m.status == "finalized")
    memo_mod_rate = round(ai_memos_mod / len(ai_memos), 4) if ai_memos else None

    ai_summary = AIDisclosureSummary(
        total_calls=len(usage_records),
        models_used=models_used,
        features_used=features_used,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_cache_creation_input_tokens=total_cw,
        total_cache_read_input_tokens=total_cr,
        total_estimated_cost_usd=round(total_cost, 6),
        breakdown=breakdown,
        semantic_candidates_total=sem_candidates,
        semantic_accepted=sem_accepted,
        semantic_rejected=sem_rejected,
        semantic_researcher_overrides=sem_overrides,
        semantic_acceptance_rate=sem_acc_rate,
        ai_memos_total=len(ai_memos),
        ai_memos_modified_or_finalized=ai_memos_mod,
        ai_memos_finalized=ai_memos_fin,
        ai_memo_modification_rate=memo_mod_rate,
        manual_memos_total=len(manual_memos),
    )

    stmt_zh, stmt_en = build_ai_disclosure_statements(
        method_card_name=method_name,
        ai=ai_summary,
    )
    ai_summary.disclosure_statement_zh = _scrub(stmt_zh, secrets)
    ai_summary.disclosure_statement_en = _scrub(stmt_en, secrets)

    # 6. 案例屬性摘要（只列屬性名稱、類型與類別數，絕不列任何個案屬性值）
    attr_audit_items: list[AttributeAuditItem] = []
    for attr in case_store.attributes:
        cat_cnt = len(attr.options) if attr.attr_type == "categorical" else None
        attr_audit_items.append(
            AttributeAuditItem(
                name=_scrub(attr.name, secrets),
                attr_type=attr.attr_type,
                attr_type_label_zh=ATTRIBUTE_TYPE_LABELS_ZH.get(attr.attr_type, attr.attr_type),
                category_count=cat_cnt,
            )
        )
    mapped_docs = {did for c in case_store.cases for did in c.document_ids}
    attributes_summary = AttributesAuditSummary(
        total_cases=len(case_store.cases),
        total_documents_mapped=len(mapped_docs),
        attributes=attr_audit_items,
    )

    # 7. 研究日誌摘要（條目數、各標籤數量、時間分布，以及勾選納入審計的條目標題與公開內容，永不含私人筆記）
    tag_counter: dict[str, int] = defaultdict(int)
    date_counter: dict[str, int] = defaultdict(int)
    included_journal_items: list[JournalAuditEntryItem] = []
    for entry in journal_list:
        for t in entry.tags:
            tag_counter[_scrub(t, secrets)] += 1
        month_key = entry.created_at.strftime("%Y-%m")
        date_counter[month_key] += 1
        if entry.include_in_audit:
            public_title = _scrub(entry.title, secrets).strip() or entry.entry_id
            public_body = _scrub(entry.content, secrets).strip()
            included_journal_items.append(
                JournalAuditEntryItem(
                    entry_id=entry.entry_id,
                    timestamp=entry.created_at,
                    stage=_scrub(entry.stage, secrets),
                    tags=[_scrub(t, secrets) for t in entry.tags],
                    title=public_title,
                    content_public=public_body,
                )
            )
    journal_summary = JournalAuditSummary(
        total_entries=len(journal_list),
        tag_counts=dict(sorted(tag_counter.items(), key=lambda kv: (-kv[1], kv[0]))),
        date_distribution=dict(sorted(date_counter.items())),
        included_entries=included_journal_items,
    )

    return AuditTrailReport(
        project_name=_scrub(project_name, secrets),
        method_card_id=method_id,
        method_card_name=_scrub(method_name, secrets) if method_name else None,
        framework_card_names=[_scrub(n, secrets) for n in fw_names],
        stage2_reason=stage2_reason,
        timeline=timeline,
        deidentification_summary=deid_items,
        codebook_evolution=evolution_items,
        decision_points=dp_items,
        agreement_results=agreement_items,
        ai_disclosure=ai_summary,
        attributes_summary=attributes_summary,
        journal_summary=journal_summary,
    )


def _summarize_timeline_record(rec: DecisionRecord, secrets: Sequence[str]) -> str:
    c = rec.content
    if rec.action == "import_document":
        return _scrub(
            f"匯入文件 `{c.get('document_id', '')}`（{c.get('data_type', '')}，共 {c.get('segment_count', 0)} 段）",
            secrets,
        )
    if rec.action == "deidentify_stage_confirm":
        cnt = c.get("counts") if isinstance(c.get("counts"), dict) else {}
        return _scrub(
            f"確認去識別化 `{c.get('document_id', '')}`（候選 {c.get('total_candidates', 0)} 筆："
            f"接受 {cnt.get('accepted', 0)}、修改 {cnt.get('modified', 0)}、拒絕 {cnt.get('rejected', 0)}）",
            secrets,
        )
    if rec.action == "stage2_method_theory_confirm":
        fws = "、".join(c.get("framework_card_names", [])) or "無（純歸納）"
        return _scrub(
            f"選定方法論「{c.get('method_card_name', '')}」＋ 理論框架「{fws}」（{c.get('mode', '')} 模式）",
            secrets,
        )
    if rec.action == "ai_privacy_consent_confirmed":
        return "完成首次呼叫 AI 前之去識別化與研究倫理同意確認"
    if rec.action == "pilot_round_completed":
        return f"完成第 {c.get('round_number', '')} 輪抽樣試編（抽樣 {c.get('sampled_count', 0)} 段，新增 {c.get('new_codes_count', 0)} 個代碼）"
    if rec.action == "decision_point_resolved":
        return f"處理決策點（{c.get('detection_type', '')}）：選擇「{c.get('choice', '')}」"
    if rec.action == "memo_created":
        kind = "AI 草稿" if c.get("is_ai_assisted") else "研究者手寫"
        return f"建立分析備忘錄 `{c.get('memo_id', '')}`（{kind}，類型：{c.get('memo_type', '')}）"
    if rec.action == "memo_finalized":
        return f"定稿分析備忘錄 `{c.get('memo_id', '')}`（第 {c.get('version_number', '')} 版）"
    if rec.action == "codebook_exported":
        return f"匯出編碼簿（格式：{c.get('export_format', '')}，共 {c.get('code_count', 0)} 個代碼）"
    if rec.action in ("attribute_definition_created", "attribute_definition_updated", "attribute_definition_deleted"):
        act_zh = {
            "attribute_definition_created": "新增",
            "attribute_definition_updated": "修改",
            "attribute_definition_deleted": "刪除",
        }[rec.action]
        return _scrub(
            f"{act_zh}案例屬性定義「{c.get('attribute_name', '')}」（類型：{c.get('attr_type', '')}，選項數：{c.get('option_count', 0)}）",
            secrets,
        )
    if rec.action == "case_attributes_imported":
        names = "、".join(str(x) for x in c.get("attribute_names", [])) or "—"
        return _scrub(
            f"匯入案例屬性（來源：{c.get('source_format', '')}，更新 {c.get('case_count', 0)} 個案例；欄位：{names}）",
            secrets,
        )
    if rec.action == "case_mapping_updated":
        return f"更新案例與文件分組（{c.get('document_count', 0)} 份文件歸屬為 {c.get('case_count', 0)} 個案例）"
    return _scrub(f"{rec.action}", secrets)


# ── 匯出 Markdown / Word (.docx) / Excel (.xlsx) ─────────────────────────────


def export_audit_report_markdown(
    report: AuditTrailReport,
    *,
    extra_secrets: Sequence[str] | None = None,
) -> str:
    """將審計軌跡報告匯出為 Markdown（附安全金鑰過濾）。"""
    secrets = list(extra_secrets or ())
    ai = report.ai_disclosure
    lines: list[str] = [
        f"# 質性研究審計軌跡與 AI 使用揭露報告（專案：{report.project_name}）",
        "",
        f"- **產生時間 (UTC)**：{report.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **選定方法論**：{report.method_card_name or '（尚未於 ② 選定）'}",
        f"- **選定理論框架**：{'、'.join(report.framework_card_names) or '無（純歸納或未選定）'}",
    ]
    if report.stage2_reason:
        lines.append(f"- **方法與理論選擇理由**：{report.stage2_reason}")
    lines.append("- **隱私聲明**：本報告不包含任何 API 金鑰、去識別化替換對照表內容或未去識別化原文。")

    # 1. 研究流程時間軸
    lines.extend(["", "## 1. 研究流程時間軸", ""])
    if report.timeline:
        lines.append("| 時間 (UTC) | 關卡 | 摘要 | 理由 |")
        lines.append("|---|---|---|---|")
        for t in report.timeline:
            r_clean = t.reason.replace("|", "\\|").replace("\n", " ")
            s_clean = t.summary.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {t.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | {t.stage} | {s_clean} | {r_clean} |")
    else:
        lines.append("（尚無關卡確認紀錄）")

    # 2. 去識別化摘要
    lines.extend(["", "## 2. 去識別化摘要（不含原文與對照表）", ""])
    if report.deidentification_summary:
        lines.append("| 時間 (UTC) | 文件 ID | 啟用規則 | 候選總數 | 接受 | 修改 | 拒絕 | 確認理由 |")
        lines.append("|---|---|---|---:|---:|---:|---:|---|")
        for d in report.deidentification_summary:
            rules_str = "、".join(d.enabled_rules) or "—"
            r_clean = d.reason.replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {d.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | `{d.document_id}` | {rules_str} | "
                f"{d.total_candidates} | {d.accepted} | {d.modified} | {d.rejected} | {r_clean} |"
            )
    else:
        lines.append("（尚無去識別化確認紀錄）")

    # 3. 編碼簿演變
    lines.extend(["", "## 3. 編碼簿演變紀錄", ""])
    if report.codebook_evolution:
        lines.append("| 時間 (UTC) | 變動類型 | 代碼 | 內容摘要 | 理由 |")
        lines.append("|---|---|---|---|---|")
        for e in report.codebook_evolution:
            code_disp = f"{e.code_name} ({e.code_id})" if e.code_name and e.code_id else (e.code_name or e.code_id or "—")
            lines.append(
                f"| {e.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | {e.action_label_zh} | {code_disp} | "
                f"{e.summary.replace('|', '\\|')} | {e.reason.replace('|', '\\|')} |"
            )
    else:
        lines.append("（尚無編碼簿演變紀錄）")

    # 4. 決策點與編碼者一致性
    lines.extend(["", "## 4. 決策點與編碼者一致性", ""])
    if report.decision_points:
        lines.append("### 決策點處理紀錄")
        lines.append("")
        lines.append("| 時間 (UTC) | 偵測情況 | 涉及代碼 | 選擇 | 理由 |")
        lines.append("|---|---|---|---|---|")
        for dp in report.decision_points:
            lines.append(
                f"| {dp.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | `{dp.detection_type}` | "
                f"{', '.join(dp.code_ids) or '—'} | {dp.choice} | {dp.reason.replace('|', '\\|')} |"
            )
    else:
        lines.append("（尚無決策點裁決紀錄）")

    if report.agreement_results:
        lines.extend(["", "### 編碼者一致性檢核結果", ""])
        for ag in report.agreement_results:
            lines.append(
                f"- 模式：{ag.mode}｜段落數：{ag.segment_count}｜"
                f"平均一致率：{ag.mean_percent_agreement}｜Cohen's κ：{ag.mean_cohens_kappa}｜"
                f"Krippendorff's α：{ag.krippendorffs_alpha}｜{ag.note}"
            )
    else:
        lines.append("\n（本專案目前未登錄編碼者一致性檢核紀錄，此項目為選用。）")

    # 5. AI 使用揭露
    lines.extend(["", "## 5. AI 使用揭露（AI Usage Disclosure）", ""])
    lines.extend(
        [
            f"- **使用模型**：{'、'.join(ai.models_used) or '未使用外部 AI 模型'}",
            f"- **使用功能**：{'、'.join(FEATURE_LABELS_ZH.get(f, f) for f in ai.features_used) or '無'}",
            f"- **總呼叫次數**：{ai.total_calls} 次",
            f"- **累計 Tokens**：輸入 {ai.total_input_tokens:,}（含快取寫入 {ai.total_cache_creation_input_tokens:,}／讀取 {ai.total_cache_read_input_tokens:,}）、輸出 {ai.total_output_tokens:,}",
            f"- **估計費用總計**：${ai.total_estimated_cost_usd:.5f} USD（價格以 Anthropic 官網公告為準）",
            f"- **語意擴增候選審閱**：AI 候選 {ai.semantic_candidates_total} 筆｜接受 {ai.semantic_accepted} 筆｜拒絕 {ai.semantic_rejected} 筆｜研究者改判納入 {ai.semantic_researcher_overrides} 筆｜接受率："
            + (f"{ai.semantic_acceptance_rate * 100:.1f}%" if ai.semantic_acceptance_rate is not None else "—"),
            f"- **分析備忘錄**：AI 草稿 {ai.ai_memos_total} 份（研究者已修改／定稿 {ai.ai_memos_modified_or_finalized} 份，修改比例："
            + (f"{ai.ai_memo_modification_rate * 100:.1f}%" if ai.ai_memo_modification_rate is not None else "—")
            + f"）；研究者完全手寫 {ai.manual_memos_total} 份",
        ]
    )

    if ai.breakdown:
        lines.extend(["", "| 功能 | 模型 | 呼叫次數 | 輸入 Tokens | 輸出 Tokens | Cache 寫入/讀取 | 估算費用 (USD) |", "|---|---|---:|---:|---:|---|---:|"])
        for b in ai.breakdown:
            lines.append(
                f"| {b.feature_label_zh} | `{b.model}` | {b.call_count} | {b.input_tokens:,} | "
                f"{b.output_tokens:,} | {b.cache_creation_input_tokens:,} / {b.cache_read_input_tokens:,} | "
                f"${b.estimated_cost_usd:.5f} |"
            )

    lines.extend(
        [
            "",
            "### 論文方法章節「AI 使用聲明」草稿（繁體中文）",
            "",
            f"> {ai.disclosure_statement_zh}",
            "",
            "### AI Use Disclosure Statement Draft (English)",
            "",
            f"> {ai.disclosure_statement_en}",
            "",
        ]
    )

    # 6. 案例屬性摘要（只列屬性名稱與類別數，絕不列個案屬性值）
    asum = report.attributes_summary
    lines.extend(["## 6. 案例屬性摘要（僅列屬性名稱與類別數，不含個案屬性值）", ""])
    lines.append(f"- **案例數**：{asum.total_cases} 個案例（涵蓋 {asum.total_documents_mapped} 份文件）")
    lines.append(f"- **已定義屬性數**：{len(asum.attributes)} 項")
    if asum.attributes:
        lines.extend(["", "| 屬性名稱 | 類型 | 類別選項數 |", "|---|---|---:|"])
        for a in asum.attributes:
            cat_str = str(a.category_count) if a.category_count is not None else "—"
            lines.append(f"| {a.name.replace('|', '\\|')} | {a.attr_type_label_zh} | {cat_str} |")
    else:
        lines.append("\n（本專案尚未定義案例屬性。）")

    # 7. 研究日誌摘要（不含私人筆記）
    jsum = report.journal_summary
    lines.extend(["", "## 7. 研究日誌摘要（不含私人筆記）", ""])
    lines.append(f"- **日誌條目總數**：{jsum.total_entries} 筆")
    if jsum.tag_counts:
        tag_str = "、".join(f"{k}（{v} 筆）" for k, v in jsum.tag_counts.items())
        lines.append(f"- **各標籤數量**：{tag_str}")
    else:
        lines.append("- **各標籤數量**：（尚無標籤紀錄）")
    if jsum.date_distribution:
        dist_str = "、".join(f"{m}：{cnt} 筆" for m, cnt in jsum.date_distribution.items())
        lines.append(f"- **時間分布（按月）**：{dist_str}")
    else:
        lines.append("- **時間分布（按月）**：（尚無日誌紀錄）")

    if jsum.included_entries:
        lines.extend(["", "### 研究者勾選納入審計報告之反思條目（已排除私人筆記）", ""])
        for je in jsum.included_entries:
            tags_disp = "、".join(je.tags) or "無標籤"
            lines.append(
                f"#### {je.title}（{je.timestamp.strftime('%Y-%m-%d %H:%M')} UTC｜{je.stage}｜{tags_disp}）"
            )
            lines.append("")
            lines.append(je.content_public or "（僅含私人筆記，審計報告已省略）")
            lines.append("")
    else:
        lines.append("\n（尚無勾選「納入審計報告」的研究日誌條目。）")

    raw_md = "\n".join(lines).strip() + "\n"
    return _scrub(raw_md, secrets)


def export_audit_report_docx(
    report: AuditTrailReport,
    *,
    extra_secrets: Sequence[str] | None = None,
) -> bytes:
    """將審計軌跡與 AI 使用揭露報告匯出為 Word（.docx）。"""
    secrets = list(extra_secrets or ())
    doc = DocxDocument()
    ai = report.ai_disclosure

    doc.add_heading(f"質性研究審計軌跡與 AI 使用揭露報告（{report.project_name}）", level=1)
    for line in (
        f"產生時間 (UTC)：{report.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"選定方法論：{report.method_card_name or '（未選定）'}",
        f"選定理論框架：{'、'.join(report.framework_card_names) or '無'}",
        f"選擇理由：{report.stage2_reason or '—'}",
        "隱私聲明：本報告絕不包含 API 金鑰、去識別化替換對照表內容或未去識別化原文。",
    ):
        doc.add_paragraph(_scrub(line, secrets), style="List Bullet")

    doc.add_heading("1. 研究流程時間軸", level=2)
    if report.timeline:
        for t in report.timeline:
            doc.add_paragraph(
                _scrub(
                    f"[{t.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] {t.stage}｜{t.summary}"
                    + (f"（理由：{t.reason}）" if t.reason else ""),
                    secrets,
                ),
                style="List Bullet",
            )
    else:
        doc.add_paragraph("（尚無關卡確認紀錄）")

    doc.add_heading("2. 去識別化摘要（不含原文與對照表）", level=2)
    if report.deidentification_summary:
        for d in report.deidentification_summary:
            doc.add_paragraph(
                _scrub(
                    f"[{d.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] 文件 {d.document_id}："
                    f"啟用規則 {', '.join(d.enabled_rules) or '—'}；"
                    f"候選 {d.total_candidates} 筆（接受 {d.accepted}、修改 {d.modified}、拒絕 {d.rejected}）。"
                    + (f" 理由：{d.reason}" if d.reason else ""),
                    secrets,
                ),
                style="List Bullet",
            )
    else:
        doc.add_paragraph("（尚無去識別化確認紀錄）")

    doc.add_heading("3. 編碼簿演變紀錄", level=2)
    if report.codebook_evolution:
        for e in report.codebook_evolution:
            doc.add_paragraph(
                _scrub(
                    f"[{e.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] {e.action_label_zh}｜{e.summary}"
                    + (f"（理由：{e.reason}）" if e.reason else ""),
                    secrets,
                ),
                style="List Bullet",
            )
    else:
        doc.add_paragraph("（尚無編碼簿演變紀錄）")

    doc.add_heading("4. 決策點與編碼者一致性", level=2)
    if report.decision_points:
        for dp in report.decision_points:
            doc.add_paragraph(
                _scrub(
                    f"[{dp.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] {dp.detection_type}｜"
                    f"代碼 {', '.join(dp.code_ids)} → {dp.choice}（理由：{dp.reason}）",
                    secrets,
                ),
                style="List Bullet",
            )
    else:
        doc.add_paragraph("（尚無決策點裁決紀錄）")

    if report.agreement_results:
        for ag in report.agreement_results:
            doc.add_paragraph(
                _scrub(
                    f"一致性（{ag.mode}）：段落數 {ag.segment_count}、一致率 {ag.mean_percent_agreement}、"
                    f"Cohen's κ={ag.mean_cohens_kappa}、Krippendorff's α={ag.krippendorffs_alpha}",
                    secrets,
                ),
                style="List Bullet",
            )

    doc.add_heading("5. AI 使用揭露", level=2)
    for line in (
        f"使用模型：{'、'.join(ai.models_used) or '未使用外部 AI 模型'}",
        f"使用功能：{'、'.join(FEATURE_LABELS_ZH.get(f, f) for f in ai.features_used) or '無'}",
        f"總呼叫次數：{ai.total_calls} 次｜輸入 {ai.total_input_tokens:,} tokens｜輸出 {ai.total_output_tokens:,} tokens｜估算費用 ${ai.total_estimated_cost_usd:.5f} USD",
        f"語意擴增候選：總候選 {ai.semantic_candidates_total}、接受 {ai.semantic_accepted}、拒絕 {ai.semantic_rejected}、研究者改判納入 {ai.semantic_researcher_overrides}、"
        + (f"接受率 {ai.semantic_acceptance_rate * 100:.1f}%" if ai.semantic_acceptance_rate is not None else "接受率 —"),
        f"分析備忘錄：AI 草稿 {ai.ai_memos_total} 份（修改／定稿 {ai.ai_memos_modified_or_finalized} 份），手寫 {ai.manual_memos_total} 份",
    ):
        doc.add_paragraph(_scrub(line, secrets), style="List Bullet")

    doc.add_heading("論文方法章節「AI 使用聲明」草稿（繁體中文）", level=3)
    doc.add_paragraph(_scrub(ai.disclosure_statement_zh, secrets))

    doc.add_heading("AI Use Disclosure Statement Draft (English)", level=3)
    doc.add_paragraph(_scrub(ai.disclosure_statement_en, secrets))

    # 6. 案例屬性摘要
    asum = report.attributes_summary
    doc.add_heading("6. 案例屬性摘要（僅列屬性名稱與類別數，不含個案值）", level=2)
    doc.add_paragraph(
        f"案例數：{asum.total_cases} 個（涵蓋 {asum.total_documents_mapped} 份文件）；已定義屬性：{len(asum.attributes)} 項。",
        style="List Bullet",
    )
    for a in asum.attributes:
        cat_part = f"類別選項數：{a.category_count}" if a.category_count is not None else "非類別屬性"
        doc.add_paragraph(
            _scrub(f"{a.name}（{a.attr_type_label_zh}，{cat_part}）", secrets),
            style="List Bullet",
        )

    # 7. 研究日誌摘要
    jsum = report.journal_summary
    doc.add_heading("7. 研究日誌摘要（不含私人筆記）", level=2)
    tag_str = "、".join(f"{k}（{v}）" for k, v in jsum.tag_counts.items()) or "無"
    dist_str = "、".join(f"{m}：{cnt} 筆" for m, cnt in jsum.date_distribution.items()) or "無"
    doc.add_paragraph(f"日誌條目總數：{jsum.total_entries} 筆", style="List Bullet")
    doc.add_paragraph(_scrub(f"各標籤數量：{tag_str}", secrets), style="List Bullet")
    doc.add_paragraph(f"時間分布（按月）：{dist_str}", style="List Bullet")
    if jsum.included_entries:
        doc.add_heading("研究者勾選納入審計報告之反思條目", level=3)
        for je in jsum.included_entries:
            doc.add_paragraph(
                _scrub(
                    f"[{je.timestamp.strftime('%Y-%m-%d %H:%M')} UTC｜{je.stage}] {je.title}",
                    secrets,
                ),
                style="List Bullet",
            )
            doc.add_paragraph(_scrub(je.content_public or "（已省略私人筆記）", secrets))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_audit_report_excel(
    report: AuditTrailReport,
    *,
    extra_secrets: Sequence[str] | None = None,
) -> bytes:
    """將審計軌跡報告匯出為多工作表 Excel（.xlsx）。"""
    secrets = list(extra_secrets or ())
    ai = report.ai_disclosure

    overview_df = pd.DataFrame(
        [
            {"項目": "專案名稱", "內容": _scrub(report.project_name, secrets)},
            {"項目": "產生時間 (UTC)", "內容": report.generated_at.strftime("%Y-%m-%d %H:%M:%S")},
            {"項目": "選定方法論", "內容": _scrub(report.method_card_name or "（未選定）", secrets)},
            {"項目": "選定理論框架", "內容": _scrub("、".join(report.framework_card_names) or "無", secrets)},
            {"項目": "選擇理由", "內容": _scrub(report.stage2_reason, secrets)},
            {"項目": "AI 呼叫總次數", "內容": str(ai.total_calls)},
            {"項目": "使用模型", "內容": "、".join(ai.models_used) or "無"},
            {"項目": "累計輸入 / 輸出 Tokens", "內容": f"{ai.total_input_tokens:,} / {ai.total_output_tokens:,}"},
            {"項目": "估計 AI 費用 (USD)", "內容": f"${ai.total_estimated_cost_usd:.5f}"},
            {
                "項目": "語意擴增接受 / 拒絕（接受率）",
                "內容": f"{ai.semantic_accepted} / {ai.semantic_rejected}（"
                + (f"{ai.semantic_acceptance_rate * 100:.1f}%" if ai.semantic_acceptance_rate is not None else "—")
                + "）",
            },
            {
                "項目": "AI 備忘錄草稿數 / 已修改比例",
                "內容": f"{ai.ai_memos_total} 份（"
                + (f"{ai.ai_memo_modification_rate * 100:.1f}%" if ai.ai_memo_modification_rate is not None else "—")
                + "）",
            },
            {"項目": "論文 AI 使用聲明（繁體中文）", "內容": _scrub(ai.disclosure_statement_zh, secrets)},
            {"項目": "AI Use Disclosure (English)", "內容": _scrub(ai.disclosure_statement_en, secrets)},
        ]
    )

    timeline_df = pd.DataFrame(
        [
            {
                "時間 (UTC)": t.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                "關卡": t.stage,
                "動作": t.action,
                "摘要": _scrub(t.summary, secrets),
                "理由": _scrub(t.reason, secrets),
            }
            for t in report.timeline
        ]
        or [{"時間 (UTC)": "", "關卡": "", "動作": "", "摘要": "（尚無紀錄）", "理由": ""}]
    )

    deid_df = pd.DataFrame(
        [
            {
                "時間 (UTC)": d.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                "文件 ID": _scrub(d.document_id, secrets),
                "啟用規則": "、".join(d.enabled_rules),
                "候選總數": d.total_candidates,
                "接受": d.accepted,
                "修改": d.modified,
                "拒絕": d.rejected,
                "確認理由": _scrub(d.reason, secrets),
            }
            for d in report.deidentification_summary
        ]
        or [{"時間 (UTC)": "", "文件 ID": "", "啟用規則": "", "候選總數": 0, "接受": 0, "修改": 0, "拒絕": 0, "確認理由": "（尚無紀錄）"}]
    )

    evo_df = pd.DataFrame(
        [
            {
                "時間 (UTC)": e.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                "變動類型": e.action_label_zh,
                "代碼 ID": _scrub(e.code_id, secrets),
                "代碼名稱": _scrub(e.code_name, secrets),
                "內容摘要": _scrub(e.summary, secrets),
                "理由": _scrub(e.reason, secrets),
            }
            for e in report.codebook_evolution
        ]
        or [{"時間 (UTC)": "", "變動類型": "", "代碼 ID": "", "代碼名稱": "", "內容摘要": "（尚無紀錄）", "理由": ""}]
    )

    ai_df = pd.DataFrame(
        [
            {
                "功能": b.feature_label_zh,
                "模型": b.model,
                "呼叫次數": b.call_count,
                "輸入 Tokens": b.input_tokens,
                "輸出 Tokens": b.output_tokens,
                "Cache 寫入": b.cache_creation_input_tokens,
                "Cache 讀取": b.cache_read_input_tokens,
                "估算費用 (USD)": b.estimated_cost_usd,
            }
            for b in ai.breakdown
        ]
        or [{"功能": "（尚無 AI 呼叫紀錄）", "模型": "", "呼叫次數": 0, "輸入 Tokens": 0, "輸出 Tokens": 0, "Cache 寫入": 0, "Cache 讀取": 0, "估算費用 (USD)": 0.0}]
    )

    asum = report.attributes_summary
    attr_df = pd.DataFrame(
        [
            {
                "屬性名稱": _scrub(a.name, secrets),
                "類型": a.attr_type_label_zh,
                "類別選項數": a.category_count if a.category_count is not None else "—",
            }
            for a in asum.attributes
        ]
        or [{"屬性名稱": "（尚未定義案例屬性）", "類型": "", "類別選項數": ""}]
    )

    jsum = report.journal_summary
    journal_rows: list[dict[str, Any]] = [
        {"類型": "統計", "時間／標籤": "日誌條目總數", "標題／項目": f"{jsum.total_entries} 筆", "公開內容（不含私人筆記）": ""},
    ]
    for tag, cnt in jsum.tag_counts.items():
        journal_rows.append({"類型": "標籤統計", "時間／標籤": _scrub(tag, secrets), "標題／項目": f"{cnt} 筆", "公開內容（不含私人筆記）": ""})
    for month, cnt in jsum.date_distribution.items():
        journal_rows.append({"類型": "時間分布", "時間／標籤": month, "標題／項目": f"{cnt} 筆", "公開內容（不含私人筆記）": ""})
    for je in jsum.included_entries:
        journal_rows.append(
            {
                "類型": "納入審計條目",
                "時間／標籤": f"{je.timestamp.strftime('%Y-%m-%d %H:%M')} UTC｜{'、'.join(je.tags)}",
                "標題／項目": _scrub(je.title, secrets),
                "公開內容（不含私人筆記）": _scrub(je.content_public, secrets),
            }
        )
    journal_df = pd.DataFrame(journal_rows)

    return export_tables_excel(
        [
            ("總覽與AI聲明", overview_df),
            ("研究流程時間軸", timeline_df),
            ("去識別化摘要", deid_df),
            ("編碼簿演變", evo_df),
            ("AI用量明細", ai_df),
            ("案例屬性摘要", attr_df),
            ("研究日誌摘要", journal_df),
        ],
        footer_note="隱私聲明：本審計軌跡報告絕不包含 API 金鑰、去識別化替換對照表內容、未去識別化原文、個案屬性值或私人筆記。",
    )
