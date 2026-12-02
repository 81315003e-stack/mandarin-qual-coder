"""資料匯入器測試（docx、txt、srt、csv、json）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from qualcoder.importers import import_bytes, import_csv, import_file, import_txt
from qualcoder.models import DataType, SourceFormat

FIXTURES = Path(__file__).parent / "fixtures"


def _assert_segment_offsets_exact(doc) -> None:
    assert doc.segments, "匯入後至少應包含一個分析單位（Segment）"
    for seg in doc.segments:
        assert 0 <= seg.char_start < seg.char_end <= len(doc.raw_text)
        assert doc.raw_text[seg.char_start : seg.char_end] == seg.text


def test_import_interview_txt_turns_and_offsets() -> None:
    doc = import_file(FIXTURES / "sample_interview.txt")
    assert doc.data_type == DataType.INTERVIEW
    assert doc.source_format == SourceFormat.TXT
    assert doc.source == "sample_interview.txt"
    _assert_segment_offsets_exact(doc)

    # 應依說話輪次切分為 6 段（含多行續接同一說話者）
    assert len(doc.segments) == 6
    assert [s.speaker for s in doc.segments] == [
        "訪談員",
        "林小海",
        "訪談員",
        "林小海",
        "訪談員",
        "林小海",
    ]
    assert doc.segments[0].timestamp == "00:00:12"
    assert doc.segments[1].timestamp == "00:00:25"
    # 多行續接應合併在同一說話輪次中
    assert "理所當然的事" in doc.segments[1].text
    assert "(02) 2345-6789" in doc.segments[3].text
    assert doc.segments[4].timestamp == "00:02:10"


def test_import_interview_docx_turns_and_offsets() -> None:
    doc = import_file(FIXTURES / "sample_interview.docx")
    assert doc.data_type == DataType.INTERVIEW
    assert doc.source_format == SourceFormat.DOCX
    _assert_segment_offsets_exact(doc)

    assert len(doc.segments) == 3
    assert [s.speaker for s in doc.segments] == ["訪談員", "林小海", "訪談員"]
    assert doc.segments[0].timestamp == "00:00:10"
    assert doc.segments[1].timestamp == "00:00:22"
    assert "陳美月也會參加" in doc.segments[1].text
    assert doc.segments[1].metadata["paragraph_indices"] == [1, 2]


def test_import_interview_srt_timestamps_and_speakers() -> None:
    doc = import_file(FIXTURES / "sample_interview.srt")
    assert doc.data_type == DataType.INTERVIEW
    assert doc.source_format == SourceFormat.SRT
    _assert_segment_offsets_exact(doc)

    assert len(doc.segments) == 3
    assert doc.segments[0].speaker == "訪談員"
    assert doc.segments[0].timestamp == "00:00:01,000 --> 00:00:05,500"
    assert doc.segments[1].speaker == "陳美月"
    assert doc.segments[1].timestamp == "00:00:06,000 --> 00:00:12,200"
    assert doc.segments[2].speaker == "陳美月"
    assert "moon.chen@example.test" in doc.segments[2].text


def test_import_social_csv_preserves_thread_and_parent_id() -> None:
    doc = import_file(FIXTURES / "sample_social.csv")
    assert doc.data_type == DataType.SOCIAL
    assert doc.source_format == SourceFormat.CSV
    _assert_segment_offsets_exact(doc)

    assert len(doc.segments) == 4
    p100, c101, c102, p200 = doc.segments

    assert p100.item_id == "p100"
    assert p100.parent_id is None
    assert p100.thread_id == "p100"
    assert p100.segment_type == "post"
    assert p100.speaker == "@ocean_lin99"
    assert p100.source == "模擬論壇"

    assert c101.item_id == "c101"
    assert c101.parent_id == "p100"
    assert c101.thread_id == "p100"
    assert c101.segment_type == "comment"

    assert c102.item_id == "c102"
    assert c102.parent_id == "c101"
    assert c102.thread_id == "p100"
    assert c102.segment_type == "comment"

    assert p200.item_id == "p200"
    assert p200.parent_id is None
    assert p200.thread_id == "p200"


def test_import_social_json_nested_thread_flattening() -> None:
    doc = import_file(FIXTURES / "sample_social.json")
    assert doc.data_type == DataType.SOCIAL
    assert doc.source_format == SourceFormat.JSON
    _assert_segment_offsets_exact(doc)

    assert len(doc.segments) == 3
    post, c1, r1 = doc.segments
    assert post.item_id == "t1_post"
    assert post.parent_id is None
    assert post.thread_id == "t1_post"
    assert post.segment_type == "post"

    assert c1.item_id == "t1_c1"
    assert c1.parent_id == "t1_post"
    assert c1.thread_id == "t1_post"
    assert c1.segment_type == "comment"

    assert r1.item_id == "t1_c1_r1"
    assert r1.parent_id == "t1_c1"
    assert r1.thread_id == "t1_post"
    assert r1.segment_type == "comment"


def test_import_social_csv_infers_thread_id_when_missing() -> None:
    csv_text = (
        "id,parent_id,author,text\n"
        "a1,,@u1,根貼文內容\n"
        "a2,a1,@u2,第一層回覆\n"
        "a3,a2,@u3,第二層回覆\n"
    )
    doc = import_csv(csv_text, source="thread_test.csv")
    _assert_segment_offsets_exact(doc)
    assert [s.thread_id for s in doc.segments] == ["a1", "a1", "a1"]
    assert [s.parent_id for s in doc.segments] == [None, "a1", "a2"]


def test_import_txt_without_speakers_falls_back_to_paragraphs() -> None:
    text = "第一段純文字內容。\n同一段第二行。\n\n第二段獨立段落。"
    doc = import_txt(text, source="plain.txt")
    _assert_segment_offsets_exact(doc)
    assert len(doc.segments) == 2
    assert all(s.speaker is None for s in doc.segments)
    assert all(s.segment_type == "paragraph" for s in doc.segments)


def test_import_unsupported_extension_raises() -> None:
    with pytest.raises(ValueError, match="不支援的檔案格式"):
        import_bytes(b"hello", "notes.xlsx")
