"""⑤ 方法論專屬檢視模組（M6，純本機計算）。

依 ② 選定的方法論卡決定對應檢視，並以白話繁體中文說明「為什麼這個方法看這張表」：
- 主題分析（ta_braun_clarke）：主題地圖（主題 → 子代碼階層樹與各主題涵蓋受訪者／文件數）。
- 質性內容分析（qca_mayring）：類目 × 案例頻率表 ＋ Mayring Coding Agenda（類目定義、編碼規則、錨定例子）。
- 紮根理論（gt_charmaz）：代碼 → 類別的歸併歷程時間軸（從 code.history 與決策紀錄還原）＋ 備忘錄清單。
- 其他或自訂方法論卡：回傳 generic，僅顯示通用檢視。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Sequence

import altair as alt
import pandas as pd
from pydantic import BaseModel, Field

from qualcoder.analysis.metrics import (
    OKABE_ITO_PALETTE,
    CaseCodeMatrixResult,
    RepresentativeQuoteItem,
    collect_representative_quotes,
    compute_case_code_matrix,
    compute_code_frequencies,
    infer_case_unit_label,
)
from qualcoder.codebook.coding import CodeEvaluationResult
from qualcoder.codebook.models import (
    Code,
    Codebook,
    ManualAnnotationStore,
    code_hierarchy_path,
    ordered_codes_hierarchy,
)
from qualcoder.decision_log import DecisionRecord
from qualcoder.models import Document

MethodologyViewKind = Literal["ta_braun_clarke", "qca_mayring", "gt_charmaz", "generic"]

METHODOLOGY_VIEW_EXPLANATIONS: dict[MethodologyViewKind, dict[str, str]] = {
    "ta_braun_clarke": {
        "title": "主題分析專屬檢視：主題地圖（Thematic Map）",
        "why": (
            "Braun & Clarke 的主題分析重視「代碼如何組合成具有核心意義的主題與次主題」，"
            "以及每個主題是否跨越多位受訪者／來源，而非單純計算單一字詞次數。"
            "這張主題地圖依您建立的階層呈現「主題 → 子代碼」結構，並顯示各主題涵蓋的受訪者／文件數，協助您檢視主題層次是否清楚、涵蓋是否均衡。"
        ),
    },
    "qca_mayring": {
        "title": "質性內容分析專屬檢視：類目 × 案例表與編碼手冊（Mayring Coding Agenda）",
        "why": (
            "Mayring 的質性內容分析強調規則導向與系統化透明性：每個類目都必須具備清楚的「類目定義」、"
            "可操作檢驗的「編碼規則（納入／排除條件）」與具代表性的「錨定例子（Anchor Examples）」，"
            "再配合「類目 × 案例頻率表」呈現跨案例分布，讓其他研究者或口委能夠檢視您的歸類依據。"
        ),
    },
    "gt_charmaz": {
        "title": "建構主義紮根理論專屬檢視：代碼歸併歷程時間軸與分析備忘錄清單",
        "why": (
            "Charmaz 的建構主義紮根理論以「持續比較」與「撰寫備忘錄」為分析核心，重點在於展示概念如何從初始代碼逐步聚焦、"
            "合併、歸類為較高層次的範疇，而不是以次數表作為結論。"
            "下方時間軸從編碼簿修改歷程與研究決策紀錄還原您的概念演變，並彙整目前所有分析備忘錄供回顧與理論整合。"
        ),
    },
    "generic": {
        "title": "通用質性分析檢視",
        "why": (
            "您目前使用的是自訂或其他方法論卡（或尚未於 ② 選定內建方法論卡），"
            "因此本系統維持理論中立，僅提供上方通用的頻率分布、案例 × 代碼矩陣、共現矩陣與代表性引文檢視。"
        ),
    },
}


def resolve_methodology_view_kind(method_card_id: str | None) -> MethodologyViewKind:
    """依 ② 選定的 method_card_id 判斷應顯示哪一種方法論專屬檢視。"""
    if method_card_id == "ta_braun_clarke":
        return "ta_braun_clarke"
    if method_card_id == "qca_mayring":
        return "qca_mayring"
    if method_card_id == "gt_charmaz":
        return "gt_charmaz"
    return "generic"


# ── 1. 主題分析（Braun & Clarke）：主題地圖 ───────────────────────────────────


class ThemeMapNode(BaseModel):
    """主題地圖中的單一節點（頂層主題或子代碼）。"""

    code_id: str
    code_name: str
    parent_id: str | None = None
    root_theme_id: str
    root_theme_name: str
    depth: int
    segment_count: int
    direct_segment_count: int
    respondent_count: int
    total_respondents: int
    definition: str = ""
    children: list[ThemeMapNode] = Field(default_factory=list)


class TAThemeMapResult(BaseModel):
    """主題分析（ta_braun_clarke）專屬檢視資料。"""

    doc_unit_label: str
    roots: list[ThemeMapNode] = Field(default_factory=list)
    flat_rows: list[ThemeMapNode] = Field(default_factory=list)
    tree_text: str = ""

    def to_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "所屬上層主題": n.root_theme_name,
                    "層級": "主題（上層）" if n.depth == 0 else f"子代碼（第 {n.depth + 1} 層）",
                    "代碼名稱": ("　" * n.depth + ("└ " if n.depth > 0 else "")) + n.code_name,
                    "代碼 ID": n.code_id,
                    "涵蓋段落數（含子代碼）": n.segment_count,
                    "直接段落數": n.direct_segment_count,
                    self.doc_unit_label: n.respondent_count,
                    "定義摘要": n.definition,
                }
                for n in self.flat_rows
            ]
        )


def build_ta_theme_map(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
) -> TAThemeMapResult:
    """建構主題分析的「主題 → 子代碼」樹狀主題地圖與各主題涵蓋受訪者數。"""
    freq_rows = compute_code_frequencies(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
        rollup_hierarchy=True,
    )
    freq_by_id = {r.code_id: r for r in freq_rows}
    filtered_docs = [
        d for d in documents if document_ids is None or d.document_id in set(document_ids)
    ]
    doc_unit_label = infer_case_unit_label(filtered_docs)
    total_resp = len(filtered_docs)
    codes_by_id = {c.id: c for c in codebook.codes}

    def _find_root(code: Code) -> Code:
        cur = code
        visited = {cur.id}
        while cur.parent_id and cur.parent_id in codes_by_id and cur.parent_id not in visited:
            visited.add(cur.parent_id)
            cur = codes_by_id[cur.parent_id]
        return cur

    # 建立所有納入節點
    ordered = ordered_codes_hierarchy(codebook.codes)
    included_ids = set(freq_by_id.keys())
    nodes_by_id: dict[str, ThemeMapNode] = {}
    flat_nodes: list[ThemeMapNode] = []

    for code, depth in ordered:
        if code.id not in included_ids:
            continue
        root_code = _find_root(code)
        fr = freq_by_id[code.id]
        node = ThemeMapNode(
            code_id=code.id,
            code_name=code.name,
            parent_id=code.parent_id if code.parent_id in included_ids else None,
            root_theme_id=root_code.id,
            root_theme_name=root_code.name,
            depth=depth,
            segment_count=fr.segment_count,
            direct_segment_count=fr.direct_segment_count,
            respondent_count=fr.document_count,
            total_respondents=total_resp,
            definition=code.definition.strip(),
        )
        nodes_by_id[code.id] = node
        flat_nodes.append(node)

    # 組裝樹狀結構
    children_map: dict[str, list[ThemeMapNode]] = {}
    root_ids: list[str] = []
    for n in flat_nodes:
        if n.parent_id and n.parent_id in nodes_by_id:
            children_map.setdefault(n.parent_id, []).append(n)
        else:
            root_ids.append(n.code_id)

    def _attach(node: ThemeMapNode) -> ThemeMapNode:
        kids = [_attach(k) for k in children_map.get(node.code_id, [])]
        return node.model_copy(update={"children": kids})

    roots = [_attach(nodes_by_id[rid]) for rid in root_ids]

    # 產生易讀純文字樹狀圖
    lines: list[str] = []

    def _render_branch(node: ThemeMapNode, prefix: str, is_last: bool, is_root: bool) -> None:
        if is_root:
            connector = "● "
            child_prefix = "  "
        else:
            connector = "└── " if is_last else "├── "
            child_prefix = prefix + ("    " if is_last else "│   ")
        lines.append(
            f"{prefix}{connector}{node.code_name}（{doc_unit_label}：{node.respondent_count}/{node.total_respondents}；段落數：{node.segment_count}）"
        )
        for idx, child in enumerate(node.children):
            _render_branch(child, child_prefix, idx == len(node.children) - 1, False)

    for idx, rnode in enumerate(roots):
        _render_branch(rnode, "", idx == len(roots) - 1, True)

    return TAThemeMapResult(
        doc_unit_label=doc_unit_label,
        roots=roots,
        flat_rows=flat_nodes,
        tree_text="\n".join(lines) if lines else "（尚無可顯示的代碼階層）",
    )


def build_ta_theme_map_chart(theme_map: TAThemeMapResult) -> alt.Chart:
    """以 Altair 繪製主題地圖視覺化（呈現各主題及其子代碼的涵蓋受訪者數）。"""
    df = pd.DataFrame(
        [
            {
                "代碼節點": ("　" * n.depth + ("└ " if n.depth > 0 else "")) + n.code_name,
                "所屬主題": n.root_theme_name,
                "涵蓋受訪者數": n.respondent_count,
                "段落數": n.segment_count,
                "順序": idx,
            }
            for idx, n in enumerate(theme_map.flat_rows)
        ]
    )
    if df.empty:
        df = pd.DataFrame(
            [{"代碼節點": "（無資料）", "所屬主題": "無", "涵蓋受訪者數": 0, "段落數": 0, "順序": 0}]
        )

    bars = (
        alt.Chart(df)
        .mark_bar(cornerRadiusEnd=4)
        .encode(
            y=alt.Y("代碼節點:N", sort=list(df["代碼節點"]), title="主題 → 子代碼階層"),
            x=alt.X(
                "涵蓋受訪者數:Q",
                title=theme_map.doc_unit_label,
                axis=alt.Axis(tickMinStep=1),
            ),
            color=alt.Color(
                "所屬主題:N",
                scale=alt.Scale(range=OKABE_ITO_PALETTE),
                legend=alt.Legend(title="所屬主題"),
            ),
            tooltip=[
                alt.Tooltip("所屬主題:N", title="所屬主題"),
                alt.Tooltip("代碼節點:N", title="主題／子代碼"),
                alt.Tooltip("涵蓋受訪者數:Q", title=theme_map.doc_unit_label),
                alt.Tooltip("段落數:Q", title="涵蓋段落數（含子代碼）"),
            ],
        )
    )
    labels = bars.mark_text(align="left", dx=4, fontSize=12).encode(
        text=alt.Text("涵蓋受訪者數:Q"),
        color=alt.value("#222222"),
    )
    height = max(220, min(680, len(df) * 34 + 60))
    return (
        (bars + labels)
        .properties(
            title=alt.Title(
                text="主題地圖：各主題與子代碼涵蓋受訪者／來源數",
                subtitle="同色代表屬於同一上層主題；呈現主題在參與者之間的跨案例分布",
                anchor="start",
            ),
            height=height,
        )
        .configure_axis(labelFontSize=12, titleFontSize=13)
    )


# ── 2. 質性內容分析（Mayring）：類目 × 案例表 ＋ Coding Agenda ────────────────


class MayringCodingAgendaRow(BaseModel):
    """Mayring Coding Agenda 單一類目列。"""

    code_id: str
    category_label: str
    definition: str
    anchor_examples: str
    coding_rules: str
    segment_count: int
    case_count: int


class QCAMayringViewResult(BaseModel):
    """質性內容分析（qca_mayring）專屬檢視資料。"""

    doc_unit_label: str
    case_code_matrix: CaseCodeMatrixResult
    agenda_rows: list[MayringCodingAgendaRow] = Field(default_factory=list)

    def agenda_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "類目（階層）": r.category_label,
                    "類目 ID": r.code_id,
                    "類目定義（Definition）": r.definition or "（尚未填寫）",
                    "錨定例子（Anchor Examples）": r.anchor_examples or "（尚未設定典型例子）",
                    "編碼規則（Coding Rules：納入／排除條件）": r.coding_rules or "（尚未填寫）",
                    "段落數": r.segment_count,
                    self.doc_unit_label: r.case_count,
                }
                for r in self.agenda_rows
            ]
        )


def build_qca_mayring_view(
    codebook: Codebook,
    documents: Sequence[Document],
    annotations: ManualAnnotationStore | None = None,
    *,
    evaluations: dict[str, CodeEvaluationResult] | None = None,
    document_ids: Sequence[str] | None = None,
    code_ids: Sequence[str] | None = None,
    sources: Sequence[Literal["rule", "manual", "llm_accepted"]] | None = None,
) -> QCAMayringViewResult:
    """建構 Mayring 質性內容分析專屬檢視（類目 × 案例頻率表 ＋ Coding Agenda）。"""
    filtered_docs = [
        d for d in documents if document_ids is None or d.document_id in set(document_ids)
    ]
    doc_unit_label = infer_case_unit_label(filtered_docs)

    matrix = compute_case_code_matrix(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )
    freqs = compute_code_frequencies(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
        rollup_hierarchy=False,
    )
    freq_by_id = {f.code_id: f for f in freqs}
    quotes_by_code: dict[str, list[RepresentativeQuoteItem]] = collect_representative_quotes(
        codebook,
        documents,
        annotations,
        evaluations=evaluations,
        document_ids=document_ids,
        code_ids=code_ids,
        sources=sources,
    )
    codes_by_id = {c.id: c for c in codebook.codes}
    ordered = ordered_codes_hierarchy(codebook.codes)

    agenda_rows: list[MayringCodingAgendaRow] = []
    for code, _depth in ordered:
        if code.id not in freq_by_id:
            continue
        fr = freq_by_id[code.id]

        # 錨定例子優先使用代碼卡典型例子（typical_examples）
        anchor_parts: list[str] = []
        if code.typical_examples:
            for ex in code.typical_examples:
                anchor_parts.append(f"「{ex.quote}」（{ex.segment_id}）")
        else:
            # 若無典型例子，回退顯示最高優先序代表性引文並清楚標註
            fallback_quotes = quotes_by_code.get(code.id, [])[:2]
            for fq in fallback_quotes:
                excerpt = fq.highlight_quote or fq.full_text[:80]
                anchor_parts.append(f"「{excerpt}」（{fq.segment_id}，{fq.source_label_zh}）")

        rule_parts: list[str] = []
        if code.inclusion.strip():
            rule_parts.append(f"【納入】{code.inclusion.strip()}")
        if code.exclusion.strip():
            rule_parts.append(f"【排除】{code.exclusion.strip()}")

        agenda_rows.append(
            MayringCodingAgendaRow(
                code_id=code.id,
                category_label=code_hierarchy_path(code, codes_by_id),
                definition=code.definition.strip(),
                anchor_examples="\n".join(anchor_parts),
                coding_rules="\n".join(rule_parts),
                segment_count=fr.segment_count,
                case_count=fr.document_count,
            )
        )

    return QCAMayringViewResult(
        doc_unit_label=doc_unit_label,
        case_code_matrix=matrix,
        agenda_rows=agenda_rows,
    )


# ── 3. 紮根理論（Charmaz）：代碼 → 類別歸併歷程時間軸 ──────────────────────────


class GTEvolutionEvent(BaseModel):
    """紮根理論代碼演變／歸併時間軸的單一事件。"""

    timestamp: datetime
    event_type: str
    event_label_zh: str
    code_ids: list[str] = Field(default_factory=list)
    summary: str
    reason: str = ""
    source: Literal["code_history", "decision_log"] = "code_history"


class GTCharmazViewResult(BaseModel):
    """建構主義紮根理論（gt_charmaz）專屬檢視資料。"""

    timeline: list[GTEvolutionEvent] = Field(default_factory=list)
    memo_summaries: list[dict[str, Any]] = Field(default_factory=list)

    def timeline_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "時間 (UTC)": ev.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    "演變類型": ev.event_label_zh,
                    "涉及代碼": "、".join(ev.code_ids),
                    "演變內容": ev.summary,
                    "研究者理由": ev.reason,
                    "紀錄來源": "代碼歷程" if ev.source == "code_history" else "決策紀錄",
                }
                for ev in self.timeline
            ]
        )

    def memos_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(self.memo_summaries)


_GT_ACTION_LABELS: dict[str, str] = {
    "created": "建立初始代碼",
    "merged": "代碼合併歸類",
    "renamed": "代碼改名（概念提煉）",
    "updated": "代碼修訂／層級調整",
    "split": "代碼拆分",
    "parent_changed": "設定上層範疇",
    "code_created": "建立初始代碼",
    "code_renamed": "代碼改名",
    "code_deleted": "刪除／併入代碼",
    "decision_point_resolved": "決策點歸併裁決",
}


def build_gt_charmaz_view(
    codebook: Codebook,
    decision_records: Sequence[DecisionRecord],
    *,
    memo_summaries: Sequence[dict[str, Any]] | None = None,
    project_name: str | None = None,
) -> GTCharmazViewResult:
    """從代碼歷程（code.history）與決策紀錄還原紮根理論的「代碼 → 類別」歸併歷程時間軸。"""
    events: list[GTEvolutionEvent] = []
    seen_keys: set[tuple[str, str, str]] = set()
    target_project = project_name or codebook.project_name

    # 1. 從代碼卡的 history 還原
    for code in codebook.codes:
        for h in code.history:
            changed_fields = {ch.field for ch in h.changes}
            if h.action == "merged":
                ev_type = "merged"
                ev_label = _GT_ACTION_LABELS["merged"]
            elif "parent_id" in changed_fields:
                ev_type = "parent_changed"
                ev_label = _GT_ACTION_LABELS["parent_changed"]
            elif h.action in _GT_ACTION_LABELS:
                ev_type = h.action
                ev_label = _GT_ACTION_LABELS[h.action]
            else:
                ev_type = h.action
                ev_label = h.action

            summaries = [ch.summary for ch in h.changes if ch.summary]
            summary_text = "；".join(summaries) if summaries else f"代碼「{code.name}」（{code.id}）{ev_label}"
            dedup_key = (h.timestamp.strftime("%Y-%m-%dT%H:%M"), code.id, ev_type)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            events.append(
                GTEvolutionEvent(
                    timestamp=h.timestamp,
                    event_type=ev_type,
                    event_label_zh=ev_label,
                    code_ids=[code.id],
                    summary=f"【{code.name}】{summary_text}",
                    reason=h.reason,
                    source="code_history",
                )
            )

    # 2. 從決策紀錄還原合併、上下層、拆分、刪除、改名、建立等事件
    relevant_actions = {
        "code_created",
        "code_renamed",
        "code_updated",
        "code_deleted",
        "decision_point_resolved",
    }
    for rec in decision_records:
        if rec.action not in relevant_actions:
            continue
        rec_proj = rec.content.get("project_name")
        if rec_proj and rec_proj != target_project:
            continue

        if rec.action == "decision_point_resolved":
            choice = str(rec.content.get("choice", ""))
            det_type = str(rec.content.get("detection_type", ""))
            cids = [str(x) for x in rec.content.get("code_ids", [])]
            if choice in ("合併", "改成上下層", "拆分", "併入其他代碼", "刪除"):
                ev_label = f"決策點：{choice}"
            else:
                ev_label = f"決策點裁決（{choice or det_type}）"
            summary = f"{ev_label}（涉及：{', '.join(cids) or '無'}）"
            dedup_key = (rec.timestamp.strftime("%Y-%m-%dT%H:%M"), ",".join(sorted(cids)), f"dp:{choice}")
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            events.append(
                GTEvolutionEvent(
                    timestamp=rec.timestamp,
                    event_type="decision_point_resolved",
                    event_label_zh=ev_label,
                    code_ids=cids,
                    summary=summary,
                    reason=rec.reason,
                    source="decision_log",
                )
            )
            continue

        cid = str(rec.content.get("code_id", ""))
        cname = str(rec.content.get("code_name", cid))
        changed_fields = set(rec.content.get("changed_fields", []))
        if rec.action == "code_updated" and "parent_id" not in changed_fields and "name" not in changed_fields:
            continue

        if "parent_id" in changed_fields:
            ev_type = "parent_changed"
            ev_label = _GT_ACTION_LABELS["parent_changed"]
        else:
            ev_type = rec.action
            ev_label = _GT_ACTION_LABELS.get(rec.action, rec.action)

        dedup_key = (rec.timestamp.strftime("%Y-%m-%dT%H:%M"), cid, ev_type.replace("code_", ""))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        changes = rec.content.get("changes", [])
        change_text = "；".join(str(c.get("summary", "")) for c in changes if isinstance(c, dict) and c.get("summary"))
        summary = f"【{cname}】{change_text}" if change_text else f"【{cname}】{ev_label}"
        events.append(
            GTEvolutionEvent(
                timestamp=rec.timestamp,
                event_type=ev_type,
                event_label_zh=ev_label,
                code_ids=[cid] if cid else [],
                summary=summary,
                reason=rec.reason,
                source="decision_log",
            )
        )

    events.sort(key=lambda e: e.timestamp)
    return GTCharmazViewResult(
        timeline=events,
        memo_summaries=list(memo_summaries or []),
    )
