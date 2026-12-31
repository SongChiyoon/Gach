"""환경 설정(.env)과 설정 파일(config/*.json)을 읽는다 (SR-C8)."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import yaml
from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "gach"
EFFORTS = ("low", "medium", "high")
# 셸 환경변수로 들어온 개인 키를 쓰지 않도록 .env 파일에서만 읽는 값 (FR-SAFE-4)
SECRET_KEYS = ("ANTHROPIC_API_KEY", "MOLIT_API_KEY")


class ConfigError(Exception):
    """사용자가 고칠 수 있는 설정 오류. 메시지를 그대로 보여 준다."""


@dataclass(frozen=True)
class McpServer:
    name: str
    enabled: bool
    connection: dict[str, Any]
    blocked_tools: tuple[str, ...] = ()
    # 같은 입력에 같은 결과가 나오는 조회 도구인가 (FR-SAFE-2의 반복 차단 대상)
    limit_repeats: bool = False


@dataclass(frozen=True)
class Config:
    root: Path
    data_dir: Path
    api_key: str = field(repr=False)
    molit_api_key: str = field(repr=False)
    model: str
    max_turns: int
    effort: str
    max_budget_usd: float
    timeout_seconds: float
    project_budget_usd: float
    mock: bool
    max_concurrent: int
    backend_url: str
    ui_port: int
    models: tuple[dict[str, str], ...]
    builtin_tools: tuple[str, ...]
    skills: tuple[str, ...]
    mcp_servers: tuple[McpServer, ...]
    cancel_grace_seconds: float = 10.0
    shutdown_wait_seconds: float = 15.0

    @property
    def model_ids(self) -> set[str]:
        return {m["id"] for m in self.models}

    @property
    def plugin_dir(self) -> Path:
        return self.root / "agent"

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.api_key, self.molit_api_key) if s)


def load_config(
    root: Path = PROJECT_ROOT,
    environ: Mapping[str, str] | None = None,
    data_dir: Path | None = None,
) -> Config:
    environ = os.environ if environ is None else environ
    env_file = {k: v for k, v in dotenv_values(root / ".env").items() if v is not None}

    def setting(key: str, default: str) -> str:
        return (environ.get(key) or env_file.get(key) or default).strip()

    def positive(key: str, default: str, cast: Callable[[str], Any]) -> Any:
        raw = setting(key, default)
        try:
            value = cast(raw)
        except ValueError:
            raise ConfigError(f"{key} 값이 숫자가 아닙니다: {raw}") from None
        if not math.isfinite(value) or value <= 0:
            raise ConfigError(f"{key} 값은 0보다 커야 합니다: {raw}")
        return value

    effort = setting("AGENT_EFFORT", "low")
    if effort not in EFFORTS:
        raise ConfigError(f"AGENT_EFFORT는 {', '.join(EFFORTS)} 중 하나여야 합니다: {effort}")

    backend_url = setting("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
    if urlsplit(backend_url).scheme not in ("http", "https"):
        raise ConfigError(f"BACKEND_URL은 http:// 또는 https:// 주소여야 합니다: {backend_url}")

    agent = _read_json(root / "config" / "agent.json")
    model = setting("AGENT_MODEL", "claude-haiku-5-5")
    try:
        models = [{"id": m["id"], "label": m.get("label", m["id"])} for m in agent["models"]]
        builtin_tools = tuple(agent["builtin_tools"])
        skills = tuple(agent["skills"])
    except (KeyError, TypeError) as e:
        raise ConfigError(f"config/agent.json 형식이 잘못됐습니다: {e!r}") from None
    if model not in {m["id"] for m in models}:
        models.append({"id": model, "label": model})

    return Config(
        root=root,
        data_dir=data_dir or root / "data",
        api_key=(env_file.get("ANTHROPIC_API_KEY") or "").strip(),
        molit_api_key=(env_file.get("MOLIT_API_KEY") or "").strip(),
        model=model,
        max_turns=positive("AGENT_MAX_TURNS", "15", int),
        effort=effort,
        max_budget_usd=positive("AGENT_MAX_BUDGET_USD", "0.20", float),
        timeout_seconds=positive("AGENT_TIMEOUT_SECONDS", "180", float),
        project_budget_usd=positive("PROJECT_BUDGET_USD", "10.00", float),
        mock=setting("AGENT_MOCK", "false").lower() in ("1", "true", "yes", "on"),
        max_concurrent=positive("AGENT_MAX_CONCURRENT", "1", int),
        backend_url=backend_url,
        ui_port=positive("UI_PORT", "8501", int),
        models=tuple(models),
        builtin_tools=builtin_tools,
        skills=skills,
        mcp_servers=_load_servers(root, {**environ, **env_file}),
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"설정 파일이 없습니다: {path}") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"설정 파일의 JSON 형식이 잘못됐습니다: {path} ({e})") from None


def _load_servers(root: Path, env: Mapping[str, str]) -> tuple[McpServer, ...]:
    servers = []
    for name, item in _read_json(root / "config" / "mcp_servers.json").get("servers", {}).items():
        if not re.fullmatch(r"[A-Za-z0-9-]+(_[A-Za-z0-9-]+)*", name):
            raise ConfigError(f"도구 서버 이름에 쓸 수 없는 문자가 있습니다: {name}")
        enabled = bool(item.get("enabled", True))
        kind = item.get("type", "stdio")
        keys = ("command", "args", "env") if kind == "stdio" else ("url", "headers")
        connection = {"type": kind, **{k: item[k] for k in keys if k in item}}
        if ("command" if kind == "stdio" else "url") not in connection:
            raise ConfigError(f"도구 서버 '{name}'에 실행 명령 또는 주소가 없습니다.")
        # 꺼진 서버의 환경변수가 없다고 서비스가 멈추면 안 된다
        if enabled:
            connection = _substitute(connection, root, env, name)
        servers.append(
            McpServer(
                name=name,
                enabled=enabled,
                connection=connection,
                blocked_tools=tuple(item.get("blocked_tools", [])),
                limit_repeats=bool(item.get("limit_repeats", False)),
            )
        )
    return tuple(servers)


def _substitute(value: Any, root: Path, env: Mapping[str, str], server: str) -> Any:
    """${PROJECT_ROOT}, ${PYTHON}, ${env:이름}을 실제 값으로 바꾼다 (FR-MCP-2)."""
    if isinstance(value, dict):
        return {k: _substitute(v, root, env, server) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, root, env, server) for v in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key == "PROJECT_ROOT":
            return root.as_posix()
        if key == "PYTHON":
            return Path(sys.executable).as_posix()
        if key.startswith("env:"):
            if key[4:] not in env:
                raise ConfigError(f"도구 서버 '{server}'에 필요한 환경변수가 없습니다: {key[4:]}")
            return env[key[4:]]
        raise ConfigError(f"도구 서버 '{server}'에 알 수 없는 자리표시자가 있습니다: ${{{key}}}")

    return re.sub(r"\$\{([^}]+)\}", replace, value)


def read_skills(config: Config) -> list[dict[str, Any]]:
    """등록한 skill의 이름과 설명. 문서가 없으면 exists가 False다."""
    result = []
    for name in config.skills:
        path = config.plugin_dir / "skills" / name / "SKILL.md"
        description = ""
        if path.is_file():
            match = re.match(r"---\r?\n(.*?)\r?\n---", path.read_text(encoding="utf-8"), re.S)
            try:
                meta = yaml.safe_load(match.group(1)) if match else None
            except yaml.YAMLError:
                meta = None
            if isinstance(meta, dict):
                description = str(meta.get("description") or "")
        result.append({"name": name, "description": description, "exists": path.is_file()})
    return result
