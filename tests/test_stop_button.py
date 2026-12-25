"""Regression tests for worker/chat Stop behaviour.

Covers: Stop never targets another slot or workspace, group Stop only touches
running members, a human Stop holds the ticket until Run, Stop during agent
start-up cancels the launch, slot validation, and chat Stop escalation.
"""

import copy
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

import pytest

import server.workers as workers_mod
from server import service_worker as service_worker_mod
from server.agents import register_adapter
from server.app import create_app, socketio
from server.init import init_workspace
from server.persistence import read_json, write_json
from server.tasks import create_task, read_task, update_task
from server.workers import (
    STOP_HOLD_FIELD,
    _load_layout,
    _on_agent_error,
    _processes,
    assign_task,
    drain_runnable_queues,
    start_worker,
    stop_line_workers,
    stop_worker,
    worker_start_blocked,
)
from tests.conftest import MockAdapter


class FakeProc:
    def __init__(self):
        self.pid = -1

    def poll(self):
        return None


def _base_worker(**overrides):
    worker = {
        "row": 0, "col": 0,
        "profile": "test",
        "name": "Worker",
        "agent": "mock",
        "model": "mock-model",
        "activation": "manual",
        "disposition": "review",
        "watch_column": None,
        "expertise_prompt": "You are a test worker.",
        "max_retries": 1,
        "task_queue": [],
        "state": "idle",
    }
    worker.update(overrides)
    return worker


@pytest.fixture
def bp_dir(tmp_workspace):
    bp = init_workspace(tmp_workspace)
    register_adapter("mock", MockAdapter(output="Mock agent output"))
    layout = read_json(os.path.join(bp, "layout.json"))
    layout["slots"] = [
        _base_worker(name="Idle"),
        _base_worker(name="Busy", col=1),
    ]
    write_json(os.path.join(bp, "layout.json"), layout)
    yield bp
    for key in [k for k in _processes if k[1] in (0, 1, 5)]:
        _processes.pop(key, None)


@pytest.fixture
def shutdowns(monkeypatch):
    calls = []
    monkeypatch.setattr(workers_mod, "_request_process_shutdown", lambda proc: calls.append(proc))
    return calls


def _make_busy(bp_dir, slot, ws_id, run_id):
    task = create_task(bp_dir, f"Busy on {slot}")
    assign_task(bp_dir, slot, task["id"])
    update_task(bp_dir, task["id"], {"status": "in_progress"})
    layout = _load_layout(bp_dir)
    layout["slots"][slot]["state"] = "working"
    write_json(os.path.join(bp_dir, "layout.json"), layout)
    proc = FakeProc()
    _processes[(ws_id, slot)] = {
        "proc": proc, "buffer": [], "buffer_size": 0,
        "task_id": task["id"], "run_id": run_id,
    }
    return task, proc


# --- #1 / #2: Stop never kills another slot's or workspace's process ---------

def test_stop_idle_worker_leaves_other_slot_running(bp_dir, shutdowns):
    task, proc = _make_busy(bp_dir, 1, "ws", "victim-run")

    assert stop_worker(bp_dir, 0, ws_id="ws") is False

    assert shutdowns == []
    assert ("ws", 1) in _processes
    # The other worker's real completion is still processed normally.
    assert not workers_mod._run_is_cancelled("victim-run")
    layout = _load_layout(bp_dir)
    assert layout["slots"][1]["state"] == "working"
    assert read_task(bp_dir, task["id"])["status"] == "in_progress"


def test_stop_never_reaches_into_other_workspace(bp_dir, shutdowns):
    other = FakeProc()
    _processes[("OTHER-WS", 0)] = {"proc": other, "buffer": [], "buffer_size": 0, "task_id": "x", "run_id": "other"}
    layout = _load_layout(bp_dir)
    layout["slots"][0]["state"] = "working"
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    stop_worker(bp_dir, 0, ws_id="ws")

    assert shutdowns == []
    assert ("OTHER-WS", 0) in _processes
    _processes.pop(("OTHER-WS", 0), None)


def test_stop_working_worker_kills_only_its_own_process(bp_dir, shutdowns):
    _task1, proc1 = _make_busy(bp_dir, 1, "ws", "run-1")
    _task0, proc0 = _make_busy(bp_dir, 0, "ws", "run-0")

    assert stop_worker(bp_dir, 0, ws_id="ws") is True

    assert shutdowns == [proc0]
    assert ("ws", 1) in _processes


def test_stop_finds_legacy_none_workspace_entry_for_same_slot(bp_dir, shutdowns):
    _task, proc = _make_busy(bp_dir, 0, None, "legacy-run")

    assert stop_worker(bp_dir, 0, ws_id="real-ws") is True

    assert shutdowns == [proc]


# --- #3: group Stop / services ---------------------------------------------

def test_stop_worker_ignores_service_slots(bp_dir, shutdowns):
    layout = _load_layout(bp_dir)
    layout["slots"][0] = _base_worker(name="Svc", type="service", state="idle", task_queue=["order-1"])
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    assert stop_worker(bp_dir, 0, ws_id="ws") is False
    assert _load_layout(bp_dir)["slots"][0]["task_queue"] == ["order-1"]


# --- #4: Stop holds the ticket until an explicit Run -------------------------

def test_stop_holds_auto_worker_until_run(bp_dir, shutdowns, monkeypatch):
    task, _proc = _make_busy(bp_dir, 0, "ws", "run-hold")
    # Switch to auto-start only after the ticket is queued, so assign_task
    # does not kick off a real run.
    layout = _load_layout(bp_dir)
    layout["slots"][0]["activation"] = "on_queue"
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    stop_worker(bp_dir, 0, ws_id="ws")

    worker = _load_layout(bp_dir)["slots"][0]
    assert worker[STOP_HOLD_FIELD] == task["id"]
    assert worker_start_blocked(bp_dir, worker) == (True, "stopped")

    started = []
    monkeypatch.setattr(workers_mod, "_defer_start_worker", lambda *a, **k: started.append(a[1]))
    drain_runnable_queues(bp_dir)
    # drain only filters on state/activation; the deferred start re-checks
    # worker_start_blocked, so assert the real gate on start_worker too.
    start_worker(bp_dir, 0, ws_id="ws")
    assert _load_layout(bp_dir)["slots"][0]["state"] == "idle"
    assert read_task(bp_dir, task["id"])["status"] == "assigned"

    assert workers_mod.clear_stop_hold(bp_dir, 0) is True
    assert worker_start_blocked(bp_dir, _load_layout(bp_dir)["slots"][0]) == (False, None)



def test_stop_hold_only_applies_while_stopped_ticket_is_queue_head(bp_dir, shutdowns):
    task, _proc = _make_busy(bp_dir, 0, "ws", "run-head")
    stop_worker(bp_dir, 0, ws_id="ws")
    other = create_task(bp_dir, "Other")
    layout = _load_layout(bp_dir)
    layout["slots"][0]["task_queue"] = [other["id"], task["id"]]
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    assert worker_start_blocked(bp_dir, _load_layout(bp_dir)["slots"][0]) == (False, None)


def test_stop_line_does_not_set_hold(bp_dir, shutdowns):
    _make_busy(bp_dir, 0, "ws", "run-line")

    assert stop_line_workers(bp_dir, ws_id="ws") == 1

    assert STOP_HOLD_FIELD not in _load_layout(bp_dir)["slots"][0]


# --- #5: Stop during agent start-up ------------------------------------------

class _GatedEnvAdapter(MockAdapter):
    def __init__(self, gate, entered, **kw):
        super().__init__(**kw)
        self.gate = gate
        self.entered = entered

    def prepare_env(self, workspace, bp_dir=None, task_id=None):
        self.entered.set()
        self.gate.wait(10)
        return dict(os.environ)


def _wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_stop_before_launch_cancels_agent(bp_dir, monkeypatch):
    gate, entered = threading.Event(), threading.Event()
    register_adapter("mock", _GatedEnvAdapter(gate, entered, output="should not run"))
    launched = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(workers_mod.subprocess, "Popen", lambda *a, **k: launched.append(a) or real_popen(*a, **k))
    task = create_task(bp_dir, "Race")
    assign_task(bp_dir, 0, task["id"])

    start_worker(bp_dir, 0, ws_id="ws")
    assert entered.wait(5)
    assert (_processes.get(("ws", 0)) or {}).get("pending_launch") is True
    assert stop_worker(bp_dir, 0, ws_id="ws") is True
    gate.set()

    assert _wait_until(lambda: ("ws", 0) not in _processes)
    time.sleep(0.2)
    assert launched == []
    updated = read_task(bp_dir, task["id"])
    assert updated["status"] == "assigned"
    assert "should not run" not in updated.get("body", "")
    assert _load_layout(bp_dir)["slots"][0]["state"] == "idle"
    assert not workers_mod._run_is_cancelled(None)


def test_stop_between_launch_and_registration_kills_process(bp_dir, monkeypatch):
    """Stop lands after Popen but before the runner records the process."""
    register_adapter("mock", MockAdapter())
    task = create_task(bp_dir, "Late race")
    assign_task(bp_dir, 0, task["id"])
    spawned = []
    real_popen = subprocess.Popen

    def popen_then_stop(*args, **kwargs):
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        spawned.append(proc)
        stop_worker(bp_dir, 0, ws_id="ws")
        return proc

    monkeypatch.setattr(workers_mod.subprocess, "Popen", popen_then_stop)

    start_worker(bp_dir, 0, ws_id="ws")

    assert _wait_until(lambda: spawned and spawned[0].poll() is not None, timeout=10)
    assert _wait_until(lambda: ("ws", 0) not in _processes)
    assert read_task(bp_dir, task["id"])["status"] == "assigned"
    assert _load_layout(bp_dir)["slots"][0]["state"] == "idle"


def test_completed_run_releases_reservation(bp_dir):
    task = create_task(bp_dir, "Normal")
    assign_task(bp_dir, 0, task["id"])

    start_worker(bp_dir, 0, ws_id="ws")

    assert _wait_until(lambda: read_task(bp_dir, task["id"])["status"] == "review")
    assert _wait_until(lambda: ("ws", 0) not in _processes)


# --- #6: slot validation -----------------------------------------------------

@pytest.mark.parametrize("bad_slot", [-1, 99, "0", True, None])
def test_stop_worker_rejects_invalid_slots(bp_dir, shutdowns, bad_slot):
    layout = _load_layout(bp_dir)
    layout["slots"][1]["state"] = "working"
    write_json(os.path.join(bp_dir, "layout.json"), layout)

    assert stop_worker(bp_dir, bad_slot, ws_id="ws") is False
    assert _load_layout(bp_dir)["slots"][1]["state"] == "working"


@pytest.fixture
def client():
    with tempfile.TemporaryDirectory(prefix="bullpen_test_") as ws:
        app = create_app(ws, no_browser=True)
        c = socketio.test_client(app)
        c.get_received()
        yield c, app
        c.disconnect()


def _errors(c):
    return [e["args"][0]["message"] for e in c.get_received() if e["name"] == "error"]


def _add_worker(c, slot):
    c.emit("worker:add", {"slot": slot, "type": "ai", "fields": {"name": "Feature Architect"}})
    c.get_received()


@pytest.mark.parametrize("event", ["worker:stop", "worker:start"])
@pytest.mark.parametrize("bad_slot", [-1, "abc", 500])
def test_socket_stop_and_start_validate_slot(client, event, bad_slot):
    c, app = client
    _add_worker(c, 0)
    bp = app.config["bp_dir"]
    layout = read_json(os.path.join(bp, "layout.json"))
    layout["slots"][0]["state"] = "working"
    write_json(os.path.join(bp, "layout.json"), layout)

    c.emit(event, {"slot": bad_slot})

    assert _errors(c), f"{event} accepted slot {bad_slot!r}"
    assert read_json(os.path.join(bp, "layout.json"))["slots"][0]["state"] == "working"


def test_socket_stop_many_skips_idle_and_routes_services(client, monkeypatch):
    c, app = client
    bp = app.config["bp_dir"]
    _add_worker(c, 0)
    _add_worker(c, 1)
    layout = read_json(os.path.join(bp, "layout.json"))
    service = copy.deepcopy(layout["slots"][1])
    service.update({"type": "service", "name": "Svc", "col": 2})
    layout["slots"].append(service)
    write_json(os.path.join(bp, "layout.json"), layout)

    stopped_workers, stopped_services = [], []
    real_stop = workers_mod.stop_worker
    monkeypatch.setattr(workers_mod, "stop_worker",
                        lambda bp_dir, slot, *a, **k: stopped_workers.append(slot) or real_stop(bp_dir, slot, *a, **k))
    monkeypatch.setattr(service_worker_mod, "stop_service",
                        lambda bp_dir, ws_id, slot, socketio=None: stopped_services.append(slot))
    other = FakeProc()
    _processes[("elsewhere", 7)] = {"proc": other, "buffer": [], "buffer_size": 0, "task_id": "t", "run_id": "r"}
    shut = []
    monkeypatch.setattr(workers_mod, "_request_process_shutdown", lambda proc: shut.append(proc))

    c.emit("worker:stop_many", {"slots": [0, 1, 2]})

    assert stopped_services == [2]
    assert 2 not in stopped_workers
    assert shut == []
    assert ("elsewhere", 7) in _processes
    _processes.pop(("elsewhere", 7), None)


def test_socket_worker_start_clears_stop_hold(client):
    c, app = client
    bp = app.config["bp_dir"]
    _add_worker(c, 0)
    task = create_task(bp, "Held")
    layout = read_json(os.path.join(bp, "layout.json"))
    layout["slots"][0]["task_queue"] = [task["id"]]
    layout["slots"][0][STOP_HOLD_FIELD] = task["id"]
    layout["slots"][0]["agent"] = "mock"
    write_json(os.path.join(bp, "layout.json"), layout)
    update_task(bp, task["id"], {"status": "assigned", "assigned_to": "0"})
    register_adapter("mock", MockAdapter())

    c.emit("worker:start", {"slot": 0})

    assert STOP_HOLD_FIELD not in read_json(os.path.join(bp, "layout.json"))["slots"][0]
    assert _wait_until(lambda: read_task(bp, task["id"])["status"] == "review")


# --- #7: chat Stop escalates to SIGKILL --------------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_chat_stop_force_kills_agent_that_ignores_sigterm(client):
    c, app = client
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import signal,time,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        proc.stdout.readline()
        ws_id = app.config["startup_workspace_id"]
        chat_processes = _chat_processes(app)
        chat_processes[(ws_id, "sess-1")] = proc

        c.emit("chat:stop", {"sessionId": "sess-1", "workspaceId": ws_id})

        assert _wait_until(lambda: proc.poll() is not None, timeout=12), "chat:stop did not escalate to SIGKILL"
        assert proc.returncode == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
        _chat_processes(app).pop((ws_id, "sess-1"), None)


def test_chat_stop_does_not_search_other_workspaces(client):
    c, app = client
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    chat_processes = _chat_processes(app)
    chat_processes[("some-other-ws", "sess-x")] = proc
    try:
        c.emit("chat:stop", {"sessionId": "sess-x"})
        time.sleep(0.5)
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()
        chat_processes.pop(("some-other-ws", "sess-x"), None)


def _chat_processes(app):
    """Reach the closure-held chat process table via the chat:stop handler."""
    handler = socketio.server.handlers["/"]["chat:stop"]
    fn = getattr(handler, "__wrapped__", handler)
    cells = dict(zip(fn.__code__.co_freevars, fn.__closure__ or ()))
    return cells["_chat_processes"].cell_contents
