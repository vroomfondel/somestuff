"""Typer CLI: jira2paperless."""

from typing import Annotated

import typer
from loguru import logger as glogger

from somestuff.paperlessstuff import configure_logging, print_banner
from somestuff.paperlessstuff.jira2paperless.config import CONFIG_ENV, DEFAULT_CONFIG_PATH, load_config

logger = glogger.bind(classname="cli")

HELP = """Copy Jira Server attachments into Paperless-ngx.

Default is a dry run: only Jira is read and a plan CSV is written. Only --apply uploads. --reconcile, --company-apply
and --company-review --apply-auto write to Paperless."""

app = typer.Typer(add_completion=False)


@app.command(help=HELP)
def main(
    config: Annotated[
        str | None, typer.Option("--config", envvar=CONFIG_ENV, help=f"TOML config (default {DEFAULT_CONFIG_PATH})")
    ] = None,
    jql: Annotated[str | None, typer.Option("--jql", help="JQL (default: jira.default_jql from the config)")] = None,
    apply: Annotated[bool, typer.Option("--apply", help="really upload to Paperless (otherwise dry run)")] = False,
    plan: Annotated[str, typer.Option("--plan")] = "jira2paperless-plan.csv",
    limit: Annotated[int, typer.Option("--limit", help="at most N uploads (for testing)")] = 0,
    no_gpt: Annotated[bool, typer.Option("--no-gpt", help="no paperless-gpt-auto tag on upload")] = False,
    reconcile: Annotated[
        bool, typer.Option("--reconcile", help="after paperless-gpt: reset date/type/source tags/Jira fields")
    ] = False,
    company_review: Annotated[
        str | None,
        typer.Option(
            "--company-review",
            "--firma-review",
            metavar="CSV",
            help="write company suggestions as CSV (changes nothing)",
        ),
    ] = None,
    apply_auto: Annotated[
        bool, typer.Option("--apply-auto", help="with --company-review: apply unambiguous suggestions directly")
    ] = False,
    company_apply: Annotated[
        str | None,
        typer.Option(
            "--company-apply", "--firma-apply", metavar="CSV", help="apply the 'decision' column of a review CSV"
        ),
    ] = None,
) -> None:
    """Run the dry run, import, reconcile or company review.

    Args:
        config: Path of the TOML config.
        jql: JQL overriding the configured default.
        apply: Upload to Paperless instead of only writing the plan.
        plan: Output path of the plan CSV.
        limit: Maximum number of uploads (0 = unlimited).
        no_gpt: Do not tag uploads for paperless-gpt.
        reconcile: Reconcile instead of importing.
        company_review: Write the company review CSV to this path.
        apply_auto: With ``company_review``: apply the unambiguous suggestions.
        company_apply: Apply the decisions of this review CSV.
    """
    configure_logging()
    print_banner("jira2paperless")

    from somestuff.paperlessstuff.jira2paperless.clients import Jira
    from somestuff.paperlessstuff.jira2paperless.company_review import company_apply as do_company_apply
    from somestuff.paperlessstuff.jira2paperless.company_review import company_review as do_company_review
    from somestuff.paperlessstuff.jira2paperless.importer import run_import, write_plan
    from somestuff.paperlessstuff.jira2paperless.reconcile import reconcile as do_reconcile
    from somestuff.paperlessstuff.jira2paperless.rules import Rules

    cfg = load_config(config)
    if company_apply:
        do_company_apply(cfg, company_apply)
        return
    rules = Rules(cfg)
    js = Jira(cfg.jira.base_url, cfg.jira_token())
    if company_review:
        do_company_review(cfg, rules, js, company_review, apply_auto)
        return
    plans = [
        rules.plan_attachment(i, att)
        for i in js.issues(jql or cfg.jira.default_jql)
        for att in sorted(i["fields"].get("attachment") or [], key=lambda x: int(x["id"]))
    ]
    write_plan(plans, plan)
    n_skip = sum(1 for p in plans if p.skip)
    logger.info(f"{len(plans)} attachments, {n_skip} skipped -> plan: {plan}")
    if reconcile:
        do_reconcile(cfg, plans)
        return
    if not apply:
        return
    run_import(cfg, js, plans, limit, no_gpt)


if __name__ == "__main__":
    app()
