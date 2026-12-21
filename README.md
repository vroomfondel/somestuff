[![mypy and pytests](https://github.com/vroomfondel/somestuff/actions/workflows/mypynpytests.yml/badge.svg)](https://github.com/vroomfondel/somestuff/actions/workflows/mypynpytests.yml)
[![BuildAndPushMultiarch](https://github.com/vroomfondel/somestuff/actions/workflows/buildmultiarchandpush.yml/badge.svg)](https://github.com/vroomfondel/somestuff/actions/workflows/buildmultiarchandpush.yml)
![Cumulative Clones](https://img.shields.io/endpoint?logo=github&url=https://gist.githubusercontent.com/vroomfondel/22c802be25a8241e81e98a28d00c6036/raw/somestuff_clone_count.json)
[![Docker Pulls](https://img.shields.io/docker/pulls/xomoxcc/somestuff?logo=docker)](https://hub.docker.com/r/xomoxcc/somestuff/tags)

[![Gemini_Generated_Image_somestuff_64yrkh64yrkh64yr_250x250.png](Gemini_Generated_Image_somestuff_64yrkh64yrkh64yr_250x250.png)](https://hub.docker.com/r/xomoxcc/somestuff/tags)

# somestuff

Various small but useful Python utilities, experiments, and scripts collected in one place. Some are stand‑alone command‑line tools, others are small libraries or demo apps. A Docker image is provided to bundle the collection for easy, reproducible execution on multiple CPU architectures.

Quick links:
- Project Docker image: built from the repo‑root `Dockerfile` and published via multi‑arch builds
- CI: mypy + pytest, and a multi‑arch Docker build/push workflow (see badges above)

Contents overview (Python packages/modules):
- `broadlinkstuff`: Broadlink RM4 IR/RF blaster — learn/send/store codes, compute the full Coolix (Midea) climate matrix, and an HTTP API (`blremote`) for every appliance behind the RM4s (`ac_api` is its predecessor)
- `dnsstuff`: SPF resolution helper and ipset updater for allow‑listing email senders (e.g. pcbway.com)
- `ecowittstuff`: simple client/types for Ecowitt weather station API
- `gcalstuff`: CLI tool for creating Google Calendar events with day‑view confirmation
- `hydromailstuff`: assemble and send "hydro"/weather summary emails, pulling data from MQTT/Netatmo
- `k3shelperstuff`: K3s kubeconfig credential synchronization, user-certificate issuing, a Keel image-drift checker and a version-pin drift checker
- `llmstuff`: helpers for working with LLM APIs and local OCR
- `dhcpstuff`: DHCP discover tool and diagnostic script for unwanted DHCP on Linux
- `hassstuff`: Home Assistant over REST and WebSocket — typed clients plus a CLI (`hass-api`) for states, entity/device/area registry, helpers, automations/scripts, traces and Lovelace dashboards
- `husqvarnaapi`: strictly typed client for the Husqvarna Automower Connect API — REST plus the WebSocket event stream, OAuth2 client-credentials handling and pydantic models
- `netatmostuff`: Netatmo data fetch helper and deployment example
- `ucmstuff`: Grandstream UCM6204 IP‑PBX monitor + control — WebSocket call events and HTTPS‑API control (accept/refuse/route incoming calls)
- `uptimekumastuff`: Uptime‑Kuma export/import — pull the complete state (monitors, notifications, tags, status pages) via the Socket.IO API and write it into another instance
- `oepnvstuff`: GTFS‑Realtime coverage checker — validates whether an open GTFS‑RT feed actually carries real‑time data for configurable lines/stations, with watch mode, departure board and MQTT publishing
- `mqttwebstuff`: live web view onto arbitrary MQTT streams — mountable mapper plugins (filter/map per message), server‑side last‑value cache, SSE push to an htmx/PicoCSS frontend; ships an oepnv departure‑board plugin and a generic view (indented topic tree by default, flat JSON cards via `--view flat`)
- `camstatestuff`: decide from a camera snapshot whether a swing gate is closed — OpenCV detector (anchor alignment, per‑zone scores, boolean decision rule with `closed`/`not_closed`/`unknown`), YAML config with a local override, Typer CLI (`camstate`) for data collection and evaluation, and a poll service that publishes over MQTT with Home Assistant discovery
- `paperlessstuff`: Paperless‑ngx webhook service (FastAPI) — keeps company tags and view groups in step with two company select fields, fills them from origin rules, plus addresses and intake folders; own IMAP (IDLE) and folder intake, plugin directory, periodic sweep; `jira2paperless` importer
- `sipstuff`: **moved to standalone repo** — [github.com/vroomfondel/sipstuff](https://github.com/vroomfondel/sipstuff) (see [`sipstuff/README.md`](sipstuff/README.md))
- Shared config: `somestuff/corestuff/` (`config.py`, `helper.py`, `config.yaml` sample), optional `config.local.yaml` in the working directory, scripts
- External packages: `mqttstuff` and `reputils` (via PyPI)

Package layout: every module lives under the PEP 420 namespace `somestuff` (`somestuff/<pkg>/`, no `somestuff/__init__.py`), so imports read `from somestuff.dnsstuff import ...` and entry points `python3 -m somestuff.<pkg>.<module>`. Each package is prepared for its own PyPI distribution named `somestuff-<pkg>` (`pip install somestuff-dnsstuff` → `from somestuff.dnsstuff import ...`); distributions share the namespace and install side by side. `make pypibuild-<pkg>` stages, builds and checks one distribution, `make pypipush-<pkg>` uploads it (details in the `Makefile`). The shared settings loader is its own distribution `somestuff-corestuff`, which the config-driven packages depend on; `config.local.yaml` is never part of a distribution.

Standalone Docker image sub‑projects (each with own `Dockerfile` and `build.sh`):
- `tangstuff`: Tang server for LUKS/Clevis network‑bound disk encryption
- `mosquitto-2.1`: Mosquitto 2.1 MQTT broker with dynamic security
- `python314jit`: Python 3.14 base image with JIT support
- `python314pandasmultiarch`: Python 3.14 base image with pandas (multi‑arch)
- `nfs-subdir-external-provisioner`: Kubernetes NFS provisioner (external submodule with local overlay)


## Getting started

Local prerequisites:
- Python 3.14+ recommended (repo and Docker image currently use `python:3.14-trixie`)
- `pip` and a virtualenv of your choice

Install dependencies:
```
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
```

Configuration:
- `somestuff/corestuff/config.yaml` contains sample/defaults. Do not commit secrets. If needed, create `config.local.yaml` in the working directory (or `/app` in the image) to override locally; it is deep-merged over the sample and kept out of the image by default. Some modules read credentials/API keys from here (e.g. Ecowitt, Netatmo, MQTT, email settings). Adjust as needed before running modules that require it.

Run tests and type checks:
```
pytest -q
mypy .
```

Secret scanning with [gitleaks](https://github.com/gitleaks/gitleaks):
- Gitleaks runs as a pre‑commit hook (see `.pre-commit-config.yaml`) and catches secrets before they are committed.
- The repo‑level `.gitleaks.toml` extends the default ruleset (`[extend] useDefault = true`) and allowlists paths that are expected to contain local‑only or generated content (`.venv`, `.mypy_cache`, `.idea`, `__pycache__`, `*local*` files, `docker-config`).
- To scan the entire repo on demand:
```
make gitleaks
# or directly:
gitleaks dir . -v
```


## Modules and their usefulness

### dhcpstuff
DHCP discovery and diagnostic tools. Includes a Python DHCP Discover sender that displays all responses (including Proxy DHCP/PXE boot servers) and a bash diagnostic script for finding unwanted DHCP on physical interfaces (Ubuntu Server).

- CLI usage (requires root):
```bash
sudo python -m somestuff.dhcpstuff -i eth0 -a efi64
```
- Flags: `-i` interface, `-t` timeout, `-m` MAC, `-a` PXE architecture (`bios`, `efi64`, `efi64-http`).
- The bash script `diagnose-dhcp.sh` checks cloud-init, netplan, systemd-networkd, NetworkManager, kernel cmdline, leases, and hooks for unwanted DHCP sources.
- No external dependencies (stdlib only).
- Usefulness: quickly identify all DHCP/PXE servers on a network segment, or diagnose why a Linux host is unexpectedly obtaining a DHCP lease.


### broadlinkstuff
Talk to Broadlink RM4 IR/RF blasters: address devices without a broadcast, learn IR/RF codes, send stored or raw codes, and compute Midea/Coolix air-conditioner codes instead of learning all 280 mode x fan x temperature combinations by hand.

- Entrypoints: `somestuff/broadlinkstuff/broadlinkhelper.py` (CLI), `somestuff/broadlinkstuff/blremote_api.py` (FastAPI, extra `api`), `somestuff/broadlinkstuff/ac_api.py` (predecessor of `blremote_api`)
- CLI usage:
```bash
python -m somestuff.broadlinkstuff.broadlinkhelper devices
python -m somestuff.broadlinkstuff.broadlinkhelper learn-ir Lounge
python -m somestuff.broadlinkstuff.broadlinkhelper climate Lounge --mode heat --temp 23
python -m somestuff.broadlinkstuff.broadlinkhelper special Lounge swing
python -m somestuff.broadlinkstuff.broadlinkhelper learn-ir Lounge --save hdmi_input_1   # stored in broadlink.local.yaml
python -m somestuff.broadlinkstuff.blremote_api --listen-host 0.0.0.0   # /v1/rooms, /v1/<room>/<appliance>/<action> + ac_api routes
```
- Config: own YAML files, independent of the repo-wide `config.yaml` — `somestuff/broadlinkstuff/broadlink.yaml` (documented sample, committed) with `broadlink.local.yaml` (real devices, gitignored, taken from the current working directory) merged over it. No devices configured means every command falls back to a broadcast search; `discover` prints a ready-made YAML block to paste in.
- Logs go to stderr, payload (learned hex, config line, code listings) to stdout, so `learn-ir` can be piped.
- `selftest` verifies the Coolix generator against the learned reference codes; `decode` analyses any packet without touching hardware.
- `blremote` reads rooms -> appliances -> actions (argv behind a `broadlinkhelper` command prefix) from the `blremote:` section of `broadlink.local.yaml`, serialises calls per RM4 device, kills a timed-out process group and serves the `ac_api` routes unchanged; no auth.
- `ac_api` (predecessor) discovers rooms from `activate_`/`deactivate_`/`gettemp_ac_<room>.sh` in a script directory, serialises calls per room and maps script failures to 502/504; no auth, bind to localhost or front it.
- Usefulness: script IR/RF devices (air conditioning, TVs) from Python or a shell without the vendor cloud, and generate every climate code instead of learning it.


### dinogame (archived)
The grid pathfinding playground was removed from the tree; its last state is kept under the git tag `archive/dinogame`.


### dnsstuff (spf_ipset_updater)
Script to crawl SPF records (including nested `include:` chains) for one or more domains, resolve them to IPv4 ranges/addresses, then update an `ipset`. The ipset can be used by your MTA/firewall to allowlist specific SMTP sources. Originally motivated by receiving mails from pcbway.com while using country‑based IP blocks.

- CLI usage:
```
python -m somestuff.dnsstuff.spf_ipset_updater [--ipset-name NAME] [--ipset-type TYPE] [--dry-run] [domain ...]
```
- Behavior:
  - Logs resolved IPv4s for each domain and combined total.
  - If running as root (`UID 0`), updates/swap‑refreshes the target ipset (default: `smtpallowlist`) using `pyroute2.ipset`.
  - If not root, it only reports and skips the ipset update step.
- Dependencies: `dnspython`, `pyroute2`.
- Usefulness: automate building an SMTP allowlist from domains you trust, keeping it fresh even with complex SPF chains.


### ecowittstuff
Small client types and functions to call the Ecowitt API and parse real‑time weather data into typed models.

- Main bits: `somestuff/ecowittstuff/ecowittapi.py` defines `pydantic` models (e.g. `WeatherStationResponse`) and `get_realtime_data()`.
- Config required: `ecowitt.application_key`, `ecowitt.api_key`, `ecowitt.mac`, URLs in `config.yaml`.
- Example:
```
python -c "from somestuff.ecowittstuff.ecowittapi import get_realtime_data; print(get_realtime_data())"
```
- Usefulness: convenient, typed access to your Ecowitt station’s real‑time metrics for dashboards, alerts, and reports.


### gcalstuff
CLI tool for creating Google Calendar events via OAuth2 Desktop flow. Shows all existing events for the target day across all user calendars and requires explicit confirmation before creating the new event.

- Entrypoint: `somestuff/gcalstuff/gcal_event.py`
- Setup: download OAuth2 Desktop credentials from Google Cloud Console to `~/.config/gcal/credentials.json`. On first run the browser‑based OAuth flow creates `~/.config/gcal/token.json`.
- CLI usage:
```
python -m somestuff.gcalstuff.gcal_event "Meeting" 2025-07-15 14:00
python -m somestuff.gcalstuff.gcal_event "Lunch" 2025-07-15 12:00 -d 90 --description "Team lunch"
```
- Dependencies: `google-auth`, `google-auth-oauthlib`, `google-api-python-client`.
- Docker: the initial OAuth flow opens a browser, so run it on the host first. After that, mount `~/.config/gcal` into the container (read‑write, since the token gets refreshed). The `dstart` Makefile target already includes this mount.
- Usefulness: quick calendar event creation from the terminal with conflict visibility.


### hydromailstuff
Compose and send a status email summarizing recent measurements (e.g., water level, rain totals, ambient data). Pulls latest values from MQTT topics and Netatmo.

- Entrypoint: `somestuff/hydromailstuff/hydromail.py` → `do_main_stuff()`.
- Needs config: email settings, MQTT (`mqtt.*`), and Netatmo credentials under `netatmo.*` in `config.yaml`.
- There are example deployment/cron YAMLs in `somestuff/hydromailstuff/somestuff_hydromail_cronjob.yml`.
- Usefulness: periodic email digests for environmental monitoring.


### llmstuff
Helper utilities to interact with LLM providers or local OCR pipelines.

- Files: `somestuff/llmstuff/llmhelper.py`, `llmbatchhelper.py`, `ollamadeepseekocr.py`.
- Config: keys under `google.*` and `anthropic.*` in `config.yaml` if you want to call those providers.
- Usefulness: quick building blocks when experimenting with LLMs and OCR.


### mqttstuff (external package)
Minimal MQTT wrapper(s) and helpers. **This is now an external package** — see [GitHub](https://github.com/vroomfondel/mqttstuff) and [PyPI](https://pypi.org/project/mqttstuff/).

- Config: `mqtt.*` and `mqtt_topics.*` in `config.yaml` (topics include metadata such as subscribe flag and default metadata).
- Usefulness: standardize how topics are named and read/published across scripts.


### netatmostuff
Read Netatmo measurements and provide a deployment example.

- Files: `somestuff/netatmostuff/lnetatmo.py`, deployment example `somestuff_netatmo_deployment.yml`.
- Config: `netatmo.username/password/client_id/client_secret` (and optional module IDs) in `config.yaml`.
- Usefulness: sourcing outdoor temperature, rainfall, pressure, etc., for dashboards or mail digests.


### paperlessstuff
Webhook service for Paperless‑ngx: company tags and document visibility follow two select custom fields (first/second company); mail routes, origin rules, the plus‑address rule and the folder segment rule fill those fields on newly added documents. Own IMAP mail intake (IDLE, attachment selection like Paperless) and polled folder intake replace the Paperless mail fetcher and consume folder; a plugin directory runs `on_added`/`on_updated` per document. `jira2paperless` copies Jira Server attachments into Paperless.

- Entrypoints: `somestuff/paperlessstuff/hook.py` (pure `decide()`, sweep), `somestuff/paperlessstuff/hook_api.py` (FastAPI + Typer CLI `paperless-hook`, extra `api`), `mail/`, `folder/`, `plugins.py`, `jira2paperless/` (CLI `jira2paperless`, extra `jira`)
- CLI usage:
```
PAPERLESS_API_TOKEN=... HOOK_TOKEN=... python -m somestuff.paperlessstuff --config-dir ./paperless-hook
PAPERLESS_API_TOKEN=... python -m somestuff.paperlessstuff --sweep-once --dry-run
HOOK_MAIL_INTAKE=1 IMAP_HOST=... IMAP_USER=... IMAP_PASSWORD=... IMAP_SECURITY=starttls python -m somestuff.paperlessstuff
HOOK_FOLDER_INTAKE=1 HOOK_INTAKE_DIR=/intake HOOK_PLUGIN_DIR=/plugins python -m somestuff.paperlessstuff
```
- Config: `rules.toml` + `companies.toml` in `--config-dir` (sample `rules.toml` in the package); IDs are resolved by name at runtime.
- Usefulness: replace Paperless workflows that can only add tags/permissions with one idempotent service that also removes stale company tags and groups. Details: `somestuff/paperlessstuff/README.md`.


### k3shelperstuff
Helpers around a K3s/Kubernetes cluster: kubeconfig credential synchronization, client certificates for new users, a Keel image-drift checker, and a version-pin drift checker.

- Entrypoints: `somestuff/k3shelperstuff/update_local_k3s_keys.py`, `somestuff/k3shelperstuff/k8s_user_cert.py`, `somestuff/k3shelperstuff/keel_drift.py`, `somestuff/k3shelperstuff/pin_drift.py`
- CLI usage:
```
python -m somestuff.k3shelperstuff.update_local_k3s_keys
python -m somestuff.k3shelperstuff.update_local_k3s_keys -H myserver -c my-k3s-context
python -m somestuff.k3shelperstuff.keel_drift --drift-only --fix-command
python -m somestuff.k3shelperstuff.pin_drift --updates-only
python -m somestuff.k3shelperstuff.k8s_user_cert extern-admin --role view -o /tmp/extern.yaml
```
- `update_local_k3s_keys`: fetches the kubeconfig from a remote K3s server via SSH, compares user credentials and cluster CA data against the local `~/.kube/config`, and interactively updates any differences. Remote host and context are auto‑detected from the current‑context in the local kubeconfig if not provided.
- `k8s_user_cert`: generates an RSA key + CSR, gets it signed by the cluster CA via the `certificates.k8s.io` API, optionally creates the RoleBinding/ClusterRoleBinding, and merges cluster/user/context into a kubeconfig (mode `0600`). By default the certificate carries no group, so `--role`/`--namespace` actually govern what the user may do; `--group system:masters` is opt-in and would bypass RBAC entirely.
- `keel_drift`: compares the digest a pod is actually running against the digest its tag currently points at — the comparison Keel itself never makes (it only diffs registry-vs-remembered-digest, and that memory is re-seeded on every restart). Also flags initContainers Keel ignores and `imagePullPolicy != Always`, where a restart cannot help. Exit code 1 on drift, so it works as a pipeline gate. Options double as `KEEL_*` env vars.
- `pin_drift`: compares fixed version pins declared in `pin_drift.yml` (extracted from repo files via `var`, `image` or a regex) against the newest GitHub/Forgejo release or tag. Read-only, exit code 1 when an update is available. Options double as `PIN_DRIFT_*` env vars.
- Docker: mount `~/.kube` into the container (read‑write, since `update_local_k3s_keys` updates the local kubeconfig). The `dstart` Makefile target already includes this mount. That script SSHs to the remote host, so `~/.ssh` must also be accessible; `k8s_user_cert` writes its result wherever `-o` points; `keel_drift` falls back to the in-cluster service account and can run as a `Job`/`CronJob`.
- Usefulness: keep local kubeconfig credentials in sync with a remote K3s server after certificate rotation, hand someone a scoped kubeconfig without touching the CA by hand, and catch workloads that silently stayed on an old image.


### sipstuff (moved)
The SIP caller module has been moved to its own standalone repository with significantly expanded features:
**[github.com/vroomfondel/sipstuff](https://github.com/vroomfondel/sipstuff)** — Docker image: [`xomoxcc/sipstuff`](https://hub.docker.com/r/xomoxcc/sipstuff/tags)


### flickrdownloaderstuff (moved)
The Flickr photo backup functionality has been moved to a standalone repository:
**[github.com/vroomfondel/flickrtoimmich](https://github.com/vroomfondel/flickrtoimmich)**

The Docker image is still available at [Docker Hub: xomoxcc/flickr-download](https://hub.docker.com/r/xomoxcc/flickr-download/tags).


### Root helpers and configuration

- `somestuff/corestuff/helper.py`: JSON helpers including a `ComplexEncoder` to serialize datetimes, UUIDs, and custom objects with `repr_json()`/`as_string()`.
- `somestuff/corestuff/config.py`: lazy config loader/merger (`get_settings()`); use `config.local.yaml` in the working directory to keep secrets out of VCS and override defaults. `SOMESTUFF_CONFIG_PATH` / `SOMESTUFF_CONFIG_LOCAL_PATH` / `SOMESTUFF_CONFIG_DIR_PATH` override the lookup.
- `scripts/update_badge.py`: helper used in CI to update the clones badge.
- `tests/`: basic test scaffold.


## Docker: build process, use, and usefulness

There is a single Docker image defined by the repo‑root `Dockerfile`. The image:
- Uses `python:3.14-slim-trixie` base (commented alternatives exist for 3.13/ PyPy).
- Single‑stage build. Installs system tools (`htop`, `dnsutils`, `tini`, `ffmpeg`, etc.) and Python deps via `requirements.txt`.
- Creates a non‑root user (`pythonuser`, configurable via build args `UID`, `GID`, `UNAME`).
- Copies the packages into `/app` and sets `PYTHONPATH` accordingly.
- Accepts build‑time metadata args and exports them as envs: `GITHUB_REF`, `GITHUB_SHA`, `BUILDTIME`.
- Entrypoint is `tini --`, default `CMD` tails the log (adjust for your workload).

Why this is useful:
- Reproducible environment across machines/architectures.
- Non‑root execution by default improves container security.
- Multi‑arch support (amd64 + arm64) for running on laptops, servers, and SBCs alike.

### Local build (simple)
```
docker build \
  --build-arg buildtime="$(date +'%Y-%m-%d %H:%M:%S %Z')" \
  -t xomoxcc/somestuff:python-3.14-slim-trixie \
  .
```

Run interactively (example):
```
docker run --rm -it \
  -v $(pwd)/config.local.yaml:/app/config.local.yaml:ro \
  xomoxcc/somestuff:python-3.14-slim-trixie \
  python -m somestuff.dnsstuff.spf_ipset_updater pcbway.com
```

### Local build and multi‑arch push via buildx
This repo includes a helper script `build.sh` that:
- Logs in (expects `DOCKER_TOKENUSER` and `DOCKER_TOKEN` in env on first run)
- Ensures a `buildx` builder exists (and installs binfmt/qemu if needed)
- Builds locally and also performs a `docker buildx build --platform linux/amd64,linux/arm64 --push` with tags
- Writes local build logs to `docker_build_local.log`

Usage:
```
./build.sh            # multi‑arch build & push
./build.sh onlylocal  # local build only (no push)
```

The script also sets `DOCKER_CONFIG` to the bundled `docker-config/` directory so the builder state is isolated per‑repo. The primary tag is `xomoxcc/somestuff:python-3.14-slim-trixie` and an additional `:latest` tag is automatically added if missing.

### Check Docker Hub token permissions
Verify which permissions (pull, push, delete) a Docker Hub token has for all repositories in a namespace:
```
make check-dockerhub-token
```
This uses `DOCKER_TOKENUSER` and `DOCKER_TOKEN` from `scripts/include.sh` (overridden by `scripts/include.local.sh`). Additional namespaces defined in the `DOCKERHUB_NAMESPACES` bash array are passed automatically. The script can also be called directly:
```
python3 scripts/check_dockerhub_token.py <username> <token> -n <extra-namespace> -n <another>
```

### Update Docker Hub READMEs
To update the Docker Hub repository descriptions from the `DOCKERHUB_OVERVIEW.md` files:
```
make update-all-dockerhub-readmes
```
This updates all Docker Hub repos (somestuff, python314-jit, pythonpandasmultiarch, mosquitto, tang) using the credentials from `docker-config/config.json`.

### GitHub Actions
- `.github/workflows/buildmultiarchandpush.yml` builds and pushes multi‑arch images. Triggers automatically after a successful mypy/pytest run (only rebuilds sub‑project images when their directory changed). Can also be triggered manually via **Actions → BuildAndPushMultiarch → Run workflow**, where checkboxes let you select which images to build (main somestuff, mosquitto, tang, python314‑jit, pythonpandasmultiarch).
- `.github/workflows/mypynpytests.yml` runs mypy + pytest.
- `.github/workflows/checkblack.yml` checks code style.
- `.github/workflows/update-clone-badge.yml` updates the clones badge.


## Standalone Docker Image Sub‑projects

Each sub‑project has its own `Dockerfile`, `build.sh`, and `README.md`:

### python314jit
Python 3.14 base image with JIT support for experimenting with Python 3.14's new features and performance.
- [Docker Hub](https://hub.docker.com/r/xomoxcc/python314-jit/tags)
- See `python314jit/README.md` for details.

### python314pandasmultiarch
Python 3.14 base image with pandas pre‑installed, built for multi‑arch (amd64 + arm64).
- [Docker Hub](https://hub.docker.com/r/xomoxcc/pythonpandasmultiarch/tags)
- See `python314pandasmultiarch/README.md` for details.

### mosquitto-2.1
Mosquitto 2.1 MQTT broker with dynamic security plugin, multi‑arch build.
- [Docker Hub](https://hub.docker.com/r/xomoxcc/mosquitto/tags)
- See `mosquitto-2.1/README.md` for details.

### tangstuff
Tang server for LUKS/Clevis network‑bound disk encryption (NBDE), enabling automatic disk unlock on trusted networks.
- [Docker Hub](https://hub.docker.com/r/xomoxcc/tang/tags)
- See `tangstuff/README.md` for details.

### nfs-subdir-external-provisioner
Kubernetes NFS external provisioner (git submodule from upstream). Local modifications are stored in `overlays/nfs-subdir-external-provisioner/` and applied at build time.
- Build: `make build-nfs` (applies overlay, then builds)
- See upstream repo for documentation.

## Versioning
This is a living collection; no strict semantic versioning. Expect occasional breaking changes. A rough, humorous version might be “-0.42”.


## License
This project is licensed under the LGPL where applicable/possible — see [LICENSE.md](LICENSE.md). Some files/parts may use other licenses: [MIT](LICENSEMIT.md) | [GPL](LICENSEGPL.md) | [LGPL](LICENSELGPL.md). Always check per‑file headers/comments.


## Authors
- Repo owner (primary author)
- Additional attributions are noted inline in code comments


## Acknowledgments
- Inspirations and snippets are referenced in code comments where appropriate.


## ⚠️ Note

This is a development/experimental project. For production use, review security settings, customize configurations, and test thoroughly in your environment. Provided "as is" without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose and noninfringement. In no event shall the authors or copyright holders be liable for any claim, damages or other liability, whether in an action of contract, tort or otherwise, arising from, out of or in connection with the software or the use or other dealings in the software. Use at your own risk.
