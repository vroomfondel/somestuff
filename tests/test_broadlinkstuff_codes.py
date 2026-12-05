"""Tests for broadlinkhelper: broadlink.codes in the config, learn --save, codes/decode on non-Coolix packets."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from broadlink.remote import pulses_to_data
from typer.testing import CliRunner

from somestuff.broadlinkstuff import broadlinkhelper as bh

NEC_PULSES = [9000, 4500] + [560, 560, 560, 1690] * 16 + [560, 40000]
NEC_HEX = pulses_to_data(NEC_PULSES).hex()


@pytest.fixture()
def restore_sources() -> Iterator[None]:
    saved = list(bh.CONFIG_SOURCES)
    yield
    bh.CONFIG_SOURCES[:] = saved


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


def test_codes_are_validated_and_normalised() -> None:
    cfg = bh.BroadlinkConfig.model_validate({"codes": {"hdmi_power": " 2600AB 00 ", "x-1": "26"}})
    assert cfg.codes == {"hdmi_power": "2600ab00", "x-1": "26"}
    assert bh.BroadlinkConfig.model_validate({"codes": None}).codes == {}


@pytest.mark.parametrize(
    ("codes", "message"),
    [
        ({"HDMI": "26"}, "must match"),
        ({"hdmi power": "26"}, "must match"),
        ({True: "26"}, "must match"),
        ({"x": "26zz"}, "not valid hex"),
        ({"x": "263"}, "not valid hex"),
        ({"x": ""}, "empty"),
        ({"x": 2600}, "quoted hex string"),
        (["x"], "mapping"),
    ],
)
def test_invalid_codes(codes: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        bh.BroadlinkConfig.model_validate({"codes": codes})


def test_merge_codes() -> None:
    merged = bh.merge_codes(bh.BUILTIN_CODES, {"hdmi_power": "2600"})
    assert merged["hdmi_power"] == "2600"
    assert merged["off"] == bh.BUILTIN_CODES["off"]
    assert "hdmi_power" not in bh.BUILTIN_CODES


def test_merge_codes_rejects_builtin_names() -> None:
    with pytest.raises(ValueError, match="off already built in"):
        bh.merge_codes(bh.BUILTIN_CODES, {"off": "2600", "fine": "2600"}, "x.yaml")


def test_load_config_reads_codes_from_local_file(tmp_path: Path, restore_sources: None) -> None:
    local = tmp_path / "broadlink.local.yaml"
    local.write_text('broadlink:\n  codes:\n    hdmi_input_1: "2600ABCD"\n')
    cfg = bh.load_config((local,))
    assert cfg.codes == {"hdmi_input_1": "2600abcd"}
    assert bh.CONFIG_SOURCES == [bh.CONFIG_FILE, local]


def test_load_config_bad_hex_names_the_file(tmp_path: Path, restore_sources: None) -> None:
    local = tmp_path / "broadlink.local.yaml"
    local.write_text('broadlink:\n  codes:\n    hdmi: "nope"\n')
    with pytest.raises(ValueError, match=f"(?s){local}.*not valid hex"):
        bh.load_config((local,))


@pytest.fixture()
def learn_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_sources: None) -> dict[str, int]:
    """CWD = tmp_path, no local file loaded, learning returns NEC without hardware."""
    monkeypatch.chdir(tmp_path)
    bh.CONFIG_SOURCES[:] = [bh.CONFIG_FILE]
    calls = {"learn": 0}

    def fake_learn(self: bh.BroadlinkFleet, name: str, timeout: float = 0) -> bytes:
        calls["learn"] += 1
        return bytes.fromhex(NEC_HEX)

    monkeypatch.setattr(bh.BroadlinkFleet, "learn_ir", fake_learn)
    monkeypatch.setattr(bh.BroadlinkFleet, "learn_rf", fake_learn)
    return calls


def test_save_creates_file_in_cwd(runner: CliRunner, tmp_path: Path, learn_env: dict[str, int]) -> None:
    result = runner.invoke(bh.app, ["learn-ir", "Lounge", "--save", "hdmi_input_1"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == NEC_HEX
    target = tmp_path / "broadlink.local.yaml"
    cfg = bh.load_config((target,))
    assert cfg.codes == {"hdmi_input_1": NEC_HEX}
    assert f'hdmi_input_1: "{NEC_HEX}"' in target.read_text()


def test_save_keeps_comments_and_order_of_the_loaded_file(
    runner: CliRunner, tmp_path: Path, learn_env: dict[str, int]
) -> None:
    loaded = tmp_path / "elsewhere" / "broadlink.local.yaml"
    loaded.parent.mkdir()
    loaded.write_text(
        "# my devices\n"
        "broadlink:\n"
        "  devices:\n"
        "    Lounge:\n"
        "      devtype: 0x649B   # RM4 pro\n"
        '      host: "192.0.2.173"\n'
        '      mac: "020000ab0173"\n'
        "  codes:\n"
        '    zzz_first: "2600"   # keep me\n'
    )
    bh.CONFIG_SOURCES[:] = [bh.CONFIG_FILE, loaded]
    result = runner.invoke(bh.app, ["learn-rf", "Lounge", "--save", "hdmi_power"])
    assert result.exit_code == 0, result.output
    text = loaded.read_text()
    assert text.startswith("# my devices\n")
    assert "devtype: 0x649B   # RM4 pro" in text
    assert '"2600"   # keep me' in text
    assert text.index("zzz_first") < text.index("hdmi_power")
    assert not (tmp_path / "broadlink.local.yaml").exists()
    assert bh.load_config((loaded,)).codes == {"zzz_first": "2600", "hdmi_power": NEC_HEX}


def test_save_refuses_existing_name_before_learning(
    runner: CliRunner, tmp_path: Path, learn_env: dict[str, int]
) -> None:
    target = tmp_path / "broadlink.local.yaml"
    target.write_text('broadlink:\n  codes:\n    hdmi_power: "2600"\n')
    result = runner.invoke(bh.app, ["learn-ir", "Lounge", "--save", "hdmi_power"])
    assert result.exit_code == 2
    assert "--force" in result.output
    assert learn_env["learn"] == 0
    assert '"2600"' in target.read_text()


def test_save_force_overwrites(runner: CliRunner, tmp_path: Path, learn_env: dict[str, int]) -> None:
    target = tmp_path / "broadlink.local.yaml"
    target.write_text('broadlink:\n  codes:\n    hdmi_power: "2600"\n')
    result = runner.invoke(bh.app, ["learn-ir", "Lounge", "--save", "hdmi_power", "--force"])
    assert result.exit_code == 0, result.output
    assert bh.load_config((target,)).codes == {"hdmi_power": NEC_HEX}


@pytest.mark.parametrize("name", ["off", "cool_auto_22", "Bad Name"])
def test_save_refuses_builtin_and_bad_names(
    runner: CliRunner, tmp_path: Path, learn_env: dict[str, int], name: str
) -> None:
    result = runner.invoke(bh.app, ["learn-ir", "Lounge", "--save", name, "--force"])
    assert result.exit_code == 2
    assert learn_env["learn"] == 0
    assert not (tmp_path / "broadlink.local.yaml").exists()


def test_save_code_into_empty_file(tmp_path: Path) -> None:
    target = tmp_path / "broadlink.local.yaml"
    target.write_text("")
    bh.save_code(target, "a", "26AB")
    assert bh.load_config((target,)).codes == {"a": "26ab"}


@pytest.mark.parametrize("payload", [NEC_HEX, "b200100022", "26", "2600050000"])
def test_decode_does_not_fail_on_non_coolix(runner: CliRunner, payload: str) -> None:
    result = runner.invoke(bh.app, ["-q", "decode", payload])
    assert result.exit_code == 0, result.output
    assert "not Coolix" in result.stdout


def test_decode_reports_length_and_pulses(runner: CliRunner) -> None:
    result = runner.invoke(bh.app, ["-q", "decode", NEC_HEX])
    data = bytes.fromhex(NEC_HEX)
    assert f"length {len(data)} bytes, {len(NEC_PULSES)} pulses" in result.stdout
    assert f"not Coolix (IR, {len(data)} bytes, {len(NEC_PULSES)} pulses)" in result.stdout


def test_codes_lists_custom_non_coolix(runner: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bh, "CODES", bh.merge_codes(bh.BUILTIN_CODES, {"hdmi_power": NEC_HEX, "broken": "26"}))
    result = runner.invoke(bh.app, ["-q", "codes"])
    assert result.exit_code == 0, result.output
    lines = {line.split()[0]: line for line in result.stdout.splitlines()}
    assert "not Coolix (IR" in lines["hdmi_power"]
    assert "malformed" in lines["broken"]
    assert "Coolix 0xB27BE0 = off" in lines["off"]
    decoded = runner.invoke(bh.app, ["-q", "decode", "hdmi_power"])
    assert decoded.exit_code == 0 and "not Coolix" in decoded.stdout


def test_empty_hex_is_rejected() -> None:
    with pytest.raises(ValueError, match="neither a name"):
        bh.resolve_code("")
