"""Typer CLI ``camstate``: collect labelled snapshots, check the ROI, classify frames, evaluate, run the service.

Frames come from files or live through :func:`somestuff.camstatestuff.source.fetch_frame`; nothing here ever switches
anything.
"""

import csv
import datetime
import re
import statistics
import time
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, cast

import cv2
import typer

from somestuff.camstatestuff import detector
from somestuff.camstatestuff.config import DetectorConfig, load_detector_config, load_raw_config

STATES: Final[tuple[detector.State, ...]] = (detector.CLOSED, detector.NOT_CLOSED, detector.UNKNOWN)
CLASSES: Final = ("closed", "not_closed")

app = typer.Typer(
    add_completion=False, no_args_is_help=True, help="Decide from a camera snapshot whether a gate is closed."
)


class Label(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    PARTIAL = "partial"
    UNCLEAR = "unclear"


EXPECTED: Final = {Label.CLOSED: detector.CLOSED, Label.OPEN: detector.NOT_CLOSED, Label.PARTIAL: detector.NOT_CLOSED}

ConfigOpt = Annotated[
    Path | None,
    typer.Option("--config", envvar="CAMSTATE_CONFIG_PATH", help="Base config replacing the packaged example."),
]
LocalConfigOpt = Annotated[
    Path | None,
    typer.Option(
        "--local-config",
        envvar="CAMSTATE_CONFIG_LOCAL_PATH",
        help="Local override file, default ./camstate.local.yaml then /app/camstate.local.yaml.",
    ),
]
ImagesDirOpt = Annotated[
    Path, typer.Option("--images-dir", envvar="CAMSTATE_IMAGES_DIR", help="Directory of the labelled snapshots.")
]


def _raw(config: Path | None, local_config: Path | None) -> dict[str, Any]:
    try:
        return load_raw_config(config, local_config)
    except (OSError, ValueError) as exc:
        typer.echo(f"Config not loadable: {exc}", err=True)
        raise typer.Exit(2) from exc


def _detector_config(raw: dict[str, Any]) -> DetectorConfig:
    try:
        return load_detector_config(raw)
    except ValueError as exc:
        typer.echo(f"Invalid detector config: {exc}", err=True)
        raise typer.Exit(2) from exc


def _timestamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _images_of(directory: Path, label: str) -> list[Path]:
    return sorted((directory / label).glob("*.jpg"))


def _read_image(path: Path) -> detector.Image:
    image = cv2.imread(str(path))
    if image is None:
        raise typer.BadParameter(f"image not readable: {path}")
    return cast(detector.Image, image)


def _fetch_bytes(raw: dict[str, Any]) -> bytes:
    from somestuff.camstatestuff.source import SourceError, fetch_frame

    try:
        data = fetch_frame(raw)
        detector.decode_image(data)
    except (SourceError, ValueError) as exc:
        raise _FetchError(str(exc)) from exc
    return data


class _FetchError(Exception):
    pass


def _frame(image_path: Path | None, raw: dict[str, Any]) -> detector.Image:
    if image_path is not None:
        return _read_image(image_path)
    try:
        return detector.decode_image(_fetch_bytes(raw))
    except _FetchError as exc:
        typer.echo(f"Fetch failed: {exc}", err=True)
        raise typer.Exit(1) from exc


def _references(images_dir: Path, config: DetectorConfig) -> detector.References:
    return detector.build_references([_read_image(p) for p in _images_of(images_dir, Label.CLOSED)], config)


def _table(rows: list[list[str]], right: frozenset[int] = frozenset()) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = []
    for n, row in enumerate(rows):
        cells = [c.rjust(widths[i]) if i in right else c.ljust(widths[i]) for i, c in enumerate(row)]
        out.append("  ".join(cells).rstrip())
        if n == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


def _measurements_text(measurements: dict[str, float]) -> str:
    return " ".join(f"{k}={v:.3f}" for k, v in measurements.items())


@app.command()
def snap(
    label: Annotated[Label, typer.Argument(help="Known state: closed, open, partial or unclear.")],
    every: Annotated[
        float | None, typer.Option(help="Series: seconds between snapshots until Ctrl+C or --count.")
    ] = None,
    count: Annotated[int | None, typer.Option(help="Number of snapshots of the series.")] = None,
    note: Annotated[str, typer.Option(help="Suffix for the file name, e.g. rain, car-in-front.")] = "",
    config: ConfigOpt = None,
    local_config: LocalConfigOpt = None,
    images_dir: ImagesDirOpt = Path("camstate-images.local"),
) -> None:
    """Fetch a snapshot (or a series) and store the original JPEG bytes under <images-dir>/<label>/."""
    raw = _raw(config, local_config)
    target = images_dir / label.value
    target.mkdir(parents=True, exist_ok=True)
    suffix = "_" + re.sub(r"[^A-Za-z0-9_-]+", "-", note).strip("-") if note.strip() else ""
    stored = 0
    try:
        while True:
            try:
                data = _fetch_bytes(raw)
            except _FetchError as exc:
                if every is None:
                    typer.echo(f"Fetch failed: {exc}", err=True)
                    raise typer.Exit(1) from exc
                typer.echo(f"{_timestamp()} fetch failed: {exc}", err=True)
            else:
                path = target / f"{_timestamp()}{suffix}.jpg"
                path.write_bytes(data)
                stored += 1
                typer.echo(f"{path} ({len(data) // 1024} KiB)")
            if every is None or (count is not None and stored >= count):
                break
            time.sleep(every)
    except KeyboardInterrupt:
        typer.echo(f"Interrupted after {stored} snapshot(s).")


def _crop_box(image: detector.Image, config: DetectorConfig, crop: str | None) -> tuple[int, int, int, int]:
    h, w = image.shape[:2]
    if crop:
        x0, y0, x1, y1 = (int(v) for v in crop.split(","))
    else:
        x0, y0, x1, y1 = config.roi.x0, config.roi.y0, config.roi.x1, config.roi.y1
    rx, ry = (x1 - x0) // 2, (y1 - y0) // 2
    return max(0, x0 - rx), max(0, y0 - ry), min(w, x1 + rx), min(h, y1 + ry)


@app.command()
def roi(
    image: Annotated[Path | None, typer.Option(help="Image file instead of a live fetch.")] = None,
    crop: Annotated[str | None, typer.Option(help="Crop x0,y0,x1,y1 for the enlargement.")] = None,
    config: ConfigOpt = None,
    local_config: LocalConfigOpt = None,
    images_dir: ImagesDirOpt = Path("camstate-images.local"),
) -> None:
    """Draw ROI, masks, anchors and zones onto a frame; write the overlay and an enlarged crop around the gate."""
    raw = _raw(config, local_config)
    cfg = _detector_config(raw)
    frame = _frame(image, raw)
    overlay = detector.draw_overlay(frame, cfg)
    target = images_dir / "overlay"
    target.mkdir(parents=True, exist_ok=True)
    name = _timestamp()
    full = target / f"{name}_overlay.png"
    x0, y0, x1, y1 = _crop_box(frame, cfg, crop)
    enlarged = cv2.resize(overlay[y0:y1, x0:x1], None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    small = target / f"{name}_crop.png"
    cv2.imwrite(str(full), overlay)
    cv2.imwrite(str(small), enlarged)
    typer.echo(f"Overlay: {full}")
    typer.echo(f"Crop:    {small} (x {x0}-{x1}, y {y0}-{y1}, 3x)")


@app.command()
def classify(
    image: Annotated[Path | None, typer.Option(help="Image file instead of a live fetch.")] = None,
    every: Annotated[float | None, typer.Option(help="Loop: seconds between evaluations, one line per frame.")] = None,
    save_overlay: Annotated[bool, typer.Option(help="Save an overlay per evaluation.")] = False,
    config: ConfigOpt = None,
    local_config: LocalConfigOpt = None,
    images_dir: ImagesDirOpt = Path("camstate-images.local"),
) -> None:
    """Classify one image or live frames and print state, reason, day/night and all measurements."""
    raw = _raw(config, local_config)
    cfg = _detector_config(raw)
    refs = _references(images_dir, cfg)
    try:
        while True:
            try:
                frame = _frame(image, raw)
            except typer.Exit:
                if every is None:
                    raise
            else:
                result = detector.evaluate(frame, cfg, refs)
                daytime = "night" if result.night else "day"
                if every is None:
                    typer.echo(f"State:  {result.state}\nReason: {result.reason}\nTime:   {daytime}")
                    for key, value in result.measurements.items():
                        typer.echo(f"  {key:<24} {value:.4f}")
                else:
                    line = f"{_timestamp()} {result.state:<10} {daytime:<5} {result.reason}"
                    typer.echo(f"{line} | {_measurements_text(result.measurements)}")
                if save_overlay:
                    target = images_dir / "overlay"
                    target.mkdir(parents=True, exist_ok=True)
                    cv2.imwrite(
                        str(target / f"{_timestamp()}_{result.state}.png"), detector.draw_overlay(frame, cfg, result)
                    )
            if every is None:
                break
            time.sleep(every)
    except KeyboardInterrupt:
        typer.echo("Interrupted.")


@app.command("eval")
def evaluate_all(
    csv_path: Annotated[Path | None, typer.Option("--csv", help="Write every row as CSV.")] = None,
    config: ConfigOpt = None,
    local_config: LocalConfigOpt = None,
    images_dir: ImagesDirOpt = Path("camstate-images.local"),
) -> None:
    """Evaluate all labelled images: confusion matrix, misclassifications, share unknown, measurement ranges per class.

    Closed images are evaluated leave-one-out: an image is never part of its own references.
    """
    cfg = _detector_config(_raw(config, local_config))
    closed_images = {p: _read_image(p) for p in _images_of(images_dir, Label.CLOSED)}
    refs_all = detector.build_references(list(closed_images.values()), cfg)
    rows: list[tuple[Label, Path, detector.Result]] = []
    for label in Label:
        for path in _images_of(images_dir, label.value):
            if label is Label.CLOSED:
                rest = [img for p, img in closed_images.items() if p != path]
                result = detector.evaluate(closed_images[path], cfg, detector.build_references(rest, cfg))
            else:
                result = detector.evaluate(_read_image(path), cfg, refs_all)
            rows.append((label, path, result))
    if not rows:
        typer.echo(f"No images under {images_dir}/<closed|open|partial|unclear>/", err=True)
        raise typer.Exit(1)

    matrix = [["Label \\ detected", *STATES, "total"]]
    for label in Label:
        states = [r.state for lab, _, r in rows if lab is label]
        matrix.append([label.value, *[str(states.count(s)) for s in STATES], str(len(states))])
    typer.echo("Confusion matrix (expected: open/partial = not_closed; unclear only counted)\n")
    typer.echo(_table(matrix, frozenset(range(1, 5))))

    rated = [(lab, p, r) for lab, p, r in rows if lab in EXPECTED]
    unknown = sum(1 for _, _, r in rated if r.state == detector.UNKNOWN)
    if rated:
        typer.echo(
            f"\nShare unknown (labels closed/open/partial only): {unknown}/{len(rated)} = {100 * unknown / len(rated):.1f} %"
        )
    critical = [
        (lab, p, r) for lab, p, r in rated if EXPECTED[lab] == detector.NOT_CLOSED and r.state == detector.CLOSED
    ]
    wrong = [
        (lab, p, r)
        for lab, p, r in rated
        if EXPECTED[lab] != r.state and r.state != detector.UNKNOWN and (lab, p, r) not in critical
    ]
    typer.echo("")
    if critical:
        typer.echo(f'!!! CRITICAL: {len(critical)} image(s) expected not_closed were detected as "closed" !!!')
        for lab, p, r in critical:
            typer.echo(f"  !!! {lab.value:<8} {p} | {r.reason} | {_measurements_text(r.measurements)}")
    else:
        typer.echo("Critical (expected not_closed, detected closed): 0")
    typer.echo(f"Other misclassifications: {len(wrong)}")
    for lab, p, r in wrong:
        typer.echo(f"  {lab.value:<8} -> {r.state:<10} {p} | {r.reason} | {_measurements_text(r.measurements)}")

    names = sorted({k for _, _, r in rows for k in r.measurements})
    stats = [["Measurement", "Expected", "n", "Min", "Median", "Max"]]
    for name in names:
        for klass in CLASSES:
            values = [r.measurements[name] for lab, _, r in rated if EXPECTED[lab] == klass and name in r.measurements]
            if values:
                stats.append(
                    [
                        name,
                        klass,
                        str(len(values)),
                        f"{min(values):.4f}",
                        f"{statistics.median(values):.4f}",
                        f"{max(values):.4f}",
                    ]
                )
    if len(stats) > 1:
        typer.echo("\nMeasurements per expected class (gap between the classes = threshold margin)\n")
        typer.echo(_table(stats, frozenset(range(2, 6))))

    if csv_path is not None:
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["label", "path", "state", "reason", "night", *names])
            for lab, p, r in rows:
                writer.writerow(
                    [lab.value, str(p), r.state, r.reason, int(r.night), *[r.measurements.get(k, "") for k in names]]
                )
        typer.echo(f"\nCSV: {csv_path}")


@app.command()
def run(
    once: Annotated[bool, typer.Option("--once", help="Poll and publish once, then exit.")] = False,
    config: ConfigOpt = None,
    local_config: LocalConfigOpt = None,
) -> None:
    """Run the poll service: fetch frames, evaluate, publish the state over MQTT."""
    from somestuff.camstatestuff.service import run_service

    run_service(_raw(config, local_config), once=once)


if __name__ == "__main__":
    app()
