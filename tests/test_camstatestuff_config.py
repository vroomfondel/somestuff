from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from somestuff.camstatestuff.config import PACKAGED_CONFIG, deep_merge, load_detector_config, load_raw_config


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CAMSTATE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("CAMSTATE_CONFIG_LOCAL_PATH", raising=False)
    monkeypatch.chdir(tmp_path)


def _write(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_packaged_example_validates() -> None:
    config = load_detector_config(load_raw_config())
    assert [z.name for z in config.zones] == ["left", "right"]
    assert [z.decisive for z in config.zones] == [False, True]
    assert sum(z.weight for z in config.zones) == pytest.approx(1.0)
    assert PACKAGED_CONFIG.is_file()


def test_local_config_replaces_lists_and_merges_mappings(tmp_path: Path) -> None:
    zone = {"name": "all", "x0": 478, "x1": 646, "contrast_open": 20, "contrast_closed": 50, "decisive": True}
    local = _write(tmp_path / "local.yaml", {"detector": {"zones": [zone], "thresholds": {"p_closed_min": 0.6}}})
    config = load_detector_config(load_raw_config(local_path=local))
    assert [z.name for z in config.zones] == ["all"]
    assert config.thresholds.p_closed_min == 0.6
    assert config.thresholds.p_not_closed_max == 0.3
    assert len(config.anchors) == 2


def test_local_file_lookup_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path / "camstate.local.yaml", {"detector": {"name": "from cwd"}})
    assert load_raw_config()["detector"]["name"] == "from cwd"
    env_file = _write(tmp_path / "env.yaml", {"detector": {"name": "from env"}})
    monkeypatch.setenv("CAMSTATE_CONFIG_LOCAL_PATH", str(env_file))
    assert load_raw_config()["detector"]["name"] == "from env"
    arg_file = _write(tmp_path / "arg.yaml", {"detector": {"name": "from arg"}})
    assert load_raw_config(local_path=arg_file)["detector"]["name"] == "from arg"


def test_base_config_replaced_by_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = _write(tmp_path / "base.yaml", {"detector": {"name": "other base"}, "service": {"x": 1}})
    monkeypatch.setenv("CAMSTATE_CONFIG_PATH", str(base))
    raw = load_raw_config()
    assert raw["detector"] == {"name": "other base"}
    assert raw["service"] == {"x": 1}


def test_missing_explicit_local_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_raw_config(local_path=tmp_path / "nope.yaml")


def test_other_top_level_keys_pass_through(tmp_path: Path) -> None:
    local = _write(tmp_path / "local.yaml", {"mqtt": {"host": "broker"}})
    mqtt = load_raw_config(local_path=local)["mqtt"]
    assert mqtt["host"] == "broker"
    assert mqtt["base_topic"] == "camstate"


def test_unknown_key_is_rejected() -> None:
    raw = load_raw_config()
    raw["detector"]["thresholds"]["typo"] = 1
    with pytest.raises(ValidationError):
        load_detector_config(raw)


def test_zone_outside_roi_is_rejected() -> None:
    raw = load_raw_config()
    raw["detector"]["zones"][1]["x1"] = 9999
    with pytest.raises(ValidationError, match="outside the roi"):
        load_detector_config(raw)


def test_missing_detector_section() -> None:
    with pytest.raises(ValueError, match="detector"):
        load_detector_config({})


def test_deep_merge_does_not_mutate() -> None:
    base = {"a": {"b": 1, "c": [1, 2]}}
    merged = deep_merge(base, {"a": {"c": [3]}})
    assert merged == {"a": {"b": 1, "c": [3]}}
    assert base == {"a": {"b": 1, "c": [1, 2]}}
