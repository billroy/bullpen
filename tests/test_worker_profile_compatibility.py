"""Upgrade and import coverage using exports made before worker profile removal."""

import io
import json
import zipfile
from pathlib import Path

import pytest

from server.app import create_app, socketio
from server.archive_transport import detect_import_archive_type
from server.operation_journal import begin_operation
from server.persistence import read_json, write_json
from server.teams import load_team
from server.workspace_manager import WorkspaceManager

FIXTURES = Path(__file__).parent / "fixtures" / "legacy-worker-profiles"


def received(client, event_name):
    matches = [event["args"][0] for event in client.get_received() if event["name"] == event_name]
    assert matches, f"missing socket event {event_name}"
    return matches[-1]


def extract_project(archive, project):
    """Repackage one payload using the documented all-workspace recovery path."""
    prefix = f"workspaces/{project}/"
    single = io.BytesIO()
    with zipfile.ZipFile(single, "w", compression=zipfile.ZIP_DEFLATED) as output:
        for member in archive.namelist():
            if member.startswith(prefix):
                output.writestr(member.removeprefix(prefix), archive.read(member))
    return single.getvalue()


def assert_saved_settings(worker, original):
    for field in (
        "name", "type", "row", "col", "agent", "model", "expertise_prompt", "activation",
        "disposition", "trust_mode", "max_retries", "timeout_seconds", "use_worktree",
    ):
        assert worker[field] == original[field], field
    assert "profile" not in worker


def test_existing_workers_survive_restart_and_project_switch(tmp_path):
    global_dir = tmp_path / "global"
    manager = WorkspaceManager(global_dir=str(global_dir))
    workspaces = {}
    with zipfile.ZipFile(FIXTURES / "all.zip") as archive:
        for name in ("news", "bugs"):
            project = tmp_path / name
            project.mkdir()
            with zipfile.ZipFile(io.BytesIO(extract_project(archive, name))) as single:
                single.extractall(project)
            workspace_id = manager.register_project(str(project), name=name)
            workspaces[name] = (project, workspace_id)

    news, news_id = workspaces["news"]
    bugs, bugs_id = workspaces["bugs"]
    app = create_app(str(news), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(app)
    received(client, "state:init")
    client.emit("task:create", {"workspaceId": news_id, "title": "Keep assigned"})
    ticket = received(client, "task:created")
    client.emit("task:assign", {"workspaceId": news_id, "task_id": ticket["id"], "slot": 0})
    received(client, "layout:updated")
    client.disconnect()

    originals = {}
    for project, workspace_id in workspaces.values():
        bp = project / ".bullpen"
        layout = read_json(str(bp / "layout.json"))
        worker = layout["slots"][0]
        worker["profile"] = "custom-worker"
        originals[workspace_id] = worker.copy()
        write_json(str(bp / "layout.json"), layout)

    # Old transfer journals can still roll back an unfinished profile write.
    news_bp = news / ".bullpen"
    interrupted = news_bp / "profiles" / "interrupted.json"
    begin_operation(str(news_bp), kind="worker-transfer", restore_files=[
        {"path": str(interrupted), "content": None},
    ])
    write_json(str(interrupted), {"id": "interrupted"})

    restarted = create_app(str(news), no_browser=True, global_dir=str(global_dir))
    client = socketio.test_client(restarted)
    news_state = received(client, "state:init")
    assert "profiles" not in news_state
    assert_saved_settings(news_state["layout"]["slots"][0], originals[news_id])
    assert news_state["layout"]["slots"][0]["task_queue"] == [ticket["id"]]
    assert not interrupted.exists()
    assert (news_bp / "profiles" / "custom-worker.json").is_file()

    client.emit("project:join", {"workspaceId": bugs_id})
    bugs_state = received(client, "state:init")
    assert_saved_settings(bugs_state["layout"]["slots"][0], originals[bugs_id])
    assert bugs_state["layout"]["slots"][0]["expertise_prompt"] == ""
    team = load_team(str(bugs / ".bullpen"), "legacy")
    assert_saved_settings(team["slots"][0], originals[bugs_id])

    bugs_layout = bugs / ".bullpen" / "layout.json"
    before = bugs_layout.read_bytes()
    client.emit("worker:configure", {"workspaceId": news_id, "slot": 0, "fields": {"max_retries": 2}})
    configured = received(client, "layout:updated")
    assert configured["slots"][0]["max_retries"] == 2
    assert configured["slots"][0]["expertise_prompt"] == "Use rubrics/news.md."
    assert bugs_layout.read_bytes() == before

    client.emit("archive:export", {"workspaceId": news_id, "kind": "workspace"})
    exported = received(client, "archive:exported")
    with zipfile.ZipFile(io.BytesIO(exported["data"])) as archive:
        assert ".bullpen/profiles/custom-worker.json" not in archive.namelist()
        layout = json.loads(archive.read(".bullpen/layout.json"))
        assert layout["slots"][0]["expertise_prompt"] == "Use rubrics/news.md."
    assert (news_bp / "profiles" / "custom-worker.json").is_file()
    client.disconnect()


@pytest.mark.parametrize("filename, expected", [
    ("worker.bento", {"News legacy": "Use rubrics/news.md."}),
    ("worker-group.bento", {"News legacy": "Use rubrics/news.md.", "Bugs legacy": ""}),
])
def test_import_legacy_worker_bento(tmp_workspace, filename, expected):
    app = create_app(tmp_workspace, no_browser=True)
    client = socketio.test_client(app)
    client.get_received()
    legacy = (FIXTURES / filename).read_bytes()

    client.emit("bento:preview", {"file": legacy})
    preview = received(client, "bento:previewed")
    assert {item["name"] for item in preview["bullpen"]["items"]} == set(expected)
    client.emit("bento:import", {"file": legacy})
    result = received(client, "bento:imported")
    assert result["imported"] == {"workers": len(expected)}
    workers = read_json(str(Path(app.config["bp_dir"]) / "layout.json"))["slots"]
    assert {worker["name"]: worker["expertise_prompt"] for worker in workers if worker} == expected
    assert all("profile" not in worker for worker in workers if worker)
    assert not (Path(app.config["bp_dir"]) / "profiles").exists()
    client.disconnect()


def test_import_legacy_single_and_all_project_exports(tmp_path, monkeypatch):
    project = tmp_path / "startup"
    project.mkdir()
    monkeypatch.setenv("BULLPEN_PROJECTS_ROOT", str(tmp_path))
    app = create_app(str(project), no_browser=True)
    client = socketio.test_client(app)
    client.get_received()
    with zipfile.ZipFile(FIXTURES / "all.zip") as archive:
        assert detect_import_archive_type(io.BytesIO((FIXTURES / "all.zip").read_bytes()))["type"] == "all"
        imports = [
            ("Single restore", (FIXTURES / "workspace.zip").read_bytes(), "Use rubrics/news.md."),
            ("News restore", extract_project(archive, "news"), "Use rubrics/news.md."),
            ("Bugs restore", extract_project(archive, "bugs"), ""),
        ]

    for name, payload, instructions in imports:
        client.emit("project:import-create", {"file": payload, "name": name})
        imported = received(client, "project:import-created")
        bp = Path(imported["path"]) / ".bullpen"
        layout = read_json(str(bp / "layout.json"))
        assert layout["slots"][0]["expertise_prompt"] == instructions
        assert layout["slots"][0]["paused"] is True
        assert read_json(str(bp / "config.json"))["worker_automation_paused"] is True
        assert load_team(str(bp), "legacy")["slots"][0]["expertise_prompt"] == instructions
        assert not (bp / "profiles").exists()
        client.get_received()

    client.emit("archive:export", {"kind": "all"})
    exported = received(client, "archive:exported")
    with zipfile.ZipFile(io.BytesIO(exported["data"])) as archive:
        manifest = json.loads(archive.read("bullpen-export.json"))
        assert {project["name"] for project in manifest["workspaces"]} >= {
            name for name, _payload, _instructions in imports
        }
        assert not any("/profiles/" in member for member in archive.namelist())
    client.disconnect()


def test_import_legacy_ticket_bento(tmp_workspace):
    app = create_app(tmp_workspace, no_browser=True)
    client = socketio.test_client(app)
    client.get_received()
    payload = (FIXTURES / "ticket.bento").read_bytes()
    client.emit("bento:import", {"file": payload})
    assert received(client, "bento:imported")["imported"] == {"tickets": 1}
    client.disconnect()
