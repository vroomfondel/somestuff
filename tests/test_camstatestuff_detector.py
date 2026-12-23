import cv2
import numpy
import pytest

from somestuff.camstatestuff import detector
from somestuff.camstatestuff.config import DetectorConfig, load_detector_config

WIDTH, HEIGHT = 320, 240
PANEL = (60, 70, 220, 160)


def _config() -> DetectorConfig:
    return load_detector_config(
        {
            "detector": {
                "roi": {"x0": 60, "y0": 60, "x1": 220, "y1": 170},
                "zones": [
                    {"name": "left", "x0": 60, "x1": 140, "contrast_open": 20, "contrast_closed": 60, "weight": 0.4},
                    {
                        "name": "right",
                        "x0": 140,
                        "x1": 220,
                        "contrast_open": 20,
                        "contrast_closed": 60,
                        "weight": 0.6,
                        "decisive": True,
                    },
                ],
                "masks": [[[90, 100], [100, 100], [100, 170], [90, 170]]],
                "anchors": [
                    {"name": "a", "x0": 20, "y0": 70, "x1": 52, "y1": 150},
                    {"name": "b", "x0": 228, "y0": 70, "x1": 260, "y1": 150},
                ],
                "anchor_search_margin": 12,
                "bar_rows": [85, 110, 135],
                "top_edge_row": 70,
                "segments": 4,
                "thresholds": {
                    "night_saturation": 5.0,
                    "brightness_min": 6.0,
                    "brightness_max": 235.0,
                    "anchor_quality_min": 0.5,
                    "anchors_good_min": 2,
                    "shift_max": 10,
                    "bar_tolerance": 3,
                    "bar_contrast_min": 30.0,
                    "canny_low": 30.0,
                    "canny_high": 90.0,
                    "edge_tolerance_px": 2,
                    "edges_open": 0.5,
                    "edges_closed": 0.9,
                    "p_closed_min": 0.5,
                    "p_not_closed_max": 0.3,
                },
            }
        }
    )


def _background() -> detector.Image:
    rng = numpy.random.default_rng(7)
    noise = rng.integers(60, 200, size=(HEIGHT, WIDTH, 3), dtype=numpy.uint8)
    smooth = cv2.GaussianBlur(noise, (0, 0), 1.5)
    tint = numpy.array([1.0, 0.9, 0.7])
    return numpy.clip(smooth * tint, 0, 255).astype(numpy.uint8)


def _scene(right_closed: bool = True, seed: int = 0) -> detector.Image:
    image = _background()
    x0, y0, x1, y1 = PANEL
    right_start = 140
    image[y0:y1, x0:right_start] = (50, 45, 40)
    if right_closed:
        image[y0:y1, right_start:x1] = (50, 45, 40)
    for row in (85, 110, 135):
        image[row - 1 : row + 2, x0:right_start] = (210, 205, 200)
        if right_closed:
            image[row - 1 : row + 2, right_start:x1] = (210, 205, 200)
    image[y0 - 1 : y0 + 1, x0:x1] = (230, 225, 220)
    rng = numpy.random.default_rng(seed)
    jitter = rng.normal(0, 2.0, size=image.shape)
    return numpy.clip(image.astype(numpy.float64) + jitter, 0, 255).astype(numpy.uint8)


def _references(config: DetectorConfig) -> detector.References:
    return detector.build_references([_scene(seed=s) for s in (1, 2, 3)], config)


def test_closed_without_references() -> None:
    config = _config()
    result = detector.evaluate(_scene(), config, detector.build_references([], config))
    assert result.state == detector.CLOSED, result.reason
    assert result.measurements["p_left"] == pytest.approx(1.0)
    assert result.measurements["edges_right"] == detector.MISSING


def test_closed_with_references() -> None:
    config = _config()
    result = detector.evaluate(_scene(seed=9), config, _references(config))
    assert result.state == detector.CLOSED, result.reason
    assert result.measurements["p_min"] >= 0.5
    assert result.measurements["p_weighted"] == pytest.approx(1.0, abs=0.01)
    assert result.measurements["anchors_good"] == 2


def test_right_zone_open_is_not_closed() -> None:
    config = _config()
    for refs in (detector.build_references([], config), _references(config)):
        result = detector.evaluate(_scene(right_closed=False, seed=9), config, refs)
        assert result.state == detector.NOT_CLOSED, result.reason
        assert result.measurements["p_right"] <= 0.3
        assert result.measurements["p_left"] > 0.5


def test_non_decisive_zone_open_is_unknown_not_closed() -> None:
    config = _config()
    image = _scene()
    image[70:160, 60:140] = _background()[70:160, 60:140]
    result = detector.evaluate(image, config, detector.build_references([], config))
    assert result.state == detector.UNKNOWN
    assert result.measurements["p_right"] > 0.5


def test_too_dark_is_unknown() -> None:
    config = _config()
    dark = (_scene() * 0.01).astype(numpy.uint8)
    result = detector.evaluate(dark, config, _references(config))
    assert result.state == detector.UNKNOWN
    assert "dark" in result.reason


def test_overexposed_is_unknown() -> None:
    config = _config()
    bright = numpy.full((HEIGHT, WIDTH, 3), 250, dtype=numpy.uint8)
    assert detector.evaluate(bright, config, _references(config)).state == detector.UNKNOWN


def test_shifted_image_is_aligned() -> None:
    config = _config()
    shifted = numpy.roll(_scene(seed=9), shift=(3, 4), axis=(0, 1))
    result = detector.evaluate(shifted, config, _references(config))
    assert (result.measurements["shift_x"], result.measurements["shift_y"]) == (4.0, 3.0)
    assert result.state == detector.CLOSED, result.reason


def test_shift_beyond_limit_is_unknown() -> None:
    config = _config()
    shifted = numpy.roll(_scene(seed=9), shift=(0, 11), axis=(0, 1))
    result = detector.evaluate(shifted, config, _references(config))
    assert result.state == detector.UNKNOWN


def test_occluded_is_not_closed() -> None:
    config = _config()
    image = _scene(seed=9)
    image[40:190, 10:270] = (120, 118, 116)
    result = detector.evaluate(image, config, _references(config))
    assert result.state != detector.CLOSED


def test_occluded_anchor_is_unknown() -> None:
    config = _config()
    image = _scene(seed=9)
    image[60:160, 15:56] = (120, 118, 116)
    result = detector.evaluate(image, config, _references(config))
    assert result.state == detector.UNKNOWN
    assert "anchors" in result.reason


def test_zone_names_drive_measurement_keys() -> None:
    config = _config()
    result = detector.evaluate(_scene(), config, detector.build_references([], config))
    for key in ("p_left", "p_right", "contrast_left", "edges_left", "p_min", "p_weighted", "bar_contrast_3"):
        assert key in result.measurements
    assert "bar_contrast_4" not in result.measurements


def test_overlay_keeps_shape_and_marks_the_frame() -> None:
    config = _config()
    image = _scene()
    result = detector.evaluate(image, config, detector.build_references([], config))
    overlay = detector.draw_overlay(image, config, result)
    assert overlay.shape == image.shape
    assert (overlay != image).any()
    assert detector.draw_overlay(image, config).shape == image.shape


def test_decode_image_roundtrip_and_error() -> None:
    ok, buffer = cv2.imencode(".jpg", _scene())
    assert ok
    assert detector.decode_image(buffer.tobytes()).shape == (HEIGHT, WIDTH, 3)
    with pytest.raises(ValueError):
        detector.decode_image(b"not an image")


MARKERS = [
    {"name": "l1", "x0": 70, "y0": 83, "x1": 84, "y1": 88},
    {"name": "r1", "x0": 150, "y0": 83, "x1": 164, "y1": 88},
    {"name": "r2", "x0": 190, "y0": 108, "x1": 204, "y1": 113},
]


def _marker_config(**thresholds: float) -> DetectorConfig:
    data = _config().model_dump()
    data["markers"] = MARKERS
    data["thresholds"].update(thresholds)
    return DetectorConfig.model_validate(data)


def _night_scene(lit: tuple[str, ...]) -> detector.Image:
    rng = numpy.random.default_rng(3)
    image = numpy.repeat(rng.integers(8, 14, size=(HEIGHT, WIDTH, 1), dtype=numpy.uint8), 3, axis=2)
    for marker in MARKERS:
        if marker["name"] in lit:
            image[int(marker["y0"]) + 1 : int(marker["y1"]) - 1, int(marker["x0"]) + 2 : int(marker["x1"]) - 2] = 90
    return image


def test_night_markers_in_all_zones_are_closed() -> None:
    config = _marker_config()
    result = detector.evaluate(_night_scene(("l1", "r1", "r2")), config, detector.build_references([], config))
    assert result.night
    assert result.state == detector.CLOSED, result.reason
    assert "night markers" in result.reason
    assert result.measurements["marker_r1"] > 60
    assert result.measurements["markers_right"] > 60
    assert result.measurements["p_right"] == pytest.approx(1.0)


def test_night_markers_missing_in_decisive_zone_is_not_closed() -> None:
    config = _marker_config()
    result = detector.evaluate(_night_scene(("l1",)), config, detector.build_references([], config))
    assert result.state == detector.NOT_CLOSED, result.reason
    assert result.measurements["p_left"] == pytest.approx(1.0)
    assert result.measurements["markers_right"] < 10
    assert result.measurements["p_right"] <= 0.3


def test_night_marker_score_is_the_zone_mean() -> None:
    config = _marker_config(marker_contrast_open=20.0, marker_contrast_closed=100.0)
    result = detector.evaluate(_night_scene(("l1", "r1")), config, detector.build_references([], config))
    mw = result.measurements
    assert mw["markers_right"] == pytest.approx((mw["marker_r1"] + mw["marker_r2"]) / 2)
    assert 0.0 < mw["p_right"] < 0.5


def test_markers_are_ignored_by_day() -> None:
    config = _marker_config()
    plain = _config()
    for scene in (_scene(), _scene(right_closed=False, seed=9)):
        with_markers = detector.evaluate(scene, config, detector.build_references([], config))
        without = detector.evaluate(scene, plain, detector.build_references([], plain))
        assert not with_markers.night
        assert with_markers.state == without.state
        assert with_markers.measurements["marker_r1"] == detector.MISSING
        assert with_markers.measurements["markers_right"] == detector.MISSING
        assert with_markers.measurements["p_right"] == without.measurements["p_right"]
        assert "marker_r1" not in without.measurements


def test_marker_config_is_validated() -> None:
    data = _config().model_dump()
    data["markers"] = [{"name": "far", "x0": 240, "y0": 83, "x1": 250, "y1": 88}]
    with pytest.raises(ValueError, match="lies in no zone"):
        DetectorConfig.model_validate(data)
    with pytest.raises(ValueError, match="marker_contrast_closed"):
        _marker_config(marker_contrast_open=30.0, marker_contrast_closed=30.0)


def _night_anchor_scene(lit: tuple[str, ...], anchor_shift: tuple[int, int] = (0, 0)) -> detector.Image:
    image = _night_scene(lit)
    rng = numpy.random.default_rng(11)
    dx, dy = anchor_shift
    for anchor in _config().anchors:
        height, width = anchor.y1 - anchor.y0, anchor.x1 - anchor.x0
        texture = numpy.repeat(rng.integers(20, 200, size=(height, width, 1), dtype=numpy.uint8), 3, axis=2)
        image[anchor.y0 + dy : anchor.y1 + dy, anchor.x0 + dx : anchor.x1 + dx] = texture
    return image


def test_night_markers_ignore_the_anchor_shift() -> None:
    config = _marker_config()
    lit = ("l1", "r1", "r2")
    references = detector.build_references([_night_anchor_scene(lit) for _ in range(3)], config)
    assert "night" in references.groups
    result = detector.evaluate(_night_anchor_scene(lit, anchor_shift=(6, -5)), config, references)
    assert result.measurements["shift_x"] == 6
    assert result.measurements["shift_y"] == -5
    assert result.state == detector.CLOSED, result.reason
    assert result.measurements["markers_right"] > 60


def test_night_marker_tolerance_bounds_the_search() -> None:
    config = _marker_config(marker_tolerance=3)
    near = numpy.roll(_night_scene(("l1", "r1", "r2")), (2, -2), axis=(0, 1))
    far = numpy.roll(_night_scene(("l1", "r1", "r2")), (9, 0), axis=(0, 1))
    references = detector.build_references([], config)
    assert detector.evaluate(near, config, references).state == detector.CLOSED
    result = detector.evaluate(far, config, references)
    assert result.state == detector.NOT_CLOSED, result.reason
    assert result.measurements["markers_right"] < 10


def test_night_marker_above_the_maximum_does_not_score_its_zone() -> None:
    image = _night_scene(("l1", "r1", "r2"))
    image[84:87, 152:162] = 250
    references = detector.build_references([], _config())
    unbounded = detector.evaluate(image, _marker_config(), references)
    assert unbounded.state == detector.CLOSED
    result = detector.evaluate(image, _marker_config(marker_contrast_max=150.0), references)
    assert result.state == detector.NOT_CLOSED, result.reason
    assert "marker too bright: r1" in result.reason
    assert result.measurements["marker_r1"] > 150
    assert result.measurements["markers_right"] == detector.MISSING
    assert result.measurements["p_left"] == pytest.approx(1.0)


def test_marker_maximum_is_validated() -> None:
    with pytest.raises(ValueError, match="marker_contrast_max"):
        _marker_config(marker_contrast_closed=30.0, marker_contrast_max=30.0)
