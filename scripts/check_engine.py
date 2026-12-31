"""실제 엔진을 로컬 가짜 Anthropic API에 연결해 확인한다. 외부 API를 부르지 않으므로 비용이 없다.

확인하는 것: 모델에게 보내는 내용(도구, skill, 정책), 실제 hook과 MCP 도구, 차단,
turn·비용 한도, 중단, 대화 재개. LLM의 판단 품질은 확인하지 못한다.

사용: python scripts/check_engine.py
"""

import asyncio
import dataclasses
import http.server
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claude_agent_sdk import ClaudeSDKClient  # noqa: E402

from gach.config import load_config  # noqa: E402
from gach.options import RunRequest, isolate_process_env  # noqa: E402
from gach.runner import StopSignal, run_task  # noqa: E402

CODE = ("mcp__real_estate__find_region_code", {"name": "강남구"})
# 프롬프트의 표식 → 모델이 차례로 할 일. 문자열은 답변, 튜플은 도구 호출이다.
SCRIPTS = {
    "S-NORMAL": [("Skill", {"skill": "gach:real-estate-research"}), CODE, "강남구 코드는 11680입니다."],
    "S-RESUME": ["앞에서 말한 코드는 11680입니다."],
    "S-BLOCK": [
        ("WebFetch", {"url": "http://127.0.0.1:1/", "prompt": "x"}),
        ("Bash", {"command": "whoami"}),
        ("mcp__real_estate__get_apartment_trades", {"lawd_cd": "1", "deal_ymd": "202610"}),
        CODE,
        "마쳤습니다.",
    ],
    "S-TURNS": [CODE] * 20,
    "S-BUDGET": [CODE] * 20,
    "S-SLOW": ["느린 답변 " * 400],
}


class FakeApi(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests: list[dict] = []

    def do_HEAD(self):
        self.reply(200, b"")

    def do_GET(self):
        self.reply(404, b'{"type":"error","error":{"type":"not_found_error","message":"x"}}')

    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            return self.reply(404, b"{}")
        text = json.dumps(body["messages"], ensure_ascii=False)
        name = max(SCRIPTS, key=text.rfind)
        self.requests.append({"scenario": name, **body})
        # 이 프롬프트 뒤로 받은 도구 결과의 수가 곧 다음 단계다
        step = text[text.rfind(name):].count('"tool_result"')
        script = SCRIPTS[name]
        action = script[min(step, len(script) - 1)]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.stream(body["model"], action, step, name)
        except OSError:
            pass
        self.close_connection = True

    def stream(self, model, action, step, name):
        def send(kind, **data):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())
            self.wfile.flush()

        tokens = 2_000_000 if name == "S-BUDGET" else 1000
        usage = {"input_tokens": tokens, "output_tokens": 1}
        message = {"id": f"msg_{time.time_ns()}", "type": "message", "role": "assistant", "model": model,
                   "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
        send("message_start", message=message)
        if isinstance(action, str):
            send("content_block_start", index=0, content_block={"type": "text", "text": ""})
            for start in range(0, len(action), 6):
                send("content_block_delta", index=0, delta={"type": "text_delta", "text": action[start:start + 6]})
                if name == "S-SLOW":
                    time.sleep(0.1)
            reason = "end_turn"
        else:
            block = {"type": "tool_use", "id": f"toolu_{time.time_ns()}", "name": action[0], "input": {}}
            send("content_block_start", index=0, content_block=block)
            send("content_block_delta", index=0, delta={"type": "input_json_delta", "partial_json": json.dumps(action[1])})
            reason = "tool_use"
        send("content_block_stop", index=0)
        send("message_delta", delta={"stop_reason": reason, "stop_sequence": None}, usage={"output_tokens": 50})
        send("message_stop")

    def log_message(self, *_):
        pass


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    isolate_process_env()

    def factory(options):
        options.env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        return ClaudeSDKClient(options)

    async def run(config, prompt, stop_after=None, timeout=40, **limits):
        events = []
        values = {"max_turns": 10, "max_budget_usd": 1.0, "disabled_mcp": frozenset({"browser"}), **limits}
        request = RunRequest(prompt, config.model, timeout_seconds=timeout, **values)
        stop = StopSignal()

        def emit(type_, data):
            events.append((type_, data))
            if stop_after and type_ == "assistant_delta":
                asyncio.get_running_loop().call_later(stop_after, stop.set, "user")

        began = time.monotonic()
        await run_task(config, request, emit, stop, factory)
        return events, time.monotonic() - began

    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        config = dataclasses.replace(
            load_config(), mock=False, api_key="sk-ant-fake", data_dir=Path(folder), cancel_grace_seconds=10
        )
        secret = Path(folder) / "secret.txt"
        secret.write_text("LOCAL-FILE-CONTENT", encoding="utf-8")

        normal, *others = await asyncio.gather(
            run(config, f"S-NORMAL @{secret.as_posix()} 요약"),
            run(config, "S-BLOCK"),
            run(config, "S-TURNS", max_turns=2),
            run(config, "S-BUDGET", max_budget_usd=0.01),
            run(config, "S-SLOW", stop_after=1.0),
            run(config, "S-SLOW", timeout=6),
        )
        engine_id = normal[0][-1][1]["sdk_session_id"]
        resumed, _ = await run(config, "S-RESUME", resume=engine_id)
    blocked, turns, budget, (stopped, _), (timed_out, _) = others

    def show(name, events):
        print(f"\n[{name}]")
        for type_, data in events:
            if type_.startswith("tool_"):
                print("  ", type_, data["tool"], data.get("error") or data.get("preview") or data.get("summary"))
        print("  ", events[-1][0], "|", events[-1][1]["reason"], "| 비용", round(events[-1][1]["cost_usd"], 4))

    for name, events in (("정상", normal[0]), ("차단", blocked[0]), ("turn 한도", turns[0]), ("비용 한도", budget[0]),
                         ("중단", stopped), ("시간 제한", timed_out), ("재개", resumed)):  # fmt: skip
        show(name, events)

    first = next(r for r in FakeApi.requests if r["scenario"] == "S-NORMAL" and r.get("tools"))
    seen = json.dumps(first, ensure_ascii=False)
    print("\n모델에게 보이는 도구:", [t["name"] for t in first["tools"]])
    checks["모델에게 허용한 도구만 보인다"] = {t["name"] for t in first["tools"]} == {
        "WebSearch", "WebFetch", "Skill", "mcp__real_estate__find_region_code", "mcp__real_estate__get_apartment_trades",
    }  # fmt: skip
    checks["모델에게 엔진 기본 skill이 보이지 않는다"] = "plugin-authoring" not in seen and "gach:web-research" in seen
    checks["저장소의 CLAUDE.md가 들어가지 않는다"] = "건드리면 안 되는" not in seen
    checks["프롬프트의 @경로가 파일 내용으로 바뀌지 않는다"] = not any(
        "LOCAL-FILE-CONTENT" in json.dumps(r) for r in FakeApi.requests
    )
    names = [t for t, _ in normal[0]]
    checks["정상: skill과 MCP 도구가 실제로 실행된다"] = names.count("tool_completed") == 2 and names[-1] == "task_completed"
    failed = [d for t, d in blocked[0] if t == "tool_failed"]
    started = [d["tool"] for t, d in blocked[0] if t == "tool_started"]
    checks["차단: 내부 주소는 실행되지 않는다"] = failed[0].get("blocked") is True and "WebFetch" not in started
    checks["차단: 셸 도구는 실행되지 않는다"] = "Bash" not in started
    checks["도구 오류가 tool_failed로 남는다"] = any("5자리" in d["error"] and not d.get("blocked") for d in failed)
    checks["차단 뒤에도 작업은 완료된다"] = blocked[0][-1][0] == "task_completed"
    checks["turn 한도"] = "Turn" in turns[0][-1][1]["reason"]
    checks["비용 한도"] = "비용 한도" in budget[0][-1][1]["reason"] and budget[0][-1][1]["cost_usd"] > 0
    checks["중단: cancelled, 부분 답변과 비용이 남는다"] = (
        stopped[-1][0] == "task_cancelled" and "느린 답변" in stopped[-1][1]["text"] and stopped[-1][1]["cost_usd"] > 0
    )
    stopping = [i for i, (t, d) in enumerate(stopped) if d.get("stage") == "Stopping"]
    checks["중단: 엔진이 스스로 멈춰 결과를 보고한다"] = bool(stopping) and "usage_updated" in [t for t, _ in stopped[stopping[0]:]]
    checks["시간 제한"] = "시간 제한" in timed_out[-1][1]["reason"]
    last = json.dumps([r for r in FakeApi.requests if r["scenario"] == "S-RESUME"][0]["messages"], ensure_ascii=False)
    checks["재개: 이전 대화가 함께 전달된다"] = "강남구 코드는 11680입니다." in last
    checks["재개: 엔진 세션 ID가 그대로다"] = resumed[-1][1]["sdk_session_id"] == engine_id
    print()
    for name, ok in checks.items():
        print("OK  " if ok else "FAIL", name)
    return 0 if all(checks.values()) else 1


sys.exit(asyncio.run(main()))
