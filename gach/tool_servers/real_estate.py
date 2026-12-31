"""국토교통부 아파트 매매 실거래가 MCP 서버 (SR-C9, FR-RE, SR-X2).

독립 프로세스로 돈다. 인증키는 --env-file로 받은 파일에서 직접 읽으므로
에이전트 엔진이나 명령행에 드러나지 않는다 (NFR-S7).
"""

from __future__ import annotations

import argparse
import logging
import random
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import unquote

import httpx
from dotenv import dotenv_values
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

API_URL = "https://apis.data.go.kr/1613000/RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade"
SOURCE = "국토교통부 아파트 매매 실거래가 자료(공공데이터포털)"
TIMEOUT_SECONDS = 20
PAGE_SIZE, MAX_PAGES, MAX_TRADES = 1000, 5, 100
MAX_COMPLEXES = 100
MOCK_NOTICE = (
    "MOCK 데이터입니다. MOLIT_API_KEY가 없어 만든 가짜 거래이며 실제 거래가 아닙니다. "
    "답변에서 반드시 MOCK임을 밝히세요."
)
COVERAGE = (
    "이름으로 찾기는 서울 25개 구만 지원합니다. 다른 지역은 법정동 코드 앞 5자리를 "
    "get_apartment_trades의 lawd_cd에 직접 넣어 조회하세요."
)
SEOUL = {
    "종로구": "11110", "중구": "11140", "용산구": "11170", "성동구": "11200", "광진구": "11215",
    "동대문구": "11230", "중랑구": "11260", "성북구": "11290", "강북구": "11305", "도봉구": "11320",
    "노원구": "11350", "은평구": "11380", "서대문구": "11410", "마포구": "11440", "양천구": "11470",
    "강서구": "11500", "구로구": "11530", "금천구": "11545", "영등포구": "11560", "동작구": "11590",
    "관악구": "11620", "서초구": "11650", "강남구": "11680", "송파구": "11710", "강동구": "11740",
}  # fmt: skip
_OTHER_REGION = re.compile(
    r"^(부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|충청|전북|전남|전라|경북|경남|경상|제주)"
    r"|.+(시|도|군)$"
)

server = MCPServer("real_estate")
# httpx는 INFO에서 요청 주소를 통째로 남긴다. 주소에 인증키가 들어 있어 끈다 (NFR-S1)
logging.getLogger("httpx").setLevel(logging.WARNING)
_api_key = ""


def match_regions(name: str) -> dict[str, str]:
    """정확한 구 이름만 일치시킨다. "동구"가 강동구, 성동구에 걸리지 않는다."""
    rest = re.sub(r"^\s*서울(특별시|시)?\s*", "", name)
    words = rest.split()
    if not words:
        return dict(SEOUL) if name.strip() else {}
    if _OTHER_REGION.match(words[0]) and words[0] not in SEOUL:
        return {}
    return {
        gu: SEOUL[gu] for word in words for gu in (word, f"{word}구") if gu in SEOUL
    }


@server.tool()
def find_region_code(name: str) -> dict[str, Any]:
    """지역 이름(예: "서울 강남구")으로 실거래 조회에 쓰는 5자리 지역 코드를 찾는다."""
    return {"regions": match_regions(name), "coverage": COVERAGE}


@server.tool()
async def get_apartment_trades(
    lawd_cd: str,
    deal_ymd: str,
    apt_name: str | None = None,
    min_area: float | None = None,
    max_area: float | None = None,
) -> dict[str, Any]:
    """국토교통부 아파트 매매 실거래가를 한 지역, 한 달 단위로 조회한다.

    단지별 건수와 최저, 최고 가격은 응답의 by_complex에 계산돼 있다. 해제 거래는 뺀 값이다.
    trades를 직접 세지 말고 이 값을 그대로 쓴다.

    응답의 data_source가 MOCK이면 가짜 데이터다. 사용자에게 답할 때 반드시 MOCK임을 밝혀야 한다.

    Args:
        lawd_cd: 5자리 지역 코드. find_region_code로 찾는다.
        deal_ymd: 계약 연월 YYYYMM.
        apt_name: 단지명 일부. 공백은 무시한다.
        min_area: 전용면적 하한(㎡, 이상).
        max_area: 전용면적 상한(㎡, 이하).
    """
    if not re.fullmatch(r"[0-9]{5}", lawd_cd):
        raise ToolError(f"지역 코드는 숫자 5자리여야 합니다: {lawd_cd}")
    if not re.fullmatch(r"(19|20)[0-9]{2}(0[1-9]|1[0-2])", deal_ymd):
        raise ToolError(f"계약 연월은 YYYYMM 형식이어야 합니다: {deal_ymd}")
    if min_area is not None and max_area is not None and min_area > max_area:
        raise ToolError("면적 하한이 상한보다 큽니다.")

    if _api_key:
        trades, complete = await fetch_trades(_api_key, lawd_cd, deal_ymd)
    else:
        trades, complete = mock_trades(lawd_cd, deal_ymd), True

    wanted = "".join((apt_name or "").split())
    trades = [
        t
        for t in trades
        if wanted in "".join(t["apt_name"].split())
        and (min_area is None or t["exclusive_area_m2"] >= min_area)
        and (max_area is None or t["exclusive_area_m2"] <= max_area)
    ]
    trades.sort(key=lambda t: t["deal_date"], reverse=True)
    summary = summarize(trades)
    result: dict[str, Any] = {
        "data_source": "LIVE" if _api_key else "MOCK",
        "source": SOURCE if _api_key else f"{SOURCE} 형식을 본뜬 MOCK 데이터",
        "lawd_cd": lawd_cd,
        "deal_ymd": deal_ymd,
        "count": len(trades),
        "cancelled_count": sum(t["cancelled"] for t in trades),
        "price_unit": "만원",
        "complex_count": len(summary),
        "by_complex": summary[:MAX_COMPLEXES],
        "trades": trades[:MAX_TRADES],
        "truncated": not complete or len(trades) > MAX_TRADES,
    }
    if len(trades) > MAX_TRADES:
        result["truncation_note"] = (
            f"{len(trades)}건 중 최근 {MAX_TRADES}건만 trades에 담았습니다. "
            "by_complex는 전체로 계산했습니다. 거래가 더 필요하면 단지명이나 면적으로 좁혀 다시 조회하세요."
        )
    elif not complete:
        result["truncation_note"] = f"원본이 많아 처음 {PAGE_SIZE * MAX_PAGES}건 안에서만 찾았습니다."
    if len(summary) > MAX_COMPLEXES:
        result["by_complex_note"] = (
            f"단지 {len(summary)}곳 중 거래가 많은 {MAX_COMPLEXES}곳만 by_complex에 담았습니다."
        )
    if not _api_key:
        result["notice"] = MOCK_NOTICE
    return result


def summarize(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """단지별 건수와 가격 범위. 해제 거래는 뺀다. 거래가 많은 단지부터 나온다.

    이름이 같은 다른 단지를 섞지 않도록 법정동과 건축 연도까지 같아야 한 단지로 본다.
    """
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for t in trades:
        if not t["cancelled"]:
            groups.setdefault((t["apt_name"], t["legal_dong"], t["build_year"]), []).append(t)
    rows = []
    for (name, dong, year), items in groups.items():
        prices = [t["price_manwon"] for t in items if t["price_manwon"] is not None]
        areas = [t["exclusive_area_m2"] for t in items]
        rows.append(
            {
                "apt_name": name,
                "legal_dong": dong,
                "build_year": year,
                "count": len(items),
                "min_price_manwon": min(prices, default=None),
                "max_price_manwon": max(prices, default=None),
                "min_area_m2": min(areas),
                "max_area_m2": max(areas),
            }
        )
    rows.sort(key=lambda r: (-r["count"], r["apt_name"], r["legal_dong"]))
    return rows


async def fetch_trades(
    key: str, lawd_cd: str, deal_ymd: str, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """(거래 목록, 전부 가져왔는가)"""
    trades: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, transport=transport) as client:
        for page in range(1, MAX_PAGES + 1):
            params = {
                # 포털은 인코딩된 키와 디코딩된 키를 함께 준다. 어느 쪽이든 한 번만 인코딩되게 한다.
                "serviceKey": unquote(key),
                "LAWD_CD": lawd_cd,
                "DEAL_YMD": deal_ymd,
                "pageNo": page,
                "numOfRows": PAGE_SIZE,
            }
            try:
                response = await client.get(API_URL, params=params)
            except httpx.HTTPError as e:
                # 예외 메시지에는 인증키가 든 주소가 들어갈 수 있어 종류만 알린다
                raise ToolError(f"실거래가 API에 연결하지 못했습니다: {type(e).__name__}") from None
            items, total = parse_response(response.text, response.status_code)
            trades += items
            if not items or len(trades) >= total:
                return trades, True
    return trades, False


def parse_response(text: str, status: int = 200) -> tuple[list[dict[str, Any]], int]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise ToolError(f"실거래가 API가 XML이 아닌 응답을 보냈습니다: HTTP {status} {text[:200]}") from None
    code = _text(root, ".//resultCode") or _text(root, ".//returnReasonCode")
    if code not in ("00", "000"):
        message = (
            _text(root, ".//resultMsg") or _text(root, ".//returnAuthMsg") or _text(root, ".//errMsg")
        )
        raise ToolError(f"실거래가 API 오류: 코드 {code or '없음'}, 메시지 {message or '없음'} (HTTP {status})")
    items = [_trade(item) for item in root.iter("item")]
    total = _text(root, ".//totalCount")
    return items, int(total) if total.isdecimal() else len(items)


def _text(node: ET.Element, path: str) -> str:
    return (node.findtext(path) or "").strip()


def _trade(item: ET.Element) -> dict[str, Any]:
    year, month, day = (_text(item, k) for k in ("dealYear", "dealMonth", "dealDay"))
    return {
        "apt_name": _text(item, "aptNm"),
        "legal_dong": _text(item, "umdNm"),
        "jibun": _text(item, "jibun"),
        "exclusive_area_m2": float(_text(item, "excluUseAr") or 0),
        "floor": _int(_text(item, "floor")),
        "price_manwon": _int(_text(item, "dealAmount")),
        "deal_date": f"{year}-{month:0>2}-{day:0>2}",
        "build_year": _int(_text(item, "buildYear")),
        "deal_type": _text(item, "dealingGbn"),
        "cancelled": bool(_text(item, "cdealType")),
    }


def _int(text: str) -> int | None:
    digits = re.sub(r"[,\s]", "", text)
    return int(digits) if re.fullmatch(r"-?\d+", digits) else None


def mock_trades(lawd_cd: str, deal_ymd: str) -> list[dict[str, Any]]:
    """같은 지역과 연월에는 항상 같은 가짜 거래를 만든다."""
    rng = random.Random(f"{lawd_cd}-{deal_ymd}")
    trades = []
    for name in ("가상파크", "예시마을", "샘플하이츠", "모의자이언트"):
        for area in (59.92, 84.97, 114.85):
            for _ in range(rng.randint(1, 3)):
                trades.append(
                    {
                        "apt_name": f"{name}(MOCK)",
                        "legal_dong": "가상동(MOCK)",
                        "jibun": str(rng.randint(1, 999)),
                        "exclusive_area_m2": area,
                        "floor": rng.randint(1, 30),
                        "price_manwon": int(area * rng.randint(1200, 2500) / 100) * 100,
                        "deal_date": f"{deal_ymd[:4]}-{deal_ymd[4:]}-{rng.randint(1, 28):02d}",
                        "build_year": rng.randint(1990, 2022),
                        "deal_type": rng.choice(["중개거래", "직거래"]),
                        "cancelled": rng.random() < 0.05,
                    }
                )
    return trades


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file")
    env_file = parser.parse_args().env_file
    _api_key = ((dotenv_values(env_file).get("MOLIT_API_KEY") if env_file else "") or "").strip()
    server.run()
