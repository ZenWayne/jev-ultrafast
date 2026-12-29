"""Parameterized E2E playbooks, built-in video_maker smoke templates, and serial suite orchestrator."""

from __future__ import annotations

import datetime
import json
import math
import queue
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .auth import TargetAllowlist
from .environments import (
    BuiltinResourceError,
    DuplicateResourceError,
    EnvironmentNotFoundError,
    EnvironmentStore,
    SecretRedactor,
    TemplateRenderError,
    render_goal_for_execution,
    render_verifiers,
    resolve_target_url,
    validate_slug,
    validate_variables_dict,
)
from .model import CHOICE_BACKENDS
from .profiles import validate_profile_id
from .runner import InvalidRunStateError, RunManager, RunNotFoundError
from .store import RUN_MODES, TERMINAL_STATUSES, RunStore, utc_now_iso
from .verifiers import validate_verifier_rules

SUITE_STATUSES = frozenset({"queued", "running", "passed", "failed", "blocked", "cancelled"})
SUITE_TERMINAL_STATUSES = frozenset({"passed", "failed", "blocked", "cancelled"})
MAX_PLAYBOOKS_PER_SUITE = 20
MAX_GOAL_TEMPLATE_LEN = 4000


class PlaybookNotFoundError(KeyError):
    """Raised when a playbook ID does not exist."""


class SuiteRunNotFoundError(KeyError):
    """Raised when a suite run ID does not exist."""


class InvalidSuiteStateError(ValueError):
    """Raised when a suite control operation is invalid for the current state."""


BUILTIN_PLAYBOOKS: tuple[dict[str, Any], ...] = (
    {
        "id": "vm-01-auth-and-studio",
        "name": "MiraShot 登录与工作台就绪",
        "description": (
            "打开工作台首页/登录页，使用测试账号完成登录并进入 /studio 工作台，"
            "验证零 5xx 与零 JS 异常并持久化登录态。"
        ),
        "category": "video_maker",
        "url_path": "/",
        "goal_template": (
            "打开工作台首页或登录页。如果当前尚未登录，请使用测试账号 {{TEST_ACCOUNT_EMAIL}} "
            "和密码 {{TEST_ACCOUNT_PASSWORD}} 完成登录，并进入 /studio 工作台主界面；"
            "确认工作台页面已正常加载且可见后结束。"
        ),
        "verifiers": [
            {"type": "url_contains", "value": "/studio"},
            {"type": "no_http_5xx"},
            {"type": "no_uncaught_js_errors"},
        ],
        "default_variables": {},
        "max_steps": 25,
        "timeout_sec": 120.0,
        "save_profile": True,
    },
    {
        "id": "vm-02-create-project-and-chat",
        "name": "新建视频项目与 AI 助手流式对话",
        "description": "在工作台新建视频项目，进入 AI 助手面板发送短片创作需求，验证流式回复返回且无报错。",
        "category": "video_maker",
        "url_path": "/studio",
        "goal_template": (
            "在工作台新建一个名为 {{PROJECT_PREFIX}}-{{RUN_TIMESTAMP}} 的视频项目并打开该项目，"
            "然后进入 AI 助手对话面板，发送短片创作需求「{{STORY_PROMPT}}」，"
            "耐心等待 AI 助手流式回复完整返回并展示在对话区后结束。"
        ),
        "verifiers": [
            {"type": "url_contains", "value": "/studio"},
            {"type": "no_http_5xx"},
            {"type": "no_uncaught_js_errors"},
        ],
        "default_variables": {
            "PROJECT_PREFIX": "e2e-smoke",
            "STORY_PROMPT": "请帮我创作一个15秒的科技感城市夜景短片分镜脚本，包含2个镜头。",
        },
        "max_steps": 30,
        "timeout_sec": 180.0,
        "save_profile": False,
    },
    {
        "id": "vm-03-shot-image-generation-e2e",
        "name": "分镜首帧/素材生图与 A2UI 确认端到端",
        "description": (
            "在项目或助手确认停靠栏（A2UI 表单确认卡片）触发分镜首帧或素材生图并提交确认，"
            "等待异步生成并断言图片真实解码。"
        ),
        "category": "video_maker",
        "url_path": "/studio",
        "goal_template": (
            "打开视频项目 {{PROJECT_PREFIX}}-{{RUN_TIMESTAMP}}（如果已在项目内则直接继续），"
            "在项目分镜区或 AI 助手确认停靠栏的表单确认卡片中触发分镜首帧或素材生图并确认提交，"
            "耐心等待异步生图任务完成，确认生成的分镜或素材图片在页面上清晰显示后结束。"
        ),
        "verifiers": [
            {"type": "images_decoded", "min_ready": 1},
            {"type": "no_http_5xx"},
            {"type": "no_uncaught_js_errors"},
        ],
        "default_variables": {
            "PROJECT_PREFIX": "e2e-smoke",
        },
        "max_steps": 35,
        "timeout_sec": 360.0,
        "save_profile": False,
    },
    {
        "id": "vm-04-shot-video-and-timeline-preview-e2e",
        "name": "分镜视频生成与时间轴预览导出端到端",
        "description": (
            "触发分镜视频生成（或加载已有分镜成片）并在 Studio 时间轴预览播放/检查导出，"
            "独立断言视频真实可播放且全程零 5xx。"
        ),
        "category": "video_maker",
        "url_path": "/studio",
        "goal_template": (
            "打开视频项目 {{PROJECT_PREFIX}}-{{RUN_TIMESTAMP}}（如果已在项目内则直接继续），"
            "触发分镜视频生成或打开已生成的分镜视频，耐心等待异步视频生成完成，"
            "在 Studio 时间轴预览播放器中加载并播放成片（如有导出按钮则确认导出入口可用），"
            "确认视频元素可正常播放后结束。"
        ),
        "verifiers": [
            {"type": "video_playable", "min_ready": 1, "min_duration": 0.1},
            {"type": "no_http_5xx"},
            {"type": "no_uncaught_js_errors"},
        ],
        "default_variables": {
            "PROJECT_PREFIX": "e2e-smoke",
        },
        "max_steps": 40,
        "timeout_sec": 600.0,
        "save_profile": False,
    },
    {
        "id": "custom-freeform",
        "name": "自定义自由测试指令",
        "description": "空白自由指令模板：传入 TARGET_URL 与自然语言 GOAL 一键执行端到端测试。",
        "category": "custom",
        "url_path": "{{TARGET_URL}}",
        "goal_template": "{{GOAL}}",
        "verifiers": [
            {"type": "no_http_5xx"},
            {"type": "no_uncaught_js_errors"},
        ],
        "default_variables": {},
        "max_steps": 25,
        "timeout_sec": 120.0,
        "save_profile": False,
    },
)


def _loads_json(raw: str | None, default: Any) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _dumps_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _validate_playbook_fields(
    *,
    name: Any,
    description: Any,
    category: Any,
    url_path: Any,
    goal_template: Any,
    verifiers: Any,
    default_variables: Any,
    max_steps: Any,
    timeout_sec: Any,
    save_profile: Any,
) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string")
    if not isinstance(description, str):
        raise ValueError("description must be a string")
    if not isinstance(category, str) or not category.strip():
        raise ValueError("category must be a non-empty string")
    if not isinstance(url_path, str) or not url_path.strip():
        raise ValueError("url_path must be a non-empty string")
    if not isinstance(goal_template, str) or not goal_template.strip():
        raise ValueError("goal_template must be a non-empty string")
    cleaned_goal = goal_template.strip()
    if len(cleaned_goal) > MAX_GOAL_TEMPLATE_LEN:
        raise ValueError(f"goal_template must be <= {MAX_GOAL_TEMPLATE_LEN} characters")

    resolved_verifiers: list[dict[str, Any]] = []
    if verifiers is not None:
        validate_verifier_rules(verifiers)
        resolved_verifiers = list(verifiers)

    resolved_defaults = validate_variables_dict(default_variables)

    resolved_max_steps: int | None = None
    if max_steps is not None:
        if type(max_steps) is not int or max_steps < 1:
            raise ValueError("max_steps must be an integer >= 1")
        resolved_max_steps = max_steps

    resolved_timeout: float | None = None
    if timeout_sec is not None:
        if type(timeout_sec) not in (int, float) or not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be a finite positive number")
        resolved_timeout = float(timeout_sec)

    if not isinstance(save_profile, bool):
        raise ValueError("save_profile must be a boolean")

    return {
        "name": name.strip(),
        "description": description.strip(),
        "category": category.strip(),
        "url_path": url_path.strip(),
        "goal_template": cleaned_goal,
        "verifiers": resolved_verifiers,
        "default_variables": resolved_defaults,
        "max_steps": resolved_max_steps,
        "timeout_sec": resolved_timeout,
        "save_profile": save_profile,
    }


class PlaybookStore:
    """SQLite-backed store for parameterized playbooks and serial suite run records."""

    def __init__(self, store: RunStore | str | Path, *, seed_builtins: bool = True):
        if isinstance(store, RunStore):
            self._owns_store = False
            self._store = store
        else:
            self._owns_store = True
            self._store = RunStore(store)
        self._conn: sqlite3.Connection = self._store.conn
        self._lock: threading.RLock = self._store.lock
        self._init_schema()
        if seed_builtins:
            self.seed_builtins()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS playbooks (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'custom',
                    url_path TEXT NOT NULL DEFAULT '/',
                    goal_template TEXT NOT NULL,
                    verifiers_json TEXT NOT NULL DEFAULT '[]',
                    default_variables_json TEXT NOT NULL DEFAULT '{}',
                    max_steps INTEGER,
                    timeout_sec REAL,
                    save_profile INTEGER NOT NULL DEFAULT 0,
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS suite_runs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    environment_id TEXT,
                    profile_id TEXT,
                    status TEXT NOT NULL,
                    stop_on_failure INTEGER NOT NULL DEFAULT 1,
                    playbook_ids_json TEXT NOT NULL DEFAULT '[]',
                    variables_json TEXT NOT NULL DEFAULT '{}',
                    items_json TEXT NOT NULL DEFAULT '[]',
                    summary_json TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_suite_runs_created_at ON suite_runs(created_at DESC);
                """
            )
            self._conn.commit()

    def seed_builtins(self) -> None:
        now = utc_now_iso()
        with self._lock:
            for item in BUILTIN_PLAYBOOKS:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO playbooks (
                        id, name, description, category, url_path, goal_template,
                        verifiers_json, default_variables_json, max_steps, timeout_sec,
                        save_profile, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        item["id"],
                        item["name"],
                        item["description"],
                        item["category"],
                        item["url_path"],
                        item["goal_template"],
                        _dumps_json(item["verifiers"]),
                        _dumps_json(item["default_variables"]),
                        item["max_steps"],
                        item["timeout_sec"],
                        1 if item["save_profile"] else 0,
                        now,
                        now,
                    ),
                )
            self._conn.commit()

    @staticmethod
    def _row_to_playbook(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "category": row["category"],
            "url_path": row["url_path"],
            "goal_template": row["goal_template"],
            "verifiers": _loads_json(row["verifiers_json"], []),
            "default_variables": _loads_json(row["default_variables_json"], {}),
            "max_steps": int(row["max_steps"]) if row["max_steps"] is not None else None,
            "timeout_sec": float(row["timeout_sec"]) if row["timeout_sec"] is not None else None,
            "save_profile": bool(row["save_profile"]),
            "is_builtin": bool(row["is_builtin"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_suite_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "environment_id": row["environment_id"],
            "profile_id": row["profile_id"],
            "status": row["status"],
            "stop_on_failure": bool(row["stop_on_failure"]),
            "playbook_ids": _loads_json(row["playbook_ids_json"], []),
            "variables": _loads_json(row["variables_json"], {}),
            "items": _loads_json(row["items_json"], []),
            "summary": _loads_json(row["summary_json"], None),
            "error_message": row["error_message"],
            "created_at": row["created_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "elapsed_ms": int(row["elapsed_ms"] or 0),
        }

    def list_playbooks(self, *, category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if category is not None and category.strip():
                rows = self._conn.execute(
                    "SELECT * FROM playbooks WHERE category = ? ORDER BY is_builtin DESC, id ASC",
                    (category.strip(),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM playbooks ORDER BY is_builtin DESC, id ASC"
                ).fetchall()
            return [self._row_to_playbook(row) for row in rows]

    def get_playbook(self, playbook_id: str) -> dict[str, Any] | None:
        try:
            valid_id = validate_slug(playbook_id, kind="playbook_id")
        except ValueError:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM playbooks WHERE id = ?", (valid_id,)).fetchone()
            return self._row_to_playbook(row) if row is not None else None

    def create_playbook(
        self,
        *,
        playbook_id: str,
        name: str,
        goal_template: str,
        url_path: str = "/",
        description: str = "",
        category: str = "custom",
        verifiers: Sequence[dict[str, Any]] | None = None,
        default_variables: dict[str, str] | None = None,
        max_steps: int | None = None,
        timeout_sec: float | None = None,
        save_profile: bool = False,
    ) -> dict[str, Any]:
        valid_id = validate_slug(playbook_id, kind="playbook_id")
        fields = _validate_playbook_fields(
            name=name,
            description=description,
            category=category,
            url_path=url_path,
            goal_template=goal_template,
            verifiers=verifiers if verifiers is not None else [],
            default_variables=default_variables,
            max_steps=max_steps,
            timeout_sec=timeout_sec,
            save_profile=save_profile,
        )
        now = utc_now_iso()
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO playbooks (
                        id, name, description, category, url_path, goal_template,
                        verifiers_json, default_variables_json, max_steps, timeout_sec,
                        save_profile, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        valid_id,
                        fields["name"],
                        fields["description"],
                        fields["category"],
                        fields["url_path"],
                        fields["goal_template"],
                        _dumps_json(fields["verifiers"]),
                        _dumps_json(fields["default_variables"]),
                        fields["max_steps"],
                        fields["timeout_sec"],
                        1 if fields["save_profile"] else 0,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise DuplicateResourceError(f"Playbook {valid_id!r} already exists") from exc
            row = self._conn.execute("SELECT * FROM playbooks WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_playbook(row)

    def update_playbook(
        self,
        playbook_id: str,
        *,
        name: Any = ...,
        description: Any = ...,
        category: Any = ...,
        url_path: Any = ...,
        goal_template: Any = ...,
        verifiers: Any = ...,
        default_variables: Any = ...,
        max_steps: Any = ...,
        timeout_sec: Any = ...,
        save_profile: Any = ...,
    ) -> dict[str, Any]:
        valid_id = validate_slug(playbook_id, kind="playbook_id")
        now = utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM playbooks WHERE id = ?", (valid_id,)).fetchone()
            if row is None:
                raise PlaybookNotFoundError(f"Playbook {valid_id!r} not found")
            current = self._row_to_playbook(row)
            if verifiers is not ... and verifiers is None:
                raise ValueError("verifiers must be a list of verifier rule objects")
            if default_variables is not ... and not isinstance(default_variables, dict):
                raise ValueError("default_variables must be a JSON object")
            fields = _validate_playbook_fields(
                name=current["name"] if name is ... else name,
                description=current["description"] if description is ... else description,
                category=current["category"] if category is ... else category,
                url_path=current["url_path"] if url_path is ... else url_path,
                goal_template=current["goal_template"] if goal_template is ... else goal_template,
                verifiers=current["verifiers"] if verifiers is ... else verifiers,
                default_variables=(
                    current["default_variables"] if default_variables is ... else default_variables
                ),
                max_steps=current["max_steps"] if max_steps is ... else max_steps,
                timeout_sec=current["timeout_sec"] if timeout_sec is ... else timeout_sec,
                save_profile=current["save_profile"] if save_profile is ... else save_profile,
            )
            self._conn.execute(
                """
                UPDATE playbooks
                SET name = ?, description = ?, category = ?, url_path = ?, goal_template = ?,
                    verifiers_json = ?, default_variables_json = ?, max_steps = ?, timeout_sec = ?,
                    save_profile = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    fields["name"],
                    fields["description"],
                    fields["category"],
                    fields["url_path"],
                    fields["goal_template"],
                    _dumps_json(fields["verifiers"]),
                    _dumps_json(fields["default_variables"]),
                    fields["max_steps"],
                    fields["timeout_sec"],
                    1 if fields["save_profile"] else 0,
                    now,
                    valid_id,
                ),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM playbooks WHERE id = ?", (valid_id,)).fetchone()
            assert updated is not None
            return self._row_to_playbook(updated)

    def delete_playbook(self, playbook_id: str) -> bool:
        valid_id = validate_slug(playbook_id, kind="playbook_id")
        with self._lock:
            row = self._conn.execute("SELECT is_builtin FROM playbooks WHERE id = ?", (valid_id,)).fetchone()
            if row is None:
                return False
            if row["is_builtin"]:
                raise BuiltinResourceError(f"Cannot delete built-in playbook {valid_id!r}")
            self._conn.execute("DELETE FROM playbooks WHERE id = ?", (valid_id,))
            self._conn.commit()
            return True

    def clone_playbook(
        self,
        source_id: str,
        *,
        new_id: str,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        source = self.get_playbook(source_id)
        if source is None:
            raise PlaybookNotFoundError(f"Playbook {source_id!r} not found")
        return self.create_playbook(
            playbook_id=new_id,
            name=name if name is not None else f"{source['name']} (Copy)",
            description=description if description is not None else source["description"],
            category=source["category"],
            url_path=source["url_path"],
            goal_template=source["goal_template"],
            verifiers=source["verifiers"],
            default_variables=source["default_variables"],
            max_steps=source["max_steps"],
            timeout_sec=source["timeout_sec"],
            save_profile=source["save_profile"],
        )

    def create_suite_run(
        self,
        *,
        suite_run_id: str,
        title: str,
        environment_id: str | None,
        profile_id: str | None,
        stop_on_failure: bool,
        playbook_ids: Sequence[str],
        variables: Mapping[str, str],
        items: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        valid_id = validate_slug(suite_run_id, kind="suite_run_id")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO suite_runs (
                    id, title, environment_id, profile_id, status, stop_on_failure,
                    playbook_ids_json, variables_json, items_json, created_at
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    valid_id,
                    title,
                    environment_id,
                    profile_id,
                    1 if stop_on_failure else 0,
                    _dumps_json(list(playbook_ids)),
                    _dumps_json(dict(variables)),
                    _dumps_json(list(items)),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM suite_runs WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_suite_run(row)

    def get_suite_run(self, suite_run_id: str) -> dict[str, Any] | None:
        try:
            valid_id = validate_slug(suite_run_id, kind="suite_run_id")
        except ValueError:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM suite_runs WHERE id = ?", (valid_id,)).fetchone()
            return self._row_to_suite_run(row) if row is not None else None

    def list_suite_runs(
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
                if status not in SUITE_STATUSES:
                    raise ValueError(f"Invalid suite status filter {status!r}")
                total = int(
                    self._conn.execute("SELECT COUNT(*) FROM suite_runs WHERE status = ?", (status,)).fetchone()[0]
                )
                rows = self._conn.execute(
                    "SELECT * FROM suite_runs WHERE status = ? ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (status, clamped_limit, clamped_offset),
                ).fetchall()
            else:
                total = int(self._conn.execute("SELECT COUNT(*) FROM suite_runs").fetchone()[0])
                rows = self._conn.execute(
                    "SELECT * FROM suite_runs ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    (clamped_limit, clamped_offset),
                ).fetchall()
            return [self._row_to_suite_run(row) for row in rows], total

    def update_suite_run(self, suite_run_id: str, **fields: Any) -> dict[str, Any]:
        valid_id = validate_slug(suite_run_id, kind="suite_run_id")
        allowed = {"status", "items", "summary", "error_message", "started_at", "finished_at", "elapsed_ms"}
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Unsupported suite_run update field {key!r}")
            if key == "status" and value not in SUITE_STATUSES:
                raise ValueError(f"Invalid suite status {value!r}")
            if key == "items":
                assignments.append("items_json = ?")
                values.append(_dumps_json(value))
            elif key == "summary":
                assignments.append("summary_json = ?")
                values.append(_dumps_json(value) if value is not None else None)
            else:
                assignments.append(f"{key} = ?")
                values.append(value)

        if not assignments:
            existing = self.get_suite_run(valid_id)
            if existing is None:
                raise SuiteRunNotFoundError(valid_id)
            return existing

        values.append(valid_id)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE suite_runs SET {', '.join(assignments)} WHERE id = ?",
                values,
            )
            if cur.rowcount == 0:
                raise SuiteRunNotFoundError(valid_id)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM suite_runs WHERE id = ?", (valid_id,)).fetchone()
            assert row is not None
            return self._row_to_suite_run(row)

    def close(self) -> None:
        if self._owns_store:
            self._store.close()


@dataclass(frozen=True)
class PreparedPlaybookExecution:
    playbook_id: str
    playbook_name: str
    target_url: str
    runtime_goal: str
    display_goal: str
    secret_values: tuple[str, ...]
    verifiers: list[dict[str, Any]]
    max_steps: int | None
    timeout_sec: float | None
    save_profile: bool


def prepare_playbook_execution(
    playbook: Mapping[str, Any],
    *,
    environment: Mapping[str, Any] | None = None,
    runtime_secrets: Mapping[str, str] | None = None,
    override_variables: Mapping[str, str] | None = None,
    run_timestamp: str | None = None,
    suite_run_id: str | None = None,
    allowlist: TargetAllowlist | None = None,
    resolve_dns: bool = True,
    dns_resolver: Callable[[str], Sequence[str]] | None = None,
) -> PreparedPlaybookExecution:
    """Resolve URL, verifiers, and dual runtime/display goals for a playbook with fail-fast checks."""
    sec = dict(runtime_secrets or {})
    secret_keys = frozenset(sec.keys())

    merged_vars: dict[str, str] = {}
    merged_vars.update(playbook.get("default_variables") or {})
    ts = run_timestamp or datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    merged_vars["RUN_TIMESTAMP"] = ts
    if suite_run_id:
        merged_vars["SUITE_RUN_ID"] = suite_run_id
    if environment is not None:
        merged_vars["BASE_URL"] = str(environment["base_url"]).rstrip("/")
        merged_vars["ENV_ID"] = str(environment["id"])
        merged_vars["ENV_NAME"] = str(environment["name"])
        merged_vars.update(environment.get("variables") or {})
    if override_variables:
        merged_vars.update(override_variables)

    base_url = str(environment["base_url"]) if environment is not None else None
    target_url = resolve_target_url(
        str(playbook["url_path"]),
        base_url=base_url,
        variables=merged_vars,
        forbidden_keys=secret_keys,
    )
    if allowlist is not None:
        target_url = allowlist.validate(
            target_url,
            resolve_dns=resolve_dns,
            dns_resolver=dns_resolver,
        )

    raw_verifiers = playbook.get("verifiers") or []
    rendered_verifiers = render_verifiers(raw_verifiers, variables=merged_vars, forbidden_keys=secret_keys)
    validate_verifier_rules(rendered_verifiers)

    rendered_goal = render_goal_for_execution(
        str(playbook["goal_template"]),
        variables=merged_vars,
        secrets_map=sec,
    )
    if not rendered_goal.display_goal.strip() or not rendered_goal.runtime_goal.strip():
        raise TemplateRenderError("Rendered goal must be a non-empty string")
    if len(rendered_goal.display_goal.strip()) > MAX_GOAL_TEMPLATE_LEN or len(
        rendered_goal.runtime_goal.strip()
    ) > MAX_GOAL_TEMPLATE_LEN:
        raise TemplateRenderError(f"Rendered goal must be <= {MAX_GOAL_TEMPLATE_LEN} characters")
    all_secret_values = tuple(dict.fromkeys([*rendered_goal.secret_values, *(v for v in sec.values() if v)]))

    return PreparedPlaybookExecution(
        playbook_id=str(playbook["id"]),
        playbook_name=str(playbook["name"]),
        target_url=target_url,
        runtime_goal=rendered_goal.runtime_goal,
        display_goal=rendered_goal.display_goal,
        secret_values=all_secret_values,
        verifiers=rendered_verifiers,
        max_steps=playbook.get("max_steps"),
        timeout_sec=playbook.get("timeout_sec"),
        save_profile=bool(playbook.get("save_profile", False)),
    )


class _SuiteExecutionContext:
    def __init__(
        self,
        *,
        plans: list[PreparedPlaybookExecution],
        mode: str,
        choice_backend: str | None,
        shared_profile_id: str | None,
        environment_id: str | None,
        stop_on_failure: bool,
    ):
        self.plans = plans
        self.mode = mode
        self.choice_backend = choice_backend
        self.shared_profile_id = shared_profile_id
        self.environment_id = environment_id
        self.stop_on_failure = stop_on_failure
        self.lock = threading.Lock()
        self.cancel_requested = False
        self.started = False
        self.active_run_id: str | None = None


class SuiteRunner:
    """Serial E2E suite orchestrator with shared profile propagation and failure short-circuiting."""

    def __init__(
        self,
        *,
        run_store: RunStore,
        env_store: EnvironmentStore,
        playbook_store: PlaybookStore,
        runner: RunManager,
        allowlist: TargetAllowlist,
        resolve_dns: bool = True,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
    ):
        self.run_store = run_store
        self.env_store = env_store
        self.playbook_store = playbook_store
        self.runner = runner
        self.allowlist = allowlist
        self.resolve_dns = resolve_dns
        self.dns_resolver = dns_resolver

        self._lock = threading.Lock()
        self._contexts: dict[str, _SuiteExecutionContext] = {}
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._shutdown = threading.Event()
        self._worker = threading.Thread(
            target=self._worker_loop,
            name="jev-suite-worker",
            daemon=True,
        )
        self._worker.start()

    def submit_suite(
        self,
        *,
        playbook_ids: Sequence[str],
        environment_id: str | None = None,
        title: str | None = None,
        profile_id: str | None = None,
        variables: dict[str, str] | None = None,
        mode: str = "auto",
        choice_backend: str | None = None,
        stop_on_failure: bool = True,
    ) -> dict[str, Any]:
        if (
            not isinstance(playbook_ids, Sequence)
            or isinstance(playbook_ids, (str, bytes, bytearray))
            or len(playbook_ids) == 0
        ):
            raise ValueError("playbook_ids must be a non-empty list of playbook IDs")
        if len(playbook_ids) > MAX_PLAYBOOKS_PER_SUITE:
            raise ValueError(f"playbook_ids cannot exceed {MAX_PLAYBOOKS_PER_SUITE} items")
        if not isinstance(mode, str) or mode not in RUN_MODES:
            raise ValueError(f"Invalid mode {mode!r}; expected 'auto' or 'step'")
        if not isinstance(stop_on_failure, bool):
            raise ValueError("stop_on_failure must be a boolean")
        if title is not None and not isinstance(title, str):
            raise ValueError("title must be a string")
        if profile_id is not None and not isinstance(profile_id, str):
            raise ValueError("profile_id must be a string")
        if environment_id is not None and not isinstance(environment_id, str):
            raise ValueError("environment_id must be a string")

        cleaned_backend: str | None = None
        if choice_backend is not None:
            if not isinstance(choice_backend, str):
                raise ValueError("choice_backend must be a string")
            cleaned_backend = choice_backend.strip().lower()
            if cleaned_backend not in CHOICE_BACKENDS:
                raise ValueError(
                    f"Invalid choice_backend {choice_backend!r}; expected one of {', '.join(CHOICE_BACKENDS)}"
                )

        override_vars = validate_variables_dict(variables)

        environment: dict[str, Any] | None = None
        runtime_secrets: dict[str, str] = {}
        resolved_env_id: str | None = None
        if environment_id is not None and str(environment_id).strip():
            resolved_env_id = validate_slug(environment_id, kind="environment_id")
            environment = self.env_store.get_environment(resolved_env_id)
            if environment is None:
                raise EnvironmentNotFoundError(f"Environment {resolved_env_id!r} not found")
            runtime_secrets = self.env_store.resolve_runtime_secrets(resolved_env_id)

        raw_profile = profile_id if profile_id else (environment.get("default_profile_id") if environment else None)
        shared_profile_id = validate_profile_id(raw_profile) if raw_profile else None

        playbooks: list[dict[str, Any]] = []
        for raw_pid in playbook_ids:
            valid_pid = validate_slug(raw_pid, kind="playbook_id")
            pb = self.playbook_store.get_playbook(valid_pid)
            if pb is None:
                raise PlaybookNotFoundError(f"Playbook {valid_pid!r} not found")
            playbooks.append(pb)

        suite_run_id = f"suite_{uuid.uuid4().hex[:16]}"
        run_timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")

        plans: list[PreparedPlaybookExecution] = []
        for pb in playbooks:
            plans.append(
                prepare_playbook_execution(
                    pb,
                    environment=environment,
                    runtime_secrets=runtime_secrets,
                    override_variables=override_vars,
                    run_timestamp=run_timestamp,
                    suite_run_id=suite_run_id,
                    allowlist=self.allowlist,
                    resolve_dns=self.resolve_dns,
                    dns_resolver=self.dns_resolver,
                )
            )

        redactor = SecretRedactor([v for v in runtime_secrets.values() if v])
        safe_title = redactor.redact_text(
            (title or "").strip()
            or f"Suite ({len(plans)} playbooks)" + (f" @ {resolved_env_id}" if resolved_env_id else "")
        )
        safe_vars = redactor.redact_obj(override_vars)
        initial_items = [
            {
                "index": idx,
                "playbook_id": plan.playbook_id,
                "playbook_name": plan.playbook_name,
                "target_url": redactor.redact_text(plan.target_url),
                "goal": plan.display_goal,
                "run_id": None,
                "status": "pending",
                "stop_reason": None,
                "skip_reason": None,
                "error_message": None,
                "verdict": None,
                "telemetry_summary": None,
                "step_count": 0,
                "last_frame_url": None,
                "elapsed_ms": 0,
            }
            for idx, plan in enumerate(plans)
        ]

        suite_run = self.playbook_store.create_suite_run(
            suite_run_id=suite_run_id,
            title=safe_title,
            environment_id=resolved_env_id,
            profile_id=shared_profile_id,
            stop_on_failure=stop_on_failure,
            playbook_ids=[plan.playbook_id for plan in plans],
            variables=safe_vars,
            items=initial_items,
        )

        ctx = _SuiteExecutionContext(
            plans=plans,
            mode=mode,
            choice_backend=cleaned_backend,
            shared_profile_id=shared_profile_id,
            environment_id=resolved_env_id,
            stop_on_failure=stop_on_failure,
        )
        with self._lock:
            self._contexts[suite_run_id] = ctx

        self._queue.put(suite_run_id)
        return suite_run

    def get_suite_run(self, suite_run_id: str) -> dict[str, Any]:
        suite = self.playbook_store.get_suite_run(suite_run_id)
        if suite is None:
            raise SuiteRunNotFoundError(suite_run_id)
        return suite

    def list_suite_runs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        return self.playbook_store.list_suite_runs(limit=limit, offset=offset, status=status)

    def cancel_suite(self, suite_run_id: str) -> dict[str, Any]:
        suite = self.playbook_store.get_suite_run(suite_run_id)
        if suite is None:
            raise SuiteRunNotFoundError(suite_run_id)
        if suite["status"] == "cancelled":
            return suite
        if suite["status"] in SUITE_TERMINAL_STATUSES:
            raise InvalidSuiteStateError(f"Cannot cancel suite in terminal state {suite['status']!r}")

        with self._lock:
            ctx = self._contexts.get(suite_run_id)

        cancel_immediately = False
        active_run_id: str | None = None
        if ctx is not None:
            with ctx.lock:
                ctx.cancel_requested = True
                active_run_id = ctx.active_run_id
                cancel_immediately = not ctx.started
        elif suite["status"] == "queued":
            cancel_immediately = True

        if active_run_id is not None:
            try:
                self.runner.cancel_run(active_run_id)
            except (RunNotFoundError, InvalidRunStateError):
                pass

        if cancel_immediately:
            with self._lock:
                self._contexts.pop(suite_run_id, None)
            items = list(suite["items"])
            for item in items:
                if item.get("status") == "pending":
                    item["status"] = "skipped"
                    item["skip_reason"] = "suite_cancelled"
            summary = self._build_summary(items, elapsed_ms=0, short_circuited=False)
            return self.playbook_store.update_suite_run(
                suite_run_id,
                status="cancelled",
                items=items,
                summary=summary,
                finished_at=utc_now_iso(),
                elapsed_ms=0,
            )

        return self.playbook_store.get_suite_run(suite_run_id) or suite

    @staticmethod
    def _build_summary(items: Sequence[dict[str, Any]], *, elapsed_ms: int, short_circuited: bool) -> dict[str, Any]:
        counts = {
            "total": len(items),
            "passed": 0,
            "failed": 0,
            "blocked": 0,
            "cancelled": 0,
            "skipped": 0,
        }
        for item in items:
            st = str(item.get("status", ""))
            if st in counts:
                counts[st] += 1
        return {
            **counts,
            "short_circuited": short_circuited,
            "elapsed_ms": int(elapsed_ms),
        }

    @staticmethod
    def _compute_suite_status(items: Sequence[dict[str, Any]], *, cancelled: bool) -> str:
        if cancelled:
            return "cancelled"
        statuses = [str(item.get("status", "")) for item in items]
        if any(s == "failed" for s in statuses):
            return "failed"
        if any(s == "blocked" for s in statuses):
            return "blocked"
        if any(s == "cancelled" for s in statuses):
            return "cancelled"
        if statuses and all(s == "passed" for s in statuses):
            return "passed"
        return "failed"

    def _wait_for_child_run(self, child_run_id: str, ctx: _SuiteExecutionContext) -> dict[str, Any]:
        q = self.runner.events.subscribe(child_run_id)
        try:
            while not self._shutdown.is_set():
                current = self.run_store.get_run(child_run_id)
                if current is not None and current["status"] in TERMINAL_STATUSES:
                    return current
                with ctx.lock:
                    cancelled = ctx.cancel_requested
                if cancelled:
                    try:
                        self.runner.cancel_run(child_run_id)
                    except (RunNotFoundError, InvalidRunStateError):
                        pass
                try:
                    envelope = q.get(timeout=0.1)
                except queue.Empty:
                    continue
                if envelope.get("event") == "done":
                    latest = self.run_store.get_run(child_run_id)
                    if latest is not None:
                        return latest
            latest = self.run_store.get_run(child_run_id)
            assert latest is not None
            return latest
        finally:
            self.runner.events.unsubscribe(child_run_id, q)

    def _worker_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                suite_run_id = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if suite_run_id is None:
                self._queue.task_done()
                break
            try:
                self._execute_suite(suite_run_id)
            finally:
                self._queue.task_done()

    def _execute_suite(self, suite_run_id: str) -> None:
        with self._lock:
            ctx = self._contexts.get(suite_run_id)
        suite = self.playbook_store.get_suite_run(suite_run_id)
        if suite is None or ctx is None:
            return
        with ctx.lock:
            if ctx.cancel_requested or suite["status"] == "cancelled":
                with self._lock:
                    self._contexts.pop(suite_run_id, None)
                return
            ctx.started = True

        started_mono = time.perf_counter()
        suite = self.playbook_store.update_suite_run(
            suite_run_id,
            status="running",
            started_at=utc_now_iso(),
        )
        items = list(suite["items"])
        short_circuited = False
        cancelled = False

        try:
            for idx, plan in enumerate(ctx.plans):
                with ctx.lock:
                    if ctx.cancel_requested or self._shutdown.is_set():
                        cancelled = True
                if cancelled:
                    for rest in items[idx:]:
                        if rest.get("status") == "pending":
                            rest["status"] = "skipped"
                            rest["skip_reason"] = "suite_cancelled"
                    break

                save_profile_id = ctx.shared_profile_id if (ctx.shared_profile_id and plan.save_profile) else None
                child_run = self.runner.submit_run(
                    target_url=plan.target_url,
                    goal=plan.display_goal,
                    title=f"[{idx + 1}/{len(ctx.plans)}] {plan.playbook_name}",
                    mode=ctx.mode,
                    profile_id=ctx.shared_profile_id,
                    save_profile_id=save_profile_id,
                    max_steps=plan.max_steps,
                    timeout_sec=plan.timeout_sec,
                    choice_backend=ctx.choice_backend,
                    verifiers=plan.verifiers,
                    runtime_goal=plan.runtime_goal,
                    secret_values=plan.secret_values,
                    metadata={
                        "suite_run_id": suite_run_id,
                        "playbook_id": plan.playbook_id,
                        "environment_id": ctx.environment_id,
                    },
                )
                child_run_id = child_run["id"]
                with ctx.lock:
                    ctx.active_run_id = child_run_id

                items[idx]["run_id"] = child_run_id
                items[idx]["status"] = "running"
                self.playbook_store.update_suite_run(suite_run_id, items=items)

                finished_child = self._wait_for_child_run(child_run_id, ctx)
                with ctx.lock:
                    ctx.active_run_id = None
                    if ctx.cancel_requested or self._shutdown.is_set():
                        cancelled = True

                steps = self.run_store.list_steps(child_run_id)
                last_frame_url = None
                for step in reversed(steps):
                    if step.get("frame_url"):
                        last_frame_url = step["frame_url"]
                        break

                items[idx].update(
                    status=finished_child["status"],
                    stop_reason=finished_child.get("stop_reason"),
                    error_message=finished_child.get("error_message"),
                    verdict=finished_child.get("verdict"),
                    telemetry_summary=finished_child.get("telemetry_summary"),
                    step_count=len(steps),
                    last_frame_url=last_frame_url,
                    elapsed_ms=int(finished_child.get("elapsed_ms") or 0),
                )
                self.playbook_store.update_suite_run(suite_run_id, items=items)

                if cancelled:
                    for rest in items[idx + 1 :]:
                        if rest.get("status") == "pending":
                            rest["status"] = "skipped"
                            rest["skip_reason"] = "suite_cancelled"
                    break

                if finished_child["status"] != "passed" and ctx.stop_on_failure:
                    short_circuited = True
                    reason = f"short_circuited_after:{plan.playbook_id}:{finished_child['status']}"
                    for rest in items[idx + 1 :]:
                        if rest.get("status") == "pending":
                            rest["status"] = "skipped"
                            rest["skip_reason"] = reason
                    break

            elapsed_ms = round((time.perf_counter() - started_mono) * 1000)
            final_status = self._compute_suite_status(items, cancelled=cancelled)
            summary = self._build_summary(items, elapsed_ms=elapsed_ms, short_circuited=short_circuited)
            self.playbook_store.update_suite_run(
                suite_run_id,
                status=final_status,
                items=items,
                summary=summary,
                finished_at=utc_now_iso(),
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started_mono) * 1000)
            all_secrets = [s for p in ctx.plans for s in p.secret_values]
            redacted_err = SecretRedactor(all_secrets).redact_text(str(exc))
            summary = self._build_summary(items, elapsed_ms=elapsed_ms, short_circuited=short_circuited)
            self.playbook_store.update_suite_run(
                suite_run_id,
                status="failed",
                items=items,
                summary=summary,
                error_message=redacted_err,
                finished_at=utc_now_iso(),
                elapsed_ms=elapsed_ms,
            )
        finally:
            with self._lock:
                self._contexts.pop(suite_run_id, None)

    def shutdown(self, *, timeout: float = 5.0) -> None:
        self._shutdown.set()
        with self._lock:
            contexts = list(self._contexts.values())
        for ctx in contexts:
            active_run_id = None
            with ctx.lock:
                ctx.cancel_requested = True
                active_run_id = ctx.active_run_id
            if active_run_id is not None:
                try:
                    self.runner.cancel_run(active_run_id)
                except (RunNotFoundError, InvalidRunStateError):
                    pass
        self._queue.put(None)
        self._worker.join(timeout=timeout)
