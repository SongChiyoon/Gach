# Gach 개발 메모 (코딩 에이전트용)

기준 문서는 `REQUIREMENTS.md`, 설계와 결정 근거는 `docs/DESIGN.md`다.

## 명령 (PowerShell, 프로젝트 폴더에서)

- 설치: `powershell -ExecutionPolicy Bypass -File scripts\setup.ps1`
- 실행: `powershell -ExecutionPolicy Bypass -File scripts\run.ps1` (무과금은 `-Mock`)
- 자동 테스트(무과금): `.\.venv\Scripts\python -m pytest -q`
- 실물 확인(무과금):
  - `.\.venv\Scripts\python scripts\check_engine.py`: 실제 엔진 + 로컬 가짜 API
  - `.\.venv\Scripts\python scripts\check_isolation.py`: 개인 환경 격리
  - `.\.venv\Scripts\python scripts\check_browser.py`: 브라우저의 내부 주소 차단

유료 실행(`AGENT_MOCK=false`에서 작업 실행, `gach ask`에 `--mock` 없음)은 사람이 허락했을 때만 한다.

## 건드리면 안 되는 보안 설정

- `gach/options.py`
  - `permission_mode="dontAsk"`. `bypassPermissions`로 바꾸지 않는다.
  - `setting_sources=[]`, `strict_mcp_config=True`, `CLAUDE_CONFIG_DIR`, `isolate_process_env()`: 개인 환경 격리.
  - `verbatim_prompts=True`: 끄면 프롬프트의 `@경로`로 로컬 파일이 읽힌다.
  - `CLAUDE_CODE_DISABLE_BUNDLED_SKILLS`와 `_ENGINE_SKILLS`: 엔진 기본 skill 숨김.
- `config/agent.json`의 `builtin_tools`에 `Bash`, `Read`, `Write`, `Edit`를 넣지 않는다.
- `gach/guard.py`의 `on_failure="block"`과 검사 규칙, `gach/netcheck.py`.
- `gach/tool_servers/browser.py`의 프록시와 `<-loopback>` 설정, `config/mcp_servers.json`의 `blocked_tools`.
- 서버는 `127.0.0.1`에만 바인딩한다. 인증이 없다.
- 비밀값은 `.env`에서만 읽고 로그, 이벤트, 응답에 넣지 않는다.

## 엔진 버전을 올릴 때

`check_isolation.py`를 돌려 새로 생긴 기본 skill이나 도구가 노출되지 않는지 확인한다.
