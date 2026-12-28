(function () {
  const DIRECTIONS = { up: [0, -1], right: [1, 0], down: [0, 1], left: [-1, 0] };
  const SIDES = Object.keys(DIRECTIONS);
  const OPPOSITE = { up: 'down', down: 'up', left: 'right', right: 'left' };
  const TICKET_TYPES = new Set(['ai', 'shell', 'service', 'marker', 'notification']);
  const CLEARANCE = 3;
  const FAN_OUT = 4;
  const EXPANDED_FAN_OUT = 12;

  function normalizeName(name) {
    // Fold characters individually so final sigma, sharp S, and ligatures
    // match across cases. Cherokee folds to uppercase, and dotless i stays put.
    return Array.from(String(name || '').trim(), letter => {
      if (letter === '\u0131') return letter;
      if (/[\u13a0-\u13ff\uab70-\uabbf]/.test(letter)) return letter.toUpperCase();
      return letter.toLowerCase().toUpperCase().toLowerCase();
    }).join('');
  }

  function workerType(worker) {
    return String(worker.type || 'ai').trim() || 'ai';
  }

  function acceptsTickets(worker) {
    return !!worker && TICKET_TYPES.has(workerType(worker));
  }

  function namedDispositionForSlot(workers, slot) {
    const worker = workers?.[slot];
    if (!acceptsTickets(worker)) return null;
    const name = String(worker.name || '').trim();
    if (!name) return null;
    const key = normalizeName(name);
    // The runtime resolves the first matching name. A dropped link needs to
    // identify the chosen card even if the slot order later changes.
    if (workers.some((other, index) => other && index !== slot && normalizeName(other.name) === key)) return null;
    return `worker:${name}`;
  }

  function project(items, moves) {
    const bySlot = new Map(moves.map(move => [move.slot, move]));
    return items.map(item => {
      const move = bySlot.get(item.slotIndex);
      return move ? { ...item, coord: move.to_coord, routeOrder: move.resultSlot ?? move.slot } : item;
    });
  }

  function resolve(items, columns) {
    const nodes = new Map();
    const byName = new Map();
    const byCoord = new Map();
    const eligible = [];
    const columnLabels = new Map(columns.map(column => [column.key, column.label || column.key]));
    const ordered = items.slice().sort((a, b) => (a.routeOrder ?? a.slotIndex) - (b.routeOrder ?? b.slotIndex));
    for (const { worker, coord, slotIndex } of ordered) {
      const type = workerType(worker);
      const name = worker.name || `Worker ${slotIndex + 1}`;
      const node = { slot: slotIndex, coord, name, accepts: TICKET_TYPES.has(type), routes: [] };
      node.output = String(worker.disposition ?? 'review');
      if (type === 'marker' || type === 'notification') node.output = node.output.trim();
      node.markerWithoutOutput = type === 'marker' && !node.output;
      nodes.set(slotIndex, node);
      const key = GridGeometry.coordKey(coord.col, coord.row);
      if (!byCoord.has(key)) byCoord.set(key, node);
      const normalized = normalizeName(name);
      if (!byName.has(normalized)) byName.set(normalized, []);
      byName.get(normalized).push(node);
      if (node.accepts) eligible.push(node);
      if (node.accepts && worker.activation === 'on_queue') {
        const column = worker.watch_column;
        node.routes.push(columnLabels.has(column)
          ? { kind: 'input', label: columnLabels.get(column) }
          : { kind: 'input', label: column || 'Ticket column', issue: column ? 'Watched column is missing' : 'Choose a watched column' });
      }
    }

    for (const node of eligible) {
      const { output, coord } = node;
      if (node.markerWithoutOutput) continue;
      const neighbor = direction => {
        const [dx, dy] = DIRECTIONS[direction];
        return byCoord.get(GridGeometry.coordKey(coord.col + dx, coord.row + dy));
      };
      if (output.startsWith('worker:')) {
        const name = output.slice('worker:'.length).trim();
        const matches = byName.get(normalizeName(name)) || [];
        const target = matches[0];
        let issue = '';
        if (!target) issue = 'Worker is missing';
        else if (!target.accepts) issue = 'First matching worker cannot accept tickets';
        else if (matches.length > 1) issue = 'Multiple workers match. The first slot is used';
        node.routes.push({ kind: 'worker', label: name || 'Named worker', targets: target?.accepts ? [target.slot] : [], issue });
      } else if (output === 'pass:random') {
        const targets = SIDES.map(neighbor).filter(target => target?.accepts).map(target => target.slot);
        node.routes.push({ kind: 'random', label: 'Random direction', targets, issue: targets.length ? '' : 'No eligible neighbor' });
      } else if (output.startsWith('pass:') && SIDES.includes(output.slice(5))) {
        const direction = output.slice(5);
        const target = neighbor(direction);
        const [dx, dy] = DIRECTIONS[direction];
        const cell = GridGeometry.coordToCellRef({ col: coord.col + dx, row: coord.row + dy });
        const issue = !target ? 'Adjacent cell is empty or outside the grid' : !target.accepts ? 'Adjacent worker cannot accept tickets' : '';
        node.routes.push({ kind: 'worker', label: `Pass ${direction}${cell ? ` · ${cell}` : ''}`, direction, targets: target?.accepts ? [target.slot] : [], issue });
      } else if (output.startsWith('random:')) {
        const name = output.slice('random:'.length).trim();
        const matches = name ? byName.get(normalizeName(name)) || [] : eligible;
        const targets = matches.filter(target => target !== node && target.accepts).map(target => target.slot);
        const label = name ? `Random worker · ${name}` : 'Random worker';
        node.routes.push({ kind: 'random', label, targets, issue: targets.length ? '' : 'No eligible worker in the pool' });
      } else {
        const key = output.trim();
        node.routes.push(columnLabels.has(key)
          ? { kind: 'output', label: columnLabels.get(key) }
          : { kind: 'output', label: key || 'Ticket column', issue: 'Output does not name a configured column or route' });
      }
    }
    return nodes;
  }

  function port(rect, side, lane = 0) {
    const { left, right, top, bottom } = rect;
    if (side === 'left' || side === 'right') {
      const x = side === 'left' ? left : right;
      const y = Math.max(top + 7, Math.min(bottom - 7, (top + bottom) / 2 + lane));
      return [x, y];
    }
    const x = Math.max(left + 7, Math.min(right - 7, (left + right) / 2 + lane));
    return [x, side === 'up' ? top : bottom];
  }

  function offset([x, y], side, distance) {
    const [dx, dy] = DIRECTIONS[side];
    return [x + dx * distance, y + dy * distance];
  }

  function clearPath(points, obstacles, source, target) {
    for (let i = 1; i < points.length; i++) {
      const [ax, ay] = points[i - 1];
      const [bx, by] = points[i];
      for (const rect of obstacles) {
        if ((i === 1 && rect === source) || (i === points.length - 1 && rect === target)) continue;
        if (Math.min(ax, bx) < rect.right + CLEARANCE && Math.max(ax, bx) > rect.left - CLEARANCE &&
            Math.min(ay, by) < rect.bottom + CLEARANCE && Math.max(ay, by) > rect.top - CLEARANCE) return false;
      }
    }
    return true;
  }

  function workerPath(source, target, direction, lane, gap, guides, obstacles) {
    const distance = gap / 2 + lane / 3;
    const routingPairs = direction ? [[direction, OPPOSITE[direction]]] : SIDES.flatMap(a => SIDES.map(b => [a, b]));
    const self = source === target;
    const closestGuides = (values, a, b) => values.slice()
      .sort((x, y) => Math.min(Math.abs(x - a), Math.abs(x - b)) - Math.min(Math.abs(y - a), Math.abs(y - b)))
      .slice(0, 8).map(value => value + lane / 3);
    const xGuides = closestGuides(guides.x, (source.left + source.right) / 2, (target.left + target.right) / 2);
    const yGuides = closestGuides(guides.y, (source.top + source.bottom) / 2, (target.top + target.bottom) / 2);
    let best = null;
    let cost = Infinity;
    for (const [a, b] of routingPairs) {
      if (self && (a === b || OPPOSITE[a] === b)) continue;
      const start = port(source, a, lane);
      const end = port(target, b, lane);
      const [x, y] = offset(start, a, distance);
      const [u, v] = offset(end, b, distance);
      const candidates = [[[x, v]], [[u, y]]];
      for (const middle of xGuides) candidates.push([[middle, y], [middle, v]]);
      for (const middle of yGuides) candidates.push([[x, middle], [u, middle]]);
      for (const turns of candidates) {
        const points = [start, [x, y], ...turns, [u, v], end];
        let length = 0;
        for (let i = 1; i < points.length; i++) {
          length += Math.abs(points[i][0] - points[i - 1][0]) + Math.abs(points[i][1] - points[i - 1][1]);
        }
        const score = length + turns.length * 5;
        if (score >= cost || !clearPath(points, obstacles, source, target)) continue;
        best = points;
        cost = score;
      }
    }
    return best;
  }

  function arrowPath(points, reverse = false) {
    const order = reverse ? points.slice().reverse() : points;
    const [x, y] = order.at(-1);
    const [px, py] = order.at(-2);
    const dx = Math.sign(x - px);
    const dy = Math.sign(y - py);
    const depth = Math.min(7, Math.abs(x - px) + Math.abs(y - py));
    const wing = sign => `${x - depth * dx + 3.5 * dy * sign} ${y - depth * dy - 3.5 * dx * sign}`;
    return `M${wing(1)}L${x} ${y}L${wing(-1)}`;
  }

  function pathData(points) {
    return points.map(([x, y], index) => `${index ? 'L' : 'M'}${x} ${y}`).join('');
  }

  function draw(nodes, { rects, viewport, guides, gap, selectedSlot }) {
    const paths = [];
    const labels = [];
    const stubs = [];
    const segments = [];
    const boxes = Array.from(rects.values());
    const visible = rect => rect && rect.right > 0 && rect.left < viewport.width && rect.bottom > 0 && rect.top < viewport.height;
    const reservedLabels = boxes.slice();
    const paletteSize = 8;
    const edgeBudget = 320;
    const edgeLane = (from, to) => {
      const low = Math.min(from, to);
      const high = Math.max(from, to);
      return (from <= to ? -1 : 1) * (4 + (low * 3 + high) % 5);
    };
    const addPath = (key, source, target, kind, points, reverse = false) => {
      paths.push({ key, source, target, kind, d: pathData(points), arrow: arrowPath(points, reverse) });
      for (let i = 1; i < points.length; i++) {
        const [ax, ay] = points[i - 1];
        const [bx, by] = points[i];
        segments.push({ left: Math.min(ax, bx), right: Math.max(ax, bx), top: Math.min(ay, by), bottom: Math.max(ay, by) });
      }
    };
    const truncate = (label, n) => label.length > n ? `${label.slice(0, Math.max(1, n - 1))}…` : label;

    function stub({ key, from, slot, target = null, kind, label, reverse = false, lane = 0, preferred = [], fixedSide = null }) {
      const sides = fixedSide ? [fixedSide] : [...new Set([...preferred, 'down', 'up', 'right', 'left'])];
      const distance = fixedSide ? 13 : gap / 2;
      for (const short of [false, true]) {
        for (const side of sides) {
          const start = port(from, side, lane);
          const anchor = offset(start, side, distance);
          const queue = kind === 'input' || kind === 'output';
          const glyph = queue ? '▤' : kind === 'warning' ? '!' : kind === 'random' ? '?' : '…';
          const text = short ? glyph : truncate(label, 20);
          const width = text.length * 6.5 + 13 + (queue && !short ? 10 : 0);
          const x = side === 'right' ? anchor[0] + width / 2 : side === 'left' ? anchor[0] - width / 2 : anchor[0];
          const y = anchor[1];
          const rect = { left: x - width / 2, right: x + width / 2, top: y - 8, bottom: y + 8 };
          const points = [start, (side === 'down' || side === 'up') ? offset(anchor, OPPOSITE[side], 7) : anchor];
          if (rect.left < 0 || rect.right > viewport.width || rect.top < 0 || rect.bottom > viewport.height) continue;
          const overlaps = box => rect.left < box.right + 2 && rect.right > box.left - 2 && rect.top < box.bottom + 2 && rect.bottom > box.top - 2;
          if (reservedLabels.some(overlaps) || segments.some(overlaps)) continue;
          if (!clearPath(points, reservedLabels, from, null)) continue;
          reservedLabels.push(rect);
          addPath(key, slot, target, kind, points, reverse);
          labels.push({ key, source: slot, target, kind, x, y, width, text, queue: queue && !short });
          return;
        }
      }
      // If a label cannot fit, leave a short connector at a clear port.
      for (const side of sides) {
        const start = port(from, side, lane);
        const end = offset(start, side, 9);
        if (end[0] < 0 || end[0] > viewport.width || end[1] < 0 || end[1] > viewport.height) continue;
        if (!clearPath([start, end], reservedLabels, from, null)) continue;
        addPath(key, slot, target, kind, [start, end], reverse);
        return;
      }
    }

    const order = Array.from(nodes.values());
    order.sort((a, b) => Number(b.slot === selectedSlot) - Number(a.slot === selectedSlot));
    // Give queue labels first use of the space directly above and below cards.
    // Worker-to-worker paths can use another port when that space is occupied.
    for (const node of order) {
      const from = rects.get(node.slot);
      if (!visible(from)) continue;
      for (const route of node.routes) {
        if (route.kind !== 'input' && route.kind !== 'output') continue;
        const input = route.kind === 'input';
        stub({ key: `${node.slot}-${route.kind}`, slot: node.slot, from, kind: route.issue ? 'warning' : route.kind,
          label: route.issue ? `! ${route.label}` : route.label, reverse: input, fixedSide: input ? 'up' : 'down' });
      }
    }
    const workerPathLimit = paths.length + edgeBudget;
    for (const node of order) {
      const { slot } = node;
      const from = rects.get(slot);
      const sourceVisible = visible(from);
      for (const route of node.routes) {
        if (route.kind === 'input' || route.kind === 'output') continue;
        let targets = route.targets || [];
        if (route.kind === 'random' && targets.length > FAN_OUT) {
          if (sourceVisible) stubs.push({ key: `${slot}-pool`, slot, from, kind: 'random', label: `? ${targets.length} candidates`, lane: -32 });
          targets = slot === selectedSlot ? targets.filter(target => visible(rects.get(target))).slice(0, EXPANDED_FAN_OUT)
            : sourceVisible && targets.includes(selectedSlot) ? [selectedSlot] : [];
        }
        if (sourceVisible && route.issue) {
          stubs.push({ key: `${slot}-${route.kind}-issue`, slot, from, kind: 'warning', label: `! ${route.label}`, lane: 36, preferred: ['up'] });
        }

        for (const targetSlot of targets) {
          if (paths.length >= workerPathLimit) break;
          const to = rects.get(targetSlot);
          const targetVisible = visible(to);
          if (!sourceVisible && !targetVisible) continue;
          const target = nodes.get(targetSlot);
          const key = `${slot}-${targetSlot}`;
          const lane = edgeLane(slot, targetSlot);
          const dc = target.coord.col - node.coord.col;
          const dr = target.coord.row - node.coord.row;
          const adjacent = Math.abs(dc) + Math.abs(dr) === 1;
          const direction = route.direction || (adjacent && route.kind === 'random'
            ? SIDES.find(side => DIRECTIONS[side][0] === dc && DIRECTIONS[side][1] === dr) : null);
          if (sourceVisible && targetVisible) {
            const points = workerPath(from, to, direction, lane, gap, guides, reservedLabels) ||
              (direction && workerPath(from, to, null, lane, gap, guides, reservedLabels));
            if (points) {
              addPath(key, slot, targetSlot, route.kind, points);
              continue;
            }
          }
          const horizontal = dc < 0 ? 'left' : 'right';
          const vertical = dr < 0 ? 'up' : 'down';
          const sides = Math.abs(dc) >= Math.abs(dr) ? [horizontal, vertical] : [vertical, horizontal];
          const local = sourceVisible ? from : to;
          const otherNode = sourceVisible ? target : node;
          stubs.push({ key, slot, target: targetSlot, from: local, kind: route.kind === 'random' ? 'random' : 'continuation',
            label: `… ${GridGeometry.coordToCellRef(otherNode.coord)} ${otherNode.name}`, reverse: !sourceVisible, lane,
            preferred: sourceVisible ? sides : sides.map(side => OPPOSITE[side]) });
        }
      }
    }

    for (const terminal of stubs) stub(terminal);

    for (const graphic of [...paths, ...labels]) {
      graphic.color = graphic.source % paletteSize;
      graphic.active = selectedSlot != null && (graphic.source === selectedSlot || graphic.target === selectedSlot);
    }
    paths.sort((a, b) => Number(a.active) - Number(b.active));
    return { paths, labels };
  }

  window.WorkerFlow = { acceptsTickets, namedDispositionForSlot, project, resolve, draw, FAN_OUT };
})();
