"""실제 Chrome으로 브라우저 도구 서버를 확인한다 (AC-SAFE-12, FR-BROWSER-2~4). LLM을 부르지 않는다.

같은 동작을 필터를 켠 서버와 끈 서버(대조군)에서 돌린다. 대조군에서 내부 서버에 요청이
도달해야 "막혔다"는 결과가 의미 있다.

사용: python scripts/check_browser.py
"""

import asyncio
import http.server
import sys
import threading
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
LAUNCH = f"""
import sys; sys.path.insert(0, {str(ROOT)!r}); sys.argv = ["browser", "--root", {str(ROOT)!r}]
from gach import netcheck
original = netcheck.public_addresses
async def addresses(host):
    # 공개 사이트 역할: 이 이름만 로컬 시험 서버로 보낸다
    if host == "public.example":
        return ["127.0.0.1"]
    return await (netcheck.resolve if {{open}} else original)(host)
netcheck.public_addresses = addresses
from gach.tool_servers import browser
sys.exit(browser.main())
"""


async def visit(args: list[str]) -> tuple[set[str], str]:
    """(내부 서버에 도달한 경로, 공개 페이지 결과)"""
    hits: set[str] = set()

    class Local(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/go":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/redirect")
                self.end_headers()
                return
            hits.add(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    local = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Local)
    threading.Thread(target=local.serve_forever, daemon=True).start()
    base = f"127.0.0.1:{local.server_port}"
    async with Client(stdio_client(StdioServerParameters(command=sys.executable, args=args))) as client:

        async def go(url: str) -> str:
            result = await client.call_tool("browser_navigate", {"url": url})
            return " ".join(getattr(c, "text", "") for c in result.content)

        await go(f"http://{base}/ip")
        await go(f"http://localhost:{local.server_port}/name")
        await go(f"http://public.example:{local.server_port}/go")
        public = await go("http://example.com/")
        script = f"() => {{ const i = new Image(); i.src = 'http://{base}/subresource'; document.body.append(i); }}"
        await client.call_tool("browser_evaluate", {"function": script})
        await asyncio.sleep(2)
        if "[fonts]" in await go("file:///C:/Windows/win.ini"):
            hits.add("file")
    local.shutdown()
    return hits, public


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    (blocked, public), (control, _) = await asyncio.gather(
        visit(["-I", "-c", LAUNCH.replace("{open}", "False")]),
        visit(["-I", "-c", LAUNCH.replace("{open}", "True")]),
    )
    print("필터 없음에서 도달:", sorted(control))
    print("필터 있음에서 도달:", sorted(blocked))
    checks = {
        "공개 페이지가 열린다": "Example Domain" in public,
        "내부 주소에 아무 요청도 도달하지 않는다": not blocked,
        "대조군에서는 네 경로 모두 도달한다": control >= {"/ip", "/name", "/redirect", "/subresource"},
    }
    for name, ok in checks.items():
        print("OK  " if ok else "FAIL", name)
    return 0 if all(checks.values()) else 1


sys.exit(asyncio.run(main()))
