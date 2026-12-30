"""Exercise routing and live geometry through the Workers tab."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from server.init import DEFAULT_CONFIG, init_workspace
from server.persistence import write_json


def _check_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    result = subprocess.run(
        [node, "-e", script], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_worker_flow_resolves_sparse_routes_and_avoids_card_interiors():
    _check_node(r"""
const assert = require('node:assert/strict');
global.window = global;
require('./static/gridGeometry.js');
require('./static/workerFlow.js');

const axis = GridGeometry.sparseAxis(56, { 1: 194, 91231: 104 });
assert.equal(axis.start(100000), 5600186);
assert.equal(axis.toLogical(axis.toPixel(91231.5)), 91231.5);

const item = (slotIndex, col, row, name, disposition, type = 'ai') =>
  ({ slotIndex, coord: { col, row }, worker: { name, disposition, type } });
const items = [
  item(0, 0, 0, 'Start', 'worker: STRASSE'),
  item(1, 1, 0, 'Value', '', 'value'),
  item(2, 2, 0, 'Straße', 'done'),
  item(3, 0, 1, 'Pool', 'random:'),
  item(4, 1, 1, 'Adjacent', 'pass:up'),
  item(5, 2, 1, 'Another', 'done'),
  item(6, 99000, 99999, 'Offscreen', 'done'),
  item(7, 3, 0, 'Local', 'pass:random'),
];
const columns = [{ key: 'done', label: 'Done' }];
const nodes = WorkerFlow.resolve(items, columns);
assert.deepEqual(nodes.get(0).routes[0].targets, [2]);
assert.deepEqual(nodes.get(1).routes, []);
assert.deepEqual(nodes.get(3).routes[0].targets, [0, 2, 4, 5, 6, 7]);
assert.match(nodes.get(4).routes[0].issue, /cannot accept/);
assert.deepEqual(nodes.get(7).routes[0].targets, [2]);

const workers = items.map(({ worker }) => worker);
assert.equal(WorkerFlow.namedDispositionForSlot(workers, 2), 'worker:Straße');
assert.equal(WorkerFlow.namedDispositionForSlot(workers, 1), null);
assert.equal(WorkerFlow.namedDispositionForSlot([...workers, { name: ' STRASSE ' }], 2), null);

const projection = WorkerFlow.project(items, [
  { slot: 1, resultSlot: 2, to_coord: { col: 2, row: 0 } },
  { slot: 2, resultSlot: 1, to_coord: { col: 1, row: 0 } },
]);
assert.deepEqual(WorkerFlow.resolve(projection, columns).get(4).routes[0].targets, [2]);
assert.equal(items[1].coord.col, 1);

const rects = new Map(items.filter(({ coord }) => coord.col < 6).map(({ slotIndex, coord }) => {
  const left = coord.col * 244 + 1;
  const top = coord.row * 100 + 1;
  return [slotIndex, { left, top, right: left + 218, bottom: top + 74 }];
}));
const drawing = WorkerFlow.draw(nodes, {
  rects, viewport: { width: 1000, height: 240 }, gap: 24, selectedSlot: 0,
  guides: { x: [-12, 232, 476, 720, 964], y: [-12, 88, 188] },
});
const path = drawing.paths.find(candidate => candidate.source === 0 && candidate.target === 2);
assert.equal(path.kind, 'worker');
const coords = [...path.d.matchAll(/[ML]([\d.-]+) ([\d.-]+)/g)].map(match => match.slice(1).map(Number));
assert.ok(coords.length > 2);
const obstacle = rects.get(1);
for (let i = 1; i < coords.length; i++) {
  const [x1, y1] = coords[i - 1];
  const [x2, y2] = coords[i];
  assert.ok(x1 === x2 || y1 === y2);
  assert.ok(Math.max(x1, x2) <= obstacle.left || Math.min(x1, x2) >= obstacle.right ||
            Math.max(y1, y2) <= obstacle.top || Math.min(y1, y2) >= obstacle.bottom);
}
assert.ok(drawing.labels.some(label => label.source === 3 && label.text.includes('6 candidates')));
assert.equal(drawing.paths.filter(edge => edge.source === 3 && edge.target != null).length, 1);

const queueItems = [item(0, 0, 0, 'Producer', 'review'), item(1, 0, 1, 'Reviewer', 'done')];
queueItems[0].worker = { ...queueItems[0].worker, activation: 'on_queue', watch_column: 'inbox' };
queueItems[1].worker = { ...queueItems[1].worker, activation: 'on_queue', watch_column: 'review' };
const queues = WorkerFlow.resolve(queueItems, [...columns,
  { key: 'inbox', label: 'Inbox', color: '#6b7280' }, { key: 'review', label: 'Review', color: '#cb2fa5' },
]);
const queueDrawing = WorkerFlow.draw(queues, {
  rects: new Map([
    [0, { left: 1, right: 139, top: 23, bottom: 53 }],
    [1, { left: 1, right: 139, top: 99, bottom: 129 }],
  ]),
  viewport: { width: 164, height: 160 }, gap: 24, selectedSlot: 0,
  guides: { x: [0, 152], y: [0, 76, 152] },
});
assert.deepEqual(queueDrawing.labels.map(label => [label.key, label.x, label.y]), [
  ['0-input', 70, 10], ['0-output', 70, 66], ['1-input', 70, 86], ['1-output', 70, 142],
]);
assert.match(queueDrawing.paths.find(edge => edge.key === '0-input').arrow, /L70 23L/);
assert.match(queueDrawing.paths.find(edge => edge.key === '0-output').arrow, /L70 59L/);
for (const graphics of [queueDrawing.labels, queueDrawing.paths]) {
  const colors = Object.fromEntries(graphics.map(graphic => [graphic.key, graphic.columnColor]));
  assert.deepEqual(colors, { '0-input': '#6b7280', '0-output': '#cb2fa5', '1-input': '#cb2fa5', '1-output': undefined });
}
""")


def test_worker_flow_separates_fan_in_colors_lanes_and_ports():
    _check_node(r"""
const assert = require('node:assert/strict');
global.window = global;
require('./static/gridGeometry.js');
require('./static/workerFlow.js');

// These sparse slots share a preferred color. The sources fan in from both
// above and below a compact destination, before and after moving it right.
const items = Array.from({ length: 7 }, (_, row) => ({
  slotIndex: row * 24,
  coord: { col: 0, row },
  worker: { name: `Source ${row}`, disposition: 'worker:Complete' },
}));
const destination = 168;
items.push({ slotIndex: destination, coord: { col: 1, row: 3 }, worker: { name: 'Complete', disposition: 'done' } });
const moved = WorkerFlow.project(items, [{ slot: destination, to_coord: { col: 2, row: 3 } }]);
const pointsOf = path => [...path.matchAll(/[ML]([\d.-]+) ([\d.-]+)/g)].map(match => match.slice(1).map(Number));

for (const layout of [items, moved]) {
  const nodes = WorkerFlow.resolve(layout, [{ key: 'done', label: 'Done' }]);
  const rects = new Map(layout.map(({ slotIndex, coord: { col, row } }) => [slotIndex, {
    left: col * 312 + 1, right: col * 312 + 287, top: row * 84 + 23, bottom: row * 84 + 54,
  }]));
  const geometry = { rects, viewport: { width: 1000, height: 600 }, gap: 24,
    guides: { x: [-12, 300, 612, 924], y: [0, 84, 168, 252, 336, 420, 504] } };
  const incoming = selectedSlot => WorkerFlow.draw(nodes, { ...geometry, selectedSlot }).paths
    .filter(path => path.target === destination);
  const paths = incoming(destination);
  assert.equal(paths.length, 7);
  assert.equal(new Set(paths.map(path => path.color)).size, 7);
  assert.deepEqual(incoming(48).map(path => path.color).sort(), paths.map(path => path.color).sort());

  const lanes = [];
  const ports = [];
  for (const path of paths) {
    assert.equal(path.kind, 'worker');
    const points = pointsOf(path.d);
    assert.equal(points.length, 4, `Expected a shared route into ${GridGeometry.coordToCellRef(nodes.get(destination).coord)}`);
    assert.equal(points[1][0], points[2][0]);
    assert.equal(points[3][0], rects.get(destination).left);
    assert.deepEqual(pointsOf(path.arrow)[1], points[3]);
    lanes.push(points[1][0]);
    ports.push(points[3][1]);
  }
  lanes.sort((a, b) => a - b);
  ports.sort((a, b) => a - b);
  for (let i = 1; i < lanes.length; i++) {
    assert.ok(lanes[i] - lanes[i - 1] >= 3);
    assert.ok(ports[i] - ports[i - 1] >= 3.5);
  }
}
""")


def test_worker_flow_keeps_symmetric_fan_in_stable_during_fractional_pans():
    _check_node(r"""
const assert = require('node:assert/strict');
global.window = global;
require('./static/gridGeometry.js');
require('./static/workerFlow.js');

// Compact rows with two sources equally far above and below the destination.
const items = [
  { slotIndex: 4, coord: { col: 2, row: 3 }, worker: { name: 'Complete', disposition: 'review' } },
  { slotIndex: 12, coord: { col: 0, row: 4 }, worker: { name: 'Lower', disposition: 'worker:Complete' } },
  { slotIndex: 16, coord: { col: 0, row: 2 }, worker: { name: 'Upper', disposition: 'worker:Complete' } },
];
const nodes = WorkerFlow.resolve(items, [{ key: 'review', label: 'Review' }]);
const rects = new Map(items.map(({ slotIndex, coord: { col, row } }) => [slotIndex, {
  left: col * 304 + 1, right: col * 304 + 279, top: row * 78 + 23, bottom: row * 78 + 55,
}]));
const guides = { x: [-12, 292, 596, 900], y: [0, 78, 156, 234, 312, 390] };
const drawAt = (left, top) => WorkerFlow.draw(nodes, {
  rects, guides, gap: 24, viewport: { left, top, width: 1000, height: 450 },
});
const geometryAt = (left, top) => new Map(drawAt(left, top).paths.map(({ key, d, arrow }) => {
  const gridPoints = data => [...data.matchAll(/[ML]([^ ]+) ([^ML]+)/g)].map(([, x, y]) =>
    [(Number(x) + left).toFixed(6), (Number(y) + top).toFixed(6)]);
  return [key, [gridPoints(d), gridPoints(arrow)]];
}));

const baseline = geometryAt(0, 12);
assert.equal(baseline.size, 3);
assert.notEqual(baseline.get('12-4')[0][1][0], baseline.get('16-4')[0][1][0]);
assert.deepEqual(geometryAt(0, 12.15), baseline);
assert.deepEqual(geometryAt(0.25, 12.2), baseline);
assert.equal(drawAt(0, 212).paths.find(path => path.key === '16-4').kind, 'continuation');
""")


def test_worker_flow_resolves_and_labels_value_triggers():
    _check_node(r"""
const assert = require('node:assert/strict');
global.window = global;
require('./static/gridGeometry.js');
require('./static/workerFlow.js');

const item = (slotIndex, col, row, worker) => ({ slotIndex, coord: { col, row }, worker });
const watcher = (scope, ref, operator, value, type = 'ai') => ({
  type, activation: 'on_value_change', disposition: 'done',
  value_trigger_scope: scope, value_trigger_ref: ref,
  value_trigger_condition_operator: operator, value_trigger_condition_value: value,
});
const items = [
  item(0, 0, 0, { type: 'value', name: 'Straße', value: 2 }),
  item(1, 1, 0, watcher('name', ' STRASSE ', '>=', '10')),
  item(2, 0, 1, { type: 'value' }),
  item(3, 1, 1, watcher('coord', 'a2', 'contains', 'ready', 'shell')),
  item(4, 2, 1, { ...watcher('any', '', 'any', '', 'notification'), value_trigger_fire_on_noop: false }),
  item(5, 3, 0, watcher('coord', 'B1', 'any', '')),
  item(6, 3, 1, watcher('any', '', 'any', '', 'service')),
];
const columns = [{ key: 'done', label: 'Done' }];
const nodes = WorkerFlow.resolve(items, columns);
assert.deepEqual(nodes.get(1).valueTrigger.sources, [0]);
assert.deepEqual(nodes.get(2).routes, []);
assert.deepEqual(nodes.get(3).valueTrigger.sources, [2]);
assert.deepEqual(nodes.get(4).valueTrigger.sources, [0, 2]);
assert.equal(nodes.get(4).valueTrigger.label, 'On change');
assert.deepEqual(nodes.get(5).valueTrigger.sources, []);
assert.match(nodes.get(5).valueTrigger.issue, /Value cell B1 is missing/);
assert.equal(nodes.get(6).valueTrigger, undefined);

const moved = WorkerFlow.resolve(WorkerFlow.project(items, [
  { slot: 0, to_coord: { col: 0, row: 2 } },
  { slot: 2, to_coord: { col: 99000, row: 1 } },
]), columns);
assert.deepEqual(moved.get(1).valueTrigger.sources, [0]);
assert.deepEqual(moved.get(3).valueTrigger.sources, []);
assert.deepEqual(moved.get(4).valueTrigger.sources, [0, 2]);

const rects = new Map(items.map(({ slotIndex, coord: { col, row } }) => [slotIndex, {
  left: col * 244 + 1, right: col * 244 + 219, top: row * 76 + 23, bottom: row * 76 + 53,
}]));
const geometry = {
  rects, viewport: { width: 1000, height: 240 }, gap: 24, selectedSlot: 1,
  guides: { x: [-12, 232, 476, 720], y: [0, 76, 152] },
};
const drawing = WorkerFlow.draw(nodes, geometry);
const trigger = drawing.paths.find(path => path.source === 0 && path.target === 1);
assert.equal(trigger.kind, 'value-trigger');
assert.ok(trigger.active);
const endpoints = [...trigger.d.matchAll(/[ML]([\d.-]+) ([\d.-]+)/g)].map(match => match.slice(1).map(Number));
const onCard = ([x, y], { left, right, top, bottom }) =>
  (x === left || x === right) && y >= top && y <= bottom ||
  (y === top || y === bottom) && x >= left && x <= right;
assert.ok(onCard(endpoints[0], rects.get(0)));
assert.ok(onCard(endpoints.at(-1), rects.get(1)));
assert.ok(trigger.arrow.includes(`L${endpoints.at(-1).join(' ')}L`));
assert.equal(drawing.labels.find(label => label.key === trigger.key).text, 'New value >= 10');
assert.equal(drawing.labels.find(label => label.source === 2 && label.target === 3).text, 'Contains "ready"');
assert.equal(drawing.paths.filter(path => path.target === 4).length, 2);

const offscreen = WorkerFlow.draw(nodes, { ...geometry, rects: new Map([[1, rects.get(1)]]) });
const continuation = offscreen.paths.find(path => path.key === trigger.key);
assert.equal(continuation.kind, 'value-trigger');
assert.match(offscreen.labels.find(label => label.key === trigger.key).text, /New value >= 10/);
""")


def test_worker_flow_keeps_labeled_diagonal_trigger_in_the_row_gutter():
    _check_node(r"""
const assert = require('node:assert/strict');
global.window = global;
require('./static/gridGeometry.js');
require('./static/workerFlow.js');

const player = name => ({
  name, activation: 'on_value_change', value_trigger_ref: 'Round', disposition: 'done',
});
const items = [
  [0, 0, { name: 'Start', disposition: 'review' }],
  [0, 2, player('Player A')],
  [1, 2, player('Player B')],
  [2, 1, { ...player('Scorer'), value_trigger_ref: 'Move',
    value_trigger_condition_operator: '>=', value_trigger_condition_value: '2' }],
  [0, 1, { name: 'Round', type: 'value' }],
  [1, 1, { name: 'Move', type: 'value' }],
  [0, 3, { name: 'Player A Move', type: 'value' }],
  [1, 3, { name: 'Player B Move', type: 'value' }],
].map(([col, row, worker], slotIndex) => ({ coord: { col, row }, worker, slotIndex }));
const nodes = WorkerFlow.resolve(items, [{ key: 'done', label: 'Done' }, { key: 'review', label: 'Review' }]);
const rects = new Map(items.map(({ slotIndex, coord: { col, row } }) => {
  const left = 24 + col * 244;
  const top = 27 + row * 152;
  return [slotIndex, { left, right: left + 218, top, bottom: top + 106 }];
}));
const { paths, labels } = WorkerFlow.draw(nodes, {
  rects, viewport: { width: 752, height: 613 }, gap: 24,
  guides: { x: [11, 255, 499, 743], y: [4, 156, 308, 460] },
});
const pointsOf = path => [...path.matchAll(/[ML]([\d.-]+) ([\d.-]+)/g)].map(match => match.slice(1).map(Number));
const diagonal = paths.find(path => path.source === 4 && path.target === 2);
const points = pointsOf(diagonal.d);
const [startX, startY] = points[0];
const [endX, endY] = points.at(-1);
assert.equal(startY, rects.get(4).bottom);
assert.equal(endY, rects.get(2).top);
assert.deepEqual(pointsOf(diagonal.arrow)[1], points.at(-1));
for (let i = 1; i < points.length; i++) {
  assert.ok(points[i][0] >= points[i - 1][0], `Connector backtracks: ${diagonal.d}`);
  assert.ok(points[i][1] >= points[i - 1][1], `Connector leaves the row gutter: ${diagonal.d}`);
}
const label = labels.find(label => label.key === diagonal.key);
assert.equal(label.text, 'On write');
assert.ok(label.x - label.width / 2 > startX);
assert.ok(label.x + label.width / 2 < endX);
assert.ok(points.some(([x, y], i) => i > 0 && y === label.y && points[i - 1][1] === y &&
  points[i - 1][0] <= label.x - label.width / 2 && x >= label.x + label.width / 2));
const crossing = paths.find(path => path.source === 4 && path.target === 1);
const crossingX = pointsOf(crossing.d)[1][0];
assert.ok(Math.abs(label.x - crossingX) >= label.width / 2 + 2);
""")


def test_worker_flow_previews_moves_and_resizes(tmp_path):
    from tests.test_frontend_add_worker_dialog_playwright import (
        _free_port, _start_server, _wait_for_server, expect, sync_playwright,
    )

    workspace = str(tmp_path / "workspace")
    os.mkdir(workspace)
    bullpen = init_workspace(workspace)
    write_json(os.path.join(bullpen, "layout.json"), {"slots": [
        {"name": "Intake", "col": 0, "row": 0, "disposition": "pass:right", "activation": "on_queue", "watch_column": "inbox"},
        {"name": "Reviewer", "col": 1, "row": 0, "disposition": "review"},
        {"name": "Dispatcher", "col": 1, "row": 1, "disposition": "pass:random", "activation": "on_queue", "watch_column": "review"},
        {"name": "Luis", "col": 2, "row": 0, "disposition": "worker: Reviewer"},
        {
            "name": "Isolated", "col": 3, "row": 3, "disposition": "done", "paused": True,
            "activation": "on_value_change", "value_trigger_scope": "name", "value_trigger_ref": "Value",
            "value_trigger_condition_operator": "contains", "value_trigger_condition_value": "example",
        },
        {"name": "Value", "col": 0, "row": 4, "type": "value", "value": "sample"},
    ]})
    write_json(os.path.join(bullpen, "config.json"), {
        **DEFAULT_CONFIG,
        "grid": {**DEFAULT_CONFIG["grid"], "rowHeight": 120, "rowHeights": {"1": 72}},
    })

    port = _free_port()
    process = _start_server(workspace, port)
    try:
        url = f"http://127.0.0.1:{port}"
        _wait_for_server(url)
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:
                if "Executable doesn't exist" in str(exc) or "MachPortRendezvousServer" in str(exc):
                    pytest.skip("Playwright browser launch is unavailable")
                raise
            with browser:
                page = browser.new_page(viewport={"width": 1600, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url, wait_until="domcontentloaded")
                page.get_by_role("button", name="Workers", exact=True).click()
                toggle = page.get_by_role("button", name="Show connections")
                cards = page.locator(".worker-grid-canvas .worker-card")
                expect(cards).to_have_count(6)
                intake = cards.filter(has=page.locator(".worker-card-name", has_text="Intake"))
                reviewer = cards.filter(has=page.locator(".worker-card-name", has_text="Reviewer"))
                path = page.locator('.worker-flow-path[data-source-slot="0"][data-target-slot="1"] .worker-flow-line')
                expect(toggle).to_have_attribute("aria-pressed", "false")
                normal = reviewer.bounding_box()
                toggle.press("Space")
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(path).to_have_count(1)
                expect(page.locator(".flow-output-handle.connect-handle-active")).to_have_count(0)
                assert reviewer.bounding_box()["x"] == pytest.approx(normal["x"] + 24)
                assert reviewer.bounding_box()["width"] == pytest.approx(normal["width"])
                expect(page.locator(".worker-flow-label text", has_text=re.compile("▤\\s*Review$"))).to_have_count(2)
                expect(page.locator('.worker-flow-path.worker-flow-random[data-source-slot="2"][data-target-slot="1"]')).to_have_count(1)

                dispatcher = cards.filter(has=page.locator(".worker-card-name", has_text="Dispatcher"))
                inbox = page.locator(".worker-flow-label.worker-flow-input", has_text="Inbox").locator("rect")
                queue_input = page.locator(".worker-flow-label.worker-flow-input", has_text="Review").locator("rect")
                queue_output = page.locator(".worker-flow-label.worker-flow-output", has_text="Review").locator("rect")

                def assert_centered_queue_labels():
                    for label, card, above in [(inbox, intake, True), (queue_input, dispatcher, True), (queue_output, reviewer, False)]:
                        label_box = label.bounding_box()
                        card_box = card.bounding_box()
                        assert label_box["x"] + label_box["width"] / 2 == pytest.approx(card_box["x"] + card_box["width"] / 2)
                        if above:
                            assert label_box["y"] + label_box["height"] < card_box["y"]
                        else:
                            assert label_box["y"] > card_box["y"] + card_box["height"]
                    output_box = queue_output.bounding_box()
                    assert output_box["y"] + output_box["height"] < queue_input.bounding_box()["y"]

                assert_centered_queue_labels()

                # Cards and connectors must move in the same render after each wheel event.
                shifts = path.evaluate("""async line => {
                    const viewport = line.closest('.worker-grid-viewport');
                    const card = viewport.querySelector('.worker-card[aria-label^="Worker Intake at "]');
                    const label = viewport.querySelector('.worker-flow-label.worker-flow-input[data-source-slot="2"]');
                    const positions = () => [
                        card.getBoundingClientRect().top,
                        line.getPointAtLength(0).y,
                        label.getBoundingClientRect().top,
                    ];
                    const shifts = [];
                    for (const deltaY of [11.5, 7.25, -8.75, -10]) {
                        const before = positions();
                        viewport.dispatchEvent(new WheelEvent('wheel', { deltaY, cancelable: true }));
                        await Vue.nextTick();
                        shifts.push(positions().map((position, index) => position - before[index]));
                    }
                    return shifts;
                }""")
                for movement, expected in zip(shifts, [-11.5, -7.25, 8.75, 10], strict=True):
                    assert movement == pytest.approx([expected] * 3)

                expect(queue_input).to_have_css("stroke", "rgb(245, 158, 11)")
                expect(queue_output).to_have_css("stroke", "rgb(245, 158, 11)")
                expect(inbox).to_have_css("stroke", "rgb(107, 114, 128)")
                handoff_color = path.evaluate("line => getComputedStyle(line).stroke")
                command = page.locator(".toolbar-quick-create-input")
                command.fill(">manage columns")
                command.press("Enter")
                columns_dialog = page.locator(".column-manager-modal")
                expect(columns_dialog.get_by_role("heading", name="Manage Columns")).to_be_visible()
                columns_dialog.locator('input[type="color"][title="#F59E0B"]').fill("#cb2fa5")
                columns_dialog.get_by_role("button", name="Save", exact=True).click()
                expect(queue_input).to_have_css("stroke", "rgb(203, 47, 165)")
                expect(queue_output).to_have_css("stroke", "rgb(203, 47, 165)")
                expect(page.locator('.worker-flow-path.worker-flow-input[data-source-slot="2"] .worker-flow-arrow')).to_have_css("stroke", "rgb(203, 47, 165)")
                expect(page.locator('.worker-flow-path.worker-flow-output[data-source-slot="1"] .worker-flow-arrow')).to_have_css("stroke", "rgb(203, 47, 165)")
                expect(path).to_have_css("stroke", handoff_color)

                original_path = path.get_attribute("d")
                row_handle = page.locator(".worker-grid-row-resize").first.bounding_box()
                page.mouse.move(row_handle["x"] + 8, row_handle["y"] + 4)
                page.mouse.down()
                page.mouse.move(row_handle["x"] + 8, row_handle["y"] + 31, steps=4)
                expect(path).not_to_have_attribute("d", original_path)
                page.mouse.up()

                taller_path = path.get_attribute("d")
                col_handle = page.locator(".worker-grid-column-resize").first.bounding_box()
                page.mouse.move(col_handle["x"] + 4, col_handle["y"] + 8)
                page.mouse.down()
                page.mouse.move(col_handle["x"] + 45, col_handle["y"] + 8, steps=4)
                expect(path).not_to_have_attribute("d", taller_path)
                page.mouse.up()
                assert_centered_queue_labels()

                # A shift-drag onto B1 previews the swap before pointerup.
                a = intake.bounding_box()
                b = reviewer.bounding_box()
                page.keyboard.down("Shift")
                page.mouse.move(a["x"] + 35, a["y"] + 50)
                page.mouse.down()
                page.mouse.move(b["x"] + 35, b["y"] + 50, steps=8)
                expect(page.locator(".worker-flow-card-preview")).to_have_count(2)
                expect(path).to_have_count(0)
                expect(page.locator('.worker-flow-path[data-source-slot="0"][data-target-slot="3"]')).to_have_count(1)
                assert intake.bounding_box()["x"] == pytest.approx(a["x"])
                page.mouse.up()
                page.keyboard.up("Shift")
                expect(page.locator(".worker-flow-card-preview")).to_have_count(0)
                expect(page.locator('.worker-flow-path[data-source-slot="1"][data-target-slot="3"]')).to_have_count(1)
                assert intake.bounding_box()["x"] == pytest.approx(b["x"])

                page.locator(".worker-flow-details summary").click()
                expect(page.get_by_role("button", name="Luis · C1")).to_be_visible()

                # The native group drag previews every member and clears on dragend.
                page.locator(".worker-flow-details summary").click()
                canvas = page.locator(".worker-grid-canvas")
                row_three = page.locator(".worker-grid-row-header").nth(2).bounding_box()
                transfer = page.evaluate_handle("new DataTransfer()")
                intake.dispatch_event("dragstart", {"dataTransfer": transfer, "clientX": b["x"] + 40, "clientY": b["y"] + 40})
                canvas.dispatch_event("dragover", {"dataTransfer": transfer, "clientX": b["x"] + 40, "clientY": row_three["y"] + 40})
                expect(page.locator(".worker-flow-card-preview", has_text="Intake")).to_be_visible()
                expect(page.locator(".worker-flow-card-preview", has_text="Luis")).to_be_visible()
                intake.dispatch_event("dragend", {"dataTransfer": transfer})
                expect(page.locator(".worker-flow-card-preview")).to_have_count(0)
                expect(page.locator('.worker-flow-path[data-source-slot="1"][data-target-slot="3"]')).to_have_count(1)

                isolated = cards.filter(has=page.locator(".worker-card-name", has_text="Isolated"))
                luis = cards.filter(has=page.locator(".worker-card-name", has_text="Luis"))
                value = cards.filter(has=page.locator(".worker-card-name", has_text="Value"))
                expect(value.locator(".connect-handle")).to_have_count(0)
                toggle.click()
                expect(isolated.locator(".connect-handle")).to_have_count(0)
                toggle.click()
                expect(isolated.locator(".connect-handle")).to_have_count(1)

                origin = isolated.get_attribute("aria-label")
                handle = isolated.locator(".connect-handle-right")
                expect(handle).to_have_attribute("title", "Drag output to another worker")

                def reveal_output_handle():
                    box = isolated.bounding_box()
                    isolated.hover(position={"x": box["width"] - 6, "y": box["height"] / 2})
                    expect(isolated.locator(".connect-handle-active")).to_have_count(1)

                expect(handle).to_have_css("opacity", "0")
                expect(handle).to_have_css("pointer-events", "none")
                reveal_output_handle()
                expect(page.locator(".flow-output-handle.connect-handle-active")).to_have_count(1)
                isolated.hover(position={"x": 40, "y": 45})
                expect(handle).to_have_css("opacity", "0")
                reveal_output_handle()
                handle.drag_to(isolated, target_position={"x": 40, "y": 45})
                expect(page.locator('.worker-flow-path[data-source-slot="4"][data-target-slot="4"]')).to_have_count(0)
                reveal_output_handle()
                handle.drag_to(value, target_position={"x": 40, "y": 45})
                expect(page.locator('.worker-flow-path[data-source-slot="4"][data-target-slot="5"]')).to_have_count(0)
                expect(page.locator('.worker-flow-path.worker-flow-output[data-source-slot="4"]')).to_have_count(1)

                reveal_output_handle()
                handle.drag_to(luis, target_position={"x": 40, "y": 45})
                link = page.locator('.worker-flow-path[data-source-slot="4"][data-target-slot="3"]')
                expect(link).to_have_count(1)
                expect(isolated).to_have_attribute("aria-label", origin)
                expect(page.locator(".flow-output-handle.connect-handle-active")).to_have_count(0)

                trigger = page.locator('.worker-flow-path.worker-flow-value-trigger[data-source-slot="5"][data-target-slot="4"]')
                trigger_label = page.locator('.worker-flow-label.worker-flow-value-trigger[data-source-slot="5"][data-target-slot="4"]')
                expect(trigger).to_have_count(1)
                expect(trigger_label).to_have_text('Contains "example"')
                isolated.hover(position={"x": 40, "y": 45})
                isolated.get_by_title("Actions").click()
                page.get_by_role("button", name="Edit", exact=True).click()
                page.locator(".worker-run-settings-summary").click()
                page.locator(".value-trigger-comparison input").fill("sample")
                page.get_by_role("button", name="Save", exact=True).click()
                expect(trigger_label).to_have_text('Contains "sample"')

                page.get_by_role("button", name="Small Rows").click()
                expect(isolated).to_have_class(re.compile("worker-card--small"))
                isolated.click(position={"x": 45, "y": 15})
                expect(isolated).to_have_class(re.compile(r"\bselected\b"))
                expect(isolated.locator(".card-height-resize-handle")).to_have_count(1)
                reveal_output_handle()
                expect(page.locator(".flow-output-handle.connect-handle-active")).to_have_count(1)

                page.reload(wait_until="domcontentloaded")
                if not toggle.is_visible():
                    page.get_by_role("button", name="Workers", exact=True).click()
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(link).to_have_count(1)
                toggle.click()
                expect(page.locator(".worker-flow-layer")).to_have_count(0)
                assert not errors
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
