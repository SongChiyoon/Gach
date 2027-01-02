# Gach

자연어 요청을 받아 웹 검색, 브라우저, 공공데이터 도구로 실제 조사를 하고, 근거와 함께 답하는 개인용 AI 에이전트 서비스다. 개인 PC 한 대에서 돈다.

- 요구사항: [REQUIREMENTS.md](REQUIREMENTS.md)
- 설계와 결정 근거: [docs/DESIGN.md](docs/DESIGN.md)
- 검증 결과와 미충족 항목: [docs/VERIFICATION.md](docs/VERIFICATION.md)
- 구조 분석과 확장 제안(웹 문서): [Muse, 피클 구조 분석과 Gach 확장 제안](https://songchiyoon.github.io/Gach/)
- SDK 튜토리얼(웹 문서): [작은 Gach를 직접 만들어 봅시다](https://songchiyoon.github.io/Gach/sdk-tutorial.html)

## 설치

필요한 것: Windows, [uv](https://docs.astral.sh/uv/), [Node.js](https://nodejs.org/) 20 이상, Google Chrome.
uv와 Node.js는 `.tools\uv`, `.tools\node`에 풀어 두어도 된다. 빠진 것이 있으면 설치 스크립트가 알려 주고 멈춘다.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
```

그다음 `.env`를 채운다. 항목은 [.env.example](.env.example)에 있다.

| 키 | 발급 위치 | 없으면 |
|---|---|---|
| `ANTHROPIC_API_KEY` | [Claude Platform](https://platform.claude.com/settings/keys) | mock 실행만 된다 |
| `MOLIT_API_KEY` | [공공데이터포털](https://www.data.go.kr/)에서 "국토교통부 아파트 매매 실거래가 자료" 활용 신청 | 실거래가가 MOCK 데이터로 나온다 |

두 키는 `.env` 파일에서만 읽는다. 셸 환경변수에 있는 개인 키는 쓰지 않는다. 나머지 설정은 셸 환경변수가 `.env`보다 우선한다.

## 실행

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run.ps1
```

브라우저에서 <http://127.0.0.1:8501>을 연다. Ctrl+C를 누르면 백엔드와 UI가 함께 내려간다. API 문서는 <http://127.0.0.1:8000/docs>에 있다.

데모 화면은 <http://127.0.0.1:8501/demo>다. 기본 화면과 같은 대화와 기능을 쓰고 모양만 다르다. 입력창의 `+`를 누르면 질의 예시와 확인할 점이 나온다. 예시는 입력창에 채워지기만 하고, 보내야 실행되고 과금된다.

LLM을 부르지 않는 무과금 실행:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run.ps1 -Mock
```

mock에서는 프롬프트에 표식을 넣어 상황을 고른다: `[mock:fail]`, `[mock:turns]`, `[mock:budget]`, `[mock:slow]`, `[mock:url http://127.0.0.1/]`. 표시되는 비용은 가상 비용이며 실제 예산과 따로 센다.

서버 없이 명령줄에서 한 번 실행:

```powershell
.\.venv\Scripts\python -m gach ask "서울 강남구 아파트 2026년 10월 실거래가를 정리해줘"
```

옵션은 `python -m gach ask --help`에 있다(`--model`, `--max-turns`, `--max-budget`, `--resume`, `--mock`, `--disable-mcp`).

## 바꾸고 늘리기

모두 설정과 문서만 고치면 된다. 코드는 고치지 않는다. 설정 파일을 바꾼 뒤에는 서비스를 다시 띄운다.

**모델**: [config/agent.json](config/agent.json)의 `models`에 추가한다. 기본 모델은 `.env`의 `AGENT_MODEL`이나 UI에서 바꾼다.

**도구 서버**: [config/mcp_servers.json](config/mcp_servers.json)에 항목을 추가한다.

```json
"my_server": {
  "enabled": true,
  "type": "stdio",
  "command": "${PYTHON}",
  "args": ["${PROJECT_ROOT}/my_server.py"],
  "env": {"MY_KEY": "${env:MY_KEY}"},
  "blocked_tools": ["dangerous_tool"],
  "limit_repeats": true
}
```

원격 서버는 `"type": "http"`와 `"url"`을 쓴다. `limit_repeats`는 같은 입력에 같은 결과가 나오는 조회 도구에만 켠다. `env`에 넣은 값은 엔진 프로세스의 명령행에도 나타난다. 비밀값이면 도구 서버가 `.env`를 직접 읽게 하는 편이 낫다([real_estate.py](gach/tool_servers/real_estate.py) 참고).

**검색 도구 교체**: `builtin_tools`에서 `WebSearch`를 빼고 검색 MCP 서버를 추가한다.

**skill**: `agent/skills/<이름>/SKILL.md`를 만들고 `config/agent.json`의 `skills`에 이름을 넣는다. 에이전트는 `description`을 보고 skill을 고른다.

## 비용

- 기본값은 가장 저렴한 모델, 추론 강도 `low`, 실행당 $0.20, 15 turn, 180초, 프로젝트 누적 $10이다.
- 웹 검색은 토큰 비용과 별도로 횟수만큼 과금된다.
- 실행당 비용 한도는 엄격한 상한이 아니다. 엔진은 LLM 호출이 끝난 뒤 확인하므로 마지막 호출만큼 넘을 수 있다.
- 유예 시간 안에 멈추지 않아 강제로 끝낸 작업과 서비스가 갑자기 꺼진 작업은 비용이 0으로 기록될 수 있다. 정확한 금액은 Claude Platform에서 확인한다.
- 명세에 적힌 이전 구현의 실측은 S1 $0.0066, 실거래가 조회 $0.0049다. 이 구현에서 한 번씩 잰 값은 S1 $0.0189, 실거래가 조회 $0.0043다.

## 테스트

자동 테스트(무과금, 네트워크를 쓰지 않음):

```powershell
.\.venv\Scripts\python -m pytest -q
```

실물 확인(무과금):

| 명령 | 확인하는 것 |
|---|---|
| `.\.venv\Scripts\python scripts\check_engine.py` | 실제 엔진을 로컬 가짜 API에 연결해 도구 실행, 차단, 한도, 중단, 재개 확인 |
| `.\.venv\Scripts\python scripts\check_isolation.py` | 가짜 키로 실제 엔진을 띄워 개인 환경이 섞이지 않는지 확인 |
| `.\.venv\Scripts\python scripts\check_browser.py` | 실제 Chrome에서 내부 주소 접근이 막히는지 확인 |

### 실제 API smoke test (유료)

`.env`에 `ANTHROPIC_API_KEY`를 넣고 `AGENT_MOCK=false`로 둔 뒤 한 건씩 돌린다. `--max-budget`으로 상한을 낮춰 둔다.

```powershell
.\.venv\Scripts\python -m gach ask --max-budget 0.05 "최근 출시된 Claude 모델의 API 가격과 주요 특징을 비교해줘"
```

```powershell
.\.venv\Scripts\python -m gach ask --max-budget 0.05 "서울 강남구 아파트 2026년 10월 전용 84㎡ 근처 실거래가를 정리해줘"
```

첫 번째는 `WebFetch`와 `gach:web-research`가 호출되고 답변에 비교표와 출처 URL이 있어야 한다(AC-AGENT-4). 두 번째는 `gach:real-estate-research`와 실거래가 도구 두 개가 호출되고 답변에 표, 기준일, 출처, LIVE/MOCK 표시가 있어야 한다(AC-AGENT-5).

## 명세와 다르게 한 설계

이유는 [docs/DESIGN.md](docs/DESIGN.md)에 있다.

- UI는 Streamlit이 아니라 빌드 단계 없는 웹 페이지다.
- 브라우저의 내부 주소 차단은 Playwright 옵션이 아니라 필터링 프록시로 한다.
- skill은 프로젝트 설정이 아니라 plugin 폴더로 불러온다.
- 종료 이벤트와 작업 결과를 한 번에 저장한다.
- 재시작으로 끊긴 작업에도 종료 이벤트와 사유 메시지를 남긴다.

구현하지 않은 것은 명세가 제외한 항목(개인 Memory, 예약 작업, 알림, 이메일·캘린더, 다중 사용자, 배포)이다.

## 알아 둘 제한

- **페이지 읽기 도구(`WebFetch`)**: 접속은 엔진이 직접 한다. 실행 전에 주소와 DNS를 검사하지만, 검사와 접속 사이에 DNS 결과가 바뀌는 경우와 같은 host 안의 리다이렉트는 막지 못한다. 브라우저는 프록시가 접속까지 하므로 이 문제가 없다.
- **민감 입력 차단**: 에이전트가 적은 입력란 설명과 선택자의 단어를 본다. 설명이 없으면 막지만, 설명이 사실과 다르면 통과할 수 있다. 구매나 신청 버튼 클릭은 행동 정책으로만 막는다.
- **완전한 sandbox가 아니다**: 네트워크에 공개하거나 외부에 배포하지 않는다.
- **대화 기록**: 엔진은 대화를 `data/engine`에 저장한다. 세션을 삭제해도 이 기록은 남는다. 이 폴더를 지우면 이전 맥락을 잃으며, 그 세션의 다음 요청은 사유와 함께 한 번 실패한 뒤 새 맥락으로 시작한다.
- **실제 LLM으로 검증하지 않은 것**: 대화 재개(AC-SESSION-4), 비용 한도 도달(AC-COST-4), 실행 중 중단(AC-CANCEL-5)은 실제 엔진과 로컬 가짜 API로만 확인했다. 채용 공고 조사(AC-AGENT-6)와 실거래가·매물 비교(AC-AGENT-7)는 미검증이다.
- **답변의 집계**: 아파트 단지별 건수와 최저, 최고가는 도구가 계산해 준다. 그 밖의 집계는 모델이 하므로 틀릴 수 있다. 모델이 도구의 집계를 그대로 옮기는지는 실제 LLM으로 확인하지 않았다.
- **조직 관리 설정**: PC에 Claude Code 관리자 정책이 설치돼 있으면 엔진이 그 정책을 따를 수 있다.
- **CLI**: 누적 예산은 공유하지만, 서버에서 실행 중인 작업과의 동시 실행은 막지 않는다.
- `AGENT_MAX_CONCURRENT`를 늘리면 예산 초과 폭이 그만큼 커진다.
- 설치·실행 스크립트는 Windows용만 있다.
- 실행 중 생기는 데이터는 모두 `data/`에 있다. 서비스를 내리고 이 폴더를 지우면 초기 상태가 된다.
