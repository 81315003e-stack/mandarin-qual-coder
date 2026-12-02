"""卡片匯出／匯入／升級成內建卡的測試。全部在 tmp 路徑進行，不動到真正的內建卡資料夾。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from qualcoder.cards import CardRepository
from qualcoder.cards.loader import BUILTIN_CARDS_DIR, CardLoadError
from qualcoder.cards.schemas import FrameworkCard, FrameworkConstruct, MethodCard
from qualcoder.cards.transfer import (
    PromotionError,
    export_card_yaml,
    import_card,
    parse_card_yaml,
    promote_card_to_builtin,
)


@pytest.fixture()
def repo(tmp_path: Path) -> CardRepository:
    builtin = tmp_path / "builtin"
    shutil.copytree(BUILTIN_CARDS_DIR, builtin)
    return CardRepository(custom_cards_dir=tmp_path / "custom", builtin_cards_dir=builtin)


def _custom_framework(card_id: str = "fw_test_theory", *, with_refs: bool = True) -> FrameworkCard:
    return FrameworkCard(
        id=card_id,
        name="測試用框架",
        discipline="測試學",
        constructs=[FrameworkConstruct(id="c1", name="概念一", definition="一個虛構的概念定義。")],
        references=["Doe, J. (2020). A fictional reference. Test Press."] if with_refs else [],
        source_type="custom",
    )


def test_export_then_parse_roundtrip_for_builtin_cards(repo: CardRepository) -> None:
    for card in repo.list_method_cards() + repo.list_framework_cards():
        filename, text = export_card_yaml(card)
        assert filename == f"{card.id}.yaml"
        assert "source_type" not in yaml.safe_load(text)
        parsed = parse_card_yaml(text)
        assert type(parsed) is type(card)
        assert parsed.id == card.id and parsed.name == card.name
        assert parsed.source_type == "custom"


def test_parse_rejects_unknown_and_unsafe_yaml() -> None:
    with pytest.raises(CardLoadError, match="無法判斷卡片類型"):
        parse_card_yaml("id: x\nname: y\n")
    with pytest.raises(CardLoadError):
        parse_card_yaml("- just\n- a list\n")
    # safe_load 不會建構任意 Python 物件
    with pytest.raises(CardLoadError):
        parse_card_yaml("!!python/object/apply:os.system ['echo hacked']\n")
    with pytest.raises(CardLoadError, match="太大"):
        parse_card_yaml("a: " + "x" * 300_000)


def test_import_saves_as_custom_and_requires_new_id_on_conflict(repo: CardRepository) -> None:
    builtin = repo.get_framework_card("fw_bourdieu_practice")
    _, text = export_card_yaml(builtin)
    parsed = parse_card_yaml(text)
    # 和內建卡同 ID → 不允許直接存
    with pytest.raises(ValueError):
        import_card(repo, parsed)
    saved, path = import_card(repo, parsed, new_id="fw_bourdieu_mine")
    assert saved.source_type == "custom"
    assert path.parent == repo.custom_frameworks_dir
    ids = {c.id for c in repo.list_framework_cards()}
    assert {"fw_bourdieu_practice", "fw_bourdieu_mine"} <= ids


def test_promote_moves_card_to_builtin_and_keeps_backup(repo: CardRepository) -> None:
    repo.save_custom_framework_card(_custom_framework())
    dest, backup, quality = promote_card_to_builtin(repo, "framework", "fw_test_theory")
    assert quality.passed
    assert dest.parent == repo.builtin_frameworks_dir and dest.exists()
    assert backup.exists() and backup.name.endswith(".yaml.promoted")
    card = repo.get_framework_card("fw_test_theory")
    assert card.source_type == "builtin"
    # 不會出現兩張同 ID 的卡
    assert [c.id for c in repo.list_framework_cards()].count("fw_test_theory") == 1


def test_promote_requires_passing_quality_gate(repo: CardRepository) -> None:
    repo.save_custom_framework_card(_custom_framework("fw_no_refs", with_refs=False))
    with pytest.raises(PromotionError, match="品質門檻"):
        promote_card_to_builtin(repo, "framework", "fw_no_refs")
    assert (repo.custom_frameworks_dir / "fw_no_refs.yaml").exists()


def test_promote_rejects_builtin_or_missing_cards(repo: CardRepository) -> None:
    with pytest.raises(PromotionError, match="只有自訂卡"):
        promote_card_to_builtin(repo, "framework", "fw_bourdieu_practice")
    with pytest.raises(PromotionError):
        promote_card_to_builtin(repo, "method", "does_not_exist")


def test_method_card_import_roundtrip(repo: CardRepository) -> None:
    method = repo.get_method_card("ta_braun_clarke")
    _, text = export_card_yaml(method)
    parsed = parse_card_yaml(text)
    assert isinstance(parsed, MethodCard)
    saved, _ = import_card(repo, parsed, new_id="ta_my_version")
    assert repo.get_method_card("ta_my_version").source_type == "custom"
