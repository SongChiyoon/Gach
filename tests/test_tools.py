"""5.4 공공데이터 도구, 브라우저 프록시, 설정 로더, CLI."""

import asyncio
import dataclasses
import json
import re
import subprocess
import sys

import httpx
import pytest
from conftest import PROJECT_ROOT
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from gach import cli, netcheck
from gach.config import ConfigError, load_config, read_skills
from gach.tool_servers import browser, real_estate
from gach.ui_server import create_ui

SAMPLE = """<response><header><resultCode>000</resultCode><resultMsg>OK</resultMsg></header><body><items><item>
<aptNm>표본아파트</aptNm><umdNm>역삼동</umdNm><jibun>1-2</jibun><excluUseAr>84.97</excluUseAr><floor>12</floor>
<dealAmount>  125,000</dealAmount><dealYear>2026</dealYear><dealMonth>10</dealMonth><dealDay>7</dealDay>
<buildYear>2005</buildYear><dealingGbn>중개거래</dealingGbn><cdealType> </cdealType></item></items>
<totalCount>1</totalCount></body></response>"""


def trades(**kwargs):
    return asyncio.run(real_estate.get_apartment_trades("11680", "202610", **kwargs))


def test_ac_re_1_mock_filtered():
    result = trades(min_area=80, max_area=90)
    assert result["data_source"] == "MOCK" and "MOCK" in result["notice"]
    assert result["count"] == len(result["trades"]) > 0 and result["price_unit"] == "만원"
    assert all("(MOCK)" in t["apt_name"] and 80 <= t["exclusive_area_m2"] <= 90 for t in result["trades"])
    dates = [t["deal_date"] for t in result["trades"]]
    assert dates == sorted(dates, reverse=True)


def test_ac_re_2_sample_xml():
    (trade,), total = real_estate.parse_response(SAMPLE)
    assert total == 1 and trade["price_manwon"] == 125000 and trade["deal_date"] == "2026-10-07"
    assert trade["exclusive_area_m2"] == 84.97 and trade["cancelled"] is False
    assert real_estate.parse_response(SAMPLE.replace("<cdealType> ", "<cdealType>O"))[0][0]["cancelled"]


@pytest.mark.parametrize("name,expected", [
    ("서울 강남구", {"강남구": "11680"}), ("강남", {"강남구": "11680"}), ("서울특별시 강남구 역삼동", {"강남구": "11680"}),
    ("서울강남구", {"강남구": "11680"}), ("구로구", {"구로구": "11530"}),
    ("동구", {}), ("부산 중구", {}), ("부산광역시 강서구", {}), ("수원시", {}), ("", {}),
])  # fmt: skip
def test_ac_re_3_region_codes(name, expected):
    assert real_estate.match_regions(name) == expected


def test_region_coverage():
    assert len(real_estate.match_regions("서울")) == 25
    assert "서울 25개 구" in real_estate.find_region_code("부산")["coverage"]


@pytest.mark.parametrize("body", [
    "<response><header><resultCode>22</resultCode><resultMsg>LIMITED</resultMsg></header></response>",
    "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg><returnAuthMsg>LIMITED</returnAuthMsg>"
    "<returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>",
])  # fmt: skip
def test_ac_re_5_api_error_fails(body):
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, text=body))
    with pytest.raises(ToolError, match="22.*LIMITED"):
        asyncio.run(real_estate.fetch_trades("key", "11680", "202610", transport))


def test_ac_re_6_mock_is_reproducible():
    assert trades() == trades()


def test_live_fetch_pages_and_key_encoding():
    seen = []

    def reply(request):
        seen.append((request.url.params["serviceKey"], request.url.params["pageNo"]))
        return httpx.Response(200, text=SAMPLE.replace("<totalCount>1", "<totalCount>2"))

    items, complete = asyncio.run(
        real_estate.fetch_trades("a%2Bb%3D", "11680", "202610", httpx.MockTransport(reply))
    )
    assert seen == [("a+b=", "1"), ("a+b=", "2")] and len(items) == 2 and complete


def test_connection_error_hides_key():
    def fail(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    with pytest.raises(ToolError) as e:
        asyncio.run(real_estate.fetch_trades("SECRETKEY", "11680", "202610", httpx.MockTransport(fail)))
    assert "SECRETKEY" not in str(e.value)


def test_key_not_logged():
    # 서버를 import하면 MCP SDK가 INFO 로그를 켠다. httpx는 INFO에서 인증키가 든 주소 전체를 찍는다.
    code = (
        "import asyncio, httpx\n"
        "from gach.tool_servers import real_estate as r\n"
        f"t = httpx.MockTransport(lambda _r: httpx.Response(200, text={SAMPLE!r}))\n"
        "print(len(asyncio.run(r.fetch_trades('SECRETKEY', '11680', '202610', t))[0]))\n"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
    assert run.returncode == 0 and run.stdout.strip() == b"1"
    assert b"SECRETKEY" not in run.stdout + run.stderr


def test_filters_and_validation():
    assert trades(apt_name="가상 파크")["count"] > 0 and trades(apt_name="없는단지")["count"] == 0
    for code, month in (("1168", "202610"), ("11680", "202613"), ("11680", "2026-10")):
        with pytest.raises(ToolError):
            asyncio.run(real_estate.get_apartment_trades(code, month))


def test_truncation_is_reported(monkeypatch):
    monkeypatch.setattr(real_estate, "MAX_TRADES", 2)
    result = trades()
    assert len(result["trades"]) == 2 < result["count"] and result["truncated"] and result["truncation_note"]


def trade(name, price, *, dong="가동", year=2000, area=84.9, cancelled=False):
    return {
        "apt_name": name, "legal_dong": dong, "jibun": "1", "exclusive_area_m2": area, "floor": 1,
        "price_manwon": price, "deal_date": "2026-10-01", "build_year": year, "deal_type": "중개거래",
        "cancelled": cancelled,
    }  # fmt: skip


def test_summary_counts_and_price_range():
    rows = real_estate.summarize(
        [trade("나", 500)]
        + [trade("가", p, area=a) for p, a in ((300, 84.9), (100, 80.1), (None, 84.9), (200, 87.5))]
        + [trade("가", 1, cancelled=True), trade("해제만", 9, cancelled=True)]
        + [trade("나", 700, dong="나동"), trade("나", 900, year=2020)]
    )
    assert rows[0] == {
        "apt_name": "가", "legal_dong": "가동", "build_year": 2000, "count": 4,
        "min_price_manwon": 100, "max_price_manwon": 300, "min_area_m2": 80.1, "max_area_m2": 87.5,
    }  # fmt: skip
    # 이름이 같아도 동이나 건축 연도가 다르면 다른 단지다. 해제 거래만 있는 단지는 나오지 않는다.
    assert sorted((r["apt_name"], r["count"], r["max_price_manwon"]) for r in rows[1:]) == [
        ("나", 1, 500), ("나", 1, 700), ("나", 1, 900),
    ]  # fmt: skip
    assert real_estate.summarize([]) == []
    assert real_estate.summarize([trade("가", None)])[0]["min_price_manwon"] is None


def test_summary_covers_truncated_trades(monkeypatch):
    full = trades()
    assert sum(r["count"] for r in full["by_complex"]) == full["count"] - full["cancelled_count"]
    assert full["complex_count"] == len(full["by_complex"]) and "by_complex_note" not in full
    monkeypatch.setattr(real_estate, "MAX_TRADES", 2)
    assert trades()["by_complex"] == full["by_complex"]
    monkeypatch.setattr(real_estate, "MAX_COMPLEXES", 1)
    cut = trades()
    assert cut["by_complex"] == full["by_complex"][:1] and cut["by_complex_note"]
    assert cut["complex_count"] == full["complex_count"]


def test_summary_respects_filters():
    result = trades(apt_name="가상파크", min_area=80, max_area=90)
    (row,) = result["by_complex"]
    prices = [t["price_manwon"] for t in result["trades"] if not t["cancelled"]]
    assert (row["count"], row["min_price_manwon"], row["max_price_manwon"]) == (len(prices), min(prices), max(prices))
    assert trades(apt_name="없는단지")["by_complex"] == []


# --- 브라우저 프록시 ---


async def through_proxy(raw):
    server = await browser.start_proxy()
    reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
    writer.write(raw)
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    server.close()
    return data


@pytest.mark.parametrize("raw", [
    b"GET http://127.0.0.1:8000/ HTTP/1.1\r\nHost: x\r\n\r\n",
    b"GET http://169.254.169.254/latest HTTP/1.1\r\nHost: x\r\n\r\n",
    b"CONNECT localhost:443 HTTP/1.1\r\nHost: x\r\n\r\n",
    b"CONNECT rebind.example:443 HTTP/1.1\r\nHost: x\r\n\r\n",
    b"CONNECT [::1]:443 HTTP/1.1\r\nHost: x\r\n\r\n",
])  # fmt: skip
def test_proxy_blocks_internal(raw):
    assert asyncio.run(through_proxy(raw)).startswith(b"HTTP/1.1 403")


def test_proxy_relays_and_connects_to_checked_address(monkeypatch):
    async def go():
        async def upstream(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + head)
            await writer.drain()
            writer.close()

        target = await asyncio.start_server(upstream, "127.0.0.1", 0)
        port = target.sockets[0].getsockname()[1]
        opened = []
        real_open = asyncio.open_connection

        async def redirect(host, p, **kw):
            if p == 80:  # 프록시가 바깥으로 여는 연결
                opened.append(host)
                return await real_open("127.0.0.1", port)
            return await real_open(host, p, **kw)

        monkeypatch.setattr(asyncio, "open_connection", redirect)
        data = await through_proxy(
            b"GET http://ok.example/a?b=1 HTTP/1.1\r\nHost: ok.example\r\nProxy-Connection: keep-alive\r\n\r\n"
        )
        target.close()
        return opened, data

    opened, data = asyncio.run(go())
    assert opened == ["93.184.216.34"]  # 이름이 아니라 검사한 IP로 접속한다
    assert b"GET /a?b=1 HTTP/1.1" in data and b"Connection: close" in data and b"Proxy-" not in data


# --- 설정 ---


def write_servers(root, **server):
    path = root / "config" / "mcp_servers.json"
    path.write_text(json.dumps({"servers": {"extra": server}}), encoding="utf-8")


def test_placeholders(root):
    write_servers(root, command="${PYTHON}", args=["${PROJECT_ROOT}/x.py"], env={"K": "${env:MY_VALUE}"})
    connection = load_config(root, {"MY_VALUE": "v"}).mcp_servers[0].connection
    assert connection["args"] == [f"{root.as_posix()}/x.py"] and connection["env"] == {"K": "v"}
    assert connection["command"].replace("/", "\\").lower() == sys.executable.replace("/", "\\").lower()
    with pytest.raises(ConfigError, match="MY_VALUE"):
        load_config(root, {})


def test_remote_and_disabled_servers(root):
    write_servers(root, type="http", url="https://mcp.example/mcp", enabled=False, headers={"A": "${env:NONE}"})
    server = load_config(root, {}).mcp_servers[0]
    assert server.enabled is False and server.connection["type"] == "http"


def test_defaults_match_spec(root):
    c = load_config(root, {})
    assert (c.model, c.max_turns, c.effort, c.max_budget_usd) == ("claude-haiku-5-5", 15, "low", 0.20)
    assert (c.timeout_seconds, c.project_budget_usd, c.mock, c.max_concurrent) == (180, 10.0, False, 1)
    assert c.backend_url == "http://127.0.0.1:8000"


def test_secrets_only_from_env_file(root):
    assert load_config(root, {"ANTHROPIC_API_KEY": "personal"}).api_key == ""
    (root / ".env").write_text("ANTHROPIC_API_KEY=service\nAGENT_MAX_TURNS=4\n", encoding="utf-8")
    config = load_config(root, {"ANTHROPIC_API_KEY": "personal"})
    assert config.api_key == "service" and config.max_turns == 4
    assert "service" not in repr(config)


@pytest.mark.parametrize("env", [
    {"AGENT_MAX_TURNS": "0"}, {"AGENT_MAX_BUDGET_USD": "nan"}, {"AGENT_TIMEOUT_SECONDS": "abc"}, {"AGENT_EFFORT": "max"},
])  # fmt: skip
def test_invalid_environment(root, env):
    with pytest.raises(ConfigError):
        load_config(root, env)


def test_skill_documents_have_required_sections(config):
    skills = read_skills(config)
    assert len(skills) == 4
    for skill in skills:
        text = (config.plugin_dir / "skills" / skill["name"] / "SKILL.md").read_text(encoding="utf-8")
        for part in ("발동 조건", "작업 절차", "도구 사용 지침", "완료 기준", "실패 처리", "출력 형식", "MOCK"):
            assert f"## {part}" in text or part == "MOCK" and part in text, (skill["name"], part)


def test_adding_a_skill_needs_no_code(root):
    (root / "agent/skills/extra").mkdir()
    (root / "agent/skills/extra/SKILL.md").write_text("---\nname: extra\ndescription: 추가\n---\n", encoding="utf-8")
    path = root / "config" / "agent.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["skills"].append("extra")
    path.write_text(json.dumps(data), encoding="utf-8")
    assert read_skills(load_config(root, {}))[-1] == {"name": "extra", "description": "추가", "exists": True}


# --- CLI ---


def test_cli_mock_run(config, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: config)
    assert cli.main(["ask", "--mock", "--disable-mcp", "browser", "비교해줘"]) == 0
    out = capsys.readouterr().out
    for text in ("도구: WebSearch", "gach:web-research", "real_estate(mock)", "최종 답변", "상태: completed", "엔진 세션 ID: mock-"):
        assert text in out
    assert "browser(mock)" not in out
    assert cli.main(["ask", "--mock", "[mock:turns] q"]) == 1


def test_cli_without_key(root, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda: load_config(root, {}))
    assert cli.main(["ask", "q"]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_netcheck_public():
    assert asyncio.run(netcheck.check_url("https://example.com/")) is None


def test_ui_pages_serve_every_element_app_js_needs(config):
    config = dataclasses.replace(config, root=PROJECT_ROOT)
    client = TestClient(create_ui(config))
    script = client.get("/app.js").text
    needed = set(re.findall(r'\$\("([\w-]+)"\)', script))
    assert "composer" in needed
    for path in ("/", "/demo"):
        page = client.get(path)
        assert page.status_code == 200 and "default-src 'none'" in page.headers["content-security-policy"]
        assert needed <= set(re.findall(r'\bid="([\w-]+)"', page.text)), path
        for asset in re.findall(r'(?:src|href)="(/[\w./-]+)"', page.text):
            if not asset.startswith("/vendor/"):
                assert client.get(asset).status_code == 200, asset
