"""Project-local layout history and explicit offline recovery."""

import fcntl
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from server.locks import write_lock
from server.persistence import atomic_write, read_frontmatter, read_json, write_json

BACKUP_DIR = "layout-backups"
HISTORY_LIMIT = 10
RECOVERY_PAUSE = "layout_recovery_paused"
RECOVERY_EPOCH = "_layout_recovery_epoch"
SNAPSHOT_NAME = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{32}\.json")
SLOT_DISPATCH_FIELDS = {
    "state", "task_queue", "started_at", "last_trigger_time", "last_value_trigger_time",
    "retry_at", "retry_delay_seconds", "retry_attempt", "retry_max", "retry_error",
    "stop_hold_task_id",
}
SLOT_RUNTIME_FIELDS = SLOT_DISPATCH_FIELDS | {
    "updated_at", "formula_updated_at", "formula_state", "resolved_value_type", "history",
}
LAYOUT_RUNTIME_FIELDS = {
    "workspace_revision", "_formula_trigger_outbox", "_formula_trigger_dead_letters",
    "calculation", RECOVERY_EPOCH,
}
log = logging.getLogger(__name__)


class LayoutError(ValueError):
    """A layout or its history needs operator attention."""


class LayoutRecoveryRequired(LayoutError):
    """The live layout is missing, unreadable, or invalid."""


def lock_workspace(bp_dir, *, offline=False):
    """Hold a shared server lease, or require exclusive access for recovery."""
    fd = os.open(bp_dir, os.O_RDONLY)
    try:
        mode = fcntl.LOCK_EX if offline else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return fd
    except BlockingIOError as exc:
        os.close(fd)
        raise LayoutError("Stop Bullpen for this project before running offline recovery.") from exc
    except BaseException:
        os.close(fd)
        raise


def _validate_layout(layout):
    slots = layout.get("slots") if isinstance(layout, dict) else None
    if not isinstance(slots, list) or any(
        slot is not None and not isinstance(slot, dict) for slot in slots
    ):
        raise ValueError("expected an object with a slots array of workers or nulls")
    return layout


def _decode_layout(content):
    def reject_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    return _validate_layout(json.loads(content, parse_constant=reject_constant))


def _read_live(bp_dir):
    path = Path(bp_dir) / "layout.json"
    try:
        content = path.read_bytes()
        return content, _decode_layout(content)
    except (OSError, ValueError) as exc:
        log.error("Layout recovery required for %s (%s)", bp_dir, type(exc).__name__)
        raise LayoutRecoveryRequired(
            "Layout recovery required. Stop Bullpen and use the offline layout recovery CLI."
        ) from exc


def read_layout(bp_dir):
    return _read_live(bp_dir)[1]


def _slot_configuration(slots):
    # Value worker materializations are data. Definitions, policies and location
    # belong to the worker configuration.
    return [
        {key: value for key, value in slot.items()
         if key not in SLOT_RUNTIME_FIELDS and not (key == "value" and slot.get("type") == "value")}
        if slot is not None else None
        for slot in slots
    ]


def _configuration(layout, config):
    from server.worker_types import normalize_layout

    return _slot_configuration(normalize_layout(layout, config=config)["slots"])


def _backup_dir(bp_dir):
    directory = Path(bp_dir) / BACKUP_DIR
    if directory.is_symlink():
        raise LayoutError("Layout backup directory must be local to the project.")
    return directory


def _snapshots(bp_dir):
    directory = _backup_dir(bp_dir)
    if not directory.is_dir():
        return []
    return sorted(
        (path for path in directory.iterdir()
         if SNAPSHOT_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file()),
        reverse=True,
    )


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex


def _checkpoint(bp_dir, content):
    directory = _backup_dir(bp_dir)
    directory.mkdir(mode=0o700, exist_ok=True)
    snapshots = _snapshots(bp_dir)
    if not snapshots or snapshots[0].read_bytes() != content:
        atomic_write(str(directory / (_stamp() + ".json")), content, durable=True)


def write_layout(bp_dir, layout, *, checkpoint=True):
    """Replace a valid live layout, saving its preimage on configuration changes."""
    with write_lock:
        content, current = _read_live(bp_dir)
        _validate_layout(layout)
        if RECOVERY_EPOCH in current:
            layout[RECOVERY_EPOCH] = current[RECOVERY_EPOCH]
        if current == layout:
            return
        try:
            replacement = json.dumps(layout, indent=2, allow_nan=False) + "\n"
        except (TypeError, ValueError) as exc:
            raise LayoutError("Layout change rejected because it cannot be saved as valid JSON.") from exc
        path = str(Path(bp_dir) / "layout.json")
        backed_up = False
        if checkpoint and _slot_configuration(current["slots"]) != _slot_configuration(layout["slots"]):
            config = read_json(str(Path(bp_dir) / "config.json"))
            if _configuration(current, config) != _configuration(layout, config):
                try:
                    _checkpoint(bp_dir, content)
                except OSError as exc:
                    log.exception("Could not save layout history for %s", bp_dir)
                    raise LayoutError("Layout change rejected because its backup could not be saved.") from exc
                backed_up = True
        atomic_write(path, replacement, durable=backed_up)
        if backed_up:
            _prune(bp_dir)


def _prune(bp_dir):
    try:
        for path in _snapshots(bp_dir)[HISTORY_LIMIT:]:
            path.unlink()
    except (OSError, LayoutError):
        log.exception("Could not prune layout history for %s", bp_dir)


def valid_snapshots(bp_dir):
    valid = []
    for path in _snapshots(bp_dir):
        try:
            _decode_layout(path.read_bytes())
        except (OSError, ValueError):
            log.warning("Skipping invalid layout snapshot %s", path.name)
        else:
            valid.append(path.name)
    return valid


def _read_snapshot(bp_dir, version):
    if not SNAPSHOT_NAME.fullmatch(version):
        raise LayoutError("Select a snapshot filename from layout list.")
    path = _backup_dir(bp_dir) / version
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("not a regular snapshot file")
        return _decode_layout(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise LayoutError("The selected layout snapshot is missing or invalid.") from exc


def _worker_at(layout, index):
    slots = layout
    return slots[index] if 0 <= index < len(slots) else None


def _worker_label(worker):
    return {"name": worker.get("name"), "type": worker.get("type", "ai")} if worker else None


def preview_restore(bp_dir, version):
    target = _read_snapshot(bp_dir, version)
    try:
        current = read_layout(bp_dir)
    except LayoutError:
        current = None
    config = read_json(str(Path(bp_dir) / "config.json"))
    current_slots = _configuration(current, config) if current is not None else []
    target_slots = _configuration(target, config)
    changed = []
    for index in range(max(len(current_slots), len(target_slots))):
        before = _worker_at(current_slots, index)
        after = _worker_at(target_slots, index)
        if before != after:
            changed.append({"slot": index, "current": _worker_label(before), "restored": _worker_label(after)})

    changed_indices = {change["slot"] for change in changed}
    assignments = []
    for path in sorted((Path(bp_dir) / "tasks").glob("*.md")):
        meta, _, slug = read_frontmatter(str(path))
        if meta.get("status") not in {"assigned", "in_progress"}:
            continue
        try:
            index = int(meta.get("assigned_to"))
        except (TypeError, ValueError):
            continue
        if current is None or index in changed_indices:
            assignments.append({
                "ticket": slug or path.stem, "slot": index,
                "restored_worker": _worker_label(_worker_at(target["slots"], index)),
            })
    return {"snapshot": version, "live_layout_readable": current is not None,
            "changed_slots": changed, "affected_assignments": assignments}


def restore_layout(bp_dir, version):
    """Preserve the live bytes, arm the recovery pause, and replace the layout."""
    from server.layout_runtime import next_revision

    target = _read_snapshot(bp_dir, version)
    live = Path(bp_dir) / "layout.json"
    preserved = None
    current_revision = 0
    try:
        live_bytes = live.read_bytes()
    except FileNotFoundError:
        pass
    else:
        try:
            current_revision = _decode_layout(live_bytes).get("workspace_revision")
        except ValueError:
            pass
        preserved = _backup_dir(bp_dir) / ("pre-restore-" + _stamp() + ".json")
        atomic_write(str(preserved), live_bytes, durable=True)

    for key in LAYOUT_RUNTIME_FIELDS:
        if key != "workspace_revision":
            target.pop(key, None)
    target[RECOVERY_EPOCH] = uuid4().hex
    target["workspace_revision"] = max(
        next_revision(current_revision), next_revision(target.get("workspace_revision")),
    )
    for worker in target["slots"]:
        if worker is not None:
            for key in SLOT_DISPATCH_FIELDS:
                worker.pop(key, None)
            worker.update(state="idle", task_queue=[])

    config_path = str(Path(bp_dir) / "config.json")
    config = read_json(config_path)
    config.update({RECOVERY_PAUSE: True, "worker_automation_paused": True})
    write_json(config_path, config, durable=True)
    write_json(str(live), target, durable=True)
    return preserved


def recovery_paused(bp_dir):
    return read_json(str(Path(bp_dir) / "config.json")).get(RECOVERY_PAUSE) is True
