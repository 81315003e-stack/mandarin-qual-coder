"""卡片的匯出、匯入，以及「升級成內建卡」。

- 匯出：任何卡片（內建或自訂）都可以下載成單一 `.yaml` 檔，方便分享給別人。
- 匯入：上傳別人給的 `.yaml`，驗證格式後存成本機自訂卡（`data/cards/`，不會被 git 追蹤）。
- 升級成內建卡：把審閱過的自訂卡移到 `src/qualcoder/cards/builtin/`，之後會跟著程式碼一起
  存版本、一起公開。原本的自訂檔改名保留成備份（`.yaml.promoted`），不會直接刪除。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import ValidationError

from qualcoder.cards.loader import CardLoadError, CardRepository, _dump_card_yaml
from qualcoder.cards.schemas import (
    FrameworkCard,
    MethodCard,
    QualityCheckResult,
    evaluate_card_quality,
)

CardKind = Literal["method", "framework"]

MAX_CARD_FILE_BYTES = 200_000

# 這些是本機追蹤用欄位，分享出去時不帶，匯入端會自行設定
_LOCAL_ONLY_FIELDS = ("source_type",)


def card_kind(card: MethodCard | FrameworkCard) -> CardKind:
    return "method" if isinstance(card, MethodCard) else "framework"


def export_card_yaml(card: MethodCard | FrameworkCard) -> tuple[str, str]:
    """回傳 (建議檔名, YAML 文字)。檔頭註明卡片類型，方便人讀。"""
    payload = yaml.safe_load(_dump_card_yaml(card)) or {}
    for key in _LOCAL_ONLY_FIELDS:
        payload.pop(key, None)
    kind_label = "方法論卡（method）" if card_kind(card) == "method" else "理論框架卡（framework）"
    header = f"# qual-coder 卡片檔｜類型：{kind_label}\n# card_kind: {card_kind(card)}\n"
    body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return f"{card.id}.yaml", header + body


def parse_card_yaml(data: bytes | str) -> MethodCard | FrameworkCard:
    """解析上傳的卡片檔並驗證格式。自動判斷是方法論卡還是理論框架卡。"""
    raw_bytes = data.encode("utf-8") if isinstance(data, str) else data
    if len(raw_bytes) > MAX_CARD_FILE_BYTES:
        raise CardLoadError("卡片檔太大（超過 200 KB），請確認上傳的是卡片 YAML 檔。")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CardLoadError("卡片檔不是 UTF-8 文字檔。") from exc
    try:
        payload = yaml.safe_load(text)  # safe_load：不執行檔案裡的任何程式碼
    except yaml.YAMLError as exc:
        raise CardLoadError(f"YAML 格式錯誤：{exc}") from exc
    if not isinstance(payload, dict):
        raise CardLoadError("卡片檔的最外層必須是欄位對應表（例如 id: ...、name: ...）。")

    for key in _LOCAL_ONLY_FIELDS:
        payload.pop(key, None)

    if "stages" in payload:
        model, label = MethodCard, "方法論卡"
    elif "constructs" in payload or "discipline" in payload:
        model, label = FrameworkCard, "理論框架卡"
    else:
        raise CardLoadError(
            "無法判斷卡片類型：方法論卡需要 stages 欄位，理論框架卡需要 constructs 或 discipline 欄位。"
        )
    try:
        return model.model_validate({**payload, "source_type": "custom"})
    except ValidationError as exc:
        raise CardLoadError(f"{label}格式驗證失敗：{exc}") from exc


def import_card(
    repo: CardRepository,
    card: MethodCard | FrameworkCard,
    *,
    new_id: str | None = None,
    overwrite: bool = False,
) -> tuple[MethodCard | FrameworkCard, Path]:
    """把解析好的卡片存成本機自訂卡。ID 撞到內建卡或既有自訂卡時，需提供 new_id 或 overwrite。"""
    if new_id and new_id != card.id:
        card = type(card).model_validate({**card.model_dump(), "id": new_id})
    if isinstance(card, MethodCard):
        return repo.save_custom_method_card(card, overwrite=overwrite)
    return repo.save_custom_framework_card(card, overwrite=overwrite)


def existing_ids(repo: CardRepository, kind: CardKind) -> set[str]:
    cards = repo.list_method_cards() if kind == "method" else repo.list_framework_cards()
    return {c.id for c in cards}


class PromotionError(ValueError):
    """不符合升級成內建卡的條件。"""


def promote_card_to_builtin(
    repo: CardRepository,
    kind: CardKind,
    card_id: str,
) -> tuple[Path, Path, QualityCheckResult]:
    """把自訂卡升級成內建卡。

    條件：必須是自訂卡、品質門檻必須「通過」（不能用略過）、ID 不能和既有內建卡重複。
    回傳 (內建卡新路徑, 自訂卡備份路徑, 品質檢查結果)。
    """
    custom_dir = repo.custom_methods_dir if kind == "method" else repo.custom_frameworks_dir
    builtin_dir = repo.builtin_methods_dir if kind == "method" else repo.builtin_frameworks_dir
    if custom_dir is None:
        raise PromotionError("未設定自訂卡片目錄。")

    src = next((p for p in (custom_dir / f"{card_id}.yaml", custom_dir / f"{card_id}.yml") if p.exists()), None)
    if src is None:
        raise PromotionError(f"找不到自訂卡「{card_id}」；只有自訂卡可以升級成內建卡。")

    card = repo.get_method_card(card_id) if kind == "method" else repo.get_framework_card(card_id)
    if card.source_type != "custom":
        raise PromotionError(f"「{card_id}」已經是內建卡。")

    quality = evaluate_card_quality(card)
    if not quality.passed:
        raise PromotionError("品質門檻未通過（缺少定義或出處），補齊後才能升級成內建卡；這一步不能略過。")

    builtin_ids = {
        c.id
        for c in (
            repo.list_method_cards(include_custom=False)
            if kind == "method"
            else repo.list_framework_cards(include_custom=False)
        )
    }
    if card_id in builtin_ids:
        raise PromotionError(f"內建卡已有相同 ID「{card_id}」。")

    builtin_dir.mkdir(parents=True, exist_ok=True)
    dest = builtin_dir / f"{card_id}.yaml"
    if dest.exists():
        raise PromotionError(f"內建卡資料夾已有同名檔案：{dest.name}")

    _, text = export_card_yaml(card)
    dest.write_text(text, encoding="utf-8")

    backup = src.with_name(src.name + ".promoted")
    src.rename(backup)
    return dest, backup, quality
