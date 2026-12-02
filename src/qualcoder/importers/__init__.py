"""統一資料匯入介面，支援 docx、txt、srt、pdf、csv、json。"""

from __future__ import annotations

from pathlib import Path

from qualcoder.importers.interview import import_docx, import_srt, import_txt
from qualcoder.importers.pdf import import_pdf
from qualcoder.importers.social import import_csv, import_json
from qualcoder.models import DataType, Document, SourceFormat

SUPPORTED_EXTENSIONS: dict[str, SourceFormat] = {
    ".docx": SourceFormat.DOCX,
    ".txt": SourceFormat.TXT,
    ".srt": SourceFormat.SRT,
    ".csv": SourceFormat.CSV,
    ".json": SourceFormat.JSON,
    ".pdf": SourceFormat.PDF,
}


def import_bytes(
    data: bytes,
    filename: str,
    document_id: str | None = None,
    title: str | None = None,
    data_type_override: DataType | None = None,
) -> Document:
    """從原始位元組與檔名匯入文件並轉為標準化 Document。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"不支援的檔案格式：{ext}。目前支援：{', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    fmt = SUPPORTED_EXTENSIONS[ext]
    if fmt == SourceFormat.DOCX:
        doc = import_docx(data, source=filename, document_id=document_id, title=title)
    elif fmt == SourceFormat.TXT:
        doc = import_txt(
            data.decode("utf-8-sig"), source=filename, document_id=document_id, title=title
        )
    elif fmt == SourceFormat.SRT:
        doc = import_srt(
            data.decode("utf-8-sig"), source=filename, document_id=document_id, title=title
        )
    elif fmt == SourceFormat.CSV:
        doc = import_csv(data, source=filename, document_id=document_id, title=title)
    elif fmt == SourceFormat.PDF:
        doc = import_pdf(data, source=filename, document_id=document_id, title=title)
    elif fmt == SourceFormat.JSON:
        doc = import_json(data, source=filename, document_id=document_id, title=title)
    else:  # pragma: no cover
        raise ValueError(f"未處理的格式：{fmt}")

    if data_type_override is not None:
        doc.data_type = data_type_override
    return doc


def import_file(
    path: Path | str,
    document_id: str | None = None,
    title: str | None = None,
    data_type_override: DataType | None = None,
) -> Document:
    """從本機檔案路徑匯入文件並轉為標準化 Document。"""
    file_path = Path(path)
    return import_bytes(
        data=file_path.read_bytes(),
        filename=file_path.name,
        document_id=document_id,
        title=title,
        data_type_override=data_type_override,
    )


__all__ = [
    "SUPPORTED_EXTENSIONS",
    "import_bytes",
    "import_csv",
    "import_docx",
    "import_file",
    "import_json",
    "import_pdf",
    "import_srt",
    "import_txt",
]
