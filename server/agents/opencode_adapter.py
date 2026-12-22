"""OpenCode CLI adapter."""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass

from server.agents.base import AgentAdapter
from server.agents.mcp_config import opencode_mcp_config
from server.display_text import decode_escaped_layout
from server.usage import extract_opencode_usage_event, merge_usage_dicts


if sys.platform == "win32":
    _OPENCODE_SEARCH_PATHS = [
        os.path.expanduser(r"~\.opencode\bin\opencode.cmd"),
        os.path.expanduser(r"~\AppData\Roaming\npm\opencode.cmd"),
        os.path.expanduser(r"~\AppData\Local\Programs\opencode\opencode.cmd"),
    ]
else:
    _OPENCODE_SEARCH_PATHS = [
        os.path.expanduser("~/.opencode/bin/opencode"),
        os.path.expanduser("~/.local/bin/opencode"),
        "/usr/local/bin/opencode",
        "/opt/homebrew/bin/opencode",
    ]


def _is_executable(path):
    """Check if a file is executable (extension-based on Windows, X_OK elsewhere)."""
    if not os.path.isfile(path):
        return False
    if sys.platform == "win32":
        return os.path.splitext(path)[1].lower() in {".exe", ".cmd", ".bat", ".com"}
    return os.access(path, os.X_OK)


def _find_opencode():
    """Find the opencode binary on PATH or common install locations."""
    configured = os.environ.get("BULLPEN_OPENCODE_PATH")
    if configured and _is_executable(os.path.expanduser(configured)):
        return os.path.expanduser(configured)

    if configured:
        logging.warning("Ignoring invalid BULLPEN_OPENCODE_PATH %r", configured)
    found = shutil.which("opencode")
    if found:
        return found
    for path in _OPENCODE_SEARCH_PATHS:
        if _is_executable(path):
            return path
    return None


class OpenCodeUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class OpenCodeCLI:
    path: str
    version: str
    identity: tuple

    @property
    def v2(self):
        return self.version.startswith("2.")


_probe_lock = threading.Lock()
_cached_cli = None
_probed_at = 0.0


def resolve_opencode(*, refresh=False):
    """Share a short-lived probe across runs and model lookups, including npm shims."""
    global _cached_cli, _probed_at
    with _probe_lock:
        path = _find_opencode()
        if not path:
            raise OpenCodeUnavailable("OpenCode CLI is not available. Install opencode on PATH.")
        path = os.path.abspath(path)
        try:
            stat = os.stat(path)
            identity = (os.path.realpath(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if (not refresh and _cached_cli and _cached_cli.path == path
                    and _cached_cli.identity == identity and time.monotonic() - _probed_at < 60):
                return _cached_cli
            _cached_cli = None
            result = subprocess.run(
                [path, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                text=True, errors="replace", timeout=5, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OpenCodeUnavailable(f"Cannot detect OpenCode version at {path}: {exc}") from exc
        raw = result.stdout.strip() or result.stderr.strip()
        match = re.fullmatch(r"(?:opencode\s+)?v?(\d+\.\d+\.\d+)", raw, re.IGNORECASE)
        version = match.group(1) if match else None
        if not version or not (version.startswith("1.") or version == "2.6.7"):
            detail = " It omits the final completion event." if version == "2.0.0" else ""
            raise OpenCodeUnavailable(
                f"Unsupported OpenCode version {raw[:100]!r} at {path}.{detail} Use 1.x or 2.6.7."
            )
        _cached_cli = OpenCodeCLI(path, version, identity)
        _probed_at = time.monotonic()
        logging.info("Detected OpenCode %s at %s", version, path)
        return _cached_cli


def _make_isolated_tmpdir(prefix):
    """Create a private temp directory, preferring the current TMPDIR root."""
    candidates = [os.environ.get("TMPDIR"), tempfile.gettempdir()]
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            os.makedirs(candidate, exist_ok=True)
            return tempfile.mkdtemp(prefix=prefix, dir=candidate)
        except OSError:
            continue
    return tempfile.mkdtemp(prefix=prefix)


def _string_from_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join([p for p in parts if p])
    return ""


def _first_text(mapping, *keys):
    if not isinstance(mapping, dict):
        return ""
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tool_invocation_summary(name, tool_input, title=""):
    """Return a useful, compact description of an OpenCode tool call."""
    normalized = str(name or "tool").lower()
    tool_input = tool_input if isinstance(tool_input, dict) else {}

    if normalized in {"bash", "shell"}:
        command = _first_text(tool_input, "command", "cmd")
        if command:
            return f"$ {command}"

    if normalized in {"read", "write", "edit"}:
        path = _first_text(tool_input, "file_path", "filePath", "path")
        if path:
            return f"[{name}] {path}"

    if normalized in {"glob", "grep"}:
        pattern = _first_text(tool_input, "pattern", "query")
        path = _first_text(tool_input, "path", "directory")
        detail = pattern + (f" — {path}" if pattern and path else path)
        if detail:
            return f"[{name}] {detail}"

    if normalized in {"webfetch", "fetch"}:
        url = _first_text(tool_input, "url")
        if url:
            return f"[{name}] {url}"

    if normalized in {"websearch", "search"}:
        query = _first_text(tool_input, "query", "q")
        if query:
            return f"[{name}] {query}"

    if normalized in {"task", "todowrite"}:
        detail = _first_text(tool_input, "description", "prompt", "subject")
        if detail:
            return f"[{name}] {detail}"

    if isinstance(title, str) and title.strip() and title.strip().lower() != normalized:
        return f"[{name}] {title.strip()}"

    if tool_input:
        compact_input = json.dumps(tool_input, ensure_ascii=False, separators=(",", ":"))
        if len(compact_input) > 500:
            compact_input = compact_input[:500] + "…"
        return f"[{name}] {compact_input}"

    return f"[{name}]"


def _compact_web_tool_output(text):
    """Collapse whitespace-only runs from rendered web-page tool output."""
    compacted = []
    previous_was_blank = False
    for line in text.split("\n"):
        if line.strip():
            compacted.append(line.rstrip())
            previous_was_blank = False
        elif compacted and not previous_was_blank:
            compacted.append("")
            previous_was_blank = True
    while compacted and not compacted[-1]:
        compacted.pop()
    return "\n".join(compacted)


def _format_tool_event(part):
    name = part.get("tool") or part.get("name") or "tool"
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
    if not tool_input and isinstance(part.get("input"), dict):
        tool_input = part["input"]
    title = _first_text(state, "title") or _first_text(part, "title")
    if name == "execute":
        # Code Mode input may contain credentials or entire ticket bodies.
        metadata = state.get("metadata")
        inner = metadata.get("metadata") if isinstance(metadata, dict) else None
        calls = inner.get("toolCalls") if isinstance(inner, dict) else None
        names = []
        if isinstance(calls, list):
            names = [str(c["tool"]) for c in calls if isinstance(c, dict) and c.get("tool")]
        summary = ("[execute] " + ", ".join(names)).strip()[:500]
    else:
        summary = _tool_invocation_summary(name, tool_input, title)

    output = _string_from_content(state.get("output")) or _string_from_content(part.get("output"))
    error = _first_text(state, "error") or _first_text(part, "error")
    detail = error or output
    if not detail:
        return summary

    detail = decode_escaped_layout(detail).strip()
    if str(name).lower() in {"webfetch", "fetch", "websearch", "search"}:
        detail = _compact_web_tool_output(detail)
    if len(detail) > 2000:
        detail = detail[:2000] + "\n[output truncated]"
    if error:
        detail = f"[tool error] {detail}"
    return f"{summary}\n{detail}" if detail else summary


class OpenCodeAdapter(AgentAdapter):

    @property
    def name(self):
        return "opencode"

    cli = None
    _probe_error = None

    def available(self):
        try:
            self.cli = resolve_opencode()
        except OpenCodeUnavailable as exc:
            self.cli = None
            self._probe_error = str(exc)
            return False
        self._probe_error = None
        return True

    def unavailable_message(self):
        if self._probe_error:
            return self._probe_error
        configured = os.environ.get("BULLPEN_OPENCODE_PATH")
        if configured:
            return (
                "OpenCode CLI is not available. BULLPEN_OPENCODE_PATH is set to "
                f"{configured!r}, but that file was not found or is not executable."
            )
        return (
            "OpenCode CLI is not available. Install OpenCode and authenticate, "
            "or set BULLPEN_OPENCODE_PATH to the opencode executable."
        )

    @property
    def mcp_hint(self):
        if self.cli and self.cli.v2:
            return (
                "In OpenCode Code Mode, discover the bullpen namespace and use the "
                "advertised signatures for update_ticket and other Bullpen tools."
            )
        return ""

    def build_argv(self, prompt, model, workspace, bp_dir=None):
        self.cli = self.cli or resolve_opencode()
        return [
            self.cli.path,
            "run",
            *(["--standalone"] if self.cli.v2 else []),
            "--format", "json",
            "--model", model,
            # OpenCode generates a title with a separate small-model request
            # when a new session keeps its default title.  Errors from that
            # auxiliary request are emitted as session-level errors and are
            # indistinguishable from failures of the primary request.  Bullpen
            # does not reuse OpenCode's session title, so avoid the extra call.
            "--title", "Bullpen",
        ]

    def prepare_env(self, workspace, bp_dir=None, task_id=None):
        run_tmp = _make_isolated_tmpdir("bullpen-opencode-")
        env = os.environ.copy()
        self._remove_source_pythonpath(env)
        self._set_workspace_pwd(env, workspace)
        env["TMPDIR"] = run_tmp
        env["TMP"] = run_tmp
        env["TEMP"] = run_tmp

        if bp_dir:
            config_path = os.path.join(run_tmp, "opencode.json")
            launcher_path = self._write_mcp_launcher(run_tmp)
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(self._mcp_config(bp_dir, launcher_path=launcher_path), f)
            env["OPENCODE_CONFIG"] = config_path

        return env, run_tmp

    def _write_mcp_launcher(self, run_tmp):
        launcher_path = os.path.join(run_tmp, "bullpen_mcp_launcher.py")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(launcher_path, "w", encoding="utf-8") as f:
            f.write(
                "import os\n"
                "import sys\n\n"
                f"ROOT = {root!r}\n"
                "if ROOT not in sys.path:\n"
                "    sys.path.insert(0, ROOT)\n\n"
                "from server.mcp_tools import run_cli\n\n"
                "raise SystemExit(run_cli())\n"
            )
        return launcher_path

    def _remove_source_pythonpath(self, env):
        root = os.path.realpath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        raw = env.get("PYTHONPATH")
        if not raw:
            return
        kept = []
        for part in raw.split(os.pathsep):
            if not part:
                continue
            if os.path.realpath(os.path.abspath(part)) == root:
                continue
            kept.append(part)
        if kept:
            env["PYTHONPATH"] = os.pathsep.join(kept)
        else:
            env.pop("PYTHONPATH", None)

    def _set_workspace_pwd(self, env, workspace):
        if workspace:
            env["PWD"] = os.path.abspath(workspace)
        root = os.path.realpath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        for key in ("OLDPWD", "INIT_CWD"):
            value = env.get(key)
            if value and os.path.realpath(os.path.abspath(value)) == root:
                env.pop(key, None)

    def _mcp_config(self, bp_dir, *, launcher_path=None):
        """Return an OpenCode config object for Bullpen MCP tools."""
        return opencode_mcp_config(bp_dir, launcher_path=launcher_path)

    def format_stream_line(self, line):
        """Extract readable text from OpenCode JSON events."""
        line = line.strip()
        if not line:
            return None
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            return line

        if not isinstance(obj, dict):
            return None
        evt_type = obj.get("type")
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}

        if evt_type == "text":
            text = part.get("text")
            return text.strip() if isinstance(text, str) and text.strip() else None

        if evt_type == "error":
            # Error events are finalized by parse_output().  Streaming them as
            # assistant text duplicates the eventual chat/worker error, and
            # OpenCode can emit recoverable errors from auxiliary requests.
            return None

        if evt_type in {"step_start", "step_finish"}:
            return None

        # OpenCode tool events include the invocation and completed result in
        # one part. Surface both, with the same bounded-output convention used
        # by the other provider adapters.
        if evt_type and "tool" in str(evt_type).lower():
            return _format_tool_event(part)

        return None

    def parse_output(self, stdout, stderr, exit_code):
        """Parse OpenCode JSONL output."""
        texts = []
        usage = {}
        error_msg = None
        error_index = None
        completion_index = None
        completion_reason = None
        saw_json = False
        non_json_lines = []

        for event_index, raw_line in enumerate((stdout or "").splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                non_json_lines.append(raw_line)
                continue
            saw_json = True
            if not isinstance(obj, dict):
                continue

            evt_type = obj.get("type")
            if evt_type == "text":
                part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
                text = part.get("text")
                if isinstance(text, str) and text:
                    texts.append(text)
            elif evt_type == "error":
                error_msg = self._error_message(obj)
                error_index = event_index
            elif evt_type == "step_finish":
                completion_index = event_index
                part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
                completion_reason = part.get("reason")

            extracted = extract_opencode_usage_event(obj)
            if extracted:
                usage = merge_usage_dicts(usage, extracted)

        output = "\n".join([t for t in texts if t]).strip()

        if exit_code != 0:
            return {
                "success": False,
                "output": output,
                "error": error_msg or (stderr or "").strip() or output or f"Exit code {exit_code}",
                "usage": usage,
                "completion_reason": completion_reason,
            }

        recovered_after_error = (
            bool(output)
            and error_index is not None
            and completion_index is not None
            and completion_index > error_index
        )
        if error_msg and not recovered_after_error:
            return {
                "success": False,
                "output": output,
                "error": error_msg,
                "usage": usage,
                "completion_reason": completion_reason,
            }

        if (saw_json or (self.cli and self.cli.v2)) and completion_reason != "stop":
            reason = completion_reason or "missing"
            return {
                "success": False,
                "output": output,
                "error": f"OpenCode ended before terminal completion (final step reason: {reason}).",
                "usage": usage,
                "completion_reason": completion_reason,
            }

        if output:
            return {
                "success": True,
                "output": output,
                "error": None,
                "usage": usage,
                "completion_reason": completion_reason,
            }

        if not saw_json and non_json_lines:
            return {
                "success": True,
                "output": "\n".join(non_json_lines).strip(),
                "error": None,
                "usage": usage,
            }

        return {
            "success": False,
            "output": output,
            "error": "OpenCode completed without producing assistant output.",
            "usage": usage,
            "completion_reason": completion_reason,
        }

    def _error_message(self, obj):
        error = obj.get("error")
        if isinstance(error, str):
            return error
        if not isinstance(error, dict):
            return "OpenCode error"
        if error.get("type") == "provider.no-route":
            return "OpenCode provider.no-route: " + str(error.get("message") or "Model unavailable")
        data = error.get("data")
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            return data["message"]
        if isinstance(error.get("message"), str):
            return error["message"]
        content = _string_from_content(error.get("content"))
        if content:
            return content
        name = error.get("name")
        return str(name) if name else "OpenCode error"
