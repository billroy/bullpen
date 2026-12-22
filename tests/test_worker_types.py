"""Tests for worker type normalization and storage helpers."""

import os

from server.init import init_workspace
from server.persistence import read_json, write_json
from server.teams import load_team, save_team
from server.transfer import transfer_worker
from server.validation import validate_worker_configure
from server.worker_types import (
    NOTIFICATION_SOUND_EFFECTS,
    ViewerContext,
    copy_worker_slot,
    get_worker_type,
    normalize_layout,
    normalize_worker_slot,
    serialize_worker_slot,
)
from server.workspace_manager import WorkspaceManager


def test_legacy_ai_slot_defaults_to_ai_and_saves_type(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    slot = normalize_worker_slot(
        {
            "row": 0,
            "col": 0,
            "name": "Legacy",
            "agent": "mock",
            "model": "mock-model",
        },
        index=0,
        config=config,
    )

    assert slot["type"] == "ai"
    assert slot["agent"] == "mock"
    assert slot["model"] == "mock-model"

    layout = normalize_layout({"slots": [slot]}, config=config)
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    saved = read_json(os.path.join(bp_dir, "layout.json"))
    assert saved["slots"][0]["type"] == "ai"


def test_ai_slot_preserves_explicit_timeout_including_no_timeout(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    unlimited = normalize_worker_slot(
        {"type": "ai", "name": "Unlimited", "timeout_seconds": 0},
        index=0,
        config=config,
    )
    long_running = normalize_worker_slot(
        {"type": "ai", "name": "Long running", "timeout_seconds": 10000000},
        index=1,
        config=config,
    )

    assert unlimited["timeout_seconds"] == 0
    assert long_running["timeout_seconds"] == 10000000


def test_unknown_worker_type_preserves_unknown_fields_through_configure_and_copy(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    raw = {
        "type": "acme-widget",
        "row": 1,
        "col": 2,
        "name": "Mystery",
        "activation": "manual",
        "state": "working",
        "task_queue": ["ticket-1"],
        "last_trigger_time": 123,
        "paused": True,
        "custom_payload": {"keep": ["me"]},
    }

    slot = normalize_worker_slot(raw, index=3, config=config)
    assert slot["type"] == "acme-widget"
    assert slot["custom_payload"] == {"keep": ["me"]}

    _, fields = validate_worker_configure({
        "slot": 3,
        "fields": {
            "type": "acme-widget",
            "custom_payload": {"changed": True},
            "command": "should round trip even on unknown",
        },
    }, max_slots=200)
    slot.update(fields)
    slot = normalize_worker_slot(slot, index=3, config=config)

    assert slot["custom_payload"] == {"changed": True}
    assert slot["command"] == "should round trip even on unknown"

    clone = copy_worker_slot(slot, reset_runtime=True)
    assert clone["type"] == "acme-widget"
    assert clone["custom_payload"] == {"changed": True}
    assert clone["task_queue"] == []
    assert clone["state"] == "idle"
    assert clone["last_trigger_time"] is None
    assert clone["paused"] is False


def test_normalize_layout_preserves_interior_holes_but_trims_trailing_empty_slots(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    layout = normalize_layout({
        "slots": [
            {
                "type": "marker",
                "row": 0,
                "col": 0,
                "name": "Anchor",
            },
            None,
            {
                "type": "marker",
                "row": 3,
                "col": 1,
                "name": "Tail",
            },
            None,
            None,
        ]
    }, config=config)

    assert len(layout["slots"]) == 3
    assert layout["slots"][0]["name"] == "Anchor"
    assert layout["slots"][1] is None
    assert layout["slots"][2]["name"] == "Tail"


def test_shell_slot_round_trips_through_team_save_load(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    shell = {
        "type": "shell",
        "row": 0,
        "col": 0,
        "name": "Shell Gate",
        "command": "python3 scripts/check.py",
        "env": [{"key": "FOO", "value": "bar"}],
        "cwd": "tools",
        "timeout_seconds": 90,
        "ticket_delivery": "env-vars",
        "task_queue": ["running-ticket"],
        "state": "working",
    }
    layout = normalize_layout({"slots": [shell]}, config=read_json(os.path.join(bp_dir, "config.json")))

    saved = save_team(bp_dir, "shellteam", layout)
    loaded = load_team(bp_dir, "shellteam")

    assert saved["slots"][0]["type"] == "shell"
    assert saved["slots"][0]["command"] == "python3 scripts/check.py"
    assert saved["slots"][0]["env"] == [{"key": "FOO", "value": "bar"}]
    assert "task_queue" not in saved["slots"][0]
    assert loaded["slots"][0]["type"] == "shell"
    assert loaded["slots"][0]["command"] == "python3 scripts/check.py"
    assert loaded["slots"][0]["task_queue"] == []
    assert loaded["slots"][0]["state"] == "idle"


def test_service_slot_normalizes_defaults_and_round_trips_through_team(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    service = {
        "type": "service",
        "row": 0,
        "col": 0,
        "name": "Preview Server",
        "command": "python3 app.py",
        "pre_start": "git fetch",
        "env": [{"key": "HOSTED_PORT", "value": "3000"}],
        "health_type": "http",
        "health_url": "http://localhost:3000/health",
        "task_queue": ["running-ticket"],
        "state": "working",
    }
    config = read_json(os.path.join(bp_dir, "config.json"))
    layout = normalize_layout({"slots": [service]}, config=config)
    slot = layout["slots"][0]

    assert slot["type"] == "service"
    assert slot["activation"] == "manual"
    assert slot["ticket_action"] == "start-if-stopped-else-restart"
    assert slot["start_when_bullpen_starts"] is False
    assert slot["startup_grace_seconds"] == 2
    assert slot["startup_timeout_seconds"] == 60
    assert slot["health_interval_seconds"] == 5
    assert slot["health_timeout_seconds"] == 2
    assert slot["health_failure_threshold"] == 3
    assert slot["on_crash"] == "stay-crashed"
    assert slot["stop_timeout_seconds"] == 5
    assert slot["log_max_bytes"] == 5 * 1024 * 1024

    saved = save_team(bp_dir, "serviceteam", layout)
    loaded = load_team(bp_dir, "serviceteam")

    assert saved["slots"][0]["type"] == "service"
    assert saved["slots"][0]["command"] == "python3 app.py"
    assert saved["slots"][0]["pre_start"] == "git fetch"
    assert saved["slots"][0]["env"] == [{"key": "HOSTED_PORT", "value": "3000"}]
    assert "task_queue" not in saved["slots"][0]
    assert loaded["slots"][0]["type"] == "service"
    assert loaded["slots"][0]["task_queue"] == []
    assert loaded["slots"][0]["state"] == "idle"


def test_marker_slot_normalizes_defaults_and_resets_runtime_on_copy(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "marker",
            "row": 0,
            "col": 0,
            "name": "Deploy Marker",
            "note": "staging + release path",
            "activation": "manual",
            "disposition": "worker:Deploy Worker",
            "task_queue": ["ticket-1"],
            "state": "working",
        },
        index=0,
        config=config,
    )

    assert slot["type"] == "marker"
    assert slot["note"] == "staging + release path"
    assert slot["icon"] == "square-dot"
    assert slot["color"] == "marker"
    assert slot["max_retries"] == 0

    clone = copy_worker_slot(slot, reset_runtime=True)
    assert clone["type"] == "marker"
    assert clone["note"] == "staging + release path"
    assert clone["task_queue"] == []
    assert clone["state"] == "idle"
    assert clone["paused"] is False


def test_marker_slot_preserves_color_override(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "marker",
            "row": 0,
            "col": 0,
            "name": "Colored Marker",
            "color": "#3a7bd5",
        },
        index=0,
        config=config,
    )

    assert slot["color"] == "#3a7bd5"


def test_notification_slot_normalizes_defaults_and_preserves_config(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "notification",
            "row": 0,
            "col": 0,
            "name": "Notify Review",
            "notification": {
                "toast": {
                    "enabled": True,
                    "template": "{ticket.title} is ready.",
                    "duration_ms": 999999,
                },
                "speech": {
                    "enabled": True,
                    "engine": "paradee",
                    "voice": "not-a-paradee-voice",
                },
                "sound": {
                    "enabled": True,
                    "effect": "done",
                    "repeat_count": 9,
                },
                "flash": {
                    "enabled": True,
                    "sequence": [{"color": "#FAcC15", "duration_ms": 25}],
                    "opacity": 9,
                },
            },
            "task_queue": ["ticket-1"],
            "state": "working",
        },
        index=0,
        config=config,
    )

    assert slot["type"] == "notification"
    assert slot["icon"] == "bell-ring"
    assert slot["color"] == "notification"
    assert slot["max_retries"] == 0
    assert slot["notification"]["toast"]["template"] == "{ticket.title} is ready."
    assert slot["notification"]["toast"]["duration_ms"] == 30000
    assert slot["notification"]["speech"]["engine"] == "paradee"
    assert slot["notification"]["speech"]["voice"] == "heart_v3"
    assert slot["notification"]["sound"]["repeat_count"] == 5
    assert slot["notification"]["flash"]["sequence"] == [{"color": "#facc15", "duration_ms": 50}]
    assert slot["notification"]["flash"]["opacity"] == 0.5

    clone = copy_worker_slot(slot, reset_runtime=True)
    assert clone["notification"]["toast"]["template"] == "{ticket.title} is ready."
    assert clone["task_queue"] == []
    assert clone["state"] == "idle"


def test_notification_sound_effect_set_accepts_expanded_synth_pack(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    assert len(NOTIFICATION_SOUND_EFFECTS) >= 30
    assert {
        "bell",
        "critical",
        "double_tick",
        "ripple",
        "upload",
        "download",
        "klaxon",
        "siren",
        "pulsed_siren",
        "euro_siren",
        "air_raid",
        "evacuation",
    }.issubset(NOTIFICATION_SOUND_EFFECTS)

    slot = normalize_worker_slot(
        {
            "type": "notification",
            "row": 0,
            "col": 0,
            "notification": {
                "sound": {
                    "enabled": True,
                    "effect": "ripple",
                },
            },
        },
        index=0,
        config=config,
    )

    assert slot["notification"]["sound"]["effect"] == "ripple"


def test_value_slot_normalizes_defaults_without_runnable_fields(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "value",
            "row": 4,
            "col": 27,
            "name": " Build Number ",
            "value": "00123",
            "value_type": "auto",
            "format": {"kind": "number", "places": 99},
            "activation": "on_drop",
            "disposition": "done",
            "task_queue": ["ticket-1"],
            "state": "working",
            "max_retries": 4,
            "paused": True,
        },
        index=0,
        config=config,
    )

    assert slot["type"] == "value"
    assert slot["name"] == "Build Number"
    assert slot["value"] == "00123"
    assert slot["value_type"] == "auto"
    assert slot["resolved_value_type"] == "string"
    assert slot["format"] == {"kind": "number", "places": 10, "grouping": True}
    assert slot["icon"] == "equal"
    assert slot["color"] == "value"
    assert slot["updated_at"] == ""
    for field in (
        "activation",
        "disposition",
        "watch_column",
        "max_retries",
        "trigger_time",
        "trigger_interval_minutes",
        "trigger_every_day",
        "last_trigger_time",
        "paused",
        "task_queue",
        "state",
        "started_at",
    ):
        assert field not in slot

    clone = copy_worker_slot(slot, reset_runtime=True)
    assert clone["type"] == "value"
    assert "task_queue" not in clone
    assert "state" not in clone


def test_value_slot_normalization_preserves_classified_snapshot_and_disabled_history(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = {
        "type": "value",
        "row": 0,
        "col": 0,
        "name": "Identifier",
        "value": "42",
        "value_type": "auto",
        "resolved_value_type": "string",
        "format": {"kind": "auto"},
        "save_history": False,
        "history": [{
            "value": "41",
            "value_type": "auto",
            "resolved_value_type": "string",
            "updated_at": "t1",
        }],
    }

    for _ in range(100):
        slot = normalize_worker_slot(slot, index=0, config=config)

    assert slot["value"] == "42"
    assert slot["resolved_value_type"] == "string"
    assert slot["format"] == {"kind": "general"}
    assert slot["save_history"] is False
    assert slot["history"] == [{
        "value": "41",
        "value_type": "auto",
        "resolved_value_type": "string",
        "updated_at": "t1",
    }]


def test_value_slot_round_trips_through_team_without_runtime_fields(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    value = {
        "type": "value",
        "row": 0,
        "col": 0,
        "name": "Release Version",
        "value": "2026.06",
        "value_type": "string",
    }
    config = read_json(os.path.join(bp_dir, "config.json"))
    layout = normalize_layout({"slots": [value]}, config=config)

    saved = save_team(bp_dir, "valueteam", layout)
    loaded = load_team(bp_dir, "valueteam")

    assert saved["slots"][0]["type"] == "value"
    assert saved["slots"][0]["value"] == "2026.06"
    assert "task_queue" not in saved["slots"][0]
    assert "state" not in saved["slots"][0]
    assert loaded["slots"][0]["type"] == "value"
    assert loaded["slots"][0]["value"] == "2026.06"
    assert "task_queue" not in loaded["slots"][0]
    assert "state" not in loaded["slots"][0]


def test_value_worker_type_is_registered_non_runnable():
    worker_type = get_worker_type("value")

    assert worker_type.type_id == "value"
    assert worker_type.default_icon() == "equal"
    assert worker_type.default_color() == "value"
    assert worker_type.runnable() is False


def test_value_trigger_condition_fields_normalize_for_eligible_workers(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    slot = normalize_worker_slot(
        {
            "type": "notification",
            "row": 0,
            "col": 0,
            "name": "Watch Release",
            "activation": "on_value_change",
            "value_trigger_scope": "any",
            "value_trigger_condition_operator": "contains",
            "value_trigger_condition_value": " 2026 ",
        },
        index=0,
        config=config,
    )

    assert slot["value_trigger_condition_operator"] == "contains"
    assert slot["value_trigger_condition_value"] == "2026"


def test_value_trigger_condition_any_clears_condition_value(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    slot = normalize_worker_slot(
        {
            "type": "shell",
            "row": 0,
            "col": 0,
            "name": "Any Watcher",
            "activation": "on_value_change",
            "value_trigger_condition_operator": "bogus",
            "value_trigger_condition_value": "ignored",
        },
        index=0,
        config=config,
    )

    assert slot["value_trigger_condition_operator"] == "any"
    assert slot["value_trigger_condition_value"] == ""


def test_value_trigger_condition_fields_removed_from_unsupported_workers(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))

    slot = normalize_worker_slot(
        {
            "type": "value",
            "row": 0,
            "col": 0,
            "name": "Data",
            "value": "2026",
            "activation": "on_value_change",
            "value_trigger_condition_operator": "contains",
            "value_trigger_condition_value": "2026",
        },
        index=0,
        config=config,
    )

    assert "activation" not in slot
    assert "value_trigger_condition_operator" not in slot
    assert "value_trigger_condition_value" not in slot


def test_unknown_worker_type_transfer_preserves_fields(tmp_path):
    ws_a = str(tmp_path / "a")
    ws_b = str(tmp_path / "b")
    os.makedirs(ws_a)
    os.makedirs(ws_b)
    manager = WorkspaceManager(global_dir=str(tmp_path / "global"))
    id_a = manager.register_project(ws_a, name="A")
    id_b = manager.register_project(ws_b, name="B")

    bp_a = manager.get_bp_dir(id_a)
    layout = read_json(os.path.join(bp_a, "layout.json"))
    layout["slots"] = [{
        "type": "vendor-special",
        "row": 0,
        "col": 0,
        "name": "Special",
        "custom_field": {"nested": True},
        "state": "idle",
        "task_queue": [],
    }]
    write_json(os.path.join(bp_a, "layout.json"), layout)

    result = transfer_worker(manager, id_a, 0, id_b, None, "copy")

    bp_b = manager.get_bp_dir(id_b)
    dest = read_json(os.path.join(bp_b, "layout.json"))["slots"][result["dest_slot"]]
    assert dest["type"] == "vendor-special"
    assert dest["custom_field"] == {"nested": True}
    assert dest["state"] == "idle"
    assert dest["task_queue"] == []


def test_shell_read_only_serialization_redacts_command_and_env_values(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "shell",
            "row": 0,
            "col": 0,
            "name": "Secret Shell",
            "command": "curl -H 'Authorization: secret'",
            "env": [{"key": "TOKEN", "value": "super-secret"}],
        },
        index=0,
        config=config,
    )

    editable = serialize_worker_slot(slot, viewer=ViewerContext(can_edit=True))
    read_only = serialize_worker_slot(slot, viewer=ViewerContext(can_edit=False))

    assert editable["command"].startswith("curl")
    assert editable["env"] == [{"key": "TOKEN", "value": "super-secret"}]
    assert read_only["command"] == "<redacted>"
    assert read_only["env"] == [{"key": "TOKEN", "value": "<redacted>"}]


def test_shell_server_env_reference_normalizes_without_a_value(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "shell",
            "row": 0,
            "col": 0,
            "name": "Inherited Secret Shell",
            "command": "true",
            "env": [{
                "key": "TYPESAFE_API_KEY",
                "source": "server_env",
                "value": "must-not-survive",
            }],
        },
        index=0,
        config=config,
    )

    expected = [{"key": "TYPESAFE_API_KEY", "source": "server_env"}]
    assert slot["env"] == expected
    assert serialize_worker_slot(slot, viewer=ViewerContext(can_edit=True))["env"] == expected
    assert serialize_worker_slot(slot, viewer=ViewerContext(can_edit=False))["env"] == expected


def test_service_read_only_serialization_redacts_plaintext_command_fields(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "service",
            "row": 0,
            "col": 0,
            "name": "Secret Service",
            "command": "python3 app.py --token secret",
            "pre_start": "echo secret",
            "health_type": "shell",
            "health_command": "curl -H 'Authorization: secret'",
            "env": [{"key": "TOKEN", "value": "super-secret"}],
        },
        index=0,
        config=config,
    )

    editable = serialize_worker_slot(slot, viewer=ViewerContext(can_edit=True))
    read_only = serialize_worker_slot(slot, viewer=ViewerContext(can_edit=False))

    assert editable["command"].startswith("python3")
    assert editable["pre_start"] == "echo secret"
    assert editable["health_command"].startswith("curl")
    assert editable["env"] == [{"key": "TOKEN", "value": "super-secret"}]
    assert read_only["command"] == "<redacted>"
    assert read_only["pre_start"] == "<redacted>"
    assert read_only["health_command"] == "<redacted>"
    assert read_only["env"] == [{"key": "TOKEN", "value": "<redacted>"}]


def test_service_worker_procfile_mode_defaults_and_validates(tmp_workspace):
    bp_dir = init_workspace(tmp_workspace)
    config = read_json(os.path.join(bp_dir, "config.json"))
    slot = normalize_worker_slot(
        {
            "type": "service",
            "row": 0,
            "col": 0,
            "name": "Procfile Service",
            "command_source": "procfile",
            "procfile_process": "",
            "port": "3000",
        },
        index=0,
        config=config,
    )

    assert slot["command_source"] == "procfile"
    assert slot["procfile_process"] == "web"
    assert slot["port"] == 3000
    assert get_worker_type("service").validate_config(slot) == []


def test_service_worker_transfer_preserves_service_fields(tmp_path):
    ws_a = str(tmp_path / "a")
    ws_b = str(tmp_path / "b")
    os.makedirs(ws_a)
    os.makedirs(ws_b)
    manager = WorkspaceManager(global_dir=str(tmp_path / "global"))
    id_a = manager.register_project(ws_a, name="A")
    id_b = manager.register_project(ws_b, name="B")

    bp_a = manager.get_bp_dir(id_a)
    layout = read_json(os.path.join(bp_a, "layout.json"))
    layout["slots"] = [{
        "type": "service",
        "row": 0,
        "col": 0,
        "name": "Preview Server",
        "command": "python3 app.py",
        "command_source": "procfile",
        "procfile_process": "web",
        "port": 3000,
        "pre_start": "git fetch",
        "ticket_action": "restart",
        "health_type": "http",
        "health_url": "http://localhost:3000/health",
        "env": [{"key": "HOSTED_PORT", "value": "3000"}],
        "state": "idle",
        "task_queue": [],
    }]
    write_json(os.path.join(bp_a, "layout.json"), layout)

    result = transfer_worker(manager, id_a, 0, id_b, None, "copy")

    bp_b = manager.get_bp_dir(id_b)
    dest = read_json(os.path.join(bp_b, "layout.json"))["slots"][result["dest_slot"]]
    assert dest["type"] == "service"
    assert dest["command"] == "python3 app.py"
    assert dest["command_source"] == "procfile"
    assert dest["procfile_process"] == "web"
    assert dest["port"] == 3000
    assert dest["pre_start"] == "git fetch"
    assert dest["ticket_action"] == "restart"
    assert dest["health_url"] == "http://localhost:3000/health"
    assert dest["env"] == [{"key": "HOSTED_PORT", "value": "3000"}]
    assert dest["state"] == "idle"
    assert dest["task_queue"] == []
