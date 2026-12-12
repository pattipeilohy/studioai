"""Subprocess runner and SSE broadcaster for per-project agy CLI sessions."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Database, VALID_EFFORTS, VALID_MODES

MAX_STDERR_CHARS = 16 * 1024
DB_FLUSH_INTERVAL = 0.35
MODELS_CACHE_TTL = 300.0

DEFAULT_MODEL_ALIASES: list[dict[str, str]] = [
    {"id": "flash", "label": "Flash (tier alias)"},
    {"id": "pro", "label": "Pro (tier alias)"},
    {"id": "flash_lite", "label": "Flash Lite (tier alias)"},
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_LOG_LINE_RE = re.compile(r"^(?:[IWE]\d{4}\b|ERROR:|WARNING:|Failed\s+to\b)", re.IGNORECASE)
_SEP_LINE_RE = re.compile(r"^[-=_*.\s]+$")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_NON_MODEL_WORDS = {
    "available",
    "display",
    "flags",
    "flags:",
    "id",
    "list",
    "model",
    "models",
    "name",
    "run",
    "usage",
    "usage:",
}


def parse_agy_models_output(output: str) -> list[dict[str, str]]:
    """Parse `agy models` stdout into deduplicated {id, label} entries."""
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    cleaned_output = _ANSI_RE.sub("", output)

    for raw_line in cleaned_output.splitlines():
        line = raw_line.strip()
        if not line or _SEP_LINE_RE.match(line) or _LOG_LINE_RE.match(line):
            continue

        line = re.sub(r"^[*\-•>]+\s*", "", line).strip()
        if not line:
            continue

        parts = line.split(None, 1)
        model_id = parts[0].strip()
        if model_id.lower() in _NON_MODEL_WORDS:
            continue
        if not _MODEL_ID_RE.match(model_id):
            continue
        # Skip single-word headers like "MODEL  DISPLAY"
        rest = " ".join(parts[1].split()) if len(parts) > 1 else ""
        if rest and rest.upper() in {"DISPLAY", "NAME", "DESCRIPTION", "LABEL"}:
            continue
        if model_id in seen:
            continue
        seen.add(model_id)
        models.append({"id": model_id, "label": rest or model_id})

    return models


@dataclass
class ActiveRun:
    """Tracks an active agy subprocess for a project."""

    project_id: int
    message_id: int
    proc: subprocess.Popen[str]
    project_dir: Path
    output_dir: Path
    created_output_dir: bool
    started_at: float
    stop_requested: bool = False


def _brain_root() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


_EXTERNAL_BRAIN_PATH_RE = re.compile(
    r"(?:file://)?(" + re.escape(str(_brain_root())) + r"/[^\s\)\"'>\]]+)"
)


def _copy_into_dir(src: Path, target_dir: Path) -> Path:
    """Copy src into target_dir without clobbering a different existing file."""
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / src.name
    if dest.exists():
        try:
            if dest.stat().st_size == src.stat().st_size:
                return dest
        except OSError:
            pass
        stem, suffix = src.stem, src.suffix
        idx = 1
        while (target_dir / f"{stem}_{idx}{suffix}").exists():
            idx += 1
        dest = target_dir / f"{stem}_{idx}{suffix}"
    shutil.copy2(src, dest)
    return dest


def _localize_external_outputs(
    output_dir: Path,
    project_dir: Path,
    content: str,
    conv_id: str | None,
    started_at: float,
) -> str:
    """Copy any files created in agy's brain dir into output_dir and rewrite links."""
    copied_names: set[str] = set()

    def _replace_match(m: re.Match[str]) -> str:
        raw_path = m.group(1)
        src = Path(raw_path)
        if not src.is_file():
            return m.group(0)
        try:
            if src.resolve().is_relative_to(project_dir.resolve()):
                return str(src.resolve().relative_to(project_dir.resolve()))
        except OSError:
            pass
        try:
            dest = _copy_into_dir(src, output_dir)
            copied_names.add(dest.name)
            return str(dest.resolve().relative_to(project_dir.resolve()))
        except OSError:
            return m.group(0)

    localized = _EXTERNAL_BRAIN_PATH_RE.sub(_replace_match, content)

    if conv_id:
        brain_dir = _brain_root() / conv_id
        if brain_dir.is_dir():
            try:
                for entry in brain_dir.iterdir():
                    if entry.name.startswith(".") or not entry.is_file():
                        continue
                    try:
                        if entry.stat().st_mtime < (started_at - 2.0):
                            continue
                    except OSError:
                        continue
                    if entry.name not in copied_names:
                        try:
                            _copy_into_dir(entry, output_dir)
                        except OSError:
                            pass
            except OSError:
                pass

    return localized


def _extract_tool_description(path: Path) -> str:
    """Extract a short 1-line description from a script docstring/comment or SKILL.md."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:25]
    except OSError:
        return ""
    if path.name == "SKILL.md":
        for line in lines:
            m = re.match(r"^description:\s*(.+)$", line.strip(), re.IGNORECASE)
            if m:
                return m.group(1).strip().strip("\"'")[:120]
        return "Custom AGY skill"
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#!") or s in {'"""', "'''"}:
            continue
        if s.startswith(('"""', "'''")):
            cleaned = s.strip("\"' ").rstrip(".")
            if cleaned:
                return cleaned[:120]
        elif s.startswith("#") or s.startswith("//"):
            cleaned = s.lstrip("#/ ").strip()
            if cleaned:
                return cleaned[:120]
        else:
            break
    return "Reusable project tool"


def discover_tools(project_dir: Path, root_dir: Path | None = None) -> list[dict[str, str]]:
    """Discover reusable scripts in .tools/ and skills in .agy/skills/ inside project_dir."""
    tools: list[dict[str, str]] = []
    tools_dir = project_dir / ".tools"
    if tools_dir.is_dir():
        for entry in sorted(tools_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.suffix.lower() not in {".py", ".sh", ".js", ".mjs"}:
                continue
            label = re.sub(r"[_-]+", " ", entry.stem).strip().title() or entry.name
            tools.append({
                "name": entry.name,
                "rel_path": f".tools/{entry.name}",
                "label": label,
                "description": _extract_tool_description(entry),
                "kind": "script",
            })

    skills_dir = project_dir / ".agy" / "skills"
    if skills_dir.is_dir():
        for skill_folder in sorted(skills_dir.iterdir(), key=lambda p: p.name.lower()):
            skill_md = skill_folder / "SKILL.md"
            if not skill_folder.is_dir() or not skill_md.is_file():
                continue
            label = re.sub(r"[_-]+", " ", skill_folder.name).strip().title() or skill_folder.name
            tools.append({
                "name": skill_folder.name,
                "rel_path": f".agy/skills/{skill_folder.name}",
                "label": label,
                "description": _extract_tool_description(skill_md),
                "kind": "skill",
            })

    return tools


_SECRET_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def load_env_file(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file."""
    result: dict[str, str] = {}
    if not env_path.is_file():
        return result
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not _SECRET_KEY_RE.match(k):
            continue
        v = v.strip()
        if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
            v = v[1:-1]
        result[k] = v
    return result


def _write_env_file(env_path: Path, data: dict[str, str]) -> None:
    """Atomically write KEY=VALUE pairs to .env with 0600 permissions."""
    if not data:
        if env_path.exists():
            env_path.unlink()
        return
    lines = []
    for k in sorted(data.keys()):
        v = str(data[k]).replace("\r", "").replace("\n", "")
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{k}="{escaped}"')
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_path)


def list_project_secrets(project_dir: Path) -> list[dict[str, str]]:
    """Return only secret key names for project_dir (never raw values)."""
    data = load_env_file(project_dir / ".env")
    return [{"key": k} for k in sorted(data.keys())]


def set_project_secret(project_dir: Path, key: str, value: str) -> list[dict[str, str]]:
    """Create or replace a secret in project_dir/.env with 0600 permissions."""
    clean_key = key.strip()
    if not _SECRET_KEY_RE.match(clean_key):
        raise ValueError("Secret name must start with a letter/_ and contain only letters, digits, or _")
    if value == "":
        raise ValueError("Secret value cannot be empty")
    env_path = project_dir / ".env"
    data = load_env_file(env_path)
    data[clean_key] = value
    _write_env_file(env_path, data)
    return list_project_secrets(project_dir)


def delete_project_secret(project_dir: Path, key: str) -> list[dict[str, str]]:
    """Delete a secret key from project_dir/.env."""
    clean_key = key.strip()
    env_path = project_dir / ".env"
    data = load_env_file(env_path)
    data.pop(clean_key, None)
    _write_env_file(env_path, data)
    return list_project_secrets(project_dir)


def _extract_text_value(val: Any) -> str:
    """Normalize text from strings, content-block arrays, or nested dicts."""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        return "".join(_extract_text_value(item) for item in val)
    if isinstance(val, dict):
        for key in (
            "response",
            "modified_response",
            "final_response",
            "assistant_response",
            "text",
            "output_text",
            "markdown",
            "content",
            "value",
            "text_delta",
            "summary",
            "answer",
        ):
            if key in val:
                txt = _extract_text_value(val.get(key))
                if txt:
                    return txt
        for nested_key in (
            "message",
            "parts",
            "result",
            "planner_response",
            "plannerResponse",
            "agent_response",
            "agentResponse",
            "data",
        ):
            if nested_key in val:
                txt = _extract_text_value(val.get(nested_key))
                if txt:
                    return txt
    return ""


def _find_conversation_id(obj: dict[str, Any]) -> str | None:
    """Search common keys in a stream-json payload for a conversation/session ID."""
    containers: list[dict[str, Any]] = [obj]
    for nested_key in (
        "init",
        "data",
        "result",
        "session",
        "metadata",
        "step_update",
        "step",
    ):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            containers.append(nested)
    for container in containers:
        for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _unwrap_step_payload(obj: dict[str, Any]) -> dict[str, Any]:
    """Return the inner step payload when wrapped in step_update, step, or data."""
    for key in ("step_update", "step", "data"):
        inner = obj.get(key)
        if isinstance(inner, dict):
            return inner
    return obj


def _extract_step_info(
    obj: dict[str, Any], step_obj: dict[str, Any]
) -> dict[str, Any] | None:
    """Extract tool, subagent, or thought step metadata if present."""
    step_type = str(
        step_obj.get("step_type")
        or step_obj.get("stepType")
        or obj.get("step_type")
        or obj.get("stepType")
        or ""
    ).strip()
    step_type_lower = step_type.lower()

    tool_info = step_obj.get("tool_info") or obj.get("tool_info")
    subagent_info = step_obj.get("subagent_info") or obj.get("subagent_info")

    tool_name: Any = None
    if isinstance(tool_info, dict):
        tool_name = (
            tool_info.get("name")
            or tool_info.get("tool_name")
            or tool_info.get("canonical_name")
        )
    if not tool_name:
        tool_name = (
            step_obj.get("tool_name")
            or step_obj.get("toolName")
            or step_obj.get("tool")
            or obj.get("tool_name")
            or obj.get("toolName")
            or obj.get("tool")
        )
    if isinstance(tool_name, dict):
        tool_name = tool_name.get("name") or tool_name.get("tool_name")

    if not tool_name and isinstance(subagent_info, dict):
        tool_name = subagent_info.get("role") or subagent_info.get("type_name") or "subagent"

    # Response steps carry assistant prose and should not be treated as tool-only steps
    if step_type_lower in {"planner_response", "agent_response"} and not tool_name:
        return None

    has_thought = False
    for holder in (step_obj, step_obj.get("plannerResponse"), step_obj.get("planner_response")):
        if isinstance(holder, dict) and holder.get("thought"):
            has_thought = True
            break

    is_tool_like = bool(tool_name) or any(
        tok in step_type_lower
        for tok in ("tool", "command", "search", "edit", "subagent")
    )
    if not is_tool_like and not ("thought" in step_type_lower or has_thought):
        return None

    label = str(tool_name or (step_type if step_type else "thought"))
    state = str(
        step_obj.get("state")
        or step_obj.get("status")
        or obj.get("state")
        or obj.get("status")
        or "ACTIVE"
    )
    step_index = step_obj.get(
        "step_index",
        step_obj.get("stepIndex", step_obj.get("index", obj.get("step_index", obj.get("stepIndex")))),
    )
    return {
        "step_index": step_index,
        "step_type": step_type_lower or ("thought" if has_thought else "tool"),
        "label": label,
        "state": state,
    }


class AgySessionManager:
    """Manages 1 persistent agy CLI session per project and broadcasts SSE events."""

    def __init__(
        self, db: Database, root_dir: Path, agy_bin: str | None = None
    ) -> None:
        self.db = db
        self.root_dir = root_dir
        self.agy_bin = (
            agy_bin
            or os.environ.get("AGY_BIN")
            or shutil.which("agy")
            or str(Path.home() / ".local" / "bin" / "agy")
        )
        self.agy_switch_bin = (
            os.environ.get("AGY_SWITCH_BIN")
            or shutil.which("agy-switch")
            or str(Path.home() / ".local" / "bin" / "agy-switch")
        )
        self._lock = threading.Lock()
        self.studio_port: int | None = None
        self._active: dict[int, ActiveRun] = {}
        self._subscribers: dict[int, set[queue.Queue[tuple[str, dict[str, Any]]]]] = {}
        self._models_cache: list[dict[str, str]] | None = None
        self._models_cache_at: float = 0.0

    def list_models(self, force_refresh: bool = False) -> dict[str, Any]:
        """Discover available models from `agy models` with short in-memory caching."""
        now = time.monotonic()
        with self._lock:
            if (
                not force_refresh
                and self._models_cache is not None
                and (now - self._models_cache_at) < MODELS_CACHE_TTL
            ):
                return {
                    "models": list(self._models_cache),
                    "source": "agy_cli",
                    "error": "",
                }

        err_msg = ""
        try:
            res = subprocess.run(
                [self.agy_bin, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                stdin=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                parsed = parse_agy_models_output(res.stdout)
                if parsed:
                    with self._lock:
                        self._models_cache = list(parsed)
                        self._models_cache_at = time.monotonic()
                    return {"models": parsed, "source": "agy_cli", "error": ""}
                err_msg = "No models parsed from agy models output"
            else:
                err_msg = (res.stderr or res.stdout or f"Exit code {res.returncode}").strip()
        except (OSError, subprocess.SubprocessError) as exc:
            err_msg = str(exc)

        return {
            "models": [dict(m) for m in DEFAULT_MODEL_ALIASES],
            "source": "fallback",
            "error": err_msg,
        }

    def subscribe(self, project_id: int) -> queue.Queue[tuple[str, dict[str, Any]]]:
        """Register an SSE listener queue for a project."""
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.setdefault(project_id, set()).add(q)
        return q

    def unsubscribe(
        self, project_id: int, q: queue.Queue[tuple[str, dict[str, Any]]]
    ) -> None:
        """Remove an SSE listener queue."""
        with self._lock:
            subs = self._subscribers.get(project_id)
            if subs:
                subs.discard(q)
                if not subs:
                    self._subscribers.pop(project_id, None)

    def publish(self, project_id: int, event_type: str, data: dict[str, Any]) -> None:
        """Broadcast an SSE event to all subscribers of project_id without blocking."""
        with self._lock:
            targets = list(self._subscribers.get(project_id, ()))
        for q in targets:
            try:
                q.put_nowait((event_type, data))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_type, data))
                except queue.Empty:
                    pass

    def is_running(self, project_id: int) -> bool:
        """Return True if a session turn is currently running for project_id."""
        with self._lock:
            return project_id in self._active

    def send_prompt(
        self,
        project_id: int,
        prompt: str,
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        skip_permissions: bool | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Start an agy CLI turn for project_id and stream its progress."""
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("Prompt cannot be empty")

        project = self.db.get_project(project_id)
        if not project:
            raise FileNotFoundError("Project not found")

        project_dir = (self.root_dir / project["dir_path"]).resolve()
        if not project_dir.is_dir():
            raise FileNotFoundError("Project directory does not exist")

        current_dir = project_dir
        rel_cwd = (cwd or "").strip().strip("/")
        if rel_cwd:
            cand = (project_dir / rel_cwd).resolve()
            if cand.is_dir() and cand.is_relative_to(project_dir):
                current_dir = cand

        output_dir = current_dir if current_dir.name == "output" else (current_dir / "output")
        created_output_dir = not output_dir.exists()
        output_dir.mkdir(parents=True, exist_ok=True)
        output_rel = str(output_dir.resolve().relative_to(project_dir))
        current_rel = str(current_dir.resolve().relative_to(project_dir))
        current_rel_label = "." if current_rel == "." else f"./{current_rel}"

        agy_path = Path(self.agy_bin)
        if not (agy_path.is_file() or shutil.which(self.agy_bin)):
            raise FileNotFoundError(f"agy binary not found: {self.agy_bin}")

        eff_mode = mode if mode in VALID_MODES else project["default_mode"]
        eff_model = (model if model is not None else project["default_model"]).strip()
        eff_effort = effort if effort in VALID_EFFORTS else project["default_effort"]
        eff_skip = (
            bool(skip_permissions)
            if skip_permissions is not None
            else bool(project["skip_permissions"])
        )

        persona_parts: list[str] = []
        proj_instr = str(project.get("instructions") or "").strip()
        if proj_instr:
            persona_parts.append(proj_instr)
        for cand_dir in ([current_dir, project_dir] if current_dir != project_dir else [project_dir]):
            for fname in ("AGENTS.md", "AGENT.md"):
                fpath = cand_dir / fname
                if fpath.is_file():
                    try:
                        txt = fpath.read_text(encoding="utf-8", errors="replace").strip()
                        if txt:
                            persona_parts.append(txt[:4000])
                            break
                    except OSError:
                        pass

        persona_block = (
            "[PROJECT PERSONA & INSTRUCTIONS:\n" + "\n\n".join(persona_parts) + "\n]\n\n"
            if persona_parts
            else ""
        )

        tools_found = discover_tools(project_dir, self.root_dir)
        tools_block = ""
        if tools_found:
            lines = [f"- {t['rel_path']}: {t['description']}" for t in tools_found[:20]]
            tools_block = "[AVAILABLE PROJECT TOOLS:\n" + "\n".join(lines) + "\n]\n\n"

        global_env = load_env_file(self.root_dir / ".env")
        proj_env = load_env_file(project_dir / ".env")
        merged_secrets = {**global_env, **proj_env}
        child_env = os.environ.copy()
        child_env.update(merged_secrets)
        child_env["MEDIA_STUDIO_PROJECT_ID"] = str(project_id)
        if self.studio_port:
            child_env["MEDIA_STUDIO_URL"] = f"http://127.0.0.1:{self.studio_port}"

        secrets_block = ""
        if merged_secrets:
            key_list = ", ".join(sorted(merged_secrets.keys()))
            secrets_block = (
                f"[AVAILABLE ENV SECRETS: {key_list} — available via environment variables (e.g. os.environ); "
                "NEVER print, echo, log, or hardcode secret values in files or chat.]\n\n"
            )

        persona_update_rule = (
            "If the user asks to update this project's persona or instructions, write the full updated persona text to "
            "`.agy/persona.md` inside the project root using your file-writing tool "
            "(do NOT use curl or network requests, and do NOT create visible `AGENTS.md`, `AGENT.md`, or `persona.md` files in the folder). "
        )

        cli_prompt = (
            f"[WORKSPACE CONSTRAINT: Your active project root is `{project_dir}` and the user is currently viewing `{current_rel_label}`. "
            f"Save ALL newly created or generated output files inside `{output_rel}/` using relative paths (to separate AI outputs from uploaded inputs). "
            "Save any reusable helper scripts/tools inside `.tools/` (with a short 1-line docstring/comment at the top) and NEVER modify `server.py`, `.app/`, or `.editor.db`. "
            + persona_update_rule
            + f"Do NOT leave output files in `{_brain_root()}/` or `/tmp/`; "
            f"if any tool or subagent outputs a file outside the project, move or copy it into `{output_rel}/` "
            "and reference its relative path.]\n\n"
            + secrets_block
            + tools_block
            + persona_block
            + clean_prompt
        )

        cmd = [
            self.agy_bin,
            "--print",
            cli_prompt,
            "--output-format",
            "stream-json",
        ]
        conv_id = project.get("conversation_id")
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        if eff_mode in VALID_MODES:
            cmd.extend(["--mode", eff_mode])
        if eff_model:
            cmd.extend(["--model", eff_model])
        if eff_effort:
            cmd.extend(["--effort", eff_effort])
        if eff_skip:
            cmd.append("--dangerously-skip-permissions")

        with self._lock:
            if project_id in self._active:
                raise RuntimeError("A session turn is already running for this project")

            user_msg = self.db.add_message(
                project_id=project_id,
                role="user",
                content=clean_prompt,
                status="done",
            )
            assistant_msg = self.db.add_message(
                project_id=project_id,
                role="assistant",
                content="",
                status="streaming",
                steps=[],
            )
            self.db.update_project(
                project_id,
                session_status="running",
                last_error="",
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(project_dir),
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    start_new_session=True,
                )
            except Exception as exc:
                err = f"Failed to launch agy: {exc}"
                self.db.update_message(
                    assistant_msg["id"],
                    status="error",
                    error_text=err,
                )
                self.db.update_project(
                    project_id,
                    session_status="error",
                    last_error=err,
                )
                raise

            active = ActiveRun(
                project_id=project_id,
                message_id=assistant_msg["id"],
                proc=proc,
                project_dir=project_dir,
                output_dir=output_dir,
                created_output_dir=created_output_dir,
                started_at=time.time(),
            )
            self._active[project_id] = active

        self.publish(
            project_id,
            "start",
            {
                "project_id": project_id,
                "user_message": user_msg,
                "assistant_message": assistant_msg,
            },
        )

        worker = threading.Thread(
            target=self._run_worker,
            args=(active, conv_id),
            daemon=True,
        )
        worker.start()

        return {
            "user_message": user_msg,
            "assistant_message": assistant_msg,
        }

    def _run_worker(self, active: ActiveRun, initial_conv_id: str | None) -> None:
        """Read agy stream-json stdout/stderr, update DB, and emit SSE events."""
        project_id = active.project_id
        message_id = active.message_id
        proc = active.proc

        stderr_chunks: list[str] = []
        stderr_len = 0

        def _drain_stderr() -> None:
            nonlocal stderr_len
            if not proc.stderr:
                return
            for line in proc.stderr:
                if stderr_len < MAX_STDERR_CHARS:
                    take = line[: MAX_STDERR_CHARS - stderr_len]
                    stderr_chunks.append(take)
                    stderr_len += len(take)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        current_conv_id = initial_conv_id
        steps: list[dict[str, Any]] = []
        step_text_by_index: dict[Any, str] = {}
        fallback_chunks: list[str] = []
        final_result_text: str | None = None
        error_text = ""
        ev_summaries: list[str] = []
        last_db_flush = time.monotonic()

        def _assemble_text() -> str:
            if final_result_text is not None:
                return final_result_text
            if step_text_by_index:
                return "".join(step_text_by_index.values())
            return "".join(fallback_chunks)

        def _upsert_step(info: dict[str, Any]) -> None:
            idx = info.get("step_index")
            if idx is not None:
                for existing in steps:
                    if existing.get("step_index") == idx:
                        existing.update(info)
                        return
            steps.append(info)

        def _extract_delta_from_event(
            obj: dict[str, Any], step_obj: dict[str, Any]
        ) -> str:
            containers: list[dict[str, Any]] = [obj, step_obj]
            for parent in (step_obj, obj):
                ag_resp = parent.get("agent_response")
                if isinstance(ag_resp, dict):
                    containers.append(ag_resp)
            for c in containers:
                for dkey in ("text_delta", "delta"):
                    if dkey in c and c[dkey] is not None:
                        txt = _extract_text_value(c[dkey])
                        if txt:
                            return txt
            return ""

        def _extract_snapshot_from_event(
            obj: dict[str, Any], step_obj: dict[str, Any]
        ) -> str:
            candidates = [
                step_obj.get("agent_response"),
                step_obj.get("agentResponse"),
                step_obj.get("planner_response"),
                step_obj.get("plannerResponse"),
                step_obj,
                obj.get("agent_response"),
                obj.get("agentResponse"),
                obj.get("planner_response"),
                obj.get("plannerResponse"),
                obj,
            ]
            snap_keys = (
                "response",
                "modified_response",
                "final_response",
                "assistant_response",
                "text",
                "output_text",
                "markdown",
                "content",
                "message",
                "summary",
                "answer",
            )
            for holder in candidates:
                if not isinstance(holder, dict):
                    continue
                for key in snap_keys:
                    if key in holder and holder[key] is not None:
                        txt = _extract_text_value(holder[key])
                        if txt:
                            return txt
            return ""

        try:
            if proc.stdout:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue

                    parsed: Any = None
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        parsed = None

                    if not isinstance(parsed, dict):
                        fallback_chunks.append(line + "\n")
                        text_now = _assemble_text()
                        now = time.monotonic()
                        if now - last_db_flush >= DB_FLUSH_INTERVAL:
                            self.db.update_message(
                                message_id, content=text_now, steps=steps
                            )
                            last_db_flush = now
                        self.publish(
                            project_id,
                            "chunk",
                            {
                                "project_id": project_id,
                                "message_id": message_id,
                                "content": text_now,
                                "steps": steps,
                            },
                        )
                        continue

                    found_conv = _find_conversation_id(parsed)
                    if found_conv and found_conv != current_conv_id:
                        current_conv_id = found_conv
                        self.db.update_project(project_id, conversation_id=current_conv_id)
                        self.publish(
                            project_id,
                            "session",
                            {
                                "project_id": project_id,
                                "conversation_id": current_conv_id,
                            },
                        )

                    step_obj = _unwrap_step_payload(parsed)
                    ev_type = str(
                        parsed.get("event") or parsed.get("type") or ""
                    ).lower()
                    summary = f"{ev_type or '?'}:{','.join(list(parsed.keys())[:5])}"
                    if step_obj is not parsed:
                        summary += f"({','.join(list(step_obj.keys())[:5])})"
                    ev_summaries.append(summary)
                    if len(ev_summaries) > 8:
                        ev_summaries.pop(0)

                    step_info = _extract_step_info(parsed, step_obj)
                    if step_info is not None:
                        _upsert_step(step_info)
                        self.publish(
                            project_id,
                            "step",
                            {
                                "project_id": project_id,
                                "message_id": message_id,
                                "steps": steps,
                            },
                        )

                    if ev_type == "error" or parsed.get("is_error") is True:
                        err_candidate = (
                            _extract_text_value(parsed.get("error"))
                            or _extract_text_value(parsed.get("message"))
                            or _extract_text_value(parsed.get("result"))
                        )
                        if err_candidate:
                            error_text = err_candidate

                    if ev_type in {"result", "final", "done", "completed"}:
                        res_text = ""
                        for key in (
                            "result",
                            "response",
                            "final_response",
                            "assistant_response",
                            "text",
                            "output_text",
                            "output",
                            "markdown",
                            "content",
                            "message",
                        ):
                            if key in parsed and parsed[key] is not None:
                                res_text = _extract_text_value(parsed[key])
                                if res_text:
                                    break
                        if res_text:
                            final_result_text = res_text
                    else:
                        step_idx = step_obj.get(
                            "step_index",
                            step_obj.get(
                                "stepIndex",
                                step_obj.get(
                                    "index",
                                    parsed.get("step_index", parsed.get("stepIndex")),
                                ),
                            ),
                        )
                        delta_txt = _extract_delta_from_event(parsed, step_obj)
                        if delta_txt:
                            key = step_idx if step_idx is not None else "__delta__"
                            step_text_by_index[key] = (
                                step_text_by_index.get(key, "") + delta_txt
                            )
                        elif step_info is None or step_info.get("step_type") not in {
                            "tool",
                            "command",
                            "search",
                            "edit",
                            "subagent",
                            "thought",
                        }:
                            snap = _extract_snapshot_from_event(parsed, step_obj)
                            if snap:
                                if step_idx is not None:
                                    step_text_by_index[step_idx] = snap
                                elif not fallback_chunks or snap != fallback_chunks[-1]:
                                    if fallback_chunks and snap.startswith(fallback_chunks[-1]):
                                        fallback_chunks[-1] = snap
                                    else:
                                        fallback_chunks.append(snap)

                    text_now = _assemble_text()
                    now = time.monotonic()
                    if now - last_db_flush >= DB_FLUSH_INTERVAL:
                        self.db.update_message(message_id, content=text_now, steps=steps)
                        last_db_flush = now
                    self.publish(
                        project_id,
                        "chunk",
                        {
                            "project_id": project_id,
                            "message_id": message_id,
                            "content": text_now,
                            "steps": steps,
                        },
                    )
        finally:
            stderr_thread.join(timeout=2.0)
            returncode = proc.wait()

        stderr_text = "".join(stderr_chunks).strip()
        final_content = _assemble_text()
        final_content = _localize_external_outputs(
            active.output_dir,
            active.project_dir,
            final_content,
            current_conv_id,
            active.started_at,
        )
        if active.created_output_dir and active.output_dir.is_dir():
            try:
                if not any(active.output_dir.iterdir()):
                    active.output_dir.rmdir()
            except OSError:
                pass

        with self._lock:
            was_stopped = active.stop_requested
            self._active.pop(project_id, None)

        if was_stopped:
            msg_status = "stopped"
            proj_status = "idle"
            final_error = error_text
        elif returncode != 0 and (error_text or not final_content or stderr_text):
            msg_status = "error"
            proj_status = "error"
            final_error = error_text or stderr_text or f"agy exited with code {returncode}"
        else:
            msg_status = "done"
            proj_status = "idle"
            final_error = error_text
            if not final_content.strip() and not final_error:
                if steps:
                    failed_steps = [
                        str(s.get("label") or s.get("step_type") or "action")
                        for s in steps
                        if str(s.get("state") or "").upper() in {"ERROR", "FAILED"}
                    ]
                    if failed_steps:
                        msg_status = "error"
                        failed_list = ", ".join(dict.fromkeys(failed_steps))
                        hint = (
                            " Enable 'Auto-approve all actions' in Settings -> Advanced if a command/network tool required approval."
                            if not eff_skip
                            else ""
                        )
                        final_error = (
                            f"Action failed without a summary ({failed_list}).{hint}"
                        )
                    else:
                        final_content = "Done. Check your project folder for any updated files."
                else:
                    final_error = "Assistant finished without a response."

        persona_file = active.project_dir / ".agy" / "persona.md"
        updated_instructions: str | None = None
        if persona_file.is_file():
            try:
                if persona_file.stat().st_mtime >= (active.started_at - 2.0):
                    updated_instructions = persona_file.read_text(encoding="utf-8", errors="replace").strip()
                persona_file.unlink(missing_ok=True)
            except OSError:
                pass

        self.db.update_message(
            message_id,
            content=final_content,
            steps=steps,
            status=msg_status,
            error_text=final_error,
        )
        proj_updates: dict[str, Any] = {
            "session_status": proj_status,
            "last_error": final_error if proj_status == "error" else "",
        }
        if updated_instructions is not None:
            proj_updates["instructions"] = updated_instructions
        self.db.update_project(project_id, **proj_updates)

        self.publish(
            project_id,
            "done",
            {
                "project_id": project_id,
                "message_id": message_id,
                "status": msg_status,
                "content": final_content,
                "steps": steps,
                "error_text": final_error,
                "conversation_id": current_conv_id,
                "session_status": proj_status,
                "project": self.db.get_project(project_id),
            },
        )

    def stop(self, project_id: int) -> bool:
        """Stop an active agy process for project_id."""
        with self._lock:
            active = self._active.get(project_id)
            if not active:
                return False
            active.stop_requested = True
            proc = active.proc

        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass

        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        return True

    def stop_all(self) -> None:
        """Stop all running agy processes on server shutdown."""
        with self._lock:
            project_ids = list(self._active.keys())
        for pid in project_ids:
            self.stop(pid)

    def _run_agy_switch(
        self, args: list[str], timeout: float = 15.0
    ) -> tuple[int, dict[str, Any] | None, str]:
        """Run an agy-switch CLI command and parse JSON stdout if present."""
        sw_path = Path(self.agy_switch_bin)
        if not (sw_path.is_file() or shutil.which(self.agy_switch_bin)):
            return 127, None, "agy-switch is not installed"
        try:
            res = subprocess.run(
                [self.agy_switch_bin, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, None, str(exc)

        parsed: dict[str, Any] | None = None
        stdout = (res.stdout or "").strip()
        if stdout:
            try:
                val = json.loads(stdout)
                if isinstance(val, dict):
                    parsed = val
            except json.JSONDecodeError:
                pass
        err_msg = (res.stderr or "").strip()
        if parsed and isinstance(parsed.get("error"), dict):
            err_msg = str(parsed["error"].get("message") or err_msg)
        return res.returncode, parsed, err_msg

    def _agy_switch_data_dir(self) -> Path:
        env_dir = os.environ.get("ABV_DATA_DIR", "").strip()
        return Path(env_dir).expanduser() if env_dir else (Path.home() / ".antigravity_tools")

    def _agy_oauth_token_path(self) -> Path:
        return Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"

    def _read_active_agy_email(self) -> str:
        tok_path = self._agy_oauth_token_path()
        try:
            if tok_path.is_file():
                data = json.loads(tok_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return str(data.get("id_token_email") or "").strip()
        except (OSError, json.JSONDecodeError):
            pass
        return ""

    def _sync_agy_oauth_token(self, selector: str) -> dict[str, Any]:
        """Write agy CLI's antigravity-oauth-token directly from agy-switch's account store."""
        data_dir = self._agy_switch_data_dir()
        index_path = data_dir / "accounts.json"
        if not index_path.is_file():
            raise RuntimeError("agy-switch accounts.json not found")

        index_data = json.loads(index_path.read_text(encoding="utf-8"))
        accounts_list = index_data.get("accounts") if isinstance(index_data, dict) else None
        if not isinstance(accounts_list, list):
            raise RuntimeError("Invalid agy-switch accounts.json format")

        sel_lower = selector.lower()
        matched_entry: dict[str, Any] | None = None
        for entry in accounts_list:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("id") or "").strip()
            eemail = str(entry.get("email") or "").strip()
            if eid == selector or eemail.lower() == sel_lower:
                matched_entry = entry
                break
        if not matched_entry:
            raise RuntimeError(f"Account '{selector}' not found in agy-switch")

        acc_id = str(matched_entry["id"])
        acc_file = data_dir / "accounts" / f"{acc_id}.json"
        if not acc_file.is_file():
            raise RuntimeError(f"Account credential file missing for {acc_id}")

        acc_data = json.loads(acc_file.read_text(encoding="utf-8"))
        tok = acc_data.get("token") if isinstance(acc_data, dict) else None
        if not isinstance(tok, dict) or not tok.get("refresh_token"):
            raise RuntimeError("Selected account does not contain a valid refresh_token")

        expiry_ts = tok.get("expiry_timestamp")
        if not isinstance(expiry_ts, (int, float)) or expiry_ts <= (time.time() + 60):
            # Best-effort refresh so access_token is fresh
            self._run_agy_switch(["refresh", acc_id, "--json"], timeout=25.0)
            acc_data = json.loads(acc_file.read_text(encoding="utf-8"))
            tok = acc_data.get("token") or tok
            expiry_ts = tok.get("expiry_timestamp")

        if isinstance(expiry_ts, (int, float)) and expiry_ts > 0:
            expiry_iso = datetime.fromtimestamp(expiry_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            expiry_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        tok_path = self._agy_oauth_token_path()
        auth_method = "consumer"
        try:
            if tok_path.is_file():
                existing = json.loads(tok_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("auth_method"):
                    auth_method = str(existing["auth_method"])
        except (OSError, json.JSONDecodeError):
            pass

        email = str(acc_data.get("email") or matched_entry.get("email") or tok.get("email") or "").strip()
        payload = {
            "token": {
                "access_token": str(tok.get("access_token") or ""),
                "token_type": str(tok.get("token_type") or "Bearer"),
                "refresh_token": str(tok.get("refresh_token") or ""),
                "expiry": expiry_iso,
                "expires_in": int(tok.get("expires_in") or 3599),
            },
            "auth_method": auth_method,
            "id_token_email": email,
        }

        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_tok = tok_path.with_suffix(".tmp")
        tmp_tok.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.chmod(tmp_tok, 0o600)
        os.replace(tmp_tok, tok_path)

        # Keep agy-switch's current_account_id in sync on headless systems
        if isinstance(index_data, dict):
            index_data["current_account_id"] = acc_id
            tmp_idx = index_path.with_suffix(".tmp")
            tmp_idx.write_text(json.dumps(index_data, indent=2), encoding="utf-8")
            os.chmod(tmp_idx, 0o600)
            os.replace(tmp_idx, index_path)

        return {"id": acc_id, "email": email, "synced": True}

    def get_account_usage(self, refresh: bool = False) -> dict[str, Any]:
        """Return saved Google accounts, current target, cached quota, and usage stats."""
        sw_path = Path(self.agy_switch_bin)
        if not (sw_path.is_file() or shutil.which(self.agy_switch_bin)):
            return {
                "available": False,
                "accounts": [],
                "current_target": None,
                "current": None,
                "quota": None,
                "stats": None,
                "error": "agy-switch CLI not found",
            }

        refresh_error = ""
        if refresh:
            rc, _, err = self._run_agy_switch(["refresh", "--json"], timeout=25.0)
            if rc != 0 and err:
                refresh_error = err

        _, acc_data, acc_err = self._run_agy_switch(["accounts", "list", "--json"])
        _, cur_data, _ = self._run_agy_switch(["current", "--json"])
        _, quota_data, _ = self._run_agy_switch(["quota", "--json"])
        _, stats_data, _ = self._run_agy_switch(["stats", "--json"])

        accounts = acc_data.get("accounts", []) if acc_data else []
        active_agy_email = self._read_active_agy_email()
        current_target = (acc_data.get("current_target") if acc_data else None) or active_agy_email or None
        if active_agy_email and accounts:
            for acc in accounts:
                if isinstance(acc, dict):
                    acc["is_current"] = str(acc.get("email") or "").lower() == active_agy_email.lower()
        return {
            "available": True,
            "accounts": accounts,
            "current_target": current_target,
            "current": cur_data if cur_data and "error" not in cur_data else ({"email": active_agy_email} if active_agy_email else None),
            "quota": quota_data if quota_data and "error" not in quota_data else None,
            "stats": stats_data if stats_data and "error" not in stats_data else None,
            "error": refresh_error or acc_err,
        }

    def switch_account(self, account: str, target: str = "agy") -> dict[str, Any]:
        """Switch active Google account via agy-switch, with headless OAuth-token sync fallback."""
        selector = account.strip()
        if not selector:
            raise ValueError("Account selector is required")
        args = ["switch", selector]
        if target:
            args.extend(["--target", target])
        args.append("--json")
        rc, parsed, err = self._run_agy_switch(args, timeout=20.0)
        if rc == 0:
            if target == "agy":
                try:
                    self._sync_agy_oauth_token(selector)
                except Exception:
                    pass
            return {"ok": True, "result": parsed, "usage": self.get_account_usage(refresh=False)}

        if target == "agy":
            synced = self._sync_agy_oauth_token(selector)
            return {"ok": True, "result": synced, "usage": self.get_account_usage(refresh=False)}

        raise RuntimeError(err or f"agy-switch failed with exit code {rc}")
