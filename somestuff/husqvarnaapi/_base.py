"""Shared building blocks for all Husqvarna API models.

Two design decisions live here:

* **Tolerant parsing.** Husqvarna regularly adds fields and enum values without
  bumping the API version.  Response models therefore ignore unknown fields and
  enums accept unknown values (see :class:`TolerantStrEnum`).  Both cases are
  logged once per distinct occurrence so that documentation drift stays visible.
* **Wire format fidelity.** Models use snake_case attribute names and camelCase
  aliases.  :meth:`ApiModel.to_api` reproduces the wire format (camelCase, absent
  instead of ``null``), which is also what gets stored in Redis and published
  to MQTT.
"""

import threading
from enum import StrEnum
from typing import ClassVar, Self

from loguru import logger
from pydantic import BaseModel, ConfigDict, JsonValue, model_validator
from pydantic.alias_generators import to_camel

_seen_lock = threading.Lock()
_seen_unknowns: set[tuple[str, str]] = set()


def _log_once(kind: str, owner: str, name: str) -> None:
    """Logs an unknown field / enum value the first time it is encountered."""
    key: tuple[str, str] = (owner, f"{kind}:{name}")
    with _seen_lock:
        if key in _seen_unknowns:
            return
        _seen_unknowns.add(key)
    logger.warning(f"Husqvarna API: unknown {kind} {name!r} for {owner} - the API seems to be newer than the models")


class TolerantStrEnum(StrEnum):
    """A string enum that accepts values it does not know yet.

    An unknown value does not raise.  It yields a *pseudo member* that keeps the
    raw value (so it survives a round trip to Redis/MQTT unchanged), compares
    equal to the raw string and reports ``is_known == False``.
    """

    @classmethod
    def _missing_(cls, value: object) -> Self | None:
        if not isinstance(value, str):
            return None
        _log_once("enum value", cls.__name__, value)
        member: Self = str.__new__(cls, value)
        member._name_ = "UNKNOWN_VALUE"
        member._value_ = value
        return member

    @property
    def is_known(self) -> bool:
        """``True`` if the value is a documented member of this enum."""
        return self._value_ in type(self)._value2member_map_


class ApiModel(BaseModel):
    """Base class for everything that is *received* from the API.

    Immutable, camelCase on the wire, unknown fields are dropped (and logged).
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        extra="ignore",
        frozen=True,
    )

    #: Set to ``False`` on models where additional keys are expected.
    _report_unknown_fields: ClassVar[bool] = True

    @model_validator(mode="before")
    @classmethod
    def _report_unknown(cls, data: object) -> object:
        if cls._report_unknown_fields and isinstance(data, dict):
            known: set[str] = set(cls.model_fields)
            known.update(f.alias for f in cls.model_fields.values() if f.alias is not None)
            for key in data:
                if isinstance(key, str) and key not in known:
                    _log_once("field", cls.__name__, key)
        return data

    def to_api(self) -> dict[str, JsonValue]:
        """Returns the model in wire format (camelCase keys, unset/None omitted)."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    def to_api_json(self) -> str:
        """Returns the model as a wire-format JSON string."""
        return self.model_dump_json(by_alias=True, exclude_none=True)


class RequestModel(BaseModel):
    """Base class for everything that is *sent* to the API.

    Strict on purpose: a typo in a request must fail locally, not at Husqvarna.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        extra="forbid",
        frozen=True,
    )

    def to_api(self) -> dict[str, JsonValue]:
        """Returns the request body in wire format (camelCase keys, None omitted)."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    def to_api_json(self) -> str:
        """Returns the request body as a wire-format JSON string."""
        return self.model_dump_json(by_alias=True, exclude_none=True)
