"""本機去識別化偵測規則（完全離線，不呼叫任何外部 API）。

涵蓋規則偵測（Email、台灣手機、台灣市話、台灣身分證字號、網址、@帳號、日期）
以及使用者提供的敏感名單（人名、機構、地名）。
所有比對皆於 1:1 正規化字串上進行，確保全形／半形與中文字元比對的 offset 精確無誤。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, Field

from qualcoder.normalize import canonicalize_term, normalize_for_matching


class EntityCategory(str, Enum):
    PERSON = "PERSON"
    ORG = "ORG"
    LOC = "LOC"
    EMAIL = "EMAIL"
    PHONE_MOBILE = "PHONE_MOBILE"
    PHONE_LANDLINE = "PHONE_LANDLINE"
    NATIONAL_ID = "NATIONAL_ID"
    URL = "URL"
    HANDLE = "HANDLE"
    DATE = "DATE"


CATEGORY_LABELS_ZH: dict[EntityCategory, str] = {
    EntityCategory.PERSON: "人名",
    EntityCategory.ORG: "機構",
    EntityCategory.LOC: "地名",
    EntityCategory.EMAIL: "Email",
    EntityCategory.PHONE_MOBILE: "手機",
    EntityCategory.PHONE_LANDLINE: "市話",
    EntityCategory.NATIONAL_ID: "身分證",
    EntityCategory.URL: "網址",
    EntityCategory.HANDLE: "帳號",
    EntityCategory.DATE: "日期",
}


# 類別優先權（同長度重疊時使用；數值越小優先權越高）
CATEGORY_PRIORITY: dict[EntityCategory, int] = {
    EntityCategory.EMAIL: 1,
    EntityCategory.URL: 2,
    EntityCategory.PERSON: 3,
    EntityCategory.ORG: 4,
    EntityCategory.LOC: 5,
    EntityCategory.NATIONAL_ID: 6,
    EntityCategory.PHONE_MOBILE: 7,
    EntityCategory.PHONE_LANDLINE: 8,
    EntityCategory.HANDLE: 9,
    EntityCategory.DATE: 10,
}


class UserEntityLists(BaseModel):
    """使用者自訂的敏感詞名單（人名、機構、地名）。"""

    persons: list[str] = Field(default_factory=list)
    organizations: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)

    @classmethod
    def from_text_inputs(
        cls,
        persons_text: str = "",
        organizations_text: str = "",
        locations_text: str = "",
    ) -> "UserEntityLists":
        """將換行、逗號或頓號分隔的輸入轉為清理後的名單。"""

        def parse_list(raw: str) -> list[str]:
            parts = re.split(r"[\n,，、;；]+", raw)
            seen: set[str] = set()
            result: list[str] = []
            for part in parts:
                cleaned = part.strip()
                key = canonicalize_term(cleaned)
                if cleaned and key not in seen:
                    seen.add(key)
                    result.append(cleaned)
            return result

        return cls(
            persons=parse_list(persons_text),
            organizations=parse_list(organizations_text),
            locations=parse_list(locations_text),
        )


@dataclass(frozen=True)
class RawMatch:
    start: int
    end: int
    category: EntityCategory
    source: str  # "rule" | "user_list"
    rule_name: str


# 1. Email
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])"
)

# 2. 網址（支援 http/https/www，遇到中文標點或空白停止）
_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'「」『』【】（）()\[\]，。、；！？]+"
)

# 3. 台灣身分證字號／居留證（1 英文字母 + [1289] + 8 數字）
_NATIONAL_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z][1289]\d{8}(?![A-Za-z0-9])"
)

# 4. 台灣手機（09XX-XXX-XXX / 09XXXXXXXX / +886-9XX-XXX-XXX）
_TW_MOBILE_RE = re.compile(
    r"(?<!\d)(?:\+?886[\s-]?9\d{2}[\s-]?\d{3}[\s-]?\d{3}|09\d{2}(?:[\s-]?\d{3}[\s-]?\d{3}|[\s-]?\d{6}))(?!\d)"
)

# 5. 台灣市話（含常見區碼與可選分機）
_TW_AREA = r"(?:2|3|37|4|49|5|6|7|8|82|826|836|89)"
_TW_LANDLINE_RE = re.compile(
    rf"(?<!\d)(?:"
    rf"\(\s*0{_TW_AREA}\s*\)\s*\d{{3,4}}[\s-]?\d{{3,4}}"
    rf"|(?:(?:\+?886[\s-]?{_TW_AREA})|0{_TW_AREA})-\d{{3,4}}[\s-]?\d{{3,4}}"
    rf")(?:\s*(?:#|轉|分機|ext\.?)\s*\d{{1,6}})?(?!\d)",
    re.IGNORECASE,
)

# 6. @帳號（避免誤抓 email 的 @domain）
_HANDLE_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_][A-Za-z0-9_.-]{0,28}[A-Za-z0-9_](?![A-Za-z0-9_])"
)

# 7. 日期（西元 YYYY/MM/DD、YYYY-MM-DD、YYYY年M月D日、民國YYY年M月D日、M月D日）
_DATE_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?:19|20)\d{2}[/\-.](?:1[0-2]|0?[1-9])[/\-.](?:3[01]|[12]\d|0?[1-9])"
    r"|(?:19|20)\d{2}\s*年\s*(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:3[01]|[12]\d|0?[1-9])\s*[日號])?"
    r"|民國\s*\d{2,3}\s*年\s*(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:3[01]|[12]\d|0?[1-9])\s*[日號])?"
    r"|(?:1[0-4]\d|[5-9]\d)\s*年\s*(?:1[0-2]|0?[1-9])\s*月\s*(?:3[01]|[12]\d|0?[1-9])\s*[日號]"
    r"|(?:1[0-4]\d|[5-9]\d)/(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])"
    r"|(?:1[0-2]|0?[1-9])\s*月\s*(?:3[01]|[12]\d|0?[1-9])\s*[日號]"
    r")(?!\d)"
)

_BUILTIN_RULES: tuple[tuple[str, EntityCategory, re.Pattern[str]], ...] = (
    ("email", EntityCategory.EMAIL, _EMAIL_RE),
    ("url", EntityCategory.URL, _URL_RE),
    ("national_id_tw", EntityCategory.NATIONAL_ID, _NATIONAL_ID_RE),
    ("phone_mobile_tw", EntityCategory.PHONE_MOBILE, _TW_MOBILE_RE),
    ("phone_landline_tw", EntityCategory.PHONE_LANDLINE, _TW_LANDLINE_RE),
    ("handle", EntityCategory.HANDLE, _HANDLE_RE),
    ("date", EntityCategory.DATE, _DATE_RE),
)

_URL_TRAILING_TRIM = ".,;:!?"


def _is_pure_ascii_alnum(term: str) -> bool:
    return bool(term) and all(ord(ch) < 128 for ch in term) and any(ch.isalnum() for ch in term)


def detect_rule_matches(
    text: str,
    enabled_categories: set[EntityCategory] | None = None,
) -> list[RawMatch]:
    """以本機正規表達式規則偵測候選敏感資訊。"""
    norm_text = normalize_for_matching(text)
    matches: list[RawMatch] = []

    for rule_name, category, pattern in _BUILTIN_RULES:
        if enabled_categories is not None and category not in enabled_categories:
            continue
        for m in pattern.finditer(norm_text):
            start, end = m.start(), m.end()
            if category == EntityCategory.URL:
                while end > start and norm_text[end - 1] in _URL_TRAILING_TRIM:
                    end -= 1
            if end > start:
                matches.append(
                    RawMatch(
                        start=start,
                        end=end,
                        category=category,
                        source="rule",
                        rule_name=rule_name,
                    )
                )

    return matches


def detect_user_list_matches(
    text: str,
    user_lists: UserEntityLists | None,
) -> list[RawMatch]:
    """依使用者提供的人名／機構／地名清單進行中文字元比對（處理全形半形）。"""
    if user_lists is None:
        return []

    norm_text = normalize_for_matching(text)
    entries: list[tuple[str, EntityCategory, str]] = []

    for term in user_lists.persons:
        cleaned = canonicalize_term(term)
        if cleaned:
            entries.append((cleaned, EntityCategory.PERSON, "user_list_person"))
    for term in user_lists.organizations:
        cleaned = canonicalize_term(term)
        if cleaned:
            entries.append((cleaned, EntityCategory.ORG, "user_list_org"))
    for term in user_lists.locations:
        cleaned = canonicalize_term(term)
        if cleaned:
            entries.append((cleaned, EntityCategory.LOC, "user_list_loc"))

    # 長詞優先，降低短詞搶佔長詞（例如「國立台灣大學」vs「台灣」）的衝突
    entries.sort(key=lambda item: (-len(item[0]), CATEGORY_PRIORITY[item[1]]))

    matches: list[RawMatch] = []
    for norm_term, category, rule_name in entries:
        escaped = re.escape(norm_term)
        if _is_pure_ascii_alnum(norm_term):
            pattern = re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.IGNORECASE)
        else:
            # 中文無詞邊界，直接以字元比對
            pattern = re.compile(escaped, re.IGNORECASE)

        for m in pattern.finditer(norm_text):
            matches.append(
                RawMatch(
                    start=m.start(),
                    end=m.end(),
                    category=category,
                    source="user_list",
                    rule_name=rule_name,
                )
            )

    return matches


def resolve_overlaps(raw_matches: list[RawMatch]) -> list[RawMatch]:
    """解決重疊命中：較長片段優先，同長度依使用者名單與類別優先權排序。"""
    sorted_matches = sorted(
        raw_matches,
        key=lambda m: (
            -(m.end - m.start),
            0 if m.source == "user_list" else 1,
            CATEGORY_PRIORITY[m.category],
            m.start,
        ),
    )

    accepted: list[RawMatch] = []
    for cand in sorted_matches:
        overlaps = any(not (cand.end <= ex.start or cand.start >= ex.end) for ex in accepted)
        if not overlaps:
            accepted.append(cand)

    accepted.sort(key=lambda m: (m.start, m.end))
    return accepted
