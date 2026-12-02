"""本機去識別化測試：規則偵測、使用者名單、全形半形、逐筆審核與還原對照。"""

from __future__ import annotations

from pathlib import Path

from qualcoder.config import get_default_paths
from qualcoder.deidentify import (
    CandidateStatus,
    EntityCategory,
    UserEntityLists,
    apply_redactions,
    generate_candidates,
    load_deidentified_document,
    load_mapping_table,
    restore_document,
    restore_text,
    save_deidentification_outputs,
)
from qualcoder.importers import import_file, import_txt

FIXTURES = Path(__file__).parent / "fixtures"


def _default_user_lists() -> UserEntityLists:
    return UserEntityLists(
        persons=["林小海", "陳美月"],
        organizations=["青峰社區大學", "松原資訊"],
        locations=["海濱區"],
    )


def test_detect_all_rule_categories_and_user_lists_on_interview() -> None:
    doc = import_file(FIXTURES / "sample_interview.txt")
    candidates = generate_candidates(doc, user_lists=_default_user_lists(), include_speaker=True)

    categories_found = {c.category for c in candidates}
    expected_categories = {
        EntityCategory.EMAIL,
        EntityCategory.PHONE_MOBILE,
        EntityCategory.PHONE_LANDLINE,
        EntityCategory.NATIONAL_ID,
        EntityCategory.URL,
        EntityCategory.HANDLE,
        EntityCategory.DATE,
        EntityCategory.PERSON,
        EntityCategory.ORG,
        EntityCategory.LOC,
    }
    assert expected_categories.issubset(categories_found)

    # 驗證 email 裡的 @example.test 不會被重複誤判為 HANDLE
    handle_texts = [c.original_text for c in candidates if c.category == EntityCategory.HANDLE]
    assert handle_texts == ["@ocean_lin99"]

    # 驗證半形手機與全形手機對應到同一個建議代號
    mobile_cands = [c for c in candidates if c.category == EntityCategory.PHONE_MOBILE]
    assert len(mobile_cands) == 2
    assert {c.original_text for c in mobile_cands} == {"0912-345-678", "０９１２－３４５－６７８"}
    assert mobile_cands[0].suggested_replacement == mobile_cands[1].suggested_replacement

    # 驗證全形身分證字號成功偵測
    id_cands = [c for c in candidates if c.category == EntityCategory.NATIONAL_ID]
    assert [c.original_text for c in id_cands] == ["Ａ１２３４５６７８９"]

    # 驗證市話（含括號區碼與分機）
    landline_texts = {c.original_text for c in candidates if c.category == EntityCategory.PHONE_LANDLINE}
    assert landline_texts == {"(02) 2345-6789", "03-5712121#204"}

    # 驗證西元與民國日期皆被偵測
    date_texts = {c.original_text for c in candidates if c.category == EntityCategory.DATE}
    assert "2025/03/15" in date_texts
    assert "民國114年3月15日" in date_texts

    # 驗證說話者欄位的人名也有被偵測並與內文同一人名共用代號
    lin_cands = [c for c in candidates if c.original_text == "林小海"]
    assert any(c.field == "speaker" for c in lin_cands)
    assert any(c.field == "text" for c in lin_cands)
    assert len({c.suggested_replacement for c in lin_cands}) == 1


def test_detect_chinese_character_matching_and_longer_term_priority() -> None:
    doc = import_txt(
        "受訪者：我以前在青峰社區大學和青峰工作坊上課，帳號是＠ｏｃｅａｎ＿ｌｉｎ９９。",
        source="overlap.txt",
    )
    user_lists = UserEntityLists(organizations=["青峰", "青峰社區大學"])
    candidates = generate_candidates(doc, user_lists=user_lists, include_speaker=False)

    org_texts = [c.original_text for c in candidates if c.category == EntityCategory.ORG]
    # 「青峰社區大學」應以長詞優先整段命中，而非只命中「青峰」
    assert org_texts == ["青峰社區大學", "青峰"]

    handle_texts = [c.original_text for c in candidates if c.category == EntityCategory.HANDLE]
    assert handle_texts == ["＠ｏｃｅａｎ＿ｌｉｎ９９"]


def test_detect_social_handles_fullwidth_consistency() -> None:
    doc = import_file(FIXTURES / "sample_social.csv")
    candidates = generate_candidates(doc, user_lists=_default_user_lists(), include_speaker=True)

    ocean_handles = [
        c
        for c in candidates
        if c.category == EntityCategory.HANDLE
        and c.normalized_text.lower() == "@ocean_lin99"
    ]
    # 同時出現在 speaker（半形）與留言內文（全形）
    assert len(ocean_handles) == 2
    assert ocean_handles[0].suggested_replacement == ocean_handles[1].suggested_replacement

    # 確認網址未吃進中文句號
    url_cands = [c for c in candidates if c.category == EntityCategory.URL]
    assert [c.original_text for c in url_cands] == ["https://forum.example.test/c/99"]


def test_accept_modify_reject_apply_save_and_exact_restore(tmp_path: Path) -> None:
    doc = import_file(FIXTURES / "sample_interview.txt")
    candidates = generate_candidates(doc, user_lists=_default_user_lists(), include_speaker=True)

    reviewed = []
    for cand in candidates:
        if cand.category == EntityCategory.DATE:
            # 拒絕替換日期，保留原貌
            reviewed.append(
                cand.model_copy(
                    update={"status": CandidateStatus.REJECTED, "reason": "研究需要保留時間脈絡"}
                )
            )
        elif cand.original_text == "青峰社區大學":
            # 修改建議代號為自訂標籤
            reviewed.append(
                cand.model_copy(
                    update={
                        "status": CandidateStatus.MODIFIED,
                        "replacement": "[北部某社區大學]",
                        "reason": "保留機構屬性描述",
                    }
                )
            )
        else:
            reviewed.append(cand.model_copy(update={"status": CandidateStatus.ACCEPTED}))

    result = apply_redactions(doc, reviewed)
    deid_doc = result.deidentified_document
    mapping = result.mapping_table

    assert result.pending_count == 0
    assert result.rejected_count == 2  # 兩筆日期被拒絕
    assert result.applied_count == len(candidates) - 2

    # 確認被拒絕的日期仍留在去識別化文本中
    assert "2025/03/15" in deid_doc.raw_text
    assert "民國114年3月15日" in deid_doc.raw_text

    # 確認修改後的自訂替換文字有套用
    assert "[北部某社區大學]" in deid_doc.raw_text
    assert "青峰社區大學" not in deid_doc.raw_text

    # 確認接受的個資全部移除
    for leaked in [
        "林小海",
        "陳美月",
        "海濱區",
        "xiaohai.lin@example.test",
        "0912-345-678",
        "０９１２－３４５－６７８",
        "(02) 2345-6789",
        "03-5712121#204",
        "Ａ１２３４５６７８９",
        "https://notes.example.test/post/101",
        "@ocean_lin99",
    ]:
        assert leaked not in deid_doc.raw_text
        for seg in deid_doc.segments:
            assert leaked not in seg.text
            if seg.speaker:
                assert leaked not in seg.speaker

    # 去識別化後每個 segment 的 offset 仍應精確對齊 deid_doc.raw_text
    for seg in deid_doc.segments:
        assert deid_doc.raw_text[seg.char_start : seg.char_end] == seg.text

    # 儲存至本機（data/private 與 data/processed）並重新讀取驗證
    paths = get_default_paths(tmp_path)
    saved = save_deidentification_outputs(result, paths)
    assert saved["mapping_path"].parent == paths.private_dir
    assert saved["mapping_path"].name.endswith(".mapping.json")
    assert saved["document_json_path"].parent == paths.processed_dir
    assert saved["document_txt_path"].parent == paths.processed_dir

    loaded_doc = load_deidentified_document(saved["document_json_path"])
    loaded_mapping = load_mapping_table(saved["mapping_path"])

    # 精確還原驗證：包含全形／半形差異都應 100% 還原回原文
    restored_doc = restore_document(loaded_doc, loaded_mapping)
    assert restored_doc.raw_text == doc.raw_text
    assert len(restored_doc.segments) == len(doc.segments)
    for orig_seg, rest_seg in zip(doc.segments, restored_doc.segments):
        assert rest_seg.text == orig_seg.text
        assert rest_seg.speaker == orig_seg.speaker
        assert rest_seg.char_start == orig_seg.char_start
        assert rest_seg.char_end == orig_seg.char_end


def test_restore_text_helper() -> None:
    doc = import_txt(
        "訪談員：請聯絡陳美月，信箱 moon.chen@example.test。",
        source="simple.txt",
    )
    cands = generate_candidates(
        doc,
        user_lists=UserEntityLists(persons=["陳美月"]),
        include_speaker=False,
    )
    accepted = [c.model_copy(update={"status": CandidateStatus.ACCEPTED}) for c in cands]
    result = apply_redactions(doc, accepted)

    deid_sentence = result.deidentified_document.segments[0].text
    assert "陳美月" not in deid_sentence
    assert "moon.chen@example.test" not in deid_sentence
    assert restore_text(deid_sentence, result.mapping_table) == doc.segments[0].text


def test_end_to_end_deidentify_and_restore_across_all_formats() -> None:
    """驗證 docx、srt、csv、json 皆能正確去識別化並 100% 精確還原。"""
    fixture_files = [
        "sample_interview.docx",
        "sample_interview.srt",
        "sample_social.csv",
        "sample_social.json",
    ]
    user_lists = _default_user_lists()

    for filename in fixture_files:
        doc = import_file(FIXTURES / filename)
        cands = generate_candidates(doc, user_lists=user_lists, include_speaker=True)
        assert cands, f"{filename} 應至少偵測到一筆候選項目"

        accepted = [c.model_copy(update={"status": CandidateStatus.ACCEPTED}) for c in cands]
        result = apply_redactions(doc, accepted)
        deid_doc = result.deidentified_document

        # 去識別化後 offset 仍與 raw_text 一致
        for seg in deid_doc.segments:
            assert deid_doc.raw_text[seg.char_start : seg.char_end] == seg.text

        # 還原後與原文件完全一致
        restored = restore_document(deid_doc, result.mapping_table)
        assert restored.raw_text == doc.raw_text
        assert [s.text for s in restored.segments] == [s.text for s in doc.segments]
        assert [s.speaker for s in restored.segments] == [s.speaker for s in doc.segments]
        assert [(s.char_start, s.char_end) for s in restored.segments] == [
            (s.char_start, s.char_end) for s in doc.segments
        ]

