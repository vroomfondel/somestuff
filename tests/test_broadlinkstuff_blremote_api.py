"""Tests for broadlinkstuff.blremote_api: config validation, /v1 + ac_api-compatible routes, locks, error mapping."""

import json
import os
import stat
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from somestuff.broadlinkstuff import ac_api, blremote_api
from somestuff.broadlinkstuff.blremote_api import (
    BlremoteConfig,
    compat_actions,
    create_app,
    load_config,
    parse_config,
)

FAKE = textwrap.dedent("""
    import json, os, sys, time
    verb, *rest = sys.argv[1:]
    if verb == "send":
        print("sent", *rest)
    elif verb == "sensors":
        if rest[0] == "Broken":
            sys.exit(0)
        print(json.dumps({rest[0]: {"temperature": 21.5, "humidity": 44}}))
    elif verb == "fail":
        print("boom", file=sys.stderr)
        sys.exit(3)
    elif verb == "record":
        log, tag, seconds = rest
        with open(log, "a") as fh:
            fh.write(f"start {tag} {time.monotonic()}\\n")
        time.sleep(float(seconds))
        with open(log, "a") as fh:
            fh.write(f"end {tag} {time.monotonic()}\\n")
        print("recorded", tag)
    elif verb == "hang":
        import signal, subprocess
        pidfile, ignore_term = rest
        if ignore_term == "1":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen(["sleep", "60"])
        with open(pidfile, "w") as fh:
            fh.write(f"{os.getpid()} {child.pid}")
        while True:
            time.sleep(0.1)
    """)


def _write_ac_script(script_dir: Path, name: str, body: str) -> None:
    path = script_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(") ", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.fixture()
def fake(tmp_path: Path) -> Path:
    path = tmp_path / "fake_helper.py"
    path.write_text(FAKE)
    return path


def _config(fake: Path, tmp_path: Path) -> dict[str, Any]:
    pidfile = str(tmp_path / "pids")
    return {
        "blremote": {
            "command": [sys.executable, str(fake)],
            "rooms": {
                "lounge": {
                    "device": "Lounge",
                    "sensors": True,
                    "appliances": {
                        "ac": {"actions": {"on": ["send", "Lounge", "cool"], "off": ["send", "Lounge", "off"]}},
                        "hdmi": {"actions": {"input_1": ["send", "Lounge", "hdmi_input_1"]}},
                    },
                },
                "serverraum": {
                    "device": "Serverraum",
                    "sensors": True,
                    "appliances": {"ac": {"actions": {"on": ["send", "Serverraum", "cool"]}}},
                },
                "nosensor": {"device": "Broken", "sensors": True},
                "fails": {"device": "F", "appliances": {"ac": {"actions": {"on": ["fail"]}}}},
                "slow": {"device": "S", "appliances": {"x": {"actions": {"hang": ["hang", pidfile, "0"]}}}},
                "stubborn": {"device": "T", "appliances": {"x": {"actions": {"hang": ["hang", pidfile, "1"]}}}},
                "tvonly": {"device": "Lounge", "appliances": {"tv": {"actions": {"power": ["send", "Lounge", "tv"]}}}},
            },
        }
    }


@pytest.fixture()
def config(fake: Path, tmp_path: Path) -> BlremoteConfig:
    return parse_config(_config(fake, tmp_path))


@pytest.fixture()
def client(config: BlremoteConfig) -> Iterator[TestClient]:
    with TestClient(create_app(config, timeout=1.0, kill_grace=0.5, source="test.yaml")) as c:
        yield c


def test_load_config_from_file(tmp_path: Path) -> None:
    path = tmp_path / "blremote.yaml"
    path.write_text(
        textwrap.dedent("""
        blremote:
          rooms:
            lounge:
              device: Lounge
              sensors: true
              appliances:
                ac:
                  actions:
                    "on":  ["send", "Lounge", "cool_23_noflapmove"]
                    "off": ["special", "Lounge", "off"]
        """)
    )
    cfg = load_config(path)
    assert cfg.command[:3] == ["python3", "-m", "somestuff.broadlinkstuff.broadlinkhelper"]
    assert cfg.rooms["lounge"].appliances["ac"].actions["off"] == ["special", "Lounge", "off"]


def test_load_config_yaml_12_unquoted_on_is_a_string(tmp_path: Path) -> None:
    path = tmp_path / "blremote.yaml"
    path.write_text(
        "blremote:\n  rooms:\n    r:\n      device: D\n      appliances:\n        ac:\n          actions:\n            on: [x]\n"
    )
    assert list(load_config(path).rooms["r"].appliances["ac"].actions) == ["on"]


def test_load_config_yaml_11_bool_key_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "blremote.yaml"
    path.write_text(
        "%YAML 1.1\n---\nblremote:\n  rooms:\n    r:\n      device: D\n      appliances:\n"
        "        ac:\n          actions:\n            on: [x]\n"
    )
    with pytest.raises(ValueError, match="read as a boolean"):
        load_config(path)


def test_bool_key_is_rejected_with_location() -> None:
    raw = {"blremote": {"rooms": {"r": {"device": "D", "appliances": {"ac": {"actions": {True: ["x"]}}}}}}}
    with pytest.raises(ValueError, match=r"blremote\.rooms\.r\.appliances\.ac\.actions.*boolean"):
        parse_config(raw)


def test_numeric_key_is_rejected() -> None:
    with pytest.raises(ValueError, match="not a string"):
        parse_config({"blremote": {"rooms": {1: {"device": "D"}}}})


@pytest.mark.parametrize("bad", ["Lounge", "lounge room", "läunge", "a/b", ""])
def test_invalid_room_slug(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid blremote config"):
        parse_config({"blremote": {"rooms": {bad: {"device": "D"}}}})


@pytest.mark.parametrize(
    "room",
    [
        {"device": "D", "appliances": {"HDMI": {"actions": {"x": ["a"]}}}},
        {"device": "D", "appliances": {"hdmi": {"actions": {"Input 1": ["a"]}}}},
        {"device": "D", "appliances": {"hdmi": {"actions": {"x": []}}}},
        {"device": "D", "appliances": {"hdmi": {"actions": {}}}},
        {"device": "", "sensors": True},
        {"device": "D", "typo": True},
    ],
)
def test_invalid_room_config(room: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="invalid blremote config"):
        parse_config({"blremote": {"rooms": {"r": room}}})


def test_missing_section_and_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no 'blremote:'"):
        parse_config({"rooms": {}})
    with pytest.raises(ValueError, match="no such file"):
        load_config(tmp_path / "missing.yaml")
    with pytest.raises(ValueError, match="invalid blremote config"):
        parse_config({"blremote": {"command": [], "rooms": {"r": {"device": "D"}}}})


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"ok": True, "config": "test.yaml", "rooms": 7, "actions": 8}


def test_v1_rooms(client: TestClient) -> None:
    rooms = client.get("/v1/rooms").json()
    assert rooms["lounge"] == {
        "device": "Lounge",
        "sensors": True,
        "appliances": {"ac": ["on", "off"], "hdmi": ["input_1"]},
    }
    assert rooms["tvonly"] == {"device": "Lounge", "sensors": False, "appliances": {"tv": ["power"]}}


def test_v1_action(client: TestClient) -> None:
    body = client.post("/v1/lounge/hdmi/input_1").json()
    assert body["ok"] is True
    assert body["stdout"] == "sent Lounge hdmi_input_1"
    assert (body["room"], body["appliance"], body["action"], body["device"]) == ("lounge", "hdmi", "input_1", "Lounge")
    assert client.post("/v1/Lounge/AC/On").json()["stdout"] == "sent Lounge cool"


def test_v1_sensors(client: TestClient) -> None:
    body = client.get("/v1/lounge/sensors").json()
    assert body["temperature"] == 21.5 and body["humidity"] == 44
    assert body["raw"] == {"Lounge": {"temperature": 21.5, "humidity": 44}}


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("post", "/v1/kueche/ac/on"),
        ("post", "/v1/lounge/tv/on"),
        ("post", "/v1/lounge/hdmi/input_9"),
        ("get", "/v1/kueche/sensors"),
        ("get", "/v1/fails/sensors"),
    ],
)
def test_v1_404(client: TestClient, method: str, url: str) -> None:
    assert getattr(client, method)(url).status_code == 404


def test_v1_502_with_stderr(client: TestClient) -> None:
    resp = client.post("/v1/fails/ac/on")
    assert resp.status_code == 502
    assert "exited 3" in resp.json()["detail"] and "boom" in resp.json()["detail"]


def test_v1_sensors_without_json_is_502(client: TestClient) -> None:
    resp = client.get("/v1/nosensor/sensors")
    assert resp.status_code == 502 and "no JSON" in resp.json()["detail"]


def _wait_pids(pidfile: Path) -> tuple[int, int]:
    parent, child = (int(p) for p in pidfile.read_text().split())
    return parent, child


@pytest.mark.parametrize("room", ["slow", "stubborn"])
def test_timeout_is_504_and_kills_the_process_group(client: TestClient, tmp_path: Path, room: str) -> None:
    resp = client.post(f"/v1/{room}/x/hang")
    assert resp.status_code == 504
    assert "timeout after 1s" in resp.json()["detail"]
    parent, child = _wait_pids(tmp_path / "pids")
    deadline = time.monotonic() + 3
    while (_alive(parent) or _alive(child)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(parent)
    assert not _alive(child)


def test_unstartable_command_is_502(fake: Path, tmp_path: Path) -> None:
    raw = _config(fake, tmp_path)
    raw["blremote"]["command"] = [str(tmp_path / "does-not-exist")]
    with TestClient(create_app(parse_config(raw), timeout=1.0)) as c:
        resp = c.post("/v1/lounge/ac/on")
    assert resp.status_code == 502 and "cannot start" in resp.json()["detail"]


def _lock_config(fake: Path, log: Path, device_b: str) -> BlremoteConfig:
    def room(device: str, tag: str) -> dict[str, Any]:
        return {"device": device, "appliances": {"x": {"actions": {"go": ["record", str(log), tag, "0.6"]}}}}

    return parse_config(
        {
            "blremote": {
                "command": [sys.executable, str(fake)],
                "rooms": {"a": room("RM", "a"), "b": room(device_b, "b")},
            }
        }
    )


def _run_parallel(config: BlremoteConfig) -> None:
    with TestClient(create_app(config, timeout=10)) as c:
        results: list[int] = []
        threads = [
            threading.Thread(target=lambda r=r: results.append(c.post(f"/v1/{r}/x/go").status_code)) for r in "ab"
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert results == [200, 200]


def _intervals(log: Path) -> dict[str, tuple[float, float]]:
    stamps: dict[str, dict[str, float]] = {}
    for line in log.read_text().splitlines():
        kind, tag, at = line.split()
        stamps.setdefault(tag, {})[kind] = float(at)
    return {tag: (s["start"], s["end"]) for tag, s in stamps.items()}


def test_same_device_is_serialised(fake: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    _run_parallel(_lock_config(fake, log, "RM"))
    (a0, a1), (b0, b1) = _intervals(log).values()
    assert a1 <= b0 or b1 <= a0


def test_different_devices_overlap(fake: Path, tmp_path: Path) -> None:
    log = tmp_path / "log"
    _run_parallel(_lock_config(fake, log, "OTHER"))
    (a0, a1), (b0, b1) = _intervals(log).values()
    assert a0 < b1 and b0 < a1


def test_compat_actions() -> None:
    cfg = parse_config(
        {
            "blremote": {
                "rooms": {"r": {"device": "D", "appliances": {"ac": {"actions": {"off": ["x"], "swing": ["y"]}}}}}
            }
        }
    )
    assert compat_actions(cfg.rooms["r"]) == ["off"]


@pytest.fixture()
def pair(fake: Path, tmp_path: Path) -> Iterator[tuple[TestClient, TestClient]]:
    """An ac_api over equivalent scripts and a blremote over the fake, for side-by-side comparison."""
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    py = f"{sys.executable} {fake}"
    _write_ac_script(script_dir, "activate_ac_lounge.sh", f"exec {py} send Lounge cool")
    _write_ac_script(script_dir, "deactivate_ac_lounge.sh", f"exec {py} send Lounge off")
    _write_ac_script(script_dir, "gettemp_ac_lounge.sh", f"exec {py} sensors Lounge --json")
    _write_ac_script(script_dir, "activate_ac_serverraum.sh", f"exec {py} send Serverraum cool")
    _write_ac_script(script_dir, "gettemp_ac_serverraum.sh", f"exec {py} sensors Serverraum --json")
    _write_ac_script(script_dir, "gettemp_ac_nosensor.sh", f"exec {py} sensors Broken --json")
    _write_ac_script(script_dir, "activate_ac_fails.sh", f"exec {py} fail")
    raw = _config(fake, tmp_path)
    for name in ("slow", "stubborn", "tvonly"):
        del raw["blremote"]["rooms"][name]
    with (
        TestClient(ac_api.create_app(script_dir, timeout=5)) as old,
        TestClient(create_app(parse_config(raw), timeout=5)) as new,
    ):
        yield old, new


def _normalised(body: Any) -> Any:
    if isinstance(body, dict):
        return {k: (0.0 if k == "duration_seconds" else v) for k, v in body.items() if k != "detail"}
    return body


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("get", "/rooms"),
        ("post", "/rooms/lounge/on"),
        ("post", "/rooms/Lounge/off"),
        ("get", "/rooms/lounge/temp"),
        ("get", "/rooms/serverraum/temp"),
        ("post", "/rooms/serverraum/off"),
        ("post", "/rooms/kueche/on"),
        ("get", "/rooms/kueche/temp"),
        ("get", "/rooms/fails/temp"),
        ("get", "/rooms/nosensor/temp"),
        ("post", "/rooms/fails/on"),
        ("get", "/rooms/lounge/on"),
        ("delete", "/rooms/lounge/temp"),
    ],
)
def test_compat_routes_match_ac_api(pair: tuple[TestClient, TestClient], method: str, url: str) -> None:
    old, new = pair
    r_old, r_new = getattr(old, method)(url), getattr(new, method)(url)
    assert r_new.status_code == r_old.status_code
    if isinstance(r_old.json(), dict):
        assert list(r_new.json()) == list(r_old.json())
    assert _normalised(r_new.json()) == _normalised(r_old.json())


def test_compat_detail_keeps_the_ac_api_wording(pair: tuple[TestClient, TestClient]) -> None:
    _, new = pair
    assert "unknown room 'kueche'" in new.post("/rooms/kueche/on").json()["detail"]
    assert "exited 3: boom" in new.post("/rooms/fails/on").json()["detail"]
    assert "no JSON" in new.get("/rooms/nosensor/temp").json()["detail"]


def test_cli_reads_broadlink_local_yaml_by_default(fake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _config(fake, tmp_path)
    raw["broadlink"] = {"devices": {}}
    (tmp_path / "broadlink.local.yaml").write_text(json.dumps(raw))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BLREMOTE_CONFIG", raising=False)
    served: dict[str, Any] = {}
    monkeypatch.setattr(blremote_api.uvicorn, "run", lambda app, **kw: served.update(app=app, **kw))
    result = CliRunner().invoke(blremote_api.app, [])
    assert result.exit_code == 0, result.output
    with TestClient(served["app"]) as c:
        assert c.get("/healthz").json()["config"] == "broadlink.local.yaml"
        assert "lounge" in c.get("/v1/rooms").json()
