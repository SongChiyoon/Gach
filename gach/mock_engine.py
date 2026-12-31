"""mock 실행 엔진 (SR-C11). LLM을 부르지 않고 실제 SDK 메시지 타입과 실제 hook으로 흐름을 돌린다.

시나리오는 프롬프트 안의 표식으로 고른다. 표식이 없으면 정상 완료다.
  [mock:fail]       도구 실패 뒤 대체 도구 사용
  [mock:turns]      turn 한도 도달
  [mock:budget]     비용 한도 도달 (가상 비용 $0.05)
  [mock:slow]       오래 걸리는 도구 (중단, 시간 제한 확인용)
  [mock:url 주소]   그 주소로 페이지 읽기 시도 (차단 확인용)
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any, AsyncIterator

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)

MOCK_SESSION_PREFIX = "mock-"
SLOW_SECONDS = 60
NOTICE = "🧪 **MOCK 실행입니다.** LLM을 호출하지 않았고 아래 내용은 가짜입니다."
_TAG = re.compile(r"\[mock:(\w+)(?:\s+([^\]]+))?\]")


class _Interrupted(Exception):
    pass


class MockEngine:
    def __init__(self, options: ClaudeAgentOptions, delay: float = 0.03):
        self.options = options
        self.delay = delay
        self.session_id = options.resume or MOCK_SESSION_PREFIX + uuid.uuid4().hex
        self._prompt = ""
        self._interrupt = asyncio.Event()
        self._turns = 0

    async def connect(self) -> None:
        pass

    async def query(self, prompt: str) -> None:
        self._prompt = prompt

    async def interrupt(self) -> None:
        self._interrupt.set()

    async def disconnect(self) -> None:
        pass

    async def receive_response(self) -> AsyncIterator[Any]:
        servers = self.options.mcp_servers
        yield SystemMessage(
            subtype="init",
            data={
                "session_id": self.session_id,
                "model": self.options.model,
                "tools": list(self.options.tools or []),
                "skills": list(self.options.skills or []),
                "mcp_servers": [{"name": n, "status": "mock"} for n in servers],
            },
        )
        match = _TAG.search(self._prompt)
        scenario, argument = (match.group(1), match.group(2)) if match else ("", None)
        subtype, cost, answer = "success", 0.002, None
        try:
            async for message in self._say("요청을 확인했습니다. 관련 정보를 찾아보겠습니다."):
                yield message
            if scenario == "fail":
                async for m in self._tool("WebFetch", {"url": "https://example.com/", "prompt": "요약"}, error="HTTP 503 Service Unavailable"):
                    yield m
                async for m in self._tool("WebSearch", {"query": "대체 출처"}, result="[MOCK] 대체 출처 1건"):
                    yield m
                answer = "첫 번째 출처가 열리지 않아(HTTP 503) 다른 출처로 확인했습니다."
            elif scenario in ("turns", "budget"):
                async for m in self._tool("WebSearch", {"query": "복잡한 조사"}, result="[MOCK] 검색 결과 1건"):
                    yield m
                async for m in self._say("여기까지 확인한 부분 결과입니다. [MOCK]"):
                    yield m
                subtype = "error_max_turns" if scenario == "turns" else "error_max_budget_usd"
                cost = 0.002 if scenario == "turns" else 0.05
            elif scenario == "slow":
                async for m in self._tool("WebSearch", {"query": "오래 걸리는 조사"}, result="[MOCK] 늦은 결과", seconds=SLOW_SECONDS):
                    yield m
                answer = "오래 걸리는 도구가 끝났습니다."
            elif scenario == "url":
                async for m in self._tool("WebFetch", {"url": (argument or "").strip(), "prompt": "요약"}, result="[MOCK] 페이지 내용"):
                    yield m
                async for m in self._tool("WebSearch", {"query": "공개 정보"}, result="[MOCK] 검색 결과 1건"):
                    yield m
                answer = "요청한 주소를 열어 보고, 공개 정보를 검색했습니다."
            else:
                skill = next(iter(self.options.skills or []), None)
                if skill:
                    async for m in self._tool("Skill", {"skill": skill}, result=f"{skill} 불러옴"):
                        yield m
                query = " ".join(self._prompt.split())[:80]
                async for m in self._tool("WebSearch", {"query": query}, result="[MOCK] 검색 결과 3건"):
                    yield m
                answer = (
                    "| 항목 | 면적 | 값 |\n|---|---|---|\n"
                    "| 가짜 후보 A | 80~88㎡ | 100 |\n| 가짜 후보 B | 84~90㎡ | 120 |\n\n"
                    "비교 범위는 80~88㎡이고 기간은 9~10월입니다.\n\n"
                    "출처: [example.com](https://example.com/) (MOCK)"
                )
            if answer:
                answer = f"{NOTICE}\n\n{answer}"
                async for m in self._say(answer):
                    yield m
        except _Interrupted:
            subtype = "error_during_execution"
        yield ResultMessage(
            subtype=subtype,
            duration_ms=int(self.delay * 1000),
            duration_api_ms=0,
            is_error=subtype != "success",
            num_turns=self._turns,
            session_id=self.session_id,
            total_cost_usd=cost,
            usage={"input_tokens": 100, "output_tokens": 50},
            result=answer if subtype == "success" else None,
        )

    async def _pause(self, seconds: float) -> None:
        if self._interrupt.is_set():
            raise _Interrupted
        try:
            await asyncio.wait_for(self._interrupt.wait(), seconds)
        except asyncio.TimeoutError:
            return
        raise _Interrupted

    async def _say(self, text: str) -> AsyncIterator[Any]:
        self._turns += 1

        def event(body: dict[str, Any]) -> StreamEvent:
            return StreamEvent(uuid=uuid.uuid4().hex, session_id=self.session_id, event=body)

        yield event({"type": "content_block_start", "content_block": {"type": "text"}})
        for start in range(0, len(text), 8):
            await self._pause(self.delay)
            delta = {"type": "text_delta", "text": text[start : start + 8]}
            yield event({"type": "content_block_delta", "delta": delta})
        yield AssistantMessage(content=[TextBlock(text=text)], model=self.options.model or "")

    async def _tool(
        self,
        name: str,
        tool_input: dict[str, Any],
        *,
        result: str = "",
        error: str | None = None,
        seconds: float | None = None,
    ) -> AsyncIterator[Any]:
        """실제 엔진과 같은 순서로 hook을 부른다: 실행 전 검사 → 실행 → 결과."""
        use_id = "toolu_" + uuid.uuid4().hex[:16]
        yield AssistantMessage(
            content=[ToolUseBlock(id=use_id, name=name, input=tool_input)],
            model=self.options.model or "",
        )
        base = {"tool_name": name, "tool_input": tool_input, "tool_use_id": use_id}
        decision = await self._hook("PreToolUse", base)
        if decision.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
            return
        await self._pause(self.delay * 10 if seconds is None else seconds)
        if error:
            await self._hook("PostToolUseFailure", {**base, "error": error})
        else:
            await self._hook("PostToolUse", {**base, "tool_response": result})

    async def _hook(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
        output: dict[str, Any] = {}
        for matcher in (self.options.hooks or {}).get(event, []):  # type: ignore[call-overload]
            for hook in matcher.hooks:
                output = await hook(data, data["tool_use_id"], {"signal": None}) or output
        return output
