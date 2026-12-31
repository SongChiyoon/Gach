"""SQLite 저장소 (SR-C7). SQL은 이 파일에만 있다."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

DEFAULT_TITLE = "새 대화"
RESTART_REASON = "서버 재시작으로 중단됨"
TERMINAL_EVENTS = {
    "completed": "task_completed",
    "failed": "task_failed",
    "cancelled": "task_cancelled",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, sdk_session_id TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
    result TEXT, reason TEXT, cost_usd REAL NOT NULL DEFAULT 0, usage TEXT,
    num_turns INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, finished_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_by_session ON tasks(session_id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    task_id TEXT, role TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_session ON messages(session_id);
CREATE TABLE IF NOT EXISTS events (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL, type TEXT NOT NULL, ts REAL NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- 세션을 지워도 남는 비용 원장 (FR-COST-7). 외래 키를 일부러 두지 않는다.
CREATE TABLE IF NOT EXISTS cost_ledger (
    task_id TEXT PRIMARY KEY, cost_usd REAL NOT NULL, mock INTEGER NOT NULL, ts REAL NOT NULL
);
"""


def new_id() -> str:
    return uuid.uuid4().hex[:16]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # API의 동기 핸들러는 스레드 풀에서 돈다. 연결 하나를 잠금으로 공유한다.
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        rows = self._all(sql, *args)
        return rows[0] if rows else None

    # --- 세션 ---

    def create_session(self, title: str = DEFAULT_TITLE) -> dict[str, Any]:
        now, sid = time.time(), new_id()
        with self._lock, self._db:
            self._db.execute("INSERT INTO sessions VALUES (?,?,NULL,?,?)", (sid, title, now, now))
        return self.get_session(sid)  # type: ignore[return-value]

    def list_sessions(self) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM sessions ORDER BY updated_at DESC, rowid DESC")

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM sessions WHERE id=?", session_id)

    def rename_session(self, session_id: str, title: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                (title, time.time(), session_id),
            )

    def delete_session(self, session_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE id=?", (session_id,))

    def list_messages(self, session_id: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM messages WHERE session_id=? ORDER BY id", session_id)

    # --- 작업과 이벤트 ---

    def create_task(self, session_id: str, prompt: str, model: str) -> dict[str, Any]:
        """작업과 사용자 메시지를 함께 만든다. 이름이 기본값이면 프롬프트로 바꾼다."""
        now, tid = time.time(), new_id()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO tasks (id, session_id, prompt, model, status, created_at)"
                " VALUES (?,?,?,?,'running',?)",
                (tid, session_id, prompt, model, now),
            )
            self._add_message(session_id, tid, "user", prompt, now)
            self._db.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=? AND title=?",
                (" ".join(prompt.split())[:30], now, session_id, DEFAULT_TITLE),
            )
        return self.get_task(tid)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM tasks WHERE id=?", task_id)
        return _task(row) if row else None

    def list_tasks(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM tasks WHERE session_id=? ORDER BY created_at, rowid", session_id
        )
        return [_task(r) for r in rows]

    def add_event(self, task_id: str, type_: str, data: dict[str, Any]) -> None:
        with self._lock, self._db:
            self._insert_event(task_id, type_, data)

    def list_events(self, task_id: str, after: int = 0) -> list[dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM events WHERE task_id=? AND seq>? ORDER BY seq", task_id, after
        )
        return [
            {
                "seq": r["seq"],
                "type": r["type"],
                "task_id": r["task_id"],
                "ts": r["ts"],
                "data": json.loads(r["data"]),
            }
            for r in rows
        ]

    def finish_task(
        self,
        task_id: str,
        status: str,
        data: dict[str, Any],
        *,
        usage: dict[str, Any] | None = None,
        mock: bool = False,
        forget_engine_session: bool = False,
    ) -> bool:
        """결과, 비용, 메시지, 엔진 세션 ID, 종료 이벤트를 한 번에 쓴다.

        종료 이벤트를 본 클라이언트가 바로 조회해도 결과가 이미 있다.
        이미 끝난 작업이면 아무것도 바꾸지 않는다.
        """
        now = time.time()
        with self._lock, self._db:
            updated = self._db.execute(
                "UPDATE tasks SET status=?, result=?, reason=?, cost_usd=?, usage=?,"
                " num_turns=?, finished_at=? WHERE id=? AND status='running'",
                (
                    status,
                    data["text"],
                    data["reason"],
                    data["cost_usd"],
                    json.dumps(usage) if usage is not None else None,
                    data["num_turns"],
                    now,
                    task_id,
                ),
            )
            if updated.rowcount == 0:
                return False
            session_id = self._db.execute(
                "SELECT session_id FROM tasks WHERE id=?", (task_id,)
            ).fetchone()[0]
            self._add_cost(task_id, data["cost_usd"], mock, now)
            if data["sdk_session_id"] or forget_engine_session:
                self._db.execute(
                    "UPDATE sessions SET sdk_session_id=?, updated_at=? WHERE id=?",
                    (None if forget_engine_session else data["sdk_session_id"], now, session_id),
                )
            content = data["text"]
            if status != "completed":
                content = f"⚠️ {data['reason']}\n\n{content}".strip()
            self._add_message(session_id, task_id, "assistant", content, now)
            self._insert_event(task_id, TERMINAL_EVENTS[status], data)
        return True

    def recover_interrupted(self, mock: bool) -> None:
        """이전 프로세스가 끝내지 못한 작업을 정리한다 (SR-D2). 부분 답변은 이벤트에서 되살린다."""
        for row in self._all("SELECT id FROM tasks WHERE status='running'"):
            events = self.list_events(row["id"])
            text = "".join(e["data"]["text"] for e in events if e["type"] == "assistant_delta")
            usage = next((e["data"] for e in events if e["type"] == "usage_updated"), {})
            self.finish_task(
                row["id"],
                "failed",
                {
                    "text": text,
                    "reason": RESTART_REASON,
                    "cost_usd": usage.get("cost_usd", 0.0),
                    "num_turns": usage.get("num_turns", 0),
                    "sdk_session_id": None,
                },
                usage=usage.get("usage"),
                mock=mock,
            )

    def _insert_event(self, task_id: str, type_: str, data: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO events SELECT ?, COALESCE(MAX(seq),0)+1, ?, ?, ? FROM events WHERE task_id=?",
            (task_id, type_, time.time(), json.dumps(data, ensure_ascii=False), task_id),
        )

    def _add_message(self, session_id: str, task_id: str, role: str, content: str, now: float) -> None:
        self._db.execute(
            "INSERT INTO messages (session_id, task_id, role, content, created_at) VALUES (?,?,?,?,?)",
            (session_id, task_id, role, content, now),
        )

    # --- 비용 ---

    def _add_cost(self, task_id: str, cost: float, mock: bool, now: float) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO cost_ledger VALUES (?,?,?,?)", (task_id, cost, int(mock), now)
        )

    def record_cost(self, task_id: str, cost: float, mock: bool) -> None:
        """세션 없이 실행하는 CLI의 비용 기록."""
        with self._lock, self._db:
            self._add_cost(task_id, cost, mock, time.time())

    def usage(self, mock: bool) -> tuple[float, int]:
        """(누적 비용, 작업 수). 가상 비용과 실제 비용을 섞지 않는다."""
        row = self._one(
            "SELECT COALESCE(SUM(cost_usd),0) AS cost, COUNT(*) AS n FROM cost_ledger WHERE mock=?",
            int(mock),
        )
        return row["cost"], row["n"]  # type: ignore[index]

    # --- 사용자 설정 ---

    def get_settings(self) -> dict[str, Any]:
        return {r["key"]: json.loads(r["value"]) for r in self._all("SELECT * FROM settings")}

    def save_settings(self, values: dict[str, Any]) -> None:
        with self._lock, self._db:
            for key, value in values.items():
                self._db.execute(
                    "INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value))
                )


def _task(row: dict[str, Any]) -> dict[str, Any]:
    row["usage"] = json.loads(row["usage"]) if row["usage"] else None
    return row
