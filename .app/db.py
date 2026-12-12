"""SQLite3 persistence layer for projects, agy sessions, and chat history."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

VALID_MODES = {"accept-edits", "auto", "plan"}
VALID_EFFORTS = {"", "low", "medium", "high", "xhigh", "max"}
UPDATABLE_PROJECT_FIELDS = {
    "name",
    "description",
    "instructions",
    "default_mode",
    "default_model",
    "default_effort",
    "skip_permissions",
    "conversation_id",
    "session_status",
    "last_error",
}


def slugify_name(name: str) -> str:
    """Convert a project name into a filesystem-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug[:64] or "project"


def _row_to_project(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row from projects into a JSON-serializable dict."""
    data = dict(row)
    data["skip_permissions"] = bool(data.get("skip_permissions", 0))
    if "message_count" not in data:
        data["message_count"] = 0
    return data


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row from messages into a JSON-serializable dict."""
    data = dict(row)
    raw_steps = data.pop("steps_json", "[]")
    try:
        steps = json.loads(raw_steps) if raw_steps else []
        if not isinstance(steps, list):
            steps = []
    except json.JSONDecodeError:
        steps = []
    data["steps"] = steps
    return data


class Database:
    """Thread-safe SQLite3 store for projects and per-project chat messages."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a configured SQLite connection with WAL and foreign keys enabled."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Create tables and indexes if they do not exist."""
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL UNIQUE,
                    dir_path TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT,
                    session_status TEXT NOT NULL DEFAULT 'idle',
                    default_mode TEXT NOT NULL DEFAULT 'accept-edits',
                    default_model TEXT NOT NULL DEFAULT '',
                    default_effort TEXT NOT NULL DEFAULT '',
                    skip_permissions INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'done',
                    error_text TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_project_id
                    ON messages(project_id, id);
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(projects)").fetchall()}
            if "instructions" not in cols:
                conn.execute("ALTER TABLE projects ADD COLUMN instructions TEXT NOT NULL DEFAULT ''")

    def reset_stale_running_states(self) -> None:
        """Clear any interrupted streaming/running states left from an earlier crash."""
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE projects
                SET session_status = 'idle', updated_at = ?
                WHERE session_status = 'running'
                """,
                (now,),
            )
            conn.execute(
                """
                UPDATE messages
                SET status = 'stopped', updated_at = ?
                WHERE status = 'streaming'
                """,
                (now,),
            )

    def ensure_default_project(self, root_dir: Path) -> dict[str, Any]:
        """Seed a Default project if no projects exist yet."""
        projects = self.list_projects()
        if projects:
            return projects[0]
        return self.create_project(
            root_dir=root_dir,
            name="Default",
            description="Default workspace project",
            default_mode="accept-edits",
        )

    def list_projects(self) -> list[dict[str, Any]]:
        """Return all projects ordered by most recently updated."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*, COUNT(m.id) AS message_count
                FROM projects p
                LEFT JOIN messages m ON m.project_id = p.id
                GROUP BY p.id
                ORDER BY p.updated_at DESC, p.id DESC
                """
            ).fetchall()
            return [_row_to_project(r) for r in rows]

    def get_project(self, project_id: int) -> dict[str, Any] | None:
        """Fetch a single project by ID."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.*, COUNT(m.id) AS message_count
                FROM projects p
                LEFT JOIN messages m ON m.project_id = p.id
                WHERE p.id = ?
                GROUP BY p.id
                """,
                (project_id,),
            ).fetchone()
            return _row_to_project(row) if row else None

    def create_project(
        self,
        root_dir: Path,
        name: str,
        description: str = "",
        instructions: str = "",
        default_mode: str = "accept-edits",
        default_model: str = "",
        default_effort: str = "",
        skip_permissions: bool = False,
    ) -> dict[str, Any]:
        """Create a new project directory and persist its record in SQLite3."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Project name cannot be empty")
        mode = default_mode.strip() if default_mode in VALID_MODES else "accept-edits"
        effort = default_effort.strip() if default_effort in VALID_EFFORTS else ""
        model = default_model.strip()
        desc = description.strip()
        instr = instructions.strip()

        base_slug = slugify_name(clean_name)
        projects_root = root_dir / "projects"
        projects_root.mkdir(parents=True, exist_ok=True)

        now = time.time()
        with self._lock, self._connect() as conn:
            existing = {
                row["slug"]
                for row in conn.execute("SELECT slug FROM projects").fetchall()
            }
            slug = base_slug
            counter = 2
            while slug in existing or (projects_root / slug).exists():
                # Allow reusing an empty/untracked folder only if slug isn't in DB?
                # Safer to always pick a fresh slug if either DB or disk already has it,
                # unless it's the initial seed for projects/default and not in DB.
                if slug == "default" and not existing and (projects_root / slug).is_dir():
                    break
                slug = f"{base_slug}-{counter}"
                counter += 1

            project_dir = projects_root / slug
            project_dir.mkdir(parents=True, exist_ok=True)
            rel_dir = f"projects/{slug}"

            cur = conn.execute(
                """
                INSERT INTO projects (
                    name, slug, dir_path, description, instructions,
                    conversation_id, session_status,
                    default_mode, default_model, default_effort,
                    skip_permissions, last_error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, NULL, 'idle', ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    clean_name,
                    slug,
                    rel_dir,
                    desc,
                    instr,
                    mode,
                    model,
                    effort,
                    1 if skip_permissions else 0,
                    now,
                    now,
                ),
            )
            project_id = cur.lastrowid

        project = self.get_project(int(project_id))
        assert project is not None
        return project

    def update_project(self, project_id: int, **fields: Any) -> dict[str, Any] | None:
        """Update allowed project metadata or session state fields."""
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in UPDATABLE_PROJECT_FIELDS:
                continue
            if key == "name":
                clean = str(value).strip()
                if not clean:
                    raise ValueError("Project name cannot be empty")
                updates[key] = clean
            elif key == "default_mode":
                val = str(value).strip()
                if val not in VALID_MODES:
                    raise ValueError(f"Invalid mode: {val}")
                updates[key] = val
            elif key == "default_effort":
                val = str(value).strip()
                if val not in VALID_EFFORTS:
                    raise ValueError(f"Invalid effort: {val}")
                updates[key] = val
            elif key == "skip_permissions":
                updates[key] = 1 if bool(value) else 0
            elif key in {"description", "instructions", "default_model", "last_error"}:
                updates[key] = str(value).strip()
            elif key == "conversation_id":
                updates[key] = str(value).strip() if value else None
            elif key == "session_status":
                updates[key] = str(value).strip()

        if not updates:
            return self.get_project(project_id)

        updates["updated_at"] = time.time()
        assignments = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [project_id]

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE projects SET {assignments} WHERE id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_project(project_id)

    def reset_session(
        self, project_id: int, clear_history: bool = False
    ) -> dict[str, Any] | None:
        """Clear the stored agy conversation_id (and optionally chat history)."""
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE projects
                SET conversation_id = NULL,
                    session_status = 'idle',
                    last_error = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (now, project_id),
            )
            if cur.rowcount == 0:
                return None
            if clear_history:
                conn.execute("DELETE FROM messages WHERE project_id = ?", (project_id,))
        return self.get_project(project_id)

    def delete_project(self, project_id: int) -> dict[str, Any] | None:
        """Delete a project (cascading messages) and return the deleted record."""
        project = self.get_project(project_id)
        if not project:
            return None
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return project

    def list_messages(self, project_id: int) -> list[dict[str, Any]]:
        """List all chat messages for a project in chronological order."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE project_id = ?
                ORDER BY id ASC
                """,
                (project_id,),
            ).fetchall()
            return [_row_to_message(r) for r in rows]

    def add_message(
        self,
        project_id: int,
        role: str,
        content: str,
        status: str = "done",
        steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Insert a new chat message and touch project.updated_at."""
        now = time.time()
        steps_json = json.dumps(steps or [], ensure_ascii=False)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (
                    project_id, role, content, steps_json, status, error_text, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, '', ?, ?)
                """,
                (project_id, role, content, steps_json, status, now, now),
            )
            msg_id = cur.lastrowid
            conn.execute(
                "UPDATE projects SET updated_at = ? WHERE id = ?",
                (now, project_id),
            )
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (msg_id,),
            ).fetchone()
            assert row is not None
            return _row_to_message(row)

    def update_message(
        self,
        message_id: int,
        content: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        status: str | None = None,
        error_text: str | None = None,
    ) -> dict[str, Any] | None:
        """Update an existing chat message's content, steps, status, or error_text."""
        updates: dict[str, Any] = {}
        if content is not None:
            updates["content"] = content
        if steps is not None:
            updates["steps_json"] = json.dumps(steps, ensure_ascii=False)
        if status is not None:
            updates["status"] = status
        if error_text is not None:
            updates["error_text"] = error_text
        if not updates:
            return None

        updates["updated_at"] = time.time()
        assignments = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [message_id]

        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE messages SET {assignments} WHERE id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            return _row_to_message(row) if row else None
