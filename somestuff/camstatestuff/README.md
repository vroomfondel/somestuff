# camstatestuff

Decide from a camera snapshot whether a swing gate is closed. A small OpenCV detector (CPU only, a few milliseconds per frame), a Typer CLI to collect labelled snapshots and tune the thresholds, and a poll service that publishes the state over MQTT with Home Assistant discovery.

The detector never guesses: a frame that is too dark, overexposed, shifted, occluded or ambiguous is `unknown`, never `closed`. It is meant as an indicator or reminder ("the gate is still open"); for anything safety-relevant, add a contact sensor.

```bash
pip install somestuff-camstatestuff
camstate --help
```

The shipped `camstate.yaml` describes a neutral *example gate*. Describe your own gate in `camstate.local.yaml` (see [Configuration](#configuration)).

## Method

For every frame:

1. **Day or night:** mean HSV saturation; infrared night frames are practically grey (`night_saturation`). References are kept per time of day.
2. **Plausibility:** an ROI that is too dark or overexposed (`brightness_min` / `brightness_max`) is `unknown`.
3. **Align:** the `anchors` (fixed, unmoving image regions) are averaged into templates from the closed reference images and searched with template matching within `anchor_search_margin` pixels of their nominal position. The median shift moves ROI, masks and bar rows. Too few good anchors or a shift above `shift_max` is `unknown`. Without closed references this step is skipped.
4. **Cut:** only the gate leaf (`roi`) is evaluated, grey scale with local contrast equalisation (CLAHE); `masks` (bollards, posts) are blanked.
5. **Zones:** the ROI is split into `zones` (x ranges). Per zone two measurements are taken:
   - *contrast*: mean contrast of the expected bright horizontal lines (`bar_rows`) and the top edge (`top_edge_row`) at their expected image rows;
   - *edges* (needs references): similarity of the Canny edge image to the closed references (masked, `edge_tolerance_px` shift tolerance, F1 of precision and coverage).
6. **Scale per zone:** both are mapped linearly to 0 ("open") .. 1 ("closed") (`contrast_open`/`contrast_closed` per zone, `edges_open`/`edges_closed` global); the smaller one is the zone score `p_<zone>`.
7. **Night markers (optional):** on night frames each `markers` rectangle is measured as its brightest part (98th percentile) minus the median of the `marker_margin` rows directly above and below it, at its nominal position and best of all shifts up to `marker_tolerance` pixels; the anchor shift of step 3 is not applied, because template matching locks onto arbitrary offsets in dark frames. The mean over the markers of a zone is mapped linearly to 0 .. 1 (`marker_contrast_open`/`marker_contrast_closed`) and replaces `p_<zone>` when it is larger; the reason then ends in `(night markers)`. A zone with a marker above `marker_contrast_max` is not scored by markers at all (a lamp or headlight in the opening, not foil); the reason then names it as `(marker too bright: <name>)` and `markers_<zone>` stays `-1`. In full darkness the bars carry no contrast, while foil on the leaf still reflects the camera's infrared light. Day frames ignore the markers.
8. **Decide:**

| State        | Condition                                                                   |
|--------------|-----------------------------------------------------------------------------|
| `not_closed` | a `decisive` zone is at or below `p_not_closed_max`, whatever the others do |
| `closed`     | every zone is at or above `p_closed_min`                                    |
| `unknown`    | everything else, including a zone that cannot be measured (fully masked)    |

`p_weighted` (the `weight`-weighted mean of the zone scores) and `p_min` are reported as measurements only and decide nothing.

## Why this rule

**AND instead of a weighted sum.** "Closed" is an and-condition: a closed gate has to look closed everywhere. A weighted sum compensates, so one zone can outvote another: with weights 0.6/0.4 and threshold 0.5, a right zone at 0.2 (clearly open) and a left zone at 1.0 give 0.52, i.e. "closed". The `closed` rule therefore takes the minimum. A non-decisive zone (the one that is hard to measure, e.g. the hinge side that stays in view when the gate is open) can only veto a `closed`, never produce one.

**Decisive zones.** The zone that is informative about the question (the closing side, where the view opens up behind an open gate) may decide `not_closed` alone. With a single zone over the whole ROI the edge similarity of an open gate stays high because the hinge side is still in view; per-zone scoring separates the classes much better.

**Three states.** The expensive error is an open gate reported as closed. Occluded, shifted, dark or contradictory frames are `unknown`; occluded and open cannot be told apart reliably in a single frame.

**Two measurements per zone.** Bar contrast works immediately without reference images but only knows fixed image rows. Edge similarity compares the whole pattern against real closed frames but needs references of the matching time of day. The smaller value counts so that one measurement alone cannot produce `closed`.

**The values are scales, not probabilities.** `p_<zone>` is a rough position between "looks like the open images" and "looks like the closed images", set from a handful of snapshots. Do not multiply or average them as if they were probabilities.

## Configuration

`camstate.yaml` (packaged, must validate on its own) holds the example. A local file is deep-merged on top:

| Source                                                                       | Used for                   |
|------------------------------------------------------------------------------|----------------------------|
| `--config` / `CAMSTATE_CONFIG_PATH`                                          | replaces the packaged base |
| `--local-config` / `CAMSTATE_CONFIG_LOCAL_PATH`                              | explicit local override    |
| `./camstate.local.yaml`, then `/app/camstate.local.yaml` (container default) | local override, if present |

Mappings are merged key by key; **lists are replaced, not merged element-wise**. A local file that sets `zones`, `masks`, `anchors` or `bar_rows` therefore has to carry the complete new list. Only the keys you set are overridden, so a local file usually contains `detector.roi`, `zones`, `masks`, `anchors`, `bar_rows`, `top_edge_row` and perhaps a few `thresholds`. Unknown keys are rejected.

`detector:` (the keys `source:`, `service:` and `mqtt:` belong to the service, see below):

| Key                    | Meaning                                                                                                                                                    |
|------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `name`                 | Free label                                                                                                                                                 |
| `roi`                  | Gate leaf rectangle `x0,y0,x1,y1` in image pixels                                                                                                          |
| `zones[]`              | `name` (`[a-z][a-z0-9_]*`), `x0`/`x1` (image x range inside the ROI), `contrast_open`, `contrast_closed`, `weight` (default 1), `decisive` (default false) |
| `masks[]`              | Polygons `[[x, y], ...]` to blank (bollards, posts)                                                                                                        |
| `anchors[]`            | Fixed regions `name,x0,y0,x1,y1` used for alignment; empty list disables alignment                                                                         |
| `anchor_search_margin` | Search margin around an anchor in pixels                                                                                                                   |
| `bar_rows`             | Image rows of the expected bright horizontal lines (any number)                                                                                            |
| `top_edge_row`         | Image row of the leaf's top edge, or null                                                                                                                  |
| `segments`             | Column segments for the bar measurement (median over segments)                                                                                             |
| `markers[]`            | Night-only spots `name,x0,y0,x1,y1` (retroreflective foil on the leaf); each belongs to the zone that holds its centre x; empty list disables them         |
| `thresholds`           | See below                                                                                                                                                  |

Thresholds: `night_saturation`, `brightness_min`, `brightness_max`, `anchor_quality_min` (correlation of one anchor), `anchors_good_min`, `shift_max` (px), `bar_tolerance` (px around the expected row), `bar_contrast_min` (a bar counts as found), `canny_low`, `canny_high`, `edge_tolerance_px`, `edges_open`, `edges_closed`, `p_closed_min`, `p_not_closed_max`, `marker_margin` (px, default 4), `marker_tolerance` (px, default 3), `marker_contrast_open` (default 15), `marker_contrast_closed` (default 30), `marker_contrast_max` (default null, no upper bound).

Measurements: `brightness`, `saturation`, `shift_x`, `shift_y`, `anchor_quality`, `anchors_good`, `edge_similarity`, `bars_found`, `bar_contrast_<i>`, `top_edge_contrast`, per zone `contrast_<zone>`, `edges_<zone>`, `p_<zone>`, with markers `marker_<name>` and `markers_<zone>`, plus `p_min` and `p_weighted`. `-1` means "not measured".

## Commands

Common options: `--config`, `--local-config`, `--images-dir` (default `./camstate-images.local`, env `CAMSTATE_IMAGES_DIR`). Live frames come from the `source:` section of the config.

| Command        | Purpose                                                                                                  |
|----------------|----------------------------------------------------------------------------------------------------------|
| `snap <label>` | fetch a frame and store the original JPEG under `<images-dir>/<label>/`; `--every`, `--count`, `--note`  |
| `roi`          | draw ROI, masks, anchors and zones onto a frame; write the overlay and an enlarged crop                  |
| `classify`     | one image (`--image`) or live (`--every`): state, reason, day/night, all measurements; `--save-overlay`  |
| `eval`         | all labelled images: confusion matrix, critical errors, share unknown, min/median/max per class; `--csv` |
| `run`          | poll service (`--once` for a single cycle)                                                               |

Labels: `closed`, `open`, `partial`, `unclear`. Expected state: `closed` for `closed`, `not_closed` for `open` and `partial`; `unclear` is only counted.

## Data collection workflow

1. `camstate roi` and check that ROI, anchors and bar rows sit on the gate; adjust `camstate.local.yaml`.
2. Move the gate; take `snap closed`, `snap open`, `snap partial` in each lighting you care about (day, dusk, night). Over days run `snap unclear --every 60 --note rain` to collect rain, low sun, snow, a car in front of the gate.
3. `camstate eval`. The goal is no image expected `not_closed` detected as `closed` (highlighted as critical) and few `unknown`. Closed images are evaluated leave-one-out: an image is never part of its own references. The per-measurement min/median/max per class show the margin to tune thresholds and zone scales.
4. Keep the image directory out of version control.

## Known limits

- **Translation only.** Alignment shifts; it cannot correct rotation or zoom, and with two anchors neither can outvote a false match. A third anchor would fix that.
- **Anchors on the moving object.** An anchor that touches the leaf (a hinge post) changes its match quality when the gate opens. A fixed point away from the leaf is more robust.
- **Night is untested** in the shipped scales: contrast scales and Canny thresholds for infrared frames probably need their own values per time of day.
- **Small gaps.** A gate open by a narrow gap is the hardest case; a thin zone directly at the closing side shows it earlier than a wide one.
- **Weather and disturbances** (rain, low sun, snow, a car or person in front) must be covered by collected images.
- **No reference images, no alignment:** a shifted frame is then not noticed.
- **Single frames.** For a sensor, require two equal results in a row so that one bad frame does not flip the state.

## Service (MQTT / Home Assistant)

`python3 -m somestuff.camstatestuff run` fetches a frame every `service.interval_s` seconds, evaluates it, debounces the result and publishes it over MQTT. `run --once` does a single cycle without debounce, prints the attributes as JSON and publishes state and attributes (no availability or discovery); a failed fetch ends with an error. SIGTERM and SIGINT stop the loop and publish `offline`. The service uses paho directly because `mqttstuff` cannot set a last will.

### Behaviour

- Cycles are scheduled on a monotonic clock. A cycle that takes longer than the interval counts as an overrun (`overruns` attribute); the next cycle then starts immediately and the schedule is re-anchored, so overruns never pile up.
- `closed` and `not_closed` need `debounce` identical results in a row before the published state changes. `unknown` results and fetch/decode errors count separately: after `unknown_after` of them in a row the published state becomes `unknown`; any other result resets that counter without touching the debounce counter.
- With `save_changes_dir` set, the original JPEG of the frame that completed a state change is stored as `<UTC timestamp>_<state>.jpg`; the oldest files are deleted beyond `save_changes_max`. Frames that could not be fetched are not stored.
- With `heartbeat_file` set, the file is touched at the end of every cycle (also after errors); an exec probe can check its age.
- `reference_dir` takes JPEG/PNG frames of the closed gate. Without them the detector falls back to contrast only and the service logs a warning.

### Topics

All topics are retained, QoS from `mqtt.qos` (default 1). `<t>` is `<base_topic>/<object_id>`.

| Topic              | Payload                                    | Published                                  |
|--------------------|--------------------------------------------|--------------------------------------------|
| `<t>/state`        | `closed`, `not_closed` or `unknown`        | on every published change and on reconnect |
| `<t>/attributes`   | JSON, see below                            | every cycle                                |
| `<t>/availability` | `online` / `offline` (last will `offline`) | on connect and on shutdown                 |

Attributes: `raw_state` (this frame, before debounce), `reason`, `night`, `measurements` (all detector values; `-1` means not measured), `fetch_ms`, `eval_ms` (decode plus evaluation), `cycle_ms`, `frame_bytes`, `consecutive` (identical results in a row), `last_change`, `last_frame`, `overruns`, `interval_s`, `version`.

### Home Assistant discovery

With `mqtt.discovery: true` one device-based discovery message goes to `<discovery_prefix>/device/<object_id>/config` (retained) and is repeated on every (re)connect and when Home Assistant publishes `online` on `homeassistant/status`. The device carries:

| Entity                                                          | Platform      | Source                                                                  |
|-----------------------------------------------------------------|---------------|-------------------------------------------------------------------------|
| gate (device name)                                              | binary_sensor | `<t>/state`, `device_class` from `mqtt.device_class`; on = `not_closed` |
| State                                                           | sensor (enum) | `<t>/state`, attributes from `<t>/attributes`                           |
| Fetch time                                                      | sensor, diag. | `fetch_ms` from the attributes                                          |
| Evaluation time                                                 | sensor, diag. | `eval_ms` from the attributes                                           |
| one per `diagnostic_measurements` entry (`p_min`, `p_weighted`) | sensor, diag. | `measurements.<name>`; `-1` shown as unknown                            |

The binary sensor maps `unknown` to the template output `None`; a Home Assistant version that does not treat that as unknown shows an error in the log instead, see the State sensor then.

### Configuration

All three sections can be set in `camstate.local.yaml`; every key can also be set by an environment variable `CAMSTATE_<SECTION>__<KEY>` (nested keys separated by `__`, empty values ignored), e.g. `CAMSTATE_MQTT__HOST`, `CAMSTATE_MQTT__PASSWORD`, `CAMSTATE_SOURCE__HASS__TOKEN`, `CAMSTATE_SERVICE__INTERVAL_S`.

| Key                                                             | Default                              | Meaning                                              |
|-----------------------------------------------------------------|--------------------------------------|------------------------------------------------------|
| `source.type`                                                   | `hass`                               | `hass` (camera proxy) or `url` (plain snapshot URL)  |
| `source.timeout_s`                                              | `10`                                 | HTTP timeout per frame                               |
| `source.hass.url` / `.entity`                                   | example host / `camera.example_gate` | fetches `<url>/api/camera_proxy/<entity>`            |
| `source.hass.token` / `.token_file`                             | none                                 | bearer token, never logged                           |
| `source.url.url`                                                | example go2rtc `frame.jpeg` URL      | snapshot URL                                         |
| `source.url.headers`                                            | `{}`                                 | extra headers                                        |
| `source.url.username` / `.password`                             | none                                 | basic auth, both or neither                          |
| `source.url.verify_tls`                                         | `true`                               | certificate verification                             |
| `service.interval_s`                                            | `5`                                  | seconds between cycle starts                         |
| `service.debounce`                                              | `2`                                  | identical results before a change is published       |
| `service.unknown_after`                                         | `3`                                  | unknown results/errors before `unknown` is published |
| `service.reference_dir`                                         | none                                 | directory with images of the closed gate             |
| `service.save_changes_dir`                                      | none                                 | where to store the JPEG of every state change        |
| `service.save_changes_max`                                      | `200`                                | files kept there                                     |
| `service.heartbeat_file`                                        | none                                 | touched every cycle                                  |
| `mqtt.enabled`                                                  | `true`                               | `false` runs without a broker                        |
| `mqtt.host` / `.port`                                           | `mosquitto.local` / `1883`           | broker                                               |
| `mqtt.username` / `.password`                                   | none                                 | credentials                                          |
| `mqtt.tls`, `.tls_ca`, `.tls_cert`, `.tls_key`, `.tls_insecure` | off                                  | TLS; `tls_insecure` skips the hostname check only    |
| `mqtt.qos` / `.keepalive`                                       | `1` / `60`                           |                                                      |
| `mqtt.base_topic` / `.object_id`                                | `camstate` / `example_gate`          | topic root and unique id of the device               |
| `mqtt.device_name`                                              | `Example gate`                       | device name in Home Assistant                        |
| `mqtt.discovery` / `.discovery_prefix`                          | `true` / `homeassistant`             | discovery                                            |
| `mqtt.device_class`                                             | `garage_door`                        | binary sensor device class (`null` for none)         |
| `mqtt.diagnostic_measurements`                                  | `[p_min, p_weighted]`                | measurements exposed as diagnostic sensors           |

### Choosing `interval_s` and `debounce`

The reaction time is up to `interval_s x debounce` plus the fetch time: a change just after a frame is only seen one interval later, and it must then be seen `debounce` times. With the defaults that is 5 to 10 s plus fetch.

The Home Assistant camera proxy is slow (seconds per frame, and the camera integration may cache); a direct snapshot URL, for example go2rtc `/api/frame.jpeg?src=<stream>`, answers in tens to hundreds of milliseconds and allows a much shorter interval. Watch the history of the `Fetch time` and `Evaluation time` sensors: `fetch_ms` plus `eval_ms` has to stay clearly below `interval_s`, otherwise `overruns` grows and the real period is longer than configured. A higher `debounce` suppresses single bad frames (shadows, passing cars) at the price of reaction time; use `save_changes_dir` to look at the frames behind each change and tune from there.

### Kubernetes

Example manifests for the namespace `somestuff` ship next to the code (not part of the wheel). Copy them to `*.local.*` names for real values.

| File                                            | Kind                  | Purpose                                                                   |
|-------------------------------------------------|-----------------------|---------------------------------------------------------------------------|
| `somestuff-camstate-secret.example.yaml`        | Secret                | MQTT credentials, optional Home Assistant token (`CAMSTATE_*` env)        |
| `somestuff-camstate-configmap.example.yaml`     | ConfigMap             | `camstate.local.yaml`: detector geometry, source, service and MQTT values |
| `somestuff-camstate-pvc.example.yaml`           | PersistentVolumeClaim | optional, keeps `/data` (`reference/`, `changes/`) across rescheduling    |
| `somestuff_camstate_deployment.yml`             | Deployment            | the service, one replica, `Recreate`, heartbeat liveness probe            |
| `somestuff-camstate-networkpolicy.example.yaml` | NetworkPolicy         | optional, no ingress, egress only to DNS, frame source and broker         |

Apply order: Secret, ConfigMap, PVC (if used), NetworkPolicy (if used), Deployment. The pod runs as `pythonuser` (UID 1200, GID 1201, as in the `Dockerfile`); `fsGroup: 1201` makes a PVC writable for it. The Deployment defaults to an `emptyDir`; switching to the PVC means swapping the one marked block under `volumes`.

Reference images are read once at start (`reference_dir` is scanned when the service is built), so a restart is needed after changing them:

```bash
kubectl -n somestuff exec deploy/somestuff-camstate-deployment -- mkdir -p /data/reference
kubectl -n somestuff cp closed1.jpg <pod>:/data/reference/closed1.jpg
kubectl -n somestuff rollout restart deploy/somestuff-camstate-deployment
```

With an `emptyDir` the references are lost whenever the pod is rescheduled; use the PVC for anything beyond a first test. Saved state-change frames (`/data/changes/<UTC timestamp>_<state>.jpg`) are copied out the same way: `kubectl -n somestuff cp <pod>:/data/changes ./changes`.

`interval_s` and `debounce` are set as `CAMSTATE_SERVICE__INTERVAL_S` / `CAMSTATE_SERVICE__DEBOUNCE` in the Deployment (environment wins over the file); remove the variable to let the ConfigMap value apply. Change the Deployment env with `kubectl apply` (the pod restarts by itself). The ConfigMap is mounted with `subPath`, which the kubelet never refreshes in a running pod: after changing it run `kubectl -n somestuff rollout restart deploy/somestuff-camstate-deployment`. For the choice of values see the previous section.
