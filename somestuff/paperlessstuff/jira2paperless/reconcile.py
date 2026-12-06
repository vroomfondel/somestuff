"""Reconcile workflow: restore what is known from Jira after paperless-gpt has touched the documents."""

from loguru import logger as glogger

from somestuff.paperlessstuff.jira2paperless.clients import connect_paperless, load_companies
from somestuff.paperlessstuff.jira2paperless.config import Config
from somestuff.paperlessstuff.jira2paperless.importer import effective_entity
from somestuff.paperlessstuff.jira2paperless.models import CfValue, Document, PatchBody, Plan
from somestuff.paperlessstuff.jira2paperless.rules import fallback_created

logger = glogger.bind(classname="reconcile")


def reconcile(cfg: Config, plans: list[Plan]) -> None:
    """Reset what is certain from Jira on documents that paperless-gpt has processed.

    paperless-gpt keeps correspondent, title and extra tags. Reset are: the date (only if derived from file name or
    title), the document type (only if a rule gave one), source and company tags and the Jira custom fields. Source
    tags guessed by GPT are removed: the mail tag on Jira imports, the Jira tag on documents without attachment id.
    Existing custom fields are never overwritten and no permissions are touched.

    Args:
        cfg: Loaded configuration.
        plans: Plans of the current JQL.
    """
    pc = cfg.paperless
    pl = connect_paperless(cfg)
    companies = load_companies(cfg, pl)
    by_att = {p.attachment_id: p for p in plans}
    t_src, t_auto = pl.ensure("tags", pc.source_tag), pl.ensure("tags", pc.gpt_tag)
    cf_url, cf_aid, cf_per = (
        pl.ensure("custom_fields", n) for n in (pc.field_jira_url, pc.field_attachment_id, pc.field_period)
    )
    t_mail = pl.tag_id(pc.mail_tag)
    label_by_opt = {v.option_id: v.tag for v in companies.values()}
    stray_src: list[Document] = []
    pending, fixed, ok = 0, 0, 0
    for doc in pl.documents(f"{pl.url}/api/documents/?tags__id__all={t_src}&page_size=100"):
        doc_tags = doc.get("tags", [])
        cfs = {c["field"]: c["value"] for c in doc.get("custom_fields", [])}
        aid = cfs.get(cf_aid)
        if aid in (None, "") and t_auto not in doc_tags:
            stray_src.append(doc)
            continue
        p = by_att.get(aid) if isinstance(aid, int) else None
        if not p:
            continue
        if t_auto in doc_tags:
            pending += 1
            continue
        patch: PatchBody = {}
        changed: list[str] = []
        ent = effective_entity(p, companies)
        company_option = companies[ent].option_id if ent else None
        want_tags = {t_src}
        if ent and (ft := pl.tag_id(companies[ent].tag)):
            want_tags.add(ft)
        doc_company = cfs.get(pc.company_field_id)
        keep = companies[ent].tag if ent else label_by_opt.get(str(doc_company))
        foreign = {t for n in cfg.entity_tags if n != keep and (t := pl.tag_id(n))} | ({t_mail} if t_mail else set())
        if keep and (kt := pl.tag_id(keep)):
            want_tags.add(kt)
        new_tags = (set(doc_tags) - foreign) | want_tags
        if new_tags != set(doc_tags):
            patch["tags"] = sorted(new_tags)
            changed.append("tags")
        if p.created and doc.get("created", "")[:10] != p.created:
            patch["created"] = p.created
            changed.append("created")
        elif not p.created and (fb := fallback_created(doc, p.att_created)):
            patch["created"] = fb
            changed.append("created")
        if p.document_type:
            dt_id = pl.ensure("document_types", p.document_type)
            if doc.get("document_type") != dt_id:
                patch["document_type"] = dt_id
                changed.append("document_type")
        want_cf: dict[int, CfValue] = {cf_url: p.issue_url, cf_aid: p.attachment_id}
        if p.period:
            want_cf[cf_per] = p.period
        add_cf = {k: v for k, v in want_cf.items() if cfs.get(k) in (None, "")}
        if company_option:
            if doc_company in (None, ""):
                add_cf[pc.company_field_id] = company_option
            elif doc_company != company_option:
                logger.warning(
                    f"? #{doc['id']} {p.issue}: company in Paperless={label_by_opt.get(str(doc_company), doc_company)}, "
                    f"Jira says {ent}: left untouched"
                )
        if patch:
            pl.patch_doc(doc["id"], patch)
        if add_cf:
            pl.add_custom_fields(doc["id"], add_cf)
            changed.append("custom_fields")
        if changed:
            fixed += 1
            logger.info(f"~ #{doc['id']} {p.issue} {p.filename[:50]}: {', '.join(changed)}")
        else:
            ok += 1
    for doc in stray_src:
        pl.patch_doc(doc["id"], {"tags": sorted(set(doc.get("tags", [])) - {t_src})})
        fixed += 1
        logger.info(f"~ #{doc['id']} without Jira attachment id: removed tag '{pc.source_tag}'")
    logger.info(f"reconcile: {fixed} fixed, {ok} ok, {pending} waiting for paperless-gpt")
