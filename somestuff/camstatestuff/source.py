"""Frame sources: Home Assistant camera proxy or a plain snapshot URL."""

import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from somestuff.camstatestuff.settings import apply_env


class SourceError(RuntimeError):
    pass


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class HassSource(_Model):
    url: str = "http://homeassistant.local:8123"
    entity: str = "camera.example_gate"
    token: SecretStr | None = None
    token_file: Path | None = None

    def resolve_token(self) -> str:
        if self.token is not None and self.token.get_secret_value():
            return self.token.get_secret_value()
        if self.token_file is not None:
            try:
                value = self.token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise SourceError(f"cannot read token file {self.token_file}: {exc.strerror}") from exc
            if value:
                return value
        raise SourceError("source.hass needs a token (token, CAMSTATE_SOURCE__HASS__TOKEN or token_file)")


class UrlSource(_Model):
    url: str = "http://go2rtc.local:1984/api/frame.jpeg?src=example_gate"
    headers: dict[str, str] = Field(default_factory=dict)
    username: str | None = None
    password: SecretStr | None = None
    verify_tls: bool = True


class SourceConfig(_Model):
    type: Literal["hass", "url"] = "hass"
    timeout_s: Annotated[float, Field(gt=0)] = 10.0
    hass: HassSource = HassSource()
    url: UrlSource = UrlSource()

    @model_validator(mode="after")
    def _basic_auth_pair(self) -> "SourceConfig":
        if (self.url.username is None) != (self.url.password is None):
            raise ValueError("source.url needs username and password together")
        return self


def load_source_config(raw: Mapping[str, Any]) -> SourceConfig:
    section = apply_env(raw).get("source") or {}
    return SourceConfig.model_validate(section)


class FrameSource:
    def __init__(self, config: SourceConfig, client: httpx.Client | None = None) -> None:
        self._config = config
        if config.type == "hass":
            self._url = f"{config.hass.url.rstrip('/')}/api/camera_proxy/{config.hass.entity}"
            self._headers = {"Authorization": f"Bearer {config.hass.resolve_token()}"}
            self._auth: httpx.BasicAuth | None = None
            verify = True
        else:
            self._url = config.url.url
            self._headers = dict(config.url.headers)
            pw = config.url.password
            self._auth = (
                httpx.BasicAuth(config.url.username, pw.get_secret_value())
                if config.url.username is not None and pw is not None
                else None
            )
            verify = config.url.verify_tls
        self._client = client or httpx.Client(timeout=config.timeout_s, verify=verify, follow_redirects=True)
        self._owns_client = client is None

    def fetch(self) -> bytes:
        try:
            response = self._client.get(
                self._url, headers=self._headers, auth=self._auth, timeout=self._config.timeout_s
            )
        except httpx.HTTPError as exc:
            raise SourceError(f"{self._config.type} source request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise SourceError(f"{self._config.type} source answered HTTP {response.status_code}")
        if not response.content:
            raise SourceError(f"{self._config.type} source returned an empty body")
        return response.content

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


_cache_lock = threading.Lock()
_cached: tuple[str, FrameSource] | None = None


def fetch_frame(raw_config: Mapping[str, Any]) -> bytes:
    """Fetch one JPEG frame; the HTTP client is reused while the source config stays the same."""
    global _cached
    config = load_source_config(raw_config)
    key = json.dumps(config.model_dump(mode="json"), sort_keys=True) + (
        config.hass.resolve_token() if config.type == "hass" else ""
    )
    with _cache_lock:
        if _cached is None or _cached[0] != key:
            if _cached is not None:
                _cached[1].close()
            _cached = (key, FrameSource(config))
        source = _cached[1]
    return source.fetch()
