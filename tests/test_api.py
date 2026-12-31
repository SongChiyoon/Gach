"""5.5 세션과 스트리밍, 5.6 비용과 중단, 5.7 설정과 메타 API."""

import re
import sqlite3
import time

import pytest

from conftest import fast_mock, finish, new_session, parse_sse, start
from gach.store import Store


def test_ac_session_1_newest_first(client):
    ids = [new_session(client) for _ in range(3)]
    assert [s["id"] for s in client.get("/sessions").json()] == ids[::-1]


def test_ac_session_2_title_messages_engine_id(client):
    sid = new_session(client)
    task, _ = finish(client, start(client, "Claude 모델 비교", sid))
    session = client.get(f"/sessions/{sid}").json()
    assert session["title"] == "Claude 모델 비교"
    assert [m["role"] for m in session["messages"]] == ["user", "assistant"]
    assert {m["task_id"] for m in session["messages"]} == {task["id"]}
    assert session["sdk_session_id"] and session["running_task_id"] is None
    assert task["status"] == "completed" and task["cost_usd"] > 0 and task["usage"]


def test_ac_session_3_second_task_resumes(make_client):
    seen = []

    def factory(options):
        seen.append(options.resume)
        return fast_mock(options)

    client = make_client(factory)
    sid = new_session(client)
    finish(client, start(client, "첫 질문", sid))
    first = client.get(f"/sessions/{sid}").json()["sdk_session_id"]
    _, events = finish(client, start(client, "둘째 질문", sid))
    assert seen == [None, first] and events[0]["data"]["resume"] is True
    session = client.get(f"/sessions/{sid}").json()
    assert session["sdk_session_id"] == first and session["title"] == "첫 질문"


def test_ac_session_5_rename(client):
    sid = new_session(client)
    assert client.patch(f"/sessions/{sid}", json={"title": "새 이름"}).json()["title"] == "새 이름"
    assert client.get(f"/sessions/{sid}").json()["title"] == "새 이름"
    assert client.patch("/sessions/none", json={"title": "x"}).status_code == 404


def test_ac_session_6_delete(client):
    sid = new_session(client)
    task, _ = finish(client, start(client, "q", sid))
    assert client.delete(f"/sessions/{sid}").json() == {"deleted": sid}
    for path in (f"/sessions/{sid}", f"/tasks/{task['id']}", f"/tasks/{task['id']}/events"):
        assert client.get(path).status_code == 404
    assert client.delete(f"/sessions/{sid}").status_code == 404


def test_ac_session_7_8_cost_5_cancel_3_4(client):
    sid = new_session(client)
    task = start(client, "[mock:slow] 조사", sid)
    assert task["status"] == "running"
    assert client.get(f"/sessions/{sid}").json()["running_task_id"] == task["id"]
    assert client.post(f"/sessions/{sid}/tasks", json={"prompt": "q"}).status_code == 409
    assert client.delete(f"/sessions/{sid}").status_code == 409
    other = client.post(f"/sessions/{new_session(client)}/tasks", json={"prompt": "q"})
    assert other.status_code == 429 and other.json()["detail"].startswith("다른 작업이 실행 중")
    time.sleep(0.2)
    assert client.post(f"/tasks/{task['id']}/cancel").json() == {"cancelling": task["id"]}
    done, events = finish(client, task)
    assert events[-1]["type"] == "task_cancelled" and done["status"] == "cancelled"
    message = client.get(f"/sessions/{sid}").json()["messages"][-1]["content"]
    assert message.startswith("⚠️ 사용자가 실행을 중단했습니다.") and "요청을 확인" in message
    assert client.post(f"/tasks/{task['id']}/cancel").status_code == 409


def test_ac_sse_1_format(client):
    task = start(client, "q")
    response = client.get(f"/tasks/{task['id']}/events")
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert events[-1]["type"] == "task_completed"
    assert set(events[0]) == {"seq", "type", "task_id", "ts", "data"}


def test_ac_sse_2_resume_from_last_event_id(client):
    task = start(client, "q")
    _, full = finish(client, task)
    path = f"/tasks/{task['id']}/events"
    assert parse_sse(client.get(path, headers={"Last-Event-ID": "3"}).text) == full[3:]
    assert parse_sse(client.get(path, params={"after": 3}).text) == full[3:]


def test_keep_alive_while_idle(client):
    task = start(client, "[mock:slow] 조사")
    with client.stream("GET", f"/tasks/{task['id']}/events") as response:
        cancelled = False
        lines = []
        for line in response.iter_lines():
            lines.append(line)
            if line.startswith(":") and not cancelled:
                cancelled = True
                client.post(f"/tasks/{task['id']}/cancel")
    assert cancelled and any("task_cancelled" in line for line in lines)


def test_ac_sse_3_restart_cleans_up(config, make_client):
    store = Store(config.data_dir / "gach.db")
    sid = store.create_session()["id"]
    task = store.create_task(sid, "끊긴 질문", "m")
    store.add_event(task["id"], "task_started", {"model": "m", "resume": False})
    store.add_event(task["id"], "assistant_delta", {"text": "부분 답변"})
    store.close()
    client = make_client()
    done, events = finish(client, task)
    assert done["status"] == "failed" and done["reason"] == "서버 재시작으로 중단됨"
    assert [e["seq"] for e in events] == [1, 2, 3] and events[-1]["type"] == "task_failed"
    assert "부분 답변" in client.get(f"/sessions/{sid}").json()["messages"][-1]["content"]


def test_shutdown_ends_running_task(config, make_client):
    client = make_client()
    task = start(client, "[mock:slow] 조사")
    client.__exit__(None, None, None)
    client.__enter__ = lambda *_: None
    with sqlite3.connect(config.data_dir / "gach.db") as db:
        row = db.execute("SELECT status, reason FROM tasks WHERE id=?", (task["id"],)).fetchone()
    assert row == ("failed", "서버 종료로 실행을 중단했습니다.")
    client.__exit__ = lambda *_: None


def test_ac_cost_2_budget_exhausted(make_client):
    client = make_client(project_budget_usd=0.001)
    task, _ = finish(client, start(client, "[mock:budget] 조사"))
    assert task["status"] == "failed" and "비용 한도" in task["reason"] and task["cost_usd"] == 0.05
    refused = client.post(f"/sessions/{new_session(client)}/tasks", json={"prompt": "q"})
    assert refused.status_code == 402 and "0.001" in refused.json()["detail"]
    usage = client.get("/usage").json()
    assert usage["remaining_usd"] < 0 and usage["task_count"] == 1


def test_ac_cost_3_run_limit_capped_by_remaining(make_client):
    seen = []

    def factory(options):
        seen.append(options.max_budget_usd)
        return fast_mock(options)

    client = make_client(factory, project_budget_usd=0.05, max_budget_usd=0.20)
    finish(client, start(client, "q"))
    assert seen == [0.05]


def test_ac_cost_6_cost_survives_delete(client):
    sid = new_session(client)
    finish(client, start(client, "q", sid))
    before = client.get("/usage").json()
    client.delete(f"/sessions/{sid}")
    assert client.get("/usage").json() == before and before["total_cost_usd"] > 0


def test_mock_cost_not_charged_to_real_budget(make_client):
    client = make_client()
    finish(client, start(client, "q"))
    client.__exit__(None, None, None)
    client.__exit__ = lambda *_: None
    real = make_client(mock=False, api_key="k")
    assert real.get("/usage").json()["total_cost_usd"] == 0


def test_ac_safe_13_no_key_rejected_before_engine(make_client):
    started = []
    client = make_client(lambda o: started.append(o), mock=False, api_key="")
    refused = client.post(f"/sessions/{new_session(client)}/tasks", json={"prompt": "q"})
    assert refused.status_code == 400 and "ANTHROPIC_API_KEY" in refused.json()["detail"]
    assert started == []


def test_blocked_url_scenario_through_api(client):
    _, events = finish(client, start(client, "[mock:url http://127.0.0.1:8000/admin] 열어줘"))
    failed = [e for e in events if e["type"] == "tool_failed"]
    assert len(failed) == 1 and failed[0]["data"]["blocked"] is True
    assert events[-1]["type"] == "task_completed"


def test_ac_meta_1_2_3(client, make_client):
    health = client.get("/health").json()
    assert health == {"status": "ok", "mock": True, "api_key_set": False}
    assert [s["name"] for s in client.get("/skills").json()] == [
        "web-research", "product-comparison", "real-estate-research", "job-research",
    ]  # fmt: skip
    assert all(s["exists"] and s["description"] for s in client.get("/skills").json())
    assert {s["name"] for s in client.get("/tools").json()["mcp_servers"]} == {"real_estate", "browser"}


def test_ac_mcp_2_meta_4_5_settings_survive_restart(make_client):
    client = make_client()
    changed = {"model": "claude-sonnet-5-5", "max_turns": 7, "max_budget_usd": 0.5, "disabled_mcp": ["browser"]}
    assert client.patch("/settings", json=changed).status_code == 200
    client.__exit__(None, None, None)
    client.__exit__ = lambda *_: None
    again = make_client()
    settings = again.get("/settings").json()
    assert {k: settings[k] for k in changed} == changed
    servers = {s["name"]: s for s in again.get("/tools").json()["mcp_servers"]}
    assert servers["browser"] == {"name": "browser", "enabled": False, "configured_enabled": True}
    assert servers["real_estate"]["enabled"] is True
    again.patch("/settings", json={"max_turns": 9})
    assert again.get("/settings").json()["model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize("bad", [
    {"max_turns": 0}, {"max_turns": True}, {"max_turns": 1.5}, {"max_budget_usd": 0}, {"max_budget_usd": -1},
    {"model": "없는-모델"}, {"model": None}, {"disabled_mcp": ["없는서버"]}, {"timeout_seconds": 5},
])  # fmt: skip
def test_bad_settings_rejected(client, bad):
    before = client.get("/settings").json()
    response = client.patch("/settings", json=bad)
    assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert client.get("/settings").json() == before


def test_bad_task_requests(client):
    sid = new_session(client)
    for body in ({"prompt": ""}, {"prompt": "  \n"}, {}, {"prompt": "q", "model": "없는-모델"}):
        assert client.post(f"/sessions/{sid}/tasks", json=body).status_code == 422
    missing = client.post("/sessions/none/tasks", json={"prompt": "q"})
    assert missing.status_code == 404 and missing.json() == {"detail": "세션이 없습니다."}


def test_per_task_model(client):
    sid = new_session(client)
    task = client.post(f"/sessions/{sid}/tasks", json={"prompt": "q", "model": "claude-sonnet-5-5"}).json()
    assert task["model"] == "claude-sonnet-5-5"
    finish(client, task)


def test_foreign_pages_cannot_call(client):
    assert client.post("/sessions", headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.get("/sessions", headers={"Host": "evil.example"}).status_code == 400
    ok = client.get("/sessions", headers={"Origin": "http://127.0.0.1:8501"})
    assert ok.headers["access-control-allow-origin"] == "http://127.0.0.1:8501"


def test_secrets_not_in_responses(make_client):
    client = make_client(api_key="sk-secret-xyz", molit_api_key="molit-secret-xyz")
    text = "".join(client.get(p).text for p in ("/health", "/settings", "/tools", "/skills", "/usage"))
    assert not re.search("secret-xyz", text) and '"api_key_set":true' in text


def test_lost_conversation_starts_fresh_next_time(make_client):
    resumed = []

    def factory(options):
        resumed.append(options.resume)
        engine = fast_mock(options)
        if options.resume:
            async def connect():
                raise RuntimeError("No conversation found with session ID")
            engine.connect = connect
        return engine

    client = make_client(factory)
    sid = new_session(client)
    for prompt in ("하나", "둘", "셋"):
        task, _ = finish(client, start(client, prompt, sid))
    assert [bool(r) for r in resumed] == [False, True, False] and task["status"] == "completed"
