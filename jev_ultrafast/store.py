"""SQLite persistence store for intranet browser test runs and step histories."""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

RUN_STATUSES = frozenset({"queued", "running", "paused", "passed", "failed", "blocked", "cancelled"})
TERMINAL_STATUSES = frozenset({"passed", "failed", "blocked", "cancelled"})
RUN_MODES = frozenset({"auto", "step"})

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
FRAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.(jpg|jpeg|png)$", re.IGNORECASE)

_ALLOWED_RUN_UPDATE_FIELDS = frozenset(
    {
        "title",
        "status",
        "mode",
        "stop_reason",
        "error_message",
        "verdict",
        "telemetry_summary",
        "started_at",
        "finished_at",
        "elapsed_ms",
    }
)


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.match(run_id):
        raise ValueError(f"Invalid run_id {run_id!r}")
    return run_id


def validate_frame_name(frame_name: str) -> str:
    if (
        not isinstance(frame_name, str)
        or "/" in frame_name
        or "\\" in frame_name
        or ".." in frame_name
        or not FRAME_NAME_RE.match(frame_name)
    ):
        raise ValueError(f"Invalid frame_name {frame_name!r}")
    return frame_name


def _loads_json(raw: str | None, default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _dumps_json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RunStore:
    """Thread-safe SQLite store for runs and run_steps."""

    def __init__(self, db_path: str | Path = "data/jev_workbench.sqlite3"):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    target_url TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    profile_id TEXT,
                    save_profile_id TEXT,
                    mode TEXT NOT NULL DEFAULT 'auto',
                    status TEXT NOT NULL,
                    stop_reason TEXT,
                    error_message TEXT,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    verdict_json TEXT,
                    telemetry_summary_json TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS run_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    step_index INTEGER NOT NULL,
                    url TEXT,
                    page_title TEXT,
                    elements_summary_json TEXT,
                    decision_json TEXT,
                    action_json TEXT,
                    page_changed INTEGER,
                    frame_name TEXT,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(run_id, step_index)
                );

                CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
                CREATE INDEX IF NOT EXISTS idx_run_steps_run_id ON run_steps(run_id, step_index);
                """
            )
            self._conn.commit()

    def _row_to_run(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "target_url": row["target_url"],
            "goal": row["goal"],
            "profile_id": row["profile_id"],
            "save_profile_id": row["save_profile_id"],
            "mode": row["mode"],
            "status": row["status"],
            "stop_reason": row["stop_reason"],
            "error_message": row["error_message"],
            "config": _loads_json(row["config_json"], {}),
            "verdict": _loads_json(row["verdict_json"], None),
            "telemetry_summary": _loads_json(row["telemetry_summary_json"], None),
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "elapsed_ms": int(row["elapsed_ms"] or 0),
        }

    def _row_to_step(self, row: sqlite3.Row) -> dict[str, Any]:
        page_changed_raw = row["page_changed"]
        page_changed = None if page_changed_raw is None else bool(page_changed_raw)
        frame_name = row["frame_name"]
        return {
            "id": int(row["id"]),
            "run_id": row["run_id"],
            "step_index": int(row["step_index"]),
            "url": row["url"],
            "page_title": row["page_title"],
            "elements_summary": _loads_json(row["elements_summary_json"], []),
            "decision": _loads_json(row["decision_json"], None),
            "action": _loads_json(row["action_json"], None),
            "page_changed": page_changed,
            "frame_name": frame_name,
            "frame_url": f"/api/runs/{row['run_id']}/frames/{frame_name}" if frame_name else None,
            "latency_ms": int(row["latency_ms"] or 0),
            "elapsed_ms": int(row["elapsed_ms"] or 0),
            "created_at": row["created_at"],
        }

    def create_run(
        self,
        *,
        run_id: str,
        title: str,
        target_url: str,
        goal: str,
        mode: str = "auto",
        status: str = "queued",
        profile_id: str | None = None,
        save_profile_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        valid_id = validate_run_id(run_id)
        if mode not in RUN_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected one of {', '.join(sorted(RUN_MODES))}")
        if status not in RUN_STATUSES:
            raise ValueError(f"Invalid status {status!r}")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runs (
                    id, title, target_url, goal, profile_id, save_profile_id,
                    mode, status, config_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    valid_id,
                    title,
                    target_url,
                    goal,
                    profile_id,
                    save_profile_id,
                    mode,
                    status,
                    _dumps_json(config or {}) or "{}",
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            valid_id = validate_run_id(run_id)
        except ValueError:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (valid_id,)).fetchone()
            return self._row_to_run(row) if row is not None else None

    def list_runs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clamped_limit = max(1, min(int(limit), 200))
        clamped_offset = max(0, int(offset))
        with self._lock:
            if status is not None:
                if status not in RUN_STATUSES:
                    raise ValueError(f"Invalid status filter {status!r}")
                total = int(
                    self._conn.execute("SELECT COUNT(*) FROM runs WHERE status = ?", (status,)).fetchone()[0]
                )
                rows = self._conn.execute(
                    "SELECT * FROM runs WHERE status = ? ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (status, clamped_limit, clamped_offset),
                ).fetchall()
            else:
                total = int(self._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
                rows = self._conn.execute(
                    "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (clamped_limit, clamped_offset),
                ).fetchall()
            return [self._row_to_run(row) for row in rows], total

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any]:
        valid_id = validate_run_id(run_id)
        if not fields:
            existing = self.get_run(valid_id)
            if existing is None:
                raise KeyError(f"Run {valid_id!r} not found")
            return existing

        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in _ALLOWED_RUN_UPDATE_FIELDS:
                raise ValueError(f"Unsupported run update field {key!r}")
            if key == "status" and value not in RUN_STATUSES:
                raise ValueError(f"Invalid run status {value!r}")
            if key == "mode" and value not in RUN_MODES:
                raise ValueError(f"Invalid run mode {value!r}")
            if key == "verdict":
                assignments.append("verdict_json = ?")
                values.append(_dumps_json(value))
            elif key == "telemetry_summary":
                assignments.append("telemetry_summary_json = ?")
                values.append(_dumps_json(value))
            else:
                assignments.append(f"{key} = ?")
                values.append(value)

        values.append(valid_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE runs SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            if cur.rowcount == 0:
                raise KeyError(f"Run {valid_id!r} not found")
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def append_step(
        self,
        run_id: str,
        *,
        step_index: int,
        url: str | None = None,
        page_title: str | None = None,
        elements_summary: list[dict[str, Any]] | None = None,
        decision: dict[str, Any] | None = None,
        action: dict[str, Any] | None = None,
        page_changed: bool | None = None,
        frame_name: str | None = None,
        latency_ms: int = 0,
        elapsed_ms: int = 0,
    ) -> dict[str, Any]:
        valid_id = validate_run_id(run_id)
        valid_frame = validate_frame_name(frame_name) if frame_name is not None else None
        now = utc_now_iso()
        page_changed_db = None if page_changed is None else (1 if page_changed else 0)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO run_steps (
                    run_id, step_index, url, page_title, elements_summary_json,
                    decision_json, action_json, page_changed, frame_name,
                    latency_ms, elapsed_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    valid_id,
                    int(step_index),
                    url,
                    page_title,
                    _dumps_json(elements_summary or []),
                    _dumps_json(decision),
                    _dumps_json(action),
                    page_changed_db,
                    valid_frame,
                    int(latency_ms or 0),
                    int(elapsed_ms or 0),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM run_steps WHERE run_id = ? AND step_index = ?",
                (valid_id, int(step_index)),
            ).fetchone()
            assert row is not None
            return self._row_to_step(row)

    def list_steps(self, run_id: str) -> list[dict[str, Any]]:
        try:
            valid_id = validate_run_id(run_id)
        except ValueError:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_steps WHERE run_id = ? ORDER BY step_index ASC",
                (valid_id,),
            ).fetchall()
            return [self._row_to_step(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        return self._lock
