"""中文與全形／半形字元正規化工具。

所有比對用正規化皆維持嚴格 1:1 字元長度對應，確保正規化後取得的
[start, end] offset 可以直接對應回原始字串，不發生位移。
"""

from __future__ import annotations

import re

# 1:1 字元轉換表：全形 ASCII（U+FF01..U+FF5E）、全形空白與常見連字號
_FULLWIDTH_TO_HALFWIDTH: dict[int, str] = {
    code: chr(code - 0xFEE0) for code in range(0xFF01, 0xFF5F)
}
_FULLWIDTH_TO_HALFWIDTH.update(
    {
        0x3000: " ",  # 全形空白
        0x2010: "-",  # hyphen
        0x2011: "-",  # non-breaking hyphen
        0x2012: "-",  # figure dash
        0x2013: "-",  # en dash
        0x2014: "-",  # em dash
        0x2212: "-",  # minus sign
        0xFE63: "-",  # small hyphen-minus
    }
)
_TRANS_TABLE = str.maketrans(_FULLWIDTH_TO_HALFWIDTH)


def normalize_for_matching(text: str) -> str:
    """將全形 ASCII、全形空白與各式連字號轉為半形，嚴格保持字元長度 1:1 不變。"""
    return text.translate(_TRANS_TABLE)


def canonicalize_term(term: str) -> str:
    """正規化使用者輸入的敏感詞（去除前後空白、全形轉半形）。"""
    return normalize_for_matching(term).strip()


def canonicalize_entity(text: str, category: str) -> str:
    """產生同一實體的標準鍵值，讓同一實體在不同寫法下可對應到一致的代號。"""
    norm = normalize_for_matching(text).strip()
    cat = category.upper()
    if cat in {"EMAIL", "HANDLE", "URL", "NATIONAL_ID"}:
        return norm.lower()
    if cat in {"PHONE_MOBILE", "PHONE_LANDLINE"}:
        return re.sub(r"[\s\-().（）#轉分機extEXT]+", "", norm)
    if cat == "DATE":
        return re.sub(r"\s+", "", norm)
    # 中文人名／機構／地名保留字元，英數轉小寫並壓縮空白
    return re.sub(r"\s+", " ", norm).lower()
