"""백엔드 HTTP API (SR-C2). 규격은 REQUIREMENTS.md 3.3, 3.4."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Config, read_skills
from .manager import Rejected, TaskManager, effective_settings
from .runner import EngineFactory
from .store import DEFAULT_TITLE, TERMINAL_EVENTS, Store

KEEP_ALIVE_SECONDS = 1.0
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Prompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50_000)]


class NewSession(BaseModel):
    title: Title = DEFAULT_TITLE


class RenameSession(BaseModel):
    title: Title


class NewTask(BaseModel):
    prompt: Prompt
    model: str | None = None


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 기본값 None은 "보내지 않음"을 뜻한다. null을 직접 보내면 형식 오류다.
    model: str = None  # type: ignore[assignment]
    max_turns: int = Field(None, ge=1, le=1000, strict=True)
    max_budget_usd: float = Field(None, gt=0, le=1000, allow_inf_nan=False, strict=True)
    disabled_mcp: list[str] = None  # type: ignore[assignment]


def create_app(config: Config, engine_factory: EngineFactory | None = None) -> FastAPI:
    store = Store(config.data_dir / "gach.db")
    manager = TaskManager(config, store, engine_factory)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        store.recover_interrupted(config.mock)
        yield
        await manager.shutdown()
        store.close()

    app = FastAPI(title="Gach", description="개인용 AI 에이전트 API", lifespan=lifespan)
    app.state.store, app.state.manager = store, manager

    # 인증이 없는 loopback 서비스다. 다른 웹 페이지가 부르지 못하게 한다.
    ui_origins = [f"http://{h}:{config.ui_port}" for h in ("127.0.0.1", "localhost")]

    @app.middleware("http")
    async def reject_foreign_origin(request: Request, call_next: Any) -> Any:
        origin = request.headers.get("origin")
        if origin and origin not in ui_origins and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "허용되지 않은 출처의 요청입니다."}, 403)
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware, allow_origins=ui_origins, allow_methods=["*"], allow_headers=["*"]
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.exception_handler(Rejected)
    async def on_rejected(_request: Request, e: Rejected) -> JSONResponse:
        return JSONResponse({"detail": e.detail}, e.status)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(_request: Request, e: RequestValidationError) -> JSONResponse:
        fields = sorted({".".join(str(p) for p in err["loc"][1:]) or "본문" for err in e.errors()})
        return JSONResponse({"detail": f"요청 값이 올바르지 않습니다: {', '.join(fields)}"}, 422)

    @app.exception_handler(Exception)
    async def on_error(_request: Request, _e: Exception) -> JSONResponse:
        return JSONResponse({"detail": "서버 내부 오류가 발생했습니다. 서버 로그를 확인하세요."}, 500)

    def session_or_404(session_id: str) -> dict[str, Any]:
        if session := store.get_session(session_id):
            return session
        raise Rejected(404, "세션이 없습니다.")

    def task_or_404(task_id: str) -> dict[str, Any]:
        if task := store.get_task(task_id):
            return task
        raise Rejected(404, "작업이 없습니다.")

    def check_model(model: str) -> None:
        if model not in config.model_ids:
            raise Rejected(422, f"설정 파일에 없는 모델입니다: {model}")

    # 작업 관리자의 상태를 건드리는 핸들러는 async로 두어 이벤트 루프에서만 돌린다.

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "mock": config.mock, "api_key_set": bool(config.api_key)}

    @app.post("/sessions")
    async def create_session(body: NewSession | None = None) -> dict[str, Any]:
        return store.create_session((body or NewSession()).title)

    @app.get("/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        return store.list_sessions()

    @app.get("/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        return {
            **session_or_404(session_id),
            "messages": store.list_messages(session_id),
            "tasks": store.list_tasks(session_id),
            "running_task_id": manager.running_task_id(session_id),
        }

    @app.patch("/sessions/{session_id}")
    async def rename_session(session_id: str, body: RenameSession) -> dict[str, Any]:
        session_or_404(session_id)
        store.rename_session(session_id, body.title)
        return session_or_404(session_id)

    @app.delete("/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, Any]:
        session_or_404(session_id)
        if manager.running_task_id(session_id):
            raise Rejected(409, "실행 중인 작업이 있는 대화는 삭제할 수 없습니다. 먼저 중단하세요.")
        store.delete_session(session_id)
        return {"deleted": session_id}

    @app.post("/sessions/{session_id}/tasks")
    async def create_task(session_id: str, body: NewTask) -> dict[str, Any]:
        if body.model is not None:
            check_model(body.model)
        return manager.start(session_id, body.prompt, body.model)

    @app.get("/tasks/{task_id}")
    async def get_task(task_id: str) -> dict[str, Any]:
        return task_or_404(task_id)

    @app.post("/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str) -> dict[str, Any]:
        manager.cancel(task_id)
        return {"cancelling": task_id}

    @app.get("/tasks/{task_id}/events")
    async def task_events(
        task_id: str, after: int = 0, last_event_id: Annotated[str | None, Header()] = None
    ) -> StreamingResponse:
        task_or_404(task_id)
        # 재연결하는 EventSource는 처음 주소를 그대로 쓰므로 헤더를 우선한다
        if last_event_id and last_event_id.isdecimal():
            after = int(last_event_id)
        return StreamingResponse(
            _stream(store, manager, task_id, after),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/tools")
    async def tools() -> dict[str, Any]:
        disabled = effective_settings(config, store)["disabled_mcp"]
        return {
            "builtin_tools": list(config.builtin_tools),
            "mcp_servers": [
                {
                    "name": s.name,
                    "enabled": s.enabled and s.name not in disabled,
                    "configured_enabled": s.enabled,
                }
                for s in config.mcp_servers
            ],
            "blocked_tools": [f"{s.name}.{t}" for s in config.mcp_servers for t in s.blocked_tools],
        }

    @app.get("/skills")
    async def skills() -> list[dict[str, Any]]:
        return read_skills(config)

    @app.get("/usage")
    async def usage() -> dict[str, Any]:
        cost, count = store.usage(config.mock)
        return {
            "total_cost_usd": cost,
            "task_count": count,
            "project_budget_usd": config.project_budget_usd,
            "remaining_usd": config.project_budget_usd - cost,
        }

    @app.get("/settings")
    async def get_settings() -> dict[str, Any]:
        return {
            **effective_settings(config, store),
            "timeout_seconds": config.timeout_seconds,
            "project_budget_usd": config.project_budget_usd,
            "mock": config.mock,
            "models": list(config.models),
        }

    @app.patch("/settings")
    async def patch_settings(body: SettingsPatch) -> dict[str, Any]:
        values = body.model_dump(exclude_unset=True)
        if "model" in values:
            check_model(values["model"])
        if "disabled_mcp" in values:
            values["disabled_mcp"] = sorted(set(values["disabled_mcp"]))
            if unknown := set(values["disabled_mcp"]) - {s.name for s in config.mcp_servers}:
                raise Rejected(422, f"설정 파일에 없는 도구 서버입니다: {', '.join(sorted(unknown))}")
        store.save_settings(values)
        return await get_settings()

    return app


async def _stream(
    store: Store, manager: TaskManager, task_id: str, after: int
) -> AsyncIterator[str]:
    while True:
        # 상태를 먼저 읽는다. 반대로 하면 그 사이에 저장된 종료 이벤트를 놓칠 수 있다.
        running = manager.is_running(task_id)
        events = store.list_events(task_id, after)
        for event in events:
            after = event["seq"]
            body = json.dumps(event, ensure_ascii=False)
            yield f"id: {after}\nevent: {event['type']}\ndata: {body}\n\n"
            if event["type"] in TERMINAL_EVENTS.values():
                return
        if events:
            continue
        if not running:
            return
        await manager.wait_for_event(task_id, KEEP_ALIVE_SECONDS)
        if not store.list_events(task_id, after):
            yield ": keep-alive\n\n"
