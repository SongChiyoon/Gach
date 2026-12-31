"""가짜 API 키로 실제 엔진을 띄워 격리를 확인한다 (AC-SAFE-11). 인증이 거부되므로 비용은 0이다.

사용: python scripts/check_isolation.py
"""

import asyncio
import dataclasses
import os
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gach.config import load_config  # noqa: E402
from gach.options import RunRequest  # noqa: E402
from gach.runner import RESUME_LOST, StopSignal, run_task  # noqa: E402


async def run(config, resume=None):
    events = []
    request = RunRequest("안녕", config.model, 2, 0.01, 60, resume=resume)
    await run_task(config, request, lambda t, d: events.append((t, d)), StopSignal())
    return events


async def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    # 셸에 개인 인증이 있는 상황을 흉내 낸다
    os.environ["ANTHROPIC_AUTH_TOKEN"] = "personal-token-must-not-be-used"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        config = dataclasses.replace(load_config(), mock=False, api_key="sk-ant-invalid-key-for-test", data_dir=Path(folder))
        events = await run(config)
        planning = next((d for _, d in events if d.get("stage") == "Planning"), {})
        final_type, final = events[-1]
        for key in ("tools", "skills", "mcp_servers"):
            print(f"{key}: {planning.get(key)}")
        print("종료:", final_type, "|", final["reason"], "| 비용", final["cost_usd"])
        lost = (await run(config, resume=str(uuid.uuid4())))[-1][1]
        print("없는 대화 재개:", lost["reason"])

    builtin = {t for t in planning.get("tools", []) if not t.startswith("mcp__")}
    checks = {
        "내장 도구가 설정과 같다": builtin == set(config.builtin_tools),
        "skill이 등록한 것과 같다": set(planning.get("skills", [])) == {f"gach:{s}" for s in config.skills},
        "도구 서버가 설정과 같다": {s["name"] for s in planning.get("mcp_servers", [])} == {s.name for s in config.mcp_servers},
        "막은 브라우저 도구가 보이지 않는다": not any(t.endswith("browser_evaluate") for t in planning.get("tools", [])),
        "인증 오류로 끝난다": final_type == "task_failed" and final["cost_usd"] == 0,
        "없는 대화 재개를 알린다": lost["reason"] == RESUME_LOST,
    }
    for name, ok in checks.items():
        print("OK  " if ok else "FAIL", name)
    return 0 if all(checks.values()) else 1


sys.exit(asyncio.run(main()))
