"""도구 실행 전 검사와 도구 이벤트 (SR-C6, FR-SAFE-2, FR-SAFE-3, FR-TRACE-2~5)."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any, Callable, Iterator

from claude_agent_sdk import HookMatcher

from . import netcheck
from .config import PLUGIN_NAME, McpServer

Emit = Callable[[str, dict[str, Any]], None]

MAX_REPEATS = 2
SUMMARY_CHARS, PREVIEW_CHARS, ERROR_CHARS = 120, 300, 500
REPEAT_LIMITED_BUILTINS = {"WebSearch", "WebFetch"}
CATEGORIES = {"WebSearch": "Search", "WebFetch": "Fetch", "Skill": "Skill"}
SUMMARY_KEYS = ("query", "url", "skill", "name", "element", "target", "key", "lawd_cd")

_URL_KEYS = {"url", "uri", "href", "link"}
# 값 전체가 주소인 경우만 본다. 주소로 시작하는 문장(검색어)은 접속이 아니다.
_URL_VALUE = re.compile(
    r"\s*([a-z][a-z0-9+.-]*://|(file|javascript|data|view-source|blob):)\S*\s*", re.I
)

# 입력란의 설명을 본다. 입력할 값은 보지 않는다.
_SENSITIVE = re.compile(
    r"비밀\s*번호|패스워드|암호|카드\s*번호|유효\s*기간|주민\s*(등록)?\s*번호|계좌|인증\s*번호|일회용"
    r"|로그인|password|passwd|passcode|card\s*-?_?number|credit\s*card|security\s*code"
    r"|social\s*security|account\s*number|log\s*-?in\b|sign\s*-?in\b"
    r"|(?<![a-z])(pwd|cvc|cvv|otp|ssn|pin)(?![a-z])",
    re.I,
)
# 개인정보 입력란. "전화번호로 매장 검색" 같은 공개 검색 조건은 막지 않는다.
_PERSONAL = re.compile(
    r"아이디|이메일|전화\s*번호|휴대\s*(폰|전화)|생년월일"
    r"|e-?mail|phone\s*number|user\s*-?_?name|user\s*-?_?id|date of birth",
    re.I,
)
_SEARCH = re.compile(r"검색|찾기|search", re.I)

_TYPING_TOOLS = {"browser_type", "browser_press_sequentially"}
_FORM_TOOLS = {"browser_fill_form"}


class ToolGuard:
    """작업 하나의 도구 호출을 검사하고 기록한다. 작업마다 새로 만든다."""

    def __init__(
        self,
        emit: Emit,
        builtin_tools: tuple[str, ...],
        servers: tuple[McpServer, ...],
        skills: tuple[str, ...] = (),
    ):
        self._emit = emit
        self._builtin = set(builtin_tools)
        self._servers = {s.name: s for s in servers}
        self._skills = set(skills)
        self._calls: Counter[str] = Counter()
        self._running: dict[str, tuple[str, float]] = {}

    def hooks(self) -> dict[str, list[HookMatcher]]:
        return {
            # 검사 자체가 실패하면 도구를 막는다
            "PreToolUse": [HookMatcher(hooks=[self.before], timeout=30, on_failure="block")],
            "PostToolUse": [HookMatcher(hooks=[self.after])],
            "PostToolUseFailure": [HookMatcher(hooks=[self.after_failure])],
        }

    async def before(self, data: Any, tool_use_id: str | None, _context: Any) -> dict[str, Any]:
        name, tool_input = data["tool_name"], data.get("tool_input") or {}
        use_id = tool_use_id or data.get("tool_use_id") or ""
        reason = await self._violation(name, tool_input)
        if reason:
            self._emit(
                "tool_failed",
                {**self._label(use_id, name), "error": f"정책 차단: {reason}", "blocked": True},
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"정책 차단: {reason} 다른 방법을 찾거나 지금까지의 결과로 답하세요.",
                }
            }
        self._running[use_id] = (name, time.monotonic())
        self._emit("tool_started", {**self._label(use_id, name), "summary": summarize(tool_input)})
        return {}

    async def after(self, data: Any, tool_use_id: str | None, _context: Any) -> dict[str, Any]:
        use_id = tool_use_id or data.get("tool_use_id") or ""
        response = data.get("tool_response")
        text = plain_text(response)
        if isinstance(response, dict) and (response.get("is_error") or response.get("isError")):
            self._finish(use_id, data, "tool_failed", {"error": text[:ERROR_CHARS]})
        else:
            self._finish(use_id, data, "tool_completed", {"preview": text[:PREVIEW_CHARS]})
        return {}

    async def after_failure(self, data: Any, tool_use_id: str | None, _context: Any) -> dict[str, Any]:
        use_id = tool_use_id or data.get("tool_use_id") or ""
        error = str(data.get("error") or "알 수 없는 오류")[:ERROR_CHARS]
        self._finish(use_id, data, "tool_failed", {"error": error})
        return {}

    def close(self) -> None:
        """작업이 끝날 때까지 결과가 오지 않은 도구의 짝을 맞춘다 (SR-EV-2)."""
        for use_id, (name, _) in list(self._running.items()):
            self._finish(
                use_id,
                {"tool_name": name},
                "tool_failed",
                {"error": "작업이 끝나 도구 실행이 중단되었습니다."},
            )

    def _finish(self, use_id: str, data: Any, type_: str, extra: dict[str, Any]) -> None:
        started = self._running.pop(use_id, None)
        if started is None:  # 시작을 기록하지 않은 도구의 결과는 만들지 않는다
            return
        elapsed = data.get("duration_ms")
        if elapsed is None:
            elapsed = (time.monotonic() - started[1]) * 1000
        self._emit(type_, {**self._label(use_id, started[0]), "duration_ms": round(elapsed), **extra})

    def _label(self, use_id: str, name: str) -> dict[str, str]:
        server, tool = self._split(name)
        category = CATEGORIES.get(name) or (
            "Browser" if tool.startswith("browser_") else "Tool Execution"
        )
        shown = f"{server}.{tool}" if server else tool
        return {"tool_use_id": use_id, "tool": shown, "category": category}

    def _split(self, name: str) -> tuple[str | None, str]:
        parts = name.split("__", 2)
        return (parts[1], parts[2]) if len(parts) == 3 and parts[0] == "mcp" else (None, name)

    async def _violation(self, name: str, tool_input: dict[str, Any]) -> str | None:
        server_name, tool = self._split(name)
        if server_name is None:
            if tool not in self._builtin:
                return f"허용 목록에 없는 도구입니다: {tool}"
            limited = tool in REPEAT_LIMITED_BUILTINS
        else:
            server = self._servers.get(server_name)
            if server is None or tool in server.blocked_tools:
                return f"허용 목록에 없는 도구입니다: {server_name}.{tool}"
            limited = server.limit_repeats

        if tool == "Skill":
            skill = str(tool_input.get("skill", "")).removeprefix(f"{PLUGIN_NAME}:")
            if skill not in self._skills:
                return f"등록하지 않은 skill입니다: {skill}"

        for key, value in _strings(tool_input):
            if value and (key.lower() in _URL_KEYS or _URL_VALUE.fullmatch(value)):
                if reason := await netcheck.check_url(value):
                    return reason

        if reason := sensitive_input(tool, tool_input):
            return reason

        if limited:
            signature = name + json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
            if self._calls[signature] >= MAX_REPEATS:
                return f"같은 입력으로 {MAX_REPEATS}번까지만 조회할 수 있습니다."
            self._calls[signature] += 1
        return None


def _strings(value: Any, key: str = "") -> Iterator[tuple[str, str]]:
    """중첩된 입력 안의 모든 (필드 이름, 문자열)."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, key)
    elif isinstance(value, str):
        yield key, value


def sensitive_input(tool: str, tool_input: dict[str, Any]) -> str | None:
    if tool == "browser_press_key" and len(str(tool_input.get("key") or "")) == 1:
        # 한 글자씩 입력하면 입력란 검사를 피할 수 있다
        return "글자는 키 누르기로 입력할 수 없습니다. browser_type에 입력란 설명을 넣어 쓰세요."
    if tool in _TYPING_TOOLS:
        targets = [tool_input]
    elif tool in _FORM_TOOLS:
        targets = [f for f in tool_input.get("fields") or [] if isinstance(f, dict)]
    else:
        return None
    for target in targets:
        # ref, target은 페이지 구조의 식별자이거나 선택자다. 선택자에 단서가 있을 수 있어 함께 본다.
        described = " ".join(str(target.get(k) or "") for k in ("element", "name", "label")).strip()
        if not described:
            return "입력란의 설명(element)이 없어 민감 정보인지 확인할 수 없습니다. 설명을 넣어 다시 호출하세요."
        everything = f"{described} {target.get('target') or ''} {target.get('selector') or ''}"
        if _SENSITIVE.search(everything) or (
            _PERSONAL.search(everything) and not _SEARCH.search(described)
        ):
            return f"로그인, 결제, 개인정보 입력란에는 입력할 수 없습니다: {described[:60]}"
    return None


def summarize(tool_input: dict[str, Any]) -> str:
    for key in SUMMARY_KEYS:
        if tool_input.get(key):
            return _squash(str(tool_input[key]))[:SUMMARY_CHARS]
    first = next((v for v in tool_input.values() if isinstance(v, (str, int, float))), "")
    return _squash(str(first))[:SUMMARY_CHARS]


def plain_text(response: Any) -> str:
    """도구 응답에서 사람이 읽을 부분을 뽑는다."""
    if isinstance(response, str):
        return _squash(response)
    if isinstance(response, list):
        return _squash(" ".join(plain_text(item) for item in response))
    if isinstance(response, dict):
        for key in ("text", "result", "content", "results"):
            if response.get(key):
                return plain_text(response[key])
        if response.get("type") == "image":
            return "[이미지]"
        if "title" in response and "url" in response:
            return _squash(f"{response['title']} ({response['url']})")
    return "" if response is None else _squash(json.dumps(response, ensure_ascii=False, default=str))


def _squash(text: str) -> str:
    return " ".join(text.split())
