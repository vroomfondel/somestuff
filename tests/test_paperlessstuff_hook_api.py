from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from somestuff.paperlessstuff.api import PaperlessError
from somestuff.paperlessstuff.hook import Api, Decision, Hook
from somestuff.paperlessstuff.hook_api import create_app

SECRET = "s3cret"


class FakeHook(Hook):
    def __init__(self, fail: bool = False) -> None:
        super().__init__(Api("http://unused", "t"), {}, dry_run=True)
        self.calls: list[tuple[int, str, bool]] = []
        self.fail = fail
        self.visible_checks: list[int] = []
        self.invisible: PaperlessError | None = None

    def wait_until_visible(self, doc_id: int) -> None:
        self.visible_checks.append(doc_id)
        if self.invisible is not None:
            raise self.invisible

    def process_doc(self, doc_id: int, source: str, origin: bool) -> Decision:
        self.calls.append((doc_id, source, origin))
        if self.fail:
            raise RuntimeError("paperless weg")
        d = Decision(doc_id)
        if doc_id == 2:
            d.add_tags = {1}
        return d


@pytest.fixture()
def hook() -> FakeHook:
    return FakeHook()


@pytest.fixture()
def client(hook: FakeHook) -> Iterator[TestClient]:
    with TestClient(create_app(hook, SECRET, sweep_interval=0)) as c:
        yield c


def _post(client: TestClient, path: str, body: Any, token: str | None = SECRET) -> Any:
    headers = {"X-Hook-Token": token} if token is not None else {}
    return client.post(path, json=body, headers=headers)


def test_healthz(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "dry_run": True, "sweep_running": False}


def test_added_applies_origin_and_accepts_string_id(client: TestClient, hook: FakeHook) -> None:
    r = _post(client, "/added", {"doc_id": "2"})
    assert r.status_code == 200
    assert r.json() == {"doc_id": 2, "changed": True}
    assert hook.calls == [(2, "added", True)]


def test_updated_without_origin(client: TestClient, hook: FakeHook) -> None:
    r = _post(client, "/updated", {"doc_id": 5})
    assert r.json() == {"doc_id": 5, "changed": False}
    assert hook.calls == [(5, "updated", False)]


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_rejects_bad_token(client: TestClient, hook: FakeHook, token: str | None) -> None:
    assert _post(client, "/added", {"doc_id": 1}, token=token).status_code == 401
    assert hook.calls == []


@pytest.mark.parametrize("body", [{}, {"doc_id": "abc"}, {"doc_id": None}])
def test_rejects_bad_payload(client: TestClient, hook: FakeHook, body: Any) -> None:
    assert _post(client, "/added", body).status_code == 422
    assert hook.calls == []


def test_empty_secret_rejects_everything() -> None:
    with TestClient(create_app(FakeHook(), "", sweep_interval=0)) as c:
        assert _post(c, "/added", {"doc_id": 1}, token="").status_code == 401


def test_error_is_5xx_for_paperless_retry() -> None:
    with TestClient(create_app(FakeHook(fail=True), SECRET, sweep_interval=0)) as c:
        r = _post(c, "/updated", {"doc_id": 1})
        assert r.status_code == 500
        assert "paperless weg" in r.json()["detail"]


def test_unknown_route(client: TestClient) -> None:
    assert _post(client, "/deleted", {"doc_id": 1}).status_code == 404


def test_added_waits_until_visible_updated_does_not(client: TestClient, hook: FakeHook) -> None:
    _post(client, "/added", {"doc_id": 3})
    _post(client, "/updated", {"doc_id": 4})
    assert hook.visible_checks == [3]


def test_still_invisible_is_5xx_without_processing(client: TestClient, hook: FakeHook) -> None:
    hook.invisible = PaperlessError("GET documents/3/: HTTP 404 gone", status=404)
    assert _post(client, "/added", {"doc_id": 3}).status_code == 500
    assert hook.calls == []
