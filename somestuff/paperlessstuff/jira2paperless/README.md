# jira2paperless

Copies Jira Server attachments into [Paperless-ngx](https://docs.paperless-ngx.com/). Only PDFs and images are
imported; archives, screenshots and everything else are recorded as `skip`. Default is a dry run: only Jira is read
and a plan CSV is written. Nothing is uploaded without `--apply`.

## Installation

```bash
pip install "somestuff-paperlessstuff[jira]"
```

`requests` is an optional extra so that the webhook service does not pull it in.

## Configuration

A TOML file that is not part of the repository. Lookup order: `--config`, `$J2P_CONFIG`,
`~/.config/paperlessstuff/jira2paperless.toml`. [`jira2paperless.example.toml`](jira2paperless.example.toml) shows
every key with placeholder values. Tokens are never stored in the file: the environment variable named by
`token_env` (default `JIRA_TOKEN`, `PAPERLESS_TOKEN`) wins, otherwise `token_file` is read.

| Section / key                             | Meaning                                                                                             |
|-------------------------------------------|-----------------------------------------------------------------------------------------------------|
| `[jira]`                                  | `base_url`, `token_file`, `token_env`, `default_jql` (used without `--jql`)                         |
| `[paperless]`                             | `base_url` (env `PAPERLESS_URL` overrides), token, field ids, tag and field names                   |
| `[paths]`                                 | `state_db`, `cache_dir` (env `J2P_STATE_DB`, `J2P_CACHE` override)                                  |
| `[[company]]`                             | `name`, `label`, `tag`, `option_id`, `title_regex`, `title_unless`, `content_regex`                 |
| `[[jira_project_company]]`                | Jira project key to company                                                                         |
| `[[title_conflict]]`                      | `drop` a company hit when `when_with` hit as well, unless the title starts with `unless_startswith` |
| `entity_tags_extra`                       | Company-like tags (e.g. "Privat") that must not coexist with another company tag                    |
| `[doctype]`                               | Extra regex fragments for statement/securities detection                                            |
| `[review]`, `[[review.filename_company]]` | Personal-name pattern, head length, file name to company                                            |

A company is assigned only if exactly one rule matches the issue title (otherwise the document stays private).
`option_id` is optional; when set, a mismatch with the live select option aborts the run.

Legacy German keys are still accepted: `[[firma]]`, `firma_field_id`, `[[jira_project_firma]]` / `firma`,
`review.filename_firma` / `firma`. The options `--firma-review` and `--firma-apply` remain aliases. `--company-apply`
reads the `decision` column (legacy `entscheidung`) and accepts `private` (legacy `privat`).

## Usage

```bash
python3 -m somestuff.paperlessstuff.jira2paperless --config CFG                       # dry run, writes the plan CSV
python3 -m somestuff.paperlessstuff.jira2paperless --config CFG --apply --jql '...'   # import
python3 -m somestuff.paperlessstuff.jira2paperless --config CFG --reconcile           # after paperless-gpt
python3 -m somestuff.paperlessstuff.jira2paperless --config CFG --company-review out.csv [--apply-auto]
python3 -m somestuff.paperlessstuff.jira2paperless --config CFG --company-apply out.csv
```

Writes to Paperless happen only with `--apply`, `--reconcile`, `--company-apply` and `--company-review --apply-auto`.
Custom fields are only added via `bulk_edit` (`modify_custom_fields`); permissions and owners are never set.

Log markers: `+` imported, `=` duplicate (note only), `!` problem, `~` reconciled, `?` company conflict.

## Batch job

A wrapper that imports with retries and then reconciles until paperless-gpt is done:

```bash
for try in 1 2 3 4 5; do
  python3 -m somestuff.paperlessstuff.jira2paperless --config "$CFG" --apply --jql "$IMPORT_JQL" && break
  sleep 120
done
for i in $(seq 1 96); do
  out=$(python3 -m somestuff.paperlessstuff.jira2paperless --config "$CFG" --reconcile --jql "$RECONCILE_JQL" 2>&1)
  echo "$out" | tail -1 | grep -q ', 0 waiting for paperless-gpt' && break
  sleep 1800
done
```
