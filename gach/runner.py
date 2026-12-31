"""에이전트 실행기 (SR-C4): 엔진 호출 1회, 메시지 → 이벤트, 중단과 시간 제한, 종료 상태 결정."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from typing import Any, Callable, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
)

from .config import Config
from .guard import Emit, ToolGuard
from .options import RunRequest, active_servers, build_options, isolate_process_env
from .store import TERMINAL_EVENTS

REASON_CHARS = 500
DISCONNECT_SECONDS = 5
STOP_REASONS = {
    "user": ("cancelled", "사용자가 실행을 중단했습니다."),
    "shutdown": ("failed", "서버 종료로 실행을 중단했습니다."),
}
RESUME_LOST = (
    "이전 대화 맥락을 찾을 수 없어 실행하지 못했습니다. 다시 요청하면 새 맥락으로 시작합니다."
)


class Engine(Protocol):
    """실제 엔진(ClaudeSDKClient)과 mock 엔진이 함께 지키는 인터페이스 (SR-C12)."""

    async def connect(self) -> None: ...
    async def query(self, prompt: str) -> None: ...
    def receive_response(self) -> Any: ...
    async def interrupt(self) -> None: ...
    async def disconnect(self) -> None: ...


EngineFactory = Callable[[ClaudeAgentOptions], Engine]


def real_engine(options: ClaudeAgentOptions) -> Engine:
    isolate_process_env()
    return ClaudeSDKClient(options)  # type: ignore[return-value]


class StopSignal:
    """실행 중단 요청. kind는 STOP_REASONS의 키다."""

    def __init__(self) -> None:
        self.kind = "user"
        self._event = asyncio.Event()

    def set(self, kind: str) -> None:
        if not self._event.is_set():
            self.kind = kind
            self._event.set()

    async def wait(self) -> None:
        await self._event.wait()


class _Run:
    """엔진 메시지를 이벤트로 바꾸며 결과를 모은다."""

    def __init__(self, emit: Emit):
        self.emit = emit
        self.text = ""
        self.result: ResultMessage | None = None
        self.session_id: str | None = None
        self.connected = False
        self.stderr: deque[str] = deque(maxlen=20)
        self._streamed = False  # 아직 AssistantMessage로 확인되지 않은 스트리밍 글자가 있는가

    def handle(self, message: Any) -> None:
        if getattr(message, "parent_tool_use_id", None):
            return
        if isinstance(message, SystemMessage) and message.subtype == "init":
            data = message.data
            self.session_id = data.get("session_id")
            self.emit(
                "status_updated",
                {
                    "stage": "Planning",
                    "message": "요청을 분석하고 있습니다.",
                    "model": data.get("model"),
                    "tools": data.get("tools", []),
                    "skills": data.get("skills", []),
                    "mcp_servers": [
                        {"name": s.get("name"), "status": s.get("status")}
                        for s in data.get("mcp_servers", [])
                    ],
                },
            )
        elif isinstance(message, StreamEvent):
            self._stream(message.event)
        elif isinstance(message, AssistantMessage):
            texts = [b.text for b in message.content if isinstance(b, TextBlock)]
            if message.error:
                self.emit(
                    "status_updated",
                    {"stage": "Error", "message": (" ".join(texts) or message.error)[:REASON_CHARS]},
                )
            elif texts and not self._streamed:  # 조각으로 오지 않은 답변
                self._separate()
                self._append("".join(texts))
            if texts:
                self._streamed = False
        elif isinstance(message, ResultMessage):
            self.result = message
            self.session_id = message.session_id or self.session_id
            if message.subtype == "success" and not message.is_error:
                self.emit(
                    "status_updated", {"stage": "Complete", "message": "응답을 마쳤습니다."}
                )
            self.emit(
                "usage_updated",
                {
                    "cost_usd": message.total_cost_usd or 0.0,
                    "usage": message.usage or {},
                    "num_turns": message.num_turns,
                    "duration_ms": message.duration_ms,
                },
            )

    def _stream(self, event: dict[str, Any]) -> None:
        # thinking 조각은 여기서 걸러진다. text만 내보낸다 (FR-TRACE-3).
        if event.get("type") == "content_block_start":
            if (event.get("content_block") or {}).get("type") == "text":
                self._separate()
        elif event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self._streamed = True
                self._append(delta["text"])

    def _separate(self) -> None:
        """도구 호출 앞뒤의 문장이 한 줄로 붙지 않게 한다."""
        if self.text and not self.text.endswith("\n"):
            self._append("\n\n")

    def _append(self, text: str) -> None:
        self.text += text
        self.emit("assistant_delta", {"text": text})


async def run_task(
    config: Config,
    request: RunRequest,
    emit: Emit,
    stop: StopSignal,
    engine_factory: EngineFactory = real_engine,
) -> None:
    """작업 하나를 끝까지 실행한다. 예외를 내지 않고, 종료 이벤트를 마지막에 정확히 한 번 낸다."""
    emit = _redacting(emit, config.secrets)
    run = _Run(emit)
    guard = ToolGuard(
        emit, config.builtin_tools, active_servers(config, request.disabled_mcp), config.skills
    )
    emit("task_started", {"model": request.model, "resume": request.resume is not None})

    error: BaseException | None = None
    stopped: tuple[str, str] | None = None
    try:
        engine = engine_factory(build_options(config, request, guard, run.stderr.append))
        stopped, error = await _drive(engine, request, run, stop, config.cancel_grace_seconds)
    except Exception as e:  # 실행 준비 중 오류
        error = e
    guard.close()

    status, reason, lost = _decide(run, stopped, error, request)
    result = run.result
    text = run.text
    if status == "completed" and result is not None and result.result:
        text = result.result
    emit(
        TERMINAL_EVENTS[status],
        {
            "text": text,
            "reason": reason,
            "cost_usd": (result.total_cost_usd if result else None) or 0.0,
            "num_turns": result.num_turns if result else 0,
            "sdk_session_id": None if lost else run.session_id,
        },
    )


async def _drive(
    engine: Engine, request: RunRequest, run: _Run, stop: StopSignal, grace: float
) -> tuple[tuple[str, str] | None, BaseException | None]:
    async def consume() -> None:
        try:
            await engine.connect()
            run.connected = True
            await engine.query(request.prompt)
            async for message in engine.receive_response():
                run.handle(message)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(engine.disconnect(), DISCONNECT_SECONDS)

    consumer = asyncio.create_task(consume())
    stop_wait = asyncio.create_task(stop.wait())
    helpers = [stop_wait]
    stopped = None
    try:
        await asyncio.wait(
            {consumer, stop_wait},
            timeout=request.timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        # 결과를 이미 받았으면 연결 정리만 남은 것이므로 중단으로 보지 않는다
        if not consumer.done() and run.result is None:
            if stop_wait.done():
                stopped = STOP_REASONS[stop.kind]
            else:
                limit = f"{request.timeout_seconds:g}"
                stopped = ("failed", f"실행 시간 제한({limit}초)을 넘어 중단했습니다.")
            run.emit("status_updated", {"stage": "Stopping", "message": "실행을 중단하고 있습니다."})
            if run.connected:
                helpers.append(asyncio.create_task(engine.interrupt()))
                await asyncio.wait({consumer}, timeout=grace)
        if not consumer.done():
            if run.result is not None:
                await asyncio.wait({consumer}, timeout=DISCONNECT_SECONDS + 1)
            consumer.cancel()
            await asyncio.wait({consumer}, timeout=DISCONNECT_SECONDS + 1)
    finally:
        consumer.cancel()
        for task in helpers:
            task.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)
    error = None
    if consumer.done() and not consumer.cancelled():
        error = consumer.exception()
    return stopped, error


def _decide(
    run: _Run, stopped: tuple[str, str] | None, error: BaseException | None, request: RunRequest
) -> tuple[str, str, bool]:
    """(상태, 사유, 재개할 대화를 잃었는가)"""
    if stopped:
        return *stopped, False
    result = run.result
    details = " ".join(
        [str(error or ""), *((result.errors or []) if result else []), *run.stderr]
    )
    if request.resume and "No conversation found" in details:
        return "failed", RESUME_LOST, True
    if result is not None:
        if result.subtype == "error_max_turns":
            return "failed", "최대 Agent Turn 수에 도달해 중단했습니다.", False
        if result.subtype == "error_max_budget_usd":
            return "failed", "실행당 비용 한도에 도달해 중단했습니다.", False
        if result.subtype == "success" and not result.is_error:
            return "completed", "정상적으로 완료했습니다.", False
        message = result.result or " ".join(result.errors or []) or result.subtype
        return "failed", f"LLM 응답 오류로 끝났습니다: {message}"[:REASON_CHARS], False
    if error is not None:
        message = f"실행 엔진 오류로 끝났습니다: {type(error).__name__}: {error}"
        return "failed", message[:REASON_CHARS], False
    tail = " ".join(run.stderr).strip()
    message = "실행 엔진이 결과 없이 종료되었습니다." + (f" {tail}" if tail else "")
    return "failed", message[:REASON_CHARS], False


def _redacting(emit: Emit, secrets: tuple[str, ...]) -> Emit:
    """오류 메시지 등에 API 키가 섞여 나가지 않게 한다 (NFR-S1)."""

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "***")
            return value
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    return lambda type_, data: emit(type_, clean(data))
