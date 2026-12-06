"""Pure heuristics: periods, dates, company from title/content, document type, attachment plan."""

import calendar
import datetime as dt
import re
from pathlib import Path

from somestuff.paperlessstuff.jira2paperless.config import Config
from somestuff.paperlessstuff.jira2paperless.models import Document, JiraAttachment, JiraIssue, Plan

SUPPORTED = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
SKIP_EXT = {".zip", ".gz", ".tgz", ".tar", ".7z"}
SKIP_NAME = [re.compile(p, re.I) for p in (r"^Bildschirmfoto", r"^Screenshot", r"^image\d+\.png$")]

GERMAN_MONTHS = {
    m: i
    for i, m in enumerate(
        "januar februar märz april mai juni juli august september oktober november dezember".split(), 1
    )
}
GERMAN_MONTHS.update({"maerz": 3, "marz": 3})

NEW_SCHEME = re.compile(r"^([A-Z])(\d{3})_(20\d\d-\d\d-\d\d)_([^_]+)_(-?[\d.]+,\d\d)_(.+?)(?:_[ab])?\.\w+$")
MIN_PLAUSIBLE = "1990-01-01"


def last_day(y: int, m: int) -> dt.date:
    """Last day of a month.

    Args:
        y: Year.
        m: Month (1-12).

    Returns:
        The last calendar day of that month.
    """
    return dt.date(y, m, calendar.monthrange(y, m)[1])


def period_from_summary(s: str) -> tuple[int, int] | None:
    """Derive the booking period from an issue title.

    Args:
        s: Issue title; the German "Inhalt <month> <year>" takes precedence over "MM/YY" and "MM/YYYY".

    Returns:
        ``(year, month)`` or ``None``.
    """
    m = re.search(r"Inhalt\s+(\w+)\s+(20\d\d)", s, re.I)
    if m and m.group(1).lower() in GERMAN_MONTHS:
        return int(m.group(2)), GERMAN_MONTHS[m.group(1).lower()]
    m = re.search(r"\b(\d{1,2})/(\d{4}|\d{2})\b", s)
    if m and 1 <= int(m.group(1)) <= 12:
        y = int(m.group(2))
        return (y if y > 100 else 2000 + y), int(m.group(1))
    return None


def date_from_filename(fn: str) -> dt.date | None:
    """Find a plausible date (``YYYY-MM-DD`` or ``YYYYMMDD``, 2005 until today) in a file name.

    Args:
        fn: File name.

    Returns:
        The first plausible date or ``None``.
    """
    for rx in (r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)", r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)"):
        for m in re.finditer(rx, fn):
            try:
                d = dt.date(*map(int, m.groups()))
            except ValueError:
                continue
            if dt.date(2005, 1, 1) <= d <= dt.date.today():
                return d
    return None


def correspondent_from_filename(fn: str) -> str | None:
    """Extract the correspondent from a file name in the numbered scheme.

    Args:
        fn: File name.

    Returns:
        The correspondent segment or ``None`` if the name does not follow the scheme.
    """
    m = NEW_SCHEME.match(fn)
    return m.group(4) if m else None


def fallback_created(doc: Document, att_created: str) -> str | None:
    """Jira upload date if the document date cannot stem from the document itself.

    Args:
        doc: Paperless document with ``created`` and ``added``.
        att_created: Upload date of the Jira attachment (``YYYY-MM-DD``).

    Returns:
        The attachment date when the document date is empty, equals the import day or lies before 1990;
        otherwise ``None``.
    """
    cur = (doc.get("created") or "")[:10]
    if not att_created:
        return None
    if not cur or cur == (doc.get("added") or "")[:10] or cur < MIN_PLAUSIBLE:
        return att_created if cur != att_created else None
    return None


class Rules:
    """Configuration-driven heuristics.

    Args:
        cfg: Loaded configuration.
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._companies = {f.name: f for f in cfg.companies}
        self._private = cfg.review.private_pattern
        d = cfg.doctype
        self._statement_task = "|".join(["kontoauszug", "statement", "auszüge", *d.statement_task_extra])
        self._statement_file = "|".join(
            [*d.statement_file_extra, "kontoauszug", "kontoums", "umsaetze", "umsätze", "_activity", "^statement_"]
        )
        self._depot_file = "|".join(["depot", "wertpapier", *d.depot_file_extra])
        self._depot_task = "|".join(d.depot_task)
        self._statement_prefix = "|".join(["statement_", *d.statement_prefix_extra])

    def entity_from_summary(self, s: str, project: str) -> str | None:
        """Company from the issue title and project, only if unambiguous.

        Args:
            s: Issue title.
            project: Jira project key.

        Returns:
            The company name, or ``None`` if there is no hit or more than one (document stays private).
        """
        sl = s.lower()
        hits: set[str] = set()
        for f in self.cfg.companies:
            if (
                f.title_regex
                and re.search(f.title_regex, sl)
                and not (f.title_unless and re.search(f.title_unless, sl))
            ):
                hits.add(f.name)
        for pf in self.cfg.jira_project_company:
            if pf.project == project:
                hits.add(pf.company)
        for c in self.cfg.title_conflict:
            if (
                c.drop in hits
                and c.when_with in hits
                and not (c.unless_startswith and sl.startswith(c.unless_startswith))
            ):
                hits.discard(c.drop)
        return hits.pop() if len(hits) == 1 else None

    def doctype_for(self, fn: str, summary: str) -> str | None:
        """Paperless document type from file name and issue title.

        Args:
            fn: Attachment file name.
            summary: Issue title.

        Returns:
            Name of the document type or ``None`` to leave it open.
        """
        f, s, ext = fn.lower(), summary.lower(), Path(fn).suffix.lower()
        statement_task = bool(re.search(self._statement_task, s))
        if NEW_SCHEME.match(fn):
            return "Rechnung"
        if re.match(r"^[a-z]\d{3}_", f):
            return "Rechnung" if re.search(r"rechnung|invoice", f) else None
        if re.search(r"belegliste", f):
            return None
        if re.search(self._statement_file, f):
            return "Kontoauszug"
        if re.search(self._depot_file, f):
            return "Depot- / Wertpapierauszug"
        if statement_task and ext in (".csv", ".pdf", ".xls", ".xlsx", ".ods"):
            return "Depot- / Wertpapierauszug" if self._depot_task and re.search(self._depot_task, s) else "Kontoauszug"
        if re.search(r"gutschrift|credit.?note", f):
            return "Gutschrift"
        if re.search(r"kaufbeleg|quittung|receipt|beleg_", f):
            return "Quittung / Kaufbeleg"
        if re.search(r"rechnung|invoice|\binv|_rg|rg[ _]", f):
            return "Rechnung"
        return None

    def plan_attachment(self, issue: JiraIssue, att: JiraAttachment) -> Plan:
        """Derive the plan for one attachment.

        Args:
            issue: Jira issue.
            att: Attachment of that issue.

        Returns:
            The plan with dates, company, document type and skip reason.
        """
        summary, project = issue["fields"]["summary"], issue["key"].split("-")[0]
        fn, ext = att["filename"], Path(att["filename"]).suffix.lower()
        per = period_from_summary(summary)
        is_statement = bool(re.search(r"kontoauszug|statement|auszüge", summary, re.I))

        created, date_src = date_from_filename(fn), "filename"
        if not created and is_statement and per and re.match(f"({self._statement_prefix})", fn, re.I):
            created, date_src = last_day(*per), "summary-period"
        if not created:
            date_src = "paperless-parse→fallback-attachment"

        skip = ""
        if ext in SKIP_EXT:
            skip = "archive"
        elif ext not in SUPPORTED:
            skip = f"not a PDF ({ext or 'no extension'})"
        elif any(rx.search(fn) for rx in SKIP_NAME):
            skip = "screenshot"

        return Plan(
            attachment_id=int(att["id"]),
            issue=issue["key"],
            issue_url=f"{self.cfg.jira.base_url.rstrip('/')}/browse/{issue['key']}",
            summary=summary,
            filename=fn,
            size=att["size"],
            content_url=att["content"],
            att_created=att["created"][:10],
            title=Path(fn).stem,
            created=created.isoformat() if created else "",
            date_src=date_src,
            period=f"{per[0]}-{per[1]:02d}" if per else "",
            entity=self.entity_from_summary(summary, project) or "",
            document_type=self.doctype_for(fn, summary) or "",
            correspondent=correspondent_from_filename(fn) or "",
            skip=skip,
        )

    def companies_in(self, text: str) -> set[str]:
        """Companies named in a text.

        Args:
            text: Document text or Jira context.

        Returns:
            Names of all companies whose ``content_regex`` matches the lowercased text.
        """
        t = text.lower()
        return {f.name for f in self.cfg.companies if f.content_regex and re.search(f.content_regex, t)}

    def snippet(self, text: str, names: set[str], width: int = 70) -> str:
        """Excerpt around the first company mention.

        Args:
            text: Document text.
            names: Companies to look for.
            width: Characters kept on each side of the match.

        Returns:
            The excerpt, or the start of the text if nothing matches.
        """
        t = text or ""
        for n in names:
            rx = self._companies[n].content_regex
            m = re.search(rx, t, re.I) if rx else None
            if m:
                return t[max(0, m.start() - width) : m.end() + width].replace("\n", " ").strip()
        return t[: 2 * width].replace("\n", " ").strip()

    def filename_companies(self, filename: str) -> set[str]:
        """Companies named by the original file name.

        Args:
            filename: Original file name of the document.

        Returns:
            Companies of all matching ``review.filename_company`` rules.
        """
        return {r.company for r in self.cfg.review.filename_company if re.search(r.regex, filename, re.I)}

    def private_hint(self, head: str) -> bool:
        """Whether the document head contains a personal name.

        Args:
            head: Start of the document text.

        Returns:
            ``True`` if ``review.private_pattern`` matches.
        """
        return bool(self._private and re.search(self._private, head, re.I))
