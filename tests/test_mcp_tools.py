"""Tests for MCP tool server behaviors."""

import io
import json
import os
import subprocess
import sys

from server import mcp_auth
from server import mcp_tools
from server.init import init_workspace
from server.persistence import write_json
from server.tasks import create_task


class _DummySio:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def _register(fn):
            self.handlers[name] = fn
            return fn
        return _register

    def connect(self, url, **_kwargs):
        raise RuntimeError(f"connect failed: {url}")

    def disconnect(self):
        return None

    def emit(self, *_args, **_kwargs):
        raise AssertionError("emit should not be called when disconnected")


class _NoConnectSio:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def _register(fn):
            self.handlers[name] = fn
            return fn
        return _register

    def connect(self, *_args, **_kwargs):
        raise AssertionError("connect must not run during MCP initialize/tools/list")

    def disconnect(self):
        return None


class _NeverAckSio:
    def __init__(self):
        self.handlers = {}

    def on(self, name):
        def _register(fn):
            self.handlers[name] = fn
            return fn
        return _register

    def connect(self, *_args, **_kwargs):
        return None

    def disconnect(self):
        return None

    def emit(self, *_args, **_kwargs):
        # Intentionally never publish task:* ack events.
        return None


class _ConnectedClient:
    def __init__(self, *_args, **_kwargs):
        self.connected = True

    def disconnect(self):
        return None


class _ValueClient:
    def __init__(self, payload=None, err=None):
        self.payload = payload or {"ref": "A1", "value": 2}
        self.err = err
        self.calls = []

    def set_value(self, args):
        self.calls.append(("set", args))
        return self.payload, self.err

    def increment_value(self, args, *, sign=1):
        self.calls.append(("increment", args, sign))
        return self.payload, self.err


class _FormulaClient:
    def __init__(self, payload=None, err=None):
        self.payload = payload or {
            "ref": "B1",
            "value": 4,
            "formula": {"source": "=A1*2", "version": 1},
            "formula_state": {"status": "ok", "dependencies": ["A1"]},
        }
        self.err = err
        self.calls = []

    def set_formula(self, args):
        self.calls.append(("set_formula", args))
        return self.payload, self.err

    def recalculate_formula(self, args, *, all_values=False):
        self.calls.append(("recalculate", args, all_values))
        return {
            "workspace_revision": 9,
            "calculation_id": "calc-1",
            "evaluated_count": 2,
            "changed_count": 1,
            "error_count": 0,
        }, self.err


class _SpeakClient:
    def __init__(self, payload=None, err=None):
        self.payload = payload or {"ok": True, "id": "mcp_speech_1", "engine": "paradee", "voice": "", "text": "Hello"}
        self.err = err
        self.calls = []

    def speak_text(self, args):
        self.calls.append(args)
        return self.payload, self.err


class _RecordingSio:
    def __init__(self):
        self.handlers = {}
        self.connect_calls = []
        self.call_requests = []

    def on(self, name):
        def _register(fn):
            self.handlers[name] = fn
            return fn
        return _register

    def connect(self, *args, **kwargs):
        self.connect_calls.append((args, kwargs))
        if "connect" in self.handlers:
            self.handlers["connect"]()
        if "state:init" in self.handlers:
            self.handlers["state:init"]({"workspaceId": "ws-1"})

    def disconnect(self):
        return None

    def emit(self, *_args, **_kwargs):
        return None

    def call(self, event, payload, **kwargs):
        self.call_requests.append((event, payload, kwargs))
        return {"ok": True, "id": "mcp_speech_1", "engine": payload.get("engine", "paradee"), "voice": payload.get("voice", ""), "text": payload.get("text", "")}


class _FallbackRecordingSio(_RecordingSio):
    def connect(self, *args, **kwargs):
        self.connect_calls.append((args, kwargs))
        if kwargs.get("transports") == ["websocket"]:
            raise RuntimeError("websocket transport unavailable")
        if "connect" in self.handlers:
            self.handlers["connect"]()
        if "state:init" in self.handlers:
            self.handlers["state:init"]({"workspaceId": "ws-1"})


class _MultiWorkspaceSio(_RecordingSio):
    def __init__(self, target_workspace):
        super().__init__()
        self.target_workspace = target_workspace

    def connect(self, *args, **kwargs):
        self.connect_calls.append((args, kwargs))
        if "connect" in self.handlers:
            self.handlers["connect"]()
        if "state:init" in self.handlers:
            self.handlers["state:init"]({
                "workspaceId": "other-ws",
                "workspace": "/tmp/other-project",
            })
            self.handlers["state:init"]({
                "workspaceId": "target-ws",
                "workspace": self.target_workspace,
            })
            self.handlers["state:init"]({
                "workspaceId": "late-other-ws",
                "workspace": "/tmp/late-other-project",
            })


def _frame(msg, content_type_first=False):
    payload = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    headers = []
    if content_type_first:
        headers.append(b"Content-Type: application/json\r\n")
    headers.append(b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n")
    return b"".join(headers) + b"\r\n" + payload


def _parse_framed_messages(raw):
    stream = io.BytesIO(raw)
    out = []
    while True:
        header = stream.readline()
        if not header:
            break
        if not header.strip():
            continue
        assert header.lower().startswith(b"content-length:")
        length = int(header.split(b":", 1)[1].strip())
        assert stream.readline() == b"\r\n"
        body = stream.read(length)
        out.append(json.loads(body.decode("utf-8")))
    return out


def _parse_line_messages(raw):
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        out.append(json.loads(line.decode("utf-8")))
    return out


def test_mcp_tools_script_help_runs_without_pythonpath():
    root = os.path.dirname(os.path.dirname(__file__))
    result = subprocess.run(
        [sys.executable, os.path.join(root, "server", "mcp_tools.py"), "--help"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "--workspace" in result.stdout


def test_list_tasks_alias_returns_ticket_summary(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    created = create_task(bp_dir, "MCP alias test")

    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured["id"] = msg_id
        captured["text"] = text
        captured["is_error"] = is_error

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=None, msg_id=7, name="list_tasks", args={})

    assert captured["id"] == 7
    assert captured["is_error"] is False
    summary = json.loads(captured["text"])
    ids = {item["id"] for item in summary}
    assert created["id"] in ids


def test_list_tickets_by_title_returns_approximate_matches(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    matched = create_task(bp_dir, "SocketIO CORS rejects reverse-proxy connections")
    create_task(bp_dir, "Add kanban column icons")

    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured["id"] = msg_id
        captured["text"] = text
        captured["is_error"] = is_error

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(
        bp_dir,
        client=None,
        msg_id=8,
        name="list_tickets_by_title",
        args={"title": "sockt cors reverse proxy"},
    )

    assert captured["id"] == 8
    assert captured["is_error"] is False
    summary = json.loads(captured["text"])
    ids = {item["id"] for item in summary}
    assert matched["id"] in ids
    assert len(summary) == 1


def test_list_tickets_by_title_requires_title(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)

    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured["id"] = msg_id
        captured["text"] = text
        captured["is_error"] = is_error

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=None, msg_id=9, name="list_tickets_by_title", args={})

    assert captured["id"] == 9
    assert captured["is_error"] is True
    assert captured["text"] == "Error: title is required"


def test_value_tools_list_and_get_values(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [
            {"type": "value", "row": 1, "col": 0, "name": "Build", "value": "alpha", "value_type": "string"},
            {
                "type": "value",
                "row": 0,
                "col": 1,
                "name": "Build",
                "value": "42",
                "value_type": "number",
                "unit": "f",
                "save_history": True,
                "history": [{"value": "41", "value_type": "number", "updated_at": "t1"}],
            },
        ]
    })

    captured = []

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.append({"id": msg_id, "text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=None, msg_id=11, name="list_values", args={})
    mcp_tools.handle_call(bp_dir, client=None, msg_id=12, name="get_value", args={"ref": "Build"})
    mcp_tools.handle_call(bp_dir, client=None, msg_id=13, name="get_value", args={"ref": "B1"})

    listed = json.loads(captured[0]["text"])
    assert [item["ref"] for item in listed] == ["B1", "A2"]
    by_name = json.loads(captured[1]["text"])
    assert by_name["ref"] == "B1"
    assert by_name["value"] == 42
    assert by_name["unit"] == "fahrenheit"
    assert by_name["unit_abbreviation"] == "°F"
    assert by_name["unit_name"] == "degree Fahrenheit"
    assert by_name["save_history"] is True
    assert by_name["history"] == [
        {
            "value": 41,
            "value_type": "number",
            "resolved_value_type": "number",
            "updated_at": "t1",
        }
    ]
    assert "warnings" in by_name
    by_coord = json.loads(captured[2]["text"])
    assert by_coord["ref"] == "B1"
    assert by_coord["value"] == 42


def test_get_value_returns_structured_not_found(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured["text"] = text
        captured["is_error"] = is_error

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=None, msg_id=14, name="get_value", args={"ref": "missing"})

    assert captured["is_error"] is True
    assert json.loads(captured["text"])["error"] == "not_found"


def test_get_value_history_returns_complete_oldest_first_history_and_current_unit_hint(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [{
            "type": "value", "row": 0, "col": 0, "name": "Temperature",
            "value": 22, "value_type": "number", "resolved_value_type": "number",
            "unit": "c", "updated_at": "2026-07-16T12:02:00Z", "save_history": True,
            "history": [
                {"value": 20, "value_type": "number", "resolved_value_type": "number", "updated_at": "2026-07-16T12:00:00Z", "unit": "fahrenheit"},
                {"value": 21, "value_type": "number", "resolved_value_type": "number", "updated_at": "2026-07-16T12:01:00Z"},
                {"value": 22, "value_type": "number", "resolved_value_type": "number", "updated_at": "2026-07-16T12:02:00Z"},
            ],
        }],
    })
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.update({"text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(bp_dir, client=None, msg_id=15, name="get_value_history", args={"ref": "Temperature"})

    payload = json.loads(captured["text"])
    assert captured["is_error"] is False
    assert payload["ref"] == "A1"
    assert payload["value"] == 22
    assert payload["unit"] == "celsius"
    assert payload["unit_abbreviation"] == "°C"
    assert payload["unit_name"] == "degree Celsius"
    assert payload["unit_scope"] == "current_cell_metadata"
    assert payload["history_order"] == "oldest_first"
    assert payload["history_limit"] == 1000
    assert payload["history_count"] == 3
    assert [entry["updated_at"] for entry in payload["history"]] == [
        "2026-07-16T12:00:00Z", "2026-07-16T12:01:00Z", "2026-07-16T12:02:00Z",
    ]
    assert all("unit" not in entry for entry in payload["history"])


def test_get_value_history_supports_formula_cells_and_empty_history(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [{
            "type": "value", "row": 0, "col": 0, "name": "Derived",
            "value": 4, "value_type": "auto", "resolved_value_type": "number",
            "formula": {"source": "=2+2", "version": 1},
            "formula_state": {"status": "ok"}, "save_history": False,
        }],
    })
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.update({"text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(bp_dir, client=None, msg_id=16, name="get_value_history", args={"ref": "A1"})

    payload = json.loads(captured["text"])
    assert captured["is_error"] is False
    assert payload["value"] == 4
    assert payload["save_history"] is False
    assert payload["history_count"] == 0
    assert payload["history"] == []


def test_get_value_history_applies_retention_bound_and_structured_not_found(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [{
            "type": "value", "row": 0, "col": 0, "name": "Counter",
            "value": 1004, "value_type": "number", "resolved_value_type": "number",
            "history": [
                {"value": index, "value_type": "number", "resolved_value_type": "number", "updated_at": f"t{index:04d}"}
                for index in range(1005)
            ],
        }],
    })
    captured = []

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.append({"text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(bp_dir, client=None, msg_id=17, name="get_value_history", args={"ref": "A1"})
    mcp_tools.handle_call(bp_dir, client=None, msg_id=18, name="get_value_history", args={"ref": "missing"})

    payload = json.loads(captured[0]["text"])
    assert payload["history_count"] == 1000
    assert payload["history"][0]["value"] == 5
    assert payload["history"][-1]["value"] == 1004
    assert captured[1]["is_error"] is True
    assert json.loads(captured[1]["text"])["error"] == "not_found"


def test_get_formula_returns_source_last_good_result_error_and_dependencies(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [{
            "type": "value",
            "row": 0,
            "col": 0,
            "name": "Broken total",
            "value": 12,
            "value_type": "auto",
            "resolved_value_type": "number",
            "formula": {"source": "=B1+1", "version": 1},
            "formula_state": {
                "status": "error",
                "error_code": "#REF!",
                "error_message": "Value reference not found: B1",
                "dependencies": ["B1"],
            },
            "formula_updated_at": "2026-07-16T13:00:00Z",
        }],
    })
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.update({"id": msg_id, "text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(bp_dir, client=None, msg_id=140, name="get_formula", args={"ref": "A1"})

    payload = json.loads(captured["text"])
    assert captured["is_error"] is False
    assert payload["value"] == 12
    assert payload["formula"] == {"source": "=B1+1", "version": 1}
    assert payload["formula_state"]["status"] == "error"
    assert payload["formula_state"]["error_code"] == "#REF!"
    assert payload["formula_state"]["dependencies"] == ["B1"]


def test_get_formula_rejects_constant_value(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    write_json(os.path.join(bp_dir, "layout.json"), {
        "slots": [{
            "type": "value", "row": 0, "col": 0, "name": "Constant",
            "value": 3, "value_type": "number", "resolved_value_type": "number",
        }],
    })
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.update({"text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(bp_dir, client=None, msg_id=141, name="get_formula", args={"ref": "A1"})

    assert captured["is_error"] is True
    assert json.loads(captured["text"])["error"] == "not_formula"


def test_list_formula_functions_is_searchable_and_machine_readable(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.update({"text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(
        bp_dir,
        client=None,
        msg_id=142,
        name="list_formula_functions",
        args={"query": "financial"},
    )

    payload = json.loads(captured["text"])
    assert captured["is_error"] is False
    assert payload["count"] == 10
    assert {item["name"] for item in payload["functions"]} == {
        "PV", "FV", "PMT", "NPV", "IRR", "MIRR", "NPER", "RATE", "XIRR", "XNPV",
    }
    assert all(item["signature"] and item["summary"] and item["examples"] for item in payload["functions"])


def test_formula_mutation_tools_validate_and_dispatch(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    client = _FormulaClient()
    captured = []

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.append({"id": msg_id, "text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)
    mcp_tools.handle_call(
        bp_dir, client=client, msg_id=143, name="set_formula",
        args={"ref": "B1", "formula": "A1*2"},
    )
    mcp_tools.handle_call(
        bp_dir, client=client, msg_id=144, name="set_formula",
        args={"ref": "B1", "formula": "=A1*2", "value_type": "number"},
    )
    mcp_tools.handle_call(
        bp_dir, client=client, msg_id=145, name="recalculate_value", args={"ref": "B1"},
    )
    mcp_tools.handle_call(
        bp_dir, client=client, msg_id=146, name="recalculate_all_values", args={},
    )

    assert captured[0] == {"id": 143, "text": "Error: formula must begin with =", "is_error": True}
    assert client.calls == [
        ("set_formula", {"ref": "B1", "formula": "=A1*2", "value_type": "number"}),
        ("recalculate", {"ref": "B1"}, False),
        ("recalculate", {}, True),
    ]
    formula_payload = json.loads(captured[1]["text"])
    assert formula_payload["formula"]["source"] == "=A1*2"
    assert formula_payload["formula_state"]["dependencies"] == ["A1"]
    assert json.loads(captured[2]["text"])["calculation_id"] == "calc-1"
    assert json.loads(captured[3]["text"])["evaluated_count"] == 2


def test_set_formula_tool_documents_coordinate_creation():
    tool = next(item for item in mcp_tools.TOOLS if item["name"] == "set_formula")
    assert "empty coordinate creates a Value cell" in tool["description"]
    assert "ref" in tool["inputSchema"]["required"]
    assert "formula" in tool["inputSchema"]["required"]


def test_set_and_increment_value_dispatch_through_client(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    client = _ValueClient(payload={"ref": "A1", "value": 3})
    captured = []

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.append({"id": msg_id, "text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=client, msg_id=15, name="set_value", args={"ref": "A1", "value": "2", "unit": "kg"})
    mcp_tools.handle_call(bp_dir, client=client, msg_id=16, name="decrement_value", args={"ref": "A1", "amount": 2})

    assert client.calls[0] == ("set", {"ref": "A1", "value": "2", "unit": "kg"})
    assert client.calls[1] == ("increment", {"ref": "A1", "amount": 2}, -1)
    assert captured[0]["is_error"] is False
    assert captured[1]["is_error"] is False


def test_speak_text_advertises_paradee_voices():
    tool = next(tool for tool in mcp_tools.TOOLS if tool["name"] == "speak_text")
    props = tool["inputSchema"]["properties"]
    assert props["engine"]["default"] == "paradee"
    assert set(props["engine"]["enum"]) == {"paradee", "default", "web-speech"}
    for voice in mcp_tools.NOTIFICATION_PARADEE_VOICES:
        assert voice in props["voice"]["description"]


def test_speak_text_dispatches_through_client(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    client = _SpeakClient()
    captured = []

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured.append({"id": msg_id, "text": text, "is_error": is_error})

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(
        bp_dir,
        client=client,
        msg_id=17,
        name="speak_text",
        args={"text": "Hello", "engine": "web-speech", "voice": "Samantha"},
    )

    assert client.calls == [{"text": "Hello", "engine": "web-speech", "voice": "Samantha"}]
    assert captured[0]["is_error"] is False
    assert json.loads(captured[0]["text"])["engine"] == "paradee"


def test_speak_text_requires_text(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    captured = {}

    def fake_tool_result(msg_id, text, is_error=False, mode="framed"):
        captured["id"] = msg_id
        captured["text"] = text
        captured["is_error"] = is_error

    monkeypatch.setattr(mcp_tools, "_tool_result", fake_tool_result)

    mcp_tools.handle_call(bp_dir, client=_SpeakClient(), msg_id=18, name="speak_text", args={"text": "   "})

    assert captured["id"] == 18
    assert captured["is_error"] is True
    assert captured["text"] == "Error: text is required"


def test_bullpen_client_degrades_when_socket_unavailable(monkeypatch):
    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _DummySio(),
    )

    client = mcp_tools.BullpenClient("127.0.0.1", 5050)
    assert client.connected is False

    task, err = client.create_ticket({"title": "x"})
    assert task is None
    assert "unavailable" in err
    assert "Server: 127.0.0.1:5050" in err
    assert "Last error:" in err
    assert "python3 bullpen.py mcp --workspace <project>" in err


def test_bullpen_client_adds_loopback_candidates_for_wildcard_host(monkeypatch):
    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _DummySio(),
    )

    client = mcp_tools.BullpenClient("0.0.0.0", 5050)
    urls = client._candidate_urls()

    assert "http://0.0.0.0:5050" in urls
    assert "http://127.0.0.1:5050" in urls
    assert "http://localhost:5050" in urls


def test_bullpen_client_create_ticket_times_out_when_ack_missing(monkeypatch):
    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _NeverAckSio(),
    )

    client = mcp_tools.BullpenClient("127.0.0.1", 5050)
    client.workspace_id = "fake-ws"
    client.operation_timeout_seconds = 0.01
    task, err = client.create_ticket({"title": "x"})

    assert task is None
    assert err == "Timed out waiting for task:create response"


def test_bullpen_client_disables_reconnect_and_prefers_websocket(monkeypatch, tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    mcp_auth.ensure_workspace_runtime_config(bp_dir, preferred_token="token-1")

    created_clients = []

    def fake_client(**kwargs):
        created_clients.append(kwargs)
        return _RecordingSio()

    monkeypatch.setattr(mcp_tools.socketio, "Client", fake_client)

    client = mcp_tools.BullpenClient("127.0.0.1", 5050, bp_dir=bp_dir)

    assert created_clients == [{
        "logger": False,
        "engineio_logger": False,
        "reconnection": False,
    }]
    assert client._connect_best_effort() is True
    assert client.sio.connect_calls == [(
        ("http://127.0.0.1:5050",),
        {
            "wait_timeout": client.connect_timeout_seconds,
            "auth": {"mcp_token": "token-1"},
            "transports": ["websocket"],
        },
    )]


def test_bullpen_client_falls_back_to_polling_when_websocket_unavailable(monkeypatch, tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)

    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _FallbackRecordingSio(),
    )

    client = mcp_tools.BullpenClient("127.0.0.1", 5050, bp_dir=bp_dir)

    assert client._connect_best_effort() is True
    assert client.sio.connect_calls == [
        (
            ("http://127.0.0.1:5050",),
            {
                "wait_timeout": client.connect_timeout_seconds,
                "auth": None,
                "transports": ["websocket"],
            },
        ),
        (
            ("http://127.0.0.1:5050",),
            {
                "wait_timeout": client.connect_timeout_seconds,
                "auth": None,
                "transports": ["polling"],
            },
        ),
    ]


def test_bullpen_client_selects_workspace_matching_bp_dir(monkeypatch, tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)

    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _MultiWorkspaceSio(tmp_workspace),
    )

    client = mcp_tools.BullpenClient("127.0.0.1", 5050, bp_dir=bp_dir)

    assert client._connect_best_effort() is True
    assert client.workspace_id == "target-ws"


def test_bullpen_client_trusts_server_workspace_id_for_token_auth(monkeypatch, tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    mcp_auth.ensure_workspace_runtime_config(bp_dir, preferred_token="token-1")

    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _RecordingSio(),
    )

    client = mcp_tools.BullpenClient("127.0.0.1", 5050, bp_dir=bp_dir)

    assert client._connect_best_effort() is True
    assert client.workspace_id == "ws-1"


def test_bullpen_client_speak_text_calls_notification_speak(monkeypatch, tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    mcp_auth.ensure_workspace_runtime_config(bp_dir, preferred_token="token-1")
    created_sio = _RecordingSio()
    monkeypatch.setattr(mcp_tools.socketio, "Client", lambda **_kwargs: created_sio)

    client = mcp_tools.BullpenClient("127.0.0.1", 5050, bp_dir=bp_dir)
    payload, err = client.speak_text({
        "text": "Build complete",
        "engine": "paradee",
        "voice": "everly",
        "rate": 1.25,
        "volume": 0.75,
    })

    assert err is None
    assert payload["ok"] is True
    assert created_sio.call_requests == [(
        "notification:speak",
        {
            "workspaceId": "ws-1",
            "text": "Build complete",
            "engine": "paradee",
            "voice": "everly",
            "rate": 1.25,
            "volume": 0.75,
        },
        {"timeout": client.operation_timeout_seconds},
    )]


def test_resolve_runtime_args_reads_workspace_config(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config_path = bp_dir + "/config.json"
    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)
    config["server_host"] = "127.0.0.1"
    config["server_port"] = 5099
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f)

    resolved_bp_dir, host, port = mcp_tools.resolve_runtime_args(workspace=tmp_workspace)

    assert resolved_bp_dir == bp_dir
    assert host == "127.0.0.1"
    assert port == 5099


def test_resolve_runtime_args_allows_explicit_host_port_override(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)

    resolved_bp_dir, host, port = mcp_tools.resolve_runtime_args(
        bp_dir=bp_dir,
        host="localhost",
        port=6060,
    )

    assert resolved_bp_dir == bp_dir
    assert host == "localhost"
    assert port == 6060


def test_resolve_runtime_args_requires_bullpen_dir(tmp_path):
    missing = tmp_path / "missing-project"

    try:
        mcp_tools.resolve_runtime_args(workspace=str(missing))
    except ValueError as exc:
        assert ".bullpen directory not found" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_read_parses_mcp_content_length_frame():
    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    framed = b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n\r\n" + payload

    msg = mcp_tools._read(io.BytesIO(framed))

    assert msg["method"] == "initialize"
    assert msg["id"] == 1


def test_read_returns_line_mode_for_newline_json():
    raw = b'{"jsonrpc":"2.0","id":4,"method":"tools/list","params":{}}\n'
    parsed, mode = mcp_tools._read(io.BytesIO(raw), return_mode=True)

    assert mode == "line"
    assert parsed["method"] == "tools/list"
    assert parsed["id"] == 4


def test_read_parses_mcp_frame_when_content_type_precedes_length():
    msg = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    parsed = mcp_tools._read(io.BytesIO(_frame(msg, content_type_first=True)))

    assert parsed["method"] == "tools/list"
    assert parsed["id"] == 2


def test_write_emits_mcp_content_length_frame():
    out = io.BytesIO()
    mcp_tools._write({"jsonrpc": "2.0", "id": 9, "result": {"ok": True}}, out_stream=out)
    raw = out.getvalue()

    header, body = raw.split(b"\r\n\r\n", 1)
    assert header.startswith(b"Content-Length:")
    declared_len = int(header.split(b":", 1)[1].strip())
    assert declared_len == len(body)
    parsed = json.loads(body.decode("utf-8"))
    assert parsed["id"] == 9
    assert parsed["result"]["ok"] is True


def test_write_emits_line_json_when_mode_line():
    out = io.BytesIO()
    mcp_tools._write({"jsonrpc": "2.0", "id": 10, "result": {"ok": True}}, out_stream=out, mode="line")
    parsed = _parse_line_messages(out.getvalue())

    assert len(parsed) == 1
    assert parsed[0]["id"] == 10
    assert parsed[0]["result"]["ok"] is True


def test_initialize_result_echoes_requested_protocol_version():
    result = mcp_tools._initialize_result("2024-11-05")

    assert result["protocolVersion"] == "2024-11-05"


def test_initialize_result_uses_default_protocol_without_request():
    result = mcp_tools._initialize_result()

    assert result["protocolVersion"] == mcp_tools.DEFAULT_PROTOCOL_VERSION


def test_main_processes_framed_initialize_tools_and_list_tasks(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    created = create_task(bp_dir, "MCP integration test")

    req = b"".join([
        _frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        _frame({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
        _frame({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        _frame({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_tasks", "arguments": {}},
        }, content_type_first=True),
    ])

    in_stream = io.BytesIO(req)
    out_stream = io.BytesIO()
    monkeypatch.setattr(mcp_tools, "BullpenClient", _ConnectedClient)
    monkeypatch.setattr(mcp_tools.sys, "stdin", io.TextIOWrapper(in_stream, encoding="utf-8"))
    stdout = io.TextIOWrapper(out_stream, encoding="utf-8")
    monkeypatch.setattr(mcp_tools.sys, "stdout", stdout)

    mcp_tools.main(bp_dir, "127.0.0.1", 5050)
    stdout.flush()
    responses = _parse_framed_messages(out_stream.getvalue())

    assert [r["id"] for r in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    tools = {t["name"]: t for t in responses[1]["result"]["tools"]}
    tool_names = tools.keys()
    assert "list_tasks" in tool_names
    assert "list_tickets_by_title" in tool_names
    assert "get_value" in tool_names
    assert "get_value_history" in tool_names
    assert "get_formula" in tool_names
    assert "set_formula" in tool_names
    assert "list_formula_functions" in tool_names
    assert "recalculate_value" in tool_names
    assert "recalculate_all_values" in tool_names
    assert "speak_text" in tool_names
    assert "removes any existing formula" in tools["set_value"]["description"]
    assert "Use set_formula" in tools["set_value"]["description"]
    assert "preserving the cell's label" in tools["set_formula"]["description"]
    assert "list_formula_functions" in tools["set_formula"]["description"]
    summary = json.loads(responses[2]["result"]["content"][0]["text"])
    ids = {item["id"] for item in summary}
    assert created["id"] in ids


def test_main_initialize_and_tools_list_do_not_require_socket_connect(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    req = b"".join([
        _frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        _frame({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    ])

    in_stream = io.BytesIO(req)
    out_stream = io.BytesIO()
    monkeypatch.setattr(
        mcp_tools.socketio,
        "Client",
        lambda **_kwargs: _NoConnectSio(),
    )
    monkeypatch.setattr(mcp_tools.sys, "stdin", io.TextIOWrapper(in_stream, encoding="utf-8"))
    stdout = io.TextIOWrapper(out_stream, encoding="utf-8")
    monkeypatch.setattr(mcp_tools.sys, "stdout", stdout)

    mcp_tools.main(bp_dir, "127.0.0.1", 5050)
    stdout.flush()
    responses = _parse_framed_messages(out_stream.getvalue())

    assert [r["id"] for r in responses] == [1, 2]


def test_main_processes_line_json_initialize_tools_and_list_tasks(tmp_workspace, monkeypatch):
    bp_dir = init_workspace(tmp_workspace)
    created = create_task(bp_dir, "MCP line-json test")

    req = b"\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8"),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}).encode("utf-8"),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8"),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_tasks", "arguments": {}},
        }).encode("utf-8"),
        b"",
    ])

    in_stream = io.BytesIO(req)
    out_stream = io.BytesIO()
    monkeypatch.setattr(mcp_tools, "BullpenClient", _ConnectedClient)
    monkeypatch.setattr(mcp_tools.sys, "stdin", io.TextIOWrapper(in_stream, encoding="utf-8"))
    stdout = io.TextIOWrapper(out_stream, encoding="utf-8")
    monkeypatch.setattr(mcp_tools.sys, "stdout", stdout)

    mcp_tools.main(bp_dir, "127.0.0.1", 5050)
    stdout.flush()
    responses = _parse_line_messages(out_stream.getvalue())

    assert [r["id"] for r in responses] == [1, 2, 3]
    tool_names = {t["name"] for t in responses[1]["result"]["tools"]}
    assert "list_tasks" in tool_names
    assert "list_tickets_by_title" in tool_names
    assert "get_value" in tool_names
    assert "get_value_history" in tool_names
    assert "get_formula" in tool_names
    assert "set_formula" in tool_names
    assert "list_formula_functions" in tool_names
    assert "recalculate_value" in tool_names
    assert "recalculate_all_values" in tool_names
    assert "speak_text" in tool_names
    summary = json.loads(responses[2]["result"]["content"][0]["text"])
    ids = {item["id"] for item in summary}
    assert created["id"] in ids
