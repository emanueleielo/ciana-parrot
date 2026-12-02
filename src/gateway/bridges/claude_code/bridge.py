"""Claude Code bridge - browse projects/conversations and run Claude Code from Telegram."""

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx

from ....config import AppConfig
from ....events import (
    TextEvent,
    ThinkingEvent,
    ToolCallEvent,
    extract_tool_result_text,
    summarize_tool_input,
)
from ....store import JsonStore

logger = logging.getLogger(__name__)


@dataclass
class CCResponse:
    """Parsed response from Claude Code CLI.

    Either contains structured events (normal response) or an error string.
    """
    events: list = field(default_factory=list)
    error: str = ""


# --- Domain types ---

@dataclass
class ConversationInfo:
    session_id: str
    first_message: str
    timestamp: datetime
    message_count: int
    git_branch: str = ""


@dataclass
class ProjectInfo:
    encoded_name: str
    real_path: str
    display_name: str
    conversation_count: int
    last_activity: Optional[datetime] = None


@dataclass
class UserSession:
    mode: str = "ciana"
    active_project: Optional[str] = None
    active_project_path: Optional[str] = None
    active_session_id: Optional[str] = None
    active_model: Optional[str] = None
    active_effort: Optional[str] = None


_CMD_MSG_RE = re.compile(r"<command-message>([\w/-]+)</command-message>")


def _clean_preview(text: str) -> str:
    """Clean raw JSONL user content into a readable conversation preview."""
    m = _CMD_MSG_RE.match(text)
    if m:
        cmd = m.group(1)
        args_m = re.search(r"<command-args>(.*?)</command-args>", text, re.DOTALL)
        if args_m and args_m.group(1).strip():
            return f"/{cmd} {args_m.group(1).strip()}"[:120]
        return f"/{cmd}"
    return text[:120]


class ClaudeCodeBridge:
    """Manages Claude Code CLI interactions, locally or via host bridge."""

    def __init__(self, config: AppConfig):
        cc = config.claude_code
        gw = config.gateway
        self._claude_path = cc.claude_path
        self._projects_dir = Path(os.path.expanduser(cc.projects_dir))
        self._timeout = cc.timeout
        self._permission_mode = cc.permission_mode
        self._bridge_url = cc.bridge_url or gw.url
        self._bridge_token = cc.bridge_token or gw.token
        self._store = JsonStore(cc.state_file)
        self._user_states: dict[str, UserSession] = {}
        self._restore_states()

    def get_user_state(self, user_id: str) -> UserSession:
        if user_id not in self._user_states:
            self._user_states[user_id] = UserSession()
        return self._user_states[user_id]

    def is_claude_code_mode(self, user_id: str) -> bool:
        state = self._user_states.get(user_id)
        return state is not None and state.mode == "claude_code"

    def exit_mode(self, user_id: str) -> None:
        if user_id in self._user_states:
            self._user_states[user_id] = UserSession()
        self._store.delete(user_id)

    def list_projects(self) -> list[ProjectInfo]:
        """Scan ~/.claude/projects/ and return project info sorted by most recent."""
        if not self._projects_dir.exists():
            return []

        projects = []
        for project_dir in self._projects_dir.iterdir():
            if not project_dir.is_dir():
                continue
            jsonl_files = sorted(project_dir.glob("*.jsonl"),
                                 key=lambda f: f.stat().st_mtime, reverse=True)
            if not jsonl_files:
                continue

            real_path = self._peek_cwd(jsonl_files[0])
            display_name = real_path.rsplit("/", 1)[-1] if real_path else project_dir.name
            last_activity = datetime.fromtimestamp(
                jsonl_files[0].stat().st_mtime, tz=timezone.utc
            )

            projects.append(ProjectInfo(
                encoded_name=project_dir.name,
                real_path=real_path or project_dir.name,
                display_name=display_name,
                conversation_count=len(jsonl_files),
                last_activity=last_activity,
            ))

        projects.sort(key=lambda p: p.last_activity or datetime.min.replace(tzinfo=timezone.utc),
                       reverse=True)
        return projects

    def list_conversations(self, project_encoded: str) -> list[ConversationInfo]:
        """Parse JSONL files for a project and return conversation metadata."""
        project_dir = self._projects_dir / project_encoded
        if not project_dir.exists():
            return []

        conversations = []
        for jsonl_file in project_dir.glob("*.jsonl"):
            info = self._parse_conversation(jsonl_file)
            if info:
                conversations.append(info)

        conversations.sort(key=lambda c: c.timestamp, reverse=True)
        return conversations

    def activate_session(self, user_id: str, project_encoded: str,
                         project_path: str, session_id: Optional[str] = None) -> None:
        """Set user into Claude Code mode for a specific project/session."""
        state = self.get_user_state(user_id)
        state.mode = "claude_code"
        state.active_project = project_encoded
        state.active_project_path = project_path
        state.active_session_id = session_id
        self._persist_user(user_id)

    def set_model(self, user_id: str, model: Optional[str]) -> None:
        """Set model preference for the user's CC session."""
        state = self.get_user_state(user_id)
        state.active_model = model
        self._persist_user(user_id)

    def set_effort(self, user_id: str, effort: Optional[str]) -> None:
        """Set effort level for the user's CC session."""
        state = self.get_user_state(user_id)
        state.active_effort = effort
        self._persist_user(user_id)

    async def fork_session(self, user_id: str) -> CCResponse:
        """Fork the current session (compact workaround)."""
        state = self.get_user_state(user_id)
        if not state.active_session_id:
            return CCResponse(error="No active session to fork.")

        cmd = self._build_command("Continue from where we left off.", state, fork=True)
        cwd = state.active_project_path

        existing_sessions: set[str] = set()
        if state.active_project:
            project_dir = self._projects_dir / state.active_project
            if project_dir.exists():
                existing_sessions = {f.stem for f in project_dir.glob("*.jsonl")}

        result = await self._execute_command(cmd, cwd)

        if state.active_project:
            new_id = self._detect_new_session(state.active_project, existing_sessions)
            if new_id:
                state.active_session_id = new_id
                self._persist_user(user_id)
                logger.info("Forked to new session: %s", new_id)

        return result

    async def send_message(self, user_id: str, text: str) -> CCResponse:
        """Send a message to Claude Code CLI and return the response."""
        state = self.get_user_state(user_id)
        cmd = self._build_command(text, state)
        cwd = state.active_project_path

        # Snapshot existing sessions before subprocess so we can detect the new one
        existing_sessions: set[str] = set()
        if not state.active_session_id and state.active_project:
            project_dir = self._projects_dir / state.active_project
            if project_dir.exists():
                existing_sessions = {f.stem for f in project_dir.glob("*.jsonl")}

        result = await self._execute_command(cmd, cwd)

        # If this was a new conversation, find the session that didn't exist before
        if not state.active_session_id and state.active_project:
            new_id = self._detect_new_session(state.active_project, existing_sessions)
            if new_id:
                state.active_session_id = new_id
                self._persist_user(user_id)
                logger.info("Detected new session: %s", new_id)

        return result

    async def check_available(self) -> tuple[bool, str]:
        """Check if Claude Code is accessible (via bridge or local CLI)."""
        if self._bridge_url:
            return await self._check_bridge()
        return await self._check_local()

    # --- Private helpers ---

    def _build_command(self, text: str, state: UserSession,
                       *, fork: bool = False) -> list[str]:
        cmd = [self._claude_path, "-p"]
        if state.active_session_id:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", state.active_session_id):
                logger.warning("Invalid session ID format: %r", state.active_session_id)
            else:
                cmd.extend(["--resume", state.active_session_id])
                if fork:
                    cmd.append("--fork-session")
        cmd.extend(["--output-format", "stream-json", "--verbose"])
        if self._permission_mode:
            cmd.extend(["--permission-mode", self._permission_mode])
        # Values that come from chat use --opt=value, and the prompt goes
        # after "--", so text such as "--dangerously-skip-permissions" or
        # "--settings ..." is passed to Claude as a prompt, never parsed as
        # a CLI flag.
        if state.active_model:
            cmd.append(f"--model={state.active_model}")
        if state.active_effort:
            cmd.append(f"--effort={state.active_effort}")
        cmd.extend(["--", text])
        return cmd

    async def _execute_command(self, cmd: list[str], cwd: Optional[str] = None) -> CCResponse:
        if self._bridge_url:
            return await self._execute_via_bridge(cmd, cwd)
        return await self._execute_local(cmd, cwd)

    async def _execute_via_bridge(self, cmd: list[str], cwd: Optional[str] = None) -> CCResponse:
        headers = {}
        if self._bridge_token:
            headers["Authorization"] = f"Bearer {self._bridge_token}"

        http_timeout = httpx.Timeout(None) if self._timeout == 0 else self._timeout + 10

        try:
            async with httpx.AsyncClient(timeout=http_timeout) as client:
                resp = await client.post(
                    f"{self._bridge_url}/execute",
                    json={"bridge": "claude-code", "cmd": cmd, "cwd": cwd, "timeout": self._timeout},
                    headers=headers,
                )
            if resp.status_code == 401:
                return CCResponse(error="Gateway auth failed. Check GATEWAY_TOKEN.")
            if resp.status_code == 403:
                data = resp.json()
                return CCResponse(error=data.get("error", "Command not allowed by gateway (403)"))
            if not resp.is_success:
                return CCResponse(error=f"Gateway returned HTTP {resp.status_code}")
            data = resp.json()
        except httpx.ConnectError:
            return CCResponse(error="Cannot connect to Claude Code bridge. Is the bridge server running?")
        except httpx.TimeoutException:
            return CCResponse(error="Command timed out.")
        except Exception as e:
            logger.exception("Bridge request failed")
            return CCResponse(error=f"Bridge error: {e}")

        stdout = data.get("stdout", "").strip()
        stderr = data.get("stderr", "").strip()

        if data.get("returncode", 0) != 0:
            return CCResponse(error=stderr or "Claude Code returned an error.")

        if not stdout:
            if stderr:
                return CCResponse(error=stderr)
            return CCResponse(events=[TextEvent(text="(empty response)")])

        return self._parse_cc_json_response(stdout)

    async def _execute_local(self, cmd: list[str], cwd: Optional[str] = None) -> CCResponse:
        env = os.environ.copy()
        env.pop("CLAUDE_CODE", None)
        env.pop("CLAUDECODE", None)
        effective_cwd = cwd if cwd and Path(cwd).is_dir() else None

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=effective_cwd,
            )
            if self._timeout == 0:
                stdout, stderr = await proc.communicate()
            else:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=self._timeout
                )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return CCResponse(error="Command timed out. The request may have been too complex.")
        except Exception as e:
            logger.exception("Error executing Claude Code command")
            return CCResponse(error=f"Error running Claude Code: {e}")

        out = stdout.decode().strip()
        err = stderr.decode().strip()

        if proc.returncode != 0:
            logger.warning("Claude Code exited %d: %s", proc.returncode, err)
            return CCResponse(error=err or "Claude Code returned an error.")

        if not out:
            if err:
                return CCResponse(error=err)
            return CCResponse(events=[TextEvent(text="(empty response)")])

        return self._parse_cc_json_response(out)

    async def _check_bridge(self) -> tuple[bool, str]:
        headers = {}
        if self._bridge_token:
            headers["Authorization"] = f"Bearer {self._bridge_token}"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self._bridge_url}/health", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                bridges = data.get("bridges", [])
                if "claude-code" not in bridges:
                    return False, "Gateway reachable but claude-code bridge not registered"
                return True, f"Gateway OK — bridges: {', '.join(bridges)}"
            return False, f"Gateway returned {resp.status_code}"
        except httpx.ConnectError:
            return False, "Cannot connect to Claude Code bridge"
        except Exception as e:
            return False, str(e)

    async def _check_local(self) -> tuple[bool, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._claude_path, "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode == 0:
                return True, stdout.decode().strip()
            return False, stderr.decode().strip()
        except FileNotFoundError:
            return False, "claude CLI not found in PATH"
        except TimeoutError:
            return False, "claude --version timed out (CLI installed but unresponsive)"
        except Exception as e:
            return False, str(e)

    def _parse_cc_json_response(self, raw: str) -> CCResponse:
        """Parse Claude Code stream-json (NDJSON) output into structured events."""
        if not raw:
            return CCResponse(events=[TextEvent(text="(empty response)")])

        lines = [l for l in raw.strip().splitlines() if l.strip()]
        if not lines:
            return CCResponse(events=[TextEvent(text="(empty response)")])

        # Try NDJSON parsing (stream-json format)
        parsed_lines = []
        for line in lines:
            try:
                parsed_lines.append(json.loads(line))
            except json.JSONDecodeError:
                continue

        if not parsed_lines:
            sanitized = raw[:2000]
            return CCResponse(error=sanitized)

        # If only one object, fall back to legacy single-JSON handling
        if len(parsed_lines) == 1:
            return self._parse_single_json(parsed_lines[0])

        # Collect raw events from the NDJSON stream
        raw_events: list[dict] = []

        for obj in parsed_lines:
            msg_type = obj.get("type", "")
            content = obj.get("content") or obj.get("message", {}).get("content")

            if msg_type == "result":
                continue

            if not isinstance(content, list):
                continue

            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type", "")

                if btype == "tool_use":
                    raw_events.append({
                        "kind": "tool_use",
                        "id": block.get("id", ""),
                        "name": block.get("name", "unknown"),
                        "input": block.get("input", {}),
                    })
                elif btype == "tool_result":
                    raw_events.append({
                        "kind": "tool_result",
                        "tool_use_id": block.get("tool_use_id", ""),
                        "is_error": block.get("is_error", False),
                        "content": block.get("content"),
                    })
                elif btype == "text":
                    text = block.get("text", "").strip()
                    if text:
                        raw_events.append({"kind": "text", "text": text})
                elif btype == "thinking":
                    text = block.get("thinking", "").strip()
                    if text:
                        raw_events.append({"kind": "thinking", "text": text})

        return self._build_response(raw_events)

    def _parse_single_json(self, data: dict) -> CCResponse:
        """Legacy fallback for single JSON object (non-stream format)."""
        if isinstance(data.get("content"), list):
            return self._parse_content_blocks(data["content"])
        if data.get("type") == "result":
            text = data.get("result", "") or "(empty response)"
            return CCResponse(events=[TextEvent(text=text)])
        return CCResponse(events=[TextEvent(text=json.dumps(data)[:500])])

    def _parse_content_blocks(self, content: list) -> CCResponse:
        """Parse content blocks into structured events."""
        events: list = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = block.get("name", "unknown")
                input_summary = summarize_tool_input(name, block.get("input", {}))
                events.append(ToolCallEvent(
                    tool_id=block.get("id", ""),
                    name=name,
                    input_summary=input_summary,
                    result_text="",
                    is_error=False,
                ))
            elif block.get("type") == "text":
                text = block.get("text", "").strip()
                if text:
                    events.append(TextEvent(text=text))
        if not events:
            return CCResponse(events=[TextEvent(text="(empty response)")])
        return CCResponse(events=events)

    def _build_response(self, raw_events: list[dict]) -> CCResponse:
        """Pair tool_use/tool_result events and return structured CCResponse."""
        # Index tool_results by tool_use_id for pairing
        results_by_id: dict[str, dict] = {}
        for ev in raw_events:
            if ev["kind"] == "tool_result":
                results_by_id[ev["tool_use_id"]] = ev

        events: list = []
        seen_result_ids: set[str] = set()

        for ev in raw_events:
            if ev["kind"] == "thinking":
                events.append(ThinkingEvent(text=ev["text"]))

            elif ev["kind"] == "tool_use":
                tool_id = ev["id"]
                name = ev["name"]
                input_summary = summarize_tool_input(name, ev["input"])
                result_ev = results_by_id.get(tool_id)

                if result_ev:
                    seen_result_ids.add(tool_id)
                    is_error = result_ev.get("is_error", False)
                    result_text = extract_tool_result_text(result_ev["content"])
                else:
                    is_error = False
                    result_text = ""

                events.append(ToolCallEvent(
                    tool_id=tool_id,
                    name=name,
                    input_summary=input_summary,
                    result_text=result_text,
                    is_error=is_error,
                ))

            elif ev["kind"] == "tool_result":
                if ev["tool_use_id"] not in seen_result_ids:
                    seen_result_ids.add(ev["tool_use_id"])
                    if ev.get("is_error"):
                        result_text = extract_tool_result_text(ev["content"])
                        events.append(ToolCallEvent(
                            tool_id=ev["tool_use_id"],
                            name="unknown",
                            input_summary="",
                            result_text=result_text,
                            is_error=True,
                        ))

            elif ev["kind"] == "text":
                events.append(TextEvent(text=ev["text"]))

        if not events:
            return CCResponse(events=[TextEvent(text="(empty response)")])
        return CCResponse(events=events)

    def _restore_states(self) -> None:
        """Restore CC user states from persistent store."""
        for uid, s in self._store.all().items():
            self._user_states[uid] = UserSession(
                mode=s.get("mode", "ciana"),
                active_project=s.get("active_project"),
                active_project_path=s.get("active_project_path"),
                active_session_id=s.get("active_session_id"),
                active_model=s.get("active_model"),
                active_effort=s.get("active_effort"),
            )
        if self._user_states:
            logger.info("Restored CC state for %d user(s)", len(self._user_states))

    def _persist_user(self, user_id: str) -> None:
        """Persist a single user's CC state."""
        state = self._user_states.get(user_id)
        if state and state.mode == "claude_code":
            self._store.set(user_id, {
                "mode": state.mode,
                "active_project": state.active_project,
                "active_project_path": state.active_project_path,
                "active_session_id": state.active_session_id,
                "active_model": state.active_model,
                "active_effort": state.active_effort,
            })

    def get_conversation_messages(
        self, project_encoded: str, session_id: str, max_messages: int = 8,
    ) -> tuple[int, list[tuple[str, str]]]:
        """Read the last *max_messages* user/assistant entries from a session.

        Returns ``(total_count, messages)`` where each message is
        ``(role, text_preview)`` with *role* being ``"user"`` or ``"assistant"``.
        """
        jsonl_path = self._projects_dir / project_encoded / f"{session_id}.jsonl"
        if not jsonl_path.exists():
            return 0, []

        messages: list[tuple[str, str]] = []
        try:
            with open(jsonl_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    message = data.get("message", {})
                    role = message.get("role", "") or data.get("type", "")
                    if role not in ("user", "assistant"):
                        continue

                    content = message.get("content", "")
                    if isinstance(content, list):
                        texts = [
                            b.get("text", "")
                            for b in content
                            if isinstance(b, dict) and b.get("type") == "text"
                        ]
                        content = " ".join(texts)
                    if not isinstance(content, str) or not content.strip():
                        continue

                    preview = _clean_preview(content.strip()) if role == "user" else content.strip()[:120]
                    messages.append((role, preview))
        except OSError:
            return 0, []

        total = len(messages)
        return total, messages[-max_messages:]

    def _detect_new_session(self, project_encoded: str,
                            known_sessions: set[str]) -> Optional[str]:
        project_dir = self._projects_dir / project_encoded
        if not project_dir.exists():
            return None
        for f in sorted(project_dir.glob("*.jsonl"),
                        key=lambda p: p.stat().st_mtime, reverse=True):
            if f.stem not in known_sessions:
                return f.stem
        return None

    def _peek_cwd(self, jsonl_path: Path) -> str:
        try:
            with open(jsonl_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    if cwd := data.get("cwd", ""):
                        return cwd
        except (json.JSONDecodeError, OSError):
            pass
        return ""

    def _parse_conversation(self, jsonl_path: Path) -> Optional[ConversationInfo]:
        session_id = jsonl_path.stem
        first_message = ""
        timestamp = None
        message_count = 0
        git_branch = ""

        try:
            with open(jsonl_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if not git_branch:
                        git_branch = data.get("gitBranch", "")

                    if timestamp is None and data.get("timestamp"):
                        try:
                            ts = data["timestamp"]
                            if isinstance(ts, str):
                                timestamp = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                            elif isinstance(ts, (int, float)):
                                timestamp = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
                        except (ValueError, OSError, OverflowError):
                            pass

                    msg_type = data.get("type", "")
                    message = data.get("message", {})
                    msg_role = message.get("role", "")
                    if msg_type == "user" or msg_role == "user":
                        message_count += 1
                        if not first_message:
                            content = message.get("content", "")
                            if isinstance(content, list):
                                texts = [b.get("text", "") for b in content
                                         if isinstance(b, dict) and b.get("type") == "text"]
                                content = " ".join(texts)
                            if isinstance(content, str) and content.strip():
                                first_message = _clean_preview(content.strip())

        except OSError:
            return None

        if timestamp is None:
            try:
                timestamp = datetime.fromtimestamp(jsonl_path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                timestamp = datetime.now(tz=timezone.utc)

        return ConversationInfo(
            session_id=session_id,
            first_message=first_message or "(no preview)",
            timestamp=timestamp,
            message_count=message_count,
            git_branch=git_branch,
        )
