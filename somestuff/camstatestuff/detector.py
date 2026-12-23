"""Image analysis: decide from a camera frame whether a gate is closed.

Pure OpenCV, no network and no CLI. Per frame: align on fixed anchors, cut the gate-leaf ROI with masks, score each
zone from 0 ("open") to 1 ("closed") from bar contrast and, with references, edge similarity to closed frames, then
apply a boolean rule: ``closed`` needs every zone at ``p_closed_min`` or above, ``not_closed`` follows as soon as a
decisive zone is at ``p_not_closed_max`` or below, everything else is ``unknown``. On night frames, bright spots at
configured ``markers`` (retroreflective foil on the leaf) can raise a zone score that the bars no longer carry.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast

import cv2
import numpy
import numpy.typing

from somestuff.camstatestuff.config import Anchor, DetectorConfig, Marker, Zone

type Image = numpy.typing.NDArray[numpy.uint8]
type Gray = numpy.typing.NDArray[numpy.uint8]
type State = Literal["closed", "not_closed", "unknown"]

CLOSED: State = "closed"
NOT_CLOSED: State = "not_closed"
UNKNOWN: State = "unknown"
MISSING = -1.0

_BAR_OFFSET = 4
_MIN_VALID_PX = 8


@dataclass(frozen=True)
class Group:
    """Reference data of one time of day: anchor templates, edge images of aligned closed frames, validity mask."""

    templates: list[Gray]
    edges: list[Gray]
    mask: Gray


@dataclass(frozen=True)
class References:
    """References built from closed frames, one group per time of day (``day``/``night``), only those present."""

    groups: dict[str, Group]
    count: int


@dataclass(frozen=True)
class Result:
    """Outcome for one frame; missing measurements are ``MISSING``."""

    state: State
    reason: str
    measurements: dict[str, float]
    night: bool


@dataclass(frozen=True)
class _ZoneScore:
    p: float
    contrast: float
    edges: float


def decode_image(data: bytes) -> Image:
    """Decode JPEG/PNG bytes to a BGR image; raises ``ValueError`` if the data is not an image."""
    image = cv2.imdecode(numpy.frombuffer(data, dtype=numpy.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("data is not a decodable image")
    return cast(Image, image)


def _saturation(image: Image) -> float:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    return float(hsv[:, :, 1].mean())


def _is_night(image: Image, config: DetectorConfig) -> bool:
    return _saturation(image) < config.thresholds.night_saturation


def _gray(image: Image) -> Gray:
    return cast(Gray, cv2.cvtColor(image, cv2.COLOR_BGR2GRAY))


def _clahe(gray: Gray) -> Gray:
    return cast(Gray, cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray))


def _group_key(night: bool) -> str:
    return "night" if night else "day"


def _anchor_crop(gray: Gray, anchor: Anchor) -> Gray:
    return gray[anchor.y0 : anchor.y1, anchor.x0 : anchor.x1].copy()


def _find_anchor(gray: Gray, anchor: Anchor, template: Gray, margin: int) -> tuple[int, int, float]:
    height, width = gray.shape
    wx0 = max(0, anchor.x0 - margin)
    wy0 = max(0, anchor.y0 - margin)
    wx1 = min(width, anchor.x1 + margin)
    wy1 = min(height, anchor.y1 + margin)
    window = gray[wy0:wy1, wx0:wx1]
    if window.shape[0] < template.shape[0] or window.shape[1] < template.shape[1]:
        return 0, 0, 0.0
    match = cv2.matchTemplate(window, template, cv2.TM_CCOEFF_NORMED)
    _, quality, _, loc = cv2.minMaxLoc(match)
    return wx0 + int(loc[0]) - anchor.x0, wy0 + int(loc[1]) - anchor.y0, float(quality)


def _align(gray: Gray, templates: list[Gray], config: DetectorConfig) -> tuple[int, int, float, int]:
    """Return shift x, shift y (median over good anchors), median quality of all anchors, number of good anchors."""
    found = [
        _find_anchor(gray, a, t, config.anchor_search_margin) for a, t in zip(config.anchors, templates, strict=True)
    ]
    good = [f for f in found if f[2] >= config.thresholds.anchor_quality_min]
    quality = float(numpy.median([f[2] for f in found])) if found else 0.0
    if not good:
        return 0, 0, quality, 0
    dx = round(float(numpy.median([f[0] for f in good])))
    dy = round(float(numpy.median([f[1] for f in good])))
    return dx, dy, quality, len(good)


def _roi_crop(gray: Gray, config: DetectorConfig, dx: int, dy: int) -> Gray | None:
    roi = config.roi
    x0, x1 = roi.x0 + dx, roi.x1 + dx
    y0, y1 = roi.y0 + dy, roi.y1 + dy
    if x0 < 0 or y0 < 0 or x1 > gray.shape[1] or y1 > gray.shape[0]:
        return None
    return gray[y0:y1, x0:x1].copy()


def _valid_mask(config: DetectorConfig, margin_px: int) -> Gray:
    """Validity mask in ROI size (255 = evaluate), polygons blanked and optionally grown by ``margin_px``."""
    roi = config.roi
    mask: Gray = numpy.full((roi.y1 - roi.y0, roi.x1 - roi.x0), 255, dtype=numpy.uint8)
    for polygon in config.masks:
        points = numpy.array([[x - roi.x0, y - roi.y0] for x, y in polygon], dtype=numpy.int32)
        cv2.fillPoly(mask, [points], 0)
    if margin_px > 0:
        blocked = cv2.dilate(255 - mask, numpy.ones((2 * margin_px + 1, 2 * margin_px + 1), dtype=numpy.uint8))
        mask = cast(Gray, 255 - blocked)
    return mask


def _edges(crop: Gray, config: DetectorConfig) -> Gray:
    smooth = cv2.GaussianBlur(_clahe(crop), (3, 3), 0)
    return cast(Gray, cv2.Canny(smooth, config.thresholds.canny_low, config.thresholds.canny_high))


def _edge_similarity(test: Gray, reference: Gray, mask: Gray, config: DetectorConfig) -> float:
    """Masked, shift-tolerant F1 of precision and coverage between two edge images."""
    tol = config.thresholds.edge_tolerance_px
    kernel: Gray = numpy.ones((2 * tol + 1, 2 * tol + 1), dtype=numpy.uint8)
    valid = mask > 0
    t = (test > 0) & valid
    r = (reference > 0) & valid
    if not t.any() or not r.any():
        return 0.0
    r_thick = cv2.dilate(reference, kernel) > 0
    t_thick = cv2.dilate(test, kernel) > 0
    precision = float((t & r_thick).sum()) / float(t.sum())
    coverage = float((r & t_thick).sum()) / float(r.sum())
    if precision + coverage == 0.0:
        return 0.0
    return 2.0 * precision * coverage / (precision + coverage)


def _bar_measurement(crop: Gray, mask: Gray, config: DetectorConfig) -> tuple[list[float], float]:
    """Contrast per expected bar (median over column segments) and of the top edge; ``MISSING`` without data."""
    roi = config.roi
    tol = config.thresholds.bar_tolerance
    d = _BAR_OFFSET
    smooth = _clahe(crop).astype(numpy.float32)
    valid = (mask > 0).astype(numpy.float32)
    bounds = numpy.linspace(0, crop.shape[1], config.segments + 1).astype(int)
    targets = [y - roi.y0 for y in config.bar_rows]
    top_target = None if config.top_edge_row is None else config.top_edge_row - roi.y0
    contrasts: list[list[float]] = [[] for _ in targets]
    top: list[float] = []
    for s in range(len(bounds) - 1):
        cols = slice(int(bounds[s]), int(bounds[s + 1]))
        count = valid[:, cols].sum(axis=1)
        total = (smooth[:, cols] * valid[:, cols]).sum(axis=1)
        profile = numpy.where(count >= _MIN_VALID_PX, total / numpy.maximum(count, 1.0), numpy.nan)
        n = len(profile)
        for i, target in enumerate(targets):
            values = [
                float(profile[y] - 0.5 * (profile[y - d] + profile[y + d]))
                for y in range(max(d, target - tol), min(n - d, target + tol + 1))
            ]
            values = [v for v in values if not numpy.isnan(v)]
            if values:
                contrasts[i].append(max(values))
        if top_target is None:
            continue
        steps: list[float] = []
        for y in range(top_target - tol, top_target + tol + 1):
            if y - d - 2 < 0 or y + d + 3 > n:
                continue
            above = profile[y - d - 2 : y - 1]
            below = profile[y + 2 : y + d + 3]
            if numpy.isnan(above).all() or numpy.isnan(below).all():
                continue
            steps.append(abs(float(numpy.nanmean(above)) - float(numpy.nanmean(below))))
        if steps:
            top.append(max(steps))
    per_bar = [float(numpy.median(c)) if len(c) >= 2 else MISSING for c in contrasts]
    return per_bar, float(numpy.median(top)) if len(top) >= 2 else MISSING


def _marker_contrast(gray: Gray, marker: Marker, margin: int, tolerance: int) -> float:
    """Brightest part of the marker rectangle minus the median of the rows directly above and below it.

    Measured at the nominal position, best of all shifts up to ``tolerance`` pixels. The anchor shift is not applied:
    template matching locks onto arbitrary offsets in dark frames, where the markers are the only structure left.
    """
    if (
        marker.x0 - tolerance < 0
        or marker.y0 - tolerance - margin < 0
        or marker.x1 + tolerance > gray.shape[1]
        or marker.y1 + tolerance + margin > gray.shape[0]
    ):
        return MISSING
    best = MISSING
    for oy in range(-tolerance, tolerance + 1):
        y0, y1 = marker.y0 + oy, marker.y1 + oy
        for ox in range(-tolerance, tolerance + 1):
            x0, x1 = marker.x0 + ox, marker.x1 + ox
            inner = gray[y0:y1, x0:x1]
            ring = numpy.concatenate([gray[y0 - margin : y0, x0:x1].ravel(), gray[y1 : y1 + margin, x0:x1].ravel()])
            best = max(best, float(numpy.percentile(inner, 98)) - float(numpy.median(ring)))
    return best


def _marker_scores(
    gray: Gray, config: DetectorConfig
) -> tuple[dict[str, float], dict[str, float], dict[str, list[str]]]:
    """Contrast per marker, mean contrast per zone with measurable markers, and too bright markers per zone.

    A zone with a marker above ``marker_contrast_max`` gets no mean: foil is never that bright, a lamp is.
    """
    per_marker: dict[str, float] = {}
    per_zone: dict[str, list[float]] = {}
    glare: dict[str, list[str]] = {}
    t = config.thresholds
    for marker in config.markers:
        value = _marker_contrast(gray, marker, t.marker_margin, t.marker_tolerance)
        per_marker[marker.name] = value
        if value == MISSING:
            continue
        center = (marker.x0 + marker.x1) // 2
        zone = next(z for z in config.zones if z.x0 <= center < z.x1)
        if t.marker_contrast_max is not None and value > t.marker_contrast_max:
            glare.setdefault(zone.name, []).append(marker.name)
        per_zone.setdefault(zone.name, []).append(value)
    means = {name: float(numpy.mean(values)) for name, values in per_zone.items() if name not in glare}
    return per_marker, means, glare


def build_references(images: Sequence[Image], config: DetectorConfig) -> References:
    """Build anchor templates and reference edges from closed frames, split by day and night; empty input is allowed."""
    grays: dict[str, list[Gray]] = {"day": [], "night": []}
    for image in images:
        grays[_group_key(_is_night(image, config))].append(_gray(image))
    groups: dict[str, Group] = {}
    for name, frames in grays.items():
        if not frames:
            continue
        templates: list[Gray] = [
            numpy.median(numpy.stack([_anchor_crop(g, a) for g in frames]), axis=0).astype(numpy.uint8)
            for a in config.anchors
        ]
        edges: list[Gray] = []
        for gray in frames:
            dx, dy, _, good = _align(gray, templates, config)
            if good < config.thresholds.anchors_good_min:
                continue
            crop = _roi_crop(gray, config, dx, dy)
            if crop is not None:
                edges.append(_edges(crop, config))
        groups[name] = Group(templates, edges, _valid_mask(config, config.thresholds.edge_tolerance_px + 2))
    return References(groups, len(images))


def _base_measurements(config: DetectorConfig) -> dict[str, float]:
    base: dict[str, float] = {
        "brightness": MISSING,
        "saturation": MISSING,
        "shift_x": 0.0,
        "shift_y": 0.0,
        "anchor_quality": MISSING,
        "anchors_good": 0.0,
        "edge_similarity": MISSING,
        "bars_found": MISSING,
    }
    for i in range(1, len(config.bar_rows) + 1):
        base[f"bar_contrast_{i}"] = MISSING
    base["top_edge_contrast"] = MISSING
    for marker in config.markers:
        base[f"marker_{marker.name}"] = MISSING
    marker_zones = {z.name for z in config.zones for m in config.markers if z.x0 <= (m.x0 + m.x1) // 2 < z.x1}
    for zone in config.zones:
        base[f"contrast_{zone.name}"] = MISSING
        base[f"edges_{zone.name}"] = MISSING
        if zone.name in marker_zones:
            base[f"markers_{zone.name}"] = MISSING
        base[f"p_{zone.name}"] = MISSING
    base["p_min"] = MISSING
    base["p_weighted"] = MISSING
    return base


def _ramp(value: float, low: float, high: float) -> float:
    return min(1.0, max(0.0, (value - low) / (high - low)))


def _zone_score(crop: Gray, zone: Zone, group: Group | None, config: DetectorConfig) -> _ZoneScore:
    cols = slice(zone.x0 - config.roi.x0, zone.x1 - config.roi.x0)
    per_bar, top = _bar_measurement(crop[:, cols].copy(), _valid_mask(config, 0)[:, cols].copy(), config)
    values = [v for v in [*per_bar, top] if v != MISSING]
    if not values:
        return _ZoneScore(MISSING, MISSING, MISSING)
    contrast = float(numpy.mean(values))
    p = _ramp(contrast, zone.contrast_open, zone.contrast_closed)
    if group is None or not group.edges:
        return _ZoneScore(p, contrast, MISSING)
    edges = _edges(crop, config)[:, cols].copy()
    mask = group.mask[:, cols].copy()
    similarity = max(_edge_similarity(edges, ref[:, cols].copy(), mask, config) for ref in group.edges)
    t = config.thresholds
    return _ZoneScore(min(p, _ramp(similarity, t.edges_open, t.edges_closed)), contrast, similarity)


def evaluate(image: Image, config: DetectorConfig, references: References) -> Result:
    """Evaluate one BGR frame; dark, overexposed, shifted or occluded frames yield ``unknown``, never a guessed ``closed``."""
    t = config.thresholds
    night = _is_night(image, config)
    gray = _gray(image)
    roi = config.roi
    brightness = float(gray[roi.y0 : roi.y1, roi.x0 : roi.x1].mean())
    mw = _base_measurements(config)
    mw.update(brightness=brightness, saturation=_saturation(image))
    if brightness < t.brightness_min:
        return Result(UNKNOWN, "roi too dark", mw, night)
    if brightness > t.brightness_max:
        return Result(UNKNOWN, "roi overexposed", mw, night)

    group = references.groups.get(_group_key(night))
    dx = dy = 0
    if group is not None and config.anchors:
        dx, dy, quality, good = _align(gray, group.templates, config)
        mw.update(shift_x=float(dx), shift_y=float(dy), anchor_quality=quality, anchors_good=float(good))
        if good < t.anchors_good_min:
            return Result(
                UNKNOWN, f"anchors not found ({good} good, quality {quality:.2f}), occluded or shifted", mw, night
            )
        if max(abs(dx), abs(dy)) > t.shift_max:
            return Result(UNKNOWN, f"image shift too large ({dx}, {dy})", mw, night)

    crop = _roi_crop(gray, config, dx, dy)
    if crop is None:
        return Result(UNKNOWN, "roi leaves the image", mw, night)

    per_bar, top = _bar_measurement(crop, _valid_mask(config, 0), config)
    valid = [c for c in per_bar if c != MISSING]
    mw.update(top_edge_contrast=top, bars_found=float(sum(1 for c in valid if c >= t.bar_contrast_min)))
    for i, contrast in enumerate(per_bar, start=1):
        mw[f"bar_contrast_{i}"] = contrast
    if group is not None and group.edges:
        edges = _edges(crop, config)
        mw["edge_similarity"] = max(_edge_similarity(edges, ref, group.mask, config) for ref in group.edges)

    scores: dict[str, _ZoneScore] = {}
    for zone in config.zones:
        score = _zone_score(crop, zone, group, config)
        scores[zone.name] = score
        mw[f"contrast_{zone.name}"] = score.contrast
        mw[f"edges_{zone.name}"] = score.edges
        mw[f"p_{zone.name}"] = score.p

    measured = {z.name: scores[z.name].p for z in config.zones if scores[z.name].p != MISSING}
    by_marker = False
    glare: dict[str, list[str]] = {}
    if night and config.markers:
        per_marker, per_zone, glare = _marker_scores(gray, config)
        for name, value in per_marker.items():
            mw[f"marker_{name}"] = value
        for name, value in per_zone.items():
            mw[f"markers_{name}"] = value
            p_marker = _ramp(value, t.marker_contrast_open, t.marker_contrast_closed)
            if p_marker > measured.get(name, MISSING):
                measured[name] = p_marker
                mw[f"p_{name}"] = p_marker
                by_marker = True
    if len(measured) == len(config.zones):
        mw["p_min"] = min(measured.values())
        weight = sum(z.weight for z in config.zones)
        if weight > 0:
            mw["p_weighted"] = sum(z.weight * measured[z.name] for z in config.zones) / weight

    source = (
        "" if all(s.edges != MISSING for s in scores.values() if s.p != MISSING) else " (no reference, contrast only)"
    )
    if by_marker:
        source += " (night markers)"
    if glare:
        source += f" (marker too bright: {', '.join(n for names in glare.values() for n in names)})"
    decisive = [z for z in config.zones if z.decisive]
    open_zones = [z.name for z in decisive if z.name in measured and measured[z.name] <= t.p_not_closed_max]
    if open_zones:
        detail = ", ".join(f"p_{n} {measured[n]:.2f}" for n in open_zones)
        return Result(NOT_CLOSED, f"decisive zone open ({detail}){source}", mw, night)
    blind = [z.name for z in config.zones if z.name not in measured]
    if blind:
        kind = "decisive zone" if any(z.decisive and z.name in blind for z in config.zones) else "zone"
        return Result(UNKNOWN, f"{kind} not measurable ({', '.join(blind)}, masked)", mw, night)
    summary = ", ".join(f"{n} {p:.2f}" for n, p in measured.items())
    if min(measured.values()) >= t.p_closed_min:
        return Result(CLOSED, f"all zones closed ({summary}){source}", mw, night)
    return Result(UNKNOWN, f"zones ambiguous ({summary}){source}", mw, night)


def draw_overlay(image: Image, config: DetectorConfig, result: Result | None = None) -> Image:
    """Draw ROI, masks, anchors, bar rows, zone borders and optionally the state onto a copy of the frame."""
    out: Image = image.copy()
    dx = dy = 0
    if result is not None:
        dx = int(result.measurements.get("shift_x", 0.0))
        dy = int(result.measurements.get("shift_y", 0.0))
    roi = config.roi
    layer: Image = out.copy()
    for polygon in config.masks:
        points = numpy.array([[x + dx, y + dy] for x, y in polygon], dtype=numpy.int32)
        cv2.fillPoly(layer, [points], (0, 0, 255))
    out = cast(Image, cv2.addWeighted(layer, 0.4, out, 0.6, 0))
    cv2.rectangle(out, (roi.x0 + dx, roi.y0 + dy), (roi.x1 + dx, roi.y1 + dy), (0, 255, 255), 1)
    for zone in config.zones[1:]:
        cv2.line(out, (zone.x0 + dx, roi.y0 + dy), (zone.x0 + dx, roi.y1 + dy), (0, 255, 255), 1)
    for anchor in config.anchors:
        cv2.rectangle(out, (anchor.x0 + dx, anchor.y0 + dy), (anchor.x1 + dx, anchor.y1 + dy), (255, 128, 0), 1)
    for y in config.bar_rows:
        cv2.line(out, (roi.x0 + dx, y + dy), (roi.x1 + dx, y + dy), (0, 255, 0), 1)
    for marker in config.markers:
        cv2.rectangle(out, (marker.x0, marker.y0), (marker.x1, marker.y1), (255, 255, 0), 1)
    if config.top_edge_row is not None:
        top = config.top_edge_row + dy
        cv2.line(out, (roi.x0 + dx, top), (roi.x1 + dx, top), (255, 0, 255), 1)
    if result is not None:
        color = {CLOSED: (0, 200, 0), NOT_CLOSED: (0, 0, 255)}.get(result.state, (0, 200, 255))
        origin = (max(10, roi.x0 - 120), max(20, roi.y0 - 30))
        cv2.putText(out, f"{result.state}: {result.reason}", origin, cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    return out
