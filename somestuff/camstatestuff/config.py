"""Configuration: packaged example ``camstate.yaml`` deep-merged with an optional ``camstate.local.yaml``."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Final, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

ENV_CONFIG_PATH: Final = "CAMSTATE_CONFIG_PATH"
ENV_LOCAL_CONFIG_PATH: Final = "CAMSTATE_CONFIG_LOCAL_PATH"
PACKAGED_CONFIG: Final = Path(__file__).with_name("camstate.yaml")
LOCAL_CONFIG_NAME: Final = "camstate.local.yaml"
CONTAINER_LOCAL_CONFIG: Final = Path("/app") / LOCAL_CONFIG_NAME

type Point = Annotated[list[int], Field(min_length=2, max_length=2)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Rect(_Model):
    x0: int
    y0: int
    x1: int
    y1: int

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.x1 <= self.x0 or self.y1 <= self.y0:
            raise ValueError("rectangle needs x1 > x0 and y1 > y0")
        return self


class Anchor(Rect):
    name: str


class Marker(Rect):
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]


class Zone(_Model):
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    x0: int
    x1: int
    contrast_open: float
    contrast_closed: float
    weight: Annotated[float, Field(ge=0.0)] = 1.0
    decisive: bool = False

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.x1 <= self.x0:
            raise ValueError(f"zone {self.name}: x1 must be greater than x0")
        if self.contrast_closed <= self.contrast_open:
            raise ValueError(f"zone {self.name}: contrast_closed must be greater than contrast_open")
        return self


class Thresholds(_Model):
    night_saturation: float
    brightness_min: float
    brightness_max: float
    anchor_quality_min: float
    anchors_good_min: int
    shift_max: int
    bar_tolerance: int
    bar_contrast_min: float
    canny_low: float
    canny_high: float
    edge_tolerance_px: int
    edges_open: float
    edges_closed: float
    p_closed_min: float
    p_not_closed_max: float
    marker_margin: Annotated[int, Field(ge=1)] = 4
    marker_tolerance: Annotated[int, Field(ge=0)] = 3
    marker_contrast_open: float = 15.0
    marker_contrast_closed: float = 30.0
    marker_contrast_max: float | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.edges_closed <= self.edges_open:
            raise ValueError("edges_closed must be greater than edges_open")
        if self.marker_contrast_closed <= self.marker_contrast_open:
            raise ValueError("marker_contrast_closed must be greater than marker_contrast_open")
        if self.marker_contrast_max is not None and self.marker_contrast_max <= self.marker_contrast_closed:
            raise ValueError("marker_contrast_max must be greater than marker_contrast_closed")
        if self.p_not_closed_max >= self.p_closed_min:
            raise ValueError("p_not_closed_max must be smaller than p_closed_min")
        return self


class DetectorConfig(_Model):
    name: str = "gate"
    roi: Rect
    zones: Annotated[list[Zone], Field(min_length=1)]
    masks: list[Annotated[list[Point], Field(min_length=3)]] = []
    anchors: list[Anchor] = []
    anchor_search_margin: Annotated[int, Field(ge=0)] = 30
    bar_rows: list[int] = []
    top_edge_row: int | None = None
    segments: Annotated[int, Field(ge=1)] = 4
    markers: list[Marker] = []
    thresholds: Thresholds

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names = [z.name for z in self.zones]
        if len(set(names)) != len(names):
            raise ValueError("zone names must be unique")
        for zone in self.zones:
            if zone.x0 < self.roi.x0 or zone.x1 > self.roi.x1:
                raise ValueError(f"zone {zone.name} lies outside the roi")
        if not self.bar_rows and self.top_edge_row is None:
            raise ValueError("configure at least one of bar_rows and top_edge_row")
        marker_names = [m.name for m in self.markers]
        if len(set(marker_names)) != len(marker_names):
            raise ValueError("marker names must be unique")
        for marker in self.markers:
            if not any(z.x0 <= (marker.x0 + marker.x1) // 2 < z.x1 for z in self.zones):
                raise ValueError(f"marker {marker.name} lies in no zone")
        return self


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Merge mappings recursively; every non-mapping value, lists included, is replaced."""
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return data


def _local_file(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    env = os.environ.get(ENV_LOCAL_CONFIG_PATH)
    if env:
        return Path(env)
    for candidate in (Path.cwd() / LOCAL_CONFIG_NAME, CONTAINER_LOCAL_CONFIG):
        if candidate.is_file():
            return candidate
    return None


def load_raw_config(path: Path | None = None, local_path: Path | None = None) -> dict[str, Any]:
    """Load the base config (argument, ``CAMSTATE_CONFIG_PATH`` or the packaged example) and merge the local file."""
    base = path or (Path(os.environ[ENV_CONFIG_PATH]) if os.environ.get(ENV_CONFIG_PATH) else PACKAGED_CONFIG)
    raw = _read_yaml(base)
    local = _local_file(local_path)
    if local is not None:
        raw = deep_merge(raw, _read_yaml(local))
    return raw


def load_detector_config(raw: Mapping[str, Any]) -> DetectorConfig:
    """Validate ``raw["detector"]``."""
    section = raw.get("detector")
    if not isinstance(section, Mapping):
        raise ValueError("config has no 'detector' section")
    return DetectorConfig.model_validate(dict(section))
