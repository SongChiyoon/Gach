"""브라우저 도구 서버 실행기 (SR-X3, FR-BROWSER-2, FR-BROWSER-4).

필터링 프록시를 띄우고, 모든 트래픽이 그 프록시를 지나도록 Playwright MCP를 실행한다.
프록시는 DNS를 직접 조회해 공인 IP인지 확인한 뒤 확인한 그 IP로 접속한다.
페이지 안 리소스, 리다이렉트, DNS 재바인딩이 모두 이 한 곳에서 막힌다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gach import netcheck  # noqa: E402

MAX_HEADER = 65536
_KEPT_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "LANG", "TZ", "DISPLAY",
}  # fmt: skip


async def handle_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    upstream: asyncio.StreamWriter | None = None
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        request_line, _, header_block = head.partition(b"\r\n")
        method, target, version = request_line.decode("latin-1").split(" ", 2)
        try:
            if method == "CONNECT":
                parts = urlsplit(f"//{target}")
                port = parts.port or 443
            else:
                parts = urlsplit(target)
                if parts.scheme != "http":
                    raise ValueError("http 주소만 중계합니다.")
                port = parts.port or 80
            addresses = await netcheck.public_addresses(parts.hostname or "")
        except ValueError as e:
            await _refuse(writer, "403 Forbidden", f"정책 차단: {e}")
            return
        remote = None
        for address in addresses:
            try:
                remote, upstream = await asyncio.wait_for(
                    asyncio.open_connection(address, port), 15
                )
                break
            except (OSError, asyncio.TimeoutError):
                continue
        if remote is None or upstream is None:
            await _refuse(writer, "502 Bad Gateway", "대상 서버에 연결하지 못했습니다.")
            return

        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            # 연결 하나에 요청 하나만 중계한다. 재사용하면 다음 요청의 host가 검사를 건너뛴다.
            path = parts._replace(scheme="", netloc="").geturl() or "/"
            skip = (b"connection:", b"proxy-connection:", b"proxy-authorization:")
            lines = [
                line
                for line in header_block.split(b"\r\n")
                if line and not line.lower().startswith(skip)
            ]
            upgrade = any(line.lower().startswith(b"upgrade:") for line in lines)
            lines.append(b"Connection: Upgrade" if upgrade else b"Connection: close")
            first = f"{method} {path} {version}".encode("latin-1")
            upstream.write(b"\r\n".join([first, *lines]) + b"\r\n\r\n")
            await upstream.drain()

        up = asyncio.create_task(_pipe(reader, upstream))
        down = asyncio.create_task(_pipe(remote, writer))
        # 서버 쪽이 끝나면 더 받을 것이 없다
        await down
        up.cancel()
        await asyncio.gather(up, return_exceptions=True)
    except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        for w in (upstream, writer):
            if w is not None:
                w.close()


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while data := await source.read(65536):
            sink.write(data)
            await sink.drain()
        if sink.can_write_eof():
            sink.write_eof()
    except OSError:
        pass


async def _refuse(writer: asyncio.StreamWriter, status: str, message: str) -> None:
    body = message.encode()
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )
    await writer.drain()


async def start_proxy() -> asyncio.Server:
    return await asyncio.start_server(handle_proxy, "127.0.0.1", 0, limit=MAX_HEADER)


def _proxy_in_background() -> int:
    ready = threading.Event()
    port = 0

    async def serve() -> None:
        nonlocal port
        server = await start_proxy()
        port = server.sockets[0].getsockname()[1]
        ready.set()
        await server.serve_forever()

    threading.Thread(target=lambda: asyncio.run(serve()), daemon=True).start()
    if not ready.wait(10):
        raise RuntimeError("필터링 프록시를 시작하지 못했습니다.")
    return port


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    root = parser.parse_args().root.resolve()

    local_node = root / ".tools" / "node" / ("node.exe" if sys.platform == "win32" else "bin/node")
    node = str(local_node) if local_node.is_file() else shutil.which("node")
    cli = root / "node_modules" / "@playwright" / "mcp" / "cli.js"
    if not node or not cli.is_file():
        print("Node.js 또는 @playwright/mcp가 없습니다. 설치 스크립트를 실행하세요.", file=sys.stderr)
        return 1

    output = root / "data" / "browser"
    output.mkdir(parents=True, exist_ok=True)
    config = {
        "browser": {
            "browserName": "chromium",
            "isolated": True,
            "launchOptions": {
                "channel": "chrome",
                "headless": True,
                # <-loopback>: Chrome이 localhost를 프록시 없이 접속하는 기본 동작을 끈다
                "proxy": {
                    "server": f"http://127.0.0.1:{_proxy_in_background()}",
                    "bypass": "<-loopback>",
                },
                # 프록시를 거치지 않는 WebRTC UDP를 막는다
                "args": ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            },
        },
        "outputDir": str(output),
    }
    config_path = output / f"config-{os.getpid()}.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k.upper() in _KEPT_ENV}
    try:
        return subprocess.call(
            [node, str(cli), "--config", str(config_path), "--no-webmcp", "--ignore-roots"],
            cwd=output,
            env=env,
        )
    finally:
        config_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
