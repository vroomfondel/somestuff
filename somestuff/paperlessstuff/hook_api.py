#!/usr/bin/env python3
"""HTTP API for Paperless-ngx webhook workflows: ``paperless-hook``.

Routes:

* ``GET  /healthz``  — liveness, dry-run flag, sweep/mail threads alive, loaded plugins.
* ``POST /added``    — ``{"doc_id": <id>}``, header ``X-Hook-Token``; origin rules + company tags/groups.
* ``POST /updated``  — same, without origin rules.

Background threads: the sweep (full at start, then incremental), with ``HOOK_MAIL_INTAKE=1`` the
IMAP mail intake and with ``HOOK_FOLDER_INTAKE=1`` the folder intake below ``HOOK_INTAKE_DIR``. Errors answer 5xx so that Paperless retries the webhook.

Usage::

    paperless-hook                                  # service + sweep thread
    paperless-hook --sweep-once --dry-run           # one full dry run, statistics as JSON on stdout
    python3 -m somestuff.paperlessstuff --config-dir ./paperless-hook
"""

import hmac
import json
import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import typer
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from loguru import logger as glogger
from pydantic import BaseModel, ValidationError

from somestuff.paperlessstuff import __version__, configure_logging, print_banner
from somestuff.paperlessstuff.api import Api, PaperlessError
from somestuff.paperlessstuff.config import HookConfig, MailConfig, load_config
from somestuff.paperlessstuff.folder.intake import FolderIntake
from somestuff.paperlessstuff.hook import Hook, sweep_loop
from somestuff.paperlessstuff.mail.intake import ImapCredentials, MailIntake
from somestuff.paperlessstuff.plugins import DocumentEvent, PluginManager

logger = glogger.bind(classname="hook_api")

DEFAULT_CONFIG_DIR = Path(__file__).parent
DEFAULT_BASE_URL = "http://paperless.paperless.svc.cluster.local.:8000"


class HookPayload(BaseModel):
    """Webhook body.

    Attributes:
        doc_id: Document id; Paperless sends it as string.
    """

    doc_id: int


class PluginOutcome(BaseModel):
    """Result of one plugin in the webhook answer.

    Attributes:
        plugin: Plugin name.
        ok: Ran without exception.
        error: Exception text.
    """

    plugin: str
    ok: bool
    error: str | None = None


class HookResult(BaseModel):
    """Webhook answer.

    Attributes:
        doc_id: Document id.
        changed: The hook changed the document.
        plugins: Plugin results; absent without plugin directory.
    """

    doc_id: int
    changed: bool
    plugins: list[PluginOutcome] | None = None


class Health(BaseModel):
    """Liveness answer.

    Attributes:
        status: Always ``ok``.
        dry_run: Dry-run mode.
        sweep_running: Sweep thread alive.
        mail_running: Mail thread alive; absent when the intake is off.
        folder_running: Folder thread alive; absent when the intake is off.
        plugins: Loaded plugins; absent without plugin directory.
    """

    status: str
    dry_run: bool
    sweep_running: bool
    mail_running: bool | None = None
    folder_running: bool | None = None
    plugins: list[str] | None = None


def _check_token(request: Request, x_hook_token: Annotated[str, Header()] = "") -> None:
    """Reject a request without the expected ``X-Hook-Token``.

    Args:
        request: Current request (holds the secret in ``app.state``).
        x_hook_token: Header value.

    Raises:
        HTTPException: 401 on a missing or wrong token, or when no secret is configured.
    """
    secret: str = request.app.state.secret
    if not secret or not hmac.compare_digest(x_hook_token, secret):
        raise HTTPException(status_code=401, detail="unauthorized")


def _alive(thread: threading.Thread | None) -> bool:
    """Thread exists and runs.

    Args:
        thread: Thread or ``None``.

    Returns:
        Whether it is alive.
    """
    return thread is not None and thread.is_alive()


def create_app(
    hook: Hook,
    secret: str,
    *,
    sweep_interval: int = 600,
    sweep_buffer: int = 120,
    mail_intake: MailIntake | None = None,
    folder_intake: FolderIntake | None = None,
    plugins: PluginManager | None = None,
) -> FastAPI:
    """Build the FastAPI app and start the background threads in its lifespan.

    Args:
        hook: Hook instance.
        secret: Expected ``X-Hook-Token``; empty rejects every webhook.
        sweep_interval: Pause between sweeps; ``0`` disables the sweep thread.
        sweep_buffer: Overlap of the incremental sweep.
        mail_intake: Mail intake to run in a thread, or ``None``.
        folder_intake: Folder intake to run in a thread, or ``None``.
        plugins: Plugin manager, or ``None``; also receives every decision (``on_decision``).

    Returns:
        The app.
    """
    threads: dict[str, threading.Thread] = {}
    if plugins is not None:
        hook.decision_listener = plugins.run_decision

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Start sweep, mail and folder threads, stop them on shutdown.

        Args:
            app: The app.

        Yields:
            Nothing; the app runs meanwhile.
        """
        app.state.secret = secret
        stop = threading.Event()
        if sweep_interval > 0:
            threads["sweep"] = threading.Thread(
                target=sweep_loop, args=(hook, sweep_interval, sweep_buffer, stop), daemon=True, name="sweep"
            )
        if mail_intake is not None:
            threads["mail"] = threading.Thread(target=mail_intake.loop, args=(stop,), daemon=True, name="mail")
        if folder_intake is not None:
            threads["folder"] = threading.Thread(target=folder_intake.loop, args=(stop,), daemon=True, name="folder")
        for t in threads.values():
            t.start()
        yield
        stop.set()

    app = FastAPI(title="paperless-hook", version=__version__, lifespan=lifespan)

    @app.get("/healthz", response_model_exclude_none=True)
    def healthz() -> Health:
        """Liveness.

        Returns:
            Thread and plugin state.
        """
        return Health(
            status="ok",
            dry_run=hook.dry_run,
            sweep_running=_alive(threads.get("sweep")),
            mail_running=_alive(threads.get("mail")) if mail_intake is not None else None,
            folder_running=_alive(threads.get("folder")) if folder_intake is not None else None,
            plugins=plugins.names if plugins is not None else None,
        )

    # Sync handlers: FastAPI runs them in its threadpool, Hook.process_doc blocks on urllib and the lock.
    def _process(doc_id: int, kind: Literal["added", "updated"]) -> HookResult:
        """Apply the hook, then run the plugins.

        Args:
            doc_id: Document id.
            kind: Webhook kind; origin rules only for ``added``.

        Returns:
            The answer.

        Raises:
            HTTPException: 500 when the hook failed (Paperless retries).
        """
        try:
            if kind == "added":
                hook.wait_until_visible(doc_id)
            d = hook.process_doc(doc_id, kind, origin=kind == "added")
        except PaperlessError as e:
            log = logger.warning if e.status == 404 else logger.error
            log(f"doc={doc_id} error: {e}")
            raise HTTPException(status_code=500, detail=str(e)[:200]) from e
        except Exception as e:
            logger.error(f"doc={doc_id} error: {e}")
            raise HTTPException(status_code=500, detail=str(e)[:200]) from e
        result = HookResult(doc_id=doc_id, changed=not d.noop)
        if plugins is None or not plugins.refresh():
            return result
        try:
            document = hook.fetch(doc_id)
        except Exception as e:
            logger.error(f"doc={doc_id} plugins skipped, document not readable: {e}")
            result.plugins = []
            return result
        event = DocumentEvent(kind, doc_id, document, d, hook.api, hook.dry_run)
        result.plugins = [PluginOutcome(plugin=r.plugin, ok=r.ok, error=r.error or None) for r in plugins.run(event)]
        return result

    @app.post("/added", dependencies=[Depends(_check_token)], response_model_exclude_none=True)
    def added(payload: HookPayload) -> HookResult:
        """Webhook "Document Added".

        Args:
            payload: Body with ``doc_id``.

        Returns:
            The answer.
        """
        return _process(payload.doc_id, "added")

    @app.post("/updated", dependencies=[Depends(_check_token)], response_model_exclude_none=True)
    def updated(payload: HookPayload) -> HookResult:
        """Webhook "Document Updated".

        Args:
            payload: Body with ``doc_id``.

        Returns:
            The answer.
        """
        return _process(payload.doc_id, "updated")

    return app


def mail_settings(
    cfg: HookConfig,
    *,
    port: int | None,
    security: str | None,
    idle: bool | None,
    delimiter: str | None,
) -> MailConfig:
    """Apply environment/CLI overrides to ``[mail]``.

    Args:
        cfg: Configuration.
        port: ``IMAP_PORT``.
        security: ``IMAP_SECURITY`` (``tls``, ``starttls``, ``none``).
        idle: ``IMAP_IDLE``.
        delimiter: ``IMAP_DELIMITER``.

    Returns:
        The validated mail configuration.

    Raises:
        pydantic.ValidationError: An override is invalid.
    """
    data = cfg.mail.model_dump()
    overrides: dict[str, int | str | bool] = {}
    if port is not None:
        overrides["port"] = port
    if security:
        overrides["security"] = security
    if idle is not None:
        overrides["idle"] = idle
    if delimiter:
        overrides["delimiter"] = delimiter
    return MailConfig.model_validate({**data, **overrides})


app = typer.Typer(add_completion=False, rich_markup_mode=None)


@app.command()
def serve(
    config_dir: Path = typer.Option(
        DEFAULT_CONFIG_DIR, "--config-dir", envvar="HOOK_CONFIG_DIR", help="directory with rules.toml/companies.toml"
    ),
    base_url: str = typer.Option(DEFAULT_BASE_URL, "--base-url", envvar="PAPERLESS_BASE_URL", help="Paperless URL"),
    api_token: str = typer.Option(
        "", "--api-token", envvar="PAPERLESS_API_TOKEN", show_default=False, help="Paperless API token"
    ),
    hook_token: str = typer.Option(
        "", "--hook-token", envvar="HOOK_TOKEN", show_default=False, help="expected X-Hook-Token header"
    ),
    listen_host: str = typer.Option("0.0.0.0", "--listen-host", envvar="HOOK_LISTEN_HOST", help="bind address"),
    listen_port: int = typer.Option(8080, "--listen-port", envvar=["HOOK_LISTEN_PORT", "PORT"], help="bind port"),
    dry_run: bool = typer.Option(False, "--dry-run", envvar="HOOK_DRY_RUN", help="only log what would change"),
    sweep_once: bool = typer.Option(False, "--sweep-once", help="one full sweep, statistics as JSON, then exit"),
    plugin_dir: Path | None = typer.Option(
        None, "--plugin-dir", envvar="HOOK_PLUGIN_DIR", help="directory with *.py plugins (on_added/on_updated)"
    ),
    mail_intake: bool = typer.Option(False, "--mail-intake", envvar="HOOK_MAIL_INTAKE", help="run the IMAP intake"),
    imap_host: str = typer.Option("", "--imap-host", envvar="IMAP_HOST", help="IMAP server"),
    imap_user: str = typer.Option("", "--imap-user", envvar="IMAP_USER", help="IMAP login"),
    imap_password: str = typer.Option(
        "", "--imap-password", envvar="IMAP_PASSWORD", show_default=False, help="IMAP password"
    ),
    imap_port: int | None = typer.Option(None, "--imap-port", envvar="IMAP_PORT", help="overrides [mail] port"),
    imap_security: str | None = typer.Option(
        None, "--imap-security", envvar="IMAP_SECURITY", help="tls, starttls or none; overrides [mail] security"
    ),
    imap_idle: bool | None = typer.Option(
        None, "--imap-idle/--no-imap-idle", envvar="IMAP_IDLE", help="overrides [mail] idle"
    ),
    imap_delimiter: str | None = typer.Option(
        None, "--imap-delimiter", envvar="IMAP_DELIMITER", help="overrides [mail] delimiter"
    ),
    folder_intake: bool = typer.Option(
        False, "--folder-intake", envvar="HOOK_FOLDER_INTAKE", help="run the folder intake"
    ),
    intake_dir: Path | None = typer.Option(
        None, "--intake-dir", envvar="HOOK_INTAKE_DIR", help="root directory of the folder intake"
    ),
    log_level: str = typer.Option("info", "--log-level", envvar="HOOK_LOG_LEVEL", help="debug/info/warning/error"),
) -> None:
    """Run the webhook service (or one sweep).

    Args:
        config_dir: Directory with ``rules.toml`` and ``companies.toml``.
        base_url: Paperless base URL.
        api_token: Paperless API token.
        hook_token: Expected ``X-Hook-Token``.
        listen_host: Bind address.
        listen_port: Bind port.
        dry_run: Only log changes; mail intake read-only.
        sweep_once: One full sweep, statistics on stdout, exit.
        plugin_dir: Plugin directory.
        mail_intake: Run the IMAP intake.
        imap_host: IMAP server.
        imap_user: IMAP login.
        imap_password: IMAP password.
        imap_port: Port override.
        imap_security: Security override.
        imap_idle: IDLE override.
        imap_delimiter: Delimiter override.
        folder_intake: Run the folder intake.
        intake_dir: Root directory of the folder intake.
        log_level: Log level.

    Raises:
        typer.Exit: Missing token, credentials or invalid configuration.
        typer.BadParameter: Unknown log level.
    """
    level = log_level.upper()
    if level not in logging.getLevelNamesMapping():
        raise typer.BadParameter(f"unknown log level {log_level!r}", param_hint="--log-level")
    os.environ["LOGURU_LEVEL"] = level
    configure_logging()
    print_banner("paperless-hook")
    if not api_token:
        logger.error("no API token (PAPERLESS_API_TOKEN)")
        raise typer.Exit(code=2)
    try:
        cfg = load_config(config_dir.expanduser())
    except ValidationError as e:
        logger.error(f"configuration in {config_dir} invalid:\n{e}")
        raise typer.Exit(code=2) from e
    hook = Hook(Api(base_url, api_token), cfg, dry_run=dry_run)
    plugins = PluginManager(plugin_dir.expanduser()) if plugin_dir is not None else None
    if sweep_once:
        if plugins is not None:
            hook.decision_listener = plugins.run_decision
        st = hook.sweep(None)
        typer.echo(json.dumps({**st.summary(), "examples": st.examples}, indent=1, ensure_ascii=False))
        return
    if not hook_token:
        logger.error("HOOK_TOKEN missing")
        raise typer.Exit(code=2)
    intake: MailIntake | None = None
    if mail_intake:
        if not (imap_host and imap_user and imap_password):
            logger.error("HOOK_MAIL_INTAKE=1 but IMAP_HOST/IMAP_USER/IMAP_PASSWORD missing")
            raise typer.Exit(code=2)
        try:
            settings = mail_settings(
                cfg, port=imap_port, security=imap_security, idle=imap_idle, delimiter=imap_delimiter
            )
        except ValidationError as e:
            logger.error(f"IMAP settings invalid:\n{e}")
            raise typer.Exit(code=2) from e
        intake = MailIntake(hook, settings, ImapCredentials(imap_host, imap_user, imap_password))
    folder: FolderIntake | None = None
    if folder_intake:
        if intake_dir is None:
            logger.error("HOOK_FOLDER_INTAKE=1 but HOOK_INTAKE_DIR missing")
            raise typer.Exit(code=2)
        folder = FolderIntake(hook, cfg.folder, intake_dir.expanduser())
    logger.info(
        f"config {config_dir}, paperless {base_url}, dry_run={dry_run}, mail={intake is not None}, "
        f"folder={folder.root if folder is not None else '-'}, "
        f"plugins={plugins.names if plugins is not None else '-'}"
    )
    # log_config=None keeps uvicorn on the root logger, which configure_logging intercepts into loguru.
    uvicorn.run(
        create_app(
            hook,
            hook_token,
            sweep_interval=cfg.sweep.interval_seconds,
            sweep_buffer=cfg.sweep.buffer_seconds,
            mail_intake=intake,
            folder_intake=folder,
            plugins=plugins,
        ),
        host=listen_host,
        port=listen_port,
        log_config=None,
        access_log=level == "DEBUG",
    )


if __name__ == "__main__":
    app()
