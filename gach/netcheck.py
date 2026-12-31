"""주소가 공인 인터넷을 가리키는지 확인한다. 도구 입력 검사와 브라우저 프록시가 함께 쓴다."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal")
_INTERNAL_HOSTS = {"localhost", "metadata", "instance-data", "local", "internal"}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # IPv4를 품은 IPv6 주소는 안쪽 IPv4로 판단한다
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public_ip(str(inner))
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def public_addresses(host: str) -> list[str]:
    """host의 IP 목록. 하나라도 공인 IP가 아니면 ValueError(차단 사유)."""
    host = host.strip("[]").rstrip(".").lower()
    if not host:
        raise ValueError("주소에 host가 없습니다.")
    if host in _INTERNAL_HOSTS or host.endswith(_INTERNAL_SUFFIXES):
        raise ValueError(f"내부 주소에는 접근할 수 없습니다: {host}")
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await asyncio.wait_for(resolve(host), 10)
        except (OSError, UnicodeError, asyncio.TimeoutError):
            raise ValueError(f"주소를 확인할 수 없습니다(DNS 조회 실패): {host}") from None
    if not addresses or not all(is_public_ip(a) for a in addresses):
        raise ValueError(f"내부 주소에는 접근할 수 없습니다: {host}")
    return addresses


async def check_url(url: str) -> str | None:
    """막아야 하면 사유를, 괜찮으면 None을 돌려준다."""
    url = url.strip()
    # 프로그램마다 다르게 해석하는 문자는 검사를 속이는 데 쓰일 수 있다
    if re.search(r"[\s\\\x00-\x1f]", url):
        return "주소에 허용되지 않는 문자가 있습니다."
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return "주소 형식이 잘못됐습니다."
    if parts.scheme.lower() not in ("http", "https"):
        return f"http, https 주소만 쓸 수 있습니다: {parts.scheme or '(scheme 없음)'}"
    try:
        await public_addresses(host or "")
    except ValueError as e:
        return str(e)
    return None
