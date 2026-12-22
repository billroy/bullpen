"""Version discovery and protocol differences independent of the host installation."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess

import pytest

from server.agents import get_adapter, opencode_adapter as oc
from server.opencode_models import fetch_opencode_models
from server.prompt_hardening import harden_agent_argv
from server.workers import is_non_retryable_provider_error


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.delenv("BULLPEN_OPENCODE_PATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    path = tmp_path / ("opencode.exe" if os.name == "nt" else "opencode")
    path.write_text("v1")
    path.chmod(0o755)
    calls = []

    def run(argv, **kwargs):
        assert argv[0] == str(path)
        calls.append(argv[1:])
        if argv[1:] == ["--version"]:
            assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["timeout"] <= 5
            if path.read_text() == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 0, run.version, "")
        return subprocess.CompletedProcess(argv, 0, "mock/vendor/model\nother/sample\n", "")

    run.version = "1.19.6\n"
    monkeypatch.setattr(oc.subprocess, "run", run)
    return path, run, calls


def test_path_upgrade_and_rollback(installed, tmp_path):
    path, run, calls = installed
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda _: get_adapter("opencode").available(), range(8)))
    first = get_adapter("opencode")
    assert first.available()
    assert calls == [["--version"]]
    fetch_opencode_models(str(tmp_path), provider="mock")
    assert calls[-1] == ["models", "mock"]

    run.version = "opencode v2.6.7\n"
    path.write_text("new release")
    catalog = fetch_opencode_models(str(tmp_path), provider="mock")
    assert calls[-2:] == [["--version"], ["models", "--standalone"]]
    assert [row["id"] for row in catalog["models"]] == ["mock/vendor/model"]
    assert fetch_opencode_models(str(tmp_path), provider="mock")["cached"]
    second = get_adapter("opencode")
    assert second.available()
    assert first.cli.version == "1.19.6" and second.cli.v2
    argv = second.build_argv("input", "mock/model", str(tmp_path))
    assert "--standalone" in argv
    assert "--auto" in harden_agent_argv("opencode", argv, trust_mode="trusted")
    assert harden_agent_argv("opencode", argv, trust_mode="untrusted") == argv
    assert harden_agent_argv("opencode", argv, chat=True) == argv
    assert not second.parse_output("warning only", "", 0)["success"]
    fetch_opencode_models(str(tmp_path), provider="mock", refresh=True)
    assert calls[-2:] == [["--version"], ["models", "--standalone"]]

    # A wrapper may stay unchanged when its backing package is replaced.
    run.version = "1.19.6"
    fetch_opencode_models(str(tmp_path), provider="mock", refresh=True)
    assert calls[-2:] == [["--version"], ["models", "--refresh", "mock"]]


@pytest.mark.parametrize("raw", ["opencode v2.0.0", "3.0.0", "2.6.7-beta", "invalid", ""])
def test_unsupported_version_stops_before_dispatch(installed, raw):
    path, run, calls = installed
    run.version = raw
    adapter = get_adapter("opencode")
    assert not adapter.available()
    assert str(path) in adapter.unavailable_message()
    assert "2.6.7" in adapter.unavailable_message()
    assert fetch_opencode_models(str(path.parent))["status"] == "unavailable"
    assert calls == [["--version"], ["--version"]]


def test_probe_timeout_can_recover(installed):
    path, _, _ = installed
    path.write_text("timeout")
    adapter = get_adapter("opencode")
    assert not adapter.available()
    assert "timed out" in adapter.unavailable_message()
    path.write_text("recovered")
    assert adapter.available()


def test_v2_code_mode_and_failure(installed):
    _, run, _ = installed
    run.version = "opencode v2.6.7"
    adapter = get_adapter("opencode")
    assert adapter.available()
    state = {"input": {"code": "secret"}, "output": "ok",
             "metadata": {"metadata": {"toolCalls": [{"tool": "bullpen.list_values"}]}}}
    event = {"type": "tool_use", "part": {"tool": "execute", "state": state}}
    assert adapter.format_stream_line(json.dumps(event)) == "[execute] bullpen.list_values\nok"
    error = {"type": "error", "error": {"type": "provider.no-route", "message": "missing"}}
    result = adapter.parse_output(json.dumps(error), "", 1)
    assert not result["success"]
    assert is_non_retryable_provider_error("opencode", result["error"])
    text = '{"type":"text","part":{"text":"partial"}}'
    assert not adapter.parse_output(text, "", 0)["success"]


def test_v2_final_step_required(installed):
    _, run, _ = installed
    run.version = "opencode v2.6.7"
    adapter = get_adapter("opencode")
    assert adapter.available()
    trace = (Path(__file__).parent / "fixtures/opencode/run_v2_tool.jsonl").read_text()
    result = adapter.parse_output(trace, "", 0)
    assert result["success"] and result["output"] == "hello world"
    assert result["usage"]["input_tokens"] == 22
    assert result["usage"]["output_tokens"] == 6
    truncated = "\n".join(trace.splitlines()[:-1])
    partial = adapter.parse_output(truncated, "", 0)
    assert not partial["success"] and partial["completion_reason"] == "tool-calls"
