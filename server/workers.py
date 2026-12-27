"""Worker state machine, queue management, agent execution."""

import ast
import collections
import json
import logging
import os
import random
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass

from server.layout_store import read_layout, write_layout, LayoutRecoveryRequired, RECOVERY_PAUSE, recovery_paused
from server.agents import get_adapter
from server.display_text import normalize_display_text
from server.init import DEFAULT_AGENT_TIMEOUT_SECONDS
from server.locks import write_lock as _write_lock
from server.persistence import read_json, write_json, atomic_write
from server.usage import (
    ACTIVE_TASK_TIME_FIELD,
    DelegationCounter,
    build_usage_entry,
    build_task_time_update,
    build_usage_update,
    elapsed_task_time_ms,
    extract_stream_usage_event,
    merge_usage_dicts,
    merge_usage_max,
    usage_to_legacy_tokens,
)
from server import tasks as task_mod
from server import worktrees as worktree_mod
from server.model_aliases import normalize_model
from server.prompt_hardening import (
    TRUST_MODE_UNTRUSTED,
    harden_agent_argv,
    normalize_trust_mode,
    render_untrusted_text_block,
    render_worker_trust_instructions,
)
from server.templates import render_context_value_template, render_value_template
from server.worker_types import get_worker_type, normalize_layout
from server.layout_runtime import bump_layout_revision
from server.validation import VALID_PRIORITIES, MAX_TAGS, MAX_TAG_LEN, MAX_TITLE, MAX_DESCRIPTION

MAX_HANDOFF_DEPTH = 0
NOTIFICATION_DELIVERY_TIMEOUT_SECONDS = 120
SHELL_WORKER_EXIT_BLOCKED = 78
SHELL_OUTPUT_ARTIFACT_LIMIT = 1_048_576
TASK_BODY_LIMIT = 1_048_576
SHELL_OUTPUT_EXCERPT_BYTES = 65_536
SHELL_WORKER_RUN_RETENTION_PER_TASK = 100
SHELL_SECRET_ENV_MARKERS = (
    "TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL", "PASSPHRASE",
)


def _normalize_handoff_depth_limit(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def configure_handoff_depth_limit(max_depth):
    """Set the process-wide handoff depth limit. Zero disables enforcement."""
    global MAX_HANDOFF_DEPTH
    MAX_HANDOFF_DEPTH = _normalize_handoff_depth_limit(max_depth)
    return MAX_HANDOFF_DEPTH


def _handoff_depth_limit_reached(depth):
    """Return True when handoff depth should be blocked."""
    return MAX_HANDOFF_DEPTH > 0 and depth >= MAX_HANDOFF_DEPTH


def _handoff_depth_block_message():
    return f"\n\n**Handoff chain exceeded max depth ({MAX_HANDOFF_DEPTH}).** Task moved to blocked.\n"


def _normalize_worker_name(name):
    """Normalize a worker name for case- and whitespace-insensitive matching."""
    return (name or "").strip().casefold()


def _worker_accepts_ticket(worker):
    if not worker:
        return False
    return get_worker_type(worker.get("type", "ai")).runnable()


def _worker_ticket_target_error(worker):
    label = worker.get("name") or worker.get("type") or "worker"
    worker_type = get_worker_type(worker.get("type", "ai"))
    return f"{label} is a {worker_type.type_id} worker and cannot accept tickets"


def _clear_worker_retry_state(worker):
    """Remove transient retry/backoff fields from a worker layout entry."""
    if not worker:
        return
    for key in ("retry_at", "retry_delay_seconds", "retry_attempt", "retry_max", "retry_error"):
        worker.pop(key, None)


def _mark_worker_idle(worker):
    """Clear runtime state for a worker that is no longer actively running."""
    if not worker:
        return
    worker["state"] = "idle"
    worker.pop("started_at", None)
    _clear_worker_retry_state(worker)


def _set_worker_retry_state(worker, *, retry_delay, retry_attempt, retry_max, error_msg):
    """Store live retry/backoff state on the worker layout entry."""
    retry_at = time.time() + max(0, int(retry_delay))
    worker["state"] = "retrying"
    worker.pop("started_at", None)
    worker["retry_at"] = _iso_at_epoch(retry_at)
    worker["retry_delay_seconds"] = max(0, int(retry_delay))
    worker["retry_attempt"] = max(1, int(retry_attempt))
    worker["retry_max"] = max(1, int(retry_max))
    worker["retry_error"] = _history_detail_single_line(error_msg)


def _terminate_proc(proc, *, force=False):
    """Terminate a subprocess, killing the full process tree where possible."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
        )
    else:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL if force else signal.SIGTERM)
            else:
                (proc.kill if force else proc.terminate)()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                (proc.kill if force else proc.terminate)()
            except OSError:
                pass


def _stop_proc_with_timeout(proc, *, graceful_timeout=5, force_timeout=5):
    """Best-effort subprocess shutdown that never waits forever."""
    if proc is None or proc.poll() is not None:
        return True
    _terminate_proc(proc)
    try:
        proc.wait(timeout=graceful_timeout)
        return True
    except subprocess.TimeoutExpired:
        _terminate_proc(proc, force=True)
        try:
            proc.wait(timeout=force_timeout)
            return True
        except subprocess.TimeoutExpired:
            return proc.poll() is not None


# Worker layout field: task id a human stopped; auto-starts skip it until Run.
STOP_HOLD_FIELD = "stop_hold_task_id"

# Active subprocesses keyed by (workspace_id, slot_index)
_processes = {}
_process_lock = threading.Lock()
_cancelled_runs = set()
_deferred_start_threads = set()
_deferred_start_lock = threading.Lock()


def _request_process_shutdown(proc):
    """Stop a subprocess in the background so UI actions can return immediately."""
    if proc is None or proc.poll() is not None:
        return

    def _shutdown():
        _stop_proc_with_timeout(proc)

    threading.Thread(target=_shutdown, daemon=True).start()


def _request_process_shutdown_and_cleanup(bp_dir, entry):
    """Stop a subprocess and best-effort remove its worktree if it had one."""
    if not entry:
        return

    record_cancellation = entry.get("record_cancellation")
    if record_cancellation:
        try:
            record_cancellation()
        except Exception:
            logging.exception("Could not record cancelled worker pass")

    proc = entry.get("proc")
    uses_worktree = bool(entry.get("uses_worktree"))
    task_id = entry.get("task_id")
    worktree_path = entry.get("worktree_path")

    if not uses_worktree:
        _request_process_shutdown(proc)
        return

    def _shutdown():
        _stop_proc_with_timeout(proc)
        if not uses_worktree or not task_id:
            return
        try:
            workspace = os.path.dirname(bp_dir)
            worktree_mod.remove_worktree(
                workspace,
                bp_dir,
                task_id,
                worktree_dir=worktree_path,
            )
        except Exception:
            # Explicit stop/yank cleanup is best-effort; startup reconcile is the backstop.
            pass

    threading.Thread(target=_shutdown, daemon=True).start()


def _detach_process_entry(ws_id, slot_index=None, *, task_id=None):
    """Remove a tracked process entry and mark that specific run cancelled."""
    with _process_lock:
        target_key = None
        target_entry = None

        if slot_index is not None:
            entry = _processes.get((ws_id, slot_index))
            if entry and (task_id is None or entry.get("task_id") == task_id):
                target_key = (ws_id, slot_index)
                target_entry = entry

        if target_entry is None:
            for key, entry in list(_processes.items()):
                proc_ws_id, proc_slot = key
                if ws_id is not None and proc_ws_id != ws_id:
                    continue
                if slot_index is not None and proc_slot != slot_index:
                    continue
                if task_id is not None and entry.get("task_id") != task_id:
                    continue
                target_key = key
                target_entry = entry
                break

        if target_key is not None:
            _processes.pop(target_key, None)
        if target_entry and target_entry.get("run_id"):
            _cancelled_runs.add(target_entry["run_id"])
        return target_entry


def _consume_cancelled_run(run_id):
    """Return True exactly once for runs a human explicitly stopped/yanked."""
    if not run_id:
        return False
    with _process_lock:
        if run_id not in _cancelled_runs:
            return False
        _cancelled_runs.remove(run_id)
        return True


class RunCancelled(Exception):
    """A human stopped or yanked this run before its subprocess launched."""


def _run_is_cancelled(run_id):
    """Non-consuming check for runs a human explicitly stopped/yanked."""
    if not run_id:
        return False
    with _process_lock:
        return run_id in _cancelled_runs


def _new_run_id():
    return f"{_timestamp_id()}-{uuid.uuid4().hex[:8]}"


def _reserve_run(ws_id, slot_index, task_id):
    """Track a run before its subprocess exists so Stop can cancel it.

    Without this, a Stop that lands between `_commit_run_start` and the
    subprocess launch finds nothing to cancel and the agent runs anyway.
    """
    run_id = _new_run_id()
    with _process_lock:
        _processes[(ws_id, slot_index)] = {
            "proc": None,
            "buffer": [],
            "buffer_size": 0,
            "task_id": task_id,
            "run_id": run_id,
            "pending_launch": True,
        }
    return run_id


def _release_reserved_run(ws_id, slot_index, run_id):
    """Drop a reservation for a run that will never launch."""
    if not run_id:
        return
    with _process_lock:
        entry = _processes.get((ws_id, slot_index))
        if entry and entry.get("run_id") == run_id:
            _processes.pop((ws_id, slot_index), None)
        _cancelled_runs.discard(run_id)


def _detach_slot_process_entry(ws_id, slot_index, *, task_id=None):
    """Detach the run tracked for exactly this slot, never another slot's.

    Checks the exact (ws_id, slot) key, then the legacy (None, slot) key used
    when a run was registered without a workspace id.  When ``task_id`` is
    given the entry must be running that task.
    """
    keys = [(ws_id, slot_index)]
    if ws_id is not None:
        keys.append((None, slot_index))
    with _process_lock:
        for key in keys:
            entry = _processes.get(key)
            if not entry:
                continue
            if task_id is not None and entry.get("task_id") != task_id:
                continue
            _processes.pop(key, None)
            if entry.get("run_id"):
                _cancelled_runs.add(entry["run_id"])
            return entry
    return None


def _has_slot_process_entry(ws_id, slot_index):
    with _process_lock:
        if (ws_id, slot_index) in _processes:
            return True
        return ws_id is not None and (None, slot_index) in _processes


def _ws_emit(socketio, event, payload, ws_id=None, *, bp_dir=None):
    """Emit a socket event with workspaceId attached, scoped to workspace room."""
    if event == "layout:updated" and isinstance(payload, dict) and "_formula_trigger_outbox" in payload:
        payload = dict(payload)
        payload.pop("_formula_trigger_outbox", None)
    if ws_id and isinstance(payload, dict):
        payload["workspaceId"] = ws_id
    socketio.emit(event, payload, to=ws_id)
    if event == "layout:updated" and bp_dir and ws_id:
        # Layout payloads contain only persisted worker state. Re-apply the
        # in-memory Service worker state after replacing client-side slots so
        # unrelated worker lifecycle updates cannot make a running service
        # appear stopped.
        from server import service_worker as service_worker_mod

        service_worker_mod.emit_workspace_states(
            bp_dir,
            ws_id,
            socketio=socketio,
        )


def _finalize_task_time(bp_dir, task_id):
    """Persist elapsed active time for the current run and clear live state."""
    task = task_mod.read_task(bp_dir, task_id)
    if not task:
        return None
    started_at = task.get(ACTIVE_TASK_TIME_FIELD)
    if not started_at:
        return task
    update = build_task_time_update(
        task,
        elapsed_task_time_ms(started_at),
        active_started_at="",
    )
    return task_mod.update_task(bp_dir, task_id, update)


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_at_epoch(epoch_seconds):
    return datetime.fromtimestamp(epoch_seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timestamp_id():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _persist_git_metadata(bp_dir, task_id, *, branch_name=None, commit_hash=None, pr_url=None):
    """Write durable Git outputs back to the ticket when present."""
    fields = {}
    if branch_name:
        fields["branch_name"] = branch_name
    if commit_hash:
        fields["commit_hash"] = commit_hash
    if pr_url:
        fields["pr_url"] = pr_url
    if fields:
        task_mod.update_task(bp_dir, task_id, fields)


def _cleanup_run_worktree(bp_dir, task_id, worktree_info):
    """Remove the ephemeral worktree for a run."""
    if not worktree_info:
        return
    workspace = os.path.dirname(bp_dir)
    worktree_mod.remove_worktree(
        workspace,
        bp_dir,
        task_id,
        worktree_dir=worktree_info.get("path"),
    )


def _worker_trust_mode(worker):
    return normalize_trust_mode((worker or {}).get("trust_mode"))


def _auto_actions_allowed(worker):
    return _worker_trust_mode(worker) != TRUST_MODE_UNTRUSTED


def _history_detail_single_line(value):
    """Flatten multiline text so inline frontmatter objects stay parseable."""
    return " ".join(str(value or "").splitlines()).strip()


def _normalize_history_rows(raw_history):
    """Return a list of dict rows even when legacy/broken entries exist."""
    if not isinstance(raw_history, list):
        return []
    normalized = []
    for row in raw_history:
        if isinstance(row, dict):
            normalized.append(row)
        elif row not in (None, ""):
            normalized.append({
                "event": "legacy",
                "detail": _history_detail_single_line(row),
            })
    return normalized


def _shell_workers_enabled(bp_dir):
    env_value = os.environ.get("BULLPEN_ENABLE_SHELL_WORKERS")
    if env_value is not None:
        return env_value.strip().lower() not in ("0", "false", "no", "off")
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        return True
    features = config.get("features") if isinstance(config.get("features"), dict) else {}
    return features.get("shell_workers_enabled", True) is not False


def worker_automation_paused(bp_dir):
    """Return True when workspace ticket-processing automation is paused."""
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        return False
    return bool(config.get("worker_automation_paused") or config.get(RECOVERY_PAUSE))


def _worker_obeys_automation_pause(worker):
    """Return True for workers governed by workspace automation pause."""
    return str((worker or {}).get("type") or "ai") in {"ai", "shell", "marker", "notification"}


def worker_start_blocked(bp_dir, worker):
    """Return (blocked, reason) for worker execution start gates."""
    if not worker:
        return True, "worker missing"
    if worker.get("paused"):
        return True, "worker paused"
    held_task_id = worker.get(STOP_HOLD_FIELD)
    if held_task_id:
        queue = worker.get("task_queue") or []
        if queue and queue[0] == held_task_id:
            return True, "stopped"
    if worker_automation_paused(bp_dir) and (
        _worker_obeys_automation_pause(worker) or recovery_paused(bp_dir)
    ):
        return True, "automation paused"
    return False, None


def _load_layout(bp_dir):
    layout = read_layout(bp_dir)
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        config = {}
    normalized = normalize_layout(layout, config=config)
    raw_slots = layout.get("slots", []) if isinstance(layout, dict) else []
    if raw_slots and all(slot is None for slot in raw_slots):
        normalized["slots"] = [None for _ in raw_slots]
    return normalized


def _save_layout(bp_dir, layout):
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        config = {}
    normalized = normalize_layout(layout, config=config)
    bump_layout_revision(normalized)
    layout.clear()
    layout.update(normalized)
    write_layout(bp_dir, layout)


def _sort_worker_queue_for_priority(bp_dir, worker, *, preserve_head=False):
    """Keep worker queues ordered by priority while preserving active work."""
    if not worker:
        return
    queue = worker.get("task_queue")
    if not isinstance(queue, list) or len(queue) < 2:
        return
    if preserve_head:
        worker["task_queue"] = queue[:1] + task_mod.sort_task_ids(bp_dir, queue[1:])
    else:
        worker["task_queue"] = task_mod.sort_task_ids(bp_dir, queue)


def check_watch_columns(bp_dir, task_status, socketio=None, ws_id=None, exclude_task_id=None):
    """Check if any on_queue workers are watching the given column and claim tasks.

    Called after any task status change. Scans for idle on_queue workers whose
    watch_column matches task_status, then assigns the highest-priority eldest
    unclaimed task in that column to the least-recently-active matching worker.

    Args:
        bp_dir: Path to .bullpen directory.
        task_status: The column/status that just received a task.
        socketio: Socket.IO instance for emitting updates.
        ws_id: Workspace ID for scoped emits.
        exclude_task_id: Task ID to skip (e.g. when the task was just explicitly
            assigned via another path and shouldn't be double-claimed).
    """
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    if worker_automation_paused(bp_dir):
        return
    slots = layout.get("slots", [])

    # Find eligible watchers: on_queue, watching this column, idle, empty queue,
    # not paused. An on_queue worker that already has a queued task is not
    # available for a fresh claim, even if its state has not yet flipped from
    # idle to working.
    watchers = []
    for i, slot in enumerate(slots):
        if (slot
                and slot.get("activation") == "on_queue"
                and slot.get("watch_column") == task_status
                and slot.get("state") == "idle"
                and not slot.get("task_queue")
                and not slot.get("paused")):
            watchers.append((i, slot))

    if not watchers:
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return

    # Sort by least-recently-active (oldest last_trigger_time first, None = never)
    def _lra_key(item):
        t = item[1].get("last_trigger_time")
        return t if t is not None else 0
    watchers.sort(key=_lra_key)

    # Find unclaimed tasks in the watched column
    from server.tasks import list_tasks
    all_tasks = list_tasks(bp_dir)
    unclaimed = [
        t for t in all_tasks
        if t.get("status") == task_status
        and not t.get("assigned_to")
        and t["id"] != exclude_task_id
    ]
    if not unclaimed:
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return

    # Assign one task per idle watcher, round-robin
    for (slot_idx, _watcher), task in zip(watchers, unclaimed):
        assign_task(bp_dir, slot_idx, task["id"], socketio, ws_id)
    drain_runnable_queues(bp_dir, socketio, ws_id)


def _refill_from_watch_column(bp_dir, slot_index, socketio=None, ws_id=None):
    """When an on_queue worker returns to idle with an empty queue, check its
    watch_column for unclaimed tasks and claim the highest-priority eldest one."""
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    if worker_automation_paused(bp_dir):
        return
    worker = layout["slots"][slot_index]
    if not worker:
        return
    if (worker.get("activation") != "on_queue"
            or worker.get("watch_column") is None
            or worker.get("paused")
            or worker.get("task_queue")):
        return

    from server.tasks import list_tasks
    all_tasks = list_tasks(bp_dir)
    unclaimed = [
        t for t in all_tasks
        if t.get("status") == worker["watch_column"]
        and not t.get("assigned_to")
    ]
    if not unclaimed:
        return

    assign_task(bp_dir, slot_index, unclaimed[0]["id"], socketio, ws_id)
    drain_runnable_queues(bp_dir, socketio, ws_id)


def create_auto_task(bp_dir, slot_index, worker, socketio=None, ws_id=None,
                     trigger_kind="manual", trigger_label=None, scheduled_at=None):
    """Create an ephemeral task for a self-directed worker with no queue.

    ws_id must be propagated so the resulting agent process is registered
    under the caller's workspace key; otherwise yank_from_worker cannot
    find and kill the process when the task is pulled out of in_progress.
    """
    worker_name = worker.get("name", "Worker")
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    label = trigger_label or trigger_kind or "manual"
    title = f"[Auto] {worker_name} - {label} - {timestamp}"
    synthetic_key = f"{slot_index}:{trigger_kind}:{scheduled_at or timestamp}"

    body = (
        f"Worker: {worker_name}\n"
        f"Worker type: {worker.get('type', 'ai')}\n"
        f"Trigger kind: {trigger_kind}\n"
        f"Workspace: {os.path.dirname(bp_dir)}\n"
    )
    if scheduled_at:
        body += f"Scheduled at: {scheduled_at}\n"

    task = task_mod.create_task(
        bp_dir,
        title,
        description=body,
        task_type="chore",
        priority="normal",
        tags=["synthetic", "worker-run", "scheduled" if trigger_kind in ("at_time", "on_interval") else "manual"],
    )
    task = task_mod.update_task(bp_dir, task["id"], {
        "synthetic_run": True,
        "trigger_kind": trigger_kind,
        "synthetic_run_key": synthetic_key,
        **({"scheduled_at": scheduled_at} if scheduled_at else {}),
    })
    if socketio:
        _ws_emit(socketio, "task:created", task, ws_id)
    assign_task(bp_dir, slot_index, task["id"], socketio, ws_id, suppress_auto_start=True)
    return task


def _defer_start_worker(
    bp_dir,
    slot_index,
    socketio=None,
    ws_id=None,
    expected_task_id=None,
    wait_for_start=False,
):
    """Start a worker after the current event path unwinds.

    This avoids re-entering worker startup from inside Socket.IO handlers that
    already hold the shared write lock. The deferred runner re-checks that the
    worker is still idle and still has queued work before starting.
    """
    def _run():
        try:
            time.sleep(0)
            if not os.path.isdir(bp_dir):
                return
            if not os.path.exists(os.path.join(bp_dir, "layout.json")):
                return
            if not os.path.exists(os.path.join(bp_dir, "config.json")):
                return
            try:
                layout = _load_layout(bp_dir)
            except LayoutRecoveryRequired:
                return
            slots = layout.get("slots", [])
            if slot_index >= len(slots):
                return
            worker = slots[slot_index]
            if not worker or worker.get("state") != "idle":
                return
            blocked, _reason = worker_start_blocked(bp_dir, worker)
            if blocked:
                return
            queue = worker.get("task_queue", [])
            if not queue:
                return
            if expected_task_id and expected_task_id not in queue:
                return
            start_worker(bp_dir, slot_index, socketio, ws_id)
        finally:
            with _deferred_start_lock:
                _deferred_start_threads.discard(threading.current_thread())

    thread = threading.Thread(target=_run, daemon=True)
    with _deferred_start_lock:
        _deferred_start_threads.add(thread)
    thread.start()
    if wait_for_start:
        thread.join(timeout=1)


def drain_runnable_queues(bp_dir, socketio=None, ws_id=None):
    """Kick idle auto-start workers that already have queued work."""
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    automation_paused = worker_automation_paused(bp_dir)
    for slot_index, worker in enumerate(layout.get("slots", [])):
        if not worker:
            continue
        if automation_paused and _worker_obeys_automation_pause(worker):
            continue
        if worker.get("state") != "idle" or worker.get("paused"):
            continue
        if worker.get("activation") not in ("on_drop", "on_queue"):
            continue
        queue = worker.get("task_queue", [])
        if not queue:
            continue
        _defer_start_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=queue[0])


def assign_task(
    bp_dir,
    slot_index,
    task_id,
    socketio=None,
    ws_id=None,
    preserve_handoff_depth=False,
    suppress_auto_start=False,
):
    """Add task to worker's queue, update ticket status.

    By default, assignment starts a fresh run chain and resets handoff depth.
    Internal worker-to-worker handoffs should set preserve_handoff_depth=True.
    """
    with _write_lock:
        layout = _load_layout(bp_dir)
        worker = layout["slots"][slot_index]
        if not worker:
            raise ValueError(f"No worker in slot {slot_index}")
        if not _worker_accepts_ticket(worker):
            raise ValueError(_worker_ticket_target_error(worker))
        # Handoffs follow the target worker's normal assignment policy. Auto
        # workers start on assignment; held/manual workers queue until Run.

        # Update task ticket
        updates = {
            "assigned_to": str(slot_index),
            "status": "assigned",
            "worker_requested_status": "",
        }
        if not preserve_handoff_depth:
            updates["handoff_depth"] = 0
        task_mod.update_task(bp_dir, task_id, updates)

        # Add to queue
        if task_id not in worker.get("task_queue", []):
            worker.setdefault("task_queue", []).append(task_id)
        _sort_worker_queue_for_priority(
            bp_dir,
            worker,
            preserve_head=worker.get("state") in ("working", "retrying"),
        )

        activation = worker.get("activation", "on_drop")
        should_auto_start = (
            not suppress_auto_start
            and worker.get("state") == "idle"
            and not worker_start_blocked(bp_dir, worker)[0]
            and activation in ("on_drop", "on_queue")
        )
        expected_task_id = (worker.get("task_queue") or [task_id])[0]
        manual_worker_name = worker.get("name", "worker")

        _save_layout(bp_dir, layout)

    if socketio:
        task = task_mod.read_task(bp_dir, task_id)
        _ws_emit(socketio, "task:updated", task, ws_id)
        _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)

    # Check if worker should auto-start. Synthetic tasks created by an
    # explicit start_worker call are already on the start path, so do not
    # recursively schedule a second start for on_drop/on_queue workers.
    if suppress_auto_start:
        return
    if should_auto_start:
        _defer_start_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id)
    elif activation == "manual" and socketio:
        _ws_emit(socketio, "toast", {
            "message": f"Task queued on {manual_worker_name}. Use Run to start this manual worker.",
            "level": "info",
        }, ws_id)


def start_worker(bp_dir, slot_index, socketio=None, ws_id=None, expected_task_id=None):
    """Dispatch the next run to the worker-type-specific backend.

    This is the shared entry point for every runnable worker type. It reads
    the slot, resolves its type, and delegates to the appropriate runner.
    Both AI and Shell runners share the same lifecycle helpers
    (`_begin_run` / `_commit_run_start`) and the same completion/retry
    pipeline (`_on_agent_success` / `_on_agent_error`).
    """
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    slots = layout.get("slots", [])
    if slot_index >= len(slots):
        return
    worker = slots[slot_index]
    if not worker:
        return
    blocked, reason = worker_start_blocked(bp_dir, worker)
    if blocked:
        if socketio and reason in {"worker paused", "automation paused"}:
            _ws_emit(socketio, "toast", {
                "message": f"{worker.get('name', 'Worker')} cannot start: {reason}",
                "level": "info",
            }, ws_id)
        return
    worker_type = get_worker_type(worker.get("type", "ai"))
    if worker_type.type_id == "ai":
        _run_ai_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id)
        return
    if worker_type.type_id == "shell":
        _run_shell_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id)
        return
    if worker_type.type_id == "service":
        from server import service_worker as service_worker_mod
        service_worker_mod.run_service_order(
            bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id,
        )
        return
    if worker_type.type_id == "marker":
        _run_marker_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id)
        return
    if worker_type.type_id == "notification":
        _run_notification_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=expected_task_id)
        return
    # Unknown or not-yet-runnable types (eval, unknown) surface a toast and
    # never enter the lifecycle.
    if socketio:
        errors = worker_type.validate_config(worker)
        message = errors[0] if errors else f"{worker_type.type_id} workers are not implemented yet."
        _ws_emit(socketio, "toast", {
            "message": f"{worker.get('name', 'Worker')} cannot run yet: {message}",
            "level": "warning",
        }, ws_id)


def _begin_run(bp_dir, slot_index, *, trigger_kind="manual", trigger_label="manual",
               socketio=None, ws_id=None, expected_task_id=None):
    """Shared lifecycle preamble for every runnable worker type.

    Loads the layout, handles the empty-queue synthetic-ticket path, and
    resolves the head task. Returns (layout, worker, task, task_id) when a
    run should proceed, or None when it should not (no task, worker missing,
    or a recursive start_worker already spawned the run via assign_task).

    This does not transition state to `working`; callers do type-specific
    preflight (adapter availability, command validation, payload prep) first
    and then call `_commit_run_start` once they are committed to launching.
    """
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return None
    slots = layout.get("slots", [])
    if slot_index >= len(slots):
        return None
    worker = slots[slot_index]
    if not worker:
        return None
    state = worker.get("state")
    if state == "working":
        return None
    if expected_task_id is None and state == "retrying":
        return None
    if expected_task_id is not None and state != "retrying":
        return None
    blocked, _reason = worker_start_blocked(bp_dir, worker)
    if blocked:
        return None

    original_queue = list(worker.get("task_queue", []))
    _sort_worker_queue_for_priority(bp_dir, worker)
    queue = worker.get("task_queue", [])
    if queue != original_queue:
        _save_layout(bp_dir, layout)
    if expected_task_id is not None and (not queue or queue[0] != expected_task_id):
        return None
    if not queue:
        create_auto_task(
            bp_dir, slot_index, worker, socketio, ws_id,
            trigger_kind=trigger_kind, trigger_label=trigger_label,
        )
        # Re-read layout since assign_task mutated it.
        layout = _load_layout(bp_dir)
        slots = layout.get("slots", [])
        worker = slots[slot_index] if slot_index < len(slots) else None
        # For on_drop/on_queue workers, assign_task already recursively
        # invoked start_worker and spawned the run. Returning here avoids a
        # duplicate launch that would leak a second process on yank/stop.
        if worker and worker.get("state") == "working":
            return None
        queue = worker.get("task_queue", []) if worker else []
        if not queue:
            return None

    task_id = queue[0]
    task = task_mod.read_task(bp_dir, task_id)
    if not task:
        # Task was deleted, remove from queue and try the next one.
        queue.pop(0)
        _save_layout(bp_dir, layout)
        if queue:
            _defer_start_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=queue[0])
        return None

    return layout, worker, task, task_id


def _commit_run_start(bp_dir, slot_index, task_id, socketio, ws_id, worker_updates=None, *, reserve_run=False):
    """Transition a run to `working` / `in_progress` and emit updates.

    Called by type-specific runners after preflight succeeds and they are
    committed to launching a subprocess.

    With ``reserve_run`` the run is tracked (without a process yet) under the
    same lock that commits it, and ``(layout, worker, run_id)`` is returned so
    the runner can honour a Stop that arrives before the subprocess launches.
    """
    run_id = None
    with _write_lock:
        try:
            layout = _load_layout(bp_dir)
        except LayoutRecoveryRequired:
            return None
        slots = layout.get("slots", [])
        if slot_index >= len(slots):
            return None
        worker = slots[slot_index]
        # A scheduled retry intentionally remains in `retrying` until the
        # delayed callback claims the same queued task.  Accept that state at
        # the atomic commit gate as well as `idle`; the queue-head check below
        # still prevents a stale callback from launching a different task.
        if not worker or worker.get("state") not in {"idle", "retrying"}:
            return None
        queue = worker.get("task_queue", [])
        if not queue or queue[0] != task_id:
            return None

        if worker_updates:
            worker.update(worker_updates)
        started_at = _now_iso()
        worker["state"] = "working"
        worker["started_at"] = started_at
        worker["last_trigger_time"] = int(time.time())
        worker.pop(STOP_HOLD_FIELD, None)
        _clear_worker_retry_state(worker)
        if reserve_run:
            run_id = _reserve_run(ws_id, slot_index, task_id)
        task_mod.update_task(bp_dir, task_id, {
            "status": "in_progress",
            ACTIVE_TASK_TIME_FIELD: started_at,
        })
        _save_layout(bp_dir, layout)

        if socketio:
            updated_task = task_mod.read_task(bp_dir, task_id)
        else:
            updated_task = None

    if socketio:
        _ws_emit(socketio, "task:updated", updated_task, ws_id)
        _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)
    if reserve_run:
        return layout, worker, run_id
    return layout, worker


def _run_ai_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=None):
    """AI worker backend: resolves adapter, assembles prompt, launches agent."""
    begun = _begin_run(
        bp_dir, slot_index, socketio=socketio, ws_id=ws_id,
        expected_task_id=expected_task_id,
    )
    if begun is None:
        return
    layout, worker, task, task_id = begun

    # Resolve adapter before committing state so a missing local CLI surfaces a
    # clean setup error instead of a raw FileNotFoundError and does not leave
    # the task stuck in `in_progress`.
    agent_name = worker.get("agent", "claude")
    if str(agent_name).strip().lower() == "gemini":
        _block_agent_start_failure(
            bp_dir,
            slot_index,
            task_id,
            "Gemini CLI support has been removed. Reconfigure this worker to Antigravity or another supported provider.",
            socketio,
            ws_id,
        )
        return
    adapter = get_adapter(agent_name)
    if not adapter:
        _block_agent_start_failure(
            bp_dir, slot_index, task_id, f"Unknown agent: {agent_name}", socketio, ws_id,
        )
        return
    if not adapter.available():
        _block_agent_start_failure(
            bp_dir, slot_index, task_id, adapter.unavailable_message(), socketio, ws_id,
        )
        return

    model = normalize_model(worker.get("agent", "claude"), worker.get("model", "claude-sonnet-4-6"))
    committed = _commit_run_start(
        bp_dir, slot_index, task_id, socketio, ws_id,
        worker_updates={"model": model}, reserve_run=True,
    )
    if committed is None:
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return
    layout, worker, run_id = committed

    prompt = _assemble_prompt(bp_dir, worker, task, mcp_hint=getattr(adapter, "mcp_hint", ""))
    workspace = os.path.dirname(bp_dir)  # workspace is parent of .bullpen

    agent_cwd = workspace
    worktree_info = None
    if worker.get("use_worktree"):
        try:
            worktree_info = worktree_mod.setup_worktree(workspace, bp_dir, task_id)
            agent_cwd = worktree_info["path"]
        except Exception as e:
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                f"Worktree setup failed: {e}",
                socketio,
                ws_id=ws_id,
                non_retryable=True,
                max_retries_override=0,
                run_id=run_id,
                worktree_info=worktree_info,
            )
            _release_reserved_run(ws_id, slot_index, run_id)
            return

    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except FileNotFoundError:
        _release_reserved_run(ws_id, slot_index, run_id)
        return
    timeout = worker.get(
        "timeout_seconds",
        config.get("agent_timeout_seconds", DEFAULT_AGENT_TIMEOUT_SECONDS),
    )

    argv = adapter.build_argv(prompt, model, agent_cwd, bp_dir=bp_dir)
    argv = harden_agent_argv(agent_name, argv, trust_mode=_worker_trust_mode(worker))

    thread = threading.Thread(
        target=_run_agent,
        args=(bp_dir, slot_index, task_id, argv, prompt, adapter, timeout, agent_cwd, socketio, ws_id, worktree_info),
        kwargs={"run_id": run_id, "model": model},
        daemon=True,
    )
    thread.start()


@dataclass
class PreparedShellRun:
    argv: list
    cwd: str
    env: dict
    stdin_text: str | None
    timeout: int
    delivery: str
    delivery_fallback_from: str | None = None
    body_file: str | None = None
    prelude_lines: list | None = None


@dataclass
class ShellResult:
    outcome: str
    disposition: str | None = None
    reason: str | None = None
    ticket_updates: dict | None = None


def _run_shell_worker(bp_dir, slot_index, socketio=None, ws_id=None, expected_task_id=None):
    """Shell worker backend: validates config, prepares payload, launches shell."""
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    slots = layout.get("slots", [])
    if slot_index >= len(slots):
        return
    worker = slots[slot_index]
    if not worker:
        return

    if not _shell_workers_enabled(bp_dir):
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": "Shell workers are disabled for this workspace.",
                "level": "warning",
            }, ws_id)
        return

    # Shell preflight runs before the empty-queue auto-task path so a
    # misconfigured worker does not pull in a synthetic ticket just to block
    # it on the same missing-command error.
    errors = _validate_shell_worker(worker, bp_dir)
    if errors:
        queue = worker.get("task_queue", [])
        if not queue:
            if socketio:
                _ws_emit(socketio, "toast", {
                    "message": errors[0],
                    "level": "warning",
                }, ws_id)
            return
        _block_agent_start_failure(bp_dir, slot_index, queue[0], errors[0], socketio, ws_id)
        return

    begun = _begin_run(
        bp_dir, slot_index, socketio=socketio, ws_id=ws_id,
        expected_task_id=expected_task_id,
    )
    if begun is None:
        return
    layout, worker, task, task_id = begun

    workspace = os.path.dirname(bp_dir)
    try:
        prepared = _prepare_shell_run(bp_dir, workspace, slot_index, worker, task)
    except Exception as exc:
        _on_agent_error(bp_dir, slot_index, task_id, str(exc), socketio, ws_id=ws_id, non_retryable=True)
        return

    committed = _commit_run_start(bp_dir, slot_index, task_id, socketio, ws_id, reserve_run=True)
    if committed is None:
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return
    layout, worker, run_id = committed

    thread = threading.Thread(
        target=_run_shell,
        args=(bp_dir, slot_index, task_id, worker, prepared, socketio, ws_id),
        kwargs={"run_id": run_id},
        daemon=True,
    )
    thread.start()


def _run_marker_worker(bp_dir, slot_index, socketio=None, ws_id=None, expected_task_id=None):
    """Marker worker backend: no subprocess, immediate disposition application."""
    try:
        preflight_layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    preflight_slots = preflight_layout.get("slots", [])
    preflight_worker = preflight_slots[slot_index] if slot_index < len(preflight_slots) else None
    if not preflight_worker:
        return
    if not preflight_worker.get("task_queue"):
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": (
                    f"{preflight_worker.get('name', 'Marker')} routes existing tickets only; "
                    "drop a ticket on it or connect it to another worker."
                ),
                "level": "info",
            }, ws_id)
        return

    begun = _begin_run(
        bp_dir, slot_index, socketio=socketio, ws_id=ws_id,
        expected_task_id=expected_task_id,
    )
    if begun is None:
        return
    _layout, worker, _task, task_id = begun

    disposition = str(worker.get("disposition") or "").strip()
    if not disposition:
        _block_marker_run_failure(
            bp_dir,
            slot_index,
            task_id,
            "Marker workers require Pass tickets to before they can run.",
            socketio,
            ws_id,
        )
        return
    if not _valid_disposition(bp_dir, disposition):
        _block_marker_run_failure(
            bp_dir,
            slot_index,
            task_id,
            f"Invalid disposition: {disposition}",
            socketio,
            ws_id,
        )
        return

    with _write_lock:
        layout = _load_layout(bp_dir)
        slots = layout.get("slots", [])
        if slot_index >= len(slots):
            return
        worker = slots[slot_index]
        if not worker:
            return
        worker["last_trigger_time"] = int(time.time())
        _clear_worker_retry_state(worker)
        _save_layout(bp_dir, layout)

    _on_agent_success(
        bp_dir,
        slot_index,
        task_id,
        "",
        socketio,
        ws_id=ws_id,
        disposition_override=disposition,
        output_appender=lambda _worker: None,
        allow_auto_actions=False,
    )


def _coerce_value_trigger_context(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    for loader in (json.loads, ast.literal_eval):
        try:
            parsed = loader(text)
        except (ValueError, SyntaxError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _notification_context(bp_dir, slot_index, worker, task):
    workspace = os.path.dirname(bp_dir)
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        config = {}
    ticket_context = {
        "id": task.get("id", ""),
        "title": task.get("title", ""),
        "status": task.get("status", ""),
        "priority": task.get("priority", ""),
        "type": task.get("type", ""),
        "assigned_to": task.get("assigned_to", ""),
        "last_stdout": task.get("last_stdout") or "",
    }
    value_trigger = _coerce_value_trigger_context(task.get("value_trigger"))
    if value_trigger is not None:
        ticket_context["value_trigger"] = value_trigger
    return {
        "ticket": ticket_context,
        "worker": {
            "name": worker.get("name", "Notification"),
            "type": worker.get("type", "notification"),
            "slot_index": slot_index,
        },
        "workspace": {
            "name": config.get("name") or os.path.basename(workspace) or workspace,
            "path": workspace,
        },
    }


def _render_notification_template(template, context, slots, *, max_len, single_line=False):
    return render_context_value_template(
        template,
        context,
        slots,
        max_len=max_len,
        single_line=single_line,
        context_label="notification",
    ).text


def _build_notification_payload(bp_dir, slot_index, worker, task, ws_id=None, layout=None):
    config = worker.get("notification") if isinstance(worker.get("notification"), dict) else {}
    context = _notification_context(bp_dir, slot_index, worker, task)
    slots = layout.get("slots") if isinstance(layout, dict) else []
    toast = config.get("toast") if isinstance(config.get("toast"), dict) else {}
    speech = config.get("speech") if isinstance(config.get("speech"), dict) else {}
    sound = config.get("sound") if isinstance(config.get("sound"), dict) else {}
    flash = config.get("flash") if isinstance(config.get("flash"), dict) else {}
    policy = config.get("policy") if isinstance(config.get("policy"), dict) else {}
    created_at = _now_iso()

    def _num(mapping, key, default, cast=float):
        value = mapping.get(key, default)
        if value is None:
            value = default
        try:
            return cast(value)
        except (TypeError, ValueError):
            return cast(default)

    return {
        "id": f"notif_{_timestamp_id()}_{random.randrange(0x100000):05x}",
        **({"workspaceId": ws_id} if ws_id else {}),
        "slot": slot_index,
        "worker": {
            "name": worker.get("name", "Notification"),
            "type": "notification",
        },
        "ticket": {
            "id": task.get("id"),
            "title": task.get("title", ""),
        },
        "channels": {
            "toast": {
                "enabled": bool(toast.get("enabled")),
                "text": _render_notification_template(
                    toast.get("template"),
                    context,
                    slots,
                    max_len=500,
                    single_line=True,
                ),
                "variant": str(toast.get("variant") or "stage"),
                "duration_ms": _num(toast, "duration_ms", 6000, int),
            },
            "speech": {
                "enabled": bool(speech.get("enabled")),
                "text": _render_notification_template(
                    speech.get("template"),
                    context,
                    slots,
                    max_len=800,
                    single_line=False,
                ),
                "voice": str(speech.get("voice") or ""),
                "engine": str(speech.get("engine") or "default"),
                "rate": _num(speech, "rate", 1.0, float),
                "volume": _num(speech, "volume", 1.0, float),
            },
            "sound": {
                "enabled": bool(sound.get("enabled")),
                "effect": str(sound.get("effect") or "done"),
                "repeat_count": _num(sound, "repeat_count", 1, int),
                "gap_ms": _num(sound, "gap_ms", 250, int),
                "volume": _num(sound, "volume", 1.0, float),
            },
            "flash": {
                "enabled": bool(flash.get("enabled")),
                "sequence": flash.get("sequence") if isinstance(flash.get("sequence"), list) else [],
                "opacity": _num(flash, "opacity", 0.35, float),
            },
        },
        "policy": {
            "cooldown_ms": _num(policy, "cooldown_ms", 1000, int),
            "dedupe_window_ms": _num(policy, "dedupe_window_ms", 3000, int),
        },
        "created_at": created_at,
    }


def _run_notification_worker(bp_dir, slot_index, socketio=None, ws_id=None, expected_task_id=None):
    """Notification worker backend: emit client notification intent and await completion."""
    begun = _begin_run(
        bp_dir, slot_index, socketio=socketio, ws_id=ws_id,
        expected_task_id=expected_task_id,
    )
    if begun is None:
        return
    layout, worker, task, task_id = begun

    disposition = str(worker.get("disposition") or "").strip()
    if not disposition:
        _block_marker_run_failure(
            bp_dir,
            slot_index,
            task_id,
            "Notification workers require Output before they can run.",
            socketio,
            ws_id,
        )
        return
    if not _valid_disposition(bp_dir, disposition):
        _block_marker_run_failure(
            bp_dir,
            slot_index,
            task_id,
            f"Invalid disposition: {disposition}",
            socketio,
            ws_id,
        )
        return

    payload = _build_notification_payload(bp_dir, slot_index, worker, task, ws_id=ws_id, layout=layout)
    committed = _commit_run_start(
        bp_dir,
        slot_index,
        task_id,
        socketio,
        ws_id,
        worker_updates={
            "pending_notification": {
                "delivery_id": payload["id"],
                "task_id": task_id,
                "disposition": disposition,
                "created_at": payload["created_at"],
                "timeout_seconds": NOTIFICATION_DELIVERY_TIMEOUT_SECONDS,
            },
        },
    )
    if committed is None:
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return

    if socketio:
        _ws_emit(socketio, "notification:fire", payload, ws_id)
    _schedule_notification_delivery_timeout(
        bp_dir,
        slot_index,
        payload["id"],
        task_id,
        socketio,
        ws_id,
        NOTIFICATION_DELIVERY_TIMEOUT_SECONDS,
    )


def _schedule_notification_delivery_timeout(bp_dir, slot_index, delivery_id, task_id, socketio=None, ws_id=None, timeout_seconds=None):
    """Fail a notification run if the browser never acknowledges delivery."""
    try:
        timeout = float(timeout_seconds if timeout_seconds is not None else NOTIFICATION_DELIVERY_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = NOTIFICATION_DELIVERY_TIMEOUT_SECONDS
    if timeout <= 0:
        return None

    def _timeout():
        expired = complete_notification_delivery(
            bp_dir,
            slot_index,
            delivery_id,
            task_id,
            status="failed",
            error=f"timed out after {timeout:g} seconds",
            socketio=socketio,
            ws_id=ws_id,
        )
        if expired and socketio:
            _ws_emit(socketio, "notification:cancel", {
                "delivery_id": delivery_id,
                "slot": slot_index,
                "task_id": task_id,
            }, ws_id)

    timer = threading.Timer(timeout, _timeout)
    timer.daemon = True
    timer.start()
    return timer


def complete_notification_delivery(bp_dir, slot_index, delivery_id, task_id, status="complete", error="", socketio=None, ws_id=None):
    """Advance a notification worker only after the browser finishes delivery."""
    try:
        slot_index = int(slot_index)
    except (TypeError, ValueError):
        return False
    delivery_id = str(delivery_id or "")
    task_id = str(task_id or "")
    if not delivery_id or not task_id:
        return False

    with _write_lock:
        try:
            layout = _load_layout(bp_dir)
        except LayoutRecoveryRequired:
            return False
        slots = layout.get("slots", [])
        if slot_index < 0 or slot_index >= len(slots):
            return False
        worker = slots[slot_index]
        if not worker or str(worker.get("type") or "") != "notification":
            return False
        pending = worker.get("pending_notification") if isinstance(worker.get("pending_notification"), dict) else {}
        if pending.get("delivery_id") != delivery_id or pending.get("task_id") != task_id:
            return False
        queue = worker.get("task_queue", [])
        if not queue or queue[0] != task_id:
            worker.pop("pending_notification", None)
            _mark_worker_idle(worker)
            _save_layout(bp_dir, layout)
            return False

        disposition = str(pending.get("disposition") or worker.get("disposition") or "").strip()
        worker.pop("pending_notification", None)

        if str(status or "complete") != "complete":
            _save_layout(bp_dir, layout)
            _block_marker_run_failure(
                bp_dir,
                slot_index,
                task_id,
                f"Notification delivery failed: {error or status}",
                socketio,
                ws_id,
            )
            return True

        if worker_start_blocked(bp_dir, worker)[0]:
            _finalize_task_time(bp_dir, task_id)
            _mark_worker_idle(worker)
            task_mod.update_task(bp_dir, task_id, {
                "status": "assigned",
                ACTIVE_TASK_TIME_FIELD: "",
            })
            _save_layout(bp_dir, layout)
            if socketio:
                task = task_mod.read_task(bp_dir, task_id)
                _ws_emit(socketio, "task:updated", task, ws_id)
                _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)
            return True

        _save_layout(bp_dir, layout)

    _on_agent_success(
        bp_dir,
        slot_index,
        task_id,
        "",
        socketio,
        ws_id=ws_id,
        disposition_override=disposition,
        output_appender=lambda _worker: None,
        allow_auto_actions=False,
    )
    return True


def _validate_shell_worker(worker, bp_dir):
    errors = []
    if not str(worker.get("command") or "").strip():
        errors.append("Shell workers require a command.")
    for item in worker.get("env") or []:
        key = str((item or {}).get("key") or "").strip()
        if key == "BULLPEN_MCP_TOKEN":
            errors.append("BULLPEN_MCP_TOKEN cannot be configured for Shell workers.")
    return errors


def _shell_payload(task, worker, slot_index, workspace):
    return {
        "id": task.get("id"),
        "title": task.get("title", ""),
        "filename": f"{task.get('id')}.md" if task.get("id") else "",
        "project": workspace,
        "status": task.get("status", ""),
        "type": task.get("type", "task"),
        "priority": task.get("priority", "normal"),
        "tags": task.get("tags") or [],
        "body": task.get("body", ""),
        "history": task.get("history") or [],
        "last_stdout": task.get("last_stdout") or "",
        "worker": {
            "name": worker.get("name", "Worker"),
            "slot_index": slot_index,
            "coord": {
                "row": worker.get("row"),
                "col": worker.get("col"),
            },
        },
    }


def _resolve_shell_cwd(workspace, configured_cwd):
    configured_cwd = str(configured_cwd or "").strip()
    cwd = os.path.join(workspace, configured_cwd) if configured_cwd and not os.path.isabs(configured_cwd) else (configured_cwd or workspace)
    real = os.path.realpath(cwd)
    root = os.path.realpath(workspace)
    if real != root and not real.startswith(root + os.sep):
        raise ValueError("Shell worker cwd escapes the workspace.")
    if not os.path.isdir(real):
        raise ValueError("Shell worker cwd does not exist.")
    return real


def _is_secret_env_name(name):
    upper = str(name or "").upper()
    return any(marker in upper for marker in SHELL_SECRET_ENV_MARKERS)


def _minimal_shell_env(configured_env):
    if sys.platform == "win32":
        allowed = {"PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"}
        inherited = {
            key: value for key, value in os.environ.items()
            if key.upper() in allowed and not _is_secret_env_name(key)
        }
    else:
        inherited = {
            key: value for key, value in os.environ.items()
            if (key in {"PATH", "HOME", "LANG", "TZ"} or key.startswith("LC_"))
            and not _is_secret_env_name(key)
        }

    inherited.pop("BULLPEN_MCP_TOKEN", None)
    for item in configured_env or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        if key == "BULLPEN_MCP_TOKEN":
            raise ValueError("BULLPEN_MCP_TOKEN cannot be configured for Shell workers.")
        if item.get("source") == "server_env":
            if key not in os.environ:
                raise ValueError(
                    f"Shell worker requires {key} from the Bullpen environment, but it is not set."
                )
            inherited[key] = os.environ[key]
            continue
        inherited[key] = str(item.get("value") or "")
    return inherited


def _argv_json_limit():
    if sys.platform == "win32":
        return 24 * 1024
    try:
        return max(0, int(os.sysconf("SC_ARG_MAX")) - 4096)
    except (AttributeError, ValueError, OSError):
        return 128 * 1024


def _prepare_shell_run(bp_dir, workspace, slot_index, worker, task):
    payload = _shell_payload(task, worker, slot_index, workspace)
    payload_json = json.dumps(payload, ensure_ascii=False)
    payload_json.encode("utf-8")

    layout = _load_layout(bp_dir)
    value_slots = layout.get("slots", [])
    prelude_lines = []

    cwd_render = render_value_template(worker.get("cwd"), value_slots, context_label="cwd")
    prelude_lines.extend(f"[bullpen] {warning}" for warning in cwd_render.warnings)
    cwd = _resolve_shell_cwd(workspace, cwd_render.text)

    rendered_env = []
    for item in worker.get("env") or []:
        if not isinstance(item, dict):
            continue
        rendered_item = dict(item)
        env_render = render_value_template(item.get("value", ""), value_slots, context_label=f"env.{item.get('key', '')}")
        rendered_item["value"] = env_render.text
        prelude_lines.extend(f"[bullpen] {warning}" for warning in env_render.warnings)
        rendered_env.append(rendered_item)
    env = _minimal_shell_env(rendered_env)
    delivery = worker.get("ticket_delivery") or "stdin-json"
    fallback_from = None
    stdin_text = None
    body_file = None

    command_render = render_value_template(worker.get("command"), value_slots, context_label="command")
    command = command_render.text
    prelude_lines.extend(f"[bullpen] {warning}" for warning in command_render.warnings)
    if sys.platform == "win32":
        argv = ["cmd.exe", "/c", command]
    else:
        argv = ["/bin/sh", "-c", command]

    if delivery == "argv-json":
        payload_bytes = len(payload_json.encode("utf-8"))
        limit = _argv_json_limit()
        if payload_bytes > limit:
            fallback_from = "argv-json"
            delivery = "stdin-json"
            prelude_lines.append(
                f"[bullpen] payload {payload_bytes // 1024 + 1}KiB > argv limit, using stdin-json"
            )
        elif sys.platform == "win32":
            argv.append(payload_json)
        else:
            argv.extend(["bullpen", payload_json])

    if delivery == "stdin-json":
        stdin_text = payload_json
    elif delivery == "env-vars":
        fd, body_file = tempfile.mkstemp(prefix="bullpen_ticket_body_")
        with os.fdopen(fd, "w") as handle:
            handle.write(task.get("body", ""))
        env.update({
            "BULLPEN_TICKET_ID": str(task.get("id") or ""),
            "BULLPEN_TICKET_TITLE": str(task.get("title") or ""),
            "BULLPEN_TICKET_FILENAME": f"{task.get('id')}.md" if task.get("id") else "",
            "BULLPEN_PROJECT": workspace,
            "BULLPEN_TICKET_STATUS": str(task.get("status") or ""),
            "BULLPEN_TICKET_PRIORITY": str(task.get("priority") or ""),
            "BULLPEN_TICKET_TAGS": json.dumps(task.get("tags") or []),
            "BULLPEN_TICKET_BODY_FILE": body_file,
        })

    return PreparedShellRun(
        argv=argv,
        cwd=cwd,
        env=env,
        stdin_text=stdin_text,
        timeout=max(1, min(int(worker.get("timeout_seconds") or 60), 600)),
        delivery=delivery,
        delivery_fallback_from=fallback_from,
        body_file=body_file,
        prelude_lines=prelude_lines,
    )


def _block_agent_start_failure(bp_dir, slot_index, task_id, error_msg, socketio=None, ws_id=None):
    """Block a task when its agent cannot be launched at all.

    This is intentionally not routed through _on_agent_error: missing binaries
    and unknown adapters are setup problems, so retrying just burns time and
    leaves users with a cryptic failure.
    """
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return
    worker = None
    if slot_index < len(layout.get("slots", [])):
        worker = layout["slots"][slot_index]

    if worker:
        queue = worker.get("task_queue", [])
        if task_id in queue:
            queue.remove(task_id)
        _mark_worker_idle(worker)
        _save_layout(bp_dir, layout)

    task_mod.update_task(bp_dir, task_id, {
        "status": "blocked",
        "assigned_to": "",
    })
    _append_output(bp_dir, task_id, worker or {"name": "Agent"}, f"[BLOCKED] {error_msg}")

    if socketio:
        task = task_mod.read_task(bp_dir, task_id)
        _ws_emit(socketio, "task:updated", task, ws_id)
        _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)


def _block_marker_run_failure(bp_dir, slot_index, task_id, error_msg, socketio=None, ws_id=None):
    """Block a marker task on deterministic routing/configuration failures."""
    _block_agent_start_failure(bp_dir, slot_index, task_id, error_msg, socketio, ws_id)
    if socketio:
        task = task_mod.read_task(bp_dir, task_id)
        _ws_emit(socketio, "toast", {
            "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: {error_msg}",
            "level": "warning",
        }, ws_id)


_STOPPABLE_WORKER_STATES = {"working", "retrying"}


def _valid_slot_index(slots, slot_index):
    return (
        isinstance(slot_index, int)
        and not isinstance(slot_index, bool)
        and 0 <= slot_index < len(slots)
    )


def stop_worker(bp_dir, slot_index, socketio=None, ws_id=None, *, hold=True):
    """Stop this slot's running agent. Task goes back to Assigned.

    Only ever cancels the run tracked for this exact slot.  Service workers
    are stopped through ``service_worker.stop_service``, never here.

    With ``hold`` (the default for a human Stop) the stopped ticket is not
    automatically restarted by queue draining; an explicit Run clears the
    hold.  Stop The Line passes ``hold=False`` because it pauses automation
    instead.

    Returns True when the worker was stopped, False when there was nothing
    to stop.
    """
    layout = _load_layout(bp_dir)
    slots = layout.get("slots", [])
    if not _valid_slot_index(slots, slot_index):
        return False
    worker = slots[slot_index]
    if not worker or worker.get("type") == "service":
        return False

    pending_notification = worker.get("pending_notification")
    has_pending_notification = isinstance(pending_notification, dict) and bool(pending_notification.get("delivery_id"))
    if (
        worker.get("state") not in _STOPPABLE_WORKER_STATES
        and not has_pending_notification
        and not _has_slot_process_entry(ws_id, slot_index)
    ):
        return False

    cancel_payload = None
    worker.pop("pending_notification", None)
    if has_pending_notification:
        cancel_payload = {
            "delivery_id": pending_notification.get("delivery_id"),
            "slot": slot_index,
            "task_id": pending_notification.get("task_id", ""),
        }
    _mark_worker_idle(worker)

    queue = worker.get("task_queue", [])
    reset_task_ids = []
    if queue:
        task_id = queue[0]
        entry = _detach_slot_process_entry(ws_id, slot_index, task_id=task_id)
        if entry is None:
            # This slot is running something other than its queue head.
            entry = _detach_slot_process_entry(ws_id, slot_index)
        reset_task_ids.append(task_id)
        if hold:
            worker[STOP_HOLD_FIELD] = task_id
    else:
        entry = _detach_slot_process_entry(ws_id, slot_index)
        worker.pop(STOP_HOLD_FIELD, None)
    if entry and entry.get("task_id") and entry.get("task_id") not in reset_task_ids:
        reset_task_ids.append(entry["task_id"])

    updated_tasks = []
    for task_id in reset_task_ids:
        task = task_mod.read_task(bp_dir, task_id)
        if not task:
            continue
        if task_id != (queue[0] if queue else None) and task.get("status") != "in_progress":
            continue
        _finalize_task_time(bp_dir, task_id)
        updated_tasks.append(task_mod.update_task(bp_dir, task_id, {
            "status": "assigned",
            ACTIVE_TASK_TIME_FIELD: "",
        }))

    _save_layout(bp_dir, layout)
    if socketio:
        for task in updated_tasks:
            if task:
                _ws_emit(socketio, "task:updated", task, ws_id)
        if cancel_payload:
            _ws_emit(socketio, "notification:cancel", cancel_payload, ws_id)
        _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)
    _request_process_shutdown_and_cleanup(bp_dir, entry)
    return True


def clear_stop_hold(bp_dir, slot_index):
    """Release a human Stop hold so the worker can run its queue again."""
    layout = _load_layout(bp_dir)
    slots = layout.get("slots", [])
    if not _valid_slot_index(slots, slot_index):
        return False
    worker = slots[slot_index]
    if not worker or STOP_HOLD_FIELD not in worker:
        return False
    worker.pop(STOP_HOLD_FIELD, None)
    _save_layout(bp_dir, layout)
    return True


def stop_line_workers(bp_dir, socketio=None, ws_id=None):
    """Stop active non-service workers for an emergency automation hold."""
    try:
        layout = _load_layout(bp_dir)
    except LayoutRecoveryRequired:
        return 0
    stopped = 0
    for slot_index, worker in enumerate(layout.get("slots", [])):
        if not worker or not _worker_obeys_automation_pause(worker):
            continue
        if worker.get("state") not in _STOPPABLE_WORKER_STATES:
            continue
        if stop_worker(bp_dir, slot_index, socketio, ws_id, hold=False):
            stopped += 1
    return stopped


def yank_from_worker(bp_dir, task_id, socketio=None, ws_id=None):
    """Remove a task from its owning worker's queue, killing the agent if running.

    Called when a human drags a task out of assigned/in_progress to a human column.
    Returns True if the task was found in a worker queue, False otherwise.
    """
    layout = _load_layout(bp_dir)
    slots = layout.get("slots", [])
    task = task_mod.read_task(bp_dir, task_id)

    queue_slots = []
    for i, slot in enumerate(slots):
        if slot and task_id in slot.get("task_queue", []):
            queue_slots.append(i)

    assigned_slot = None
    if task and task.get("assigned_to") not in (None, ""):
        try:
            candidate = int(task.get("assigned_to"))
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None and 0 <= candidate < len(slots) and slots[candidate]:
            assigned_slot = candidate

    process_slot = None
    with _process_lock:
        for (proc_ws_id, proc_slot), entry in _processes.items():
            if ws_id is not None and proc_ws_id != ws_id:
                continue
            if entry.get("task_id") == task_id:
                process_slot = proc_slot
                break

    slot_index = queue_slots[0] if queue_slots else assigned_slot
    if slot_index is None:
        slot_index = process_slot
    if slot_index is None or slot_index >= len(slots) or not slots[slot_index]:
        return False

    worker = slots[slot_index]
    queue = worker.get("task_queue", [])
    is_front = queue and queue[0] == task_id
    is_running = (
        (worker.get("state") in {"working", "retrying"} and (is_front or assigned_slot == slot_index))
        or process_slot == slot_index
    )

    # Kill the subprocess if this task is actively running
    entry = None
    if is_running:
        if worker.get("type") == "service":
            from server import service_worker as service_worker_mod
            service_worker_mod.cancel_service_order(bp_dir, ws_id, slot_index, task_id, socketio)
        entry = _detach_process_entry(ws_id, slot_index, task_id=task_id)
        if entry is None:
            entry = _detach_process_entry(ws_id, task_id=task_id)
        _finalize_task_time(bp_dir, task_id)
        _mark_worker_idle(worker)

    # Remove every stale queue reference, not just the first one found.
    for slot in slots:
        if not slot:
            continue
        slot_queue = slot.get("task_queue", [])
        while task_id in slot_queue:
            slot_queue.remove(task_id)

    _save_layout(bp_dir, layout)

    if socketio:
        _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)

    # If worker was running this task and has more queued, advance
    if is_running and queue and worker.get("activation") in ("on_drop", "on_queue"):
        start_worker(bp_dir, slot_index, socketio, ws_id)

    _request_process_shutdown_and_cleanup(bp_dir, entry)

    return True


def _assemble_prompt(bp_dir, worker, task, *, mcp_hint=""):
    """Build the full prompt for the agent."""
    parts = [render_worker_trust_instructions(_worker_trust_mode(worker))]

    if mcp_hint:
        parts.append(mcp_hint)

    # Workspace prompt
    wp_path = os.path.join(bp_dir, "workspace_prompt.md")
    if os.path.exists(wp_path):
        wp = open(wp_path).read().strip()
        if wp:
            parts.append(render_untrusted_text_block("Workspace Context", wp, "WORKSPACE_CONTEXT"))

    # Optional worker instructions
    expertise = worker.get("expertise_prompt", "")
    if expertise:
        parts.append(f"## Worker Instructions\n\n{expertise}")

    # Task metadata. Keep operational guidance about the server-assigned task id
    # trusted, but quote ticket fields because users control them.
    metadata_lines = [f"Title: {task.get('title', 'Untitled')}"]
    metadata_lines.append(f"Type: {task.get('type', 'task')}")
    metadata_lines.append(f"Priority: {task.get('priority', 'normal')}")
    if task.get("tags"):
        metadata_lines.append(f"Tags: {', '.join(task['tags'])}")

    parts.append(render_untrusted_text_block(
        "Task Metadata",
        "\n".join(metadata_lines),
        "TASK_METADATA",
    ))
    if task.get("id"):
        parts.append(
            f"Task ID: `{task['id']}`. If you need to add notes or update "
            f"the body of this ticket, call the Bullpen `update_ticket` MCP "
            f"tool with this ID directly (do not search by title). Depending "
            f"on your client, that tool may appear as "
            f"`mcp__bullpen__update_ticket` or `mcp_bullpen_update_ticket`. If your "
            f"instructions require a final ticket status, request it with "
            f"`update_ticket(status=...)`; Bullpen will apply that status "
            f"after this worker run finishes."
        )
    parts.append(
        "Bullpen owns `.bullpen/layout.json` and `.bullpen/tasks`. "
        "Use Bullpen MCP tools for ticket and Value-worker operations."
    )
    prompt_body = _ticket_body_for_prompt(task.get("body", ""))
    if prompt_body:
        parts.append(render_untrusted_text_block("Ticket Body", prompt_body, "TASK_BODY"))

    prompt = "\n\n".join(parts)

    # Truncate
    config_path = os.path.join(bp_dir, "config.json")
    if os.path.exists(config_path):
        config = read_json(config_path)
        max_chars = config.get("max_prompt_chars", 100000)
    else:
        max_chars = 100000

    if len(prompt) > max_chars:
        prompt = prompt[:max_chars] + "\n\n[Prompt truncated]"

    return prompt


def _ticket_body_for_prompt(body):
    """Return user-authored ticket body content without runtime output transcripts."""
    body = str(body or "")
    marker_positions = [
        pos for marker in ("\n## Worker Output", "\n## Agent Output")
        for pos in [body.find(marker)]
        if pos != -1
    ]
    if marker_positions:
        body = body[:min(marker_positions)]
    return body.rstrip()


def _auto_commit(cwd, task_title, task_id):
    """Stage all changes and commit. Returns commit hash or None for no-op."""
    # Stage all changes
    result = subprocess.run(
        ["git", "add", "-A"],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git add failed: {result.stderr.strip()}")

    # Check if there's anything to commit
    result = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode == 0:
        # Nothing staged
        return None
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git diff --cached failed: {result.stderr.strip()}")

    # Commit
    msg = f"bullpen: {task_title} [{task_id}]"
    result = subprocess.run(
        ["git", "commit", "-m", msg],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git commit failed: {result.stderr.strip()}")

    # Get commit hash
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git rev-parse failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _auto_pr(cwd, task_title, task_id, branch_name):
    """Push branch and create PR. Returns PR URL."""
    if not shutil.which("gh"):
        raise RuntimeError("gh CLI not available")

    # Push branch
    result = subprocess.run(
        ["git", "push", "-u", "origin", branch_name],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Push failed: {result.stderr.strip()}")

    # Create PR
    result = subprocess.run(
        ["gh", "pr", "create",
         "--title", f"bullpen: {task_title}",
         "--body", f"Task: {task_id}"],
        cwd=cwd, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"PR creation failed: {result.stderr.strip()}")

    return result.stdout.strip()


def _setup_worktree(workspace, bp_dir, task_id):
    """Create a git worktree for isolated agent execution. Returns worktree path."""
    return worktree_mod.setup_worktree(workspace, bp_dir, task_id)["path"]


MAX_OUTPUT_BUFFER = 100_000  # 100KB server-side buffer for live display
MAX_LINE_LEN = 25_000  # 25,000-character cap per formatted display line
MAX_EMIT_LINES = 500  # per-batch cap sent to clients; prevents flooding the UI
MAX_CAPTURED_LINES = 5_000  # cap on stdout/stderr/combined lists held in memory
MAX_TOTAL_OUTPUT_BYTES = 10 * 1024 * 1024  # 10MB runaway-output ceiling
LIVE_TOKEN_EMIT_INTERVAL_SECONDS = 0.5


def _truncate_display_line(line, max_length=None):
    """Bound one formatted display line without truncating provider JSON."""
    limit = MAX_LINE_LEN if max_length is None else max_length
    if len(line) <= limit:
        return line
    return line[:limit] + "[line truncated]"


class CompletedProcessCapture:
    """Captured subprocess result used by worker-type adapters."""

    def __init__(self, *, stdout, stderr, returncode, timed_out, combined_lines):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.timed_out = timed_out
        self.combined_lines = combined_lines


class SubprocessRunner:
    """Launch, stream, capture, timeout, and register a worker subprocess."""

    def __init__(
        self,
        *,
        bp_dir,
        slot_index,
        task_id,
        argv,
        cwd,
        env=None,
        stdin_text,
        timeout,
        socketio=None,
        ws_id=None,
        line_formatter=None,
        line_observer=None,
        worktree_info=None,
        run_id=None,
        record_cancellation=None,
    ):
        self.bp_dir = bp_dir
        self.slot_index = slot_index
        self.task_id = task_id
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.stdin_text = stdin_text
        self.timeout = timeout
        self.socketio = socketio
        self.ws_id = ws_id
        self.line_formatter = line_formatter or (lambda line: line.rstrip("\n"))
        self.line_observer = line_observer
        self.worktree_info = worktree_info or {}
        self.timed_out = False
        self.run_id = run_id
        self.record_cancellation = record_cancellation
        self.proc = None

    def run(self):
        """Launch and stream the subprocess.

        Raises RunCancelled when a human stopped the run before launch (or in
        the instant between launch and registration); the process, if any,
        has already been terminated.
        """
        if not self.run_id:
            self.run_id = _new_run_id()
        if _run_is_cancelled(self.run_id):
            raise RunCancelled()
        popen_kwargs = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=self.env,
            text=True,
            bufsize=1,
            **popen_kwargs,
        )
        self.proc = proc

        entry = {
            "proc": proc,
            "buffer": [],
            "task_id": self.task_id,
            "buffer_size": 0,
            "run_id": self.run_id,
            "uses_worktree": bool(self.worktree_info),
            "worktree_path": self.worktree_info.get("path"),
            "branch_name": self.worktree_info.get("branch_name"),
            "record_cancellation": self.record_cancellation,
        }
        with _process_lock:
            cancelled = self.run_id in _cancelled_runs
            if not cancelled:
                _processes[(self.ws_id, self.slot_index)] = entry
        if cancelled:
            # Stop arrived after the reservation was detached but before this
            # process was tracked: nobody else will kill it.
            _stop_proc_with_timeout(proc)
            raise RunCancelled()

        try:
            if self.stdin_text is not None:
                proc.stdin.write(self.stdin_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

        self.output_exceeded = False

        def _watchdog():
            self.timed_out = True
            if proc.poll() is None:
                _terminate_proc(proc)

        timer = None
        if self.timeout > 0:
            timer = threading.Timer(self.timeout, _watchdog)
            timer.daemon = True
            timer.start()

        stdout_lines = collections.deque(maxlen=MAX_CAPTURED_LINES)
        stderr_lines = collections.deque(maxlen=MAX_CAPTURED_LINES)
        combined_lines = collections.deque(maxlen=MAX_CAPTURED_LINES)
        batch = []
        batch_lock = threading.Lock()
        batch_timer = [None]
        total_bytes = [0]

        def _trim_batch_for_emit(lines):
            """Cap lines per emit so a runaway process can't blow up the client.

            V8's argument stack caps spread-push around 100k–500k args; we also
            don't want to ship megabytes of text per Socket.IO frame. Keep the
            tail and prepend a dropped-count marker.
            """
            if len(lines) <= MAX_EMIT_LINES:
                return list(lines)
            dropped = len(lines) - MAX_EMIT_LINES
            return [f"[… {dropped} lines dropped …]"] + lines[-MAX_EMIT_LINES:]

        def _flush_batch():
            """Emit a snapshot of pending output without waiting for another line."""
            with batch_lock:
                batch_timer[0] = None
                if not self.socketio or not batch:
                    return
                to_emit = _trim_batch_for_emit(batch)
                batch.clear()
                # Keep completion from overtaking a timer callback between
                # taking this snapshot and publishing it.
                _ws_emit(self.socketio, "worker:output", {
                    "slot": self.slot_index,
                    "lines": to_emit,
                }, self.ws_id)

        def _schedule_batch_flush():
            with batch_lock:
                if not self.socketio or batch_timer[0] is not None:
                    return
                timer = threading.Timer(0.2, _flush_batch)
                timer.daemon = True
                batch_timer[0] = timer
                timer.start()

        def _append_stream_line(line, sink, stream_name):
            sink.append(line)
            if self.line_observer:
                self.line_observer(line, stream_name, proc)

            # Runaway-output ceiling: once we've seen too many bytes, stop
            # reading and kill the proc. Prevents a `yes`-style process from
            # pinning the reader thread and buffering indefinitely.
            total_bytes[0] += len(line)
            if (
                not self.output_exceeded
                and total_bytes[0] > MAX_TOTAL_OUTPUT_BYTES
            ):
                self.output_exceeded = True
                if proc.poll() is None:
                    _terminate_proc(proc)

            # Provider CLIs commonly emit JSONL. Format the complete event
            # before applying display limits so truncation does not corrupt
            # otherwise valid JSON. An individual line beyond the total-output
            # ceiling is never worth parsing; the worker is already being
            # terminated, so take the bounded pass-through path instead.
            if len(line) > MAX_TOTAL_OUTPUT_BYTES:
                display = line.rstrip("\n")
            else:
                display = self.line_formatter(line)
            if display is None:
                return
            display = normalize_display_text(display)

            for display_line in display.split("\n"):
                display_line = _truncate_display_line(display_line)
                combined_lines.append(display_line)

                with _process_lock:
                    entry = _processes.get((self.ws_id, self.slot_index))
                    if entry:
                        entry["buffer"].append(display_line)
                        entry["buffer_size"] += len(display_line) + 1
                        while entry["buffer_size"] > MAX_OUTPUT_BUFFER and entry["buffer"]:
                            removed = entry["buffer"].pop(0)
                            entry["buffer_size"] -= len(removed) + 1

                with batch_lock:
                    batch.append(display_line)
                _schedule_batch_flush()

        def _drain_stderr():
            try:
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    _append_stream_line(line, stderr_lines, "stderr")
            except (ValueError, OSError):
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                _append_stream_line(line, stdout_lines, "stdout")
        except (ValueError, OSError):
            pass

        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _stop_proc_with_timeout(proc)
        if timer is not None:
            timer.cancel()
        stderr_thread.join(timeout=2)

        pending_batch_timer = None
        with batch_lock:
            pending_batch_timer = batch_timer[0]
            batch_timer[0] = None
        if pending_batch_timer is not None:
            pending_batch_timer.cancel()
        _flush_batch()

        return CompletedProcessCapture(
            stdout="".join(stdout_lines),
            stderr="".join(stderr_lines),
            returncode=proc.returncode,
            timed_out=self.timed_out or self.output_exceeded,
            combined_lines=list(combined_lines),
        )


def _run_shell(bp_dir, slot_index, task_id, worker_snapshot, prepared, socketio, ws_id=None, run_id=None):
    started = time.time()
    runner = None
    try:
        prelude = "\n".join(prepared.prelude_lines or [])
        runner = SubprocessRunner(
            bp_dir=bp_dir,
            slot_index=slot_index,
            task_id=task_id,
            argv=prepared.argv,
            cwd=prepared.cwd,
            env=prepared.env,
            stdin_text=prepared.stdin_text,
            timeout=prepared.timeout,
            socketio=socketio,
            ws_id=ws_id,
            line_formatter=lambda line: line.rstrip("\n"),
            run_id=run_id,
        )
        if prelude and socketio:
            _ws_emit(socketio, "worker:output", {"slot": slot_index, "lines": prelude.splitlines()}, ws_id)
        completed = runner.run()
        duration_ms = int((time.time() - started) * 1000)

        if prelude:
            completed.stdout = prelude + "\n" + completed.stdout
            completed.combined_lines = prelude.splitlines() + completed.combined_lines

        if completed.timed_out:
            result = ShellResult(outcome="error", reason="timeout")
        else:
            result = _parse_shell_result(bp_dir, worker_snapshot, completed)

        record = _append_shell_run_record(
            bp_dir,
            task_id,
            worker_snapshot,
            slot_index,
            result,
            completed,
            prepared,
            duration_ms,
        )

        if socketio:
            _ws_emit(socketio, "worker:output:done", {
                "slot": slot_index,
                "lines": [line.rstrip("\n") for line in completed.combined_lines],
                "reason": result.reason,
            }, ws_id)

        if result.outcome == "success":
            if result.ticket_updates:
                _apply_shell_ticket_updates(bp_dir, task_id, result.ticket_updates)
            _on_agent_success(
                bp_dir,
                slot_index,
                task_id,
                "",
                socketio,
                agent_cwd=None,
                ws_id=ws_id,
                disposition_override=result.disposition,
                output_appender=lambda _worker: None,
                allow_auto_actions=False,
                run_id=runner.run_id,
            )
        elif result.outcome == "reroute":
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                result.reason or "Shell worker requested blocked disposition",
                socketio,
                output="",
                ws_id=ws_id,
                non_retryable=True,
                run_id=runner.run_id,
            )
        else:
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                result.reason or f"Shell command failed with exit code {completed.returncode}",
                socketio,
                output="",
                ws_id=ws_id,
                non_retryable=False,
                run_id=runner.run_id,
            )
    except RunCancelled:
        _consume_cancelled_run(runner.run_id if runner else run_id)
    except Exception as exc:
        _on_agent_error(
            bp_dir,
            slot_index,
            task_id,
            str(exc),
            socketio,
            ws_id=ws_id,
            run_id=runner.run_id if runner else run_id,
        )
    finally:
        if prepared.body_file:
            try:
                os.unlink(prepared.body_file)
            except OSError:
                pass
        own_run_id = runner.run_id if runner else run_id
        with _process_lock:
            entry = _processes.get((ws_id, slot_index))
            if own_run_id and entry and entry.get("run_id") == own_run_id:
                _processes.pop((ws_id, slot_index), None)


def _parse_shell_result(bp_dir, worker, completed):
    stdout_text = (completed.stdout or "").strip()
    parsed = None
    if stdout_text:
        try:
            candidate = json.loads(stdout_text)
            if isinstance(candidate, dict):
                parsed = candidate
        except json.JSONDecodeError:
            parsed = None

    if completed.returncode == SHELL_WORKER_EXIT_BLOCKED:
        return ShellResult(
            outcome="reroute",
            disposition="blocked",
            reason=_json_reason(parsed) or f"Shell command exited {SHELL_WORKER_EXIT_BLOCKED}",
        )
    if completed.returncode != 0:
        return ShellResult(
            outcome="error",
            reason=_json_reason(parsed) or _shell_exit_reason(completed),
        )

    if not parsed:
        return ShellResult(outcome="success", disposition=None, reason=None, ticket_updates=None)

    disposition = parsed.get("disposition")
    if disposition is not None:
        disposition = str(disposition)
        if not _valid_disposition(bp_dir, disposition):
            return ShellResult(outcome="error", reason=f"Invalid disposition: {disposition}")

    reason = parsed.get("reason")
    if reason is not None and not isinstance(reason, str):
        return ShellResult(outcome="error", reason="Invalid reason in Shell worker result")

    try:
        ticket_updates = _validate_shell_ticket_updates(parsed.get("ticket_updates"))
    except ValueError as exc:
        return ShellResult(outcome="error", reason=str(exc))

    return ShellResult(
        outcome="success",
        disposition=disposition,
        reason=reason,
        ticket_updates=ticket_updates,
    )


def _json_reason(parsed):
    if isinstance(parsed, dict) and isinstance(parsed.get("reason"), str):
        return parsed["reason"]
    return None


def _shell_exit_reason(completed):
    returncode = completed.returncode
    if returncode == 127:
        missing_command = _extract_missing_shell_command(completed.stderr)
        if missing_command:
            return f"Shell command not found: {missing_command} (exit 127)"
        return "Shell command not found (exit 127)"
    return f"Shell command exited {returncode}"


def _extract_missing_shell_command(stderr):
    for line in str(stderr or "").splitlines():
        line = line.strip()
        if not line.endswith(": not found"):
            continue
        candidate = line[: -len(": not found")].rsplit(":", 1)[-1].strip()
        if candidate:
            return candidate
    return None


def _valid_disposition(bp_dir, disposition):
    value = str(disposition or "").strip()
    folded = value.casefold()
    if folded in {"review", "done", "blocked"}:
        return True
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        config = {}
    column_keys = {
        str(col.get("key")) for col in config.get("columns", [])
        if isinstance(col, dict) and col.get("key")
    }
    if value in column_keys:
        return True
    if folded.startswith("worker:"):
        return bool(value[len("worker:"):].strip())
    if folded.startswith("pass:"):
        return value[len("pass:"):].strip().casefold() in {"left", "right", "up", "down", "random"}
    if folded.startswith("random:"):
        return True
    return False


def _configured_column_keys(bp_dir):
    """Return configured task status column keys for the workspace."""
    try:
        config = read_json(os.path.join(bp_dir, "config.json"))
    except Exception:
        config = {}
    return [
        str(col.get("key"))
        for col in config.get("columns", [])
        if isinstance(col, dict) and col.get("key")
    ]


def _fallback_disposition_column(column_keys):
    """Pick a visible column for invalid worker dispositions."""
    keys = list(column_keys or [])
    for candidate in ("blocked", "review", "inbox"):
        if candidate in keys:
            return candidate
    return keys[0] if keys else "blocked"


def _resolve_column_disposition(bp_dir, disposition):
    """Validate a bare disposition column and return (status, warning)."""
    value = str(disposition or "").strip()
    column_keys = _configured_column_keys(bp_dir)
    if value and value in set(column_keys):
        return value, None
    fallback = _fallback_disposition_column(column_keys)
    if value:
        warning = (
            f"Invalid worker disposition '{value}': no matching column exists "
            f"in this workspace. Task moved to '{fallback}' instead."
        )
    else:
        warning = (
            "Invalid worker disposition: no output column configured. "
            f"Task moved to '{fallback}' instead."
        )
    return fallback, warning


def _resolve_worker_requested_status(bp_dir, status):
    """Resolve an agent-requested final status to a real column only."""
    value = str(status or "").strip()
    if not value:
        return None, None
    folded = value.casefold()
    if folded in {"review", "done", "blocked"}:
        return folded, None
    column_keys = _configured_column_keys(bp_dir)
    if value in set(column_keys):
        return value, None
    fallback = _fallback_disposition_column(column_keys)
    return fallback, (
        f"Invalid worker-requested status '{value}': no matching column exists "
        f"in this workspace. Task moved to '{fallback}' instead."
    )


def _is_branch_disposition(disposition):
    """Return True when a disposition routes into the worker graph."""
    folded = str(disposition or "").strip().casefold()
    return (
        folded.startswith("worker:")
        or folded.startswith("pass:")
        or folded.startswith("random:")
    )


def _validate_shell_ticket_updates(updates):
    if updates is None:
        return None
    if not isinstance(updates, dict):
        raise ValueError("ticket_updates must be an object")
    allowed = {"title", "priority", "tags", "body_append"}
    unknown = set(updates) - allowed
    if unknown:
        raise ValueError(f"ticket_updates contains disallowed field: {sorted(unknown)[0]}")
    clean = {}
    if "title" in updates:
        title = str(updates["title"])
        if len(title) > MAX_TITLE:
            raise ValueError("ticket_updates.title is too long")
        clean["title"] = title
    if "priority" in updates:
        priority = str(updates["priority"])
        if priority not in VALID_PRIORITIES:
            raise ValueError("ticket_updates.priority is invalid")
        clean["priority"] = priority
    if "tags" in updates:
        tags = updates["tags"]
        if not isinstance(tags, list):
            raise ValueError("ticket_updates.tags must be a list")
        if len(tags) > MAX_TAGS:
            raise ValueError("ticket_updates.tags has too many entries")
        clean_tags = []
        for tag in tags:
            if not isinstance(tag, str):
                raise ValueError("ticket_updates.tags entries must be strings")
            if len(tag) > MAX_TAG_LEN:
                raise ValueError("ticket_updates.tags contains an overlong tag")
            clean_tags.append(tag)
        clean["tags"] = clean_tags
    if "body_append" in updates:
        body_append = str(updates["body_append"])
        if len(body_append) > MAX_DESCRIPTION:
            raise ValueError("ticket_updates.body_append is too long")
        clean["body_append"] = body_append
    return clean


def _apply_shell_ticket_updates(bp_dir, task_id, updates):
    updates = dict(updates or {})
    body_append = updates.pop("body_append", None)
    if body_append:
        task = task_mod.read_task(bp_dir, task_id)
        body = task.get("body", "") if task else ""
        updates["body"] = body.rstrip() + "\n\n" + body_append + "\n"
    if updates:
        task_mod.update_task(bp_dir, task_id, updates)


def _cap_bytes(text, limit=SHELL_OUTPUT_ARTIFACT_LIMIT):
    data = (text or "").encode("utf-8", errors="replace")
    if len(data) <= limit:
        return data, False, len(data)
    marker = b"\n[bullpen output truncated]\n"
    return data[: max(0, limit - len(marker))] + marker, True, len(data)


def _decode_artifact(data):
    return data.decode("utf-8", errors="replace")


def _shell_worker_run_retention_limit():
    raw = os.environ.get("BULLPEN_WORKER_RUN_RETENTION_PER_TASK")
    if raw is None:
        return SHELL_WORKER_RUN_RETENTION_PER_TASK
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return SHELL_WORKER_RUN_RETENTION_PER_TASK


def _write_shell_artifact(artifact_dir, output_block_id, stream_name, data):
    if not data:
        return None
    os.makedirs(artifact_dir, exist_ok=True)
    path = os.path.join(artifact_dir, f"{output_block_id}.{stream_name}.log")
    atomic_write(path, _decode_artifact(data))
    return path


def _shell_output_block_id(filename):
    for suffix in (".stdout.log", ".stderr.log"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return None


def _prune_shell_worker_runs(artifact_dir):
    keep = _shell_worker_run_retention_limit()
    if keep <= 0 or not os.path.isdir(artifact_dir):
        return
    run_ids = sorted({
        block_id
        for name in os.listdir(artifact_dir)
        for block_id in [_shell_output_block_id(name)]
        if block_id
    })
    stale_ids = set(run_ids[: max(0, len(run_ids) - keep)])
    for name in os.listdir(artifact_dir):
        block_id = _shell_output_block_id(name)
        if block_id not in stale_ids:
            continue
        try:
            os.remove(os.path.join(artifact_dir, name))
        except OSError:
            pass
    try:
        os.rmdir(artifact_dir)
    except OSError:
        pass


def _output_excerpt(text):
    data = (text or "").encode("utf-8", errors="replace")
    if len(data) <= SHELL_OUTPUT_EXCERPT_BYTES * 2:
        return _decode_artifact(data)
    head = data[:SHELL_OUTPUT_EXCERPT_BYTES]
    tail = data[-SHELL_OUTPUT_EXCERPT_BYTES:]
    return _decode_artifact(head) + "\n\n[bullpen middle output omitted]\n\n" + _decode_artifact(tail)


def _append_shell_run_record(bp_dir, task_id, worker, slot_index, result, completed, prepared, duration_ms):
    task = task_mod.read_task(bp_dir, task_id)
    if not task:
        return None

    output_block_id = f"shell-run-{_timestamp_id()}-slot{slot_index}"
    artifact_dir = os.path.join(bp_dir, "logs", "worker-runs", task_id)

    stdout_data, stdout_truncated, stdout_observed = _cap_bytes(completed.stdout)
    stderr_data, stderr_truncated, stderr_observed = _cap_bytes(completed.stderr)
    stdout_path = _write_shell_artifact(
        artifact_dir, output_block_id, "stdout", stdout_data
    )
    stderr_path = _write_shell_artifact(
        artifact_dir, output_block_id, "stderr", stderr_data
    )
    _prune_shell_worker_runs(artifact_dir)

    stdout_rel = (
        os.path.relpath(stdout_path, os.path.dirname(bp_dir)).replace(os.sep, "/")
        if stdout_path
        else ""
    )
    stderr_rel = (
        os.path.relpath(stderr_path, os.path.dirname(bp_dir)).replace(os.sep, "/")
        if stderr_path
        else ""
    )
    timestamp = _now_iso()
    history = _normalize_history_rows(task.get("history") or [])
    row = {
        "timestamp": timestamp,
        "event": "worker_run",
        "worker_type": "shell",
        "worker_name": worker.get("name", "Shell"),
        "worker_slot": slot_index,
        "task_id": task_id,
        "outcome": result.outcome,
        "disposition": result.disposition or worker.get("disposition", "review"),
        "reason": result.reason,
        "exit_code": completed.returncode,
        "duration_ms": duration_ms,
        "delivery": prepared.delivery,
        "delivery_fallback_from": prepared.delivery_fallback_from,
        "stdout_bytes": len(stdout_data),
        "stderr_bytes": len(stderr_data),
        "stdout_observed_bytes": stdout_observed,
        "stderr_observed_bytes": stderr_observed,
        "stdout_truncated": stdout_truncated,
        "stderr_truncated": stderr_truncated,
        "stdout_artifact": stdout_rel,
        "stderr_artifact": stderr_rel,
        "body_excerpt_truncated": False,
        "output_block_id": output_block_id,
    }
    history.append(row)

    body = task.get("body", "")
    marker = "## Worker Output"
    idx = body.find(marker)
    if idx < 0:
        desc_part = body.rstrip()
        meta_part = ""
    else:
        desc_part = body[:idx].rstrip()
        meta_part = body[idx:].rstrip()

    meta_block = _build_shell_metadata_block(
        timestamp, worker, result, completed, prepared, row, stdout_rel, stderr_rel
    )

    def _assemble(desc_block):
        if desc_part:
            new_desc = desc_part + "\n\n" + desc_block
        else:
            new_desc = desc_block
        if meta_part:
            new_meta = meta_part + "\n\n" + meta_block
        else:
            new_meta = f"{marker}\n\n" + meta_block
        return new_desc.rstrip() + "\n\n" + new_meta.rstrip() + "\n"

    desc_block = _build_shell_description_block(timestamp, worker, completed, excerpt=False)
    proposed = _assemble(desc_block)
    if len(proposed.encode("utf-8", errors="replace")) > TASK_BODY_LIMIT:
        row["body_excerpt_truncated"] = True
        desc_block = _build_shell_description_block(timestamp, worker, completed, excerpt=True)
        proposed = _assemble(desc_block)
    if len(proposed.encode("utf-8", errors="replace")) > TASK_BODY_LIMIT:
        desc_block = _build_shell_description_stub(timestamp, worker, row, stdout_rel, stderr_rel)
        proposed = _assemble(desc_block)

    task_mod.update_task(bp_dir, task_id, {
        "history": history,
        "body": proposed,
        "last_stdout": completed.stdout or "",
    })
    return row


def _build_shell_description_block(timestamp, worker, completed, excerpt):
    stdout_text = _output_excerpt(completed.stdout) if excerpt else (completed.stdout or "")
    stderr_text = _output_excerpt(completed.stderr) if excerpt else (completed.stderr or "")
    return (
        f"### {timestamp} - {worker.get('name', 'Shell')} (shell)\n\n"
        "#### stdout\n\n"
        "```text\n"
        f"{stdout_text}\n"
        "```\n\n"
        "#### stderr\n\n"
        "```text\n"
        f"{stderr_text}\n"
        "```\n"
    )


def _build_shell_description_stub(timestamp, worker, row, stdout_rel, stderr_rel):
    return (
        f"### {timestamp} - {worker.get('name', 'Shell')} (shell)\n\n"
        f"stdout bytes: {row['stdout_bytes']} (observed {row['stdout_observed_bytes']})\n"
        f"stderr bytes: {row['stderr_bytes']} (observed {row['stderr_observed_bytes']})\n"
        f"stdout artifact: {stdout_rel or 'empty'}\n"
        f"stderr artifact: {stderr_rel or 'empty'}\n"
        "[Output omitted from ticket body; see artifacts.]\n"
    )


def _build_shell_metadata_block(timestamp, worker, result, completed, prepared, row, stdout_rel, stderr_rel):
    return (
        f"### {timestamp} - {worker.get('name', 'Shell')} (shell)\n\n"
        f"Outcome: {result.outcome}\n"
        f"Disposition: {result.disposition or worker.get('disposition', 'review')}\n"
        f"Reason: {result.reason or 'none'}\n"
        f"Exit code: {completed.returncode}\n"
        f"Duration: {row['duration_ms'] / 1000:.3f}s\n"
        f"Delivery: {prepared.delivery}\n"
        f"stdout artifact: {stdout_rel or 'empty'}\n"
        f"stderr artifact: {stderr_rel or 'empty'}\n"
    )


def is_non_retryable_provider_error(provider, *texts):
    """Return True when provider output indicates retrying will not help."""
    provider = (provider or "").strip().lower()
    haystack = "\n".join([t for t in texts if isinstance(t, str)]).lower()
    if not haystack:
        return False

    if provider == "antigravity":
        phrases = (
            "requested entity was not found",
            "modelnotfound",
            "model_not_found",
            "model not found",
            "unknown model",
            "invalid model",
            "not authenticated",
            "authentication",
            "authentication failed",
            "unauthorized",
            "oauth",
            "log in",
            "login",
            "permission_denied",
            "permission denied",
            "forbidden",
            "failed to install antigravity mcp plugin",
        )
        return any(phrase in haystack for phrase in phrases) or ("404" in haystack and "model" in haystack)

    if provider == "opencode":
        phrases = (
            "provider.no-route",
            "model unavailable:",
            "no endpoints found that support tool use",
            "model not found",
            "unknown model",
            "invalid model",
            "not authenticated",
            "authentication failed",
            "api key",
            "statuscode\":404",
            "status code 404",
        )
        return any(phrase in haystack for phrase in phrases)

    return False


def _provider_non_retryable_message(provider, *texts):
    provider = (provider or "").strip().lower()
    haystack = "\n".join([t for t in texts if isinstance(t, str)]).lower()
    if provider == "antigravity":
        if (
            "requested entity was not found" in haystack
            or "modelnotfound" in haystack
            or "model_not_found" in haystack
            or "model not found" in haystack
            or "unknown model" in haystack
            or "invalid model" in haystack
            or ("404" in haystack and "model" in haystack)
        ):
            return "Antigravity CLI did not accept the selected model. Choose a listed Antigravity model or an exact `agy models` name."
        if (
            "not authenticated" in haystack
            or "authentication" in haystack
            or "authentication failed" in haystack
            or "unauthorized" in haystack
            or "oauth" in haystack
            or "log in" in haystack
            or "login" in haystack
        ):
            return "Antigravity CLI is not authenticated. Authenticate with `agy` in a terminal and retry."
        if (
            "permission_denied" in haystack
            or "permission denied" in haystack
            or "forbidden" in haystack
        ):
            return "Antigravity CLI reported permission denied. Check the selected model and account access."
        if "failed to install antigravity mcp plugin" in haystack:
            return "Antigravity could not load the Bullpen MCP plugin. Restart Bullpen and retry."
    return "Provider reported a non-retryable error."


def get_output_buffer(ws_id, slot_index):
    """Return the output buffer entry for a running process, or None."""
    with _process_lock:
        return _processes.get((ws_id, slot_index))


def _coerce_non_negative_int(value):
    """Convert value to non-negative int or return None."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return n


def _observe_provider_failure(adapter, line, proc, force_fail_message, stream="stdout"):
    if force_fail_message[0] is not None:
        return

    candidate = line
    if adapter.name == "opencode" and stream == "stdout":
        try:
            event = json.loads((line or "").strip())
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(event, dict) or event.get("type") != "error":
            return
        # OpenCode multiplexes primary and auxiliary requests (including title
        # generation) onto the same session error stream without identifying
        # the request that failed.  Let parse_output() decide the final result
        # after seeing the complete stream rather than terminating a healthy
        # primary request early.
        return

    if not is_non_retryable_provider_error(adapter.name, candidate):
        return
    force_fail_message[0] = (
        candidate
        if adapter.name == "opencode" and stream == "stdout"
        else _provider_non_retryable_message(adapter.name, candidate)
    )
    if proc.poll() is None:
        try:
            _terminate_proc(proc)
        except OSError:
            pass


def _apply_forced_provider_failure(result, error_message):
    if not error_message:
        return result
    return {
        "success": False,
        "output": result.get("output", ""),
        "error": error_message,
        "usage": result.get("usage", {}),
    }


def _run_agent(bp_dir, slot_index, task_id, argv, prompt, adapter, timeout, workspace, socketio, ws_id=None, worktree_info=None, run_id=None, model=None):
    """Run agent subprocess with streaming stdout and handle completion."""
    runner = None
    env = None
    env_cleanup_path = None
    started = time.monotonic()
    delegation = DelegationCounter(adapter.name)
    live_usage = {}
    step_usage = {}
    pass_recorded = False
    deferred_timer = [None]

    def _record_pass(outcome, usage=None):
        nonlocal pass_recorded
        with _write_lock:
            if pass_recorded or (
                outcome != "cancelled" and _run_is_cancelled(runner.run_id if runner else run_id)
            ):
                return False
            pass_recorded = True
            if deferred_timer[0] is not None:
                deferred_timer[0].cancel()
            entry = build_usage_entry(
                source="worker",
                provider=adapter.name,
                model=model,
                slot=slot_index,
                usage=usage or step_usage or live_usage,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                outcome=outcome,
                delegation_count=delegation.count,
            )
            task = task_mod.read_task(bp_dir, task_id)
            if task:
                task_mod.update_task(bp_dir, task_id, build_usage_update(task, entry))
            return True

    try:
        force_fail_message = [None]
        last_live_tokens = [None]
        last_live_emit_at = [0.0]

        def _emit_live_task_update(tokens):
            """Emit a live task snapshot with updated metrics."""
            if pass_recorded:
                return
            task = task_mod.read_task(bp_dir, task_id)
            if not task or task.get("status") != "in_progress":
                return
            base_tokens = _coerce_non_negative_int(task.get("tokens")) or 0
            task["tokens"] = base_tokens + tokens
            _ws_emit(socketio, "task:updated", task, ws_id)
            last_live_tokens[0] = tokens
            last_live_emit_at[0] = time.time()

        def _deferred_emit():
            """Fire the pending token update after the throttle interval."""
            deferred_timer[0] = None
            tokens = usage_to_legacy_tokens(live_usage)
            if tokens <= 0:
                return
            if last_live_tokens[0] is not None and tokens == last_live_tokens[0]:
                return
            _emit_live_task_update(tokens)

        def _observe_usage(event):
            nonlocal live_usage, step_usage
            live_update = extract_stream_usage_event(adapter.name, event)
            if not live_update:
                return

            if adapter.name == "opencode":
                # OpenCode reports step deltas. Keep their sum if a timeout
                # prevents the adapter from parsing the final output.
                step_usage = merge_usage_dicts(step_usage, live_update)
            live_usage = merge_usage_max(live_usage, live_update)
            if not socketio:
                return
            tokens = usage_to_legacy_tokens(live_usage)
            if tokens <= 0:
                return

            if last_live_tokens[0] is not None and tokens == last_live_tokens[0]:
                return

            now = time.time()
            elapsed = now - last_live_emit_at[0]
            if elapsed < LIVE_TOKEN_EMIT_INTERVAL_SECONDS:
                # Throttled — schedule a deferred emit so this update is not lost.
                if deferred_timer[0] is None:
                    delay = LIVE_TOKEN_EMIT_INTERVAL_SECONDS - elapsed
                    t = threading.Timer(delay, _deferred_emit)
                    t.daemon = True
                    deferred_timer[0] = t
                    t.start()
                return

            # Cancel any pending deferred emit — we're emitting now.
            if deferred_timer[0] is not None:
                deferred_timer[0].cancel()
                deferred_timer[0] = None

            _emit_live_task_update(tokens)

        try:
            prepared_env = adapter.prepare_env(workspace, bp_dir=bp_dir, task_id=task_id)
            if isinstance(prepared_env, tuple):
                env, env_cleanup_path = prepared_env
            else:
                env = prepared_env
            stdin_text = prompt if adapter.prompt_via_stdin() else None
            def _observe_agent_line(line, stream, proc):
                if stream == "stdout":
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = None
                    if isinstance(event, dict):
                        delegation.observe(event)
                        _observe_usage(event)
                _observe_provider_failure(adapter, line, proc, force_fail_message, stream)

            runner = SubprocessRunner(
                bp_dir=bp_dir,
                slot_index=slot_index,
                task_id=task_id,
                argv=argv,
                cwd=workspace,
                env=env,
                stdin_text=stdin_text,
                timeout=timeout,
                socketio=socketio,
                ws_id=ws_id,
                line_formatter=adapter.format_stream_line,
                line_observer=_observe_agent_line,
                worktree_info=worktree_info,
                run_id=run_id,
                record_cancellation=lambda: _record_pass("cancelled"),
            )
            completed = runner.run()
        except FileNotFoundError:
            _record_pass("failure")
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                adapter.unavailable_message(),
                socketio,
                ws_id=ws_id,
                non_retryable=True,
                max_retries_override=0,
                run_id=runner.run_id if runner else run_id,
                worktree_info=worktree_info,
            )
            return

        stderr = completed.stderr

        if completed.timed_out:
            _record_pass("timeout")
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                "Agent timed out",
                socketio,
                ws_id=ws_id,
                run_id=runner.run_id if runner else run_id,
                worktree_info=worktree_info,
            )
            return

        stdout = completed.stdout
        exit_code = completed.returncode
        result = adapter.parse_output(stdout, stderr, exit_code)
        result = _apply_forced_provider_failure(result, force_fail_message[0])
        if not _record_pass("success" if result["success"] else "failure", result.get("usage")):
            _consume_cancelled_run(runner.run_id)
            return

        # Log the invocation
        _write_log(bp_dir, slot_index, task_id, prompt, result)

        # Emit final output so focus view always has complete data
        if socketio:
            final_lines = [l.rstrip("\n") for l in completed.combined_lines]
            _ws_emit(socketio, "worker:output:done", {"slot": slot_index, "lines": final_lines}, ws_id)

        if result["success"]:
            _on_agent_success(
                bp_dir,
                slot_index,
                task_id,
                result["output"],
                socketio,
                workspace,
                ws_id,
                run_id=runner.run_id if runner else run_id,
                worktree_info=worktree_info,
            )
        else:
            error_text = result.get("error", "Unknown error")
            output_text = result.get("output", "")
            _on_agent_error(
                bp_dir,
                slot_index,
                task_id,
                error_text,
                socketio,
                output_text,
                ws_id,
                non_retryable=is_non_retryable_provider_error(
                    adapter.name, error_text, "" if adapter.name == "opencode" else output_text, stderr,
                ),
                run_id=runner.run_id if runner else run_id,
                worktree_info=worktree_info,
            )

    except RunCancelled:
        # Stopped before launch: the Stop handler had no process or worktree
        # details to clean up, so this run does it.
        _consume_cancelled_run(runner.run_id if runner else run_id)
        if worktree_info:
            try:
                _cleanup_run_worktree(bp_dir, task_id, worktree_info)
            except Exception:
                logging.exception("worktree cleanup after cancelled start failed for %s", task_id)
    except Exception as e:
        _record_pass("failure")
        _on_agent_error(
            bp_dir,
            slot_index,
            task_id,
            str(e),
            socketio,
            ws_id=ws_id,
            run_id=runner.run_id if runner else run_id,
            worktree_info=worktree_info,
        )
    finally:
        if deferred_timer[0] is not None:
            deferred_timer[0].cancel()
        if env_cleanup_path:
            try:
                adapter.finalize_env(env, env_cleanup_path)
            except Exception:
                logging.exception("adapter.finalize_env failed for %s", adapter.name)
            shutil.rmtree(env_cleanup_path, ignore_errors=True)
        own_run_id = runner.run_id if runner else run_id
        with _process_lock:
            entry = _processes.get((ws_id, slot_index))
            if own_run_id and entry and entry.get("run_id") == own_run_id:
                _processes.pop((ws_id, slot_index), None)
        # Clean up temp MCP config file if one was generated
        for i, arg in enumerate(argv):
            if arg == "--mcp-config" and i + 1 < len(argv):
                try:
                    os.unlink(argv[i + 1])
                except OSError:
                    pass
                break


def _pass_to_direction(bp_dir, slot_index, task_id, direction, layout, socketio, ws_id):
    """Pass a task to the worker in the given direction (up/down/left/right).

    Direction "random" picks uniformly from the four directions that have a worker
    neighbor; if none exist the task moves to Blocked. If no worker occupies the
    adjacent coordinate or the target is out of bounds, the task moves to Blocked.
    """
    config = read_json(os.path.join(bp_dir, "config.json"))
    grid = config.get("grid", {})
    try:
        cols = int(grid.get("cols", 4) or 4)
    except (TypeError, ValueError):
        cols = 4
    if cols <= 0:
        cols = 4

    slots = layout.get("slots", [])
    worker = slots[slot_index] if slot_index < len(slots) else None
    if worker:
        try:
            row = int(worker.get("row", slot_index // cols))
            col = int(worker.get("col", slot_index % cols))
        except (TypeError, ValueError):
            row = slot_index // cols
            col = slot_index % cols
    else:
        row = slot_index // cols
        col = slot_index % cols

    if direction == "random":
        def _neighbor_has_ticket_worker(tr, tc):
            for i, candidate in enumerate(slots):
                if not candidate:
                    continue
                if not _worker_accepts_ticket(candidate):
                    continue
                try:
                    cr = int(candidate.get("row", i // cols))
                    cc = int(candidate.get("col", i % cols))
                except (TypeError, ValueError):
                    cr = i // cols
                    cc = i % cols
                if cr == tr and cc == tc:
                    return True
            return False

        candidates = []
        for d, (dr, dc) in (("up", (-1, 0)), ("down", (1, 0)), ("left", (0, -1)), ("right", (0, 1))):
            if _neighbor_has_ticket_worker(row + dr, col + dc):
                candidates.append(d)

        if not candidates:
            task = task_mod.read_task(bp_dir, task_id)
            msg = "\n\n**Pass random direction: no ticket worker in any direction.** Task moved to blocked.\n"
            body = (task.get("body", "") if task else "") + msg
            task_mod.update_task(bp_dir, task_id, {
                "status": "blocked",
                "assigned_to": "",
                "body": body,
            })
            _save_layout(bp_dir, layout)
            if socketio:
                _ws_emit(socketio, "toast", {
                    "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: no neighbor ticket worker in any direction",
                    "level": "warning",
                }, ws_id)
            return

        direction = random.choice(candidates)

    if direction == "up":
        target_row, target_col = row - 1, col
    elif direction == "down":
        target_row, target_col = row + 1, col
    elif direction == "left":
        target_row, target_col = row, col - 1
    elif direction == "right":
        target_row, target_col = row, col + 1
    else:
        target_row, target_col = -1, -1

    task = task_mod.read_task(bp_dir, task_id)
    limit = 100000
    if not (-limit <= target_row <= limit and -limit <= target_col <= limit):
        msg = f"\n\n**Pass {direction}: no slot in that direction.** Task moved to blocked.\n"
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: no worker {direction}",
                "level": "warning",
            }, ws_id)
        return

    target_slot = None
    target_worker = None
    for i, candidate in enumerate(slots):
        if not candidate:
            continue
        try:
            candidate_row = int(candidate.get("row", i // cols))
            candidate_col = int(candidate.get("col", i % cols))
        except (TypeError, ValueError):
            candidate_row = i // cols
            candidate_col = i % cols
        if candidate_row == target_row and candidate_col == target_col:
            target_slot = i
            target_worker = candidate
            break

    # Empty slot → blocked
    if not target_worker:
        msg = f"\n\n**Pass {direction}: no worker at target slot.** Task moved to blocked.\n"
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: no worker {direction}",
                "level": "warning",
            }, ws_id)
        return

    if not _worker_accepts_ticket(target_worker):
        msg = f"\n\n**Pass {direction}: target worker cannot accept tickets.** Task moved to blocked.\n"
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: {_worker_ticket_target_error(target_worker)}",
                "level": "warning",
            }, ws_id)
        return

    # Hand off to the target worker
    depth = task.get("handoff_depth", 0) if task else 0
    if _handoff_depth_limit_reached(depth):
        msg = _handoff_depth_block_message()
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: handoff depth exceeded",
                "level": "warning",
            }, ws_id)
        return

    task_mod.update_task(bp_dir, task_id, {"handoff_depth": depth + 1})
    _save_layout(bp_dir, layout)
    assign_task(
        bp_dir,
        target_slot,
        task_id,
        socketio,
        ws_id,
        preserve_handoff_depth=True,
    )


def _on_agent_success(
    bp_dir,
    slot_index,
    task_id,
    output,
    socketio,
    agent_cwd=None,
    ws_id=None,
    disposition_override=None,
    output_appender=None,
    allow_auto_actions=True,
    run_id=None,
    worktree_info=None,
):
    """Handle successful agent completion."""
    if _consume_cancelled_run(run_id):
        return
    cleanup_pending = bool(worktree_info)
    try:
        with _write_lock:
            layout = _load_layout(bp_dir)
            worker = layout["slots"][slot_index]
            if not worker:
                return

            _finalize_task_time(bp_dir, task_id)

            # Append output to task. Shell workers write structured Worker Output
            # blocks before entering this shared success path.
            if output_appender:
                output_appender(worker)
            else:
                _append_output(bp_dir, task_id, worker, output)

            branch_name = worktree_info.get("branch_name") if worktree_info else None
            commit_hash = None
            pr_url = None

            # Auto-commit if enabled
            if allow_auto_actions and _auto_actions_allowed(worker) and worker.get("auto_commit") and agent_cwd:
                task = task_mod.read_task(bp_dir, task_id)
                task_title = task.get("title", "untitled") if task else "untitled"
                commit_hash = _auto_commit(agent_cwd, task_title, task_id)
                if commit_hash:
                    _append_output(bp_dir, task_id, worker, f"Commit: {commit_hash}")

                    # Auto-PR if enabled (requires worktree + auto-commit)
                    if worker.get("auto_pr") and worker.get("use_worktree"):
                        branch_name = branch_name or f"bullpen/{task_id}"
                        pr_url = _auto_pr(agent_cwd, task_title, task_id, branch_name)
                        _append_output(bp_dir, task_id, worker, f"PR: {pr_url}")

            _persist_git_metadata(
                bp_dir,
                task_id,
                branch_name=branch_name,
                commit_hash=commit_hash,
                pr_url=pr_url,
            )

        if cleanup_pending:
            _cleanup_run_worktree(bp_dir, task_id, worktree_info)
            cleanup_pending = False

        with _write_lock:
            layout = _load_layout(bp_dir)
            worker = layout["slots"][slot_index]
            if not worker:
                return

            # Remove from queue
            queue = worker.get("task_queue", [])
            if queue and queue[0] == task_id:
                queue.pop(0)

            # Disposition: move task to target column or hand off to another worker
            task = task_mod.read_task(bp_dir, task_id)
            worker_requested_status = (task or {}).get("worker_requested_status")
            requested_status_warning = None
            disposition = disposition_override or worker.get("disposition", "review")
            if (
                worker_requested_status
                and not disposition_override
                and not _is_branch_disposition(disposition)
            ):
                disposition, requested_status_warning = _resolve_worker_requested_status(
                    bp_dir,
                    worker_requested_status,
                )
            handed_off = False
            if disposition.startswith("worker:"):
                target_name = disposition[len("worker:"):].strip()
                # Set worker idle BEFORE handoff (which saves its own layout)
                _mark_worker_idle(worker)
                _handoff_to_worker(bp_dir, task_id, target_name, layout, socketio, ws_id)
                handed_off = True
            elif disposition.startswith("pass:"):
                direction = disposition[len("pass:"):]
                _mark_worker_idle(worker)
                _pass_to_direction(bp_dir, slot_index, task_id, direction, layout, socketio, ws_id)
                handed_off = True
            elif disposition.startswith("random:"):
                target_name = disposition[len("random:"):].strip()
                _mark_worker_idle(worker)
                _pass_to_random_worker(bp_dir, slot_index, task_id, target_name, layout, socketio, ws_id)
                handed_off = True
            else:
                if requested_status_warning:
                    invalid_disposition_warning = requested_status_warning
                else:
                    disposition, invalid_disposition_warning = _resolve_column_disposition(bp_dir, disposition)
                if invalid_disposition_warning:
                    _append_output(bp_dir, task_id, worker, f"[CONFIG] {invalid_disposition_warning}")
                    if socketio:
                        task = task_mod.read_task(bp_dir, task_id)
                        _ws_emit(socketio, "toast", {
                            "message": (
                                f"Task \"{task.get('title', task_id) if task else task_id}\" "
                                f"moved to {disposition}: invalid worker output column"
                            ),
                            "level": "warning",
                        }, ws_id)
                task_mod.update_task(bp_dir, task_id, {
                    "status": disposition,
                    "assigned_to": "",
                    "handoff_depth": 0,
                    "worker_requested_status": "",
                })

            if not handed_off:
                # Set worker idle and save (handoff path already did this)
                _mark_worker_idle(worker)
                _save_layout(bp_dir, layout)

            if socketio:
                task = task_mod.read_task(bp_dir, task_id)
                # Reload layout after potential handoff to get current state
                layout = _load_layout(bp_dir) if handed_off else layout
                _ws_emit(socketio, "task:updated", task, ws_id)
                _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)
                _ws_emit(socketio, "files:changed", {}, ws_id)

            has_more = queue and worker.get("activation") in ("on_drop", "on_queue")
            disposition_status = None if handed_off else disposition

        # Outside lock to avoid deadlock with start_worker / assign_task
        if has_more:
            start_worker(bp_dir, slot_index, socketio, ws_id)
        else:
            # Idle refill: if this on_queue worker's queue is empty, look for more
            _refill_from_watch_column(bp_dir, slot_index, socketio, ws_id)

        # Notify watchers of the disposition column (e.g. worker A finishes → "review",
        # worker B watches "review" → auto-claims)
        if disposition_status:
            check_watch_columns(bp_dir, disposition_status, socketio, ws_id)
        drain_runnable_queues(bp_dir, socketio, ws_id)
    except Exception as exc:
        _on_agent_error(
            bp_dir,
            slot_index,
            task_id,
            str(exc),
            socketio,
            ws_id=ws_id,
            non_retryable=True,
            max_retries_override=0,
            run_id=run_id,
            worktree_info=worktree_info if cleanup_pending else None,
        )


def _handoff_to_worker(bp_dir, task_id, target_name, layout, socketio, ws_id):
    """Hand off a completed task to another worker by name (weak binding)."""
    task = task_mod.read_task(bp_dir, task_id)
    depth = task.get("handoff_depth", 0) if task else 0

    if _handoff_depth_limit_reached(depth):
        msg = _handoff_depth_block_message()
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id)}\" blocked: handoff depth exceeded",
                "level": "warning",
            }, ws_id)
        return

    def block(message, toast_message):
        body = (task.get("body", "") if task else "") + message
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": toast_message,
                "level": "warning",
            }, ws_id)

    # Find target worker by name (case-insensitive, whitespace-insensitive)
    target_slot = None
    normalized_target = _normalize_worker_name(target_name)
    for i, slot in enumerate(layout.get("slots", [])):
        if slot and _normalize_worker_name(slot.get("name")) == normalized_target:
            target_slot = i
            break

    if target_slot is None:
        block(
            f"\n\n**Handoff target \"{target_name}\" not found.** Task moved to blocked.\n",
            f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: worker \"{target_name}\" not found",
        )
        return

    target_worker = layout["slots"][target_slot]
    if not _worker_accepts_ticket(target_worker):
        block(
            f"\n\n**Handoff target \"{target_name}\" cannot accept tickets.** Task moved to blocked.\n",
            f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: {_worker_ticket_target_error(target_worker)}",
        )
        return

    # Increment depth and hand off
    task_mod.update_task(bp_dir, task_id, {"handoff_depth": depth + 1})
    # Save layout before assign_task (which reloads it)
    _save_layout(bp_dir, layout)
    assign_task(
        bp_dir,
        target_slot,
        task_id,
        socketio,
        ws_id,
        preserve_handoff_depth=True,
    )


def _pass_to_random_worker(bp_dir, slot_index, task_id, target_name, layout, socketio, ws_id):
    """Pass a completed task to a random worker whose name matches target_name.

    Blank target_name matches any worker. The sender is excluded from candidates.
    If no candidate exists, the task moves to Blocked.
    """
    task = task_mod.read_task(bp_dir, task_id)
    depth = task.get("handoff_depth", 0) if task else 0

    if _handoff_depth_limit_reached(depth):
        msg = _handoff_depth_block_message()
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: handoff depth exceeded",
                "level": "warning",
            }, ws_id)
        return

    candidates = []
    normalized_target = _normalize_worker_name(target_name)
    for i, slot in enumerate(layout.get("slots", [])):
        if not slot or i == slot_index:
            continue
        if not _worker_accepts_ticket(slot):
            continue
        if not normalized_target or _normalize_worker_name(slot.get("name")) == normalized_target:
            candidates.append(i)

    if not candidates:
        label = f"matching \"{target_name}\"" if target_name else "available"
        msg = f"\n\n**Random pass: no worker {label}.** Task moved to blocked.\n"
        body = (task.get("body", "") if task else "") + msg
        task_mod.update_task(bp_dir, task_id, {
            "status": "blocked",
            "assigned_to": "",
            "body": body,
        })
        _save_layout(bp_dir, layout)
        if socketio:
            _ws_emit(socketio, "toast", {
                "message": f"Task \"{task.get('title', task_id) if task else task_id}\" blocked: no random worker {label}",
                "level": "warning",
            }, ws_id)
        return

    idle_candidates = [
        i for i in candidates
        if layout["slots"][i].get("state") == "idle"
        and not layout["slots"][i].get("task_queue")
        and not layout["slots"][i].get("paused")
    ]
    target_slot = random.choice(idle_candidates or candidates)
    task_mod.update_task(bp_dir, task_id, {"handoff_depth": depth + 1})
    _save_layout(bp_dir, layout)
    assign_task(
        bp_dir,
        target_slot,
        task_id,
        socketio,
        ws_id,
        preserve_handoff_depth=True,
    )


def _on_agent_error(
    bp_dir,
    slot_index,
    task_id,
    error_msg,
    socketio,
    output="",
    ws_id=None,
    non_retryable=False,
    max_retries_override=None,
    run_id=None,
    worktree_info=None,
):
    """Handle agent failure. Retry or block."""
    if _consume_cancelled_run(run_id):
        return
    if worktree_info:
        try:
            _cleanup_run_worktree(bp_dir, task_id, worktree_info)
        except Exception as cleanup_exc:
            error_msg = f"{error_msg}\nWorktree cleanup failed: {cleanup_exc}"
            non_retryable = True
            max_retries_override = 0
    should_retry = False
    retry_delay = 0
    should_advance = False
    retry_task_updated = None

    with _write_lock:
        try:
            layout = _load_layout(bp_dir)
        except LayoutRecoveryRequired:
            return
        worker = layout["slots"][slot_index]
        if not worker:
            return

        # If the task was removed from the queue externally (e.g. a human
        # dragged it out of in_progress mid-run), skip retry — otherwise
        # start_worker would find an empty queue and create a spurious
        # auto-task. Agent self-updates no longer trigger yank (see
        # on_task_update in events.py), so this path is rare.
        queue = worker.get("task_queue", [])
        if task_id not in queue:
            return

        max_retries = worker.get("max_retries", 1) if max_retries_override is None else max_retries_override
        task = task_mod.read_task(bp_dir, task_id)
        if not task:
            return

        # Count existing retries from history
        history = _normalize_history_rows(task.get("history", []))
        retry_count = sum(1 for h in history if h.get("event") == "retry")

        if (not non_retryable) and retry_count < max_retries:
            # Retry with backoff
            _finalize_task_time(bp_dir, task_id)
            retry_delay = 5 * (retry_count + 1)
            history.append({
                "timestamp": _now_iso(),
                "event": "retry",
                "detail": _history_detail_single_line(error_msg),
            })
            retry_message = f"[RETRYING in {retry_delay}s] {error_msg}"
            if output:
                _append_output(bp_dir, task_id, worker, f"{retry_message}\n\n{output}")
            else:
                _append_output(bp_dir, task_id, worker, retry_message)
            task_mod.update_task(bp_dir, task_id, {"history": history})
            retry_task_updated = task_mod.read_task(bp_dir, task_id)
            _set_worker_retry_state(
                worker,
                retry_delay=retry_delay,
                retry_attempt=retry_count + 1,
                retry_max=max_retries,
                error_msg=error_msg,
            )
            _save_layout(bp_dir, layout)

            if socketio:
                _ws_emit(socketio, "task:updated", retry_task_updated, ws_id)
                _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)

            should_retry = True
        else:
            # Max retries exceeded — block task
            _finalize_task_time(bp_dir, task_id)
            queue = worker.get("task_queue", [])
            if queue and queue[0] == task_id:
                queue.pop(0)

            if output:
                _append_output(bp_dir, task_id, worker, f"[BLOCKED] {error_msg}\n\n{output}")
            else:
                _append_output(bp_dir, task_id, worker, f"[BLOCKED] {error_msg}")

            task_mod.update_task(bp_dir, task_id, {
                "status": "blocked",
                "assigned_to": "",
                "worker_requested_status": "",
            })

            _mark_worker_idle(worker)
            _save_layout(bp_dir, layout)

            if socketio:
                task = task_mod.read_task(bp_dir, task_id)
                _ws_emit(socketio, "task:updated", task, ws_id)
                _ws_emit(socketio, "layout:updated", layout, ws_id, bp_dir=bp_dir)

            should_advance = queue and worker.get("activation") in ("on_drop", "on_queue")

    # Schedule retry or advance outside lock
    if should_retry:
        threading.Thread(
            target=_retry_worker_after_delay,
            args=(bp_dir, slot_index, task_id, retry_delay, socketio, ws_id),
            daemon=True,
        ).start()
    elif should_advance:
        start_worker(bp_dir, slot_index, socketio, ws_id)
    else:
        # Idle refill for on_queue workers with empty queue
        _refill_from_watch_column(bp_dir, slot_index, socketio, ws_id)

    # Notify watchers of "blocked" column (unlikely but consistent)
    if not should_retry:
        check_watch_columns(bp_dir, "blocked", socketio, ws_id)
        drain_runnable_queues(bp_dir, socketio, ws_id)


def _retry_worker_after_delay(bp_dir, slot_index, task_id, retry_delay, socketio=None, ws_id=None):
    """Retry a failed worker only if it is still waiting on the same task."""
    time.sleep(max(0, retry_delay))
    repaired_layout = None
    with _write_lock:
        try:
            layout = _load_layout(bp_dir)
        except LayoutRecoveryRequired:
            return
        slots = layout.get("slots", [])
        if slot_index >= len(slots):
            return
        worker = slots[slot_index]
        if not worker or worker.get("state") != "retrying":
            return
        queue = worker.get("task_queue", [])
        task = task_mod.read_task(bp_dir, task_id)
        retry_is_current = (
            bool(queue)
            and queue[0] == task_id
            and task is not None
            and str(task.get("assigned_to")) == str(slot_index)
        )
        if not retry_is_current:
            # A task can be moved or deleted during the backoff window.  Do
            # not leave the worker permanently `retrying` when that happens.
            for slot in slots:
                if not slot:
                    continue
                slot_queue = slot.get("task_queue", [])
                while task_id in slot_queue:
                    slot_queue.remove(task_id)
            _mark_worker_idle(worker)
            _save_layout(bp_dir, layout)
            repaired_layout = layout

    if repaired_layout is not None:
        if socketio:
            _ws_emit(socketio, "layout:updated", repaired_layout, ws_id, bp_dir=bp_dir)
        drain_runnable_queues(bp_dir, socketio, ws_id)
        return
    start_worker(bp_dir, slot_index, socketio, ws_id, expected_task_id=task_id)


def _append_output(bp_dir, task_id, worker, output):
    """Append agent output to task under ## Agent Output heading."""
    output = str(output or "")
    if not output.strip():
        return
    task = task_mod.read_task(bp_dir, task_id)
    if not task:
        return

    body = task.get("body", "")
    timestamp = _now_iso()
    worker_name = worker.get("name", "Agent")
    provider = str(worker.get("agent") or worker.get("type") or "worker")
    model = str(worker.get("model") or "").strip()
    agent_info = f"{provider}/{model}" if model else provider

    header = f"\n### {timestamp} — {worker_name} ({agent_info})\n\n"

    # Cap output at 50KB
    if len(output) > 50000:
        output = output[:50000] + "\n\n[Output truncated at 50KB]"

    if "## Agent Output" not in body:
        body = body.rstrip() + "\n\n## Agent Output\n"

    body += header + output + "\n"

    task_mod.update_task(bp_dir, task_id, {"body": body})


def _write_log(bp_dir, slot_index, task_id, prompt, result):
    """Write an agent invocation log."""
    logs_dir = os.path.join(bp_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)

    # Enforce max 100 log files per slot
    prefix = f"slot-{slot_index}-"
    existing = sorted(f for f in os.listdir(logs_dir) if f.startswith(prefix))
    while len(existing) >= 100:
        os.remove(os.path.join(logs_dir, existing.pop(0)))

    timestamp = _now_iso().replace(":", "-")
    log_name = f"{prefix}{timestamp}.log"
    log_path = os.path.join(logs_dir, log_name)

    # Truncate prompt in log
    log_prompt = prompt[:500] + "..." if len(prompt) > 500 else prompt

    output_text = result.get('output', '')
    content = f"Task: {task_id}\nTimestamp: {_now_iso()}\nSuccess: {result['success']}\n"
    if "completion_reason" in result:
        content += f"Completion reason: {result.get('completion_reason') or 'missing'}\n"
    content += f"Output length: {len(output_text)} chars\n\n"
    content += f"--- Prompt (truncated) ---\n{log_prompt}\n\n"
    content += f"--- Output ---\n{output_text}\n"
    if result.get("error"):
        content += f"\n--- Error ---\n{result['error']}\n"

    atomic_write(log_path, content)
