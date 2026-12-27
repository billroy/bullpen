"""First-time .bullpen/ initialization."""

import os

from server.config_migrations import (
    CURRENT_CONFIG_SCHEMA_VERSION,
    migrate_workspace_config,
)
from server.layout_store import BACKUP_DIR
from server.persistence import write_json, atomic_write


DEFAULT_PROVIDER_COLORS = {
    "antigravity": "#0f8b8d",
    "claude": "#da7756",
    "codex": "#5b6fd6",
    "opencode": "#63b3ed",
    "shell": "#64748b",
    "service": "#0f766e",
    "marker": "#c8b38c",
    "notification": "#d7ad4a",
    "value": "#166534",
}

DEFAULT_WORKER_PILL_STYLES = {
    key: True for key in DEFAULT_PROVIDER_COLORS
}

DEFAULT_AGENT_TIMEOUT_SECONDS = 1200
DEFAULT_CHAT_TIMEOUT_SECONDS = 1200
CONFIG_SCHEMA_VERSION = CURRENT_CONFIG_SCHEMA_VERSION

DEFAULT_CONFIG = {
    "config_schema_version": CONFIG_SCHEMA_VERSION,
    "name": "Bullpen",
    "theme": "dark",
    "timezone": "UTC",
    "ambient_preset": None,
    "ambient_volume": 40,
    "ambient_mute_while_idle": False,
    "provider_colors": dict(DEFAULT_PROVIDER_COLORS),
    "worker_pill_styles": dict(DEFAULT_WORKER_PILL_STYLES),
    "worker_automation_paused": False,
    "grid": {"layout": "medium", "columnWidth": 220, "viewportOrigin": {"col": 0, "row": 0}},
    "columns": [
        {"key": "inbox", "label": "Inbox", "color": "#6B7280"},
        {"key": "assigned", "label": "Assigned", "color": "#3B82F6"},
        {"key": "in_progress", "label": "In Progress", "color": "#8B5CF6"},
        {"key": "review", "label": "Review", "color": "#F59E0B"},
        {"key": "done", "label": "Done", "color": "#10B981"},
        {"key": "blocked", "label": "Blocked", "color": "#EF4444"},
    ],
    "chat_timeout_seconds": DEFAULT_CHAT_TIMEOUT_SECONDS,
    "max_prompt_chars": 100000,
}

DEFAULT_LAYOUT = {"slots": []}


def init_workspace(workspace, *, registered=False, allow_missing_layout=False):
    """Create .bullpen/ directory structure. Idempotent."""
    bp = os.path.join(workspace, ".bullpen")

    config_path = os.path.join(bp, "config.json")
    established = registered or os.path.lexists(config_path) or os.path.lexists(os.path.join(bp, BACKUP_DIR))

    # Create directories
    for d in ["tasks", "teams", "logs"]:
        os.makedirs(os.path.join(bp, d), exist_ok=True)

    # Local project artifacts can contain private worker configuration.
    gitignore_path = os.path.join(bp, ".gitignore")
    try:
        with open(gitignore_path) as handle:
            gitignore = handle.read()
    except FileNotFoundError:
        gitignore = "logs/\n"
    if f"/{BACKUP_DIR}/" not in gitignore.splitlines():
        atomic_write(gitignore_path, gitignore.rstrip("\n") + f"\n/{BACKUP_DIR}/\n")

    # config.json — create new configs at the current schema version and
    # migrate legacy configs without disturbing intentional overrides.
    if not os.path.exists(config_path):
        write_json(config_path, DEFAULT_CONFIG)
    else:
        migrate_workspace_config(
            config_path,
            apply=True,
            default_agent_timeout_seconds=DEFAULT_AGENT_TIMEOUT_SECONDS,
            default_chat_timeout_seconds=DEFAULT_CHAT_TIMEOUT_SECONDS,
        )

    # layout.json — only create if missing
    layout_path = os.path.join(bp, "layout.json")
    if not os.path.lexists(layout_path) and (not established or allow_missing_layout):
        write_json(layout_path, DEFAULT_LAYOUT)

    # Workspace prompt — only create if missing
    prompt_path = os.path.join(bp, "workspace_prompt.md")
    if not os.path.exists(prompt_path):
        atomic_write(prompt_path, "")

    return bp
