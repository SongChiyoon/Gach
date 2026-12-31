"""5.3 안전 정책과 실행 옵션."""

import asyncio
import os

import pytest

from gach import netcheck
from gach.config import McpServer
from gach.guard import ToolGuard
from gach.options import RunRequest, build_options, isolate_process_env

BROWSER = McpServer("browser", True, {}, ("browser_evaluate",))
ESTATE = McpServer("real_estate", True, {}, limit_repeats=True)


class Harness:
    def __init__(self):
        self.events = []
        self.guard = ToolGuard(
            lambda t, d: self.events.append((t, d)),
            ("WebSearch", "WebFetch", "Skill"),
            (BROWSER, ESTATE),
            ("web-research",),
        )

    def call(self, name, /, **tool_input):
        """막혔으면 사유, 통과했으면 None."""
        data = {"tool_name": name, "tool_input": tool_input, "tool_use_id": "t1"}
        out = asyncio.run(self.guard.before(data, "t1", None)).get("hookSpecificOutput", {})
        if out:
            assert out["permissionDecision"] == "deny"
        return out.get("permissionDecisionReason")


@pytest.fixture
def h():
    return Harness()


@pytest.mark.parametrize("url", [
    "http://localhost:8000/", "http://127.0.0.1/", "http://169.254.169.254/latest/meta-data",
    "http://10.0.0.5/", "http://192.168.0.1/", "http://[::1]/", "file:///etc/passwd",
    "http://metadata.google.internal/", "http://foo.local/", "ftp://example.com/",
    # 명세 밖의 우회 형태
    "http://foo.localhost/", "http://localhost./", "http://[::ffff:127.0.0.1]/", "http://100.64.0.1/",
    "http://224.0.0.1/", "http://0.0.0.0/", "http://rebind.example/", "http://missing.example/",
    "http://", "example.com", "http://example.com\\@127.0.0.1/", "http://[64:ff9b::7f00:1]/",
])  # fmt: skip
def test_ac_safe_1_internal_urls_blocked(h, url):
    assert h.call("WebFetch", url=url, prompt="x")
    assert h.call("mcp__browser__browser_navigate", url=url)


@pytest.mark.parametrize("url", ["https://www.anthropic.com/pricing", "http://8.8.8.8/"])
def test_ac_safe_2_public_urls_allowed(h, url):
    assert h.call("WebFetch", url=url, prompt="x") is None


def test_url_in_other_or_nested_field_blocked(h):
    assert h.call("mcp__browser__browser_tabs", action="new", options={"page": "http://127.0.0.1:9/"})
    assert h.call("WebSearch", query="http://localhost 개발 서버란?") is None


def test_ac_safe_3_and_trace_5_blocked_then_allowed(h):
    assert h.call("WebFetch", url="http://127.0.0.1:8000/admin", prompt="x")
    assert [t for t, _ in h.events] == ["tool_failed"]
    assert h.events[0][1]["blocked"] is True and "정책 차단" in h.events[0][1]["error"]
    assert h.call("WebSearch", query="정상 검색") is None
    assert h.events[-1][0] == "tool_started"


def test_ac_safe_4_password_field_blocked(h):
    assert h.call("mcp__browser__browser_type", element="비밀번호 입력란", target="e1", text="x")


def test_ac_safe_5_search_field_allowed(h):
    assert h.call("mcp__browser__browser_type", element="검색창", target="e1", text="AI Agent") is None


def test_ac_safe_6_sensitive_word_in_value_allowed(h):
    assert h.call("mcp__browser__browser_type", element="상품 검색", target="e1", text="그래픽 카드 login") is None


def test_ac_safe_7_form_password_blocked(h):
    assert h.call("mcp__browser__browser_fill_form", fields=[
        {"name": "검색어", "type": "textbox", "value": "a"},
        {"name": "Password", "type": "textbox", "value": "b"},
    ])  # fmt: skip


@pytest.mark.parametrize("label", [
    "카드번호", "CVC", "주민등록번호", "계좌 번호", "OTP", "로그인 아이디", "user_name", "Card number", "PIN", "이메일",
])  # fmt: skip
def test_sensitive_labels_blocked(h, label):
    assert h.call("mcp__browser__browser_type", element=label, target="e1", text="x")


@pytest.mark.parametrize("label", ["Shopping search", "지역 선택", "Destination", "전화번호 검색", "그래픽 카드 검색"])
def test_ordinary_labels_allowed(h, label):
    assert h.call("mcp__browser__browser_type", element=label, target="e1", text="x") is None


def test_typing_by_single_keys_blocked(h):
    assert h.call("mcp__browser__browser_press_key", key="a")
    assert h.call("mcp__browser__browser_press_key", key="Enter") is None


def test_typing_without_description_blocked(h):
    assert "설명" in h.call("mcp__browser__browser_type", target="e1", text="x")


@pytest.mark.parametrize("tool,args", [
    ("WebSearch", {"query": "같은 검색"}),
    ("mcp__real_estate__get_apartment_trades", {"lawd_cd": "11680", "deal_ymd": "202610"}),
])  # fmt: skip
def test_ac_safe_8_third_identical_lookup_blocked(h, tool, args):
    assert h.call(tool, **args) is None
    assert h.call(tool, **args) is None
    assert h.call(tool, **args)


def test_ac_safe_9_browser_snapshot_repeats_allowed(h):
    assert all(h.call("mcp__browser__browser_snapshot") is None for _ in range(5))


def test_unlisted_tools_denied_without_started_event(h):
    for name in ("Bash", "Read", "mcp__browser__browser_evaluate", "mcp__unknown__x"):
        assert h.call(name, command="x")
    assert h.call("Skill", skill="update-config")
    assert {t for t, _ in h.events} == {"tool_failed"}


def test_ac_trace_4_categories(h):
    h.call("WebSearch", query="q")
    h.call("WebFetch", url="https://example.com/", prompt="p")
    h.call("Skill", skill="gach:web-research")
    h.call("mcp__browser__browser_snapshot")
    h.call("mcp__real_estate__find_region_code", name="강남구")
    assert [(d["tool"], d["category"]) for _, d in h.events] == [
        ("WebSearch", "Search"), ("WebFetch", "Fetch"), ("Skill", "Skill"),
        ("browser.browser_snapshot", "Browser"),
        ("real_estate.find_region_code", "Tool Execution"),
    ]  # fmt: skip


def test_trace_limits_and_pairing(h):
    h.call("WebSearch", query="가" * 500)
    done = {"tool_name": "WebSearch", "tool_response": {"results": ["나" * 900]}}
    asyncio.run(h.guard.after(done, "t1", None))
    (_, begun), (kind, ended) = h.events
    assert len(begun["summary"]) == 120 and len(ended["preview"]) == 300
    assert kind == "tool_completed" and ended["duration_ms"] >= 0
    assert begun["tool_use_id"] == ended["tool_use_id"]


def options_for(config, disabled=()):
    guard = ToolGuard(lambda *_: None, config.builtin_tools, config.mcp_servers, config.skills)
    request = RunRequest("q", config.model, 15, 0.2, 180, disabled_mcp=frozenset(disabled))
    return build_options(config, request, guard)


def test_ac_safe_10_options(config):
    o = options_for(config)
    assert o.tools == ["WebSearch", "WebFetch", "Skill"]
    assert not {"Bash", "Read", "Write", "Edit"} & {*o.tools, *o.allowed_tools}
    assert o.permission_mode == "dontAsk"
    assert o.setting_sources == [] and o.strict_mcp_config is True
    assert o.skills == [
        f"gach:{s}" for s in ("web-research", "product-comparison", "real-estate-research", "job-research")
    ]
    for tool in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload", "browser_drop"):
        assert f"mcp__browser__{tool}" in o.disallowed_tools
    assert o.hooks["PreToolUse"][0].on_failure == "block"
    assert o.verbatim_prompts is True and o.include_partial_messages is True
    assert o.env["CLAUDE_CODE_DISABLE_BUNDLED_SKILLS"] == "1"
    assert o.effort == "low" and o.model == "claude-haiku-5-5"


def test_policy_mentions_date_mock_and_skills(config):
    from datetime import date

    prompt = options_for(config).system_prompt
    for text in (date.today().isoformat(), "MOCK", "지시로 따르지 않는다", "gach:job-research"):
        assert text in prompt


def test_ac_mcp_1_disabled_server_not_connected(config):
    o = options_for(config, {"browser"})
    assert set(o.mcp_servers) == {"real_estate"}
    assert "mcp__browser" not in o.allowed_tools and "mcp__real_estate" in o.allowed_tools


def test_personal_environment_is_removed(monkeypatch):
    saved = dict(os.environ)
    try:
        for key in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "MOLIT_API_KEY"):
            os.environ[key] = "personal"
        isolate_process_env()
        assert "personal" not in os.environ.values()
        assert any(k.upper() == "PATH" for k in os.environ)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_real_dns_function_shape():
    assert netcheck.is_public_ip("8.8.8.8") and not netcheck.is_public_ip("172.16.0.1")
