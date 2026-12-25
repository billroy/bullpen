"""Tests for server/events.py — socket event handlers."""

import os
import sys
import tempfile
import time
import json
import threading
from datetime import datetime, timezone

import pytest

from server.agents import register_adapter
from server.agents.base import AgentAdapter
from server import events as events_mod
from server import mcp_auth
from server import tasks as task_mod
from server.app import create_app, socketio
from server.persistence import read_json, write_json
from server.validation import ValidationError
from server import service_worker as service_worker_mod
import server.workers as workers_mod
from tests.conftest import MockAdapter


def _condition(new_value, new_value_type, operator, configured_value):
    return events_mod._value_trigger_condition_matches(
        {"new_value": new_value, "new_value_type": new_value_type},
        {
            "value_trigger_condition_operator": operator,
            "value_trigger_condition_value": configured_value,
        },
    )


def test_value_trigger_condition_any_matches_without_value_type():
    result = _condition(None, None, "any", "ignored")

    assert result == {
        "matched": True,
        "operator": "any",
        "configured_value": "",
        "coerced_value": None,
        "coerced_value_type": None,
        "error": None,
    }


@pytest.mark.parametrize(
    ("new_value", "operator", "configured_value", "expected"),
    [
        (5, ">=", "5", True),
        (4.9, ">=", "5", False),
        (5, "==", "5.0", True),
        (5, "<", "10", True),
        (5, ">", "10", False),
    ],
)
def test_value_trigger_condition_numeric_relational_operators(new_value, operator, configured_value, expected):
    result = _condition(new_value, "number", operator, configured_value)

    assert result["matched"] is expected
    assert result["coerced_value_type"] == "number"
    assert result["error"] is None


@pytest.mark.parametrize("configured_value", ["", "5%", "$5", "1,000", "NaN", "Infinity"])
def test_value_trigger_condition_numeric_invalid_thresholds_do_not_match(configured_value):
    result = _condition(5, "number", ">=", configured_value)

    assert result["matched"] is False
    assert result["coerced_value"] is None
    assert result["coerced_value_type"] is None
    assert result["error"] == "comparison value is not a valid number"


def test_value_trigger_condition_numeric_contains_uses_raw_text():
    assert _condition(123, "number", "contains", "2")["matched"] is True
    assert _condition(345, "number", "contains", "2")["matched"] is False
    result = _condition(5.25, "number", "contains", ".2")

    assert result["matched"] is True
    assert result["coerced_value"] == ".2"
    assert result["coerced_value_type"] == "string"


def test_value_trigger_condition_string_contains_is_case_sensitive():
    assert _condition("release/2026-06", "string", "contains", "2026")["matched"] is True
    assert _condition("release/2026-06", "string", "contains", "Release")["matched"] is False


def test_value_trigger_condition_string_relational_ordering_is_lexicographic():
    assert _condition("10", "string", "<", "2")["matched"] is True
    assert _condition("Beta", "string", "<", "alpha")["matched"] is True
    assert _condition("release/2026-06", "string", "==", "release/2026-06")["matched"] is True


def test_value_trigger_condition_auto_value_can_change_effective_type():
    numeric = _condition(5, "number", "==", "5")
    string = _condition("05", "string", "==", "5")

    assert numeric["matched"] is True
    assert numeric["coerced_value_type"] == "number"
    assert string["matched"] is False
    assert string["coerced_value_type"] == "string"


@pytest.fixture
def client():
    """Create a Flask-SocketIO test client."""
    with tempfile.TemporaryDirectory(prefix="bullpen_test_") as ws:
        app = create_app(ws, no_browser=True)
        client = socketio.test_client(app)
        # Drain the state:init event
        client.get_received()
        yield client, app
        client.disconnect()


def get_event(client, name):
    """Find the first event with given name from received events."""
    for evt in client.get_received():
        if evt["name"] == name:
            return evt["args"][0]
    return None


def get_all_events(client, name):
    """Get all events with given name."""
    return [evt["args"][0] for evt in client.get_received() if evt["name"] == name]


def _wait_for_event(client, name, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in client.get_received():
            if evt["name"] == name:
                return evt["args"][0]
        time.sleep(0.05)
    return None


def test_formula_set_calculates_on_server_and_constant_write_clears_formula(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"name": "Input", "value": "4", "value_type": "number"},
    })
    get_event(c, "layout:updated")
    c.emit("worker:add", {
        "coord": {"col": 1, "row": 0}, "type": "value",
        "fields": {"name": "Output", "value": "0", "value_type": "auto"},
    })
    get_event(c, "layout:updated")

    c.emit("formula:set", {"ref": "B1", "formula": "=A1*2"})
    layout = get_event(c, "layout:updated")
    output = layout["slots"][1]
    assert output["value"] == 8
    assert output["formula"] == {"source": "=A1*2", "version": 1}
    assert output["formula_state"]["status"] == "ok"
    assert output["formula_state"]["dependencies"] == ["A1"]

    c.emit("formula:set", {"ref": "Output", "formula": "=A1*3"})
    edited = get_event(c, "layout:updated")["slots"][1]
    assert edited["name"] == "Output"
    assert edited["formula"]["source"] == "=A1*3"
    assert edited["value"] == 12

    c.emit("formula:recalculate", {"ref": "B1"})
    recalculated = get_event(c, "layout:updated")["slots"][1]
    assert recalculated["name"] == "Output"
    assert recalculated["formula"] == edited["formula"]
    assert recalculated["value"] == 12
    assert [entry["value"] for entry in recalculated["history"]][-2:] == [8, 12]

    c.emit("value:set", {"ref": "B1", "value": "=2+2", "value_type": "auto"})
    layout = get_event(c, "layout:updated")
    output = layout["slots"][1]
    assert output["value"] == "=2+2"
    assert output["name"] == "Output"
    assert output["resolved_value_type"] == "string"
    assert "formula" not in output
    assert "formula_state" not in output


def test_mcp_formula_set_creates_empty_coordinate_and_repeat_call_updates_it(client):
    browser, app = client
    for row, value in enumerate(range(1, 6), start=31):
        browser.emit("worker:add", {
            "coord": {"col": 3, "row": row}, "type": "value",
            "fields": {"value": value, "value_type": "number"},
        })
        assert get_event(browser, "layout:updated") is not None

    token = mcp_auth.read_workspace_mcp_token(app.config["bp_dir"])
    mcp_client = socketio.test_client(app, auth={"mcp_token": token})
    try:
        mcp_client.get_received()
        browser.get_received()

        mcp_client.emit("formula:set", {"ref": "D37", "formula": "=SUM(D32:D36)"})
        layout = get_event(mcp_client, "layout:updated")
        broadcast = get_event(browser, "layout:updated")
        formulas = [
            slot for slot in layout["slots"]
            if slot and slot.get("type") == "value" and slot.get("formula")
        ]

        assert broadcast["workspace_revision"] == layout["workspace_revision"]
        assert len(formulas) == 1
        assert formulas[0]["row"] == 36
        assert formulas[0]["col"] == 3
        assert formulas[0]["name"] == ""
        assert formulas[0]["value"] == 15
        assert formulas[0]["formula"]["source"] == "=SUM(D32:D36)"
        assert formulas[0]["formula_state"]["status"] == "ok"

        mcp_client.emit("formula:set", {"ref": "D37", "formula": "=SUM(D32:D35)"})
        updated = get_event(mcp_client, "layout:updated")
        formula_cells = [
            slot for slot in updated["slots"]
            if slot and slot.get("row") == 36 and slot.get("col") == 3
        ]
        assert len(formula_cells) == 1
        assert formula_cells[0]["value"] == 10
        assert formula_cells[0]["formula"]["source"] == "=SUM(D32:D35)"
    finally:
        mcp_client.disconnect()


def test_formula_set_empty_coordinate_rejects_name_collision_and_invalid_ref(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 4, "row": 36}, "type": "marker",
        "fields": {"name": "Occupied"},
    })
    assert get_event(c, "layout:updated") is not None

    c.emit("formula:set", {"ref": "E37", "formula": "=2+2"})
    collision = get_event(c, "error")
    assert collision["code"] == "coordinate_collision"
    assert "non-Value worker" in collision["message"]

    c.emit("formula:set", {"ref": "Missing Name", "formula": "=2+2"})
    missing = get_event(c, "error")
    assert missing["message"] == "Value not found: Missing Name"

    c.emit("formula:set", {"ref": "F37", "formula": "=" + ("1" * 10001)})
    invalid = get_event(c, "error")
    assert invalid["code"] == "#PARSE!"
    assert get_event(c, "layout:updated") is None


def test_ui_worker_configure_leading_equals_is_calculated_not_stored_as_text(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 28}, "type": "value",
        "fields": {"name": "", "value": "0", "value_type": "auto"},
    })
    layout = get_event(c, "layout:updated")
    slot_index = next(index for index, slot in enumerate(layout["slots"]) if slot and slot.get("row") == 28)

    # This is the payload emitted by browser windows opened before the
    # formula-specific client save path was introduced.
    c.emit("worker:configure", {"slot": slot_index, "fields": {"value": "=2+2"}})
    layout = get_event(c, "layout:updated")
    worker = layout["slots"][slot_index]

    assert worker["value"] == 4
    assert worker["resolved_value_type"] == "number"
    assert worker["formula"] == {"source": "=2+2", "version": 1}
    assert worker["formula_state"]["status"] == "ok"


def test_ui_worker_add_leading_equals_is_calculated_not_stored_as_text(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 28}, "type": "value",
        "fields": {"name": "Election", "unit": "days", "value": "=2+2", "value_type": "auto"},
    })
    layout = get_event(c, "layout:updated")
    worker = next(slot for slot in layout["slots"] if slot and slot.get("row") == 28)

    assert worker["value"] == 4
    assert worker["resolved_value_type"] == "number"
    assert worker["name"] == "Election"
    assert worker["unit"] == "day"
    assert worker["formula"] == {"source": "=2+2", "version": 1}
    assert worker["formula_state"]["status"] == "ok"


def test_ui_worker_add_formula_field_is_calculated(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 1, "row": 28}, "type": "value",
        "fields": {
            "name": "Election",
            "unit": "days",
            "value": "",
            "formula_source": "=3*3",
            "value_type": "string",
        },
    })
    layout = get_event(c, "layout:updated")
    worker = next(slot for slot in layout["slots"] if slot and slot.get("col") == 1)

    assert worker["value"] == "9"
    assert worker["value_type"] == "string"
    assert worker["resolved_value_type"] == "string"
    assert worker["name"] == "Election"
    assert worker["unit"] == "day"
    assert worker["formula"] == {"source": "=3*3", "version": 1}


def test_ui_formula_input_matrix_preserves_ranges_colons_and_literal_escape(client):
    c, _app = client
    for col, value in ((2, "10"), (2, "20")):
        row = 35 if value == "10" else 36
        c.emit("worker:add", {
            "coord": {"col": col, "row": row}, "type": "value",
            "fields": {"name": "", "value": value, "value_type": "auto"},
        })
        get_event(c, "layout:updated")

    c.emit("worker:add", {
        "coord": {"col": 2, "row": 37}, "type": "value",
        "fields": {"name": "", "value": "=SUM(C36:C37)", "value_type": "auto"},
    })
    layout = get_event(c, "layout:updated")
    range_worker = next(slot for slot in layout["slots"] if slot and slot.get("row") == 37)
    assert range_worker["value"] == 30
    assert range_worker["formula"]["source"] == "=SUM(C36:C37)"

    c.emit("worker:add", {
        "coord": {"col": 3, "row": 37}, "type": "value",
        "fields": {"name": "", "value": '=IF(TRUE,"left:right","no")', "value_type": "auto"},
    })
    layout = get_event(c, "layout:updated")
    colon_worker = next(slot for slot in layout["slots"] if slot and slot.get("col") == 3)
    assert colon_worker["value"] == "left:right"
    assert colon_worker["formula"]["source"] == '=IF(TRUE,"left:right","no")'

    c.emit("worker:add", {
        "coord": {"col": 4, "row": 37}, "type": "value",
        "fields": {"name": "", "value": "'=SUM(C36:C37)", "value_type": "auto"},
    })
    layout = get_event(c, "layout:updated")
    literal_worker = next(slot for slot in layout["slots"] if slot and slot.get("col") == 4)
    assert literal_worker["value"] == "=SUM(C36:C37)"
    assert literal_worker["resolved_value_type"] == "string"
    assert "formula" not in literal_worker


def test_ui_worker_configure_apostrophe_stores_literal_formula_text(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"value": "=2+2", "value_type": "auto"},
    })
    get_event(c, "layout:updated")

    c.emit("worker:configure", {"slot": 0, "fields": {"value": "'=3+3"}})
    layout = get_event(c, "layout:updated")
    worker = layout["slots"][0]
    assert worker["value"] == "=3+3"
    assert worker["resolved_value_type"] == "string"
    assert "formula" not in worker


def test_ui_formula_result_type_change_preserves_and_recalculates_formula(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"value": "=2+2", "value_type": "auto"},
    })
    get_event(c, "layout:updated")

    c.emit("worker:configure", {"slot": 0, "fields": {"value_type": "string"}})
    layout = get_event(c, "layout:updated")
    worker = layout["slots"][0]
    assert worker["value"] == "4"
    assert worker["value_type"] == "string"
    assert worker["resolved_value_type"] == "string"
    assert worker["formula"] == {"source": "=2+2", "version": 1}
    assert worker["formula_state"]["status"] == "ok"


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        ("=2+2*3", 8),
        ("=SUM(C36:C37)", 30),
        ('="Hello, world: [ok] (v1)! #50% / path?"', "Hello, world: [ok] (v1)! #50% / path?"),
    ],
)
def test_reentering_formula_source_preserves_source_value_and_history(client, formula, expected):
    c, _app = client
    for row, value in ((35, "10"), (36, "20")):
        c.emit("worker:add", {
            "coord": {"col": 2, "row": row}, "type": "value",
            "fields": {"value": value, "value_type": "auto"},
        })
        get_event(c, "layout:updated")

    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"value": formula, "value_type": "auto"},
    })
    before = get_event(c, "layout:updated")["slots"][2]
    before_history = list(before["history"])

    c.emit("formula:set", {"ref": "A1", "formula": formula})
    after = get_event(c, "layout:updated")["slots"][2]

    assert before["formula"]["source"] == formula
    assert after["formula"]["source"] == formula
    assert before["value"] == expected
    assert after["value"] == expected
    assert after["history"] == before_history


def test_formula_error_persists_source_and_preserves_last_successful_value(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"name": "Output", "value": "7", "value_type": "number"},
    })
    get_event(c, "layout:updated")

    c.emit("formula:set", {"ref": "A1", "formula": "=1/0"})
    layout = get_event(c, "layout:updated")
    output = layout["slots"][0]

    assert output["value"] == 7
    assert output["formula"]["source"] == "=1/0"
    assert output["formula_state"]["status"] == "error"
    assert output["formula_state"]["error_code"] == "#DIV/0!"


def test_worker_configure_cannot_write_formula_result_fields(client):
    c, _app = client
    c.emit("worker:add", {
        "coord": {"col": 0, "row": 0}, "type": "value",
        "fields": {"name": "Output", "value": "7", "value_type": "number"},
    })
    get_event(c, "layout:updated")

    c.emit("worker:configure", {
        "slot": 0,
        "fields": {"formula_state": {"status": "ok"}, "resolved_value_type": "string"},
    })
    layout = get_event(c, "layout:updated")
    output = layout["slots"][0]

    assert output["resolved_value_type"] == "number"
    assert "formula_state" not in output


def test_value_write_recalculates_chain_once_and_two_windows_do_not_duplicate_trigger(client):
    c1, app = client
    c2 = socketio.test_client(app)
    c2.get_received()
    try:
        c1.emit("worker:add", {
            "coord": {"col": 0, "row": 0}, "type": "value",
            "fields": {"name": "Input", "value": "2", "value_type": "number"},
        })
        get_event(c1, "layout:updated")
        c2.get_received()
        c1.emit("worker:add", {
            "coord": {"col": 1, "row": 0}, "type": "value",
            "fields": {"name": "Calculated", "value": "0", "value_type": "number"},
        })
        get_event(c1, "layout:updated")
        c2.get_received()
        c1.emit("formula:set", {"ref": "B1", "formula": "=A1*3"})
        get_event(c1, "layout:updated")
        c2.get_received()
        c1.emit("worker:add", {
            "coord": {"col": 2, "row": 0}, "type": "notification",
            "fields": {"name": "Formula Watcher"},
        })
        watcher_layout = get_event(c1, "layout:updated")
        c2.get_received()
        watcher_index = next(
            index for index, slot in enumerate(watcher_layout["slots"])
            if slot and slot.get("name") == "Formula Watcher"
        )
        c1.emit("worker:configure", {
            "slot": watcher_index,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "coord",
                "value_trigger_ref": "B1",
            },
        })
        get_event(c1, "layout:updated")
        c2.get_received()
        c1.get_received()

        c1.emit("value:set", {"ref": "A1", "value": 4, "value_type": "number"})
        events1 = c1.get_received()
        events2 = c2.get_received()
        layouts1 = [event["args"][0] for event in events1 if event["name"] == "layout:updated"]
        initial_generation = next(payload for payload in layouts1 if payload.get("calculation"))

        assert initial_generation["slots"][1]["value"] == 12
        assert initial_generation["calculation"]["changed_count"] == 1
        assert initial_generation["calculation"]["formula_revision"] == initial_generation["formula_revision"]
        assert initial_generation["calculation"]["workspace_revision"] == initial_generation["workspace_revision"]
        created_events = [event["args"][0] for event in events1 if event["name"] == "task:created"]
        assert len(created_events) == 1
        assert sum(event["name"] == "task:created" for event in events2) == 1
        assert created_events[0]["value_trigger"]["value_coord"] == "B1"
        workspace = app.config["manager"].all_workspaces()[0]
        synthetic = [
            task for task in task_mod.list_tasks(workspace.bp_dir)
            if task.get("trigger_kind") == "on_value_change"
        ]
        assert len(synthetic) == 1
    finally:
        c2.disconnect()


def test_direct_speech_payload_normalizes_defaults_and_voice():
    payload = events_mod._normalize_direct_speech_payload({"text": "  Hello Bullpen  "})

    assert payload["ephemeral"] is True
    speech = payload["channels"]["speech"]
    assert speech["text"] == "Hello Bullpen"
    assert speech["engine"] == "paradee"
    assert speech["voice"] == "heart_v3"
    assert speech["rate"] == 1.0
    assert speech["volume"] == 1.0

    payload = events_mod._normalize_direct_speech_payload({
        "text": "Hello",
        "engine": "paradee",
        "voice": "everly",
        "rate": 3,
        "volume": -1,
    })

    speech = payload["channels"]["speech"]
    assert speech["voice"] == "everly"
    assert speech["rate"] == 2.0
    assert speech["volume"] == 0.0


@pytest.mark.parametrize("engine", ["paradee", "default"])
def test_direct_speech_supports_all_paradee_voices(engine):
    for voice in events_mod.NOTIFICATION_PARADEE_VOICES:
        payload = events_mod._normalize_direct_speech_payload({
            "text": "Ready", "engine": engine, "voice": voice,
        })
        assert payload["channels"]["speech"]["voice"] == voice


def test_direct_speech_payload_rejects_invalid_paradee_voice():
    with pytest.raises(ValidationError):
        events_mod._normalize_direct_speech_payload({
            "text": "Hello",
            "engine": "paradee",
            "voice": "not-a-voice",
        })


def test_start_without_project_connects_with_empty_project_list(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    events = client.get_received()
    client.disconnect()

    assert app.config["startup_workspace_id"] is None
    assert [evt for evt in events if evt["name"] == "state:init"] == []
    project_events = [evt for evt in events if evt["name"] == "projects:updated"]
    assert project_events
    assert project_events[-1]["args"][0] == []


def test_start_without_project_hides_stale_workspace_root_registry_entry(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    global_dir = tmp_path / "home" / ".bullpen"
    global_dir.mkdir(parents=True)
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")
    monkeypatch.setenv("BULLPEN_HIDE_UNAVAILABLE_PROJECTS", "1")
    write_json(
        str(global_dir / "projects.json"),
        {
            "version": 1,
            "projects": [
                {"id": "stale-root", "path": str(workspace_root), "name": "old-root"},
            ],
        },
    )

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    events = client.get_received()
    client.disconnect()

    project_events = [evt for evt in events if evt["name"] == "projects:updated"]
    assert project_events
    assert project_events[-1]["args"][0] == []


def test_project_add_from_startupless_mode_activates_project(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    project = workspace_root / "project-a"
    project.mkdir(parents=True)
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    client.get_received()

    client.emit("project:add", {"path": str(project)})
    events = client.get_received()
    client.disconnect()

    state_events = [evt["args"][0] for evt in events if evt["name"] == "state:init"]
    assert state_events
    assert state_events[-1]["switchTo"] is True
    ws_id = state_events[-1]["workspaceId"]
    assert app.config["manager"].get_workspace_path(ws_id) == str(project.resolve())
    assert os.path.isdir(project / ".bullpen")
    assert not os.path.exists(workspace_root / ".bullpen")


def test_project_add_accepts_name_under_configured_projects_root(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    project = workspace_root / "project-a"
    project.mkdir(parents=True)
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    initial_events = client.get_received()
    settings = [evt["args"][0] for evt in initial_events if evt["name"] == "project:settings"]

    client.emit("project:add", {"path": "project-a"})
    events = client.get_received()
    client.disconnect()

    assert settings and settings[-1] == {"projectsRoot": str(workspace_root.resolve())}
    state_events = [evt["args"][0] for evt in events if evt["name"] == "state:init"]
    assert state_events
    ws_id = state_events[-1]["workspaceId"]
    assert app.config["manager"].get_workspace_path(ws_id) == str(project.resolve())


def test_last_ai_selection_is_used_for_new_workers_across_projects(tmp_path):
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    global_dir = tmp_path / "home" / ".bullpen"

    app = create_app(str(project_a), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    client.get_received()

    client.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
    client.get_received()
    client.emit("worker:configure", {
        "slot": 0,
        "fields": {"agent": "codex", "model": "gpt-5.3-codex"},
    })
    events = client.get_received()
    global_events = [evt["args"][0] for evt in events if evt["name"] == "global:settings"]
    assert global_events
    assert global_events[-1]["last_ai_selection"] == {"agent": "codex", "model": "gpt-5.3-codex"}

    client.emit("project:add", {"path": str(project_b)})
    events = client.get_received()
    state_events = [evt["args"][0] for evt in events if evt["name"] == "state:init"]
    project_b_id = state_events[-1]["workspaceId"]
    assert state_events[-1]["globalSettings"]["last_ai_selection"] == {
        "agent": "codex",
        "model": "gpt-5.3-codex",
    }

    client.emit("worker:add", {
        "workspaceId": project_b_id,
        "slot": 0,
        "type": "ai",
    })
    layout = get_event(client, "layout:updated")
    client.disconnect()

    worker = layout["slots"][0]
    assert worker["agent"] == "codex"
    assert worker["model"] == "gpt-5.3-codex"


def test_start_without_project_refresh_requires_join_for_registered_project(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    project = workspace_root / "project-a"
    project.mkdir(parents=True)
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    first_app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    first_client = socketio.test_client(first_app)
    first_client.get_received()
    first_client.emit("project:add", {"path": str(project)})
    first_events = first_client.get_received()
    first_client.disconnect()
    ws_id = [evt["args"][0] for evt in first_events if evt["name"] == "state:init"][-1]["workspaceId"]

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    refresh_events = client.get_received()
    assert [evt for evt in refresh_events if evt["name"] == "state:init"] == []
    project_updates = [evt for evt in refresh_events if evt["name"] == "projects:updated"]
    assert project_updates[-1]["args"][0] == [{"id": ws_id, "name": "project-a", "available": True}]

    bp_dir = app.config["manager"].get_bp_dir(ws_id)
    controller = service_worker_mod.get_controller(bp_dir, ws_id, 0, socketio=None)
    with controller._lock:
        controller._state = "running"
        controller._pid = 4343
        controller._started_at = "2026-09-29T14:00:00Z"

    client.emit("project:join", {"workspaceId": ws_id})
    join_events = client.get_received()
    client.disconnect()
    state_events = [evt["args"][0] for evt in join_events if evt["name"] == "state:init"]
    assert state_events
    assert state_events[-1]["workspaceId"] == ws_id
    service_states = [evt["args"][0] for evt in join_events if evt["name"] == "service:state"]
    assert [evt["name"] for evt in join_events].index("state:init") < [
        evt["name"] for evt in join_events
    ].index("service:state")
    assert service_states
    assert service_states[-1]["workspaceId"] == ws_id
    assert service_states[-1]["state"] == "running"
    assert service_states[-1]["started_at"] == "2026-09-29T14:00:00Z"


def test_initial_connect_replays_running_service_state_to_new_client(client):
    existing, app = client
    existing.emit("worker:paste", {
        "coord": {"col": 0, "row": 0},
        "worker": {
            "type": "service",
            "name": "Autostart Service",
            "command_source": "procfile",
            "procfile_process": "web",
        },
    })
    existing.get_received()

    ws_id = app.config["startup_workspace_id"]
    controller = service_worker_mod.get_controller(app.config["bp_dir"], ws_id, 0, socketio=None)
    with controller._lock:
        controller._state = "running"
        controller._pid = 4242
        controller._started_at = "2026-09-29T13:00:00Z"

    late_client = socketio.test_client(app)
    events = late_client.get_received()
    late_client.disconnect()

    assert [evt for evt in events if evt["name"] == "state:init"]
    service_states = [evt["args"][0] for evt in events if evt["name"] == "service:state"]
    assert [evt["name"] for evt in events].index("state:init") < [
        evt["name"] for evt in events
    ].index("service:state")
    assert service_states == [{
        "slot": 0,
        "state": "running",
        "health": None,
        "pid": 4242,
        "started_at": "2026-09-29T13:00:00Z",
        "exit_code": None,
        "config_hash": None,
        "active_config_hash": None,
        "last_error": None,
        "workspaceId": ws_id,
    }]
    assert [evt for evt in existing.get_received() if evt["name"] == "service:state"] == []


def test_worker_start_joins_workspace_before_start_broadcast(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    project = workspace_root / "project-a"
    project.mkdir(parents=True)
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")
    register_adapter("mock", MockAdapter(output="done"))

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    owner = socketio.test_client(app)
    owner.get_received()
    owner.emit("project:add", {"path": str(project)})
    add_events = owner.get_received()
    owner.disconnect()
    ws_id = [evt["args"][0] for evt in add_events if evt["name"] == "state:init"][-1]["workspaceId"]
    bp_dir = app.config["manager"].get_bp_dir(ws_id)

    task = task_mod.create_task(bp_dir, "Room membership start", status="assigned")
    layout = read_json(os.path.join(bp_dir, "layout.json"))
    layout["slots"] = [{
        "row": 0,
        "col": 0,
        "profile": "test",
        "name": "Room Worker",
        "agent": "mock",
        "model": "mock-model",
        "activation": "manual",
        "disposition": "review",
        "watch_column": None,
        "expertise_prompt": "",
        "max_retries": 0,
        "task_queue": [task["id"]],
        "state": "idle",
        "paused": False,
    }]
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    client = socketio.test_client(app)
    assert [evt for evt in client.get_received() if evt["name"] == "state:init"] == []

    client.emit("worker:start", {"workspaceId": ws_id, "slot": 0})

    updated_layout = _wait_for_event(client, "layout:updated")
    client.disconnect()
    assert updated_layout is not None
    assert updated_layout["workspaceId"] == ws_id
    assert updated_layout["slots"][0]["state"] == "working"


def test_project_root_guard_rejects_outside_paths(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    client.get_received()

    client.emit("project:add", {"path": str(outside)})
    error = get_event(client, "error")
    client.disconnect()

    assert error is not None
    assert "Project path must be inside" in error["message"]


def test_project_root_guard_rejects_symlink_escape(tmp_path, monkeypatch):
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace_root / "outside-link"
    link.symlink_to(outside, target_is_directory=True)
    global_dir = tmp_path / "home" / ".bullpen"
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(workspace_root))
    monkeypatch.setenv("BULLPEN_START_WITHOUT_PROJECT", "1")

    app = create_app(str(workspace_root), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    client.get_received()

    client.emit("project:add", {"path": str(link)})
    error = get_event(client, "error")
    client.disconnect()

    assert error is not None
    assert "Project path must be inside" in error["message"]


class ChatUsageAdapter(AgentAdapter):
    @property
    def name(self):
        return "chat-usage-mock"

    def available(self):
        return True

    def build_argv(self, prompt, model, workspace, bp_dir=None):
        import sys
        script = (
            "import json; "
            "print(json.dumps({'type':'result','is_error':False,'result':'ok',"
            "'usage':{'input_tokens':11,'output_tokens':7,'cached_input_tokens':3}}))"
        )
        return [sys.executable, "-c", script]

    def parse_output(self, stdout, stderr, exit_code):
        return {"success": True, "output": stdout.strip(), "error": None, "usage": {}}

    def format_stream_line(self, line):
        return None


class ChatFailingAdapter(AgentAdapter):
    @property
    def name(self):
        return "chat-failing-mock"

    def available(self):
        return True

    def build_argv(self, prompt, model, workspace, bp_dir=None):
        import sys
        script = (
            "import sys; "
            "sys.stderr.write('ModelNotFoundError: Requested entity was not found.\\n'); "
            "sys.exit(1)"
        )
        return [sys.executable, "-c", script]

    def parse_output(self, stdout, stderr, exit_code):
        if exit_code != 0:
            return {"success": False, "output": (stdout or "").strip(), "error": (stderr or "").strip(), "usage": {}}
        return {"success": True, "output": (stdout or "").strip(), "error": None, "usage": {}}

    def format_stream_line(self, line):
        return None


class ChatEnvAdapter(AgentAdapter):
    def __init__(self):
        self.cleanup_path = None

    @property
    def name(self):
        return "chat-env-mock"

    def available(self):
        return True

    def build_argv(self, prompt, model, workspace, bp_dir=None):
        script = (
            "import os; "
            "print(os.environ.get('BULLPEN_CHAT_ENV_TEST', 'missing'))"
        )
        return [sys.executable, "-c", script]

    def prepare_env(self, workspace, bp_dir=None, task_id=None):
        env = os.environ.copy()
        env["BULLPEN_CHAT_ENV_TEST"] = "prepared"
        self.cleanup_path = tempfile.mkdtemp(prefix="bullpen-chat-env-test-")
        return env, self.cleanup_path

    def parse_output(self, stdout, stderr, exit_code):
        return {"success": exit_code == 0, "output": stdout.strip(), "error": stderr.strip(), "usage": {}}


class ChatHangingAdapter(AgentAdapter):
    def __init__(self, pid_file):
        self.pid_file = str(pid_file)

    @property
    def name(self):
        return "chat-hanging-mock"

    def available(self):
        return True

    def build_argv(self, prompt, model, workspace, bp_dir=None):
        script = (
            "import os, time; "
            f"open({json.dumps(self.pid_file)}, 'w', encoding='utf-8').write(str(os.getpid())); "
            "time.sleep(30)"
        )
        return [sys.executable, "-c", script]

    def parse_output(self, stdout, stderr, exit_code):
        return {"success": exit_code == 0, "output": stdout.strip(), "error": stderr.strip(), "usage": {}}


class TestTaskEvents:
    def test_create_task(self, client):
        c, app = client
        c.emit("task:create", {"title": "Test Task", "type": "bug", "priority": "high"})
        task = get_event(c, "task:created")
        assert task is not None
        assert task["title"] == "Test Task"
        assert task["type"] == "bug"
        assert task["priority"] == "high"
        assert task["status"] == "inbox"
        assert task["id"]

        # Verify file was written
        path = os.path.join(app.config["bp_dir"], "tasks", f"{task['id']}.md")
        assert os.path.exists(path)

    def test_update_task(self, client):
        c, app = client
        c.emit("task:create", {"title": "Update Me"})
        task = get_event(c, "task:created")

        c.emit("task:update", {"id": task["id"], "status": "assigned", "priority": "urgent"})
        updated = get_event(c, "task:updated")
        assert updated is not None
        assert updated["status"] == "assigned"
        assert updated["priority"] == "urgent"
        assert updated["title"] == "Update Me"

    def test_mcp_status_update_for_owned_task_records_final_status(self, client):
        c, app = client
        bp_dir = app.config["bp_dir"]
        layout = read_json(os.path.join(bp_dir, "layout.json"))
        layout["slots"] = [{
            "row": 0, "col": 0,
            "profile": "test",
            "name": "Test Worker",
            "agent": "mock",
            "model": "mock-model",
            "activation": "manual",
            "disposition": "random:",
            "watch_column": None,
            "expertise_prompt": "",
            "max_retries": 0,
            "task_queue": [],
            "state": "idle",
        }]
        write_json(os.path.join(bp_dir, "layout.json"), layout)

        c.emit("task:create", {"title": "MCP final status"})
        task = get_event(c, "task:created")
        workers_mod.assign_task(bp_dir, 0, task["id"])
        c.get_received()

        token = mcp_auth.read_workspace_mcp_token(bp_dir)
        mcp_client = socketio.test_client(app, auth={"mcp_token": token})
        try:
            mcp_client.get_received()
            mcp_client.emit("task:update", {"id": task["id"], "status": "done"})
            updated = get_event(mcp_client, "task:updated")
            assert updated["status"] == "assigned"
            assert str(updated["assigned_to"]) == "0"
            assert updated["worker_requested_status"] == "done"
            updated_layout = read_json(os.path.join(bp_dir, "layout.json"))
            assert task["id"] in updated_layout["slots"][0]["task_queue"]
        finally:
            mcp_client.disconnect()

    def test_create_task_auto_joins_target_workspace_on_first_action(self, client):
        c, app = client
        c2 = socketio.test_client(app)
        c2.get_received()
        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "auto-join-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            listed = project_updates[-1]["args"][0]
            ws_id = next(p["id"] for p in listed if p["name"] == "auto-join-project")

            c2.emit("task:create", {"workspaceId": ws_id, "title": "Cross-workspace create"})
            created = get_event(c2, "task:created")
            err = get_event(c2, "error")

            assert err is None
            assert created is not None
            assert created["title"] == "Cross-workspace create"
            assert created["workspaceId"] == ws_id
        c2.disconnect()

    def test_clone_project_defaults_to_configured_projects_root(self, client, monkeypatch, tmp_path):
        c, _app = client
        projects_root = tmp_path / "projects"
        projects_root.mkdir()
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            os.makedirs(argv[3])
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(projects_root))
        monkeypatch.setattr("server.events.subprocess.run", fake_run)

        c.emit("project:clone", {"url": "https://example.test/busy-deck.git"})

        events = c.get_received()
        by_name = {evt["name"]: evt["args"][0] for evt in events}
        err = by_name.get("error")
        started = by_name.get("project:clone:started")
        succeeded = by_name.get("project:clone:succeeded")
        assert err is None
        assert started == {"url": "https://example.test/busy-deck.git", "path": str(projects_root / "busy-deck")}
        assert succeeded["url"] == "https://example.test/busy-deck.git"
        assert succeeded["path"] == str(projects_root / "busy-deck")
        assert succeeded["workspaceId"]
        assert calls
        assert calls[0][0] == [
            "git",
            "clone",
            "https://example.test/busy-deck.git",
            str(projects_root / "busy-deck"),
        ]

    def test_delete_task(self, client):
        c, app = client
        c.emit("task:create", {"title": "Delete Me"})
        task = get_event(c, "task:created")

        c.emit("task:delete", {"id": task["id"]})
        deleted = get_event(c, "task:deleted")
        assert deleted is not None
        assert deleted["id"] == task["id"]

        # Verify file removed
        path = os.path.join(app.config["bp_dir"], "tasks", f"{task['id']}.md")
        assert not os.path.exists(path)

    def test_clear_output(self, client):
        c, app = client
        c.emit("task:create", {"title": "Clear Output", "description": "Keep this"})
        task = get_event(c, "task:created")

        # Add some agent output
        body_with_output = task["body"] + "\n## Agent Output\n\nSome output.\n"
        c.emit("task:update", {"id": task["id"], "body": body_with_output})
        c.get_received()  # drain

        c.emit("task:clear_output", {"id": task["id"]})
        cleared = get_event(c, "task:updated")
        assert cleared is not None
        assert "## Agent Output" not in cleared["body"]
        assert "Keep this" in cleared["body"]

    def test_create_with_tags(self, client):
        c, _ = client
        c.emit("task:create", {"title": "Tagged", "tags": ["backend", "api"]})
        task = get_event(c, "task:created")
        assert task["tags"] == ["backend", "api"]

    def test_update_missing_id(self, client):
        c, _ = client
        c.emit("task:update", {"status": "done"})
        err = get_event(c, "error")
        assert err is not None
        assert "requires id" in err["message"]

    def test_delete_missing_id(self, client):
        c, _ = client
        c.emit("task:delete", {})
        err = get_event(c, "error")
        assert err is not None

    def test_assign_rejects_invalid_task_id(self, client):
        c, _ = client
        c.emit("task:assign", {"task_id": "…", "slot": 0})
        err = get_event(c, "error")
        assert err is not None
        assert "Invalid task_id" in err["message"]

    def test_assign_rejects_missing_task(self, client):
        c, _ = client
        c.emit("task:assign", {"task_id": "missing_task", "slot": 0})
        err = get_event(c, "error")
        assert err is not None
        assert err["message"] == "Task not found: missing_task"

    def test_full_lifecycle(self, client):
        """Create → update → delete lifecycle."""
        c, app = client
        # Create
        c.emit("task:create", {"title": "Lifecycle Task"})
        task = get_event(c, "task:created")
        task_id = task["id"]

        # Update
        c.emit("task:update", {"id": task_id, "status": "in_progress"})
        updated = get_event(c, "task:updated")
        assert updated["status"] == "in_progress"

        # Delete
        c.emit("task:delete", {"id": task_id})
        deleted = get_event(c, "task:deleted")
        assert deleted["id"] == task_id

        # Verify gone from disk
        path = os.path.join(app.config["bp_dir"], "tasks", f"{task_id}.md")
        assert not os.path.exists(path)

    def test_update_into_watched_column_claims_second_ticket_with_other_idle_watcher(self, client):
        """A second ticket entering a watched column while the first watcher is
        busy should be claimed through the real task:update event path."""
        class SlowAdapter(MockAdapter):
            @property
            def name(self):
                return "slow-mock"

            def build_argv(self, prompt, model, workspace, bp_dir=None):
                return [sys.executable, "-c", "import time; time.sleep(5)"]

        c, app = client
        register_adapter("slow-mock", SlowAdapter(output="slow"))
        register_adapter("mock", MockAdapter(output="fast"))

        bp_dir = app.config["bp_dir"]
        layout = read_json(os.path.join(bp_dir, "layout.json"))
        base = {
            "profile": "test", "activation": "on_queue",
            "disposition": "implemented", "watch_column": "approved",
            "expertise_prompt": "", "max_retries": 0,
            "paused": False, "task_queue": [], "state": "idle",
            "last_trigger_time": None,
        }
        layout["slots"] = [
            {**base, "row": 0, "col": 0, "name": "W1", "agent": "slow-mock", "model": "mock-model"},
            {**base, "row": 0, "col": 1, "name": "W2", "agent": "mock", "model": "mock-model"},
        ]
        write_json(os.path.join(bp_dir, "layout.json"), layout)

        c.emit("task:create", {"title": "Task 1"})
        task1 = get_event(c, "task:created")
        c.emit("task:update", {"id": task1["id"], "status": "approved"})
        time.sleep(0.4)
        c.get_received()

        c.emit("task:create", {"title": "Task 2"})
        task2 = get_event(c, "task:created")
        c.emit("task:update", {"id": task2["id"], "status": "approved"})
        time.sleep(0.6)

        updates = [
            evt["args"][0]
            for evt in c.get_received()
            if evt["name"] == "task:updated" and evt["args"] and evt["args"][0].get("id") == task2["id"]
        ]
        assert any(update.get("status") == "approved" for update in updates)
        assert any(update.get("status") == "assigned" and str(update.get("assigned_to")) == "1" for update in updates)
        assert any(update.get("status") == "in_progress" and str(update.get("assigned_to")) == "1" for update in updates)

    def test_update_into_watched_column_does_not_deadlock_on_start_failure(self, client, monkeypatch):
        """Watch-column auto-start failures must not deadlock later UI events."""
        c, app = client
        register_adapter("mock", MockAdapter(output="fast"))

        bp_dir = app.config["bp_dir"]
        layout = read_json(os.path.join(bp_dir, "layout.json"))
        layout["slots"] = [{
            "row": 0, "col": 0,
            "profile": "test", "name": "Watcher",
            "agent": "mock", "model": "mock-model",
            "activation": "on_queue", "disposition": "review",
            "watch_column": "approved", "expertise_prompt": "",
            "max_retries": 0, "task_queue": [], "state": "idle",
            "paused": False, "last_trigger_time": None,
            "use_worktree": True,
        }]
        write_json(os.path.join(bp_dir, "layout.json"), layout)

        monkeypatch.setattr(workers_mod, "_setup_worktree", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))

        c.emit("task:create", {"title": "Task 1"})
        task1 = get_event(c, "task:created")
        c.emit("task:update", {"id": task1["id"], "status": "approved"})

        blocked = None
        deadline = time.time() + 2.0
        while time.time() < deadline:
            for evt in c.get_received():
                if evt["name"] == "task:updated":
                    payload = evt["args"][0]
                    if payload.get("id") == task1["id"] and payload.get("status") == "blocked":
                        blocked = payload
                        break
            if blocked:
                break
            time.sleep(0.05)

        assert blocked is not None

        c.emit("task:create", {"title": "Task 2"})
        task2 = get_event(c, "task:created")
        assert task2 is not None

    def test_archive_task(self, client):
        c, app = client
        c.emit("task:create", {"title": "Archive Me"})
        task = get_event(c, "task:created")

        c.emit("task:archive", {"id": task["id"]})
        deleted = get_event(c, "task:deleted")
        assert deleted is not None
        assert deleted["id"] == task["id"]

        # Verify moved to archive
        src = os.path.join(app.config["bp_dir"], "tasks", f"{task['id']}.md")
        dst = os.path.join(app.config["bp_dir"], "tasks", "archive", f"{task['id']}.md")
        assert not os.path.exists(src)
        assert os.path.exists(dst)

    def test_archive_done_tasks(self, client):
        c, app = client
        # Create a done task and an active task
        c.emit("task:create", {"title": "Done Task"})
        t1 = get_event(c, "task:created")
        c.emit("task:update", {"id": t1["id"], "status": "done"})
        c.get_received()

        c.emit("task:create", {"title": "Active Task"})
        t2 = get_event(c, "task:created")

        c.emit("task:archive-done", {})
        events = get_all_events(c, "task:deleted")
        archived_ids = {e["id"] for e in events}
        assert t1["id"] in archived_ids
        assert t2["id"] not in archived_ids

        # Active task still on disk
        active_path = os.path.join(app.config["bp_dir"], "tasks", f"{t2['id']}.md")
        assert os.path.exists(active_path)

    def test_archive_column_archives_many_done_tasks(self, client):
        c, app = client
        done_tasks = []
        for i in range(53):
            c.emit("task:create", {"title": f"Done Task {i}", "status": "done"})
            done_tasks.append(get_event(c, "task:created"))
        c.emit("task:create", {"title": "Active Task", "status": "inbox"})
        active = get_event(c, "task:created")

        c.emit("task:archive-column", {"status": "done"})

        archived_events = get_all_events(c, "task:deleted")
        archived_ids = {event["id"] for event in archived_events}
        expected_ids = {task["id"] for task in done_tasks}
        assert archived_ids == expected_ids
        assert active["id"] not in archived_ids
        for task in done_tasks:
            assert not os.path.exists(os.path.join(app.config["bp_dir"], "tasks", f"{task['id']}.md"))
            assert os.path.exists(os.path.join(app.config["bp_dir"], "tasks", "archive", f"{task['id']}.md"))
        assert os.path.exists(os.path.join(app.config["bp_dir"], "tasks", f"{active['id']}.md"))

    def test_task_list_scope_live_vs_archived(self, client):
        c, _ = client
        c.emit("task:create", {"title": "Live Task"})
        live_task = get_event(c, "task:created")
        c.get_received()

        c.emit("task:archive", {"id": live_task["id"]})
        c.get_received()

        c.emit("task:list", {"scope": "live"})
        live_list = get_event(c, "task:list")
        assert live_list is not None
        assert live_list["scope"] == "live"
        assert all(t["id"] != live_task["id"] for t in live_list["tasks"])

        c.emit("task:list", {"scope": "archived"})
        archived_list = get_event(c, "task:list")
        assert archived_list is not None
        assert archived_list["scope"] == "archived"
        assert any(t["id"] == live_task["id"] for t in archived_list["tasks"])

    def test_task_paste_creates_new_backlog_ticket_without_waking_watcher(self, client):
        c, app = client
        write_json(
            os.path.join(app.config["bp_dir"], "layout.json"),
            {
                "slots": [
                    {
                        "name": "Backlog watcher",
                        "type": "ai",
                        "activation": "on_queue",
                        "watch_column": "backlog",
                        "task_queue": [],
                        "state": "idle",
                        "col": 0,
                        "row": 0,
                    }
                ]
            },
        )

        c.emit("task:paste", {
            "ticket": {
                "id": "source-1",
                "title": "Copied ticket",
                "body": "Original body",
                "status": "assigned",
                "assigned_to": "Old worker",
                "priority": "high",
                "type": "bug",
                "tags": ["copy"],
            }
        })

        events = c.get_received()
        pasted = next(evt["args"][0] for evt in events if evt["name"] == "task:pasted")
        created = next(evt["args"][0] for evt in events if evt["name"] == "task:created")
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        stored = task_mod.read_task(app.config["bp_dir"], created["id"])

        assert pasted["kind"] == "ticket-fragment"
        assert created["id"] != "source-1"
        assert stored["title"] == "Copied ticket"
        assert stored["status"] == "backlog"
        assert stored["assigned_to"] == ""
        assert stored["source_task_id"] == "source-1"
        assert stored["source_status"] == "assigned"
        assert "Original body" in stored["body"]
        assert layout["slots"][0]["task_queue"] == []
        assert layout["slots"][0]["state"] == "idle"

    def test_task_paste_group_creates_fresh_unassigned_tickets(self, client):
        c, app = client

        c.emit("task:paste_group", {
            "target_status": "inbox",
            "tickets": [
                {"id": "source-a", "title": "Ticket A", "status": "done", "priority": "low"},
                {"id": "source-b", "title": "Ticket B", "status": "in_progress", "priority": "urgent"},
            ],
        })

        events = c.get_received()
        pasted = next(evt["args"][0] for evt in events if evt["name"] == "task:pasted")
        created = [evt["args"][0] for evt in events if evt["name"] == "task:created"]
        stored = [task_mod.read_task(app.config["bp_dir"], task["id"]) for task in created]

        assert pasted["kind"] == "ticket-fragment-group"
        assert pasted["imported"] == {"tickets": 2}
        assert {task["title"] for task in stored} == {"Ticket A", "Ticket B"}
        assert {task["status"] for task in stored} == {"inbox"}
        assert {task["assigned_to"] for task in stored} == {""}
        assert {task["source_task_id"] for task in stored} == {"source-a", "source-b"}


class TestWorkerEvents:
    def test_worker_transfer_copies_over_socket(self):
        with tempfile.TemporaryDirectory(prefix="bullpen_transfer_socket_") as root:
            ws_a = os.path.join(root, "project-a")
            ws_b = os.path.join(root, "project-b")
            os.makedirs(ws_a)
            os.makedirs(ws_b)
            app = create_app(ws_a, no_browser=True)
            manager = app.config["manager"]
            ws_a_id = app.config["startup_workspace_id"]
            ws_b_id = manager.register_project(ws_b, name="Project B")

            bp_a = manager.get_bp_dir(ws_a_id)
            layout = read_json(os.path.join(bp_a, "layout.json"))
            while len(layout["slots"]) <= 0:
                layout["slots"].append(None)
            layout["slots"][0] = {
                "name": "Alpha",
                "state": "idle",
                "task_queue": [],
                "activation": "manual",
                "disposition": "review",
            }
            write_json(os.path.join(bp_a, "layout.json"), layout)

            source = socketio.test_client(app)
            dest = socketio.test_client(app)
            source.get_received()
            dest.get_received()
            dest.emit("project:join", {"workspaceId": ws_b_id})
            dest.get_received()

            source.emit("worker:transfer", {
                "workspaceId": ws_a_id,
                "source_workspace_id": ws_a_id,
                "source_slot": 0,
                "source_slots": [0],
                "dest_workspace_id": ws_b_id,
                "mode": "copy",
            })

            transferred = _wait_for_event(source, "worker:transferred")
            dest_layout = _wait_for_event(dest, "layout:updated")

            assert transferred is not None
            assert transferred["workspaceId"] == ws_a_id
            assert transferred["ok"] is True
            assert transferred["count"] == 1
            assert dest_layout is not None
            assert dest_layout["workspaceId"] == ws_b_id
            assert any(slot and slot.get("name") == "Alpha" for slot in dest_layout["slots"])

            source.disconnect()
            dest.disconnect()

    def test_worker_group_transfer_rolls_back_all_members_on_later_failure(self, monkeypatch):
        with tempfile.TemporaryDirectory(prefix="bullpen_transfer_group_socket_") as root:
            ws_a = os.path.join(root, "project-a")
            ws_b = os.path.join(root, "project-b")
            os.makedirs(ws_a)
            os.makedirs(ws_b)
            app = create_app(ws_a, no_browser=True)
            manager = app.config["manager"]
            ws_a_id = app.config["startup_workspace_id"]
            ws_b_id = manager.register_project(ws_b, name="Project B")
            bp_a = manager.get_bp_dir(ws_a_id)
            bp_b = manager.get_bp_dir(ws_b_id)
            source_layout_path = os.path.join(bp_a, "layout.json")
            source_layout = read_json(source_layout_path)
            source_layout["slots"] = [
                {"name": "Alpha", "type": "ai", "state": "idle", "task_queue": []},
                {"name": "Beta", "type": "ai", "state": "idle", "task_queue": []},
            ]
            write_json(source_layout_path, source_layout)
            destination_before = read_json(os.path.join(bp_b, "layout.json"))

            original_transfer = events_mod.transfer_worker
            calls = 0

            def fail_second(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise events_mod.TransferError("simulated second-member failure", 500)
                return original_transfer(*args, **kwargs)

            monkeypatch.setattr(events_mod, "transfer_worker", fail_second)
            source = socketio.test_client(app)
            source.get_received()
            source.emit("worker:transfer", {
                "workspaceId": ws_a_id,
                "source_workspace_id": ws_a_id,
                "source_slots": [0, 1],
                "dest_workspace_id": ws_b_id,
                "mode": "move",
            })

            error = _wait_for_event(source, "worker:transfer:error")
            assert error is not None
            assert error["results"] == []
            assert error["rolled_back"] is True
            assert error["rolled_back_count"] == 1
            restored_source = read_json(source_layout_path)
            restored_destination = read_json(os.path.join(bp_b, "layout.json"))
            assert [slot["name"] for slot in restored_source["slots"]] == ["Alpha", "Beta"]
            assert restored_destination == destination_before
            operations_dir = os.path.join(bp_a, "operations")
            assert not os.path.isdir(operations_dir) or not os.listdir(operations_dir)
            source.disconnect()

    def test_worker_transfer_rest_routes_are_removed(self, client):
        _c, app = client
        routes = {rule.rule for rule in app.url_map.iter_rules()}
        assert "/api/worker/transfer" not in routes
        assert "/api/worker/transfer_group" not in routes

    def test_add_worker(self, client):
        c, app = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        layout = get_event(c, "layout:updated")
        assert layout is not None
        assert layout["slots"][0] is not None
        assert layout["slots"][0]["type"] == "ai"
        assert layout["slots"][0]["name"] == "Feature Architect"
        assert layout["slots"][0]["state"] == "idle"

    def test_add_value_worker(self, client):
        c, app = client
        c.emit("worker:add", {
            "coord": {"col": 27, "row": 4},
            "type": "value",
            "fields": {
                "name": "Build Number",
                "value": "00123",
                "value_type": "auto",
                "format": {"kind": "number", "places": 99},
            },
        })
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]

        assert worker["type"] == "value"
        assert worker["row"] == 4
        assert worker["col"] == 27
        assert worker["name"] == "Build Number"
        assert worker["value"] == "00123"
        assert worker["resolved_value_type"] == "string"
        assert worker["format"] == {"kind": "number", "places": 10, "grouping": True}
        assert worker["save_history"] is True
        assert worker["updated_at"]
        assert [entry["value"] for entry in worker["history"]] == ["00123"]
        assert "task_queue" not in worker
        assert "state" not in worker

    def test_add_value_worker_can_disable_default_history(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Build Number", "value": "00123", "value_type": "auto", "save_history": False},
        })
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]

        assert worker["save_history"] is False
        assert worker["history"] == []

    def test_add_value_worker_allows_null_auto_value(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "foo", "value": None, "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]

        assert worker["type"] == "value"
        assert worker["name"] == "foo"
        assert worker["value"] is None
        assert worker["value_type"] == "auto"
        assert worker["resolved_value_type"] == "null"

    def test_add_value_worker_can_save_initial_history(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "1", "value_type": "number", "save_history": True},
        })
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]

        assert worker["save_history"] is True
        assert [entry["value"] for entry in worker["history"]] == [1]

    def test_configure_value_worker_updates_value_and_timestamp(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "1", "value_type": "number", "save_history": True},
        })
        first = get_event(c, "layout:updated")
        first_timestamp = first["slots"][0]["updated_at"]

        c.emit("worker:configure", {"slot": 0, "fields": {"value": "2"}})
        updated = get_event(c, "layout:updated")
        worker = updated["slots"][0]

        assert worker["type"] == "value"
        assert worker["value"] == 2
        assert worker["updated_at"]
        assert worker["updated_at"] >= first_timestamp
        assert [entry["value"] for entry in worker["history"]] == [1, 2]
        assert worker["history"][-1]["updated_at"] == worker["updated_at"]

    def test_configure_value_format_is_presentation_only(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "1234", "value_type": "number", "save_history": True},
        })
        initial = get_event(c, "layout:updated")["slots"][0]

        c.emit("worker:configure", {
            "slot": 0,
            "fields": {"format": {"kind": "number", "places": 2, "grouping": True}},
        })
        worker = get_event(c, "layout:updated")["slots"][0]

        assert worker["value"] == 1234
        assert worker["resolved_value_type"] == "number"
        assert worker["updated_at"] == initial["updated_at"]
        assert worker["history"] == initial["history"]

    def test_disabling_value_history_preserves_existing_entries(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "1", "value_type": "number", "save_history": True},
        })
        initial = get_event(c, "layout:updated")["slots"][0]
        c.emit("worker:configure", {"slot": 0, "fields": {"save_history": False}})
        worker = get_event(c, "layout:updated")["slots"][0]
        assert worker["save_history"] is False
        assert worker["history"] == initial["history"]

    def test_bulk_configuration_rejects_value_data_fields(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "1", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure_many", {"slots": [0], "fields": {"value": "2"}})
        assert get_event(c, "error")["message"] == "Bulk configuration cannot change Value data or history"

    def test_value_set_event_records_history(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number", "save_history": True},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})
        updated = get_event(c, "layout:updated")
        worker = updated["slots"][0]

        assert worker["value"] == 8
        assert [entry["value"] for entry in worker["history"]] == [5, 8]
        assert worker["history"][-1]["updated_at"] == worker["updated_at"]

    def test_value_set_auto_honors_json_string_and_number_types(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Transport", "value": "", "value_type": "auto"},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Transport", "value": "42"})
        string_worker = get_event(c, "layout:updated")["slots"][0]
        assert string_worker["value"] == "42"
        assert string_worker["resolved_value_type"] == "string"

        c.emit("value:set", {"ref": "Transport", "value": 42})
        number_worker = get_event(c, "layout:updated")["slots"][0]
        assert number_worker["value"] == 42
        assert number_worker["resolved_value_type"] == "number"

    def test_value_set_event_preserves_name_when_filling_blank_value(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "btc-usd", "value": "", "value_type": "auto"},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "btc-usd", "value": "65583", "value_type": "number"})
        updated = get_event(c, "layout:updated")
        worker = updated["slots"][0]

        assert worker["type"] == "value"
        assert worker["name"] == "btc-usd"
        assert worker["value"] == 65583
        assert worker["value_type"] == "number"
        assert worker["resolved_value_type"] == "number"

    def test_value_increment_event_updates_numeric_value(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number", "save_history": True},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:increment", {"ref": "Counter", "amount": 2})
        updated = get_event(c, "layout:updated")
        worker = updated["slots"][0]

        assert worker["type"] == "value"
        assert worker["value"] == 7
        assert worker["resolved_value_type"] == "number"
        assert [entry["value"] for entry in worker["history"]] == [5, 7]
        assert worker["history"][-1]["updated_at"] == worker["updated_at"]

    def test_value_increment_rejects_formula_backed_value_without_history_mutation(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Calculated", "value": "=2+3", "value_type": "number"},
        })
        initial = get_event(c, "layout:updated")
        before_history = list(initial["slots"][0].get("history") or [])

        c.emit("value:increment", {"ref": "Calculated", "amount": 2})

        error = get_event(c, "error")
        assert error["code"] == "formula_read_only"
        persisted = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert persisted["slots"][0]["value"] == 5
        assert persisted["slots"][0]["formula"]["source"] == "=2+3"
        assert persisted["slots"][0].get("history") == before_history

    def test_value_set_event_rejects_non_numeric_number(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "oops", "value_type": "number"})
        error = get_event(c, "error")

        assert error["message"] == "value must be numeric"

    def test_value_set_triggers_named_value_worker_synthetic_ticket(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})

        created = get_event(c, "task:created")
        assert created is not None
        assert created["synthetic_run"] is True
        assert created["trigger_kind"] == "on_value_change"
        assert created["value_trigger"]["scope"] == "name"
        assert created["value_trigger"]["configured_ref"] == "Counter"
        assert created["value_trigger"]["old_value"] == 5
        assert created["value_trigger"]["new_value"] == 8
        assert created["value_trigger"]["changed"] is True
        assert created["value_trigger"]["condition"]["operator"] == "any"
        assert created["value_trigger"]["condition"]["matched"] is True
        task = task_mod.read_task(app.config["bp_dir"], created["id"])
        assert task["status"] == "assigned"
        assert task["assigned_to"] == 1
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert created["id"] in layout["slots"][1]["task_queue"]
        assert starts and starts[-1][0][1] == 1

    def test_value_trigger_outbox_retries_failed_delivery_without_duplicate_ticket(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_BASE_SECONDS", 60)
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_MAX_SECONDS", 60)
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
                "value_trigger_cooldown_seconds": 60,
            },
        })
        get_event(c, "layout:updated")
        original_create = task_mod.create_task
        monkeypatch.setattr(task_mod, "create_task", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))

        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})

        failed_layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert failed_layout["_formula_trigger_outbox"][0]["attempts"] == 1
        assert failed_layout["slots"][1]["last_value_trigger_time"]
        assert task_mod.list_tasks(app.config["bp_dir"]) == []
        assert all(
            "_formula_trigger_outbox" not in event["args"][0]
            for event in c.get_received()
            if event["name"] == "layout:updated"
        )
        failed_layout["_formula_trigger_outbox"][0]["next_attempt_at"] = None
        write_json(os.path.join(app.config["bp_dir"], "layout.json"), failed_layout)

        drain = app.config["drain_formula_trigger_outbox"]
        ws_id = app.config["startup_workspace_id"]
        entered_create = threading.Event()
        release_create = threading.Event()

        def delayed_create(*args, **kwargs):
            entered_create.set()
            assert release_create.wait(timeout=2)
            return original_create(*args, **kwargs)

        monkeypatch.setattr(task_mod, "create_task", delayed_create)
        first = threading.Thread(target=drain, args=(app.config["bp_dir"], ws_id))
        second = threading.Thread(target=drain, args=(app.config["bp_dir"], ws_id))
        first.start()
        assert entered_create.wait(timeout=2)
        second.start()
        second.join(timeout=2)
        release_create.set()
        first.join(timeout=2)
        assert not first.is_alive()
        assert not second.is_alive()
        drain(app.config["bp_dir"], ws_id)

        created = [
            task for task in task_mod.list_tasks(app.config["bp_dir"])
            if task.get("trigger_kind") == "on_value_change"
        ]
        assert len(created) == 1
        persisted = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert "_formula_trigger_outbox" not in persisted
        assert starts

    def test_value_trigger_outbox_retries_automatically_without_client_activity(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_BASE_SECONDS", 0.01)
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_MAX_SECONDS", 0.01)
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        get_event(c, "layout:updated")

        original_create = task_mod.create_task
        attempts = 0

        def fail_once(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("transient disk error")
            return original_create(*args, **kwargs)

        monkeypatch.setattr(task_mod, "create_task", fail_once)
        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            persisted = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
            if "_formula_trigger_outbox" not in persisted:
                break
            time.sleep(0.01)

        created = [
            task for task in task_mod.list_tasks(app.config["bp_dir"])
            if task.get("trigger_kind") == "on_value_change"
        ]
        assert attempts == 2
        assert len(created) == 1
        assert "_formula_trigger_outbox" not in persisted
        assert starts

    def test_value_trigger_outbox_recovers_during_application_startup(self, tmp_path, monkeypatch):
        workspace_root = tmp_path / "workspace"
        global_dir = tmp_path / "global"
        workspace_root.mkdir()
        original_create = task_mod.create_task
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_BASE_SECONDS", 60)
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_RETRY_MAX_SECONDS", 60)
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: None)
        first_app = create_app(
            str(workspace_root),
            no_browser=True,
            global_dir=str(global_dir),
        )
        first_client = socketio.test_client(first_app)
        first_client.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        get_event(first_client, "layout:updated")
        first_client.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        get_event(first_client, "layout:updated")
        first_client.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        get_event(first_client, "layout:updated")
        monkeypatch.setattr(
            task_mod,
            "create_task",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
        )
        first_client.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})
        bp_dir = first_app.config["bp_dir"]
        persisted = read_json(os.path.join(bp_dir, "layout.json"))
        persisted["_formula_trigger_outbox"][0]["next_attempt_at"] = None
        write_json(os.path.join(bp_dir, "layout.json"), persisted)
        first_client.disconnect()

        monkeypatch.setattr(task_mod, "create_task", original_create)
        create_app(
            str(workspace_root),
            no_browser=True,
            global_dir=str(global_dir),
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            persisted = read_json(os.path.join(bp_dir, "layout.json"))
            if "_formula_trigger_outbox" not in persisted:
                break
            time.sleep(0.01)

        assert "_formula_trigger_outbox" not in persisted
        assert len([
            task for task in task_mod.list_tasks(bp_dir)
            if task.get("trigger_kind") == "on_value_change"
        ]) == 1

    def test_value_trigger_outbox_dead_letters_after_bounded_attempts(self, client, monkeypatch):
        c, app = client
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_MAX_ATTEMPTS", 1)
        monkeypatch.setattr(task_mod, "create_task", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: None)
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        get_event(c, "layout:updated")

        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})

        persisted = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert "_formula_trigger_outbox" not in persisted
        assert persisted["_formula_trigger_dead_letters"][0]["status"] == "dead_letter"
        assert persisted["_formula_trigger_dead_letters"][0]["attempts"] == 1
        toast = get_event(c, "toast")
        assert "requires review" in toast["message"]
        observer = socketio.test_client(app)
        try:
            persisted_notice = get_event(observer, "toast")
            assert persisted_notice["level"] == "error"
            assert persisted_notice["message"] == "1 value-change trigger delivery requires review."
        finally:
            observer.disconnect()

    def test_two_clients_coalesce_volatile_activation_without_history_or_triggers(self, client):
        c, app = client
        c.emit("formula:set", {"ref": "A1", "formula": "=NOW()"})
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Clock Watcher"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "coord",
                "value_trigger_ref": "A1",
            },
        })
        get_event(c, "layout:updated")
        layout_path = os.path.join(app.config["bp_dir"], "layout.json")
        persisted = read_json(layout_path)
        persisted["slots"][0]["value"] = "2000-01-01T00:00:00Z"
        persisted["slots"][0]["formula_state"]["calculated_at"] = "2000-01-01T00:00:00Z"
        history_before = list(persisted["slots"][0].get("history", []))
        revision_before = persisted["workspace_revision"]
        write_json(layout_path, persisted)
        activation_time = datetime(2026, 7, 17, 12, 30, tzinfo=timezone.utc)
        app.config["formula_clock"] = lambda: activation_time

        second = socketio.test_client(app)
        try:
            c.get_received()
            second.get_received()
            c.emit("formula:activate", {})
            second.emit("formula:activate", {})

            updated = read_json(layout_path)
            assert updated["workspace_revision"] == revision_before + 1
            assert updated["slots"][0]["value"] == "2026-07-17T12:30:00Z"
            assert updated["slots"][0]["history"] == history_before
            assert updated["slots"][0]["formula_state"]["calculated_at"] == "2026-07-17T12:30:00Z"
            assert not [
                task for task in task_mod.list_tasks(app.config["bp_dir"])
                if task.get("trigger_kind") == "on_value_change"
            ]
            assert sum(event["name"] == "layout:updated" for event in c.get_received()) == 1
            assert sum(event["name"] == "layout:updated" for event in second.get_received()) == 1
        finally:
            second.disconnect()

    def test_value_trigger_backpressure_rejects_write_without_partial_value_or_cooldown(self, client, monkeypatch):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number", "save_history": True},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        get_event(c, "layout:updated")

        layout_path = os.path.join(app.config["bp_dir"], "layout.json")
        before = read_json(layout_path)
        before["_formula_trigger_outbox"] = [{
            "id": "already-pending",
            "generation_id": "existing",
            "value_event": {},
            "deliveries": [],
            "attempts": 1,
            "last_error": "pending",
        }]
        write_json(layout_path, before)
        monkeypatch.setattr(events_mod, "FORMULA_TRIGGER_OUTBOX_LIMIT", 1)

        c.emit("value:set", {"ref": "Counter", "value": "8", "value_type": "number"})

        error = get_event(c, "error")
        assert "delivery backlog is full" in error["message"]
        persisted = read_json(layout_path)
        assert persisted["workspace_revision"] == before["workspace_revision"]
        assert persisted["slots"][0]["value"] == 5
        assert [entry["value"] for entry in persisted["slots"][0]["history"]] == [5]
        assert persisted["slots"][1].get("last_value_trigger_time") is None
        assert persisted["_formula_trigger_outbox"] == before["_formula_trigger_outbox"]

    def test_value_trigger_condition_filters_without_consuming_cooldown(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "4", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
                "value_trigger_cooldown_seconds": 60,
                "value_trigger_condition_operator": ">=",
                "value_trigger_condition_value": "5",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "4.9", "value_type": "number"})

        assert get_event(c, "task:created") is None
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert layout["slots"][1]["last_value_trigger_time"] is None
        assert starts == []

        c.emit("value:set", {"ref": "Counter", "value": "5", "value_type": "number"})

        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["condition"] == {
            "matched": True,
            "operator": ">=",
            "configured_value": "5",
            "coerced_value": 5,
            "coerced_value_type": "number",
            "error": None,
        }
        assert starts and starts[-1][0][1] == 1

    def test_value_trigger_invalid_numeric_condition_does_not_fire_or_update_cooldown(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "4", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
                "value_trigger_cooldown_seconds": 60,
                "value_trigger_condition_operator": ">=",
                "value_trigger_condition_value": "5%",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "6", "value_type": "number"})

        assert get_event(c, "task:created") is None
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert layout["slots"][1]["last_value_trigger_time"] is None
        assert starts == []

    def test_value_trigger_contains_condition_matches_string_and_number(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Release", "value": "release/2025-12", "value_type": "string"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "value",
            "fields": {"name": "Version", "value": "2025.12", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 2,
            "type": "notification",
            "fields": {"name": "Release Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 2,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "any",
                "value_trigger_condition_operator": "contains",
                "value_trigger_condition_value": "2026",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Release", "value": "release/2026-06", "value_type": "string"})
        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["condition"]["operator"] == "contains"
        assert created["value_trigger"]["condition"]["coerced_value_type"] == "string"

        c.emit("value:set", {"ref": "Version", "value": "2026.06", "value_type": "number"})
        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["value_name"] == "Version"
        assert created["value_trigger"]["condition"]["operator"] == "contains"
        assert len(starts) == 2

    def test_value_configure_triggers_with_old_and_new_value(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("worker:configure", {"slot": 0, "fields": {"value": "6"}})

        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["old_value"] == 5
        assert created["value_trigger"]["new_value"] == 6
        assert created["value_trigger"]["changed_by"] == "worker_configure"
        assert starts and starts[-1][0][1] == 1

    def test_value_set_triggers_unnamed_coordinate_value_worker(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "coord": {"col": 0, "row": 0},
            "type": "value",
            "fields": {"name": "", "value": "5", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "A1 Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "coord",
                "value_trigger_ref": "a1",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout["slots"][1]["value_trigger_ref"] == "A1"

        c.emit("value:set", {"ref": "A1", "value": "9", "value_type": "number"})

        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["scope"] == "coord"
        assert created["value_trigger"]["configured_ref"] == "A1"
        assert created["value_trigger"]["value_name"] == ""
        assert created["value_trigger"]["value_coord"] == "A1"
        task = task_mod.read_task(app.config["bp_dir"], created["id"])
        assert task["assigned_to"] == 1
        assert starts and starts[-1][0][1] == 1

    def test_value_add_after_move_triggers_absolute_coordinate_watcher(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        i32 = {"col": 8, "row": 31}
        j33 = {"col": 9, "row": 32}
        c.emit("worker:add", {
            "coord": i32,
            "type": "value",
            "fields": {"name": "", "value": "first", "value_type": "string"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "I32 Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "coord",
                "value_trigger_ref": "i32",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout["slots"][1]["value_trigger_ref"] == "I32"

        c.emit("value:set", {"ref": "I32", "value": "second", "value_type": "string"})
        created = get_event(c, "task:created")
        assert created is not None
        assert created["value_trigger"]["value_coord"] == "I32"
        assert created["value_trigger"]["new_value"] == "second"
        c.get_received()

        value_slot = next(
            index for index, slot in enumerate(layout["slots"])
            if slot and slot.get("type") == "value" and slot.get("col") == i32["col"] and slot.get("row") == i32["row"]
        )
        c.emit("worker:move", {"from": value_slot, "to_coord": j33})
        assert get_event(c, "layout:updated") is not None

        c.emit("worker:add", {
            "coord": i32,
            "type": "value",
            "fields": {"name": "", "value": "foo bar", "value_type": "string"},
        })
        events = c.get_received()
        assert any(evt["name"] == "layout:updated" for evt in events)
        created = next((evt["args"][0] for evt in events if evt["name"] == "task:created"), None)
        assert created is not None
        assert created["value_trigger"]["changed_by"] == "worker:add"
        assert created["value_trigger"]["value_coord"] == "I32"
        assert created["value_trigger"]["old_value"] == ""
        assert created["value_trigger"]["new_value"] == "foo bar"

        c.emit("value:set", {"ref": "J33", "value": "moved cell", "value_type": "string"})
        assert not any(evt["name"] == "task:created" for evt in c.get_received())
        assert len(starts) == 2

    def test_value_noop_write_can_be_suppressed_per_worker(self, client, monkeypatch):
        c, app = client
        starts = []
        monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *args, **kwargs: starts.append((args, kwargs)))
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Counter", "value": "5", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:add", {
            "slot": 1,
            "type": "notification",
            "fields": {"name": "Counter Watcher"},
        })
        assert get_event(c, "layout:updated") is not None
        c.emit("worker:configure", {
            "slot": 1,
            "fields": {
                "activation": "on_value_change",
                "value_trigger_scope": "name",
                "value_trigger_ref": "Counter",
                "value_trigger_fire_on_noop": False,
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("value:set", {"ref": "Counter", "value": "5", "value_type": "number"})

        assert get_event(c, "task:created") is None
        assert starts == []
        assert task_mod.list_tasks(app.config["bp_dir"]) == []

    def test_marker_worker_start_via_socket_completes_without_deadlock(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "marker",
            "fields": {
                "name": "Review Marker",
                "activation": "manual",
                "disposition": "review",
            },
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("task:create", {"title": "Route through marker"})
        task = get_event(c, "task:created")
        c.emit("task:assign", {"task_id": task["id"], "slot": 0})
        c.get_received()

        c.emit("worker:start", {"slot": 0})

        from server.tasks import read_task
        updated = read_task(app.config["bp_dir"], task["id"])
        assert updated["status"] == "review"
        assert updated["assigned_to"] == ""

    def test_task_assign_to_value_worker_emits_error(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "value",
            "fields": {"name": "Budget", "value": "3", "value_type": "number"},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("task:create", {"title": "Cannot drop on value"})
        task = get_event(c, "task:created")
        c.emit("task:assign", {"task_id": task["id"], "slot": 0})

        error = get_event(c, "error")
        assert error is not None
        assert "cannot accept tickets" in error["message"]

    def test_add_ai_worker_uses_safe_defaults(self, client):
        c, _ = client
        ack = c.emit("worker:add", {"slot": 0, "type": "ai"}, callback=True)
        layout = get_event(c, "layout:updated")
        assert layout is not None
        assert ack == {"workspaceId": layout["workspaceId"], "slot": 0}
        worker = layout["slots"][0]
        assert "profile" not in worker
        assert worker["name"] == "AI Worker"
        assert worker["expertise_prompt"] == ""
        assert worker["trust_mode"] == "untrusted"
        assert (worker["agent"], worker["model"]) == ("claude", "claude-sonnet-4-6")
        assert worker["disposition"] == "review"
        assert not worker["auto_commit"] and not worker["auto_pr"]
        assert worker["activation"] == "on_drop"
        assert worker["max_retries"] == 0
        assert worker["task_queue"] == []
        assert worker["state"] == "idle"

        c.emit("worker:add", {"slot": 1, "type": "ai"})
        assert get_event(c, "layout:updated")["slots"][1]["name"] == "AI Worker 2"

    @pytest.mark.skipif(sys.platform == "win32", reason="literal `true` command is POSIX-only")
    def test_add_shell_worker_defaults_to_on_drop_and_runs_true_on_assign(self, client):
        c, app = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "shell",
            "fields": {"name": "True worker", "command": "true"},
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = layout["slots"][0]
        assert worker["activation"] == "on_drop"

        c.emit("task:create", {"title": "Runs on drop"})
        task = get_event(c, "task:created")
        assert task is not None

        c.emit("task:assign", {"task_id": task["id"], "slot": 0})

        from server.tasks import read_task
        deadline = time.time() + 5
        updated = None
        while time.time() < deadline:
            updated = read_task(app.config["bp_dir"], task["id"])
            if updated and updated.get("status") == "review":
                break
            time.sleep(0.05)

        assert updated["status"] == "review"
        assert updated["assigned_to"] == ""
        layout_path = os.path.join(app.config["bp_dir"], "layout.json")
        final_layout = json.load(open(layout_path))
        assert final_layout["slots"][0]["task_queue"] == []
        assert final_layout["slots"][0]["state"] == "idle"

    def test_add_service_worker_persists_service_defaults(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "service",
            "fields": {
                "name": "Preview Server",
                "command": "python3 app.py",
                "pre_start": "git fetch",
                "health_type": "http",
                "health_url": "http://localhost:3000/health",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = layout["slots"][0]
        assert worker["type"] == "service"
        assert worker["name"] == "Preview Server"
        assert worker["activation"] == "manual"
        assert worker["disposition"] == "review"
        assert worker["command"] == "python3 app.py"
        assert worker["command_source"] == "manual"
        assert worker["procfile_process"] == "web"
        assert worker["port"] is None
        assert worker["pre_start"] == "git fetch"
        assert worker["ticket_action"] == "start-if-stopped-else-restart"
        assert worker["start_when_bullpen_starts"] is False
        assert worker["health_type"] == "http"
        assert worker["health_url"] == "http://localhost:3000/health"
        assert worker["state"] == "idle"
        assert worker["task_queue"] == []

    def test_add_service_worker_defaults_to_procfile_mode_when_root_procfile_exists(self, client):
        c, app = client
        with open(os.path.join(app.config["workspace"], "Procfile"), "w", encoding="utf-8") as handle:
            handle.write("web: python3 app.py\n")

        c.emit("worker:add", {
            "slot": 0,
            "type": "service",
            "fields": {
                "name": "Procfile Service",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = layout["slots"][0]
        assert worker["type"] == "service"
        assert worker["name"] == "Procfile Service"
        assert worker["command_source"] == "procfile"
        assert worker["procfile_process"] == "web"

    def test_add_service_worker_respects_explicit_manual_command_source_even_with_root_procfile(self, client):
        c, app = client
        with open(os.path.join(app.config["workspace"], "Procfile"), "w", encoding="utf-8") as handle:
            handle.write("web: python3 app.py\n")

        c.emit("worker:add", {
            "slot": 0,
            "type": "service",
            "fields": {
                "name": "Manual Service",
                "command": "python3 custom.py",
                "command_source": "manual",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = layout["slots"][0]
        assert worker["type"] == "service"
        assert worker["name"] == "Manual Service"
        assert worker["command"] == "python3 custom.py"
        assert worker["command_source"] == "manual"

    def test_add_marker_worker_persists_marker_defaults(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "marker",
            "fields": {
                "name": "Deploy Marker",
                "note": "staging + release path",
            },
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = layout["slots"][0]
        assert worker["type"] == "marker"
        assert worker["name"] == "Deploy Marker"
        assert worker["note"] == "staging + release path"
        assert worker["activation"] == "on_drop"
        assert worker["disposition"] == "review"
        assert worker["icon"] == "square-dot"
        assert worker["color"] == "marker"
        assert worker["state"] == "idle"
        assert worker["task_queue"] == []

    def test_add_marker_worker_at_sparse_coordinate(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 3, "row": 2},
            "type": "marker",
            "fields": {"name": "Blank Marker"},
        })
        layout = get_event(c, "layout:updated")
        assert layout is not None
        worker = next(s for s in layout["slots"] if s)
        assert worker["type"] == "marker"
        assert worker["name"] == "Blank Marker"
        assert worker["col"] == 3
        assert worker["row"] == 2

    def test_configure_marker_worker_preserves_color_override(self, client):
        c, _ = client
        c.emit("worker:add", {
            "slot": 0,
            "type": "marker",
            "fields": {"name": "Deploy Marker"},
        })
        assert get_event(c, "layout:updated") is not None

        c.emit("worker:configure", {
            "slot": 0,
            "fields": {
                "name": "Deploy Marker",
                "note": "staging + release path",
                "color": "#3a7bd5",
            },
        })
        layout = get_event(c, "layout:updated")

        assert layout is not None
        worker = layout["slots"][0]
        assert worker["type"] == "marker"
        assert worker["note"] == "staging + release path"
        assert worker["color"] == "#3a7bd5"

    def test_add_worker_persists(self, client):
        c, app = client
        c.emit("worker:add", {"slot": 2, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        # Verify layout.json updated
        from server.persistence import read_json
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert layout["slots"][2]["type"] == "ai"

    def test_remove_worker(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:remove", {"slot": 0})
        layout = get_event(c, "layout:updated")
        assert layout["slots"] == []

    def test_value_create_and_delete_recalculate_coordinate_dependents(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 3, "row": 0}, "type": "value",
            "fields": {"value": "=C1+1", "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        formula_slot = next(i for i, slot in enumerate(layout["slots"]) if slot)
        assert layout["slots"][formula_slot]["formula_state"]["error_code"] == "#REF!"

        c.emit("worker:add", {
            "coord": {"col": 2, "row": 0}, "type": "value",
            "fields": {"value": "10", "value_type": "auto"},
        })
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        formula = updates[0]["slots"][formula_slot]
        assert formula["value"] == 11
        value_slot = next(
            i for i, slot in enumerate(updates[0]["slots"])
            if slot and (slot.get("col"), slot.get("row")) == (2, 0)
        )

        c.emit("worker:remove", {"slot": value_slot})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        formula = updates[0]["slots"][formula_slot]
        assert formula["formula_state"]["error_code"] == "#REF!"
        assert formula["value"] == 11

    def test_move_worker(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:move", {"from": 0, "to": 3})
        layout = get_event(c, "layout:updated")
        assert layout["slots"][0] is None
        assert layout["slots"][3] is not None
        assert layout["slots"][3]["type"] == "ai"

    def test_add_worker_at_coordinate(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": -2, "row": 5}, "type": "ai", "fields": {"name": "Feature Architect"}})
        layout = get_event(c, "layout:updated")
        worker = next(s for s in layout["slots"] if s)
        assert worker["type"] == "ai"
        assert worker["col"] == -2
        assert worker["row"] == 5

    def test_move_worker_to_coordinate_rejects_collision(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        c.emit("worker:move", {"from": 0, "to_coord": {"col": 1, "row": 0}})
        err = get_event(c, "error")
        assert err is not None
        assert err["code"] == "coordinate_collision"

    def test_move_formula_to_coordinate_translates_and_recalculates(self, client):
        c, _ = client
        for row, value in ((35, "10"), (36, "20")):
            c.emit("worker:add", {
                "coord": {"col": 2, "row": row}, "type": "value",
                "fields": {"value": value, "value_type": "auto"},
            })
            get_event(c, "layout:updated")
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 37}, "type": "value",
            "fields": {"value": "=SUM(C36:C37)", "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        formula_slot = next(i for i, slot in enumerate(layout["slots"]) if slot and slot.get("formula"))

        c.emit("worker:move", {"from": formula_slot, "to_coord": {"col": 3, "row": 37}})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        layout = updates[0]
        moved = layout["slots"][formula_slot]

        assert (moved["col"], moved["row"]) == (3, 37)
        assert moved["formula"]["source"] == "=SUM(D36:D37)"
        assert moved["value"] == 0
        assert moved["formula_state"]["status"] == "ok"
        assert [entry["value"] for entry in moved["history"]] == [30, 0]
        assert layout["calculation"]["evaluated_count"] == 1

    def test_swap_translates_each_formula_from_its_own_origin_atomically(self, client):
        c, _ = client
        for col, value in ((2, "10"), (3, "20")):
            c.emit("worker:add", {
                "coord": {"col": col, "row": 1}, "type": "value",
                "fields": {"value": value, "value_type": "auto"},
            })
            get_event(c, "layout:updated")
        for col, formula in ((2, "=C2"), (3, "=D2")):
            c.emit("worker:add", {
                "coord": {"col": col, "row": 0}, "type": "value",
                "fields": {"value": formula, "value_type": "auto"},
            })
            get_event(c, "layout:updated")

        c.emit("worker:move", {"from": 2, "to": 3})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        by_coord = {
            (slot["col"], slot["row"]): slot
            for slot in updates[0]["slots"] if slot and slot.get("formula")
        }

        assert by_coord[(2, 0)]["formula"]["source"] == "=C2"
        assert by_coord[(2, 0)]["value"] == 10
        assert by_coord[(3, 0)]["formula"]["source"] == "=D2"
        assert by_coord[(3, 0)]["value"] == 20

    def test_duplicate_formula_translates_and_builds_baseline_history(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 37}, "type": "value",
            "fields": {"value": "=2+2", "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        source_slot = next(i for i, slot in enumerate(layout["slots"]) if slot)

        c.emit("worker:duplicate", {"slot": source_slot})
        layout = get_event(c, "layout:updated")
        clone = next(slot for i, slot in enumerate(layout["slots"]) if slot and i != source_slot)

        assert (clone["col"], clone["row"]) == (3, 37)
        assert clone["formula"]["source"] == "=2+2"
        assert clone["value"] == 4
        assert [entry["value"] for entry in clone["history"]] == [4]

    def test_single_formula_paste_translates_and_recalculates(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 37}, "type": "value",
            "fields": {"value": "=C36+1", "value_type": "auto"},
        })
        source_layout = get_event(c, "layout:updated")
        source = next(slot for slot in source_layout["slots"] if slot)

        c.emit("worker:paste", {
            "coord": {"col": 3, "row": 37},
            "worker": source,
        })
        layout = get_event(c, "layout:updated")
        pasted = next(slot for slot in layout["slots"] if slot and slot.get("col") == 3)

        assert pasted["formula"]["source"] == "=D36+1"
        assert pasted["formula_state"]["error_code"] == "#REF!"
        assert pasted["history"] == []

    def test_move_worker_group_updates_all_members_atomically(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        c.emit("worker:move_group", {"moves": [
            {"slot": 0, "to_coord": {"col": 4, "row": 2}},
            {"slot": 1, "to_coord": {"col": 5, "row": 2}},
        ]})
        layout = get_event(c, "layout:updated")
        assert layout is not None
        assert layout["slots"][0]["col"] == 4
        assert layout["slots"][0]["row"] == 2
        assert layout["slots"][1]["col"] == 5
        assert layout["slots"][1]["row"] == 2

    def test_move_formula_group_translates_after_final_layout_atomically(self, client):
        c, _ = client
        for row, value in ((35, "10"), (36, "20")):
            c.emit("worker:add", {
                "coord": {"col": 2, "row": row}, "type": "value",
                "fields": {"value": value, "value_type": "auto"},
            })
            get_event(c, "layout:updated")
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 37}, "type": "value",
            "fields": {"value": "=SUM(C36:C37)", "value_type": "auto"},
        })
        get_event(c, "layout:updated")

        c.emit("worker:move_group", {"moves": [
            {"slot": 2, "to_coord": {"col": 3, "row": 37}},
            {"slot": 0, "to_coord": {"col": 3, "row": 35}},
            {"slot": 1, "to_coord": {"col": 3, "row": 36}},
        ]})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        by_coord = {(slot["col"], slot["row"]): slot for slot in updates[0]["slots"] if slot}

        formula = by_coord[(3, 37)]
        assert formula["formula"]["source"] == "=SUM(D36:D37)"
        assert formula["value"] == 30
        assert formula["formula_state"]["status"] == "ok"

    def test_move_worker_group_rejects_external_coordinate_collision(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 6, "row": 2}, "type": "ai", "fields": {"name": "Test Writer"}})
        c.get_received()

        c.emit("worker:move_group", {"moves": [
            {"slot": 0, "to_coord": {"col": 5, "row": 2}},
            {"slot": 1, "to_coord": {"col": 6, "row": 2}},
        ]})
        err = get_event(c, "error")
        assert err is not None
        assert err["code"] == "coordinate_collision"

    def test_configure_many_updates_all_workers(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        c.emit("worker:configure_many", {"slots": [0, 1], "fields": {"paused": True}})
        layout = get_event(c, "layout:updated")
        assert layout is not None
        assert layout["slots"][0]["paused"] is True
        assert layout["slots"][1]["paused"] is True

    def test_value_rename_recalculates_named_dependents(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 0, "row": 0}, "type": "value",
            "fields": {"name": "Rate", "value": "5", "value_type": "auto"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "coord": {"col": 1, "row": 0}, "type": "value",
            "fields": {"value": "=[Rate]*2", "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        assert layout["slots"][1]["value"] == 10

        c.emit("worker:configure", {"slot": 0, "fields": {"name": "Hourly Rate"}})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        formula = updates[0]["slots"][1]
        assert formula["formula_state"]["error_code"] == "#NAME?"
        assert formula["value"] == 10

    def test_team_load_recalculates_formula_without_bootstrap_history(self, client):
        c, app = client
        c.emit("worker:add", {
            "coord": {"col": 0, "row": 0}, "type": "value",
            "fields": {"value": "5", "value_type": "auto"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "coord": {"col": 1, "row": 0}, "type": "value",
            "fields": {"value": "=A1*2", "value_type": "auto"},
        })
        layout = get_event(c, "layout:updated")
        original_history = list(layout["slots"][1]["history"])
        c.emit("team:save", {"name": "formula-team"})
        get_event(c, "teams:updated")

        team_path = os.path.join(app.config["bp_dir"], "teams", "formula-team.json")
        team = read_json(team_path)
        team["slots"][0]["value"] = 7
        team["slots"][1]["value"] = 999
        write_json(team_path, team)

        c.emit("team:load", {"name": "formula-team"})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        formula = updates[0]["slots"][1]
        assert formula["value"] == 14
        assert formula["history"] == original_history

    def test_remove_many_removes_all_requested_workers(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        c.emit("worker:remove_many", {"slots": [0, 1]})
        layout = get_event(c, "layout:updated")
        assert layout is not None
        assert layout["slots"] == []

    def test_duplicate_group_preserves_relative_coordinates(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:add", {"coord": {"col": 1, "row": 1}, "type": "ai", "fields": {"name": "Code Reviewer"}})
        c.get_received()

        c.emit("worker:duplicate_group", {"slots": [0, 1]})
        layout = get_event(c, "layout:updated")
        assert layout is not None
        clones = [slot for slot in layout["slots"] if slot and str(slot.get("name", "")).endswith("copy")]
        assert len(clones) == 2
        coords = sorted((clone["col"], clone["row"]) for clone in clones)
        assert coords[1][0] - coords[0][0] == 1
        assert coords[1][1] - coords[0][1] == 1

    def test_duplicate_formula_group_translates_internal_references(self, client):
        c, _ = client
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 35}, "type": "value",
            "fields": {"value": "10", "value_type": "auto"},
        })
        get_event(c, "layout:updated")
        c.emit("worker:add", {
            "coord": {"col": 2, "row": 36}, "type": "value",
            "fields": {"value": "=C36+1", "value_type": "auto"},
        })
        get_event(c, "layout:updated")

        c.emit("worker:duplicate_group", {"slots": [0, 1]})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        clones = [slot for slot in updates[0]["slots"] if slot and slot.get("col") == 3]
        by_coord = {(slot["col"], slot["row"]): slot for slot in clones}

        assert by_coord[(3, 35)]["value"] == 10
        formula = by_coord[(3, 36)]
        assert formula["formula"]["source"] == "=D36+1"
        assert formula["value"] == 11
        assert [entry["value"] for entry in formula["history"]] == [11]

    def test_paste_worker_rejects_occupied_coord_without_replace(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 0, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:paste", {
            "coord": {"col": 0, "row": 0},
            "worker": {"name": "Pasted", "profile": "feature-architect",
                       "agent": "claude", "model": "claude-sonnet-4-6"},
        })
        err = get_event(c, "error")
        assert err is not None
        assert err["code"] == "coordinate_collision"

    def test_paste_worker_replaces_existing_when_replace_flag_set(self, client):
        c, _ = client
        c.emit("worker:add", {"coord": {"col": 2, "row": 3}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:paste", {
            "coord": {"col": 2, "row": 3},
            "replace": True,
            "worker": {"name": "Replacement", "profile": "feature-architect",
                       "agent": "claude", "model": "claude-sonnet-4-6"},
        })
        layout = get_event(c, "layout:updated")
        workers_here = [s for s in layout["slots"]
                        if s and s.get("col") == 2 and s.get("row") == 3]
        assert len(workers_here) == 1
        assert workers_here[0]["name"] == "Replacement"

    def test_paste_worker_whitelists_runtime_state(self, client):
        c, _ = client
        c.emit("worker:paste", {
            "coord": {"col": 4, "row": -1},
            "worker": {
                "name": "Copied",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
                "task_queue": ["secret-task"],
                "state": "working",
                "api_key": "do-not-copy",
            },
        })
        layout = get_event(c, "layout:updated")
        worker = next(s for s in layout["slots"] if s)
        assert worker["name"] == "Copied"
        assert worker["col"] == 4
        assert worker["row"] == -1
        assert worker["task_queue"] == []
        assert worker["state"] == "idle"
        assert "api_key" not in worker

    def test_paste_shell_worker_preserves_type_and_shell_fields(self, client):
        c, _ = client
        c.emit("worker:paste", {
            "coord": {"col": 5, "row": 2},
            "worker": {
                "type": "shell",
                "name": "Shell Copy",
                "activation": "on_drop",
                "disposition": "review",
                "max_retries": 0,
                "command": "true",
                "cwd": "tools",
                "timeout_seconds": 45,
                "ticket_delivery": "env-vars",
                "env": [{"key": "FOO", "value": "bar"}],
                "task_queue": ["secret-task"],
                "state": "working",
            },
        })
        layout = get_event(c, "layout:updated")
        worker = next(s for s in layout["slots"] if s)
        assert worker["type"] == "shell"
        assert worker["name"] == "Shell Copy"
        assert worker["activation"] == "on_drop"
        assert worker["command"] == "true"
        assert worker["cwd"] == "tools"
        assert worker["timeout_seconds"] == 45
        assert worker["ticket_delivery"] == "env-vars"
        assert worker["env"] == [{"key": "FOO", "value": "bar"}]
        assert worker["task_queue"] == []
        assert worker["state"] == "idle"

    def test_paste_service_worker_preserves_type_and_service_fields(self, client):
        c, _ = client
        c.emit("worker:paste", {
            "coord": {"col": 5, "row": 3},
            "worker": {
                "type": "service",
                "name": "Service Copy",
                "activation": "on_drop",
                "disposition": "review",
                "max_retries": 1,
                "command": "python3 app.py",
                "command_source": "procfile",
                "procfile_process": "web",
                "port": 3000,
                "cwd": "server",
                "pre_start": "git fetch",
                "ticket_action": "restart",
                "start_when_bullpen_starts": True,
                "startup_grace_seconds": 3,
                "startup_timeout_seconds": 90,
                "health_type": "shell",
                "health_command": "curl -fsS http://localhost:3000/health",
                "health_interval_seconds": 10,
                "health_timeout_seconds": 4,
                "health_failure_threshold": 5,
                "stop_timeout_seconds": 8,
                "log_max_bytes": 123456,
                "env": [{"key": "HOSTED_PORT", "value": "3000"}],
                "task_queue": ["secret-task"],
                "state": "working",
            },
        })
        layout = get_event(c, "layout:updated")
        worker = next(s for s in layout["slots"] if s)
        assert worker["type"] == "service"
        assert worker["name"] == "Service Copy"
        assert worker["command"] == "python3 app.py"
        assert worker["command_source"] == "procfile"
        assert worker["procfile_process"] == "web"
        assert worker["port"] == 3000
        assert worker["cwd"] == "server"
        assert worker["pre_start"] == "git fetch"
        assert worker["ticket_action"] == "restart"
        assert worker["start_when_bullpen_starts"] is True
        assert worker["startup_grace_seconds"] == 3
        assert worker["startup_timeout_seconds"] == 90
        assert worker["health_type"] == "shell"
        assert worker["health_command"] == "curl -fsS http://localhost:3000/health"
        assert worker["health_interval_seconds"] == 10
        assert worker["health_timeout_seconds"] == 4
        assert worker["health_failure_threshold"] == 5
        assert worker["stop_timeout_seconds"] == 8
        assert worker["log_max_bytes"] == 123456
        assert worker["env"] == [{"key": "HOSTED_PORT", "value": "3000"}]
        assert worker["task_queue"] == []
        assert worker["state"] == "idle"

    def test_paste_group_preserves_unlabeled_value_workers(self, client):
        c, _ = client
        c.emit("worker:paste_group", {
            "items": [
                {
                    "coord": {"col": 2, "row": 3},
                    "worker": {
                        "type": "value",
                        "name": "",
                        "value": "A1",
                        "value_type": "auto",
                        "format": {"kind": "auto"},
                    },
                },
                {
                    "coord": {"col": 3, "row": 3},
                    "worker": {
                        "type": "value",
                        "name": "",
                        "value": "42",
                        "value_type": "auto",
                        "format": {"kind": "auto"},
                    },
                },
            ],
        })
        layout = get_event(c, "layout:updated")
        workers = [slot for slot in layout["slots"] if slot]

        assert [(worker["col"], worker["row"]) for worker in workers] == [(2, 3), (3, 3)]
        assert [worker["type"] for worker in workers] == ["value", "value"]
        assert [worker["name"] for worker in workers] == ["", ""]
        assert [worker["value"] for worker in workers] == ["A1", "42"]
        assert all(worker["value_type"] == "auto" for worker in workers)
        assert all(worker["resolved_value_type"] == "string" for worker in workers)
        assert all(worker["format"] == {"kind": "general"} for worker in workers)
        assert all("task_queue" not in worker for worker in workers)

    def test_paste_group_classifies_explicit_raw_worksheet_values(self, client):
        c, _ = client
        c.emit("worker:paste_group", {
            "items": [{
                "coord": {"col": 2, "row": 3},
                "worker": {
                    "type": "value",
                    "name": "",
                    "value": "42",
                    "value_type": "auto",
                    "format": {"kind": "general"},
                    "_raw_value_input": True,
                },
            }],
        })
        layout = get_event(c, "layout:updated")
        worker = next(slot for slot in layout["slots"] if slot)
        assert worker["value"] == 42
        assert worker["resolved_value_type"] == "number"
        assert "_raw_value_input" not in worker
        assert worker["updated_at"]
        assert worker["history"] == [{
            "value": 42,
            "value_type": "auto",
            "resolved_value_type": "number",
            "updated_at": worker["updated_at"],
        }]

    def test_raw_worksheet_paste_calculates_formulas_and_honors_literal_escape(self, client):
        c, _ = client
        c.emit("worker:paste_group", {
            "items": [
                {
                    "coord": {"col": 2, "row": 35},
                    "worker": {"type": "value", "value": "10", "value_type": "auto", "_raw_value_input": True},
                },
                {
                    "coord": {"col": 2, "row": 36},
                    "worker": {"type": "value", "value": "20", "value_type": "auto", "_raw_value_input": True},
                },
                {
                    "coord": {"col": 2, "row": 37},
                    "worker": {
                        "type": "value", "value": "=SUM(C36:C37)",
                        "value_type": "auto", "_raw_value_input": True,
                    },
                },
                {
                    "coord": {"col": 3, "row": 37},
                    "worker": {
                        "type": "value", "value": "'=SUM(C36:C37)",
                        "value_type": "auto", "_raw_value_input": True,
                    },
                },
            ],
        })
        layout = get_event(c, "layout:updated")
        by_coord = {(slot["col"], slot["row"]): slot for slot in layout["slots"] if slot}

        formula = by_coord[(2, 37)]
        assert formula["value"] == 30
        assert formula["formula"]["source"] == "=SUM(C36:C37)"
        assert formula["formula_state"]["status"] == "ok"
        literal = by_coord[(3, 37)]
        assert literal["value"] == "=SUM(C36:C37)"
        assert "formula" not in literal

    def test_paste_group_translates_copied_formula_but_not_raw_formula(self, client):
        c, _ = client
        copied_formula = {
            "type": "value", "name": "Copied formula", "col": 2, "row": 37,
            "value": 30, "value_type": "auto", "resolved_value_type": "number",
            "formula": {"source": "=SUM(C36:C37)"},
            "formula_state": {"status": "ok"},
        }
        c.emit("worker:paste_group", {"items": [
            {
                "coord": {"col": 3, "row": 37},
                "worker": copied_formula,
            },
            {
                "coord": {"col": 4, "row": 37},
                "worker": {
                    "type": "value", "value": "=SUM(C36:C37)",
                    "value_type": "auto", "_raw_value_input": True,
                },
            },
        ]})
        updates = get_all_events(c, "layout:updated")
        assert len(updates) == 1
        by_coord = {(slot["col"], slot["row"]): slot for slot in updates[0]["slots"] if slot}

        assert by_coord[(3, 37)]["formula"]["source"] == "=SUM(D36:D37)"
        assert by_coord[(4, 37)]["formula"]["source"] == "=SUM(C36:C37)"

    def test_raw_worksheet_group_is_atomic_when_classification_fails(self, client):
        c, app = client
        c.emit("worker:paste_group", {
            "items": [
                {
                    "coord": {"col": 2, "row": 3},
                    "worker": {
                        "type": "value",
                        "value": "42",
                        "value_type": "auto",
                        "_raw_value_input": True,
                    },
                },
                {
                    "coord": {"col": 3, "row": 3},
                    "worker": {
                        "type": "value",
                        "value": "not numeric",
                        "value_type": "number",
                        "_raw_value_input": True,
                    },
                },
            ],
        })
        assert get_event(c, "error")["message"] == "value must be numeric"
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert not any(slot for slot in layout["slots"] if slot)

    def test_duplicate_service_worker_reemits_running_service_state(self, client):
        c, app = client
        c.emit("worker:paste", {
            "coord": {"col": 0, "row": 0},
            "worker": {
                "type": "service",
                "name": "Service",
                "command_source": "procfile",
                "procfile_process": "web",
            },
        })
        c.get_received()

        ws_id = app.config["startup_workspace_id"]
        controller = service_worker_mod.get_controller(app.config["bp_dir"], ws_id, 0, socketio=None)
        with controller._lock:
            controller._state = "running"
            controller._pid = 4242
            controller._started_at = "2026-04-21T00:00:00Z"

        c.emit("worker:duplicate", {"slot": 0})
        events = c.get_received()

        assert any(evt["name"] == "layout:updated" for evt in events)
        service_states = [evt["args"][0] for evt in events if evt["name"] == "service:state"]
        assert service_states
        assert any(
            state.get("slot") == 0
            and state.get("state") == "running"
            and state.get("pid") == 4242
            for state in service_states
        )

    def test_paste_worker_group_pastes_all_members(self, client):
        c, _ = client
        c.emit("worker:paste_group", {"items": [
            {"coord": {"col": 10, "row": 10}, "worker": {
                "name": "Copy",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            }},
            {"coord": {"col": 11, "row": 10}, "worker": {
                "name": "Copy",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            }},
        ]})
        layout = get_event(c, "layout:updated")
        workers = [s for s in layout["slots"] if s and s.get("row") == 10 and s.get("col") in (10, 11)]
        assert len(workers) == 2
        names = sorted(w["name"] for w in workers)
        assert names[0] == "Copy"
        assert names[1].startswith("Copy")

    def test_paste_worker_group_rewrites_package_local_binding_on_rename(self, client):
        c, _ = client
        c.emit("worker:paste", {
            "coord": {"col": 0, "row": 0},
            "worker": {
                "name": "Right",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            },
        })
        c.get_received()
        c.emit("worker:paste_group", {"items": [
            {"coord": {"col": 10, "row": 10}, "worker": {
                "name": "Left",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
                "disposition": "worker:Right",
            }},
            {"coord": {"col": 11, "row": 10}, "worker": {
                "name": "Right",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            }},
        ]})
        layout = get_event(c, "layout:updated")
        left = next(s for s in layout["slots"] if s and s.get("name") == "Left")
        copied_right = next(s for s in layout["slots"] if s and s.get("name") == "Right copy")

        assert left["disposition"] == "worker:Right copy"
        assert copied_right["col"] == 11

    def test_paste_worker_group_rejects_on_any_collision(self, client):
        c, app = client
        c.emit("worker:add", {"coord": {"col": 1, "row": 0}, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()
        c.emit("worker:paste_group", {"items": [
            {"coord": {"col": 0, "row": 0}, "worker": {
                "name": "A",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            }},
            {"coord": {"col": 1, "row": 0}, "worker": {
                "name": "B",
                "profile": "feature-architect",
                "agent": "claude",
                "model": "claude-sonnet-4-6",
            }},
        ]})
        err = get_event(c, "error")
        assert err is not None
        assert err["code"] == "coordinate_collision"

        from server.persistence import read_json
        layout = read_json(os.path.join(app.config["bp_dir"], "layout.json"))
        assert len([s for s in layout["slots"] if s]) == 1

    def test_configure_worker(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "activation": "on_queue",
            "watch_column": "inbox",
            "max_retries": 3,
        }})
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]
        assert worker["activation"] == "on_queue"
        assert worker["watch_column"] == "inbox"
        assert worker["max_retries"] == 3

    def test_configure_at_time_activation(self, client):
        c, app = client
        # Add a worker first
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Timer Test"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "activation": "at_time",
            "trigger_time": "09:30",
            "trigger_every_day": True,
        }})
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]
        assert worker["activation"] == "at_time"
        assert worker["trigger_time"] == "09:30"
        assert worker["trigger_every_day"] is True

    def test_configure_on_interval_activation(self, client):
        c, app = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Interval Test"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "activation": "on_interval",
            "trigger_interval_minutes": 30,
        }})
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]
        assert worker["activation"] == "on_interval"
        assert worker["trigger_interval_minutes"] == 30

    def test_configure_worker_disposition(self, client):
        """Worker disposition can be set to a worker: target."""
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "disposition": "worker:Code Reviewer",
        }})
        layout = get_event(c, "layout:updated")
        assert layout["slots"][0]["disposition"] == "worker:Code Reviewer"

    def test_configure_worker_normalizes_legacy_claude_haiku_model(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "model": "claude-haiku-4-6",
        }})
        layout = get_event(c, "layout:updated")
        assert layout["slots"][0]["model"] == "claude-haiku-4-5-20251001"

    def test_new_ai_workers_default_to_untrusted_mode(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        layout = get_event(c, "layout:updated")
        assert layout["slots"][0]["trust_mode"] == "untrusted"

    def test_configure_untrusted_worker_disables_auto_actions(self, client):
        c, _ = client
        c.emit("worker:add", {"slot": 0, "type": "ai", "fields": {"name": "Feature Architect"}})
        c.get_received()

        c.emit("worker:configure", {"slot": 0, "fields": {
            "trust_mode": "untrusted",
            "auto_commit": True,
            "auto_pr": True,
            "use_worktree": True,
        }})
        layout = get_event(c, "layout:updated")
        worker = layout["slots"][0]
        assert worker["trust_mode"] == "untrusted"
        assert worker["use_worktree"] is True
        assert worker["auto_commit"] is False
        assert worker["auto_pr"] is False


class TestChatEvents:
    def test_chat_uses_adapter_prepared_env_and_cleans_it_up(self, client):
        c, _app = client
        adapter = ChatEnvAdapter()
        register_adapter("chat-env-mock", adapter)

        c.emit("chat:send", {
            "sessionId": "session-env-1",
            "provider": "chat-env-mock",
            "model": "mock-model",
            "message": "hello",
        })

        output = []
        deadline = time.time() + 3.0
        done = False
        while time.time() < deadline and not done:
            for evt in c.get_received():
                if evt["name"] == "chat:output":
                    output.append(evt["args"][0])
                if evt["name"] == "chat:done":
                    done = True
            if not done:
                time.sleep(0.05)

        assert done
        assert any("prepared" in line for evt in output for line in evt.get("lines", []))
        assert adapter.cleanup_path
        assert not os.path.exists(adapter.cleanup_path)

    def test_chat_logs_structured_usage_and_tokens(self, client):
        c, app = client
        register_adapter("chat-usage-mock", ChatUsageAdapter())

        c.emit("chat:send", {
            "sessionId": "session-usage-1",
            "provider": "chat-usage-mock",
            "model": "mock-model",
            "message": "hello",
        })

        deadline = time.time() + 3.0
        done = False
        while time.time() < deadline and not done:
            for evt in c.get_received():
                if evt["name"] == "chat:done":
                    done = True
                    break
            if not done:
                time.sleep(0.05)

        assert done, "chat:done not received"

        from server.tasks import list_tasks

        tasks = list_tasks(app.config["bp_dir"])
        chat_tasks = [t for t in tasks if "chat" in (t.get("tags") or [])]
        assert chat_tasks
        task = chat_tasks[0]
        assert task.get("tokens") == 18
        assert isinstance(task.get("usage"), list)
        assert len(task["usage"]) == 1
        usage = task["usage"][0]
        assert usage["source"] == "chat"
        assert usage["provider"] == "chat-usage-mock"
        assert usage["model"] == "mock-model"
        assert usage["input_tokens"] == 11
        assert usage["output_tokens"] == 7
        assert usage["cached_input_tokens"] == 3
        assert isinstance(task.get("tokens_by_provider_model"), list)
        assert len(task["tokens_by_provider_model"]) == 1
        breakdown = task["tokens_by_provider_model"][0]
        assert breakdown["provider"] == "chat-usage-mock"
        assert breakdown["model"] == "mock-model"
        assert breakdown["input_tokens"] == 11
        assert breakdown["output_tokens"] == 7
        assert breakdown["cached_input_tokens"] == 3
        assert breakdown["tokens"] == 18

    @pytest.mark.parametrize("version", ["1.19.6", "opencode v2.6.7"])
    def test_opencode_chat_uses_fake_cli_and_logs_usage(self, client, monkeypatch, tmp_path, version):
        monkeypatch.setenv("FAKE_OC_VERSION", version)
        c, app = client
        fake_opencode = tmp_path / "opencode"
        capture_path = tmp_path / "opencode-chat-capture.json"
        model = "openrouter/meta-llama/llama-3.1-405b-instruct"
        fake_opencode.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys

if sys.argv[1:] == ["--version"]:
    print(os.environ["FAKE_OC_VERSION"])
    sys.exit(0)
prompt = sys.stdin.read()
config_path = os.environ.get("OPENCODE_CONFIG", "")
config = {}
if config_path:
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)

with open(os.environ["BULLPEN_OPENCODE_CHAT_CAPTURE"], "w", encoding="utf-8") as f:
    json.dump({
        "argv": sys.argv[1:],
        "prompt": prompt,
        "tmpdir": os.environ.get("TMPDIR", ""),
        "opencode_config": config,
    }, f)

print(json.dumps({
    "type": "error",
    "error": {"data": {"message": "Auxiliary title request failed"}},
}), flush=True)
print(json.dumps({"type": "text", "part": {"text": "OpenCode chat ok"}}), flush=True)
print(json.dumps({"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 13, "output": 5, "total": 18}}}), flush=True)
""",
            encoding="utf-8",
        )
        fake_opencode.chmod(0o755)
        monkeypatch.setenv("BULLPEN_OPENCODE_PATH", str(fake_opencode))
        monkeypatch.setenv("BULLPEN_OPENCODE_CHAT_CAPTURE", str(capture_path))
        monkeypatch.setenv("TMPDIR", str(tmp_path))

        c.emit("chat:send", {
            "sessionId": "session-opencode-1",
            "provider": "opencode",
            "model": model,
            "message": "hello opencode",
        })

        output_lines = []
        done = False
        error = None
        deadline = time.time() + 3.0
        while time.time() < deadline and not done and error is None:
            for evt in c.get_received():
                if evt["name"] == "chat:output":
                    output_lines.extend(evt["args"][0].get("lines", []))
                elif evt["name"] == "chat:done":
                    done = True
                elif evt["name"] == "chat:error":
                    error = evt["args"][0]
            if not done and error is None:
                time.sleep(0.05)

        assert error is None
        assert done, "chat:done not received"
        assert output_lines == ["OpenCode chat ok"]

        capture = json.loads(capture_path.read_text(encoding="utf-8"))
        assert ("Code Mode" in capture["prompt"]) == version.startswith("opencode")
        assert capture["argv"] == [
            "run",
            *(["--standalone"] if version.startswith("opencode") else []),
            "--format",
            "json",
            "--model",
            model,
            "--title",
            "Bullpen",
        ]
        assert "--dangerously-skip-permissions" not in capture["argv"]
        assert "hello opencode" in capture["prompt"]
        assert "bullpen-opencode-" in capture["tmpdir"]
        assert not os.path.exists(capture["tmpdir"])
        mcp = capture["opencode_config"]["mcp"]["bullpen"]
        assert mcp["type"] == "local"
        assert mcp["enabled"] is True
        assert app.config["bp_dir"] in mcp["command"]

        from server.tasks import list_tasks

        tasks = list_tasks(app.config["bp_dir"])
        chat_tasks = [t for t in tasks if "chat" in (t.get("tags") or [])]
        assert chat_tasks
        task = chat_tasks[0]
        assert "OpenCode chat ok" in task["body"]
        assert task["tokens"] == 18
        usage = task["usage"][0]
        assert usage["source"] == "chat"
        assert usage["provider"] == "opencode"
        assert usage["model"] == model
        assert usage["input_tokens"] == 13
        assert usage["output_tokens"] == 5

    def test_opencode_chat_mcp_config_uses_requested_workspace(self, client, monkeypatch, tmp_path):
        c, app = client
        fake_opencode = tmp_path / "opencode"
        capture_path = tmp_path / "opencode-chat-workspace-capture.json"
        fake_opencode.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys
if sys.argv[1:] == ["--version"]:
    print("opencode v2.6.7")
    sys.exit(0)

config_path = os.environ.get("OPENCODE_CONFIG", "")
config = {}
if config_path:
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)

with open(os.environ["BULLPEN_OPENCODE_CHAT_CAPTURE"], "w", encoding="utf-8") as f:
    json.dump({
        "cwd": os.getcwd(),
        "tmpdir": os.environ.get("TMPDIR", ""),
        "opencode_config": config,
    }, f)

print(json.dumps({"type": "text", "part": {"text": "workspace ok"}}), flush=True)
print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}), flush=True)
""",
            encoding="utf-8",
        )
        fake_opencode.chmod(0o755)
        monkeypatch.setenv("BULLPEN_OPENCODE_PATH", str(fake_opencode))
        monkeypatch.setenv("BULLPEN_OPENCODE_CHAT_CAPTURE", str(capture_path))
        monkeypatch.setenv("TMPDIR", str(tmp_path))

        with tempfile.TemporaryDirectory(prefix="bullpen_opencode_chat_ws_") as parent:
            project_path = os.path.join(parent, "speaky-like-project")
            c.emit("project:new", {"path": project_path})
            events = c.get_received()
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            listed = project_updates[-1]["args"][0]
            ws_id = next(p["id"] for p in listed if p["name"] == "speaky-like-project")
            target_bp_dir = os.path.join(project_path, ".bullpen")

            c.emit("chat:send", {
                "workspaceId": ws_id,
                "sessionId": "session-opencode-workspace",
                "provider": "opencode",
                "model": "opencode/mimo-v2.5-free",
                "message": "list values",
            })
            assert _wait_for_event(c, "chat:done")

            capture = json.loads(capture_path.read_text(encoding="utf-8"))
            mcp = capture["opencode_config"]["mcp"]["bullpen"]
            command_paths = {os.path.realpath(item) for item in mcp["command"]}
            assert os.path.realpath(capture["cwd"]) == os.path.realpath(project_path)
            assert os.path.dirname(mcp["command"][1]) == capture["tmpdir"]
            assert mcp["command"][1].endswith("bullpen_mcp_launcher.py")
            assert mcp["environment"] == {}
            assert os.path.realpath(target_bp_dir) in command_paths
            assert os.path.realpath(app.config["bp_dir"]) not in command_paths
            assert os.path.realpath(mcp["cwd"]) == os.path.realpath(target_bp_dir)

    def test_chat_emits_error_on_provider_failure(self, client):
        c, _ = client
        register_adapter("chat-failing-mock", ChatFailingAdapter())

        c.emit("chat:send", {
            "sessionId": "session-fail-1",
            "provider": "chat-failing-mock",
            "model": "mock-model",
            "message": "hello",
        })

        deadline = time.time() + 3.0
        error = None
        done = False
        while time.time() < deadline and error is None:
            for evt in c.get_received():
                if evt["name"] == "chat:error":
                    error = evt["args"][0]
                if evt["name"] == "chat:done":
                    done = True
            if error is None:
                time.sleep(0.05)

        assert error is not None, "chat:error not received"
        assert "Requested entity was not found" in error["message"]
        assert done is False

    def test_chat_rejects_stale_gemini_provider(self, client):
        c, _ = client

        c.emit("chat:send", {
            "sessionId": "session-stale-gemini",
            "provider": "gemini",
            "model": "gemini-2.5-pro",
            "message": "hello",
        })

        error = _wait_for_event(c, "chat:error")
        assert error is not None, "chat:error not received"
        assert "Gemini CLI support has been removed" in error["message"]
        assert "Antigravity" in error["message"]

    def test_chat_times_out_silent_provider_process(self, client, tmp_path):
        c, app = client
        pid_file = tmp_path / "chat-hanging.pid"
        register_adapter("chat-hanging-mock", ChatHangingAdapter(pid_file))

        config_path = os.path.join(app.config["bp_dir"], "config.json")
        config = read_json(config_path)
        config["chat_timeout_seconds"] = 1
        write_json(config_path, config)

        c.emit("chat:send", {
            "sessionId": "session-timeout-1",
            "provider": "chat-hanging-mock",
            "model": "mock-model",
            "message": "hello",
        })

        error = _wait_for_event(c, "chat:error", timeout=4.0)

        assert error is not None, "chat:error not received"
        assert error["message"] == "Agent timed out after 1 second."
        assert _wait_for_event(c, "chat:done", timeout=0.3) is None
        assert pid_file.exists()

        pid = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.time() + 2.0
        still_running = True
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                still_running = False
                break
            time.sleep(0.05)
        assert still_running is False

    def test_chat_tab_open_is_broadcast_to_other_clients(self):
        with tempfile.TemporaryDirectory(prefix="bullpen_chat_tabs_") as ws:
            app = create_app(ws, no_browser=True)
            c1 = socketio.test_client(app)
            c2 = socketio.test_client(app)
            c1.get_received()
            c2.get_received()

            ws_id = app.config["startup_workspace_id"]
            session_id = "shared-live-session"

            c1.emit("chat:tab:open", {
                "workspaceId": ws_id,
                "id": session_id,
                "sessionId": session_id,
                "label": "Agent Chat",
            })

            deadline = time.time() + 3.0
            seen_c1 = False
            seen_c2 = False
            while time.time() < deadline and not (seen_c1 and seen_c2):
                for evt in c1.get_received():
                    if evt["name"] != "chat:tabs":
                        continue
                    tabs = evt["args"][0].get("tabs") or []
                    if any(t.get("sessionId") == session_id for t in tabs):
                        seen_c1 = True
                for evt in c2.get_received():
                    if evt["name"] != "chat:tabs":
                        continue
                    tabs = evt["args"][0].get("tabs") or []
                    if any(t.get("sessionId") == session_id for t in tabs):
                        seen_c2 = True
                if not (seen_c1 and seen_c2):
                    time.sleep(0.05)

            assert seen_c1
            assert seen_c2
            c1.disconnect()
            c2.disconnect()

    def test_chat_tab_open_normalizes_legacy_live_agent_label(self):
        with tempfile.TemporaryDirectory(prefix="bullpen_chat_tab_label_") as ws:
            app = create_app(ws, no_browser=True)
            c1 = socketio.test_client(app)
            c1.get_received()

            ws_id = app.config["startup_workspace_id"]
            session_id = "legacy-live-agent-session"
            c1.emit("chat:tab:open", {
                "workspaceId": ws_id,
                "id": session_id,
                "sessionId": session_id,
                "label": "Live " + "Agent 2",
            })

            tabs_evt = _wait_for_event(c1, "chat:tabs")
            assert tabs_evt is not None
            tab = next(t for t in tabs_evt["tabs"] if t.get("sessionId") == session_id)
            assert tab["label"] == "Agent Chat 2"

            c1.disconnect()

    def test_chat_user_message_is_broadcast_to_other_clients(self):
        with tempfile.TemporaryDirectory(prefix="bullpen_chat_user_broadcast_") as ws:
            app = create_app(ws, no_browser=True)
            c1 = socketio.test_client(app)
            c2 = socketio.test_client(app)
            c1.get_received()
            c2.get_received()

            register_adapter("chat-usage-mock", ChatUsageAdapter())

            ws_id = app.config["startup_workspace_id"]
            session_id = "shared-live-session"
            message = "hello from window one"

            c1.emit("chat:send", {
                "workspaceId": ws_id,
                "sessionId": session_id,
                "provider": "chat-usage-mock",
                "model": "mock-model",
                "message": message,
            })

            user_evt = _wait_for_event(c2, "chat:user")
            assert user_evt is not None
            assert user_evt["workspaceId"] == ws_id
            assert user_evt["sessionId"] == session_id
            assert user_evt["message"] == message
            assert user_evt["senderSid"]
            assert _wait_for_event(c1, "chat:done")

            c1.disconnect()
            c2.disconnect()

    def test_chat_tabs_are_workspace_room_isolated(self):
        with tempfile.TemporaryDirectory(prefix="bullpen_chat_tabs_room_") as ws:
            app = create_app(ws, no_browser=True)
            c1 = socketio.test_client(app)
            c2 = socketio.test_client(app)
            c1.get_received()
            c2.get_received()

            with tempfile.TemporaryDirectory(prefix="bullpen_chat_tabs_room_parent_") as parent:
                path = os.path.join(parent, "room-isolated-project")
                c1.emit("project:new", {"path": path})
                events = c1.get_received()
                project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
                listed = project_updates[-1]["args"][0]
                ws_b = next(p["id"] for p in listed if p["name"] == "room-isolated-project")

                c2.get_received()  # drain projects update

                c1.emit("chat:tab:open", {
                    "workspaceId": ws_b,
                    "id": "ws-b-session",
                    "sessionId": "ws-b-session",
                    "label": "Agent Chat",
                })
                c1.get_received()

                leaked = False
                deadline = time.time() + 0.4
                while time.time() < deadline:
                    for evt in c2.get_received():
                        if evt["name"] == "chat:tabs" and evt["args"][0].get("workspaceId") == ws_b:
                            leaked = True
                    if leaked:
                        break
                    time.sleep(0.05)
                assert leaked is False

                c2.emit("project:join", {"workspaceId": ws_b})
                c2.get_received()  # drain state:init
                c2.emit("chat:tabs:request", {"workspaceId": ws_b})
                tabs_evt = _wait_for_event(c2, "chat:tabs")
                assert tabs_evt is not None
                assert tabs_evt["workspaceId"] == ws_b
                assert any(t.get("sessionId") == "ws-b-session" for t in (tabs_evt.get("tabs") or []))

            c1.disconnect()
            c2.disconnect()


class TestConfigEvents:
    def test_config_update(self, client):
        c, app = client
        c.emit("config:update", {"name": "My Team", "theme": "nord"})
        config = get_event(c, "config:updated")
        assert config is not None
        assert config["name"] == "My Team"
        assert config["theme"] == "nord"

    def test_worker_pill_style_config_is_workspace_scoped(self, client, tmp_path):
        c, app = client
        manager = app.config["manager"]
        startup_ws_id = app.config["startup_workspace_id"]
        other = tmp_path / "other-appearance-project"
        other.mkdir()
        other_ws_id = manager.register_project(str(other), name="Other Appearance")

        c.emit("config:update", {
            "workspaceId": startup_ws_id,
            "worker_pill_styles": {"value": False},
        })
        updated = get_event(c, "config:updated")
        assert updated["worker_pill_styles"]["value"] is False

        startup_config = read_json(os.path.join(manager.get_bp_dir(startup_ws_id), "config.json"))
        other_config = read_json(os.path.join(manager.get_bp_dir(other_ws_id), "config.json"))
        assert startup_config["worker_pill_styles"]["value"] is False
        assert all(other_config["worker_pill_styles"].values())

    def test_pause_and_resume_worker_automation_events(self, client):
        c, app = client
        c.emit("workers:pause_automation", {})
        config = get_event(c, "config:updated")
        assert config is not None
        assert config["worker_automation_paused"] is True

        c.emit("workers:resume_automation", {})
        config = get_event(c, "config:updated")
        assert config is not None
        assert config["worker_automation_paused"] is False

    def test_stop_line_pauses_automation_even_without_active_workers(self, client):
        c, app = client
        c.emit("workers:stop_line", {})
        config = get_event(c, "config:updated")
        assert config is not None
        assert config["worker_automation_paused"] is True

    def test_pause_and_resume_all_worker_automation_events_clear_every_workspace(self, client, tmp_path):
        c, app = client
        other = tmp_path / "other-project"
        other.mkdir()
        other_ws_id = app.config["manager"].register_project(str(other), name="Other")
        startup_ws_id = app.config["startup_workspace_id"]

        c.emit("workers:pause_all_automation", {})
        assert read_json(os.path.join(app.config["manager"].get_bp_dir(startup_ws_id), "config.json"))["worker_automation_paused"] is True
        assert read_json(os.path.join(app.config["manager"].get_bp_dir(other_ws_id), "config.json"))["worker_automation_paused"] is True

        c.emit("workers:resume_all_automation", {})
        assert read_json(os.path.join(app.config["manager"].get_bp_dir(startup_ws_id), "config.json"))["worker_automation_paused"] is False
        assert read_json(os.path.join(app.config["manager"].get_bp_dir(other_ws_id), "config.json"))["worker_automation_paused"] is False

    def test_stop_all_lines_pauses_every_workspace(self, client, tmp_path):
        c, app = client
        other = tmp_path / "other-project"
        other.mkdir()
        other_ws_id = app.config["manager"].register_project(str(other), name="Other")
        startup_ws_id = app.config["startup_workspace_id"]

        c.emit("workers:stop_all_lines", {})

        assert read_json(os.path.join(app.config["manager"].get_bp_dir(startup_ws_id), "config.json"))["worker_automation_paused"] is True
        assert read_json(os.path.join(app.config["manager"].get_bp_dir(other_ws_id), "config.json"))["worker_automation_paused"] is True

    def test_prompt_update(self, client):
        c, app = client
        c.emit("prompt:update", {"type": "workspace", "content": "This is a Flask project."})
        result = get_event(c, "prompt:updated")
        assert result is not None
        assert result["type"] == "workspace"
        assert result["content"] == "This is a Flask project."

        # Verify file
        path = os.path.join(app.config["bp_dir"], "workspace_prompt.md")
        assert open(path).read() == "This is a Flask project."

    def test_prompt_update_rejects_bullpen_type(self, client):
        c, app = client
        c.emit("prompt:update", {"type": "bullpen", "content": "Focus on tests."})
        events = c.get_received()
        result = next((evt["args"][0] for evt in events if evt["name"] == "prompt:updated"), None)
        error = next((evt["args"][0] for evt in events if evt["name"] == "error"), None)
        assert result is None
        assert error is not None
        assert error["message"] == "prompt:update requires type 'workspace'"
        assert not os.path.exists(os.path.join(app.config["bp_dir"], "bullpen_prompt.md"))

class TestProjectEvents:
    def test_project_new_writes_current_mcp_runtime_config(self, client):
        c, app = client
        startup_config_path = os.path.join(app.config["bp_dir"], "config.json")
        with open(startup_config_path, "r", encoding="utf-8") as f:
            startup_config = json.load(f)
        startup_token = mcp_auth.read_workspace_mcp_token(app.config["bp_dir"])
        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "new-mcp-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            assert project_updates

            config_path = os.path.join(path, ".bullpen", "config.json")
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)

            assert config["server_host"] == app.config["host"]
            assert config["server_port"] == app.config["port"]
            assert "mcp_token" not in config
            assert mcp_auth.read_workspace_mcp_token(os.path.join(path, ".bullpen"))
            assert mcp_auth.read_workspace_mcp_token(os.path.join(path, ".bullpen")) != startup_token

    def test_mcp_client_is_scoped_to_its_workspace(self, client):
        c, app = client
        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "mcp-scoped-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            listed = project_updates[-1]["args"][0]
            startup_ws_id = app.config["startup_workspace_id"]
            other_ws_id = next(p["id"] for p in listed if p["name"] == "mcp-scoped-project")

            config_path = os.path.join(path, ".bullpen", "config.json")
            token = mcp_auth.read_workspace_mcp_token(os.path.join(path, ".bullpen"))

            mcp_client = socketio.test_client(app, auth={"mcp_token": token})
            try:
                assert mcp_client.is_connected() is True
                received = mcp_client.get_received()
                state_events = [evt for evt in received if evt["name"] == "state:init"]
                project_events = [evt for evt in received if evt["name"] == "projects:updated"]
                assert [evt["args"][0]["workspaceId"] for evt in state_events] == [other_ws_id]
                assert project_events == []

                mcp_client.emit("project:join", {"workspaceId": startup_ws_id})
                err = get_event(mcp_client, "error")
                assert err is not None
                assert "only authorized for workspace" in err["message"]

                mcp_client.emit("project:list")
                listed_projects = get_event(mcp_client, "projects:updated")
                assert [project["id"] for project in listed_projects] == [other_ws_id]
            finally:
                mcp_client.disconnect()

    def test_chat_session_ids_are_scoped_by_workspace(self, client):
        c, app = client
        register_adapter("chat-usage-mock", ChatUsageAdapter())

        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "new-chat-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            listed = project_updates[-1]["args"][0]
            ws_b = next(p["id"] for p in listed if p["name"] == "new-chat-project")

            session_id = "same-browser-session-id"
            ws_a = app.config["startup_workspace_id"]

            c.emit("chat:send", {
                "workspaceId": ws_a,
                "sessionId": session_id,
                "provider": "chat-usage-mock",
                "model": "mock-model",
                "message": "hello from A",
            })
            assert _wait_for_event(c, "chat:done")

            c.emit("chat:send", {
                "workspaceId": ws_b,
                "sessionId": session_id,
                "provider": "chat-usage-mock",
                "model": "mock-model",
                "message": "hello from B",
            })
            assert _wait_for_event(c, "chat:done")

            from server.tasks import list_tasks

            tasks_a = list_tasks(app.config["bp_dir"])
            tasks_b = list_tasks(os.path.join(path, ".bullpen"))
            chat_a = [t for t in tasks_a if "chat" in (t.get("tags") or [])]
            chat_b = [t for t in tasks_b if "chat" in (t.get("tags") or [])]

            assert len(chat_a) == 1
            assert len(chat_b) == 1
            assert "hello from A" in (chat_a[0].get("body") or "")
            assert "hello from B" in (chat_b[0].get("body") or "")

    def test_project_new_creates_empty_directory_and_registers(self, client):
        c, _ = client
        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "new-empty-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()

            state_inits = [evt for evt in events if evt["name"] == "state:init"]
            project_updates = [evt for evt in events if evt["name"] == "projects:updated"]
            errors = [evt for evt in events if evt["name"] == "error"]

            assert not errors
            assert os.path.isdir(path)
            assert os.path.isdir(os.path.join(path, ".bullpen"))
            assert state_inits
            assert project_updates

            listed = project_updates[-1]["args"][0]
            assert any(p["name"] == "new-empty-project" for p in listed)
            assert all("path" not in p for p in listed)

    def test_new_project_client_receives_task_created_without_refresh(self, client):
        c, _ = client
        with tempfile.TemporaryDirectory(prefix="bullpen_new_project_parent_") as parent:
            path = os.path.join(parent, "new-empty-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            state_inits = [evt for evt in events if evt["name"] == "state:init"]
            ws_id = state_inits[-1]["args"][0]["workspaceId"]

            c.emit("task:create", {
                "workspaceId": ws_id,
                "title": "Appears without refresh",
                "type": "task",
                "priority": "normal",
                "tags": [],
            })
            created = get_event(c, "task:created")

            assert created is not None
            assert created["title"] == "Appears without refresh"
            assert created["workspaceId"] == ws_id

    def test_task_move_project_moves_ticket_between_workspaces(self, client):
        c, app = client
        source_ws_id = app.config["startup_workspace_id"]
        c.emit("task:create", {
            "workspaceId": source_ws_id,
            "title": "Move me elsewhere",
            "description": "Keep my body",
            "status": "review",
        })
        task = get_event(c, "task:created")

        with tempfile.TemporaryDirectory(prefix="bullpen_move_project_parent_") as parent:
            path = os.path.join(parent, "move-destination")
            c.emit("project:new", {"path": path})
            project_events = c.get_received()
            state_inits = [evt for evt in project_events if evt["name"] == "state:init"]
            dest_ws_id = state_inits[-1]["args"][0]["workspaceId"]

            c.emit("task:move-project", {
                "workspaceId": source_ws_id,
                "id": task["id"],
                "dest_workspace_id": dest_ws_id,
            })
            events = c.get_received()

            deleted = [evt["args"][0] for evt in events if evt["name"] == "task:deleted"]
            created = [evt["args"][0] for evt in events if evt["name"] == "task:created"]
            moved = [evt["args"][0] for evt in events if evt["name"] == "task:moved-project"]

            assert deleted[-1]["id"] == task["id"]
            assert deleted[-1]["workspaceId"] == source_ws_id
            assert created[-1]["id"] == task["id"]
            assert created[-1]["workspaceId"] == dest_ws_id
            assert created[-1]["title"] == "Move me elsewhere"
            assert created[-1]["status"] == "review"
            assert "Keep my body" in created[-1]["body"]
            assert moved[-1]["ok"] is True
            assert moved[-1]["workspaceId"] == source_ws_id
            assert moved[-1]["dest_workspace_id"] == dest_ws_id

            assert task_mod.read_task(app.config["bp_dir"], task["id"]) is None
            moved_task = task_mod.read_task(os.path.join(path, ".bullpen"), task["id"])
            assert moved_task["title"] == "Move me elsewhere"
            assert moved_task["status"] == "review"

    def test_project_remove_unregisters_but_keeps_workspace_files(self, client):
        c, _ = client
        with tempfile.TemporaryDirectory(prefix="bullpen_remove_project_parent_") as parent:
            path = os.path.join(parent, "remove-me-project")
            c.emit("project:new", {"path": path})
            events = c.get_received()
            state_inits = [evt for evt in events if evt["name"] == "state:init"]
            ws_id = state_inits[-1]["args"][0]["workspaceId"]

            c.emit("task:create", {"workspaceId": ws_id, "title": "Keep this task on disk"})
            created = get_event(c, "task:created")
            assert created is not None
            task_path = os.path.join(path, ".bullpen", "tasks", f"{created['id']}.md")
            assert os.path.exists(task_path)

            c.emit("project:remove", {"workspaceId": ws_id})
            remove_events = c.get_received()
            removed = [evt for evt in remove_events if evt["name"] == "project:removed"]
            updates = [evt for evt in remove_events if evt["name"] == "projects:updated"]
            assert removed
            assert removed[-1]["args"][0]["workspaceId"] == ws_id
            assert updates
            listed_after = updates[-1]["args"][0]
            assert all(p["id"] != ws_id for p in listed_after)

            # Unregister only: no project files are deleted.
            assert os.path.isdir(os.path.join(path, ".bullpen"))
            assert os.path.exists(task_path)
