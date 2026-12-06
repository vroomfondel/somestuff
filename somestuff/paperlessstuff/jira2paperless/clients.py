"""Jira Server and Paperless-ngx REST clients (``requests``, extra ``jira``)."""

import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from loguru import logger as glogger

try:
    import requests
except ImportError as exc:
    raise SystemExit("jira2paperless needs requests: pip install 'somestuff-paperlessstuff[jira]'") from exc

from somestuff.paperlessstuff.jira2paperless.config import Config
from somestuff.paperlessstuff.jira2paperless.models import (
    CfValue,
    CompanyRef,
    CustomFieldDef,
    Document,
    DocumentPerms,
    JiraIssue,
    JiraSearch,
    ModifyCustomFields,
    ModifyTags,
    Named,
    Note,
    Page,
    PatchBody,
    Plan,
    TaskInfo,
    UploadMeta,
)

logger = glogger.bind(classname="clients")

API_VERSION = "9"


class Jira:
    """Read-only Jira Server client.

    Args:
        base_url: Base URL of the instance.
        token: Bearer personal access token.
    """

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def issues(self, jql: str) -> Iterator[JiraIssue]:
        """Iterate over all issues of a JQL query.

        Args:
            jql: JQL query.

        Yields:
            Issues with summary, attachments and creation date.
        """
        start = 0
        while True:
            params: dict[str, str | int] = {
                "jql": jql,
                "startAt": start,
                "maxResults": 100,
                "fields": "summary,created,attachment,project,issuetype",
            }
            r = self.s.get(f"{self.base_url}/rest/api/2/search", params=params, timeout=60)
            r.raise_for_status()
            d = cast(JiraSearch, r.json())
            yield from d["issues"]
            start += len(d["issues"])
            if not d["issues"] or start >= d["total"]:
                return

    def download(self, p: Plan, cache: Path) -> Path:
        """Download an attachment into the cache unless it is already there with the right size.

        Args:
            p: Plan of the attachment.
            cache: Cache directory.

        Returns:
            Path of the cached file.
        """
        out = cache / str(p.attachment_id) / p.filename.replace("/", "_")
        if not out.exists() or out.stat().st_size != p.size:
            out.parent.mkdir(parents=True, exist_ok=True)
            with self.s.get(p.content_url, stream=True, timeout=120) as r:
                r.raise_for_status()
                tmp = out.with_suffix(out.suffix + ".part")
                with open(tmp, "wb") as fh:
                    for chunk in r.iter_content(1 << 16):
                        fh.write(chunk)
                tmp.rename(out)
        return out

    def context(self, keys: set[str]) -> dict[str, str]:
        """Title, description and comments of issues as one text each.

        Args:
            keys: Issue keys.

        Returns:
            Issue key to joined text.
        """
        out: dict[str, str] = {}
        ordered = sorted(keys)
        for i in range(0, len(ordered), 50):
            params: dict[str, str | int] = {
                "jql": f"key in ({','.join(ordered[i : i + 50])})",
                "maxResults": 100,
                "fields": "summary,description,comment",
            }
            r = self.s.get(f"{self.base_url}/rest/api/2/search", params=params, timeout=60)
            r.raise_for_status()
            for it in cast(JiraSearch, r.json())["issues"]:
                f = it["fields"]
                comments = (f.get("comment") or {"comments": []})["comments"]
                out[it["key"]] = "\n".join(
                    [f["summary"] or "", f.get("description") or ""] + [c["body"] for c in comments]
                )
        return out


class Paperless:
    """Paperless-ngx REST client pinned to one API version.

    Args:
        url: Base URL without trailing slash.
        token: API token.
    """

    def __init__(self, url: str, token: str) -> None:
        self.url, self.s = url, requests.Session()
        self.s.headers.update({"Authorization": f"Token {token}", "Accept": f"application/json; version={API_VERSION}"})
        self._cache: dict[str, dict[str, int]] = {}

    def next_url(self, url: str | None) -> str | None:
        """Re-base a pagination link onto our own URL (Paperless builds it from the proxy-side scheme and host).

        Args:
            url: The ``next`` link of a page.

        Returns:
            The link on our base URL or ``None``.
        """
        if not url:
            return None
        u = urlsplit(url)
        return f"{self.url}{u.path}" + (f"?{u.query}" if u.query else "")

    def documents(self, url: str, timeout: int = 60) -> Iterator[Document]:
        """Iterate over all pages of a document list.

        Args:
            url: First page URL.
            timeout: Request timeout in seconds.

        Yields:
            The documents of every page.
        """
        nxt: str | None = url
        while nxt:
            r = self.s.get(nxt, timeout=timeout)
            r.raise_for_status()
            page = cast(Page[Document], r.json())
            yield from page["results"]
            nxt = self.next_url(page["next"])

    def _all(self, ep: str) -> list[Named]:
        """Fetch all objects of a named endpoint.

        Args:
            ep: Endpoint name, e.g. ``tags``.

        Returns:
            All objects with id and name.
        """
        out: list[Named] = []
        url: str | None = f"{self.url}/api/{ep}/?page_size=1000"
        while url:
            r = self.s.get(url, timeout=60)
            r.raise_for_status()
            d = cast(Page[Named], r.json())
            out += d["results"]
            url = self.next_url(d["next"])
        return out

    def ensure(self, ep: str, name: str, create: dict[str, str | int] | None = None) -> int:
        """Get the id of a named object and create it if it is missing.

        Args:
            ep: Endpoint name, e.g. ``tags``.
            name: Object name (case-insensitive).
            create: Extra attributes used when the object has to be created.

        Returns:
            The object id.
        """
        c = self._cache.setdefault(ep, {o["name"].lower(): o["id"] for o in self._all(ep)})
        if name.lower() not in c:
            body = {"name": name, **(create or {})}
            r = self.s.post(f"{self.url}/api/{ep}/", json=body, timeout=60)
            r.raise_for_status()
            c[name.lower()] = cast(Named, r.json())["id"]
            logger.info(f"created {ep}: {name}")
        return c[name.lower()]

    def tag_id(self, name: str) -> int | None:
        """Look up a tag id without creating it.

        Args:
            name: Tag name (case-insensitive).

        Returns:
            The tag id or ``None``.
        """
        c = self._cache.setdefault("tags", {o["name"].lower(): o["id"] for o in self._all("tags")})
        return c.get(name.lower())

    def find_by_checksum(self, sha: str) -> int | None:
        """Find a document by its SHA256 checksum.

        Args:
            sha: Hex digest.

        Returns:
            The document id or ``None``.
        """
        r = self.s.get(f"{self.url}/api/documents/", params={"checksum__iexact": sha, "fields": "id"}, timeout=60)
        r.raise_for_status()
        res = cast(Page[Document], r.json())["results"]
        return res[0]["id"] if res else None

    def find_by_attachment_id(self, field_name: str, att_id: int) -> int | None:
        """Find a document by the Jira attachment id custom field.

        Args:
            field_name: Name of the custom field.
            att_id: Jira attachment id.

        Returns:
            The document id or ``None``.
        """
        q = json.dumps([field_name, "exact", att_id])
        r = self.s.get(f"{self.url}/api/documents/", params={"custom_field_query": q, "fields": "id"}, timeout=60)
        r.raise_for_status()
        res = cast(Page[Document], r.json())["results"]
        return res[0]["id"] if res else None

    def upload(self, path: Path, meta: UploadMeta) -> str:
        """Upload a file via ``post_document``.

        Args:
            path: File to upload.
            meta: Title, date, tags, type, correspondent and custom fields.

        Returns:
            The task id.
        """
        data = [("title", meta.title)]
        if meta.created:
            data.append(("created", meta.created))
        if meta.correspondent:
            data.append(("correspondent", str(meta.correspondent)))
        if meta.document_type:
            data.append(("document_type", str(meta.document_type)))
        data += [("tags", str(t)) for t in meta.tags]
        data.append(("custom_fields", json.dumps(meta.custom_fields)))
        with open(path, "rb") as fh:
            r = self.s.post(
                f"{self.url}/api/documents/post_document/",
                data=data,
                files={"document": (path.name, fh)},
                timeout=300,
            )
        r.raise_for_status()
        body = r.json()
        return body if isinstance(body, str) else r.text.strip('"')

    def wait(self, task_id: str, timeout: int = 900) -> tuple[str, int | None, str]:
        """Wait for an upload task.

        Args:
            task_id: Task id returned by :meth:`upload`.
            timeout: Maximum wait in seconds.

        Returns:
            ``(status, document id, info)`` with status ``ok``, ``duplicate``, ``failed`` or ``timeout``.
        """
        t0 = time.time()
        while time.time() - t0 < timeout:
            r = self.s.get(f"{self.url}/api/tasks/", params={"task_id": task_id}, timeout=60)
            r.raise_for_status()
            tasks = cast(list[TaskInfo], r.json())
            if tasks:
                t = tasks[0]
                result = t.get("result") or ""
                if t["status"] == "SUCCESS":
                    return "ok", int(t.get("related_document") or 0), ""
                if t["status"] == "FAILURE":
                    m = re.search(r"duplicate.*?#(\d+)", result, re.I)
                    return ("duplicate", int(m.group(1)), result) if m else ("failed", None, result)
            time.sleep(3)
        return "timeout", None, ""

    def get_doc(self, doc_id: int) -> Document:
        """Fetch one document.

        Args:
            doc_id: Document id.

        Returns:
            The document.
        """
        r = self.s.get(f"{self.url}/api/documents/{doc_id}/", timeout=60)
        r.raise_for_status()
        return cast(Document, r.json())

    def get_perms(self, doc_id: int) -> DocumentPerms:
        """Fetch the full permissions of a document.

        Args:
            doc_id: Document id.

        Returns:
            The document with its permissions.
        """
        r = self.s.get(f"{self.url}/api/documents/{doc_id}/?full_perms=true", timeout=60)
        return cast(DocumentPerms, r.json())

    def company_options(self, field_id: int) -> dict[str, str]:
        """Options of the company select field.

        Args:
            field_id: Custom field id.

        Returns:
            Lowercased label to option id.
        """
        r = self.s.get(f"{self.url}/api/custom_fields/{field_id}/", timeout=60)
        r.raise_for_status()
        return {o["label"].lower(): o["id"] for o in cast(CustomFieldDef, r.json())["extra_data"]["select_options"]}

    def patch_doc(self, doc_id: int, body: PatchBody) -> None:
        """PATCH tags, date or document type of a document.

        Args:
            doc_id: Document id.
            body: Fields to set.
        """
        r = self.s.patch(f"{self.url}/api/documents/{doc_id}/", json=body, timeout=60)
        r.raise_for_status()

    def bulk_edit(
        self, doc_ids: list[int], method: str, parameters: ModifyCustomFields | ModifyTags, timeout: int = 300
    ) -> None:
        """Run a bulk edit and wait for its task (bulk edits are asynchronous; read-back would be stale).

        Args:
            doc_ids: Documents to edit.
            method: Bulk edit method.
            parameters: Method parameters.
            timeout: Maximum wait in seconds.

        Raises:
            RuntimeError: If the task fails.
            TimeoutError: If the task does not finish in time.
        """
        r = self.s.post(
            f"{self.url}/api/documents/bulk_edit/",
            json={"documents": doc_ids, "method": method, "parameters": parameters},
            timeout=60,
        )
        r.raise_for_status()
        task_id = cast(dict[str, str], r.json()).get("task_id")
        if not task_id:
            return
        t0 = time.time()
        while time.time() - t0 < timeout:
            t = cast(
                list[TaskInfo], self.s.get(f"{self.url}/api/tasks/", params={"task_id": task_id}, timeout=60).json()
            )
            if t and t[0]["status"] in ("SUCCESS", "FAILURE"):
                if t[0]["status"] == "FAILURE":
                    raise RuntimeError(f"bulk_edit {method} {doc_ids}: {t[0].get('result')}")
                return
            time.sleep(2)
        raise TimeoutError(f"bulk_edit {method} {doc_ids}: task {task_id} not finished")

    def add_custom_fields(self, doc_id: int, values: dict[int, CfValue]) -> None:
        """Add custom fields without losing others (a PATCH on custom_fields would replace the list).

        Args:
            doc_id: Document id.
            values: Field id to value.
        """
        self.bulk_edit(
            [doc_id],
            "modify_custom_fields",
            {"add_custom_fields": {str(k): v for k, v in values.items()}, "remove_custom_fields": []},
        )

    def add_note(self, doc_id: int, text: str) -> None:
        """Add a note unless an identical one exists.

        Args:
            doc_id: Document id.
            text: Note text.
        """
        r = self.s.get(f"{self.url}/api/documents/{doc_id}/notes/", timeout=60)
        r.raise_for_status()
        if any(n.get("note") == text for n in cast(list[Note], r.json())):
            return
        r = self.s.post(f"{self.url}/api/documents/{doc_id}/notes/", json={"note": text}, timeout=60)
        r.raise_for_status()


def connect_paperless(cfg: Config) -> Paperless:
    """Create a Paperless client from the configuration.

    Args:
        cfg: Loaded configuration.

    Returns:
        The client.
    """
    return Paperless(cfg.paperless_url(), cfg.paperless_token())


def load_companies(cfg: Config, pl: Paperless) -> dict[str, CompanyRef]:
    """Resolve the configured companies against the live options of the company field.

    Args:
        cfg: Loaded configuration.
        pl: Paperless client.

    Returns:
        Company name to option id and tag, only for companies that exist in the field.

    Raises:
        SystemExit: If a configured ``option_id`` differs from the live one.
    """
    fid = cfg.paperless.company_field_id
    opts = pl.company_options(fid)
    companies: dict[str, CompanyRef] = {}
    for c in cfg.companies:
        oid = opts.get(c.label.lower())
        if c.option_id and oid != c.option_id:
            raise SystemExit(f"field {fid}: option {c.label!r} has id {oid}, expected {c.option_id}. Aborting.")
        if oid:
            companies[c.name] = CompanyRef(oid, c.tag)
        else:
            logger.warning(f"company {c.label!r} is missing in field {fid}; its documents stay private")
    return companies
