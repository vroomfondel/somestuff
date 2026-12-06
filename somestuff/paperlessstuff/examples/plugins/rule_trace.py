"""paperless-hook plugin: log every rule evaluation step by step.

Copy into ``HOOK_PLUGIN_DIR``. One block per decision in which rules were evaluated: each rule with
its conditions and their compared values, match, each effect (set, overwrote, kept, unchanged,
unknown), ``end_rules`` and the plus/folder fallbacks. Decisions without evaluated rules (``updated``,
documents outside the sweep's rules window) are not logged.

Sources: every decision carries ``event.source``, the place where the hook made it:

    added    Paperless webhook "Document Added" (``POST /added``), for every new document, whatever
             its way into Paperless (mail, folder, scan, web upload, API).
    updated  Paperless webhook "Document Updated" (``POST /updated``). Rules do not run here, so this
             plugin never logs it.
    mail     Mail intake, right after the upload of an attachment, as soon as the consume task
             reported the new document id.
    folder   Folder intake, right after the upload of a file from the intake directory.
    sweep    Periodic sweep, for documents added within ``[sweep] rules_window_hours``: the full
             sweep at startup reads every document, the incremental sweeps (every
             ``[sweep] interval_seconds``) only those modified since the last run. With
             ``rules_mode = "set_ifempty"`` every ``set_*`` acts like ``set_ifempty_*`` there.

One document usually passes the rules several times: a mail attachment first as ``mail``, moments
later again as ``added`` (the webhook Paperless sends for the same document), then as ``sweep`` in
the next incremental sweep (the hook's own write modified the document) and again after every later
change within the rules window, plus once in the full sweep after a restart. The later passes mostly
end in ``unchanged`` / ``kept``, but each one writes its own trace block. ``RULE_TRACE_SOURCES`` keeps
the log to the passes that matter:

    RULE_TRACE_SOURCES=mail,folder   only the first, deciding pass of the hook's own uploads
    RULE_TRACE_SOURCES=added         every new document once, including scans and web uploads
    RULE_TRACE_SOURCES=sweep         only what the sweep catches up on or repeats after changes
    (unset or empty)                 every pass of every source

Environment:
    RULE_TRACE_SOURCES: Comma separated sources to log (``added``, ``updated``, ``mail``, ``folder``,
        ``sweep``; spaces around the commas are ignored); unset or empty logs all. Read once when the
        plugin is loaded: a change takes effect after a restart or after this file is modified (the
        plugin directory reloads changed files).
"""

import os

from loguru import logger as glogger

from somestuff.paperlessstuff.hook import DecisionEvent, format_trace

logger = glogger.bind(classname="rule_trace")

SOURCES = {s.strip() for s in os.getenv("RULE_TRACE_SOURCES", "").split(",") if s.strip()}


def on_decision(event: DecisionEvent) -> None:
    """Log the rule trace of one decision.

    Args:
        event: Decision with its trace.
    """
    if not event.rules_applied or not event.decision.trace or (SOURCES and event.source not in SOURCES):
        return
    doc = event.document
    title = doc.title or doc.original_file_name or "-"
    dry = " (dry-run)" if event.dry_run else ""
    logger.info(f"doc={event.doc_id} source={event.source}{dry} '{title}': rule trace")
    for line in format_trace(event.decision.trace):
        logger.info(f"doc={event.doc_id}   {line}")
