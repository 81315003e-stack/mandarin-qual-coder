"""卡片庫載入、驗證與自訂卡片存取模組。

內建卡片位於 `src/qualcoder/cards/builtin/{methods,frameworks}/`，
使用者自訂卡片存放於本機 `data/cards/{methods,frameworks}/`（已於 `.gitignore` 排除）。
"""

from __future__ import annotations

from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import ValidationError

from qualcoder.cards.schemas import (
    DRAFT_REVIEW_STATUS,
    CardDiffEntry,
    FrameworkCard,
    MethodCard,
    compute_card_diff,
)

BUILTIN_CARDS_DIR = Path(__file__).resolve().parent / "builtin"
BUILTIN_METHODS_DIR = BUILTIN_CARDS_DIR / "methods"
BUILTIN_FRAMEWORKS_DIR = BUILTIN_CARDS_DIR / "frameworks"

_TCard = TypeVar("_TCard", MethodCard, FrameworkCard)

_BUILTIN_METHOD_ORDER = ("ta_braun_clarke", "qca_mayring", "gt_charmaz")
_BUILTIN_FRAMEWORK_ORDER = ("fw_bourdieu_practice", "fw_srl_zimmerman")


class CardLoadError(ValueError):
    """卡片 YAML 讀取或 Schema 驗證失敗時拋出的錯誤。"""


def _read_yaml_dict(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise CardLoadError(f"無法解析卡片 YAML（{path}）：{exc}") from exc
    if not isinstance(raw, dict):
        raise CardLoadError(f"卡片 YAML 根節點必須為對應表（mapping）：{path}")
    return raw


def load_method_card_file(path: Path | str, *, source_type: str = "builtin") -> MethodCard:
    """讀取並驗證單張方法論卡 YAML 檔。"""
    p = Path(path)
    data = _read_yaml_dict(p)
    data["source_type"] = source_type
    try:
        return MethodCard.model_validate(data)
    except ValidationError as exc:
        raise CardLoadError(f"方法論卡 Schema 驗證失敗（{p}）：{exc}") from exc


def load_framework_card_file(path: Path | str, *, source_type: str = "builtin") -> FrameworkCard:
    """讀取並驗證單張理論框架卡 YAML 檔。"""
    p = Path(path)
    data = _read_yaml_dict(p)
    data["source_type"] = source_type
    try:
        return FrameworkCard.model_validate(data)
    except ValidationError as exc:
        raise CardLoadError(f"理論框架卡 Schema 驗證失敗（{p}）：{exc}") from exc


def _iter_yaml_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    files = list(directory.glob("*.yaml")) + list(directory.glob("*.yml"))
    return sorted(files, key=lambda p: p.name)


def _dump_card_yaml(card: MethodCard | FrameworkCard) -> str:
    payload = card.model_dump(mode="json", exclude_none=True)
    # 讓 YAML 保持乾淨易讀，避免寫入空衍生欄位
    if not payload.get("modification_reason"):
        payload.pop("modification_reason", None)
    if not payload.get("modifications"):
        payload.pop("modifications", None)
    if not payload.get("summary"):
        payload.pop("summary", None)
    return yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )


class CardRepository:
    """統一管理內建卡片與本機使用者自訂卡片（`data/cards/`）。"""

    def __init__(
        self,
        custom_cards_dir: Path | str | None = None,
        builtin_cards_dir: Path | str | None = None,
    ) -> None:
        self.builtin_dir = Path(builtin_cards_dir) if builtin_cards_dir else BUILTIN_CARDS_DIR
        self.custom_dir = Path(custom_cards_dir) if custom_cards_dir else None

    @property
    def builtin_methods_dir(self) -> Path:
        return self.builtin_dir / "methods"

    @property
    def builtin_frameworks_dir(self) -> Path:
        return self.builtin_dir / "frameworks"

    @property
    def custom_methods_dir(self) -> Path | None:
        return (self.custom_dir / "methods") if self.custom_dir is not None else None

    @property
    def custom_frameworks_dir(self) -> Path | None:
        return (self.custom_dir / "frameworks") if self.custom_dir is not None else None

    def list_method_cards(self, *, include_custom: bool = True) -> list[MethodCard]:
        """列出所有通過驗證的方法論卡（內建優先，接著為使用者自訂卡）。"""
        builtin_cards = [
            load_method_card_file(p, source_type="builtin")
            for p in _iter_yaml_files(self.builtin_methods_dir)
        ]
        order_idx = {cid: i for i, cid in enumerate(_BUILTIN_METHOD_ORDER)}
        builtin_cards.sort(key=lambda c: (order_idx.get(c.id, 999), c.id))

        if not include_custom or self.custom_methods_dir is None:
            return builtin_cards

        custom_cards = [
            load_method_card_file(p, source_type="custom")
            for p in _iter_yaml_files(self.custom_methods_dir)
        ]
        custom_cards.sort(key=lambda c: c.id)
        return builtin_cards + custom_cards

    def list_framework_cards(self, *, include_custom: bool = True) -> list[FrameworkCard]:
        """列出所有通過驗證的理論框架卡（內建優先，接著為使用者自訂卡）。"""
        builtin_cards = [
            load_framework_card_file(p, source_type="builtin")
            for p in _iter_yaml_files(self.builtin_frameworks_dir)
        ]
        order_idx = {cid: i for i, cid in enumerate(_BUILTIN_FRAMEWORK_ORDER)}
        builtin_cards.sort(key=lambda c: (order_idx.get(c.id, 999), c.id))

        if not include_custom or self.custom_frameworks_dir is None:
            return builtin_cards

        custom_cards = [
            load_framework_card_file(p, source_type="custom")
            for p in _iter_yaml_files(self.custom_frameworks_dir)
        ]
        custom_cards.sort(key=lambda c: c.id)
        return builtin_cards + custom_cards

    def get_method_card(self, card_id: str) -> MethodCard:
        """依 ID 取得方法論卡，找不到時拋出 KeyError。"""
        for card in self.list_method_cards(include_custom=True):
            if card.id == card_id:
                return card
        raise KeyError(f"找不到方法論卡：{card_id}")

    def get_framework_card(self, card_id: str) -> FrameworkCard:
        """依 ID 取得理論框架卡，找不到時拋出 KeyError。"""
        for card in self.list_framework_cards(include_custom=True):
            if card.id == card_id:
                return card
        raise KeyError(f"找不到理論框架卡：{card_id}")

    def _ensure_not_builtin_id(self, card_id: str, kind: str) -> None:
        if kind == "method":
            builtin_ids = {c.id for c in self.list_method_cards(include_custom=False)}
        else:
            builtin_ids = {c.id for c in self.list_framework_cards(include_custom=False)}
        if card_id in builtin_ids:
            raise ValueError(f"卡片 ID「{card_id}」為內建卡片保留名稱，請改用新的自訂 ID。")

    def save_custom_method_card(
        self,
        card: MethodCard,
        *,
        overwrite: bool = False,
    ) -> tuple[MethodCard, Path]:
        """儲存使用者自訂方法論卡至 `data/cards/methods/<id>.yaml`。"""
        if self.custom_methods_dir is None:
            raise ValueError("未設定自訂卡片目錄（custom_cards_dir），無法儲存自訂卡片。")
        self._ensure_not_builtin_id(card.id, "method")

        target_dir = self.custom_methods_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / f"{card.id}.yaml"
        if out_path.exists() and not overwrite:
            raise FileExistsError(f"自訂方法論卡「{card.id}」已存在：{out_path}")

        normalized = card.model_copy(
            update={
                "source_type": "custom",
                "review_status": card.review_status or DRAFT_REVIEW_STATUS,
            }
        )
        out_path.write_text(_dump_card_yaml(normalized), encoding="utf-8")
        return normalized, out_path

    def save_custom_framework_card(
        self,
        card: FrameworkCard,
        *,
        overwrite: bool = False,
    ) -> tuple[FrameworkCard, Path]:
        """儲存使用者自訂理論框架卡至 `data/cards/frameworks/<id>.yaml`。"""
        if self.custom_frameworks_dir is None:
            raise ValueError("未設定自訂卡片目錄（custom_cards_dir），無法儲存自訂卡片。")
        self._ensure_not_builtin_id(card.id, "framework")

        target_dir = self.custom_frameworks_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / f"{card.id}.yaml"
        if out_path.exists() and not overwrite:
            raise FileExistsError(f"自訂框架卡「{card.id}」已存在：{out_path}")

        normalized = card.model_copy(
            update={
                "source_type": "custom",
                "review_status": card.review_status or DRAFT_REVIEW_STATUS,
            }
        )
        out_path.write_text(_dump_card_yaml(normalized), encoding="utf-8")
        return normalized, out_path

    def clone_and_save_card(
        self,
        original: _TCard,
        modified: _TCard,
        *,
        modification_reason: str,
        overwrite: bool = False,
    ) -> tuple[_TCard, Path, list[CardDiffEntry]]:
        """複製現有卡片並儲存修改版本（入口 C），自動計算差異並記錄來源與理由。"""
        diffs = compute_card_diff(original, modified)
        enriched = modified.model_copy(
            update={
                "source_type": "custom",
                "based_on": original.id,
                "modification_reason": modification_reason.strip(),
                "modifications": diffs,
                "review_status": modified.review_status or DRAFT_REVIEW_STATUS,
            }
        )
        if isinstance(enriched, MethodCard):
            saved_card, saved_path = self.save_custom_method_card(enriched, overwrite=overwrite)
            return saved_card, saved_path, diffs  # type: ignore[return-value]
        saved_card, saved_path = self.save_custom_framework_card(enriched, overwrite=overwrite)
        return saved_card, saved_path, diffs  # type: ignore[return-value]


def list_method_cards(custom_cards_dir: Path | str | None = None) -> list[MethodCard]:
    """便捷函式：列出所有方法論卡。"""
    return CardRepository(custom_cards_dir=custom_cards_dir).list_method_cards()


def list_framework_cards(custom_cards_dir: Path | str | None = None) -> list[FrameworkCard]:
    """便捷函式：列出所有理論框架卡。"""
    return CardRepository(custom_cards_dir=custom_cards_dir).list_framework_cards()


def get_method_card(card_id: str, custom_cards_dir: Path | str | None = None) -> MethodCard:
    """便捷函式：依 ID 取得方法論卡。"""
    return CardRepository(custom_cards_dir=custom_cards_dir).get_method_card(card_id)


def get_framework_card(card_id: str, custom_cards_dir: Path | str | None = None) -> FrameworkCard:
    """便捷函式：依 ID 取得理論框架卡。"""
    return CardRepository(custom_cards_dir=custom_cards_dir).get_framework_card(card_id)
