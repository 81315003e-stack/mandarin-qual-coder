"""PDF 匯入（文字型 PDF）。

PDF 內的中文會在每行行尾被硬斷行，直接切段會把一句話切成好幾段。
這裡先依行尾標點、標題樣式與行長，把被硬斷的行接回段落，再交給 txt 匯入器切分。
使用 pypdf（BSD 授權），與本專案 MIT 授權相容。掃描型 PDF（沒有文字層）會直接報錯，不會靜默產出空白。
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path
import unicodedata

from qualcoder.importers.interview import import_txt
from qualcoder.models import Document, SourceFormat

_END_PUNCT = tuple("。！？!?」』）)：:；;")
_HEADING = re.compile(r"^\s*([一二三四五六七八九十]+、|[（(][一二三四五六七八九十\d]+[）)]|\d+[\.、]\s|第[一二三四五六七八九十\d]+[章節部分])")
_FIELD = re.compile(r"^[^，。：:]{2,8}[：:]")
_CJK = re.compile(r"[㐀-鿿豈-﫿　-〿＀-￯]")


def fix_radical_lookalikes(text: str) -> tuple[str, int]:
    """把康熙部首／CJK 部首補充／相容表意字轉回標準漢字（一對一，不改變字串長度）。

    許多 PDF（例如用蘋方、標楷體輸出）會把「一、人、生、目」等字存成外觀相同的部首字元
    （如 U+2F00 ⼀），肉眼看不出差異，但搜尋與 regex 會比對失敗。
    """
    out = []
    fixed = 0
    for ch in text:
        o = ord(ch)
        if 0x2E80 <= o <= 0x2FDF or 0xF900 <= o <= 0xFAFF:
            n = unicodedata.normalize("NFKC", ch)
            if len(n) == 1 and n != ch:
                out.append(n)
                fixed += 1
                continue
        out.append(ch)
    return "".join(out), fixed


def extract_pdf_lines(data: bytes) -> list[str]:
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    reader = PdfReader(io.BytesIO(data))
    lines: list[str] = []
    for page in reader.pages:
        text, _ = fix_radical_lookalikes(page.extract_text() or "")
        lines.extend(ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    return lines


def _join(a: str, b: str) -> str:
    # 中文接中文不加空白；英數接英數補一個空白
    if a and b and not _CJK.match(a[-1]) and not _CJK.match(b[0]) and a[-1].isalnum() and b[0].isalnum():
        return a + " " + b
    return a + b


def unwrap_lines(lines: list[str]) -> str:
    """把 PDF 硬斷行接回段落，段落之間以空行分隔。"""
    content = [ln.strip() for ln in lines if ln.strip()]
    if not content:
        return ""
    # 以第 80 百分位的行長當作「滿行」寬度；用中位數在段落多為短行時會失準
    lengths = sorted(len(ln) for ln in content)
    full_len = lengths[min(len(lengths) - 1, int(len(lengths) * 0.8))]
    paragraphs: list[str] = []
    buf = ""
    for ln in content:
        if _HEADING.match(ln) or (_FIELD.match(ln) and len(ln) < full_len * 0.9 and not buf):
            if buf:
                paragraphs.append(buf)
            paragraphs.append(ln)
            buf = ""
            continue
        buf = _join(buf, ln) if buf else ln
        short_line = len(ln) < full_len * 0.6
        if ln.endswith(_END_PUNCT) and (short_line or ln.endswith(("。", "！", "？", "!", "?", "：", ":"))):
            # 行尾是句末標點：若是短行或句號類，視為段落結束
            if short_line or len(ln) < full_len * 0.9:
                paragraphs.append(buf)
                buf = ""
        elif short_line:
            paragraphs.append(buf)
            buf = ""
    if buf:
        paragraphs.append(buf)
    return "\n\n".join(paragraphs) + "\n"


def import_pdf(
    data: bytes,
    source: str,
    document_id: str | None = None,
    title: str | None = None,
) -> Document:
    lines = extract_pdf_lines(data)
    text = unwrap_lines(lines)
    if len(text.strip()) < 20:
        raise ValueError(
            "這個 PDF 抽不出文字，可能是掃描檔（圖片）。請先用 OCR 轉成文字，或改上傳 docx/txt。"
        )
    doc = import_txt(text, source=source, document_id=document_id, title=title or Path(source).stem)
    doc.source_format = SourceFormat.PDF
    return doc
