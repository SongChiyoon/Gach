"""작업 관리자 (SR-C3): 실행 전 검사, 백그라운드 실행, 중단, 결과 저장, 세션 이어가기."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from .config import Config
from .mock_engine import MOCK_SESSION_PREFIX, MockEngine
from .options import RunRequest
from .runner import RESUME_LOST, EngineFactory, StopSignal, real_engine, run_task
from .store import TERMINAL_EVENTS, Store

log = logging.getLogger(__name__)
_STATUS_OF = {event: status for status, event in TERMINAL_EVENTS.items()}

NO_KEY = (
    "ANTHROPIC_API_KEY가 없습니다. .env 파일에 키를 넣거나, AGENT_MOCK=true로 mock 실행을 켜세요."
)


class Rejected(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass
class _Running:
    session_id: str
    stop: StopSignal
    job: asyncio.Task[None] | None = None


def effective_settings(config: Config, store: Store) -> dict[str, Any]:
    """사용자가 저장한 값 → 환경 설정 순으로 고른다."""
    saved = store.get_settings()
    model = saved.get("model")
    return {
        # 설정 파일에서 사라진 모델이 저장돼 있으면 환경 설정으로 돌아간다
        "model": model if model in config.model_ids else config.model,
        "max_turns": saved.get("max_turns", config.max_turns),
        "max_budget_usd": saved.get("max_budget_usd", config.max_budget_usd),
        "disabled_mcp": saved.get("disabled_mcp", []),
    }


def budget_for_run(config: Config, store: Store, per_run: float) -> float:
    """이번 실행의 비용 한도 (FR-COST-3). 키와 예산이 없으면 거부한다."""
    if not config.mock and not config.api_key:
        raise Rejected(400, NO_KEY)
    remaining = config.project_budget_usd - store.usage(config.mock)[0]
    if remaining <= 0:
        raise Rejected(402, f"프로젝트 예산(${config.project_budget_usd:g})을 모두 썼습니다.")
    return min(per_run, remaining)


def default_engine(config: Config) -> EngineFactory:
    return MockEngine if config.mock else real_engine


class TaskManager:
    def __init__(self, config: Config, store: Store, engine_factory: EngineFactory | None = None):
        self.config, self.store = config, store
        self._factory = engine_factory or default_engine(config)
        self._running: dict[str, _Running] = {}
        self._changed: dict[str, asyncio.Event] = {}

    def running_task_id(self, session_id: str) -> str | None:
        return next((t for t, r in self._running.items() if r.session_id == session_id), None)

    def is_running(self, task_id: str) -> bool:
        return task_id in self._running

    def start(self, session_id: str, prompt: str, model: str | None = None) -> dict[str, Any]:
        """검사부터 등록까지 await가 없어 동시 요청이 끼어들 수 없다."""
        session = self.store.get_session(session_id)
        if session is None:
            raise Rejected(404, "세션이 없습니다.")
        if self.running_task_id(session_id):
            raise Rejected(409, "이 세션에서 이미 작업이 실행 중입니다.")
        if len(self._running) >= self.config.max_concurrent:
            raise Rejected(429, "다른 작업이 실행 중입니다. 끝난 뒤 다시 요청하세요.")
        settings = effective_settings(self.config, self.store)
        budget = budget_for_run(self.config, self.store, settings["max_budget_usd"])

        # mock으로 만든 대화 ID는 실제 엔진에 없다. 실제 실행으로 바꿨으면 새로 시작한다.
        resume = session["sdk_session_id"]
        if resume and resume.startswith(MOCK_SESSION_PREFIX) and not self.config.mock:
            resume = None
        request = RunRequest(
            prompt=prompt,
            model=model or settings["model"],
            max_turns=settings["max_turns"],
            max_budget_usd=budget,
            timeout_seconds=self.config.timeout_seconds,
            resume=resume,
            disabled_mcp=frozenset(settings["disabled_mcp"]),
        )
        task = self.store.create_task(session_id, prompt, request.model)
        entry = _Running(session_id, StopSignal())
        self._running[task["id"]] = entry
        entry.job = asyncio.create_task(self._run(task["id"], request, entry.stop))
        return task

    def cancel(self, task_id: str) -> None:
        if task_id not in self._running:
            raise Rejected(409, "실행 중인 작업이 아닙니다.")
        self._running[task_id].stop.set("user")

    async def shutdown(self) -> None:
        jobs = []
        for entry in list(self._running.values()):
            entry.stop.set("shutdown")
            if entry.job:
                jobs.append(entry.job)
        if jobs:
            _, pending = await asyncio.wait(jobs, timeout=self.config.shutdown_wait_seconds)
            for job in pending:
                job.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def wait_for_event(self, task_id: str, timeout: float) -> None:
        """새 이벤트가 저장되거나 timeout이 지날 때까지 기다린다."""
        event = self._changed.setdefault(task_id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    def _notify(self, task_id: str) -> None:
        if event := self._changed.pop(task_id, None):
            event.set()

    async def _run(self, task_id: str, request: RunRequest, stop: StopSignal) -> None:
        usage: dict[str, Any] | None = None

        def emit(type_: str, data: dict[str, Any]) -> None:
            nonlocal usage
            if type_ == "usage_updated":
                usage = data["usage"]
            if type_ in _STATUS_OF:
                self.store.finish_task(
                    task_id,
                    _STATUS_OF[type_],
                    data,
                    usage=usage,
                    mock=self.config.mock,
                    forget_engine_session=data["reason"] == RESUME_LOST,
                )
                # 종료 이벤트를 본 클라이언트가 바로 다음 요청을 보낼 수 있게 자리를 먼저 비운다
                self._running.pop(task_id, None)
            else:
                self.store.add_event(task_id, type_, data)
            self._notify(task_id)

        try:
            await run_task(self.config, request, emit, stop, self._factory)
        except BaseException as e:  # 저장소 오류나 강제 종료. 작업을 running으로 남기지 않는다.
            log.exception("작업 %s 처리 중 오류", task_id)
            emit(
                "task_failed",
                {
                    "text": "",
                    "reason": f"작업 처리 중 오류가 발생했습니다: {type(e).__name__}: {e}"[:500],
                    "cost_usd": 0.0,
                    "num_turns": 0,
                    "sdk_session_id": None,
                },
            )
            if not isinstance(e, Exception):
                raise
        finally:
            self._running.pop(task_id, None)
            self._notify(task_id)

