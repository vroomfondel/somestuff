# AGENTS.md

Collection of Python utilities (IoT, weather, DNS, Home Assistant, Paperless, k3s) published as `somestuff-<pkg>` on PyPI,
plus standalone Docker image builds. Code, docs, docstrings and commit messages are in English.

## Commit messages

Format:

```
<summary>

- <change 1>
- <change 2>
```

Rules:

- Subject: just the summary, no scope or type prefix (no `feat:`, `fix:`, `docs:`, no `(paperlessstuff)`), no trailing
  period, at most 72 characters.
- Summary in imperative mood, capitalized: `Add`, `Update`, `Remove`, `Fix`, `Bump`.
- One blank line, then a bullet list (`- `), one bullet per logical change, each starting with a capitalized imperative
  verb and ending with a period.
- Put file names, classes, functions, config keys and env vars in backticks: `rules.toml`, `SourceTagsConfig`,
  `HOOK_MAIL_INTAKE`.
- A version bump is its own bullet: `- Bump version to 0.1.3.`
- Describe what the diff changes. Do not invent motivation, test results or deployment state.
- No emojis, no em dashes, no `Co-Authored-By` or other trailers, no closing remarks.
- Never copy secret values (tokens, passwords, private keys) or personal data (names, addresses, IPs, hostnames) from
  the diff into the message; name the variable or file instead.
- Output only the commit message, without a code fence.

Example:

```
Add support for stripping guessed source tags to paperlessstuff

- Introduce `SourceTagsConfig` to manage origin tags and the `guess_marker`.
- Update the decision engine to strip these tags if `strip_guessed` is enabled.
- Update `rules.toml` and `README.md` for the new configuration.
- Bump version to 0.1.3.
```

## Code

- Code comments: one line, only for constraints (what breaks, which version, which upstream bug), no em dashes.
- Black with line length 120, mypy clean; no `from __future__ import annotations`.
- Never add `somestuff/__init__.py` (PEP 420 namespace package).
- Markdown tables are column-aligned.
- Never put real credentials in this repo; secrets live in `config.local.yaml` and other `*.local.*` files, which are
  never committed or printed.
