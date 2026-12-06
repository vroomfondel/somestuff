"""Plugin directory for paperless-hook.

Every ``*.py`` file in the plugin directory (files starting with ``_`` excluded) is loaded as a
module, in file name order, and reloaded when its modification time changes. A plugin defines any
of these handlers:

* ``on_added(event)`` / ``on_updated(event)`` get a :class:`DocumentEvent`. They run after the hook
  applied its own decision, only for the ``/added`` and ``/updated`` webhooks (not for the sweep or
  the intakes, which would run them twice).
* ``on_decision(event)`` gets a :class:`~somestuff.paperlessstuff.hook.DecisionEvent` wherever a
  decision is made (``added``, ``updated``, ``mail``, ``folder``, ``sweep``), when rules were
  evaluated or something changed; ``event.decision.trace`` records every rule step
  (see ``examples/plugins/rule_trace.py``).

Handlers can run concurrently (webhook, intake and sweep threads). A failing plugin is logged and
does not fail the webhook, so Paperless does not retry it and the other plugins do not run again.
Example::

    # plugins/notify.py
    from somestuff.paperlessstuff.plugins import DocumentEvent

    def on_added(event: DocumentEvent) -> None:
        print(event.doc_id, event.document.title)
"""

import importlib.util
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Literal

from loguru import logger as glogger

from somestuff.paperlessstuff.api import Api, DocumentObject
from somestuff.paperlessstuff.hook import Decision, DecisionEvent

logger = glogger.bind(classname="plugins")

type EventKind = Literal["added", "updated"]
type Handler = Callable[[DocumentEvent], object]
type DecisionHandler = Callable[[DecisionEvent], object]

MODULE_PREFIX = "paperless_hook_plugin_"


@dataclass(frozen=True)
class DocumentEvent:
    """What a plugin gets for one webhook.

    Attributes:
        kind: ``added`` or ``updated``.
        doc_id: Document id.
        document: Document as read after the hook's own changes.
        decision: Decision the hook applied (or logged in dry-run mode).
        api: Paperless client with the hook's token.
        dry_run: The hook runs in dry-run mode; plugins should not write either.
    """

    kind: EventKind
    doc_id: int
    document: DocumentObject
    decision: Decision
    api: Api
    dry_run: bool


@dataclass
class Plugin:
    """One loaded plugin file.

    Attributes:
        name: File name without ``.py``.
        path: File path.
        mtime_ns: Modification time at load.
        handlers: Event kind -> handler.
        on_decision: Decision handler.
    """

    name: str
    path: Path
    mtime_ns: int
    handlers: dict[EventKind, Handler] = field(default_factory=dict)
    on_decision: DecisionHandler | None = None


@dataclass
class PluginResult:
    """Outcome of one handler.

    Attributes:
        plugin: Plugin name.
        ok: Handler returned without exception.
        error: Exception text.
    """

    plugin: str
    ok: bool
    error: str = ""


def _load_module(name: str, path: Path) -> ModuleType:
    """Import a file as a fresh module.

    Args:
        name: Plugin name.
        path: File path.

    Returns:
        The executed module.

    Raises:
        ImportError: The file cannot be loaded.
    """
    module_name = MODULE_PREFIX + name
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _decision_handler(module: ModuleType) -> DecisionHandler | None:
    """``on_decision`` of a module.

    Args:
        module: Plugin module.

    Returns:
        The callable or ``None``.
    """
    fn: object = getattr(module, "on_decision", None)
    return fn if callable(fn) else None


def _handlers(module: ModuleType) -> dict[EventKind, Handler]:
    """Collect ``on_added`` / ``on_updated`` of a module.

    Args:
        module: Plugin module.

    Returns:
        Event kind -> callable.
    """
    found: dict[EventKind, Handler] = {}
    kinds: tuple[EventKind, ...] = ("added", "updated")
    for kind in kinds:
        fn: object = getattr(module, f"on_{kind}", None)
        if callable(fn):
            found[kind] = fn
    return found


class PluginManager:
    """Loads, reloads and runs the plugins of one directory.

    Args:
        directory: Plugin directory; a missing directory means no plugins.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.plugins: dict[Path, Plugin] = {}
        self.lock = threading.Lock()

    def refresh(self) -> list[Plugin]:
        """Load new and changed files, drop removed ones.

        Returns:
            Loaded plugins in file name order.
        """
        with self.lock:
            paths = sorted(p for p in self.directory.glob("*.py") if not p.name.startswith("_"))
            for gone in set(self.plugins) - set(paths):
                logger.info(f"plugin {self.plugins.pop(gone).name} removed")
            for path in paths:
                try:
                    mtime = path.stat().st_mtime_ns
                except OSError:
                    continue
                cur = self.plugins.get(path)
                if cur is not None and cur.mtime_ns == mtime:
                    continue
                try:
                    module = _load_module(path.stem, path)
                    handlers = _handlers(module)
                    on_decision = _decision_handler(module)
                except Exception as e:
                    logger.error(f"plugin {path.name} not loaded: {type(e).__name__}: {e}")
                    self.plugins.pop(path, None)
                    continue
                if not handlers and on_decision is None:
                    logger.warning(f"plugin {path.name}: none of on_added, on_updated, on_decision")
                self.plugins[path] = Plugin(path.stem, path, mtime, handlers, on_decision)
                kinds = sorted(handlers) + (["decision"] if on_decision is not None else [])
                logger.info(f"plugin {path.stem} {'loaded' if cur is None else 'reloaded'}: {kinds}")
            return [self.plugins[p] for p in paths if p in self.plugins]

    @property
    def names(self) -> list[str]:
        """Names of the loaded plugins."""
        return [p.name for p in self.refresh()]

    def run(self, event: DocumentEvent) -> list[PluginResult]:
        """Run the handlers for one event, in file name order.

        Args:
            event: Document event.

        Returns:
            One result per plugin with a handler for this kind.
        """
        results: list[PluginResult] = []
        for plugin in self.refresh():
            handler = plugin.handlers.get(event.kind)
            if handler is None:
                continue
            try:
                handler(event)
                results.append(PluginResult(plugin.name, True))
            except Exception as e:
                logger.error(f"doc={event.doc_id} plugin {plugin.name} failed: {type(e).__name__}: {e}")
                results.append(PluginResult(plugin.name, False, f"{type(e).__name__}: {e}"[:200]))
        return results

    def run_decision(self, event: DecisionEvent) -> list[PluginResult]:
        """Run the ``on_decision`` handlers for one decision, in file name order.

        Args:
            event: Decision event.

        Returns:
            One result per plugin with an ``on_decision`` handler.
        """
        results: list[PluginResult] = []
        for plugin in self.refresh():
            if plugin.on_decision is None:
                continue
            try:
                plugin.on_decision(event)
                results.append(PluginResult(plugin.name, True))
            except Exception as e:
                logger.error(
                    f"doc={event.doc_id} source={event.source} plugin {plugin.name} failed: {type(e).__name__}: {e}"
                )
                results.append(PluginResult(plugin.name, False, f"{type(e).__name__}: {e}"[:200]))
        return results
