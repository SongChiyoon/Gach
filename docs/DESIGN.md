# 설계 문서

기준 문서는 [REQUIREMENTS.md](../REQUIREMENTS.md)다. 이 문서는 그 요구를 어떻게 구현하기로 했는지와 이유를 적는다.
검증 결과는 [VERIFICATION.md](VERIFICATION.md)에 있다.

## 1. 요구사항 분석: 모호하거나 충돌하는 사항

명세 6장(Q1~Q14)은 모두 "기본 가정"대로 진행했다. 아래는 그 밖에 읽으면서 찾은 것이다.

| # | 모호하거나 충돌하는 점 | 결정 |
|---|---|---|
| A1 | FR-MOCK-1은 "비용이 0"인데 AC-AGENT-1은 mock에서 "비용 > 0", AC-COST-2는 $0.05 기록을 요구한다 | 실제 과금은 0이고, 엔진이 **가상 비용**을 보고한다. 원장에 mock 여부를 함께 적어 현재 모드의 비용만 합산한다. mock으로 쓴 가상 비용이 실제 예산을 깎지 않는다 |
| A2 | 3.2는 종료 이벤트(8) 뒤에 결과를 저장(9)한다. UI가 종료 이벤트를 받고 바로 조회하면 답변이 아직 없을 수 있다 | 작업 결과, 비용, 메시지, 엔진 세션 ID, 종료 이벤트를 **한 트랜잭션**으로 쓴다 |
| A3 | NFR-S7은 공공데이터 키를 도구 서버에만 주라고 한다. MCP 설정의 `env`로 넘기면 엔진 프로세스의 명령행에 키가 드러난다 | 도구 서버가 `.env`에서 직접 읽는다. 설정의 환경변수 치환 기능(FR-MCP-2)은 그대로 제공한다 |
| A4 | FR-SAFE-4는 "이 서비스의 환경 설정에 넣은 키만" 쓰라고 한다. 셸의 `ANTHROPIC_API_KEY`는 개인 인증일 수 있다 | 비밀값은 `.env` 파일에서만 읽는다. 비밀이 아닌 설정은 셸 환경변수가 `.env`보다 우선한다 |
| A5 | 허용 목록에 없는 도구도 엔진의 PreToolUse hook은 먼저 불린다. 그대로 두면 실행되지 않을 도구의 `tool_started`가 남는다 | hook이 허용 목록도 직접 검사해 차단으로 기록한다 |
| A6 | 서비스 종료로 멈춘 작업의 상태가 정의되지 않았다 | 사용자가 중단한 것이 아니므로 `failed`, 사유 "서버 종료로 실행을 중단했습니다." |
| A7 | 중단 때 실행 중이던 도구는 완료도 실패도 보고되지 않아 시작 이벤트의 짝이 없다(SR-EV-2) | 작업이 끝날 때 `tool_failed`로 닫고 사유에 작업 종료 때문임을 적는다 |
| A8 | CLI가 "같은 한도"를 쓴다(FR-CLI-2). 프로젝트 누적 예산도 포함되는가 | 포함한다. CLI도 같은 원장을 확인하고 기록한다. 세션과 메시지는 만들지 않는다 |
| A9 | FR-MODEL-1의 모델 ID `claude-sonnet-5-5`는 최신 Sonnet이 아니다 | 명세대로 둔다. 바꾸려면 `config/agent.json`만 고친다 |
| A10 | FR-RE-2는 `notice`를 MOCK일 때만 둔다. Q6은 잘림을 알리라고 권한다 | 잘림은 별도 필드 `truncated`, `truncation_note`로 알린다 |
| A11 | 입력란 설명 없이 입력 도구를 부르면 민감 여부를 판단할 수 없다(7장 L7) | 차단하고, 설명을 넣어 다시 부르라고 에이전트에게 알려 준다 |

## 2. 기술 스택

| 영역 | 선택 | 근거 |
|---|---|---|
| 언어 | Python 3.12 | 실행 엔진 SDK와 MCP SDK를 모두 공식 지원한다 |
| 실행 엔진 | Claude Agent SDK 0.2.205 | SR-X1이 요구하는 기능(허용 목록, `dontAsk`, hook, skill, 재개, 중단, turn·비용 한도)을 모두 제공한다 |
| 백엔드 | FastAPI + uvicorn | 비동기 실행과 SSE를 한 이벤트 루프에서 처리한다. OpenAPI가 따라온다 |
| 저장소 | SQLite(표준 라이브러리, WAL) | P4. 별도 서버가 없다 |
| UI | 빌드 단계 없는 HTML/CSS/JS | 브라우저의 `EventSource`가 재연결과 `Last-Event-ID`를 표준으로 처리한다. 프레임워크가 필요한 규모가 아니다 |
| 답변 렌더링 | marked + DOMPurify(npm 고정) | 웹에서 온 텍스트가 섞이므로 살균이 필요하다 |
| 브라우저 도구 | `@playwright/mcp` 0.0.88 + 설치된 Chrome | SR-X3 |
| 버전 고정 | `uv.lock`, `package-lock.json` | SR-E3 |

## 3. 컴포넌트와 인터페이스

```
 브라우저(UI) ──HTTP/SSE──▶ api.py ──▶ manager.py ──▶ runner.py ──▶ 엔진 클라이언트
   ▲ 정적 파일                 │            │             │            ├ ClaudeSDKClient (실제)
 ui_server.py                 └── store.py ◀┘             │            └ MockEngine (mock)
                                  (SQLite)        options.py + guard.py
 cli.py ───────────────────────────────────────▶ runner.py      │ stdio
                                                      tool_servers/real_estate.py
                                                      tool_servers/browser.py ─▶ Playwright MCP
```

| 명세 | 파일 | 책임과 주요 인터페이스 |
|---|---|---|
| SR-C1 | `ui/`, `gach/ui_server.py` | 화면. 백엔드 API만 부른다. 백엔드가 꺼져도 열리도록 별도 프로세스가 정적 파일을 준다 |
| SR-C2 | `gach/api.py` | `create_app(config, engine_factory, …)`. HTTP 규격, 입력 검증, SSE |
| SR-C3 | `gach/manager.py` | `start(session_id, prompt, model)`, `cancel(task_id)`, `shutdown()`. 실행 전 검사와 백그라운드 실행 |
| SR-C4, C12 | `gach/runner.py` | `run_task(request, emit, cancel, …)`. 엔진 호출 1회, 메시지 → 이벤트, 종료 상태 결정. 엔진은 `engine_factory(options)`로 주입받는다 |
| SR-C5 | `gach/options.py` | `build_options(config, request, guard)` → `ClaudeAgentOptions`. 행동 정책 포함 |
| SR-C6 | `gach/guard.py` | `ToolGuard`: PreToolUse / PostToolUse / PostToolUseFailure hook. 검사와 도구 이벤트 |
| SR-C7 | `gach/store.py` | `Store`: SQL이 있는 유일한 곳(NFR-X4) |
| SR-C8 | `gach/config.py` | `load_config(root)`: `.env`, `config/*.json`, 자리표시자 |
| SR-C9 | `gach/tool_servers/real_estate.py` | 실거래가 MCP 서버 |
| — | `gach/tool_servers/browser.py` | 필터링 프록시를 띄우고 그 뒤에서 Playwright MCP를 실행 |
| SR-C10 | `gach/cli.py` | `python -m gach ask "…"` |
| SR-C11 | `gach/mock_engine.py` | 실제 SDK 메시지 타입을 내고 실제 hook을 부르는 가짜 엔진 |

엔진 클라이언트 인터페이스(실제와 mock이 공유): `connect()`, `query(prompt)`, `receive_response()`, `interrupt()`, `disconnect()`.

이벤트 기록 인터페이스: `emit(type, data)`. 실행기는 어디에 저장되는지 모른다. 관리자는 저장소에, CLI는 터미널에 연결한다.
종료 이벤트는 실행기가 마지막에 정확히 한 번 낸다.

## 4. 주요 설계 결정

**D1. 엔진 환경을 비우고 시작한다.** SDK는 부모 프로세스의 환경변수를 엔진에 그대로 물려준다. `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_USE_BEDROCK` 같은 값이 섞이면 개인 인증이 쓰인다. 실행 직전에 `ANTHROPIC_*`, `CLAUDE*`, 클라우드 인증 변수 등을 프로세스 환경에서 지우고, API 키와 전용 `CLAUDE_CONFIG_DIR`만 넣는다.

**D2. skill은 plugin으로 불러온다.** 프로젝트 설정(`setting_sources=["project"]`)으로 skill을 읽으면 저장소의 `CLAUDE.md`와 `.claude/settings.json`까지 에이전트에 들어간다. `setting_sources=[]`로 파일 설정을 모두 끄고, 공식 로딩 방식 중 하나인 plugin 폴더(`agent/`)로 skill만 붙인다. 엔진의 작업 폴더는 비어 있는 `data/workspace`다.

엔진 기본 skill은 `skills` 옵션만으로 숨지 않았다(실제 엔진으로 확인). `CLAUDE_CODE_DISABLE_BUNDLED_SKILLS`와 `skillOverrides` 설정으로 끈다.

**D3. 브라우저 차단은 프록시로 한다.** Playwright의 `--blocked-origins`는 "보안 경계가 아니며 리다이렉트에 적용되지 않는다"고 문서에 적혀 있다. 그래서 브라우저의 모든 트래픽을 로컬 필터링 프록시로 보낸다. 프록시는 DNS를 직접 조회해 공인 IP인지 확인하고 **확인한 그 IP로** 접속한다. 리다이렉트, 페이지 안 리소스, DNS 재바인딩이 같은 지점에서 막힌다. 프록시를 우회하는 WebRTC UDP도 끈다. 프록시는 브라우저 도구 서버 프로세스 안에 있어 에이전트 핵심 코드는 이를 모른다.

**D4. 프롬프트를 글자 그대로 전달한다.** 엔진은 기본적으로 프롬프트의 `@경로`를 파일 내용으로 바꾸고 `/명령`을 실행한다. NFR-S2에 어긋나므로 `verbatim_prompts`를 켠다. 이 옵션은 첫 턴의 skill 목록 첨부도 끄므로, 등록한 skill의 이름과 설명을 행동 정책에 직접 넣는다.

**D5. 검사는 닫힌 쪽으로 실패한다.** hook이 예외를 내면 그 도구 호출을 막는다(`on_failure="block"`). DNS를 조회하지 못한 주소도 막는다.

**D6. 비용 원장을 작업 기록과 분리한다.** 세션을 삭제해도 원장은 남는다(FR-COST-7).

**D7. SSE는 저장소에서 읽고, 신호로 깨운다.** 이벤트는 항상 저장소를 거친다(SR-F1). 새 이벤트가 저장되면 메모리 신호로 스트림을 깨우므로 주기적 조회가 없다. 1초간 신호가 없으면 keep-alive를 보낸다.

**D8. mock 시나리오는 명시적 표식으로 고른다.** `[mock:slow]`처럼 적는다. 일반 질의의 단어에 우연히 걸리지 않는다(7장 L11).

**D9. 재개에 실패하면 알리고 세션의 엔진 ID를 비운다.** 그러지 않으면 엔진 기록이 지워진 세션은 영원히 실패한다. 다음 요청부터 새 맥락으로 시작한다.

**D10. 로컬 웹 공격을 막는다.** 인증이 없는 loopback 서비스는 다른 웹 페이지가 호출할 수 있다. Host 헤더와 Origin을 검사한다.

**D11. 포트를 먼저 잡고 앱을 시작한다.** uvicorn은 반대 순서다. 실수로 두 번 띄우면 두 번째 프로세스의 재시작 정리가 첫 번째의 실행 중 작업을 실패로 바꾼다.

**D12. 답변의 외부 이미지를 표시하지 않는다.** 웹에서 온 지시문이 답변에 이미지 주소를 넣으면, 화면에 그리는 것만으로 정보가 밖으로 나갈 수 있다.

**D13. 단지별 집계는 모델이 아니라 도구가 계산한다.** 실제 실행에서 모델이 거래 8건을 6건으로 셌다. 실거래 조회 응답에 `by_complex`(건수, 최저가, 최고가, 면적 범위), `complex_count`, `cancelled_count`를 더했다. FR-RE-2의 필드는 그대로 둔다. 해제 거래는 빼고, 거래 목록이 잘려도 가져온 전체로 계산한다. 이름, 법정동, 건축 연도가 같으면 한 단지로 본다. 지번으로 나누면 필지가 여럿인 단지가 쪼개지기 때문이다. 단지 수에도 상한(100곳)을 둔다(FR-RE-3).

**D14. 데모 화면은 표시 방법만 바꾼다.** `/demo`(`ui/demo.*`)는 Meta Muse와 피클 앱의 구성(가운데 캐릭터, 말풍선과 작업 카드, 알약형 입력창, 할 일 제안 목록)을 참고했다. 로고, 캐릭터, 이미지는 가져오지 않고 새로 그렸다. 통신과 스트리밍은 `app.js`를 함께 쓰며, `window.GACH_SKIN`으로 작업 과정 표시와 예시만 바꿔 끼운다. FR-UI를 검증한 기본 화면은 그대로 둔다. 예시 버튼이 바로 실행되는 기본 화면(FR-UI-9)과 달리, 데모에서는 뜻하지 않은 과금을 피하려고 입력창에 채우기만 한다.

## 5. 구현 계획

1. 설정 로더, 저장소
2. 도구 검사, 실행 옵션, 실행기, mock 엔진
3. 작업 관리자, HTTP API, CLI
4. 실거래가 서버, 브라우저 서버
5. skill 4종, UI, 설치·실행 스크립트
6. `M` 자동 테스트, `U` 화면 확인, 비용 0인 `L` 확인
7. 충족 여부 정리
