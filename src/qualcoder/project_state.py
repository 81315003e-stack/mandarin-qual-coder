"""跨關卡專案狀態管理（儲存於本機 `data/project_state.json`，供 M3 及後續關卡使用）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field


class Stage2Selection(BaseModel):
    """② 選定方法與理論關卡的確認快照。"""

    mode: Literal["guided", "expert"]
    method_card_id: str
    method_card_name: str
    framework_card_ids: list[str] = Field(default_factory=list)
    framework_card_names: list[str] = Field(default_factory=list)
    selection_reason: str
    questionnaire_answers: dict[str, Any] | None = None
    recommended_method_ids: list[str] = Field(default_factory=list)
    quality_gate_skipped_cards: list[dict[str, Any]] = Field(default_factory=list)
    confirmed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ProjectState(BaseModel):
    """專案跨關卡持久化狀態。"""

    schema_version: str = "0.2"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    last_document_id: str | None = None
    stage2_selection: Stage2Selection | None = None


def load_project_state(path: Path | str) -> ProjectState:
    """讀取專案狀態檔；若尚不存在則回傳空的初始 ProjectState。"""
    p = Path(path)
    if not p.exists():
        return ProjectState()
    raw = json.loads(p.read_text(encoding="utf-8"))
    return ProjectState.model_validate(raw)


def save_project_state(state: ProjectState, path: Path | str) -> Path:
    """儲存專案狀態至指定 JSON 路徑（自動建立父目錄並更新 updated_at）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    updated = state.model_copy(update={"updated_at": datetime.now(timezone.utc)})
    p.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
    return p
