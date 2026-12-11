# hassstuff

Home Assistant over REST **and** WebSocket: thin typed clients (`somestuff.hassstuff.client`) and a CLI
(`hass-api`, or `python -m somestuff.hassstuff`). The WebSocket API covers what REST does not expose:
entity/device/area registry, helpers, Lovelace dashboards, traces.

```bash
hass-api --help
hass-api <command> --help
```

## Connection

| Option         | Env               | Default                                                                               |
|----------------|-------------------|---------------------------------------------------------------------------------------|
| `--url`        | `HASS_URL`        | content of `homeassistant_url.local.txt`, otherwise `http://homeassistant.local:8123` |
| `--token`      | `HASS_TOKEN`      | –                                                                                     |
| `--token-file` | `HASS_TOKEN_FILE` | `homeassistant_token.local.txt`                                                       |
| `--insecure`   | –                 | TLS is verified                                                                       |
| `--timeout`    | –                 | `30` seconds                                                                          |

Both `*.local.txt` files are searched in the current directory and every parent directory, each also under
`secrets.local/`. `--token` wins over `--token-file`. Global options go **before** the command:
`hass-api --url https://… --token abc states`.

## Commands

| Command                                                 | API       | Purpose                                                    |
|---------------------------------------------------------|-----------|------------------------------------------------------------|
| `info`                                                  | REST + WS | Version, user, admin flag                                  |
| `states [PATTERN] [--domain D] [--json]`                | REST      | States, pattern = substring or glob on ID/name             |
| `state ENTITY [--yaml]`                                 | REST      | Full state object                                          |
| `call DOMAIN.SERVICE [k=v …] [--data JSON]`             | REST      | Service call, `--return-response` for responses            |
| `template 'JINJA'`                                      | REST      | Render a template server-side, `-` = stdin                 |
| `history ENTITY … [--hours N] [--attributes]`           | REST      | State history                                              |
| `logbook [ENTITY] [--hours N]`                          | REST      | Logbook including trigger (user, service, automation)      |
| `areas` / `devices [PATTERN]`                           | WS        | Areas, devices with area and model                         |
| `entities [PATTERN] [--area A] [--platform P]`          | WS        | Entity registry, area also inherited from the device       |
| `entity-update ENTITY [--name …] [--area …] …`          | WS        | Name, icon, area, ID, enable/hide, labels                  |
| `helper list\|create\|update\|delete TYPE …`            | WS        | `input_*`, `counter`, `timer`, `schedule`                  |
| `automation list\|get\|put\|delete`                     | REST      | UI automations, `put` shows a diff first                   |
| `script list\|get\|put\|delete`                         | REST      | UI scripts, as above                                       |
| `trace list [REF]` / `trace get REF [RUN_ID]`           | REST + WS | Run traces, without `RUN_ID` the latest run                |
| `dashboard list\|get [URL_PATH]\|save FILE [URL_PATH]`  | WS        | Lovelace dashboards in storage mode                        |
| `pipeline list\|set [PIPELINE] [--agent-platform P] …`  | WS        | Assist pipelines: agent, language, STT, TTS, voice         |
| `subentry list\|set DOMAIN [k=v …] [--type T]`          | REST + WS | Subentries, `set` runs the reconfigure flow                |
| `ws TYPE [k=v …] [--data JSON]`                         | WS        | Any WebSocket command                                      |

`k=v` values are parsed as JSON where possible (`max=300`, `options='["a","b"]'`), otherwise as text.

`pipeline set` and `subentry set` print one JSON line, also on failure: `{"error": "…", "changed": …}` with exit
code 1 (2 for bad options), the message repeated on stderr. A failing `subentry set` adds `flow` with the subentry,
the step and the `reason`/`errors` Home Assistant returned. It retries for `--wait` seconds (default 60) while the
entry is not loaded, the integration reports `api_error`/`cannot_connect`/`timeout_connect`, the flow vanished, or
Home Assistant answers with HTTP 5xx or is unreachable.

`pipeline set` changes only the given fields and checks STT/TTS languages against the engine first. `--language`
is the conversation language, `--pipeline-language` the pipeline's own `language` field shown in the UI. `--stt-platform`
and `--tts-platform` pick the single `stt.*`/`tts.*` entity of an integration. Without `--tts-voice` the current voice
is kept if the engine still offers it, otherwise the engine's first voice for the language is used.

`REF` for automations/scripts: entity ID (`automation.foo`) **or** config ID. The config ID of an automation
is its `id` attribute, not the part after `automation.`; `automation list` shows both.

## Examples

```bash
hass-api entities --area Kitchen
hass-api logbook light.kitchen --hours 2          # who switched it?
hass-api trace get automation.morning_lights --yaml
hass-api automation get morning_lights --yaml > /tmp/a.yaml
hass-api automation put morning_lights /tmp/a.yaml --dry-run
hass-api helper create input_number name="Target" min=0 max=300 step=5 unit_of_measurement=°C
hass-api entity-update sensor.foo --area Kitchen --name "Kitchen temperature"
hass-api call logger.set_level homeassistant.components.mqtt=debug
hass-api dashboard get my-dashboard --yaml > /tmp/d.yaml
hass-api dashboard save /tmp/d.yaml my-dashboard --dry-run
hass-api pipeline set --agent-platform anthropic --language de --pipeline-language de --prefer-local-intents \
  --stt-platform wyoming --stt-language de --tts-platform wyoming --tts-language de --check
hass-api subentry set anthropic --type conversation max_tokens=16384 --wait 120
hass-api ws config/label_registry/list
```

## Library

```python
from somestuff.hassstuff.client import HassConfig, HassRest, HassWebSocket, default_token_file, default_url, load_token

config = HassConfig(url=default_url(), token=load_token(None, default_token_file()))

with HassRest(config) as rest, HassWebSocket(config) as ws:
    print(rest.state("sun.sun").get("state"))
    for entry in ws.entity_registry():
        if entry.get("platform") == "mqtt":
            print(entry.get("entity_id"))
```

`get`, `post` and `call` return the full `JsonValue` union. The methods below check the shape at runtime and
raise `HassError` (with the path or command in the message) if it does not match.

| Method                                           | Returns                     | Checks                        |
|--------------------------------------------------|-----------------------------|-------------------------------|
| `HassRest.get_list(path, params)`                | `list[JsonObject]`          | list, every element an object |
| `HassRest.get_object(path, params)`              | `JsonObject`                | object                        |
| `HassRest.post_object(path, body, params)`       | `JsonObject`                | object                        |
| `HassRest.states()`                              | `list[State]`               | as `get_list`                 |
| `HassRest.state(entity_id)`                      | `State`                     | as `get_object`               |
| `HassWebSocket.call_list(msg_type, **payload)`   | `list[JsonObject]`          | list, every element an object |
| `HassWebSocket.call_object(msg_type, **payload)` | `JsonObject`                | object                        |
| `HassWebSocket.entity_registry()`                | `list[EntityRegistryEntry]` | as `call_list`                |
| `HassWebSocket.device_registry()`                | `list[DeviceRegistryEntry]` | as `call_list`                |
| `HassWebSocket.area_registry()`                  | `list[AreaRegistryEntry]`   | as `call_list`                |
| `HassWebSocket.label_registry()`                 | `list[LabelRegistryEntry]`  | as `call_list`                |
| `HassWebSocket.floor_registry()`                 | `list[FloorRegistryEntry]`  | as `call_list`                |
| `HassWebSocket.statistic_ids(statistic_type)`    | `list[StatisticMeta]`       | as `call_list`                |
| `HassWebSocket.get_states()`                     | `list[State]`               | as `call_list`                |
| `HassWebSocket.get_config()`, `get_services()`   | `JsonObject`                | as `call_object`              |
| `HassWebSocket.call_service(domain, service, *, target, service_data, return_response)` | `JsonValue` | -        |

The typed methods narrow with `cast` after the shape check; fields are not validated. The `TypedDict`s live in
`somestuff.hassstuff.models` and are re-exported from `somestuff.hassstuff.client`. All are `total=False`, so
read fields with `.get()`. mypy rejects an unknown key in `entry["…"]`; `entry.get("…")` with an unknown key
is typed `object`, which only fails once the value is used as a concrete type.

| Type                  | Source                           |
|-----------------------|----------------------------------|
| `Context`             | `context` of a `State`           |
| `State`               | REST `/api/states`               |
| `EntityRegistryEntry` | WS `config/entity_registry/list` |
| `DeviceRegistryEntry` | WS `config/device_registry/list` |
| `AreaRegistryEntry`   | WS `config/area_registry/list`   |
| `StatisticMeta`       | WS `recorder/list_statistic_ids` |
| `LabelRegistryEntry`  | WS `config/label_registry/list`  |
| `FloorRegistryEntry`  | WS `config/floor_registry/list`  |
| `StateChangedEvent`   | `state_changed` event object (`data`: `StateChangedData`) |

### Long-lived WebSocket connection (events, threads, reconnect)

`HassWebSocket` runs one daemon reader thread per connection. `call()` is thread-safe; the timeout
(`HassConfig.timeout`, or `request(msg_type, payload, timeout=...)`) is an overall deadline per request, and an idle
connection never times out.

```python
def on_event(event: JsonObject) -> None:  # runs on the reader thread: be quick, never call ws.call() here
    ...

def on_lost(exc: BaseException | None) -> None:  # reader thread, once, not after close(); hand off to your own thread
    ...

ws = HassWebSocket(config, on_disconnect=on_lost)
ws.connect()  # or `with ws:`; close() is the counterpart
sub = ws.subscribe_events(on_event, "state_changed")  # also: subscribe_trigger(); ws.unsubscribe(sub)
states = ws.get_states()
ws.call_service("light", "turn_on", target={"entity_id": "light.a"})
```

- Errors: everything is a `HassError`; `HassConnectionError` (not connected / connection lost, pending calls are failed
  with it) and `HassTimeoutError` (also a `TimeoutError`) are subclasses.
- On an unexpected loss `is_connected` becomes `False`, pending calls fail, then `on_disconnect` is called. There is no
  automatic reconnect: call `connect()` again (own back-off), which opens a fresh authenticated socket with **no
  subscriptions** - re-subscribe and re-read states and registries.
- Exceptions in callbacks and in the hook are logged via `logging.getLogger("somestuff.hassstuff.client")` and
  swallowed. `HassConfig.token` is excluded from `repr()` and from error messages.
- `call()` rejects the reserved payload keys `id` and `type`.

## Limits

- `put`/`save` replace the whole object. First `get`, then edit, then `put` (without `--dry-run`).
- `delete` asks for confirmation, `--yes` skips it.
- Helpers created through config flows (template, utility meter, threshold, group …) do not go through
  `helper`, only through `config_entries/flow` (possible via `ws`, but multi-step).
- YAML dashboards and hand-written automations in `automations.yaml` without `id` are not writable.
