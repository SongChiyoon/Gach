"""공통 fixture. 실제 .env와 data 폴더를 쓰지 않고, 외부 네트워크도 부르지 않는다."""

import dataclasses
import json
import shutil
from functools import partial

import pytest
from fastapi.testclient import TestClient

from gach import netcheck
from gach.api import create_app
from gach.config import PROJECT_ROOT, load_config
from gach.mock_engine import MockEngine

fast_mock = partial(MockEngine, delay=0.001)


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    async def resolve(host):
        if host == "rebind.example":
            return ["93.184.216.34", "10.0.0.5"]
        if host == "missing.example":
            raise OSError("no such host")
        return ["93.184.216.34"]

    monkeypatch.setattr(netcheck, "resolve", resolve)


@pytest.fixture
def root(tmp_path):
    for name in ("config", "agent"):
        shutil.copytree(PROJECT_ROOT / name, tmp_path / name)
    return tmp_path


@pytest.fixture
def config(root):
    return load_config(root, environ={"AGENT_MOCK": "true"})


@pytest.fixture
def make_client(config):
    """설정을 바꿔 가며 앱을 띄운다. 같은 data 폴더를 쓰므로 재시작도 흉내 낼 수 있다."""
    opened = []

    def make(factory=fast_mock, **changes):
        app = create_app(dataclasses.replace(config, **changes), factory)
        client = TestClient(app, base_url="http://127.0.0.1:8000")
        client.__enter__()
        opened.append(client)
        return client

    yield make
    for client in opened:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    return make_client()


def parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if fields:
            event = json.loads(fields["data"])
            assert int(fields["id"]) == event["seq"] and fields["event"] == event["type"]
            events.append(event)
    return events


def new_session(client):
    return client.post("/sessions").json()["id"]


def start(client, prompt, session=None):
    response = client.post(f"/sessions/{session or new_session(client)}/tasks", json={"prompt": prompt})
    assert response.status_code == 200, response.text
    return response.json()


def finish(client, task):
    """종료 이벤트까지 스트림을 읽고 (작업, 이벤트)를 돌려준다."""
    events = parse_sse(client.get(f"/tasks/{task['id']}/events").text)
    return client.get(f"/tasks/{task['id']}").json(), events
