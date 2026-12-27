"""Worker type registry and canonical slot helpers."""

from __future__ import annotations

import copy
from dataclasses import dataclass

from server.layout_store import RECOVERY_EPOCH
from server.model_aliases import normalize_model
from server.prompt_hardening import normalize_trust_mode, TRUST_MODE_TRUSTED, TRUST_MODE_UNTRUSTED
from server.values import (
    classify_value_input,
    coord_to_cell_ref as value_coord_to_cell_ref,
    normalize_format as normalize_value_format,
    normalize_unit as normalize_value_unit,
    normalize_value_history,
    validate_value_snapshot,
    parse_cell_ref as parse_value_cell_ref,
)
from server.formulas import is_formula_stale, normalize_formula, normalize_formula_state


VALID_WORKER_TYPES = {"ai", "shell", "service", "marker", "notification", "value", "eval"}
RUNTIME_FIELDS = {"task_queue", "state", "started_at"}
SERVICE_TICKET_ACTIONS = {"start-if-stopped-else-restart", "restart", "start-if-stopped"}
SERVICE_HEALTH_TYPES = {"none", "http", "shell"}
SERVICE_CRASH_POLICIES = {"stay-crashed"}
SERVICE_COMMAND_SOURCES = {"manual", "procfile"}
SERVICE_LOG_MAX_BYTES_DEFAULT = 5 * 1024 * 1024
VALUE_TRIGGER_WORKER_TYPES = {"ai", "shell", "notification"}
VALUE_TRIGGER_SCOPES = {"any", "name", "coord"}
VALUE_TRIGGER_CONDITION_OPERATORS = {"any", "contains", "<", "<=", "==", ">", ">="}
NOTIFICATION_TOAST_VARIANTS = {"stage", "success", "warning", "error"}
NOTIFICATION_SPEECH_ENGINES = {"default", "web-speech", "paradee"}
NOTIFICATION_PARADEE_VOICES = {
    "heart_v3", "heart_v4", "wren", "everly", "hadley", "bryony",
    "maeve", "miles", "trevor", "edwin", "hugh",
}
NOTIFICATION_SOUND_EFFECTS = {
    "toast",
    "start",
    "done",
    "move",
    "warning",
    "error",
    "spawn",
    "despawn",
    "success",
    "confirm",
    "cancel",
    "attention",
    "alert",
    "critical",
    "ready",
    "complete",
    "bell",
    "ping",
    "pong",
    "tick",
    "double_tick",
    "pulse",
    "scan",
    "sweep",
    "pop",
    "zap",
    "knock",
    "ripple",
    "upload",
    "download",
    "klaxon",
    "siren",
    "pulsed_siren",
    "euro_siren",
    "air_raid",
    "evacuation",
}
DEFAULT_NOTIFICATION_CONFIG = {
    "toast": {
        "enabled": True,
        "template": "{ticket.title} reached {worker.name}.",
        "variant": "stage",
        "duration_ms": 6000,
    },
    "speech": {
        "enabled": False,
        "template": "{ticket.title} is ready.",
        "voice": "heart_v3",
        "engine": "paradee",
        "rate": 1.0,
        "volume": 1.0,
    },
    "sound": {
        "enabled": False,
        "effect": "done",
        "repeat_count": 1,
        "gap_ms": 250,
        "volume": 1.0,
    },
    "flash": {
        "enabled": False,
        "sequence": [{"color": "#facc15", "duration_ms": 180}],
        "opacity": 0.35,
    },
    "policy": {
        "cooldown_ms": 1000,
        "dedupe_window_ms": 3000,
    },
}


@dataclass(frozen=True)
class ViewerContext:
    can_edit: bool = True


class WorkerType:
    type_id = "unknown"

    def validate_config(self, slot):
        return []

    def default_icon(self):
        return "bot"

    def default_color(self):
        return None

    def runnable(self):
        return True


class AIWorkerType(WorkerType):
    type_id = "ai"

    def default_icon(self):
        return "bot"


class ShellWorkerType(WorkerType):
    type_id = "shell"

    def validate_config(self, slot):
        if not str(slot.get("command") or "").strip():
            return ["Shell workers require a command."]
        return []

    def default_icon(self):
        return "terminal"

    def default_color(self):
        return "neutral"


class ServiceWorkerType(WorkerType):
    type_id = "service"

    def validate_config(self, slot):
        errors = []
        command_source = str(slot.get("command_source") or "manual")
        if command_source not in SERVICE_COMMAND_SOURCES:
            errors.append("Service workers require a valid command source.")
        if command_source != "procfile" and not str(slot.get("command") or "").strip():
            errors.append("Service workers require a command.")
        for item in slot.get("env") or []:
            key = str((item or {}).get("key") or "").strip()
            if key == "BULLPEN_MCP_TOKEN" or key.startswith("BULLPEN_"):
                errors.append(f"{key} cannot be configured for Service workers.")
        port = slot.get("port")
        if port not in (None, ""):
            try:
                port_num = int(port)
            except (TypeError, ValueError):
                errors.append("Service worker port must be an integer.")
            else:
                if port_num < 1 or port_num > 65535:
                    errors.append("Service worker port must be between 1 and 65535.")
        health_type = str(slot.get("health_type") or "none")
        if health_type == "http" and not str(slot.get("health_url") or "").strip():
            errors.append("HTTP health checks require a URL.")
        if health_type == "shell" and not str(slot.get("health_command") or "").strip():
            errors.append("Shell health checks require a command.")
        return errors

    def default_icon(self):
        return "server-cog"

    def default_color(self):
        return "service"

    def runnable(self):
        return True


class MarkerWorkerType(WorkerType):
    type_id = "marker"

    def validate_config(self, slot):
        if not str(slot.get("name") or "").strip():
            return ["Marker workers require a name."]
        return []

    def default_icon(self):
        return "square-dot"

    def default_color(self):
        return "marker"

    def runnable(self):
        return True


class NotificationWorkerType(WorkerType):
    type_id = "notification"

    def validate_config(self, slot):
        if not str(slot.get("name") or "").strip():
            return ["Notification workers require a name."]
        return []

    def default_icon(self):
        return "bell-ring"

    def default_color(self):
        return "notification"

    def runnable(self):
        return True


class ValueWorkerType(WorkerType):
    type_id = "value"

    def default_icon(self):
        return "equal"

    def default_color(self):
        return "value"

    def runnable(self):
        return False


class EvalWorkerType(WorkerType):
    type_id = "eval"

    def validate_config(self, slot):
        return ["Eval workers are not yet implemented."]

    def default_icon(self):
        return "flask-conical"

    def runnable(self):
        return False


class UnknownWorkerType(WorkerType):
    def __init__(self, type_id):
        self.type_id = type_id

    def validate_config(self, slot):
        return [f"Worker type not installed: {self.type_id}"]

    def default_icon(self):
        return "circle-help"

    def runnable(self):
        return False


WORKER_TYPES = {
    "ai": AIWorkerType(),
    "shell": ShellWorkerType(),
    "service": ServiceWorkerType(),
    "marker": MarkerWorkerType(),
    "notification": NotificationWorkerType(),
    "value": ValueWorkerType(),
    "eval": EvalWorkerType(),
}


def get_worker_type(type_id):
    type_id = str(type_id or "ai").strip() or "ai"
    return WORKER_TYPES.get(type_id, UnknownWorkerType(type_id))


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _default_cols(config):
    grid = config.get("grid", {}) if isinstance(config, dict) else {}
    cols = _safe_int(grid.get("cols", 4), 4)
    return cols if cols > 0 else 4


def _default_coord(index, config):
    cols = _default_cols(config)
    return index % cols, index // cols


def _normalize_env(env, *, allow_server_env=False):
    if not isinstance(env, list):
        return []
    normalized = []
    for item in env:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        if allow_server_env and item.get("source") == "server_env":
            normalized.append({"key": key, "source": "server_env"})
            continue
        normalized.append({"key": key, "value": str(item.get("value") or "")})
    return normalized


def _normalize_value_trigger_fields(slot, *, default_activation):
    """Normalize value-change trigger config and remove it from unsupported types."""
    if slot.get("type") not in VALUE_TRIGGER_WORKER_TYPES:
        if slot.get("activation") == "on_value_change":
            slot["activation"] = default_activation
        for key in (
            "value_trigger_scope",
            "value_trigger_ref",
            "value_trigger_fire_on_noop",
            "value_trigger_cooldown_seconds",
            "value_trigger_condition_operator",
            "value_trigger_condition_value",
            "last_value_trigger_time",
        ):
            slot.pop(key, None)
        return

    scope = str(slot.get("value_trigger_scope") or "name").strip().lower()
    if scope not in VALUE_TRIGGER_SCOPES:
        scope = "name"
    ref = str(slot.get("value_trigger_ref") or "").strip()
    if scope == "coord":
        coord = parse_value_cell_ref(ref)
        ref = value_coord_to_cell_ref(coord) if coord else ref.upper()
    elif scope == "any":
        ref = ""
    slot["value_trigger_scope"] = scope
    slot["value_trigger_ref"] = ref
    slot["value_trigger_fire_on_noop"] = bool(slot.get("value_trigger_fire_on_noop", True))
    slot["value_trigger_cooldown_seconds"] = max(
        0, min(_safe_int(slot.get("value_trigger_cooldown_seconds"), 0), 86400)
    )
    operator = str(slot.get("value_trigger_condition_operator") or "any").strip().lower()
    if operator not in VALUE_TRIGGER_CONDITION_OPERATORS:
        operator = "any"
    condition_value = str(slot.get("value_trigger_condition_value") or "").strip()
    if operator == "any":
        condition_value = ""
    slot["value_trigger_condition_operator"] = operator
    slot["value_trigger_condition_value"] = condition_value
    slot.setdefault("last_value_trigger_time", None)


def _normalize_service_port(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _safe_float(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp_int(value, default, minimum, maximum):
    return max(minimum, min(_safe_int(value, default), maximum))


def _clamp_float(value, default, minimum, maximum):
    return max(minimum, min(_safe_float(value, default), maximum))


def _normalize_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", ""}
    return bool(value)


def _normalize_hex_color(value, default="#facc15"):
    text = str(value or "").strip()
    if not text.startswith("#"):
        return default
    body = text[1:]
    if len(body) not in (3, 6):
        return default
    if not all(ch in "0123456789abcdefABCDEF" for ch in body):
        return default
    return "#" + body.lower()


def _normalize_notification_config(raw):
    raw = raw if isinstance(raw, dict) else {}
    defaults = copy.deepcopy(DEFAULT_NOTIFICATION_CONFIG)
    out = copy.deepcopy(defaults)

    toast = raw.get("toast") if isinstance(raw.get("toast"), dict) else {}
    out["toast"]["enabled"] = _normalize_bool(toast.get("enabled"), defaults["toast"]["enabled"])
    out["toast"]["template"] = str(toast.get("template", defaults["toast"]["template"]))[:2000]
    variant = str(toast.get("variant") or defaults["toast"]["variant"]).strip().lower()
    out["toast"]["variant"] = variant if variant in NOTIFICATION_TOAST_VARIANTS else defaults["toast"]["variant"]
    out["toast"]["duration_ms"] = _clamp_int(toast.get("duration_ms"), defaults["toast"]["duration_ms"], 1000, 30000)

    speech = raw.get("speech") if isinstance(raw.get("speech"), dict) else {}
    out["speech"]["enabled"] = _normalize_bool(speech.get("enabled"), defaults["speech"]["enabled"])
    out["speech"]["template"] = str(speech.get("template", defaults["speech"]["template"]))[:2000]
    engine = str(speech.get("engine") or defaults["speech"]["engine"]).strip().lower()
    out["speech"]["engine"] = engine if engine in NOTIFICATION_SPEECH_ENGINES else defaults["speech"]["engine"]
    voice = str(speech.get("voice") or "").strip()[:200]
    if out["speech"]["engine"] in {"paradee", "default"}:
        out["speech"]["voice"] = voice if voice in NOTIFICATION_PARADEE_VOICES else defaults["speech"]["voice"]
    else:
        out["speech"]["voice"] = voice
    out["speech"]["rate"] = _clamp_float(speech.get("rate"), defaults["speech"]["rate"], 0.5, 2.0)
    out["speech"]["volume"] = _clamp_float(speech.get("volume"), defaults["speech"]["volume"], 0.0, 1.0)

    sound = raw.get("sound") if isinstance(raw.get("sound"), dict) else {}
    out["sound"]["enabled"] = _normalize_bool(sound.get("enabled"), defaults["sound"]["enabled"])
    effect = str(sound.get("effect") or defaults["sound"]["effect"]).strip().lower()
    out["sound"]["effect"] = effect if effect in NOTIFICATION_SOUND_EFFECTS else defaults["sound"]["effect"]
    out["sound"]["repeat_count"] = _clamp_int(sound.get("repeat_count"), defaults["sound"]["repeat_count"], 1, 5)
    out["sound"]["gap_ms"] = _clamp_int(sound.get("gap_ms"), defaults["sound"]["gap_ms"], 100, 2000)
    out["sound"]["volume"] = _clamp_float(sound.get("volume"), defaults["sound"]["volume"], 0.0, 1.0)

    flash = raw.get("flash") if isinstance(raw.get("flash"), dict) else {}
    out["flash"]["enabled"] = _normalize_bool(flash.get("enabled"), defaults["flash"]["enabled"])
    out["flash"]["opacity"] = _clamp_float(flash.get("opacity"), defaults["flash"]["opacity"], 0.0, 0.5)
    sequence = flash.get("sequence")
    clean_sequence = []
    if isinstance(sequence, list):
        for item in sequence[:6]:
            if not isinstance(item, dict):
                continue
            clean_sequence.append({
                "color": _normalize_hex_color(item.get("color"), defaults["flash"]["sequence"][0]["color"]),
                "duration_ms": _clamp_int(item.get("duration_ms"), defaults["flash"]["sequence"][0]["duration_ms"], 50, 1000),
            })
    out["flash"]["sequence"] = clean_sequence or copy.deepcopy(defaults["flash"]["sequence"])

    policy = raw.get("policy") if isinstance(raw.get("policy"), dict) else {}
    out["policy"]["cooldown_ms"] = _clamp_int(policy.get("cooldown_ms"), defaults["policy"]["cooldown_ms"], 0, 60000)
    out["policy"]["dedupe_window_ms"] = _clamp_int(policy.get("dedupe_window_ms"), defaults["policy"]["dedupe_window_ms"], 0, 300000)

    for key, value in raw.items():
        if key not in out:
            out[key] = copy.deepcopy(value)
    return out


def _trim_trailing_empty_slots(slots):
    """Drop trailing empty entries while preserving intentional interior holes."""
    trimmed = list(slots)
    while trimmed and trimmed[-1] is None:
        trimmed.pop()
    return trimmed


def normalize_worker_slot(raw, *, index, config):
    """Return a canonical worker slot, preserving unknown fields."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return None

    slot = copy.deepcopy(raw)
    slot.pop("profile", None)  # Older workers already store their settings inline.
    type_id = slot.get("type")
    if not isinstance(type_id, str) or not type_id.strip():
        type_id = "ai"
    else:
        type_id = type_id.strip()
    slot["type"] = type_id

    default_col, default_row = _default_coord(index, config)
    slot["row"] = _safe_int(slot.get("row"), default_row)
    slot["col"] = _safe_int(slot.get("col"), default_col)
    slot["name"] = str(slot.get("name") or "Worker")
    default_activation = "manual" if type_id == "service" else "on_drop"
    slot["activation"] = str(slot.get("activation") or default_activation)
    if type_id == "marker" and "disposition" in raw:
        slot["disposition"] = str(raw.get("disposition") or "")
    else:
        slot["disposition"] = str(slot.get("disposition") or "review")
    slot.setdefault("watch_column", None)
    slot["max_retries"] = max(0, _safe_int(slot.get("max_retries"), 1))
    slot.setdefault("trigger_time", None)
    slot.setdefault("trigger_interval_minutes", None)
    slot["trigger_every_day"] = bool(slot.get("trigger_every_day", False))
    slot.setdefault("last_trigger_time", None)
    slot["paused"] = bool(slot.get("paused", False))
    if not isinstance(slot.get("task_queue"), list):
        slot["task_queue"] = []
    slot["state"] = str(slot.get("state") or "idle")
    _normalize_value_trigger_fields(slot, default_activation=default_activation)

    if type_id == "ai":
        slot["agent"] = str(slot.get("agent") or "claude")
        slot["model"] = normalize_model(slot["agent"], slot.get("model") or "claude-sonnet-4-6")
        if "timeout_seconds" in slot:
            slot["timeout_seconds"] = max(0, _safe_int(slot.get("timeout_seconds"), 0))
        slot["expertise_prompt"] = str(slot.get("expertise_prompt") or "")
        slot["trust_mode"] = normalize_trust_mode(slot.get("trust_mode"), default=TRUST_MODE_TRUSTED)
        slot["use_worktree"] = bool(slot.get("use_worktree", False))
        slot["auto_commit"] = bool(slot.get("auto_commit", False))
        slot["auto_pr"] = bool(slot.get("auto_pr", False))
        if slot["trust_mode"] == TRUST_MODE_UNTRUSTED:
            slot["auto_commit"] = False
            slot["auto_pr"] = False
    elif type_id == "shell":
        slot["command"] = str(slot.get("command") or "")
        slot["cwd"] = str(slot.get("cwd") or "")
        slot["timeout_seconds"] = max(1, min(_safe_int(slot.get("timeout_seconds"), 60), 600))
        delivery = str(slot.get("ticket_delivery") or "stdin-json")
        if delivery not in ("stdin-json", "env-vars", "argv-json"):
            delivery = "stdin-json"
        slot["ticket_delivery"] = delivery
        slot["env"] = _normalize_env(slot.get("env"), allow_server_env=True)
    elif type_id == "service":
        command_source = str(slot.get("command_source") or "manual")
        if command_source not in SERVICE_COMMAND_SOURCES:
            command_source = "manual"
        slot["command"] = str(slot.get("command") or "")
        slot["command_source"] = command_source
        slot["procfile_process"] = str(slot.get("procfile_process") or "web").strip() or "web"
        slot["port"] = _normalize_service_port(slot.get("port"))
        slot["cwd"] = str(slot.get("cwd") or "")
        slot["pre_start"] = str(slot.get("pre_start") or "")
        action = str(slot.get("ticket_action") or "start-if-stopped-else-restart")
        if action not in SERVICE_TICKET_ACTIONS:
            action = "start-if-stopped-else-restart"
        slot["ticket_action"] = action
        slot["start_when_bullpen_starts"] = bool(slot.get("start_when_bullpen_starts", False))
        slot["startup_grace_seconds"] = max(0, min(_safe_int(slot.get("startup_grace_seconds"), 2), 3600))
        slot["startup_timeout_seconds"] = max(1, min(_safe_int(slot.get("startup_timeout_seconds"), 60), 86400))
        health_type = str(slot.get("health_type") or "none")
        if health_type not in SERVICE_HEALTH_TYPES:
            health_type = "none"
        slot["health_type"] = health_type
        slot["health_url"] = str(slot.get("health_url") or "")
        slot["health_command"] = str(slot.get("health_command") or "")
        slot["health_interval_seconds"] = max(1, min(_safe_int(slot.get("health_interval_seconds"), 5), 3600))
        slot["health_timeout_seconds"] = max(1, min(_safe_int(slot.get("health_timeout_seconds"), 2), 3600))
        slot["health_failure_threshold"] = max(1, min(_safe_int(slot.get("health_failure_threshold"), 3), 100))
        on_crash = str(slot.get("on_crash") or "stay-crashed")
        if on_crash not in SERVICE_CRASH_POLICIES:
            on_crash = "stay-crashed"
        slot["on_crash"] = on_crash
        slot["stop_timeout_seconds"] = max(0, min(_safe_int(slot.get("stop_timeout_seconds"), 5), 3600))
        slot["log_max_bytes"] = max(1024, min(_safe_int(slot.get("log_max_bytes"), SERVICE_LOG_MAX_BYTES_DEFAULT), 1024 * 1024 * 1024))
        slot["env"] = _normalize_env(slot.get("env"))
    elif type_id == "marker":
        slot["note"] = str(slot.get("note") or "")
        slot["icon"] = "square-dot"
        slot["color"] = str(slot.get("color") or "marker")
        slot["max_retries"] = 0
    elif type_id == "notification":
        slot["notification"] = _normalize_notification_config(slot.get("notification"))
        slot["icon"] = str(slot.get("icon") or "bell-ring")
        slot["color"] = str(slot.get("color") or "notification")
        slot["max_retries"] = 0
    elif type_id == "value":
        if slot.pop("_raw_value_input", False):
            payload = classify_value_input(slot.get("value"), slot.get("value_type"), source="ui")
        else:
            payload = validate_value_snapshot(slot)
        history = normalize_value_history(slot.get("history"))
        save_history = bool(slot["save_history"]) if "save_history" in slot else True
        slot["name"] = str(raw.get("name") or "").strip()
        slot["value"] = payload["value"]
        slot["value_type"] = payload["value_type"]
        slot["resolved_value_type"] = payload["resolved_value_type"]
        slot["unit"] = normalize_value_unit(slot.get("unit"))
        slot["format"] = normalize_value_format(slot.get("format"))
        slot["save_history"] = save_history
        slot["icon"] = str(slot.get("icon") or "equal")
        slot["color"] = str(slot.get("color") or "value")
        slot["updated_at"] = str(slot.get("updated_at") or "")
        slot["history"] = history
        formula = normalize_formula(slot.get("formula"))
        if formula is not None:
            slot["formula"] = formula
            slot["formula_state"] = normalize_formula_state(slot.get("formula_state"))
        else:
            slot.pop("formula", None)
            slot.pop("formula_state", None)
        for key in (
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
            slot.pop(key, None)

    return slot


def normalize_layout(layout, *, config):
    """Normalize every slot in a layout object."""
    if not isinstance(layout, dict):
        layout = {}
    normalized = dict(layout)
    raw_slots = normalized.get("slots", [])
    if not isinstance(raw_slots, list):
        raw_slots = []
    normalized_slots = [
        normalize_worker_slot(slot, index=i, config=config)
        for i, slot in enumerate(raw_slots)
    ]
    normalized["slots"] = _trim_trailing_empty_slots(normalized_slots)
    return normalized


def serialize_worker_slot(slot, *, viewer):
    """Serialize a slot for a client, redacting sensitive fields if needed."""
    if slot is None:
        return None
    out = copy.deepcopy(slot)
    if out.get("type") in ("shell", "service") and not viewer.can_edit:
        for key in ("command", "pre_start", "health_command"):
            if key in out:
                out[key] = "<redacted>"
        if isinstance(out.get("env"), list):
            redacted = []
            for item in out["env"]:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or "")
                if key:
                    if item.get("source") == "server_env":
                        redacted.append({"key": key, "source": "server_env"})
                    else:
                        redacted.append({"key": key, "value": "<redacted>"})
            out["env"] = redacted
    return out


def serialize_layout(layout, *, viewer, config=None):
    if config is not None:
        layout = normalize_layout(layout, config=config)
    serialized = dict(layout if isinstance(layout, dict) else {})
    serialized.pop(RECOVERY_EPOCH, None)
    serialized.pop("_formula_trigger_outbox", None)
    serialized.pop("_formula_trigger_dead_letters", None)
    slots = serialized.get("slots", [])
    if not isinstance(slots, list):
        slots = []
    serialized["slots"] = [serialize_worker_slot(slot, viewer=viewer) for slot in slots]
    timezone_name = (config or {}).get("timezone", "UTC") if isinstance(config, dict) else "UTC"
    for slot in serialized["slots"]:
        if not isinstance(slot, dict) or not slot.get("formula"):
            continue
        state = dict(slot.get("formula_state") or {})
        state["derived_stale"] = is_formula_stale(slot, timezone_name=timezone_name)
        slot["formula_state"] = state
    return serialized


def copy_worker_slot(slot, *, reset_runtime):
    """Copy a worker slot, optionally resetting runtime-only fields."""
    copied = copy.deepcopy(slot)
    if reset_runtime:
        if copied.get("type") == "value":
            for key in (
                "task_queue",
                "state",
                "started_at",
                "last_trigger_time",
                "paused",
            ):
                copied.pop(key, None)
            return copied
        copied["task_queue"] = []
        copied["state"] = "idle"
        copied["last_trigger_time"] = None
        copied["paused"] = False
        copied.pop("started_at", None)
    return copied
