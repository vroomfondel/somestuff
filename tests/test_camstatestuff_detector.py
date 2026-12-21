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
