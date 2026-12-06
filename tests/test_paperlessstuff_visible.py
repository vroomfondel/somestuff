from collections.abc import Mapping

import pytest
from pydantic import BaseModel

from somestuff.paperlessstuff import hook as hook_module
from somestuff.paperlessstuff.api import Api, PaperlessError
from somestuff.paperlessstuff.hook import VISIBLE_RETRY_DELAYS, Hook


class FlakyApi(Api):
    def __init__(self, failures: list[int | None]) -> None:
        super().__init__("http://unused", "t")
        self.failures = failures
        self.calls = 0

    def get[M: BaseModel](self, path: str, model: type[M], params: Mapping[str, str | int] | None = None) -> M:
        self.calls += 1
        if self.failures:
            status = self.failures.pop(0)
            raise PaperlessError(f"GET {path}: HTTP {status}", status=status)
        return model.model_validate({"id": 7})


@pytest.fixture()
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(hook_module.time, "sleep", slept.append)
    return slept


def test_visible_at_once_does_not_sleep(pauses: list[float]) -> None:
    api = FlakyApi([])
    Hook(api, {}).wait_until_visible(7)
    assert (api.calls, pauses) == (1, [])


def test_404_is_retried_with_growing_pauses(pauses: list[float]) -> None:
    api = FlakyApi([404, 404])
    Hook(api, {}).wait_until_visible(7)
    assert (api.calls, pauses) == (3, [0.5, 1.0])


def test_404_after_last_pause_is_raised(pauses: list[float]) -> None:
    api = FlakyApi([404] * (len(VISIBLE_RETRY_DELAYS) + 1))
    with pytest.raises(PaperlessError) as e:
        Hook(api, {}).wait_until_visible(7)
    assert e.value.status == 404
    assert pauses == list(VISIBLE_RETRY_DELAYS)


def test_other_errors_are_raised_at_once(pauses: list[float]) -> None:
    api = FlakyApi([500])
    with pytest.raises(PaperlessError):
        Hook(api, {}).wait_until_visible(7)
    assert (api.calls, pauses) == (1, [])
