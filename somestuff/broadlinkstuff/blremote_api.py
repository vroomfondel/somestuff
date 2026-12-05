#!/usr/bin/env python3
"""HTTP API for every appliance behind the Broadlink RM4 blasters: ``blremote``.

Rooms, appliances and their actions come from one YAML file; each action is an
argv that is appended to a shared command prefix (``broadlinkhelper`` by
default, a ``podman run`` locally) and run as one subprocess, without a shell.

Routes:

* ``GET  /healthz``                          — liveness, rooms and actions configured.
* ``GET  /v1/rooms``                         — rooms -> device, sensors, appliances -> actions.
* ``POST /v1/{room}/{appliance}/{action}``   — run ``command + argv``.
* ``GET  /v1/{room}/sensors``                — ``command + ["sensors", device, "--json"]``, parsed.
* ``GET  /rooms``, ``POST /rooms/{room}/on|off``, ``GET /rooms/{room}/temp``
  — the ``ac_api`` routes, same payloads and status codes (appliance ``ac``).

Calls are serialised per RM4 ``device``: two appliances on the same blaster
queue, different blasters run concurrently.

Usage::

    broadlink-remote-api                                   # blremote: section of ./broadlink.local.yaml
    python3 -m somestuff.broadlinkstuff.blremote_api --listen-host 0.0.0.0

    curl -s localhost:8099/v1/rooms | jq
    curl -sX POST localhost:8099/v1/lounge/hdmi/input_1 | jq

There is no authentication — bind to localhost (the default) or put it behind
something that has any.
"""

import asyncio
import json
import logging
import os
import re
import signal
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from ruamel.yaml import YAML

from somestuff.broadlinkstuff import __version__, configure_logging, print_banner
from somestuff.broadlinkstuff.ac_api import CommandResult, Reading, Room

logger = logging.getLogger(__name__)

SLUG_RE = re.compile(r"[a-z0-9_-]+")

DEFAULT_COMMAND = ["python3", "-m", "somestuff.broadlinkstuff.broadlinkhelper", "--no-rediscover", "--timeout", "5"]

# Seconds between SIGTERM and SIGKILL to the process group on timeout; podman run needs SIGTERM to stop the container.
KILL_GRACE = 5.0

COMPAT_APPLIANCE = "ac"

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]+$")]
Argv = Annotated[list[Annotated[str, StringConstraints(min_length=1)]], Field(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApplianceConfig(_Strict):
    """One appliance: action slug -> argv appended to the command prefix."""

    actions: dict[Slug, Argv] = Field(min_length=1)


class RoomConfig(_Strict):
    """One room behind one RM4."""

    device: str = Field(min_length=1, description="RM4 name; lock key and sensor device")
    sensors: bool = False
    appliances: dict[Slug, ApplianceConfig] = Field(default_factory=dict)

    @field_validator("appliances", mode="before")
    @classmethod
    def _none_is_empty(cls, v: Any) -> Any:
        """Treat ``appliances:`` without entries as an empty mapping.

        Args:
            v: The raw value.

        Returns:
            ``{}`` for None, the value otherwise.
        """
        return {} if v is None else v


class BlremoteConfig(_Strict):
    """The ``blremote:`` section."""

    command: Argv = Field(default_factory=lambda: list(DEFAULT_COMMAND))
    rooms: dict[Slug, RoomConfig] = Field(min_length=1)


class RoomInfo(BaseModel):
    """One room as listed by ``/v1/rooms``."""

    device: str
    sensors: bool
    appliances: dict[str, list[str]]


class ActionResult(BaseModel):
    """Outcome of one action."""

    room: str
    appliance: str
    action: str
    device: str
    ok: bool
    duration_seconds: float
    stdout: str = ""


class Health(BaseModel):
    """Liveness payload."""

    ok: bool
    config: str
    rooms: int
    actions: int


def _reject_non_string_keys(node: Any, path: str) -> None:
    """Fail on mapping keys that YAML did not read as strings.

    Args:
        node: Parsed YAML subtree.
        path: Dotted location of ``node``, for the message.

    Raises:
        ValueError: A key is a bool (YAML 1.1 ``on``/``off``/``yes``/``no``), a number or anything but a string.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, bool):
                raise ValueError(
                    f"{path}: key {key!r} was read as a boolean — YAML 1.1 turns unquoted on/off/yes/no into "
                    f'true/false; quote it ("on": ...)'
                )
            if not isinstance(key, str):
                raise ValueError(f"{path}: key {key!r} is a {type(key).__name__}, not a string; quote it")
            _reject_non_string_keys(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _reject_non_string_keys(item, f"{path}[{index}]")


def parse_config(data: Any, source: str = "config") -> BlremoteConfig:
    """Validate an already parsed document.

    Args:
        data: The whole YAML document.
        source: Where it came from, for messages.

    Returns:
        The validated ``blremote`` section.

    Raises:
        ValueError: Missing section, non-string keys, or a validation error.
    """
    if not isinstance(data, dict) or not isinstance(data.get("blremote"), dict):
        raise ValueError(f"{source}: no 'blremote:' mapping at the top level")
    _reject_non_string_keys(data["blremote"], f"{source}: blremote")
    try:
        return BlremoteConfig.model_validate(data["blremote"])
    except ValidationError as exc:
        raise ValueError(f"{source}: invalid blremote config: {exc}") from exc


def load_config(path: Path) -> BlremoteConfig:
    """Read and validate the ``blremote:`` section of a YAML file (other top-level keys are ignored).

    Args:
        path: The file.

    Returns:
        The validated section.

    Raises:
        ValueError: The file is missing, not YAML, or does not validate.
    """
    if not path.is_file():
        raise ValueError(f"{path}: no such file")
    try:
        data = YAML(typ="safe").load(path)
    except Exception as exc:
        raise ValueError(f"{path} is not valid YAML: {exc}") from exc
    return parse_config(data, str(path))


def _kill_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


async def run_command(argv: list[str], timeout: float, kill_grace: float = KILL_GRACE) -> tuple[int, str, str, float]:
    """Run one command in its own process group and capture its output.

    Args:
        argv: Program and arguments, no shell involved.
        timeout: Seconds after which the process group is terminated.
        kill_grace: Seconds between SIGTERM and SIGKILL to the group.

    Returns:
        ``(returncode, stdout, stderr, duration_seconds)``; on timeout the
        returncode is ``-1`` and stderr carries a note.
    """
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, "", f"cannot start {argv[0]!r}: {exc}", time.monotonic() - started
    communicate = asyncio.ensure_future(proc.communicate())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(communicate), timeout=timeout)
    except TimeoutError:
        _kill_group(proc, signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.shield(communicate), timeout=kill_grace)
        except TimeoutError:
            _kill_group(proc, signal.SIGKILL)
            await communicate
        _kill_group(proc, signal.SIGKILL)
        return -1, "", f"timeout after {timeout:g}s", time.monotonic() - started
    except asyncio.CancelledError:
        _kill_group(proc, signal.SIGKILL)
        communicate.cancel()
        await proc.wait()
        raise
    return (
        proc.returncode or 0,
        out.decode(errors="replace").strip(),
        err.decode(errors="replace").strip(),
        time.monotonic() - started,
    )


def _room(request: Request, room: str) -> RoomConfig:
    config: BlremoteConfig = request.app.state.config
    cfg = config.rooms.get(room)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"unknown room {room!r}; have: {sorted(config.rooms)}")
    return cfg


def _action_argv(request: Request, room: str, appliance: str, action: str) -> list[str]:
    cfg = _room(request, room)
    app_cfg = cfg.appliances.get(appliance)
    if app_cfg is None:
        raise HTTPException(
            status_code=404, detail=f"room {room!r} has no appliance {appliance!r}; have: {sorted(cfg.appliances)}"
        )
    argv = app_cfg.actions.get(action)
    if argv is None:
        raise HTTPException(
            status_code=404,
            detail=f"appliance {room}/{appliance} has no action {action!r}; have: {sorted(app_cfg.actions)}",
        )
    return argv


async def _execute(request: Request, device: str, label: str, argv: list[str]) -> tuple[str, str, float]:
    """Run ``command + argv`` under the device lock and map failures to HTTP errors.

    Args:
        request: Incoming request (carries config, locks, timeout).
        device: RM4 name, selects the lock.
        label: ``room/appliance/action`` for logs and error details.
        argv: Arguments appended to the command prefix.

    Returns:
        ``(stdout, stderr, duration_seconds)``.

    Raises:
        HTTPException: 504 on timeout, 502 on a non-zero exit.
    """
    config: BlremoteConfig = request.app.state.config
    lock: asyncio.Lock = request.app.state.locks[device]
    queued = time.monotonic()
    async with lock:
        waited = time.monotonic() - queued
        rc, out, err, duration = await run_command(
            [*config.command, *argv], request.app.state.timeout, request.app.state.kill_grace
        )
    logger.info(f"{label} on {device} -> rc={rc} in {duration:.1f}s (waited {waited:.1f}s for the lock)")
    if rc == -1:
        raise HTTPException(status_code=504, detail=f"{label}: {err}")
    if rc != 0:
        raise HTTPException(status_code=502, detail=f"{label} exited {rc}: {err or out or 'no output'}")
    return out, err, duration


async def _read_sensors(request: Request, room: str) -> Reading:
    cfg = _room(request, room)
    if not cfg.sensors:
        raise HTTPException(status_code=404, detail=f"room {room!r} has no sensors")
    out, err, duration = await _execute(request, cfg.device, f"{room}/sensors", ["sensors", cfg.device, "--json"])
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502, detail=f"no JSON from sensors: {exc}; got {out[:200]!r} {err[:200]!r}"
        ) from exc
    first = next(iter(payload.values()), None) if isinstance(payload, dict) else None
    values: dict[str, Any] = first if isinstance(first, dict) else {}
    return Reading(
        room=room,
        temperature=values.get("temperature"),
        humidity=values.get("humidity"),
        duration_seconds=duration,
        raw=payload if isinstance(payload, dict) else {},
    )


def compat_actions(cfg: RoomConfig) -> list[str]:
    """The ``ac_api`` action list of a room.

    Args:
        cfg: The room.

    Returns:
        Subset of ``on``/``off``/``temp`` in that order.
    """
    ac = cfg.appliances.get(COMPAT_APPLIANCE)
    actions = [a for a in ("on", "off") if ac is not None and a in ac.actions]
    return actions + (["temp"] if cfg.sensors else [])


def create_app(config: BlremoteConfig, timeout: float, *, kill_grace: float = KILL_GRACE, source: str = "") -> FastAPI:
    """Build the FastAPI application.

    Args:
        config: Validated configuration.
        timeout: Per-command timeout in seconds.
        kill_grace: Seconds between SIGTERM and SIGKILL on timeout.
        source: Config file path, reported by ``/healthz``.

    Returns:
        The configured app.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.config = config
        app.state.locks = {room.device: asyncio.Lock() for room in config.rooms.values()}
        app.state.timeout = timeout
        app.state.kill_grace = kill_grace
        logger.info(
            "rooms: "
            + ", ".join(
                f"{name} ({room.device}: {', '.join(room.appliances) or '-'})" for name, room in config.rooms.items()
            )
        )
        yield

    app = FastAPI(title="blremote", version=__version__, lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> Health:
        """Report liveness and the configured rooms and actions."""
        actions = sum(len(a.actions) for r in config.rooms.values() for a in r.appliances.values())
        return Health(ok=True, config=source, rooms=len(config.rooms), actions=actions)

    @app.get("/v1/rooms")
    async def v1_rooms() -> dict[str, RoomInfo]:
        """List rooms with device, sensors and appliances -> actions."""
        return {
            name: RoomInfo(
                device=room.device,
                sensors=room.sensors,
                appliances={app_name: list(a.actions) for app_name, a in room.appliances.items()},
            )
            for name, room in config.rooms.items()
        }

    @app.get("/v1/{room}/sensors")
    async def v1_sensors(request: Request, room: str) -> Reading:
        """Read temperature and humidity of one room's RM4."""
        return await _read_sensors(request, room.lower())

    @app.post("/v1/{room}/{appliance}/{action}")
    async def v1_action(request: Request, room: str, appliance: str, action: str) -> ActionResult:
        """Run one configured action."""
        room, appliance, action = room.lower(), appliance.lower(), action.lower()
        argv = _action_argv(request, room, appliance, action)
        device = config.rooms[room].device
        out, _, duration = await _execute(request, device, f"{room}/{appliance}/{action}", argv)
        return ActionResult(
            room=room, appliance=appliance, action=action, device=device, ok=True, duration_seconds=duration, stdout=out
        )

    @app.get("/rooms")
    async def compat_rooms() -> list[Room]:
        """``ac_api``-compatible room list."""
        listed = ((name, compat_actions(room)) for name, room in sorted(config.rooms.items()))
        return [Room(name=name, actions=actions) for name, actions in listed if actions]

    async def _compat_switch(request: Request, room: str, action: str) -> CommandResult:
        room = room.lower()
        cfg = config.rooms.get(room)
        if cfg is None or not compat_actions(cfg):
            have = sorted(name for name, r in config.rooms.items() if compat_actions(r))
            raise HTTPException(status_code=404, detail=f"unknown room {room!r}; have: {have}")
        if action not in compat_actions(cfg):
            raise HTTPException(status_code=404, detail=f"room {room!r} has no {action!r} action")
        argv = cfg.appliances[COMPAT_APPLIANCE].actions[action]
        out, _, duration = await _execute(request, cfg.device, f"{room}/{COMPAT_APPLIANCE}/{action}", argv)
        return CommandResult(room=room, action=action, ok=True, duration_seconds=duration, stdout=out)

    @app.post("/rooms/{room}/on")
    async def compat_on(request: Request, room: str) -> CommandResult:
        """``ac_api``-compatible: appliance ``ac``, action ``on``."""
        return await _compat_switch(request, room, "on")

    @app.post("/rooms/{room}/off")
    async def compat_off(request: Request, room: str) -> CommandResult:
        """``ac_api``-compatible: appliance ``ac``, action ``off``."""
        return await _compat_switch(request, room, "off")

    @app.get("/rooms/{room}/temp")
    async def compat_temp(request: Request, room: str) -> Reading:
        """``ac_api``-compatible sensor readout."""
        room = room.lower()
        cfg = config.rooms.get(room)
        if cfg is None or not compat_actions(cfg):
            have = sorted(name for name, r in config.rooms.items() if compat_actions(r))
            raise HTTPException(status_code=404, detail=f"unknown room {room!r}; have: {have}")
        return await _read_sensors(request, room)

    return app


app = typer.Typer(add_completion=False, rich_markup_mode=None)


@app.command()
def serve(
    config: Path = typer.Option(
        Path("broadlink.local.yaml"), "--config", envvar="BLREMOTE_CONFIG", help="YAML file with a blremote: section"
    ),
    listen_host: str = typer.Option("127.0.0.1", "--listen-host", envvar="BLREMOTE_LISTEN_HOST", help="bind address"),
    listen_port: int = typer.Option(8099, "--listen-port", envvar="BLREMOTE_LISTEN_PORT", help="bind port"),
    timeout: float = typer.Option(
        90.0, "--timeout", envvar="BLREMOTE_TIMEOUT", help="seconds before a command's process group is killed"
    ),
    log_level: str = typer.Option("info", "--log-level", envvar="BLREMOTE_LOG_LEVEL", help="debug/info/warning/error"),
) -> None:
    """Serve the blremote API."""
    level = log_level.upper()
    if level not in logging.getLevelNamesMapping():
        raise typer.BadParameter(f"unknown log level {log_level!r}", param_hint="--log-level")
    os.environ["LOGURU_LEVEL"] = level
    configure_logging()
    print_banner("blremote")
    config = config.expanduser()
    try:
        cfg = load_config(config)
    except ValueError as exc:
        logger.error(str(exc))
        raise typer.Exit(code=2) from exc
    logger.info(f"config {config}, command prefix {cfg.command}")
    # log_config=None keeps uvicorn on the root logger, which configure_logging intercepts into loguru.
    uvicorn.run(
        create_app(cfg, timeout, source=str(config)),
        host=listen_host,
        port=listen_port,
        log_config=None,
        access_log=level == "DEBUG",
    )


if __name__ == "__main__":
    app()
