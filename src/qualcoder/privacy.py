"""私人筆記區段處理模組（M7）。

核心隱私規則（SPEC §7，2026-12-02）：
- 備忘錄、研究日誌，以及代碼卡定義／納入／排除條件等研究者撰寫欄位中，
  標記 `#####`（或全形 `＃＃＃＃＃`，5 個以上連續 `#`/`＃`）之後的文字皆為「私人筆記」。
- 私人筆記永遠不會送給 AI、不出現在任何 AI 請求 payload、除錯紀錄（llm_debug）或用量紀錄中。
- 匯出備忘錄與研究日誌時預設不含私人筆記（需研究者主動勾選才含）；審計軌跡報告永遠不含私人筆記。
"""

from __future__ import annotations

import html
import re

PRIVATE_SECTION_MARKER = "#####"
PRIVATE_SECTION_HINT = "在 ##### 之後寫的內容是私人筆記，AI 永遠看不到"
PRIVATE_SECTION_CODE_FIELD_HINT = (
    "此欄位會作為判斷依據提供給 AI；若寫入 #####（或全形 ＃＃＃＃＃），其後內容視為私人筆記，AI 永遠看不到。"
)

# 匹配 5 個以上連續半形 '#' 或全形 '＃'（不會誤判 Markdown 一至四級標題 #, ##, ###, ####）
_PRIVATE_MARKER_RE = re.compile(r"[#＃]{5,}")


def split_private_section(text: str | None) -> tuple[str, str]:
    """將文字依第一個 `#####`（或全形 `＃＃＃＃＃`）拆分為 `(ai_visible, private)`。

    邊界行為：
    - None 或空字串：回傳 `("", "")`。
    - 沒有標記（包含 1~4 個 `#` 的一般標題）：回傳 `(text, "")`。
    - 標記在開頭：回傳 `("", 標記後文字)`。
    - 多個標記：自第一個標記起之後的所有文字皆歸為 `private`，確保 `ai_visible` 絕不含任何私人段落。
    - 全形 `＃＃＃＃＃` 或半全形混用（共 5 個以上）一律視為標記。
    """
    if not text:
        return "", ""

    match = _PRIVATE_MARKER_RE.search(text)
    if match is None:
        return text, ""

    ai_visible = text[: match.start()].rstrip()
    private_part = text[match.end() :].lstrip("\r\n").strip()
    return ai_visible, private_part


def strip_private_section(text: str | None) -> str:
    """僅回傳 AI 可見／公開區段，徹底移除 `#####` 之後的私人筆記。"""
    ai_visible, _ = split_private_section(text)
    return ai_visible


def has_private_section(text: str | None) -> bool:
    """檢查文字是否包含私人筆記分隔標記（`#####` 或全形 `＃＃＃＃＃`）。"""
    if not text:
        return False
    return _PRIVATE_MARKER_RE.search(text) is not None


def format_text_for_export(text: str | None, *, include_private: bool = False) -> str:
    """依匯出選項決定是否包含私人筆記區段。"""
    ai_visible, private_part = split_private_section(text)
    if not include_private:
        return ai_visible
    if not private_part:
        return ai_visible
    if not ai_visible:
        return f"【私人筆記】\n{private_part}"
    return f"{ai_visible}\n\n-----\n【私人筆記】\n{private_part}"


def render_private_preview_html(text: str | None) -> tuple[str, str]:
    """回傳安全跳脫的 `(ai_visible_html, private_html)`，供 Streamlit 預覽（私人段灰底呈現）。"""
    ai_visible, private_part = split_private_section(text)
    visible_html = html.escape(ai_visible).replace("\n", "<br>") if ai_visible else ""
    private_html = html.escape(private_part).replace("\n", "<br>") if private_part else ""
    return visible_html, private_html
