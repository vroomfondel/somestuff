"""Company review: propose a company for Jira documents from content, file name and Jira context."""

import csv
import dataclasses

from loguru import logger as glogger

from somestuff.paperlessstuff.jira2paperless.clients import Jira, Paperless, connect_paperless, load_companies
from somestuff.paperlessstuff.jira2paperless.config import Config
from somestuff.paperlessstuff.jira2paperless.models import CfValue, CompanyRef, ReviewRow, Status
from somestuff.paperlessstuff.jira2paperless.rules import Rules

logger = glogger.bind(classname="company_review")

STATUS_ORDER: dict[Status, int] = {"conflict": 0, "unconfirmed": 1, "review": 2, "auto": 3, "ok": 4}
LEGACY_STATUS = {"konflikt": "conflict", "unbelegt": "unconfirmed"}
PRIVATE = "private"
LEGACY_PRIVATE = "privat"
DECISION_COLUMNS = ("decision", "entscheidung")
BATCH = 100


def company_review(cfg: Config, rules: Rules, js: Jira, out_csv: str, apply_auto: bool) -> None:
    """Write company suggestions for all Jira documents as CSV.

    A suggestion is "auto" only if the content names exactly one company and the Jira context does not contradict
    it. Documents with the company field already set stay untouched: "conflict" if the content disagrees,
    "unconfirmed" if it does not confirm. Everything else is "review". Without ``apply_auto`` nothing is changed.

    Args:
        cfg: Loaded configuration.
        rules: Heuristics.
        js: Jira client (for the issue context).
        out_csv: Output CSV.
        apply_auto: Apply the "auto" rows directly.
    """
    pc = cfg.paperless
    pl = connect_paperless(cfg)
    companies = load_companies(cfg, pl)
    label_by_opt = {v.option_id: k for k, v in companies.items()}
    t_src = pl.ensure("tags", pc.source_tag)
    docs = list(
        pl.documents(
            f"{pl.url}/api/documents/?tags__id__all={t_src}&page_size=100"
            "&fields=id,title,original_file_name,content,custom_fields,tags",
            timeout=120,
        )
    )
    issue_of: dict[int, str] = {}
    cf_of: dict[int, dict[int, CfValue | None]] = {}
    for d in docs:
        cfs = {c["field"]: c["value"] for c in d.get("custom_fields", [])}
        cf_of[d["id"]] = cfs
        issue_of[d["id"]] = str(cfs.get(pc.jira_url_field_id) or "").rsplit("/", 1)[-1]
    ctx = js.context({k for k in issue_of.values() if k})

    rows: list[ReviewRow] = []
    stats: dict[str, int] = {}
    for d in docs:
        content = d.get("content") or ""
        head = content[: cfg.review.head_chars]
        cur = label_by_opt.get(str(cf_of[d["id"]].get(pc.company_field_id)))
        c_head, c_all = rules.companies_in(head), rules.companies_in(content)
        f_name = rules.filename_companies(d.get("original_file_name", ""))
        j_ctx = rules.companies_in(ctx.get(issue_of[d["id"]], ""))
        private_hint = rules.private_hint(head)

        content_companies = c_head or c_all
        reasons: list[str] = []
        suggestion = ""
        if f_name:
            suggestion = next(iter(f_name))
            reasons.append(f"file name -> {suggestion}")
        elif len(content_companies) == 1:
            suggestion = next(iter(content_companies))
            reasons.append(f"content{' (head)' if c_head else ''} names only {suggestion}")
        elif content_companies:
            reasons.append(f"content names several: {', '.join(sorted(content_companies))}")
        elif not content.strip():
            reasons.append("no text (OCR empty)")
        else:
            reasons.append(
                "content names no company" + (" (personal name only -> probably private)" if private_hint else "")
            )
        if j_ctx:
            reasons.append(f"Jira context: {', '.join(sorted(j_ctx))}")

        status: Status
        if cur:
            if (
                suggestion
                and suggestion != cur
                or (not suggestion and content_companies and cur not in content_companies)
            ):
                status = "conflict"
            elif not suggestion and not content_companies:
                status = "unconfirmed"
            else:
                status = "ok"
        elif suggestion and (not j_ctx or j_ctx <= {suggestion}) and suggestion in companies:
            status = "auto"
        else:
            status = "review"
        stats[status] = stats.get(status, 0) + 1
        if status == "ok":
            continue
        rows.append(
            ReviewRow(
                status=status,
                doc_id=d["id"],
                link=f"{pl.url}/documents/{d['id']}/details",
                issue=issue_of[d["id"]],
                file=d.get("original_file_name", ""),
                title=d.get("title", ""),
                company_current=cur or "",
                suggestion=suggestion,
                reason="; ".join(reasons),
                excerpt=(
                    rules.snippet(content, content_companies) if content_companies else content[:160].replace("\n", " ")
                ),
                decision=suggestion if status == "auto" else "",
            )
        )

    rows.sort(key=lambda r: (STATUS_ORDER[r.status], r.issue, r.doc_id))
    with open(out_csv, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=[f.name for f in dataclasses.fields(ReviewRow)] if rows else ["status"])
        w.writeheader()
        w.writerows(dataclasses.asdict(r) for r in rows)
    logger.info(f"company review: {len(docs)} Jira documents -> {stats} -> {out_csv}")
    if apply_auto:
        company_apply(cfg, out_csv, only_status={"auto"}, pl=pl, companies=companies)


def company_apply(
    cfg: Config,
    in_csv: str,
    only_status: set[str] | None = None,
    pl: Paperless | None = None,
    companies: dict[str, CompanyRef] | None = None,
) -> None:
    """Apply the "decision" column of a review CSV.

    A company name sets the company field (option id) and its tag and removes other company tags; "private" removes
    the field and the company tags. Batched with one bulk edit per company and action. Group permissions already
    granted by a workflow are never touched; they are reported for "private". Legacy CSVs are read as well: column
    "entscheidung", values "privat", "konflikt" and "unbelegt".

    Args:
        cfg: Loaded configuration.
        in_csv: Review CSV, possibly edited.
        only_status: Only rows with one of these statuses; ``None`` for all.
        pl: Paperless client; created if omitted.
        companies: Live companies; loaded if omitted.
    """
    fid = cfg.paperless.company_field_id
    if pl is None or companies is None:
        pl = connect_paperless(cfg)
        companies = load_companies(cfg, pl)
    entity_tag_ids = {t for n in cfg.entity_tags if (t := pl.tag_id(n))}
    groups: dict[str, list[int]] = {}
    with open(in_csv) as fh:
        for r in csv.DictReader(fh):
            if only_status and LEGACY_STATUS.get(r["status"], r["status"]) not in only_status:
                continue
            e = next((v.strip() for c in DECISION_COLUMNS if (v := r.get(c))), "")
            if not e:
                continue
            is_private = e.lower() in (PRIVATE, LEGACY_PRIVATE)
            if not is_private and e not in companies:
                logger.warning(f"? #{r['doc_id']}: unknown company {e!r}, skipped")
                continue
            groups.setdefault(PRIVATE if is_private else e, []).append(int(r["doc_id"]))

    total = 0
    for e, docs in groups.items():
        target = None if e == PRIVATE else companies[e].option_id
        ok_docs: list[int] = []
        for doc in docs:
            cur = {c["field"]: c["value"] for c in pl.get_doc(doc).get("custom_fields", [])}.get(fid)
            if cur and cur != target and e != PRIVATE:
                logger.warning(f"? #{doc}: field {fid} is set differently ({cur}), skipped")
                continue
            ok_docs.append(doc)
        if not ok_docs:
            continue
        for i in range(0, len(ok_docs), BATCH):
            chunk = ok_docs[i : i + BATCH]
            if target is None:
                pl.bulk_edit(
                    chunk,
                    "modify_custom_fields",
                    {"add_custom_fields": {}, "remove_custom_fields": [fid]},
                    timeout=1800,
                )
                pl.bulk_edit(
                    chunk, "modify_tags", {"add_tags": [], "remove_tags": sorted(entity_tag_ids)}, timeout=1800
                )
                for doc in chunk:
                    perms = pl.get_perms(doc)["permissions"]
                    g = sorted(set(perms["view"]["groups"] + perms["change"]["groups"]))
                    if g:
                        logger.warning(f"#{doc} private, but group grant {g} remains; remove it by hand")
            else:
                keep = pl.tag_id(companies[e].tag)
                pl.bulk_edit(
                    chunk,
                    "modify_custom_fields",
                    {"add_custom_fields": {str(fid): target}, "remove_custom_fields": []},
                    timeout=1800,
                )
                pl.bulk_edit(
                    chunk,
                    "modify_tags",
                    {"add_tags": [keep] if keep else [], "remove_tags": sorted(entity_tag_ids - {keep})},
                    timeout=1800,
                )
        total += len(ok_docs)
        shown = ", ".join("#" + str(d) for d in ok_docs[:12])
        logger.info(f"+ {e}: {len(ok_docs)} documents ({shown}{' ...' if len(ok_docs) > 12 else ''})")
    logger.info(f"company set/changed: {total}")
