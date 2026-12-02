"""核心資料結構：文件（Document）與分析單位（Segment）。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class DataType(str, Enum):
    INTERVIEW = "interview"
    SOCIAL = "social"


class SourceFormat(str, Enum):
    DOCX = "docx"
    TXT = "txt"
    SRT = "srt"
    CSV = "csv"
    JSON = "json"
    PDF = "pdf"


class Segment(BaseModel):
    """單一分析單位（訪談說話輪次、字幕段落，或單篇社群貼文／留言）。"""

    segment_id: str
    document_id: str
    index: int
    text: str
    speaker: str | None = None
    source: str
    timestamp: str | None = None
    char_start: int
    char_end: int
    item_id: str | None = None
    parent_id: str | None = None
    thread_id: str | None = None
    segment_type: str = "turn"
    metadata: dict[str, Any] = Field(default_factory=dict)


class Document(BaseModel):
    """匯入後的標準化文件結構，保留完整原文與切分後的分析單位。"""

    document_id: str
    title: str
    source: str
    source_format: SourceFormat
    data_type: DataType
    raw_text: str
    segments: list[Segment] = Field(default_factory=list)
    imported_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    metadata: dict[str, Any] = Field(default_factory=dict)
