"""Opt-in end-to-end check of the installed CLI, Bullpen MCP and a local model."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import shutil
import subprocess
import threading

import pytest

from server.agents import get_adapter
from server.opencode_models import fetch_opencode_models
from server.prompt_hardening import harden_agent_argv


@pytest.mark.skipif(os.getenv("BULLPEN_TEST_OPENCODE") != "1", reason="requires installed OpenCode")
@pytest.mark.parametrize("trust_mode", ["trusted", "untrusted"])
def test_installed_opencode(tmp_path, monkeypatch, trust_mode):
    # Keep sessions, config and credentials separate from the user's installation.
    for key in list(os.environ):
        if key not in {"PATH", "HOME", "SYSTEMROOT", "PATHEXT", "LANG"}:
            monkeypatch.delenv(key)
    for folder in ("config", "cache", "data", "state"):
        monkeypatch.setenv(f"XDG_{folder.upper()}_HOME", str(tmp_path / folder))
    monkeypatch.setenv("OPENCODE_DISABLE_AUTOUPDATE", "1")
    monkeypatch.setenv("OPENCODE_DISABLE_MODELS_FETCH", "1")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    workspace = tmp_path / "workspace"
    bp = workspace / ".bullpen"
    bp.mkdir(parents=True)
    (bp / "config.json").write_text('{"server_host":"127.0.0.1","server_port":5050}')
    adapter = get_adapter("opencode")
    assert adapter.available(), adapter.unavailable_message()
    print("Testing", adapter.cli.path, adapter.cli.version)
    messages = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            last = request["messages"][-1]
            messages.append(last)
            if last["role"] == "user":
                if adapter.cli.v2:
                    name = "execute"
                    args = {"code": "console.log(await tools.bullpen.list_formula_functions({query:'sum'}))"}
                else:
                    name = "bullpen_list_formula_functions"
                    args = {"query": "sum"}
                call = {"index": 0, "type": "function", "id": "call_test",
                        "function": {"name": name, "arguments": json.dumps(args)}}
                delta, reason = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
            else:
                delta, reason = {"role": "assistant", "content": "MCP OK"}, "stop"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for data, finish in [(delta, None), ({}, reason)]:
                chunk = {"id": "test", "object": "chat.completion.chunk", "created": 12345,
                         "model": "sample", "choices": [{"index": 0, "delta": data, "finish_reason": finish}]}
                if finish:
                    chunk["usage"] = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        model = {
            "npm": "@ai-sdk/openai-compatible", "name": "Mock",
            "options": {"apiKey": "dummy", "baseURL": f"http://127.0.0.1:{server.server_port}/v1"},
            "models": {"sample": {"name": "Sample", "tool_call": True}},
        }
        (workspace / "opencode.json").write_text(json.dumps({"provider": {"mock": model}}))
        try:
            catalog = fetch_opencode_models(str(workspace), provider="mock")
            assert [row["id"] for row in catalog["models"]] == ["mock/sample"], catalog
            prompt = "Bullpen smoke test"
            argv = adapter.build_argv(prompt, "mock/sample", str(workspace), str(bp))
            argv = harden_agent_argv("opencode", argv, trust_mode=trust_mode)
            env, cleanup = adapter.prepare_env(str(workspace), str(bp))
            try:
                proc = subprocess.run(argv, input=prompt, text=True, env=env, cwd=workspace,
                                      capture_output=True, timeout=60)
            finally:
                shutil.rmtree(cleanup)
        finally:
            server.shutdown()
            thread.join()
    result = adapter.parse_output(proc.stdout, proc.stderr, proc.returncode)
    assert result["success"], (result, proc.stderr)
    assert result["completion_reason"] == "stop"
    assert result["output"] == "MCP OK"
    assert prompt in str(messages[0])
    assert "functions" in str(messages[-1]) and "count" in str(messages[-1]), messages[-1]
    assert result["usage"]["input_tokens"] == 22
    assert result["usage"]["output_tokens"] == 6
