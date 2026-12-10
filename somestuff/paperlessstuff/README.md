# paperlessstuff

Webhook service for [Paperless-ngx](https://docs.paperless-ngx.com/) that keeps company tags and
document visibility in step with two select custom fields ("Company", "Company 2" by default), plus its own mail
and folder intake. Replaces a set of Paperless workflows that cannot remove tags or groups
selectively, and the Paperless mail fetcher.

Per document:

- **Mail routes** (`[[mail.route]]`), **origin rules** (`[[origin]]`), the **plus rule** and the
  **folder segment rule** set the company fields, the owner, extra tags and groups. `set_*` always
  sets, `set_ifempty_*` only fills empty targets. Applied on `/added`, right after a mail/folder
  upload and in the sweep for recently added documents (`[sweep] rules_mode`). Routes and origin
  rules are checked top-down; a match ends the chain unless the rule has `end_rules = false`. Plus
  and segment rule run at the end of the chain (`mode`/`segment_mode`: `off`, `set`, `set_ifempty`).
- **Company tags**: exactly the tags of the selected companies; other company tags are removed, the
  private tag ("Private") is removed once a company is set. Non-company tags stay untouched.
- **Visibility**: `view.groups` = current groups minus all company groups plus the groups of the
  selected companies. `change.*` and `view.users` are kept.

Writes happen only on a difference, so the `updated` webhook triggered by the service's own change
ends as a no-op.

## Modules

| Module                           | Content                                                                                                                    |
|----------------------------------|----------------------------------------------------------------------------------------------------------------------------|
| `hook.py`                        | pure `decide()` with rule trace (no I/O), `Hook` (resolves names to IDs, applies decisions, sweep, `on_decision` listener) |
| `api.py`                         | typed Paperless REST client (stdlib `urllib`, API version 9, pydantic models)                                              |
| `config.py`                      | pydantic models of `rules.toml` + `companies.toml`; unknown keys and broken regexes fail                                   |
| `upload.py`                      | shared upload path of both intakes (checksum check, `post_document`, consume task)                                         |
| `filetypes.py`                   | file type from magic bytes, extension, content type                                                                        |
| `mail/parse.py`                  | MIME parsing: attachment selection like Paperless, decoded file names, sender, recipients                                  |
| `mail/intake.py`                 | IMAP loop (IDLE or polling), move by outcome                                                                               |
| `folder/scan.py`                 | folder scan, readiness across two scans, ignore patterns, target paths, retention                                          |
| `folder/intake.py`               | folder polling loop, move by outcome                                                                                       |
| `plugins.py`                     | plugin directory: `on_added` / `on_updated` / `on_decision` per `*.py` file                                                |
| `hook_api.py`                    | FastAPI service and Typer CLI `paperless-hook` (extra `api`)                                                               |
| `rules.toml`                     | sample configuration; the default `--config-dir` is the package directory                                                  |
| `examples/plugins/rule_trace.py` | example `on_decision` plugin: logs the rule trace step by step                                                             |

## Installation

```bash
pip install "somestuff-paperlessstuff[api]"
```

Requires Python 3.14 (IMAP IDLE via `imaplib.IMAP4.idle`).

## Usage

```bash
export PAPERLESS_API_TOKEN=... HOOK_TOKEN=...
paperless-hook --config-dir ./paperless-hook                         # service + sweep thread
paperless-hook --config-dir ./paperless-hook --sweep-once --dry-run  # one full dry run, JSON stats on stdout
python3 -m somestuff.paperlessstuff --help
```

| Option                       | Env var                    | Default                                              |
|------------------------------|----------------------------|------------------------------------------------------|
| `--config-dir`               | `HOOK_CONFIG_DIR`          | package directory                                    |
| `--base-url`                 | `PAPERLESS_BASE_URL`       | `http://paperless.paperless.svc.cluster.local.:8000` |
| `--api-token`                | `PAPERLESS_API_TOKEN`      | —                                                    |
| `--hook-token`               | `HOOK_TOKEN`               | — (required for the service)                         |
| `--listen-host`              | `HOOK_LISTEN_HOST`         | `0.0.0.0`                                            |
| `--listen-port`              | `HOOK_LISTEN_PORT`, `PORT` | `8080`                                               |
| `--dry-run`                  | `HOOK_DRY_RUN`             | off                                                  |
| `--sweep-once`               | —                          | off                                                  |
| `--plugin-dir`               | `HOOK_PLUGIN_DIR`          | — (no plugins)                                       |
| `--mail-intake`              | `HOOK_MAIL_INTAKE`         | off                                                  |
| `--imap-host`                | `IMAP_HOST`                | — (required with mail intake)                        |
| `--imap-user`                | `IMAP_USER`                | — (required with mail intake)                        |
| `--imap-password`            | `IMAP_PASSWORD`            | — (required with mail intake)                        |
| `--imap-port`                | `IMAP_PORT`                | `[mail] port`, else 993 (`tls`) / 143                |
| `--imap-security`            | `IMAP_SECURITY`            | `[mail] security` (`tls`, `starttls`, `none`)        |
| `--imap-idle/--no-imap-idle` | `IMAP_IDLE`                | `[mail] idle` (on)                                   |
| `--imap-delimiter`           | `IMAP_DELIMITER`           | `[mail] delimiter`, else detected via `LIST`         |
| `--folder-intake`            | `HOOK_FOLDER_INTAKE`       | off                                                  |
| `--intake-dir`               | `HOOK_INTAKE_DIR`          | — (required with folder intake)                      |
| `--log-level`                | `HOOK_LOG_LEVEL`           | `info`                                               |

## Routes

| Route           | Purpose                                                                   |
|-----------------|---------------------------------------------------------------------------|
| `GET /healthz`  | liveness, dry-run flag, sweep/mail/folder threads alive, loaded plugins   |
| `POST /added`   | `{"doc_id": <id>}` + header `X-Hook-Token`, origin rules applied, plugins |
| `POST /updated` | same, without origin rules                                                |

Wrong or missing token → 401, missing/invalid `doc_id` → 422, a Paperless error → 500 so Paperless
retries the webhook. In Paperless, create one workflow per trigger (Document Added, Document Updated)
with a webhook action, JSON body `{"doc_id": "{{ doc_id }}"}` and the `X-Hook-Token` header.

The "Document Added" webhook is queued inside the consume transaction and can arrive before the
document is committed. `/added` therefore retries a 404 after 0.5, 1, 2 and 4 s (debug log only) and
answers 500 with a warning when the document is still missing. Both intakes also apply the origin rules
themselves once the consume task
reports the new document id; the sweep (documents added within 24 h, `modified` > last run) catches
up on anything missed.

## Mail intake

Replaces the Paperless mail fetcher. Active with `HOOK_MAIL_INTAKE=1` and `IMAP_HOST`, `IMAP_USER`,
`IMAP_PASSWORD`. One connection stays open: a full pass over the inbox, then IMAP IDLE until the
server reports new mail (`EXISTS`), at the latest after `idle_seconds` another full pass. Without
IDLE (`idle = false`, `IMAP_IDLE=0` or no server support) it polls every `interval_seconds`.

Per mail in the inbox (`SINCE max_age_days`):

1. Sender outside `allowed_senders` (empty = everybody) → **Rejected**.
2. Attachments are selected like Paperless 3.5.1 (rule "attachments only", imap_tools 1.15):
   all non-multipart parts with a file name, a `Content-ID` or type `message/rfc822`; only
   `Content-Disposition: attachment` counts, inline parts are skipped. **Forwarded mails** attached as
   `message/rfc822` are consumed as `.eml` (named after their subject) *and* walked into, so their
   own attachments become separate documents. File names are decoded per RFC 2231 and RFC 2047, raw
   UTF-8 as fallback. The type (magic bytes, extension, content type) must be in `extensions`.
   No attachment left → **No Attachment**.
3. Upload via `post_document`: title = subject, tags from `tags` ("Source: Mail",
   "paperless-gpt-auto", "paperless-gpt-ocr": Paperless sets them only for source Mail, an API
   upload has source API), text fields "Mail Subject", "Mail Sender" (`Name <address>`) and
   "Mail Recipients" (Delivered-To, X-Original-To, To, Cc; lower case, no duplicates, whole addresses up
   to 128 characters). Custom fields go in as `{"<id>": value}` with the upload, never via PATCH.
4. Wait for the consume task, then move: success or duplicate → **Processed**, task failure →
   **Error**. A Paperless or IMAP error leaves the mail in the inbox for the next pass.

Files whose SHA-256 checksum Paperless already has are not uploaded again (restart/retry safe;
documents in the trash are not visible to this check). One log line per mail, with Message-ID.
`HOOK_DRY_RUN` opens the inbox read-only and only logs.

Target folders are created when missing. Folder names use `/` as hierarchy separator and are
translated to the server delimiter (`delimiter`, `IMAP_DELIMITER`, otherwise detected via `LIST`).
Names must be ASCII.

### Plus addresses and the Dovecot pitfall

Postfix uses `recipient_delimiter = +`, Dovecot `lmtp_save_to_detail_mailbox = yes`: a mail to
`paperless+<detail>@` is delivered into the folder `<detail>` **if that folder exists**, otherwise
into INBOX. Consequences:

- A folder whose name equals a detail swallows those mails: they never reach INBOX and are never
  processed. The intake refuses to start when a target folder (`Processed`, `No Attachment`,
  `Error`, `Rejected`) normalizes to a company key or `private`/`privat`. Do not create folders named like
  companies.
- `paperless+Processed@` or `paperless+Error@` land directly in those folders (mailbox names are
  case-sensitive except INBOX) and are not processed either.
- `.` is the server's hierarchy delimiter: `paperless+acme.globex@` looks for the subfolder `globex`
  below `acme`, which does not exist, so the mail goes to INBOX as intended. Creating `acme` with a
  child `globex` would break it.

### Plus rule, routes, wildcard

`[mail.plus]` (`mode = "off" | "set" | "set_ifempty"`, target `address`) resolves the detail of `<local>+<detail>@<domain>`
against the companies: split at `.` or `-`, compared case-insensitively with label and tag without
spaces, dots and dashes (`acme`, `globex`, `initech` for "Initech Ltd"). The first company goes to the first company field,
the second to the second: `paperless+acme.globex@` → ACME + Globex. `paperless+private@` (or `+privat`)
sets no company and logs it. It runs after all routes and origin rules, unless one of them ended the chain;
`set` overwrites both company fields, `set_ifempty` only fills empty ones.

`[[mail.route]]` entries map recipient + address extension to effects, checked top-down before
`[[origin]]`; a match ends the search unless `end_rules = false`:

```toml
[[mail.route]]
recipient = 'paperless@example\.com'   # regex on the base address (without +detail), "*" = any
detail = '(acme[.-])?globex'          # regex on the extension; "*" or omitted = any, "" = none
set_company = "ACME"
set_company2 = "Globex"
set_owner = "jane"                  # Paperless username; replaces an existing owner
add_tags = ["Invoice"]
add_groups = ["Accounting"]         # view permission for a non-company group

[[mail.route]]
recipient = "*"                     # wildcard fallback
detail = "*"
set_ifempty_from_plus = true        # companies from the extension, only for empty fields
```

### `set_*` and `set_ifempty_*`

Every effect that sets a value exists twice, and each rule says explicitly which one it means:

| Always sets (overwrites) | Only fills an empty target     | Target                                      |
|--------------------------|--------------------------------|---------------------------------------------|
| `set_company`            | `set_ifempty_company`          | first company field                         |
| `set_company2`           | `set_ifempty_company2`         | second company field                        |
| `set_owner`              | `set_ifempty_owner`            | owner                                       |
| `set_from_plus = true`   | `set_ifempty_from_plus = true` | both company fields from the plus extension |

"Empty" means empty in the document and not set by an earlier rule of the same pass. Both variants
for one target in the same rule are a configuration error. Mail and folder uploads always belong to
the API token user, so `set_ifempty_owner` never applies to them; use `set_owner`.

The sweep catches up on webhooks Paperless sent too early. Because it runs every few minutes, it
applies the rules as `[sweep] rules_mode` says: `set_ifempty` (default, every `set_*` acts like
`set_ifempty_*`, so manual corrections stay), `as_written` or `off`.

### Several matching rules: `end_rules = false`

By default the first matching route or origin rule ends the chain, including the plus and folder
segment rule at its end. `end_rules = false` applies the rule and keeps checking the following ones.
A later `set_*` overwrites what an earlier rule set, a later `set_ifempty_*` keeps it; tags and
groups accumulate. Every applied rule appears in the log line.

Typical use: one rule decides *who* sees and owns a document, another one *which company* it belongs to.

```toml
[[mail.route]]
name = "accounting inbox: owner, group, tag"
recipient = 'invoices@example\.com'
set_owner = "jane"
add_groups = ["Accounting"]
add_tags = ["Invoice"]
end_rules = false                   # apply and keep searching

[[origin]]
name = "Initech invoices"
match_filename_regex = "^INITECH[-_]"
set_company = "Initech Ltd"

[[origin]]
name = "Globex statements"
match_mail_from = '@globex\.example>?$'
set_company = "Globex"
```

| Mail                                           | Result                                                     |
|------------------------------------------------|------------------------------------------------------------|
| to `invoices@`, attachment `INITECH-4711.pdf`  | owner jane, group Accounting, tag Invoice, company Initech |
| to `invoices@` from `billing@globex.example`   | owner jane, group Accounting, tag Invoice, company Globex  |
| to `invoices@`, any other attachment           | owner jane, group Accounting, tag Invoice; plus rule next  |
| to `paperless@`, attachment `INITECH-4711.pdf` | company Initech only                                       |

## Folder intake

Active with `HOOK_FOLDER_INTAKE=1`; root from `HOOK_INTAKE_DIR` (an NFS mount in the pod). NFS has
no inotify, so the root is polled every `interval_seconds`. A file is ready when size and mtime are
unchanged across two scans. Ignored: directories starting with `.`, file names matching `ignore`
(`.*`, `*.tmp`, `*.part`, `~*`).

Upload via `post_document` (title from the file name, by Paperless) with tags "Source: Folder",
"paperless-gpt-auto", "paperless-gpt-ocr" and the text field "Intake Folder" = relative subfolder
(`acme`, `acme/invoices`; empty in the root). Then the file moves, keeping the subfolder:

| Outcome               | Target                                 |
|-----------------------|----------------------------------------|
| uploaded or duplicate | `.processed/<YYYY-MM-DD>/<subfolder>/` |
| consume task failed   | `.error/<subfolder>/`                  |
| unsupported file type | `.rejected/<subfolder>/`               |
| Paperless error       | stays, retried in the next scan        |

Date folders in `.processed` older than `retention_days` (default 30) are deleted. The segment rule
(`segment_mode = "off" | "set" | "set_ifempty"`) resolves the first subfolder segment exactly like a plus detail: `acme/` → ACME,
`acme.globex/` → ACME + Globex, `private/` → no company. Paperless must not consume the same
directory; give the hook its own intake directory.

## Plugins

`--plugin-dir` / `HOOK_PLUGIN_DIR`: every `*.py` file (not starting with `_`) is loaded in name
order and reloaded when it changes. A plugin defines any of these handlers:

| Handler              | Event           | Runs                                                                                                |
|----------------------|-----------------|-----------------------------------------------------------------------------------------------------|
| `on_added(event)`    | `DocumentEvent` | after the hook's own changes, `/added` webhook only                                                 |
| `on_updated(event)`  | `DocumentEvent` | after the hook's own changes, `/updated` webhook only                                               |
| `on_decision(event)` | `DecisionEvent` | after every decision with evaluated rules or changes: `added`, `updated`, `mail`, `folder`, `sweep` |

```python
from somestuff.paperlessstuff.plugins import DocumentEvent

def on_added(event: DocumentEvent) -> None:
    if not event.dry_run and event.document.title and "Reminder" in event.document.title:
        ...  # event.api is the Paperless client, event.decision what the hook just applied
```

`on_added`/`on_updated` run only from the webhooks — every document passes `/added` once, whether it
came by mail, folder, scan or upload; the intakes and the sweep would run them twice. A failing plugin
is logged and reported in the webhook answer; it does not fail the webhook, so Paperless does not
retry and other plugins do not run again. Handlers can run concurrently (webhook, intake and sweep
threads).

### Rule trace: `on_decision`

`DecisionEvent` carries `source`, `doc_id`, `document`, `decision`, `rules_applied`, `dry_run` and
`api`. `event.decision.trace` records the rule evaluation step by step: every rule with its conditions
and the compared values, match, every effect (`set`, `overwrote 'X'`, `kept 'X' (not empty)`,
`unchanged`, `option unknown`, ...), `end_rules` and the plus/folder fallbacks. `format_trace()` renders
it as log lines. The shipped example [`examples/plugins/rule_trace.py`](examples/plugins/rule_trace.py)
logs it for every decision with evaluated rules; `RULE_TRACE_SOURCES=mail,folder` limits the sources.

```
doc=42 source=mail 'Invoice 4711': rule trace
doc=42   rule 'accounting inbox' | condition match_mail_to '^invoices@' on ['invoices@example.com'] -> true
doc=42   rule 'accounting inbox' | match -> match
doc=42   rule 'accounting inbox' | effect set_owner 'jane' -> overwrote 'paperless-hook'
doc=42   rule 'accounting inbox' | end_rules false -> continue
doc=42   rule 'Initech invoices' | condition match_filename_regex '^INITECH[-_]' on 'INITECH-4711.pdf' -> true
doc=42   rule 'Initech invoices' | match -> match
doc=42   rule 'Initech invoices' | effect set_company 'Initech Ltd' -> set
doc=42   rule 'Initech invoices' | end_rules true -> stop
doc=42   plus | fallback -> skipped: chain ended
doc=42   folder | fallback -> skipped: chain ended
```

## Deployment

[`somestuff_paperless_hook_deployment.yml`](somestuff_paperless_hook_deployment.yml) is a complete example for
Kubernetes next to Paperless-ngx: Secret (API token, hook token, IMAP password), ConfigMap with `rules.toml` and
`companies.toml`, ConfigMap with a plugin, Deployment with the `xomoxcc/somestuff` image and Service. Its header lists
what has to exist in Paperless (fields, tags, groups, the two webhook workflows). Points that matter:

- exactly one replica with `strategy: Recreate`, two pods would process every mail and intake file twice;
- the config directory is mounted at `/config` (`HOOK_CONFIG_DIR`), not `/app`, which holds the code;
- the intake directory is not Paperless's consume directory, and UID 1200 needs write access to it.

## Configuration

`companies.toml` and `rules.toml` from `--config-dir` are merged and validated (unknown keys and
broken regexes stop the start). See the sample `rules.toml` for every key.

```toml
[fields]
company  = "Company"     # old key "firma" is still accepted
company2 = "Company 2"   # old key "firma2"

[tags]
private = "Private"

[behavior]
strip_groups_without_company = true   # also drop company groups from documents without a company

[source_tags]
strip_guessed = true                  # drop origin tags that only paperless-gpt added (default false)
tags          = ["Source: Mail", "Source: Scan"]
guess_marker  = "paperless-gpt-auto-complete"   # added by paperless-gpt in the same change as its suggestions

[sweep]
interval_seconds   = 600             # incremental sweep (modified > last run)
buffer_seconds     = 120
rules_mode         = "set_ifempty"   # rules in the sweep: set_ifempty | as_written | off
rules_window_hours = 24

[[companies]]
label = "ACME"           # option label in the company fields
group = "ACME"           # Paperless group that gets view permission
tag   = "ACME"           # company tag

[[origin]]
name = "Mail from jane"
match_mail_from = 'jane@example\.com'
set_company = "ACME"                 # always; set_ifempty_company keeps an existing company
add_groups = ["Accounting"]
set_owner = "jane"                   # always; set_ifempty_owner only for documents without owner
```

| Condition              | Matches                                                                       |
|------------------------|-------------------------------------------------------------------------------|
| `match_tags_any`       | at least one of the tag names                                                 |
| `match_tags_all`       | all tag names                                                                 |
| `match_owner`          | owner username                                                                |
| `match_filename_regex` | regex on the original file name                                               |
| `match_correspondent`  | correspondent name                                                            |
| `match_field`          | `{"<field name>" = "<regex>"}`, every entry on the field's value              |
| `match_mail_from`      | regex on "Mail Sender"                                                        |
| `match_mail_to`        | regex on every address in "Mail Recipients"                                   |
| `match_mail_detail`    | regex on every plus detail of the plus address                                |
| `match_recipient`      | `{address = "<regex>", detail = "<regex>"}` on the same address, `*` wildcard |
| `match_folder`         | regex on "Intake Folder"                                                      |

Effects: `set_company`/`set_ifempty_company`, `set_company2`/`set_ifempty_company2`, `set_owner`/`set_ifempty_owner`,
`set_from_plus`/`set_ifempty_from_plus`, `add_tags`, `add_groups` (view permission for further groups; the hook
only ever removes company groups, so these stay), `end_rules` (default `true`; `false` keeps checking the next rules).
The old keys `set_firma`, `set_firma2`, `owner_only_if_unowned` and `resolve_plus` are rejected.
Regexes are searched case-insensitively (`match_recipient` and routes match the whole value). IDs of
fields, options, tags, groups and users are resolved by name at runtime and cached for five minutes.
A company whose group or tag does not exist is logged and ignored.

### Guessed origin tags: `[source_tags]`

paperless-gpt picks its tags from every tag in Paperless, origin tags included. With `strip_guessed = true` the
hook reads the document history and removes an origin tag that was only ever added in a change that also adds
`guess_marker`. Example, a mail document:

```
System          + Source: Mail                                         (upload)
paperless-gpt   + paperless-gpt-auto-complete, Source: Scan, ACME      (suggestions)
hook            - Source: Scan                                         (guessed origin tag)
                - ACME                                                 (company tag without a company)
```

`Source: Mail` stays, and so does any origin tag that was also added by an upload, in the UI or by a bulk edit.
The webhook reads the history whenever a document carries an origin tag; the sweep only from two origin tags on,
so a full sweep does not fetch the history of every document. A history that cannot be read keeps all tags.

## jira2paperless

Copies Jira Server attachments (PDFs and images) into Paperless-ngx: import, `--reconcile` after paperless-gpt and
`--company-review` for company suggestions. Everything site-specific (hosts, token files, companies, regex rules)
lives in a TOML file outside the repository, see [`jira2paperless/README.md`](jira2paperless/README.md).

```bash
pip install "somestuff-paperlessstuff[jira]"
python3 -m somestuff.paperlessstuff.jira2paperless --config ~/.config/paperlessstuff/jira2paperless.toml --help
```
