"""Shared formula-generation lifecycle helpers.

This module owns the calculation/revision contract. Callers remain responsible
for persisting the returned layout and for delivering any post-commit effects.
"""

from __future__ import annotations

import copy
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from server import formulas, tasks
from server.layout_runtime import next_revision


@dataclass
class FormulaGeneration:
    calculation: dict[str, Any]
    event_layout: dict[str, Any]
    revision: int


def ticket_count_lookup(bp_dir, config: dict[str, Any]) -> Callable[[str], int | None]:
    """Resolve ticket column names against one lazily loaded workspace snapshot."""
    keys: dict[str, list[str]] = {}
    labels: dict[str, list[str]] = {}
    for column in config.get("columns") or []:
        if not isinstance(column, dict) or not isinstance(key := column.get("key"), str) or not key.strip():
            continue
        keys.setdefault(key.strip().casefold(), []).append(key)
        label = column.get("label")
        if isinstance(label, str) and label.strip():
            labels.setdefault(label.strip().casefold(), []).append(key)

    counts = None

    def lookup(column: str) -> int | None:
        nonlocal counts
        name = column.strip().casefold()
        matches = keys.get(name) or labels.get(name) or []
        if len(matches) != 1:
            return None
        if counts is None:
            counts = Counter(
                status for task in tasks.list_tasks(bp_dir)
                if isinstance(status := task.get("status"), str)
            )
        return counts[matches[0]]

    return lookup


def calculate_generation(
    layout: dict[str, Any],
    *,
    root_indices: Iterable[int],
    cols: int,
    calculated_at: str,
    now=None,
    timezone_name: str | None = "UTC",
    calculation_id: str | None = None,
    record_history: bool = True,
    ticket_count: Callable[[str], int | None] | None = None,
) -> FormulaGeneration:
    """Calculate one generation and attach its monotonic sequence in place."""
    calculation = formulas.recalculate_layout(
        layout,
        root_indices=set(root_indices),
        cols=cols,
        calculated_at=calculated_at,
        now=now,
        timezone_name=timezone_name,
        calculation_id=calculation_id,
        record_history=record_history,
        ticket_count=ticket_count,
    )
    formula_revision = next_revision(layout.get("formula_revision"))
    workspace_revision = next_revision(layout.get("workspace_revision"))
    layout["formula_revision"] = formula_revision
    layout["workspace_revision"] = workspace_revision
    event_layout = copy.deepcopy(layout)
    event_layout["calculation"] = {
        "formula_revision": formula_revision,
        "workspace_revision": workspace_revision,
        "calculation_id": calculation["calculation_id"],
        "evaluated_count": calculation["evaluated_count"],
        "changed_count": calculation["changed_count"],
        "error_count": calculation["error_count"],
        "errors": calculation["errors"][:100],
    }
    return FormulaGeneration(
        calculation=calculation,
        event_layout=event_layout,
        revision=workspace_revision,
    )
