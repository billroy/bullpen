import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from server import layout_store, service_worker
from server.app import create_app, socketio
from server.archive_transport import export_all_zip_bytes, export_workspace_zip_bytes
from server.init import init_workspace
from server.operation_journal import begin_operation, recover_pending_operations
from server.workspace_manager import WorkspaceManager


ROOT = Path(__file__).resolve().parents[1]


def _project(tmp_path, name="project"):
    workspace = tmp_path / name
    workspace.mkdir()
    return Path(init_workspace(str(workspace)))


def _layout(name, **fields):
    return {"slots": [{"name": name, **fields}]}


def _cli(bp_dir, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "bullpen.py"), "layout", "--workspace", str(bp_dir.parent), *args],
        capture_output=True, text=True, check=False,
    )


def test_history_retains_ten_versions_and_skips_runtime_writes(tmp_path):
    bp_dir = _project(tmp_path)
    for index in range(13):
        layout_store.write_layout(bp_dir, _layout(f"Worker {index}", row=index))

    versions = layout_store.valid_snapshots(bp_dir)
    assert len(versions) == 10
    history = bp_dir / layout_store.BACKUP_DIR
    assert [json.loads((history / version).read_bytes())["slots"][0]["name"]
            for version in versions] == [f"Worker {i}" for i in range(11, 1, -1)]
    for tick in range(30):
        layout_store.write_layout(bp_dir, {
            **_layout("Worker 12", row=12, state="working", task_queue=[str(tick)],
                      last_trigger_time=tick, retry_attempt=tick),
            "workspace_revision": tick,
            "_formula_trigger_outbox": [{"id": str(tick)}],
        })
    assert layout_store.valid_snapshots(bp_dir) == versions
    assert (history.stat().st_mode & 0o777) == 0o700
    assert all(((history / version).stat().st_mode & 0o777) == 0o600 for version in versions)


def test_backup_failure_leaves_live_layout_and_config_intact(tmp_path, monkeypatch):
    bp_dir = _project(tmp_path)
    layout_store.write_layout(bp_dir, _layout("Before"))
    live = bp_dir / "layout.json"
    before = live.read_bytes()

    def fail(*args, **kwargs):
        raise PermissionError("backup directory is read-only")

    monkeypatch.setattr(layout_store, "_checkpoint", fail)
    with pytest.raises(layout_store.LayoutError, match="backup could not be saved"):
        layout_store.write_layout(bp_dir, _layout("After"))
    assert live.read_bytes() == before
    layout_store.write_layout(bp_dir, _layout("Before", state="working"))
    assert layout_store.read_layout(bp_dir)["slots"][0]["state"] == "working"


@pytest.mark.parametrize("content", [b"{", b'{"slots":{}}', b'{"slots":[7]}', b"\xff", None])
def test_corrupt_and_missing_layouts_cannot_be_overwritten(tmp_path, content):
    bp_dir = _project(tmp_path)
    live = bp_dir / "layout.json"
    if content is None:
        live.unlink()
    else:
        live.write_bytes(content)
    with pytest.raises(layout_store.LayoutRecoveryRequired):
        layout_store.write_layout(bp_dir, _layout("Replacement"))
    init_workspace(str(bp_dir.parent))
    assert (live.read_bytes() if live.exists() else None) == content
    assert layout_store.valid_snapshots(bp_dir) == []


def test_bad_project_is_isolated_from_healthy_project(tmp_path):
    damaged = _project(tmp_path, "damaged")
    healthy = _project(tmp_path, "healthy")
    global_dir = str(tmp_path / "global")
    manager = WorkspaceManager(global_dir=global_dir)
    damaged_id = manager.register_project(str(damaged.parent))
    healthy_id = manager.register_project(str(healthy.parent))
    (damaged / "layout.json").unlink()
    app = create_app(str(damaged.parent), no_browser=True, global_dir=global_dir)
    client = socketio.test_client(app)
    try:
        assert client.is_connected()
        assert app.config["manager"].get(damaged_id).scheduler is None
        assert app.config["manager"].get(healthy_id).scheduler is not None
        initial = next(event["args"][0] for event in client.get_received() if event["name"] == "state:init")
        assert initial["workspaceId"] == damaged_id
        assert "Layout recovery required" in initial["layoutRecovery"]
        client.emit("worker:remove", {"workspaceId": damaged_id, "slot": 0})
        assert any(event["name"] == "layout:recovery-required" for event in client.get_received())
        assert not (damaged / "layout.json").exists()
        client.emit("project:join", {"workspaceId": healthy_id})
        state = next(event["args"][0] for event in client.get_received() if event["name"] == "state:init")
        assert state["workspaceId"] == healthy_id and state["layoutRecovery"] is None
        client.emit("task:create", {"workspaceId": healthy_id, "title": "Still available"})
        assert any(event["name"] == "task:created" for event in client.get_received())
    finally:
        client.disconnect()
        app.config["manager"].get(healthy_id).scheduler.stop()


def test_offline_cli_preserves_raw_bytes_rebuilds_queues_and_keeps_pause(tmp_path, monkeypatch):
    bp_dir = _project(tmp_path)
    old = _layout("Original", state="retrying", retry_at="stale", task_queue=["wrong"],
                  start_when_bullpen_starts=True, type="service")
    old["_formula_trigger_outbox"] = [{"id": "stale"}]
    layout_store.write_layout(bp_dir, old)
    layout_store.write_layout(bp_dir, _layout("Replacement"))
    (bp_dir / "tasks" / "assigned.md").write_text(
        "---\ntitle: Assigned\nstatus: assigned\nassigned_to: 0\n---\nTicket body\n"
    )
    live = bp_dir / "layout.json"
    live.write_bytes(b"\xffbroken")
    listed = _cli(bp_dir, "list")
    assert listed.returncode == 0, listed.stderr
    version = json.loads(listed.stdout)["snapshots"][0]
    preview = _cli(bp_dir, "preview", version)
    assert preview.returncode == 0, preview.stderr
    report = json.loads(preview.stdout)
    assert not report["live_layout_readable"]
    assert report["affected_assignments"][0]["restored_worker"]["name"] == "Original"
    assert _cli(bp_dir, "restore", version).returncode != 0
    manager = WorkspaceManager()
    workspace_id = manager.register_project(str(bp_dir.parent))
    refused = _cli(bp_dir, "restore", version, "--yes")
    assert refused.returncode == 1 and "Stop Bullpen" in refused.stderr
    manager.remove_project(workspace_id)
    restored = _cli(bp_dir, "restore", version, "--yes")
    assert restored.returncode == 0, restored.stderr
    report = json.loads(restored.stdout)
    assert Path(report["preserved_layout"]).read_bytes() == b"\xffbroken"
    assert report["project_paused"] is True
    assert "_formula_trigger_outbox" not in layout_store.read_layout(bp_dir)

    starts = []
    monkeypatch.setattr(service_worker.ServiceWorkerController, "start", lambda self: starts.append(self.slot_index))
    app = create_app(str(bp_dir.parent), no_browser=True)
    ws = app.config["manager"].all_workspaces()[0]
    client = socketio.test_client(app)
    try:
        layout = layout_store.read_layout(bp_dir)
        assert layout["slots"][0]["task_queue"] == ["assigned"]
        assert layout["slots"][0]["state"] == "idle"
        assert "retry_at" not in layout["slots"][0]
        assert layout_store.recovery_paused(bp_dir)
        assert starts == []
        assert service_worker.start_service(ws.bp_dir, ws.id, 0) is False
        client.emit("workers:resume_all_automation", {})
        assert starts == [] and layout_store.recovery_paused(bp_dir)
        client.emit("workers:resume_automation", {"workspaceId": ws.id})
        assert starts == [0] and not layout_store.recovery_paused(bp_dir)
    finally:
        client.disconnect()
        ws.scheduler.stop()


def test_history_excluded_from_both_exports(tmp_path):
    bp_dir = _project(tmp_path)
    manager = WorkspaceManager()
    ws = manager.get(manager.register_project(str(bp_dir.parent)))
    layout_store.write_layout(bp_dir, _layout("Private"))
    assert f"/{layout_store.BACKUP_DIR}/" in (bp_dir / ".gitignore").read_text().splitlines()
    for archive in (export_workspace_zip_bytes(ws), export_all_zip_bytes(manager)):
        with zipfile.ZipFile(archive) as zip_file:
            assert not any(layout_store.BACKUP_DIR in name for name in zip_file.namelist())
            assert any(name.endswith("/layout.json") for name in zip_file.namelist())


def test_startup_journal_defers_corruption_and_preserves_explicit_restore(tmp_path):
    bp_dir = _project(tmp_path)
    live = bp_dir / "layout.json"
    layout_store.write_layout(bp_dir, _layout("History"))
    layout_store.write_layout(bp_dir, _layout("Current"))
    journal = begin_operation(str(bp_dir), kind="transfer", restore_files=[
        {"path": str(live), "content": _layout("Journal")},
    ])
    live.write_bytes(b"broken")
    assert recover_pending_operations([str(bp_dir)]) == []
    assert os.path.exists(journal)
    assert live.read_bytes() == b"broken"
    layout_store.restore_layout(bp_dir, layout_store.valid_snapshots(bp_dir)[0])
    assert recover_pending_operations([str(bp_dir)]) == [journal]
    assert layout_store.read_layout(bp_dir)["slots"][0]["name"] == "History"
