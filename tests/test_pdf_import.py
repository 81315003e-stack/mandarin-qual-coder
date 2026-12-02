"""PDF 匯入測試（fixture 為虛構內容）。"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from pypdf import PdfWriter

from qualcoder.importers import import_bytes, import_file
from qualcoder.importers.pdf import unwrap_lines
from qualcoder.models import SourceFormat

FIXTURES = Path(__file__).parent / "fixtures"


def test_unwrap_joins_hard_wrapped_cjk_lines() -> None:
    lines = [
        "研究題目：虛構題目",
        "一、第一階段",
        "這是一段很長的中文句子，在 PDF 裡被硬斷行成兩行，",
        "必須接回同一段落，而且不能遺失任何字。",
        "第二段開始的內容同樣很長很長，在這裡也會被斷行，",
        "最後以句號結束。",
    ]
    text = unwrap_lines(lines)
    paras = [p for p in text.split("\n\n") if p.strip()]
    assert paras[0] == "研究題目：虛構題目"
    assert paras[1] == "一、第一階段"
    assert "被硬斷行成兩行，必須接回同一段落" in paras[2]
    # 沒有遺失任何非空白字元
    assert "".join(text.split()) == "".join("".join(lines).split())


def test_import_pdf_fixture_keeps_all_text_and_paragraphs() -> None:
    doc = import_file(FIXTURES / "sample_summary.pdf")
    assert doc.source_format == SourceFormat.PDF
    texts = [s.text for s in doc.segments]
    assert any(t.startswith("一、第一階段") for t in texts)
    # 欄位標題不可被誤認為說話者
    assert all(s.speaker is None for s in doc.segments)
    # 被硬斷行的段落要完整接回
    joined = "".join(doc.raw_text.split())
    assert "結束後會一起吃晚餐" in joined
    assert any("X99小時候" in "".join(t.split()) and "留下不錯的印象" in t for t in texts)
    for s in doc.segments:
        assert doc.raw_text[s.char_start : s.char_end] == s.text


def test_scanned_pdf_without_text_layer_raises() -> None:
    w = PdfWriter()
    w.add_blank_page(width=595, height=842)
    buf = io.BytesIO()
    w.write(buf)
    with pytest.raises(ValueError, match="掃描檔"):
        import_bytes(buf.getvalue(), "scan.pdf")


def test_radical_lookalikes_are_normalized() -> None:
    from qualcoder.importers.pdf import fix_radical_lookalikes

    text, n = fix_radical_lookalikes("⼀個⼈的⽣活")  # U+2F00 U+2F08 U+2F63
    assert text == "一個人的生活"
    assert n == 3
    assert len(text) == len("⼀個⼈的⽣活")


def test_pdf_fixture_has_no_radical_lookalikes() -> None:
    doc = import_file(FIXTURES / "sample_summary.pdf")
    assert not any(0x2E80 <= ord(c) <= 0x2FDF for c in doc.raw_text)
    assert "一、第一階段" in doc.raw_text
