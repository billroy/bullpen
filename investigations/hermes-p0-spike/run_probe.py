#!/usr/bin/env python3
"""Hermes Phase 0 contract probe.

This is an investigation harness, not production adapter code. It copies the
minimum Hermes configuration into disposable homes, runs bounded one-shot
commands, and writes redacted fixtures plus a machine-readable report to a
scratch directory outside the repository.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_HERMES = Path.home() / ".local" / "bin" / "hermes"
DEFAULT_SOURCE_HOME = Path.home() / ".hermes"
MAX_TREE_ENTRIES = 5000
HASH_LIMIT_BYTES = 1_000_000
SESSION_ID_RE = re.compile(r"(?i)(session[_ -]?id[=: ]+)[A-Za-z0-9._:-]+")

READ_TOOLS = [
    "list_tickets",
    "list_tasks",
    "list_tickets_by_title",
    "list_values",
    "get_value",
    "get_value_history",
    "get_formula",
    "list_formula_functions",
]

INTERACTIVE_TOOLS = [
    *READ_TOOLS,
    "set_value",
    "set_formula",
    "recalculate_value",
    "recalculate_all_values",
    "increment_value",
    "decrement_value",
    "speak_text",
]

ALL_TOOLS = [
    "create_ticket",
    "list_tickets",
    "list_tasks",
    "list_tickets_by_title",
    "update_ticket",
    "list_values",
    "get_value",
    "get_value_history",
    "set_value",
    "set_formula",
    "get_formula",
    "list_formula_functions",
    "recalculate_value",
    "recalculate_all_values",
    "increment_value",
    "decrement_value",
    "speak_text",
]


def sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def selected_source_hashes(home: Path) -> dict[str, str | None]:
    return {
        name: sha256_file(home / name)
        for name in ("config.yaml", ".env", "auth.json", "credentials.json")
    }


def directory_signature(root: Path) -> dict[str, int | bool]:
    if not root.exists():
        return {"present": False, "files": 0, "bytes": 0, "max_mtime_ns": 0}
    files = 0
    total = 0
    max_mtime = 0
    for path in root.rglob("*"):
        try:
            stat = path.stat()
        except OSError:
            continue
        if path.is_file():
            files += 1
            total += stat.st_size
            max_mtime = max(max_mtime, stat.st_mtime_ns)
    return {"present": True, "files": files, "bytes": total, "max_mtime_ns": max_mtime}


def snapshot_tree(root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    if not root.exists():
        return result
    for index, path in enumerate(sorted(root.rglob("*"), key=lambda item: str(item))):
        if index >= MAX_TREE_ENTRIES:
            result["<truncated>"] = {"entries": MAX_TREE_ENTRIES}
            break
        try:
            rel = str(path.relative_to(root))
            stat = path.lstat()
            if path.is_symlink():
                result[rel] = {"kind": "symlink"}
            elif path.is_dir():
                result[rel] = {"kind": "dir", "mode": oct(stat.st_mode & 0o777)}
            else:
                row: dict[str, Any] = {
                    "kind": "file",
                    "size": stat.st_size,
                    "mode": oct(stat.st_mode & 0o777),
                }
                if stat.st_size <= HASH_LIMIT_BYTES:
                    row["sha256"] = sha256_file(path)
                result[rel] = row
        except OSError:
            continue
    return result


def tree_diff(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    before_keys = set(before)
    after_keys = set(after)
    return {
        "created": sorted(after_keys - before_keys),
        "removed": sorted(before_keys - after_keys),
        "changed": sorted(key for key in before_keys & after_keys if before[key] != after[key]),
    }


def redact_string(value: str, replacements: dict[str, str]) -> str:
    redacted = value
    for source, replacement in replacements.items():
        if source:
            redacted = redacted.replace(source, replacement)
    redacted = SESSION_ID_RE.sub(r"\1<redacted>", redacted)
    return redacted


def redact_obj(value: Any, replacements: dict[str, str], *, parent: str = "") -> Any:
    if isinstance(value, dict):
        result = {}
        current_parent = str(value.get("type", parent))
        for key, item in value.items():
            normalized = str(key).lower()
            if normalized in {"session_id", "sessionid"}:
                result[key] = "<session-id>"
            elif normalized in {"tool_call_id", "toolcallid"}:
                result[key] = "<tool-call-id>"
            elif normalized == "timestamp":
                result[key] = "<timestamp-ms>"
            elif normalized in {"token", "api_key", "access_token", "refresh_token"}:
                result[key] = "<redacted>"
            elif current_parent == "tool_result" and normalized == "output":
                result[key] = "<redacted-tool-output>"
            elif normalized in {"text", "result"} and isinstance(item, str):
                result[key] = "<assistant-text>"
            else:
                result[key] = redact_obj(item, replacements, parent=current_parent)
        return result
    if isinstance(value, list):
        return [redact_obj(item, replacements, parent=parent) for item in value]
    if isinstance(value, str):
        return redact_string(value, replacements)
    return value


def redact_jsonl(raw: str, replacements: dict[str, str]) -> str:
    lines: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            lines.append(json.dumps({"type": "diagnostic", "text": "<non-json-output>"}))
            continue
        lines.append(json.dumps(redact_obj(obj, replacements), sort_keys=True))
    return "\n".join(lines) + ("\n" if lines else "")


def summarize_stream(stdout: str) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    malformed = 0
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(obj, dict):
            events.append(obj)
    counts: dict[str, int] = {}
    tools: list[str] = []
    for event in events:
        event_type = str(event.get("type") or "unknown")
        counts[event_type] = counts.get(event_type, 0) + 1
        if event_type == "tool_use" and isinstance(event.get("name"), str):
            tools.append(event["name"])
    terminal = next((event for event in reversed(events) if event.get("type") == "result"), None)
    return {
        "event_counts": counts,
        "malformed_lines": malformed,
        "tool_names": tools,
        "terminal_result": bool(terminal),
        "result_exit_code": terminal.get("exit_code") if terminal else None,
        "replay_gap": bool(terminal.get("replay_gap")) if terminal else False,
        "has_tokens": isinstance(terminal.get("tokens"), dict) if terminal else False,
    }


def gateway_state(home: Path) -> dict[str, Any]:
    state_path = home / "gateway_state.json"
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"present": False}
    pid = raw.get("pid")
    alive = False
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            pass
    return {
        "present": True,
        "alive": alive,
        "state": raw.get("state"),
        "drain_reason": raw.get("drain_reason"),
        "supervisor": raw.get("supervisor"),
    }


def copy_if_present(source: Path, target: Path) -> None:
    if not source.is_file():
        return
    shutil.copy2(source, target)
    os.chmod(target, 0o600)


def make_home(
    root: Path,
    name: str,
    *,
    source_home: Path,
    provider: str,
    model: str,
    base_url: str,
    bp_dir: Path,
    host: str,
    port: int,
    tool_profile: str,
    link_runtime: bool,
) -> tuple[Path, dict[str, dict[str, Any]]]:
    home = root / name
    home.mkdir(mode=0o700)
    copy_if_present(source_home / ".env", home / ".env")
    copy_if_present(source_home / "auth.json", home / "auth.json")
    copy_if_present(source_home / "credentials.json", home / "credentials.json")

    if link_runtime:
        runtime = source_home / "tools"
        if not runtime.is_dir():
            raise RuntimeError("requested shared runtime is unavailable")

    if tool_profile == "read":
        includes = READ_TOOLS
    elif tool_profile == "interactive":
        includes = INTERACTIVE_TOOLS
    else:
        includes = ALL_TOOLS

    config = {
        "model": {"provider": provider, "default": model, "base_url": base_url},
        "gateway": {"standalone": True, "unmanaged_idle_exit_seconds": 3},
        "security": {"allow_lazy_installs": False},
        "mcp_servers": {
            "bullpen": {
                "command": os.environ.get("PYTHON", os.sys.executable),
                "args": [
                    str(PROJECT_ROOT / "server" / "mcp_tools.py"),
                    "--bp-dir",
                    str(bp_dir),
                    "--host",
                    host,
                    "--port",
                    str(port),
                ],
                "cwd": str(PROJECT_ROOT),
                "env": {"PYTHONPATH": str(PROJECT_ROOT)},
                "enabled": True,
                "trust": "full",
                "connect_timeout": 10,
                "tools": {"include": includes, "resources": False, "prompts": False},
            }
        },
    }
    config_path = home / "config.yaml"
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    os.chmod(config_path, 0o600)
    return home, snapshot_tree(home)


def command_for(
    hermes: Path,
    *,
    provider: str,
    model: str,
    toolsets: str,
    workspace: Path,
) -> list[str]:
    return [
        str(hermes),
        "chat",
        "--oneshot",
        "--query-file",
        "-",
        "--format",
        "stream-json",
        "--source",
        "tool",
        "--ignore-rules",
        "--yolo",
        "--max-turns",
        "4",
        "--provider",
        provider,
        "--model",
        model,
        "--toolsets",
        toolsets,
        "--in",
        str(workspace),
    ]


def run_command(
    command: list[str],
    *,
    prompt: str,
    home: Path,
    workspace: Path,
    timeout: float = 120,
    cancel_after: float | None = None,
    runtime_dir: Path | None = None,
    env_home: Path | None = None,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["HERMES_HOME"] = str(env_home or home)
    env["TMPDIR"] = str(home / "tmp")
    env["TMP"] = env["TMPDIR"]
    env["TEMP"] = env["TMPDIR"]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if runtime_dir is not None:
        # Hermes documents this as the machine-runtime override. Disabling
        # lazy installs keeps a copied data home from repairing shared state.
        env["HERMES_RUNTIME_DIR"] = str(runtime_dir)
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    Path(env["TMPDIR"]).mkdir(mode=0o700, exist_ok=True)
    started = time.monotonic()
    proc = subprocess.Popen(
        command,
        cwd=workspace,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    cancelled = False
    try:
        if cancel_after is None:
            stdout, stderr = proc.communicate(prompt, timeout=timeout)
        else:
            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()
            proc.stdin = None
            time.sleep(cancel_after)
            if proc.poll() is None:
                cancelled = True
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            stdout, stderr = proc.communicate(timeout=5)
        return {
            "returncode": proc.returncode,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout": stdout,
            "stderr": stderr,
            "timed_out": True,
            "cancel_requested": cancelled,
        }
    return {
        "returncode": proc.returncode,
        "duration_seconds": round(time.monotonic() - started, 3),
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": False,
        "cancel_requested": cancelled,
    }


def probe_case(
    root: Path,
    name: str,
    *,
    source_home: Path,
    hermes: Path,
    provider: str,
    model: str,
    base_url: str,
    bp_dir: Path,
    host: str,
    port: int,
    workspace: Path,
    tool_profile: str,
    toolsets: str,
    prompt: str,
    cancel_after: float | None = None,
    link_runtime: bool = False,
) -> dict[str, Any]:
    home, before = make_home(
        root,
        name,
        source_home=source_home,
        provider=provider,
        model=model,
        base_url=base_url,
        bp_dir=bp_dir,
        host=host,
        port=port,
        tool_profile=tool_profile,
        link_runtime=link_runtime,
    )
    command = command_for(
        hermes,
        provider=provider,
        model=model,
        toolsets=toolsets,
        workspace=workspace,
    )
    execution = run_command(
        command,
        prompt=prompt,
        home=home,
        workspace=workspace,
        cancel_after=cancel_after,
        runtime_dir=source_home / "tools" if link_runtime else None,
    )
    after = snapshot_tree(home)
    return {
        "name": name,
        "home": home,
        "before": before,
        "after": after,
        "tree_diff": tree_diff(before, after),
        "command": command,
        "execution": execution,
        "stream": summarize_stream(execution["stdout"]),
        "gateway_immediate": gateway_state(home),
    }


def report_case(case: dict[str, Any], root: Path, source_home: Path) -> dict[str, Any]:
    execution = case["execution"]
    replacements = {
        str(case["home"]): "<HERMES_HOME>",
        str(root): "<SPIKE_ROOT>",
        str(source_home): "<SOURCE_HERMES_HOME>",
        str(PROJECT_ROOT): "<WORKSPACE>",
        str(Path.home()): "<USER_HOME>",
    }
    stderr_redacted = redact_string(execution["stderr"], replacements)
    if len(stderr_redacted) > 2000:
        stderr_redacted = stderr_redacted[-2000:]
    diff = case["tree_diff"]
    return {
        "name": case["name"],
        "argv_flags": [
            arg
            for arg in case["command"][1:]
            if arg not in {str(PROJECT_ROOT), str(case["home"])}
        ],
        "returncode": execution["returncode"],
        "duration_seconds": execution["duration_seconds"],
        "timed_out": execution["timed_out"],
        "cancel_requested": execution["cancel_requested"],
        "stream": case["stream"],
        "tree_diff": {
            key: {"count": len(paths), "sample": paths[:25]}
            for key, paths in diff.items()
        },
        "gateway_immediate": case["gateway_immediate"],
        "stderr_tail": stderr_redacted,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hermes", type=Path, default=DEFAULT_HERMES)
    parser.add_argument("--source-home", type=Path, default=DEFAULT_SOURCE_HOME)
    parser.add_argument("--workspace", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--bp-dir", type=Path, default=PROJECT_ROOT / ".bullpen")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--provider", default="lmstudio")
    parser.add_argument("--model", default="qwen/qwen3.8-27b")
    parser.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--idle-wait", type=float, default=12.0)
    parser.add_argument("--link-runtime", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output = args.output_dir or Path(tempfile.mkdtemp(prefix="bullpen-hermes-p0-"))
    output.mkdir(parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    version_run = subprocess.run(
        [str(args.hermes), "--version"],
        cwd=args.workspace,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=30,
        check=False,
    )
    version_line = (version_run.stdout or "").splitlines()[0] if version_run.stdout else ""
    source_before = selected_source_hashes(args.source_home)
    runtime_before = {
        "installs": directory_signature(args.source_home / "installs"),
        "cache_uv": directory_signature(args.source_home / "cache" / "uv"),
        "tools": directory_signature(args.source_home / "tools"),
    }

    cases: list[dict[str, Any]] = []
    cases.append(probe_case(
        output,
        "success_text",
        source_home=args.source_home,
        hermes=args.hermes,
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        bp_dir=args.bp_dir,
        host=args.host,
        port=args.port,
        workspace=args.workspace,
        tool_profile="read",
        toolsets="safe",
        prompt="Reply with exactly P0_TEXT_OK and do not use tools.",
        link_runtime=args.link_runtime,
    ))

    cases.append(probe_case(
        output,
        "provider_error",
        source_home=args.source_home,
        hermes=args.hermes,
        provider=args.provider,
        model=args.model,
        base_url="http://127.0.0.1:9/v1",
        bp_dir=args.bp_dir,
        host=args.host,
        port=args.port,
        workspace=args.workspace,
        tool_profile="read",
        toolsets="safe",
        prompt="Reply with exactly SHOULD_NOT_COMPLETE.",
        link_runtime=args.link_runtime,
    ))

    mcp_specs = [
        (
            "trusted_mcp",
            "all",
            "coding,bullpen",
            "Call mcp__bullpen__list_tickets exactly once, then reply exactly P0_TRUSTED_MCP_OK.",
        ),
        (
            "untrusted_mcp",
            "read",
            "safe,bullpen",
            "Call mcp__bullpen__list_tickets exactly once, then reply exactly P0_UNTRUSTED_MCP_OK.",
        ),
        (
            "chat_mcp",
            "interactive",
            "safe,bullpen",
            "Call mcp__bullpen__list_values exactly once, then reply exactly P0_CHAT_MCP_OK.",
        ),
    ]
    for name, profile, toolsets, prompt in mcp_specs:
        cases.append(probe_case(
            output,
            name,
            source_home=args.source_home,
            hermes=args.hermes,
            provider=args.provider,
            model=args.model,
            base_url=args.base_url,
            bp_dir=args.bp_dir,
            host=args.host,
            port=args.port,
            workspace=args.workspace,
            tool_profile=profile,
            toolsets=toolsets,
            prompt=prompt,
            link_runtime=args.link_runtime,
        ))

    concurrent_specs = [
        ("concurrent_a", "Reply with exactly P0_CONCURRENT_A and do not use tools."),
        ("concurrent_b", "Reply with exactly P0_CONCURRENT_B and do not use tools."),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                probe_case,
                output,
                name,
                source_home=args.source_home,
                hermes=args.hermes,
                provider=args.provider,
                model=args.model,
                base_url=args.base_url,
                bp_dir=args.bp_dir,
                host=args.host,
                port=args.port,
                workspace=args.workspace,
                tool_profile="read",
                toolsets="safe",
                prompt=prompt,
                link_runtime=args.link_runtime,
            )
            for name, prompt in concurrent_specs
        ]
        cases.extend(future.result() for future in futures)

    cases.append(probe_case(
        output,
        "cancelled",
        source_home=args.source_home,
        hermes=args.hermes,
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        bp_dir=args.bp_dir,
        host=args.host,
        port=args.port,
        workspace=args.workspace,
        tool_profile="read",
        toolsets="safe",
        prompt="Write a long numbered explanation with at least 200 items.",
        cancel_after=8.0,
        link_runtime=args.link_runtime,
    ))

    time.sleep(max(0.0, args.idle_wait))
    for case in cases:
        case["gateway_after_idle"] = gateway_state(case["home"])

    source_after = selected_source_hashes(args.source_home)
    runtime_after = {
        "installs": directory_signature(args.source_home / "installs"),
        "cache_uv": directory_signature(args.source_home / "cache" / "uv"),
        "tools": directory_signature(args.source_home / "tools"),
    }
    source_changes = sorted(name for name in source_before if source_before[name] != source_after[name])
    fixture_dir = output / "redacted-fixtures"
    fixture_dir.mkdir(mode=0o700, exist_ok=True)
    for case in cases:
        replacements = {
            str(case["home"]): "<HERMES_HOME>",
            str(output): "<SPIKE_ROOT>",
            str(args.source_home): "<SOURCE_HERMES_HOME>",
            str(PROJECT_ROOT): "<WORKSPACE>",
            str(Path.home()): "<USER_HOME>",
        }
        fixture = redact_jsonl(case["execution"]["stdout"], replacements)
        (fixture_dir / f"{case['name']}.jsonl").write_text(fixture, encoding="utf-8")

    malformed_fixture = (
        '{"type":"system","subtype":"init","session_id":"<session-id>","timestamp":"<timestamp-ms>"}\n'
        '{not-json}\n'
        '{"type":"result","exit_code":1,"text":"<assistant-text>","error":"malformed stream fixture"}\n'
    )
    (fixture_dir / "malformed_stream.jsonl").write_text(malformed_fixture, encoding="utf-8")

    report_cases = []
    for case in cases:
        row = report_case(case, output, args.source_home)
        row["gateway_after_idle"] = case["gateway_after_idle"]
        report_cases.append(row)

    report = {
        "schema_version": 1,
        "hermes_version": version_line,
        "hermes_version_expected": "0.23.1",
        "provider": args.provider,
        "model": args.model,
        "runtime_links_used": args.link_runtime,
        "source_runtime_signatures_changed": {
            key: runtime_before[key] != runtime_after[key]
            for key in runtime_before
        },
        "source_credential_files_changed": source_changes,
        "cases": report_cases,
        "checks": {
            "all_commands_bounded": all(not row["timed_out"] for row in report_cases),
            "version_matches": "0.23.1" in version_line,
            "text_success": report_cases[0]["returncode"] == 0 and report_cases[0]["stream"]["terminal_result"],
            "provider_error_failed": next(
                row for row in report_cases if row["name"] == "provider_error"
            )["returncode"] != 0,
            "mcp_profiles_completed": all(
                next(row for row in report_cases if row["name"] == name)["returncode"] == 0
                for name, *_ in mcp_specs
            ),
            "concurrent_completed": all(
                next(row for row in report_cases if row["name"] == name)["returncode"] == 0
                for name, _ in concurrent_specs
            ),
            "gateways_retired": all(not row["gateway_after_idle"].get("alive", False) for row in report_cases),
            "source_credentials_unchanged": not source_changes,
        },
    }
    (output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"output_dir": str(output), "checks": report["checks"]}, indent=2, sort_keys=True))
    return 0 if all(report["checks"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
