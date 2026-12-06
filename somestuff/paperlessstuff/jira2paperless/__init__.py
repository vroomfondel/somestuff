"""jira2paperless: copy Jira Server attachments into Paperless-ngx (import, ``--reconcile``, ``--company-review``).

Modules:
    config: TOML configuration (hosts, tokens, company rules); nothing site-specific lives in the code.
    models: Typed Jira/Paperless payloads and the plan dataclasses.
    rules: Pure heuristics (company from title/content, document type, dates).
    clients: Jira and Paperless REST clients (``requests``, extra ``jira``).
    importer: Import workflow.
    reconcile: Reconcile workflow.
    company_review: Company review and apply.
    cli: Typer CLI, ``python -m somestuff.paperlessstuff.jira2paperless``.
"""
