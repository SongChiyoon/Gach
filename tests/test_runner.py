"""5.2 에이전트 실행과 trace, 5.6의 실행기 조건."""

import asyncio
import dataclasses
import time

import pytest
from claude_agent_sdk import (
    AssistantMessage, ResultMessage, StreamEvent, SystemMessage, TextBlock, ThinkingBlock,
)  # fmt: skip

from conftest import fast_mock
from gach.mock_engine import MockEngine
from gach.options import RunRequest
from gach.runner import RESUME_LOST, StopSignal, _Run, run_task

TERMINAL = {"task_completed", "task_failed", "task_cancelled"}


def execute(config, prompt, factory=fast_mock, stop_after=None, kind="user", **changes):
    events = []
    request = RunRequest(prompt, config.model, 15, 0.2, changes.pop("timeout", 30), **changes)

    async def go():
        stop = StopSignal()
        if stop_after is not None:
            asyncio.get_running_loop().call_later(stop_after, stop.set, kind)
        await run_task(config, request, lambda t, d: events.append((t, d)), stop, factory)

    asyncio.run(go())
    assert [t in TERMINAL for t, _ in events] == [False] * (len(events) - 1) + [True]
    assert set(events[-1][1]) == {"text", "reason", "cost_usd", "num_turns", "sdk_session_id"}
    return events


def types(events):
    return [t for t, _ in events]


def test_ac_agent_1_normal(config):
    events = execute(config, "Claude 모델 비교")
    names = types(events)
    assert names[0] == "task_started" and names[-1] == "task_completed"
    assert names.index("tool_started") < names.index("tool_completed") < names.index("usage_updated")
    assert "assistant_delta" in names
    final = events[-1][1]
    assert final["cost_usd"] > 0 and final["sdk_session_id"] and "MOCK" in final["text"]


def test_ac_agent_2_fallback_after_failure(config):
    events = execute(config, "[mock:fail] 조사")
    failed = next(i for i, (t, _) in enumerate(events) if t == "tool_failed")
    assert "503" in events[failed][1]["error"] and "blocked" not in events[failed][1]
    assert any(t == "tool_completed" and d["tool"] != events[failed][1]["tool"] for t, d in events[failed:])
    assert events[-1][0] == "task_completed"


def test_ac_agent_3_engine_cannot_start(config):
    class Broken(MockEngine):
        async def connect(self):
            raise RuntimeError("엔진 실행 파일 없음")

    events = execute(config, "q", Broken)
    assert events[-1][0] == "task_failed"
    assert "RuntimeError" in events[-1][1]["reason"] and "엔진 실행 파일 없음" in events[-1][1]["reason"]


def test_preparation_error_still_ends(config):
    def broken(_options):
        raise ValueError("준비 실패")

    assert "준비 실패" in execute(config, "q", broken)[-1][1]["reason"]


def test_ac_trace_1_thinking_makes_no_event():
    events = []
    run = _Run(lambda t, d: events.append((t, d)))
    for body in (
        {"type": "content_block_start", "content_block": {"type": "thinking"}},
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "비밀"}},
        {"type": "content_block_delta", "delta": {"type": "signature_delta", "signature": "x"}},
    ):
        run.handle(StreamEvent(uuid="u", session_id="s", event=body))
    run.handle(AssistantMessage(content=[ThinkingBlock(thinking="비밀", signature="x")], model="m"))
    assert events == []


def test_ac_trace_2_init_lists_tools_and_skills(config):
    planning = next(d for t, d in execute(config, "q") if t == "status_updated" and d["stage"] == "Planning")
    assert "WebSearch" in planning["tools"] and "gach:web-research" in planning["skills"]
    assert planning["model"] == config.model
    assert {s["name"] for s in planning["mcp_servers"]} == {"real_estate", "browser"}


def test_ac_trace_3_usage_matches_engine():
    events = []
    _Run(lambda t, d: events.append((t, d))).handle(
        ResultMessage(
            subtype="success", duration_ms=5, duration_api_ms=1, is_error=False, num_turns=7,
            session_id="s", total_cost_usd=0.0123, usage={"input_tokens": 3}, result="답",
        )  # fmt: skip
    )
    usage = dict(events)["usage_updated"]
    assert (usage["cost_usd"], usage["num_turns"], usage["usage"]) == (0.0123, 7, {"input_tokens": 3})


def test_unstreamed_answer_is_emitted_once():
    events = []
    run = _Run(lambda t, d: events.append((t, d)))
    run.handle(AssistantMessage(content=[TextBlock(text="안녕")], model="m"))
    delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "둘"}}
    run.handle(StreamEvent(uuid="u", session_id="s", event={"type": "content_block_start", "content_block": {"type": "text"}}))
    run.handle(StreamEvent(uuid="u", session_id="s", event=delta))
    run.handle(AssistantMessage(content=[TextBlock(text="둘")], model="m"))
    assert run.text == "안녕\n\n둘"


@pytest.mark.parametrize("tag,word", [("turns", "Turn"), ("budget", "비용 한도")])
def test_ac_cost_1_limits_keep_partial_result(config, tag, word):
    events = execute(config, f"[mock:{tag}] 조사")
    assert events[-1][0] == "task_failed" and word in events[-1][1]["reason"]
    assert "부분 결과" in events[-1][1]["text"] and events[-1][1]["cost_usd"] > 0


def test_ac_cancel_1_user_stop(config):
    began = time.monotonic()
    events = execute(config, "[mock:slow] 조사", stop_after=0.3)
    assert time.monotonic() - began < 3
    assert events[-1][0] == "task_cancelled" and events[-1][1]["reason"] == "사용자가 실행을 중단했습니다."
    assert events[-1][1]["text"] and events[-1][1]["cost_usd"] > 0
    stages = [d.get("stage") for t, d in events if t == "status_updated"]
    assert "Stopping" in stages
    ids = [{d["tool_use_id"] for t, d in events if t in kinds} for kinds in (("tool_started",), ("tool_completed", "tool_failed"))]
    assert ids[0] == ids[1]


def test_ac_cancel_2_timeout(config):
    events = execute(config, "[mock:slow] 조사", timeout=0.3)
    assert events[-1][0] == "task_failed" and "시간 제한" in events[-1][1]["reason"]
    assert any(d.get("stage") == "Stopping" for t, d in events if t == "status_updated")


def test_engine_ignoring_interrupt_is_killed(config):
    class Stubborn(MockEngine):
        async def interrupt(self):
            await asyncio.sleep(3600)

    began = time.monotonic()
    events = execute(dataclasses.replace(config, cancel_grace_seconds=0.2), "[mock:slow] q", Stubborn, stop_after=0.3)
    assert events[-1][0] == "task_cancelled" and time.monotonic() - began < 3


def test_engine_hanging_on_connect_times_out(config):
    class Hanging(MockEngine):
        async def connect(self):
            await asyncio.sleep(3600)

    assert "시간 제한" in execute(config, "q", Hanging, timeout=0.2)[-1][1]["reason"]


def scripted(*messages):
    class Scripted(MockEngine):
        async def receive_response(self):
            for m in messages:
                yield m

    return Scripted


def test_api_error_is_failed_with_error_stage(config):
    result = ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=True, num_turns=1,
        session_id="s", total_cost_usd=0, result="Invalid API key",
    )  # fmt: skip
    engine = scripted(
        SystemMessage(subtype="init", data={"session_id": "s"}),
        AssistantMessage(content=[TextBlock(text="Invalid API key")], model="m", error="authentication_failed"),
        result,
    )
    events = execute(config, "q", engine)
    assert any(d.get("stage") == "Error" for _, d in events)
    assert events[-1][0] == "task_failed" and "Invalid API key" in events[-1][1]["reason"]
    assert events[-1][1]["text"] == ""


def test_engine_ending_without_result_is_failed(config):
    assert execute(config, "q", scripted())[-1][0] == "task_failed"


def test_lost_resume_is_reported(config):
    class Lost(MockEngine):
        async def connect(self):
            raise RuntimeError("No conversation found with session ID: x")

    final = execute(config, "q", Lost, resume="x")[-1][1]
    assert final["reason"] == RESUME_LOST and final["sdk_session_id"] is None


def test_secrets_are_redacted(config):
    class Leaky(MockEngine):
        async def connect(self):
            raise RuntimeError("bad key sk-secret-123")

    events = execute(dataclasses.replace(config, api_key="sk-secret-123"), "q", Leaky)
    assert "sk-secret-123" not in str(events)
