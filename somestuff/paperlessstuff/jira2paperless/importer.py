"""Import workflow: plan CSV, upload to Paperless, idempotent via state DB and attachment id."""

import csv
import dataclasses
import datetime as dt
import hashlib
import sqlite3

from loguru import logger as glogger

from somestuff.paperlessstuff.jira2paperless.clients import Jira, connect_paperless, load_companies
from somestuff.paperlessstuff.jira2paperless.config import Config
from somestuff.paperlessstuff.jira2paperless.models import CfValue, CompanyRef, Plan, UploadMeta
from somestuff.paperlessstuff.jira2paperless.rules import fallback_created

logger = glogger.bind(classname="importer")


def open_state(cfg: Config) -> sqlite3.Connection:
    """Open (and create) the state database.

    Args:
        cfg: Loaded configuration.

    Returns:
        The connection.
    """
    path = cfg.state_db()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60)
    db.execute("""CREATE TABLE IF NOT EXISTS done(
        attachment_id INTEGER PRIMARY KEY, issue TEXT, filename TEXT, sha256 TEXT,
        doc_id INTEGER, status TEXT, info TEXT, ts TEXT)""")
    return db


def effective_entity(p: Plan, companies: dict[str, CompanyRef]) -> str | None:
    """Company of a plan if it exists in the company field.

    Args:
        p: Plan of an attachment.
        companies: Live companies.

    Returns:
        The company name or ``None`` (document stays private).
    """
    return p.entity if p.entity in companies else None


def write_plan(plans: list[Plan], path: str) -> None:
    """Write the plan CSV.

    Args:
        plans: Plans of all attachments.
        path: Output file.
    """
    names = [f.name for f in dataclasses.fields(Plan)]
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=names if plans else ["-"])
        w.writeheader()
        w.writerows(dataclasses.asdict(p) for p in plans)


def run_import(cfg: Config, js: Jira, plans: list[Plan], limit: int, no_gpt: bool) -> None:
    """Upload all planned attachments that are not done yet.

    Args:
        cfg: Loaded configuration.
        js: Jira client.
        plans: Plans of all attachments.
        limit: Stop after this many uploads (0 = unlimited).
        no_gpt: Do not add the paperless-gpt tag.
    """
    pl = connect_paperless(cfg)
    companies = load_companies(cfg, pl)
    pc = cfg.paperless
    t_src = pl.ensure("tags", pc.source_tag, {"color": "#0052cc", "matching_algorithm": 0})
    cf_url = pl.ensure("custom_fields", pc.field_jira_url, {"data_type": "url"})
    cf_aid = pl.ensure("custom_fields", pc.field_attachment_id, {"data_type": "integer"})
    cf_per = pl.ensure("custom_fields", pc.field_period, {"data_type": "string"})
    db, done = open_state(cfg), 0
    seen = {r[0] for r in db.execute("SELECT attachment_id FROM done WHERE status IN ('ok','duplicate','skip')")}

    for p in plans:
        if p.attachment_id in seen:
            continue

        def rec(st: str, doc: int | None = None, info: str = "", sha: str = "", p: Plan = p) -> None:
            """Persist the outcome immediately; an open transaction would lock the DB on NFS."""
            db.execute(
                "INSERT OR REPLACE INTO done VALUES (?,?,?,?,?,?,?,?)",
                (p.attachment_id, p.issue, p.filename, sha, doc, st, info, dt.datetime.now().isoformat()),
            )
            db.commit()

        if p.skip:
            rec("skip", info=p.skip)
            continue
        if limit and done >= limit:
            break

        if doc := pl.find_by_attachment_id(pc.field_attachment_id, p.attachment_id):
            rec("ok", doc, "found by attachment id")
            continue

        path = js.download(p, cfg.cache_dir())
        sha = hashlib.sha256(path.read_bytes()).hexdigest()

        ent = effective_entity(p, companies)
        tags = [t_src] + ([pl.tag_id(companies[ent].tag)] if ent and pl.tag_id(companies[ent].tag) else [])
        if not no_gpt:
            tags.append(pl.ensure("tags", pc.gpt_tag))
        fields: dict[int, CfValue] = {cf_url: p.issue_url, cf_aid: p.attachment_id}
        if p.period:
            fields[cf_per] = p.period
        if ent:
            fields[pc.company_field_id] = companies[ent].option_id
        meta = UploadMeta(
            title=p.title,
            created=p.created,
            tags=[t for t in tags if t is not None],
            document_type=pl.ensure("document_types", p.document_type) if p.document_type else None,
            correspondent=(
                pl.ensure("correspondents", p.correspondent, {"matching_algorithm": 6}) if p.correspondent else None
            ),
            custom_fields=fields,
        )
        note_dup = f"Also attached to {p.issue} ({p.issue_url}, attachment {p.attachment_id}, {p.filename})"

        if doc := pl.find_by_checksum(sha):
            pl.add_note(doc, note_dup)
            rec("duplicate", doc, "pre-check", sha)
            logger.info(f"= {p.issue} {p.filename} -> #{doc} (dup)")
            continue

        status, doc, info = pl.wait(pl.upload(path, meta))
        if status == "duplicate" and doc:
            pl.add_note(doc, note_dup)
        elif status == "ok" and not p.created and doc:
            if fb := fallback_created(pl.get_doc(doc), p.att_created):
                pl.patch_doc(doc, {"created": fb})
                info = "created←attachment"
        rec(status, doc, info, sha)
        done += 1
        line = f"{'+' if status == 'ok' else '!'} {p.issue} {p.filename} -> {status} #{doc} {info[:80]}"
        (logger.info if status == "ok" else logger.warning)(line)

    logger.info(f"done: {done} uploaded")
