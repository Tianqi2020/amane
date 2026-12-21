"""(fork) 弃置三种压缩包的密码与钥匙表."""

from __future__ import annotations

from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.config.manager import DiscardConfig, DiscardPackKind
from amane.library.rar import password_fingerprint


def _manager(tmp_path) -> ConfigManager:  # noqa: ANN001
    return ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())


def test_password_for_each_kind_falls_back_to_default() -> None:
    assert [DiscardConfig().password_for(k) for k in DiscardPackKind] == ["", "", ""]
    assert [DiscardConfig(password="p").password_for(k) for k in DiscardPackKind] == ["p", "p", "p"]
    split = DiscardConfig(password="p", video_password="v", data_password="d")
    assert [split.password_for(k) for k in (DiscardPackKind.VIDEO, DiscardPackKind.DATA, DiscardPackKind.INTERNAL)] == [
        "v",
        "d",
        "p",
    ]


def test_every_password_gets_a_key_and_old_ones_stay(tmp_path) -> None:  # noqa: ANN001
    manager = _manager(tmp_path)
    manager.update({"discard": {"password": "p1", "data_password": "d1"}})
    first = {k.password: k.id for k in manager.hot.discard.keys}
    assert set(first) == {"p1", "d1"} and all(len(i) >= 8 for i in first.values()) and first["p1"] != first["d1"]
    assert all(k.added_at for k in manager.hot.discard.keys)

    manager.update({"discard": {"password": "p2"}})
    manager.update({"discard": {"data_password": ""}}, confirm_clear=["discard.data_password"])

    keys = {k.password: k.id for k in manager.hot.discard.keys}
    assert set(keys) == {"p1", "d1", "p2"} and keys["p1"] == first["p1"] and keys["d1"] == first["d1"]


def test_previous_passwords_migrate_into_keys_and_migration_repeats(tmp_path) -> None:  # noqa: ANN001
    manager = ConfigManager(
        cold=ColdSettings(data_dir=tmp_path),
        hot=HotSettings(discard=DiscardConfig(password="new", previous_passwords=["old1", "old2"])),
    )
    assert manager.ensure_discard_keys() is True
    ids = {k.password: k.id for k in manager.hot.discard.keys}
    assert set(ids) == {"new", "old1", "old2"} and manager.hot.discard.previous_passwords == []
    assert manager.ensure_discard_keys() is False
    assert {k.password: k.id for k in manager.hot.discard.keys} == ids


def test_find_password_by_key_id_then_fingerprint(tmp_path) -> None:  # noqa: ANN001
    manager = _manager(tmp_path)
    manager.update({"discard": {"password": "a"}})
    manager.update({"discard": {"password": "b"}})
    config = manager.hot.discard
    key_a = config.key_id_for("a")
    assert key_a is not None and config.key_id_for("zzz") is None
    assert config.find_password(key_a, None) == "a"
    assert config.find_password(None, password_fingerprint("a")) == "a"
    assert config.find_password("gone", password_fingerprint("b")) == "b"  # 编号没了就按指纹
    assert config.find_password(None, None) == ""  # 没加密
    assert config.find_password(None, password_fingerprint("never")) is None
    assert config.find_password("gone", None) is None  # 有编号但找不到: 不能当没加密


def test_new_secrets_are_masked_like_other_secrets() -> None:
    schema = DiscardConfig.model_json_schema()
    for name in ("password", "video_password", "data_password", "internal_password"):
        assert schema["properties"][name]["x-secret"] is True
    assert schema["$defs"]["DiscardKey"]["properties"]["password"]["x-secret"] is True
