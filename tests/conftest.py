"""pytest 公共夹具。"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.main import create_app  # noqa: E402
from tests.fakefs import FakeFS  # noqa: E402


@pytest.fixture
def fakefs(tmp_path: Path) -> FakeFS:
    return FakeFS(tmp_path)


@pytest.fixture
def client(fakefs: FakeFS):
    app = create_app(fakefs.settings())
    with TestClient(app) as test_client:
        test_client.app = app  # type: ignore[attr-defined]
        yield test_client


@pytest.fixture
def client_factory(fakefs: FakeFS):
    """按自定义 settings 覆盖项构造 TestClient 的工厂（同轮合并测试用）。"""
    clients: list[TestClient] = []

    def _make(**settings_overrides) -> TestClient:
        app = create_app(fakefs.settings(**settings_overrides))
        test_client = TestClient(app)
        test_client.__enter__()  # 启动 lifespan（与 client 夹具一致）
        test_client.app = app  # type: ignore[attr-defined]
        clients.append(test_client)
        return test_client

    yield _make

    for test_client in clients:
        test_client.__exit__(None, None, None)


def wait_session(client: TestClient, sid: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/diagnostics/{sid}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if body["status"] != "waiting_second_sample":
            return body
        time.sleep(0.05)
    raise AssertionError(f"session {sid} did not finish: {client.get(f'/api/diagnostics/{sid}').json()}")
