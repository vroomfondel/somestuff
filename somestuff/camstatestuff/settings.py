"""Environment overlay (``CAMSTATE_<SECTION>__<KEY>``) for the ``source``, ``service`` and ``mqtt`` sections."""

import copy
import os
from collections.abc import Mapping
from typing import Any, Final

ENV_PREFIX: Final = "CAMSTATE_"
ENV_SECTIONS: Final = frozenset({"source", "service", "mqtt"})


def apply_env(raw: Mapping[str, Any], env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return a copy of ``raw`` with ``CAMSTATE_A__B__C=value`` set at ``raw["a"]["b"]["c"]``; empty values are ignored."""
    merged: dict[str, Any] = copy.deepcopy(dict(raw))
    source = os.environ if env is None else env
    for name in sorted(source):
        if not name.startswith(ENV_PREFIX) or "__" not in name:
            continue
        value = source[name]
        if value == "":
            continue
        parts = [part.lower() for part in name[len(ENV_PREFIX) :].split("__")]
        if parts[0] not in ENV_SECTIONS or not all(parts):
            continue
        node = merged
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value
    return merged
