(function () {
  const DIRECTIONS = { up: [0, -1], right: [1, 0], down: [0, 1], left: [-1, 0] };
  const SIDES = Object.keys(DIRECTIONS);
  const OPPOSITE = { up: 'down', down: 'up', left: 'right', right: 'left' };
  const TICKET_TYPES = new Set(['ai', 'shell', 'service', 'marker', 'notification']);
  const VALUE_TRIGGER_TYPES = new Set(['ai', 'shell', 'notification']);
  const COMPARISON_OPERATORS = new Set(['<', '<=', '==', '>', '>=']);
  const CLEARANCE = 3;
  const LABEL_HALF_HEIGHT = 8;
  const LABEL_CLEARANCE = 2;
  const FAN_OUT = 4;
  const EXPANDED_FAN_OUT = 12;
  const PALETTE_SIZE = 12;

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

  function valueTriggerLabel(worker) {
    const operator = worker.value_trigger_condition_operator;
    const value = String(worker.value_trigger_condition_value ?? '').trim();
    if (operator === 'contains') return `Contains ${JSON.stringify(value)}`;
    if (COMPARISON_OPERATORS.has(operator)) return `New value ${operator} ${value || '""'}`;
    return worker.value_trigger_fire_on_noop === false ? 'On change' : 'On write';
  }

  function resolve(items, columns) {
    const nodes = new Map();
    const byName = new Map();
    const byCoord = new Map();
    const valuesByName = new Map();
    const valueSlots = [];
    const eligible = [];
    const columnsByKey = new Map(columns.map(({ key, label, color }) => [key, { label: label || key, columnColor: color || undefined }]));
    const ordered = items.slice().sort((a, b) => (a.routeOrder ?? a.slotIndex) - (b.routeOrder ?? b.slotIndex));
    for (const { worker, coord, slotIndex } of ordered) {
      const type = workerType(worker);
      const name = worker.name || `Worker ${slotIndex + 1}`;
      const node = { slot: slotIndex, coord, name, accepts: TICKET_TYPES.has(type), isValue: type === 'value', routes: [] };
      node.output = String(worker.disposition ?? 'review');
      if (type === 'marker' || type === 'notification') node.output = node.output.trim();
      node.markerWithoutOutput = type === 'marker' && !node.output;
      nodes.set(slotIndex, node);
      const key = GridGeometry.coordKey(coord.col, coord.row);
      if (!byCoord.has(key)) byCoord.set(key, node);
      const normalized = normalizeName(name);
      if (!byName.has(normalized)) byName.set(normalized, []);
      byName.get(normalized).push(node);
      if (node.isValue) {
        valueSlots.push(slotIndex);
        const valueName = normalizeName(worker.name);
        if (!valuesByName.has(valueName)) valuesByName.set(valueName, []);
        valuesByName.get(valueName).push(slotIndex);
      }
      if (node.accepts) eligible.push(node);
      if (node.accepts && worker.activation === 'on_queue') {
        const key = worker.watch_column;
        const column = columnsByKey.get(key);
        node.routes.push(column
          ? { kind: 'input', ...column }
          : { kind: 'input', label: key || 'Ticket column', issue: key ? 'Watched column is missing' : 'Choose a watched column' });
      }
    }

    for (const { worker, slotIndex } of ordered) {
      if (worker.activation !== 'on_value_change' || !VALUE_TRIGGER_TYPES.has(workerType(worker))) continue;
      const scope = worker.value_trigger_scope || 'name';
      const ref = String(worker.value_trigger_ref || '').trim();
      let sources = [];
      if (scope === 'any') {
        sources = valueSlots;
      } else if (scope === 'coord') {
        const coord = GridGeometry.parseCellRef(ref);
        const source = coord && byCoord.get(GridGeometry.coordKey(coord.col, coord.row));
        if (source?.isValue) sources = [source.slot];
      } else if (ref) {
        sources = valuesByName.get(normalizeName(ref)) || [];
      }
      const issue = sources.length ? '' : scope === 'any' ? 'No Value cells in the grid'
        : ref ? `Value cell ${ref} is missing` : 'Choose a Value cell';
      nodes.get(slotIndex).valueTrigger = { scope, sources, label: valueTriggerLabel(worker), issue };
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
        const column = columnsByKey.get(key);
        node.routes.push(column
          ? { kind: 'output', ...column }
          : { kind: 'output', label: key || 'Ticket column', issue: 'Output does not name a configured column or route' });
      }
    }
    assignColors(nodes);
    return nodes;
  }

  function assignColors(nodes) {
    const colorsByEndpoint = new Map();
    const order = Array.from(nodes.values()).sort((a, b) => a.slot - b.slot);
    for (const node of order) {
      if (!node.routes.length) continue;
      const endpoints = new Set([node.slot]);
      for (const route of node.routes) {
        for (const target of route.targets || []) endpoints.add(target);
      }
      const counts = new Array(PALETTE_SIZE).fill(0);
      for (const slot of endpoints) {
        if (!colorsByEndpoint.has(slot)) colorsByEndpoint.set(slot, new Array(PALETTE_SIZE).fill(0));
        const used = colorsByEndpoint.get(slot);
        for (let i = 0; i < PALETTE_SIZE; i++) counts[i] += used[i];
      }
      const preferred = node.slot % PALETTE_SIZE;
      node.color = preferred;
      for (let offset = 1; offset < PALETTE_SIZE && counts[node.color]; offset++) {
        const candidate = (preferred + offset) % PALETTE_SIZE;
        if (counts[candidate] < counts[node.color]) node.color = candidate;
      }
      for (const slot of endpoints) colorsByEndpoint.get(slot)[node.color]++;
    }
  }

  function port(rect, side, lane = 0, inset = 7) {
    const { left, right, top, bottom } = rect;
    if (side === 'left' || side === 'right') {
      const x = side === 'left' ? left : right;
      const y = Math.max(top + inset, Math.min(bottom - inset, (top + bottom) / 2 + lane));
      return [x, y];
    }
    const x = Math.max(left + inset, Math.min(right - inset, (left + right) / 2 + lane));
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

  function workerPath(source, target, direction, lane, gap, guides, obstacles, placeLabel) {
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
        if ((!placeLabel || best?.label) && score >= cost) continue;
        if (!clearPath(points, obstacles, source, target)) continue;
        const label = placeLabel?.(points);
        if (!label && (best?.label || score >= cost)) continue;
        best = { points, label };
        cost = score;
      }
    }
    return best;
  }

  function sharedGutterPaths(links, obstacles) {
    const groups = new Map();
    for (const link of links) {
      if (!link.sourceVisible || !link.targetVisible) continue;
      // A named link can approach along either axis, even across empty
      // columns or rows. A directional pass keeps its configured side.
      const sides = link.direction ? [OPPOSITE[link.direction]] : [
        link.dc && (link.dc > 0 ? 'left' : 'right'),
        link.dr && (link.dr > 0 ? 'up' : 'down'),
      ];
      for (const side of sides) {
        if (!side) continue;
        const key = `${link.targetSlot}-${side}`;
        if (!groups.has(key)) groups.set(key, { side, links: [] });
        groups.get(key).links.push(link);
      }
    }

    const paths = new Map();
    // Prefer the approach shared by the most sources. Diagonal sources can
    // still use another side if the larger group had no clear path for them.
    const approaches = Array.from(groups.values()).sort((a, b) =>
      b.links.length - a.links.length || Math.abs(DIRECTIONS[b.side][0]) - Math.abs(DIRECTIONS[a.side][0]));
    for (const { side, links: candidates } of approaches) {
      const incoming = candidates.filter(link => !paths.has(link.key));
      if (incoming.length < 2) continue;
      const axis = side === 'left' || side === 'right' ? 0 : 1;
      const along = 1 - axis;
      const target = incoming[0].to;
      const center = port(target, side);
      const targetSpan = axis === 0 ? target.bottom - target.top : target.right - target.left;
      const last = incoming.length - 1;
      const portStep = Math.min(7, (targetSpan - 8) / last);
      const arrival = incoming.map(link => ({ link, start: port(link.from, OPPOSITE[side]) }));
      arrival.sort((a, b) => a.start[along] - b.start[along] || a.link.slot - b.link.slot);
      const entries = arrival.map((edge, i) => ({ ...edge, end: port(target, side, (i - last / 2) * portStep, 4) }));
      // Give the outermost sources the lanes nearest the destination so their
      // longer runs need fewer crossings at the source cards.
      entries.sort((a, b) => Math.abs(a.start[along] - center[along]) - Math.abs(b.start[along] - center[along]));
      const sign = side === 'left' || side === 'up' ? 1 : -1;
      const span = Math.min(...entries.map(({ start }) => sign * (center[axis] - start[axis])));
      if (span <= 8) continue;
      const laneStep = (span - 8) / last;
      const wing = Math.max(1, Math.min(3.5, (portStep - 1) / 2));
      entries.forEach(({ link, start, end }, i) => {
        const lane = center[axis] - sign * (span - 4 - i * laneStep);
        const turnFrom = start.slice();
        const turnTo = end.slice();
        turnFrom[axis] = lane;
        turnTo[axis] = lane;
        const points = [start, turnFrom, turnTo, end];
        if (clearPath(points, obstacles, link.from, link.to)) paths.set(link.key, { points, wing });
      });
    }
    return paths;
  }

  function arrowPath(points, reverse = false, wingWidth = 3.5) {
    const order = reverse ? points.slice().reverse() : points;
    const [x, y] = order.at(-1);
    const [px, py] = order.at(-2);
    const dx = Math.sign(x - px);
    const dy = Math.sign(y - py);
    const depth = Math.min(7, Math.abs(x - px) + Math.abs(y - py));
    const wing = sign => `${x - depth * dx + wingWidth * dy * sign} ${y - depth * dy - wingWidth * dx * sign}`;
    return `M${wing(1)}L${x} ${y}L${wing(-1)}`;
  }

  function pathData(points) {
    return points.map(([x, y], index) => `${index ? 'L' : 'M'}${x} ${y}`).join('');
  }

  function draw(nodes, { rects, viewport, guides, gap, selectedSlot }) {
    const paths = [];
    const labels = [];
    const links = [];
    const stubs = [];
    const segments = [];
    const boxes = Array.from(rects.values());
    const { left: viewLeft = 0, top: viewTop = 0, width, height } = viewport;
    const viewRight = viewLeft + width;
    const viewBottom = viewTop + height;
    const visible = rect => rect && rect.right > viewLeft && rect.left < viewRight && rect.bottom > viewTop && rect.top < viewBottom;
    const reservedLabels = boxes.slice();
    const edgeBudget = 320;
    const edgeLane = (from, to) => {
      const low = Math.min(from, to);
      const high = Math.max(from, to);
      return (from <= to ? -1 : 1) * (4 + (low * 3 + high) % 5);
    };
    const addPath = (key, source, target, kind, points, { reverse = false, wing, columnColor } = {}) => {
      const viewportPoints = points.map(([x, y]) => [x - viewLeft, y - viewTop]);
      paths.push({ key, source, target, kind, columnColor, d: pathData(viewportPoints), arrow: arrowPath(viewportPoints, reverse, wing) });
      for (let i = 1; i < points.length; i++) {
        const [ax, ay] = points[i - 1];
        const [bx, by] = points[i];
        segments.push({ left: Math.min(ax, bx), right: Math.max(ax, bx), top: Math.min(ay, by), bottom: Math.max(ay, by) });
      }
    };
    const truncate = (label, n) => label.length > n ? `${label.slice(0, Math.max(1, n - 1))}…` : label;
    const labelBounds = (x, y, width) => ({
      left: x - width / 2, right: x + width / 2, top: y - LABEL_HALF_HEIGHT, bottom: y + LABEL_HALF_HEIGHT,
    });
    const labelFits = rect => {
      if (rect.left < viewLeft || rect.right > viewRight || rect.top < viewTop || rect.bottom > viewBottom) return false;
      const overlaps = box => rect.left < box.right + LABEL_CLEARANCE && rect.right > box.left - LABEL_CLEARANCE &&
        rect.top < box.bottom + LABEL_CLEARANCE && rect.bottom > box.top - LABEL_CLEARANCE;
      return !reservedLabels.some(overlaps) && !segments.some(overlaps);
    };

    function slideHorizontalLabel(ax, bx, y, width) {
      const halfWidth = width / 2;
      const min = Math.max(viewLeft + halfWidth, Math.min(ax, bx) + halfWidth + 4);
      const max = Math.min(viewRight - halfWidth, Math.max(ax, bx) - halfWidth - 4);
      if (min > max || y - LABEL_HALF_HEIGHT < viewTop || y + LABEL_HALF_HEIGHT > viewBottom) return null;

      // Project each obstacle into the range of label centers it blocks.
      const padX = halfWidth + LABEL_CLEARANCE;
      const padY = LABEL_HALF_HEIGHT + LABEL_CLEARANCE;
      const blocked = [];
      for (const boxes of [reservedLabels, segments]) {
        for (const box of boxes) {
          if (y - padY >= box.bottom || y + padY <= box.top) continue;
          const left = box.left - padX;
          const right = box.right + padX;
          if (left < max && right > min) blocked.push([left, right]);
        }
      }
      blocked.sort((a, b) => a[0] - b[0]);
      const center = Math.max(min, Math.min(max, (ax + bx) / 2));
      let right = center;
      for (const [start, end] of blocked) {
        if (start < right && right < end) right = end;
      }
      let left = center;
      for (let i = blocked.length - 1; i >= 0; i--) {
        const [start, end] = blocked[i];
        if (start < left && left < end) left = start;
      }
      if (left >= min && (right > max || center - left <= right - center)) return left;
      return right <= max ? right : null;
    }

    function labelOnPath(points, fullText) {
      const text = truncate(fullText, 24);
      const width = text.length * 6.5 + 13;
      for (let i = 1; i < points.length; i++) {
        const [ax, ay] = points[i - 1];
        const [bx, by] = points[i];
        if (Math.abs(bx - ax) < width + 8 && Math.abs(by - ay) < 24) continue;
        const x = (ax + bx) / 2;
        const y = (ay + by) / 2;
        if (labelFits(labelBounds(x, y, width))) return { x, y, width, text };
        if (ay === by) {
          const shiftedX = slideHorizontalLabel(ax, bx, y, width);
          if (shiftedX !== null) return { x: shiftedX, y, width, text };
        }
      }
      return null;
    }

    function stub({ key, from, slot, target = null, kind, label, columnColor, reverse = false, lane = 0, preferred = [], fixedSide = null }) {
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
          const rect = labelBounds(x, y, width);
          const points = [start, (side === 'down' || side === 'up') ? offset(anchor, OPPOSITE[side], 7) : anchor];
          if (!labelFits(rect)) continue;
          if (!clearPath(points, reservedLabels, from, null)) continue;
          reservedLabels.push(rect);
          addPath(key, slot, target, kind, points, { reverse, columnColor });
          labels.push({ key, source: slot, target, kind, columnColor, x, y, width, text, queue: queue && !short });
          return;
        }
      }
      // If a label cannot fit, leave a short connector at a clear port.
      for (const side of sides) {
        const start = port(from, side, lane);
        const end = offset(start, side, 9);
        if (end[0] < viewLeft || end[0] > viewRight || end[1] < viewTop || end[1] > viewBottom) continue;
        if (!clearPath([start, end], reservedLabels, from, null)) continue;
        addPath(key, slot, target, kind, [start, end], { reverse, columnColor });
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
          label: route.issue ? `! ${route.label}` : route.label, columnColor: route.columnColor,
          reverse: input, fixedSide: input ? 'up' : 'down' });
      }
    }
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
          if (links.length >= edgeBudget) break;
          const to = rects.get(targetSlot);
          const targetVisible = visible(to);
          if (!sourceVisible && !targetVisible) continue;
          const target = nodes.get(targetSlot);
          const key = `${slot}-${targetSlot}`;
          const dc = target.coord.col - node.coord.col;
          const dr = target.coord.row - node.coord.row;
          const adjacent = Math.abs(dc) + Math.abs(dr) === 1;
          const direction = route.direction || (adjacent && route.kind === 'random'
            ? SIDES.find(side => DIRECTIONS[side][0] === dc && DIRECTIONS[side][1] === dr) : null);
          links.push({ key, slot, targetSlot, kind: route.kind, from, to, sourceVisible, targetVisible, dc, dr, direction });
        }
      }
    }

    const visibleValues = order.filter(node => node.isValue && visible(rects.get(node.slot))).map(node => node.slot);
    for (const node of order) {
      const trigger = node.valueTrigger;
      if (!trigger) continue;
      const targetSlot = node.slot;
      const to = rects.get(targetSlot);
      const targetVisible = visible(to);
      // Any Value can cover the whole grid. Draw from the visible sources and
      // use a single input endpoint when all of them are outside the viewport.
      const sources = trigger.scope === 'any' ? visibleValues : trigger.sources;
      if (!sources.length && targetVisible) {
        stubs.push({ key: `${targetSlot}-value-input`, slot: targetSlot, from: to,
          kind: trigger.issue ? 'warning' : 'value-trigger',
          label: `${trigger.issue ? '!' : 'Any Value ·'} ${trigger.label}`, reverse: true, preferred: ['up'] });
      }
      for (const slot of sources) {
        if (links.length >= edgeBudget) break;
        const from = rects.get(slot);
        const sourceVisible = visible(from);
        if (!sourceVisible && !targetVisible) continue;
        const source = nodes.get(slot);
        links.push({ key: `${slot}-value-trigger-${targetSlot}`, slot, targetSlot, from, to,
          sourceVisible, targetVisible, kind: 'value-trigger', condition: trigger.label,
          dc: node.coord.col - source.coord.col, dr: node.coord.row - source.coord.row });
      }
    }

    const fanIn = sharedGutterPaths(links, reservedLabels);
    for (const link of links) {
      const { key, slot, targetSlot, kind, from, to, sourceVisible, targetVisible, dc, dr, direction, condition } = link;
      const lane = edgeLane(slot, targetSlot);
      if (sourceVisible && targetVisible) {
        const planned = fanIn.get(key);
        const placeLabel = condition ? points => labelOnPath(points, condition) : null;
        const plannedLabel = planned && placeLabel?.(planned.points);
        const usePlan = planned && (!placeLabel ||
          (plannedLabel && clearPath(planned.points, reservedLabels, from, to)));
        const route = usePlan ? { ...planned, label: plannedLabel }
          : workerPath(from, to, direction, lane, gap, guides, reservedLabels, placeLabel) ||
            (direction && workerPath(from, to, null, lane, gap, guides, reservedLabels));
        if (route) {
          if (route.label) {
            const { x, y, width } = route.label;
            reservedLabels.push(labelBounds(x, y, width));
            labels.push({ key, source: slot, target: targetSlot, kind, ...route.label });
          }
          addPath(key, slot, targetSlot, kind, route.points, { wing: route.wing });
          continue;
        }
      }
      const horizontal = dc < 0 ? 'left' : 'right';
      const vertical = dr < 0 ? 'up' : 'down';
      const sides = Math.abs(dc) >= Math.abs(dr) ? [horizontal, vertical] : [vertical, horizontal];
      const other = nodes.get(sourceVisible ? targetSlot : slot);
      stubs.push({ key, slot, target: targetSlot, from: sourceVisible ? from : to,
        kind: kind === 'random' || condition ? kind : 'continuation',
        label: condition ? `… ${condition}` : `… ${GridGeometry.coordToCellRef(other.coord)} ${other.name}`, reverse: !sourceVisible, lane,
        preferred: sourceVisible ? sides : sides.map(side => OPPOSITE[side]) });
    }
    for (const terminal of stubs) stub(terminal);

    for (const graphic of [...paths, ...labels]) {
      const colorSlot = graphic.kind === 'value-trigger' ? graphic.target ?? graphic.source : graphic.source;
      graphic.color = nodes.get(colorSlot).color;
      graphic.active = selectedSlot != null && (graphic.source === selectedSlot || graphic.target === selectedSlot);
    }
    paths.sort((a, b) => Number(a.active) - Number(b.active));
    return { paths, labels: labels.map(label => ({ ...label, x: label.x - viewLeft, y: label.y - viewTop })) };
  }

  window.WorkerFlow = { acceptsTickets, namedDispositionForSlot, project, resolve, draw, FAN_OUT };
})();
