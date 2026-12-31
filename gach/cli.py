"""명령줄 진입점. `python -m gach <serve|backend|ui|ask>` (SR-C10, SR-E2)."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import math
import signal
import socket
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from typing import Any
from urllib.parse import urlsplit

import uvicorn

from .config import Config, ConfigError, load_config
from .manager import Rejected, budget_for_run, default_engine, effective_settings
from .options import RunRequest
from .runner import StopSignal, run_task
from .store import Store, new_id
from .ui_server import create_ui

HOST = "127.0.0.1"


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    try:
        config = load_config()
        return args.run(config, args)
    except ConfigError as e:
        print(f"설정 오류: {e}", file=sys.stderr)
        return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gach", description="개인용 AI 에이전트")
    commands = parser.add_subparsers(required=True, metavar="명령")
    for name, func, text in (
        ("serve", _serve, "백엔드와 UI를 함께 띄운다"),
        ("backend", _backend, "백엔드만 띄운다"),
        ("ui", _ui, "UI만 띄운다"),
    ):
        commands.add_parser(name, help=text).set_defaults(run=func)

    ask = commands.add_parser("ask", help="서버 없이 요청 하나를 실행한다")
    ask.set_defaults(run=_ask)
    ask.add_argument("prompt", help="요청 내용")
    ask.add_argument("--model", help="모델 ID")
    ask.add_argument("--max-turns", type=_positive(int), help="최대 turn")
    ask.add_argument("--max-budget", type=_positive(float), help="최대 비용(USD)")
    ask.add_argument("--resume", metavar="ID", help="이어갈 엔진 세션 ID")
    ask.add_argument("--mock", action="store_true", help="LLM을 부르지 않는 mock 실행")
    ask.add_argument(
        "--disable-mcp", action="append", default=[], metavar="이름", help="끌 도구 서버(여러 번 가능)"
    )
    return parser


def _positive(cast: Any) -> Any:
    def parse(raw: str) -> Any:
        try:
            value = cast(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"숫자가 아닙니다: {raw}") from None
        if not math.isfinite(value) or value <= 0:
            raise argparse.ArgumentTypeError("0보다 커야 합니다.")
        return value

    return parse


# --- 서버 ---


def _bind(port: int) -> socket.socket:
    """앱을 시작하기 전에 포트를 잡는다.

    uvicorn은 앱을 먼저 시작하므로, 실수로 두 번 띄우면 재시작 정리가 돌아
    먼저 떠 있는 서버의 작업을 실패로 만든다.
    """
    sock = socket.socket()
    if sys.platform == "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((HOST, port))
    except OSError:
        raise ConfigError(f"이미 다른 프로그램이 쓰고 있는 포트입니다: {port}") from None
    return sock


def _backend(config: Config, _args: Any = None) -> int:
    from .api import create_app

    url = urlsplit(config.backend_url)
    sock = _bind(url.port or (443 if url.scheme == "https" else 80))
    _log_to_file(config)
    print(f"백엔드: http://{HOST}:{sock.getsockname()[1]}  (API 문서: /docs)", flush=True)
    # 열려 있는 이벤트 스트림이 종료를 막지 않게 한다. 작업 정리는 그 뒤 lifespan에서 한다.
    server = uvicorn.Server(
        uvicorn.Config(create_app(config), log_level="warning", timeout_graceful_shutdown=1)
    )
    server.run(sockets=[sock])
    return 0


def _ui(config: Config, _args: Any = None) -> int:
    sock = _bind(config.ui_port)
    print(f"UI:     http://{HOST}:{config.ui_port}", flush=True)
    uvicorn.Server(
        uvicorn.Config(create_ui(config), log_level="warning", timeout_graceful_shutdown=1)
    ).run(sockets=[sock])
    return 0


def _serve(config: Config, _args: Any = None) -> int:
    ui = subprocess.Popen([sys.executable, "-m", "gach", "ui"], cwd=config.root)
    try:
        return _backend(config)
    except KeyboardInterrupt:
        return 0
    finally:
        ui.terminate()
        ui.wait(timeout=10)


def _log_to_file(config: Config) -> None:
    folder = config.data_dir / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        folder / "backend.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.getLogger().addHandler(handler)


# --- 한 번 실행 ---


def _ask(config: Config, args: Any) -> int:
    if args.mock:
        config = dataclasses.replace(config, mock=True)
    names = {s.name for s in config.mcp_servers}
    if unknown := set(args.disable_mcp) - names:
        raise ConfigError(f"없는 도구 서버입니다: {', '.join(sorted(unknown))}")
    if args.model and args.model not in config.model_ids:
        raise ConfigError(f"설정 파일에 없는 모델입니다: {args.model}")
    if not args.prompt.strip():
        raise ConfigError("요청 내용이 비어 있습니다.")

    store = Store(config.data_dir / "gach.db")
    try:
        settings = effective_settings(config, store)
        try:
            budget = budget_for_run(config, store, args.max_budget or settings["max_budget_usd"])
        except Rejected as e:
            print(e.detail, file=sys.stderr)
            return 2
        request = RunRequest(
            prompt=args.prompt.strip(),
            model=args.model or settings["model"],
            max_turns=args.max_turns or settings["max_turns"],
            max_budget_usd=budget,
            timeout_seconds=config.timeout_seconds,
            resume=args.resume,
            disabled_mcp=frozenset([*settings["disabled_mcp"], *args.disable_mcp]),
        )
        printer = _Printer()
        asyncio.run(_run_once(config, request, printer))
        final = printer.final
        store.record_cost(new_id(), final["cost_usd"], config.mock)
    finally:
        store.close()
    return 0 if printer.status == "task_completed" else 1


async def _run_once(config: Config, request: RunRequest, printer: _Printer) -> None:
    stop = StopSignal()
    loop = asyncio.get_running_loop()
    signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop.set, "user"))
    await run_task(config, request, printer, stop, default_engine(config))


class _Printer:
    """이벤트를 터미널에 출력한다. trace 한 줄의 형식은 UI와 같다 (FR-UI-6)."""

    def __init__(self) -> None:
        self.final: dict[str, Any] = {}
        self.status = ""
        self._midline = False

    def __call__(self, type_: str, data: dict[str, Any]) -> None:
        if type_ == "assistant_delta":
            print(data["text"], end="", flush=True)
            self._midline = not data["text"].endswith("\n")
            return
        if self._midline:
            print()
            self._midline = False
        for line in _trace_lines(type_, data):
            print(line, flush=True)
        if type_ in ("task_completed", "task_failed", "task_cancelled"):
            self.final, self.status = data, type_
            print("\n=== 최종 답변 ===")
            if type_ != "task_completed":
                print(f"⚠️ {data['reason']}\n")
            print(data["text"])
            print(
                f"\n상태: {type_.removeprefix('task_')} · 비용: ${data['cost_usd']:.4f}"
                f" · turns: {data['num_turns']}\n엔진 세션 ID: {data['sdk_session_id'] or '-'}"
            )


def _trace_lines(type_: str, d: dict[str, Any]) -> list[str]:
    if type_ == "task_started":
        return [f"[Start] 모델 {d['model']}{' · 이전 대화 이어가기' if d['resume'] else ''}"]
    if type_ == "status_updated":
        lines = [f"[{d['stage']}] {d['message']}"]
        if d["stage"] == "Planning":
            servers = ", ".join(f"{s['name']}({s['status']})" for s in d["mcp_servers"])
            lines += [
                f"  도구: {', '.join(d['tools']) or '-'}",
                f"  skill: {', '.join(d['skills']) or '-'}",
                f"  도구 서버: {servers or '-'}",
            ]
        return lines
    if type_ == "tool_started":
        return [f"[{d['category']}] {d['tool']} 실행 — {d['summary']}"]
    if type_ == "tool_completed":
        return [f"✅ {d['tool']} 완료 ({d['duration_ms']} ms)"]
    if type_ == "tool_failed":
        return [f"❌ {d['tool']} 실패 — {d['error']}"]
    if type_ == "usage_updated":
        u = d["usage"]
        return [
            f"💰 비용 ${d['cost_usd']:.4f} · turns {d['num_turns']}"
            f" · in {u.get('input_tokens', 0)} / out {u.get('output_tokens', 0)} tokens"
        ]
    return [f"[{type_.removeprefix('task_').capitalize().replace('Completed', 'Complete')}] {d['reason']}"]
