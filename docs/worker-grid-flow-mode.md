# Worker grid flow mode

First release implemented. The open issues below capture follow-up decisions.

## Purpose

Add a **Show connections** toggle to the Workers header. In this mode, the grid shows how tickets can move between workers and ticket-board columns. Operators can run a test ticket with the view open, inspect configured handoffs, and see how moving a worker would affect its own routes and those of its neighbors.

The view represents the workspace’s configured ticket routes. Ticket-specific overrides, scheduler decisions, retries, and execution history are outside the first release. Existing worker cards remain the controls for running workers, editing routes, and assigning tickets.

## Interaction

- Add a keyboard-operable **Show connections** toggle beside the existing Workers toolbar controls, with a visible pressed state and `aria-pressed`. Default to off. Proposed preference scope is the current workspace in this browser, including across tab changes and reloads.
- Keep the same grid coordinates, selected worker, and logical viewport origin when switching modes. Flow mode adds 24 px column gutters and 44 px row gutters around the same cards. The row gutter fits both queue labels between vertically adjacent cards.
- Replace the compact pass arrow badges with the connection layer while flow mode is on. Hover near the right edge of a ticket worker to reveal its output handle, even when it has no neighbors. Drag the handle onto another ticket worker with a unique name to replace the source’s output with a named handoff. In the standard grid, the handles still set directional passes to adjacent workers.
- Give the selected worker’s incoming and outgoing paths emphasis. Show a compact **Connections** disclosure for that worker with source or destination name, cell or ticket-column label, route type, candidate count when applicable, and any unresolved configuration. Worker entries can use existing go-to behavior to reveal a destination outside the viewport.
- Use the text details as the keyboard and screen-reader equivalent of the graphic. The SVG should be hidden from assistive technology and should let pointer and drop events reach the grid. Use arrowheads, stroke styles, endpoint labels, and selection emphasis alongside color.

## Connection types

Build the graph from the active workspace’s normalized worker layout and ticket column configuration. Resolve relationships across the whole workspace, including workers outside the rendered grid window. Use server ticket-acceptance rules for worker destinations and cover legacy slot coordinates and worker profiles. In particular, runtime ticket acceptance includes service and marker workers. Value workers, Eval workers, and unknown worker types stay visible as cards and can affect connector placement as obstacles.

| Configuration | Proposed display |
| --- | --- |
| `pass:up`, `pass:down`, `pass:left`, `pass:right` | Solid directed line to the eligible worker in the immediately adjacent cell. An empty or ineligible target ends in a warning at the source, with direction, target cell where applicable, and reason in the details. |
| `worker:NAME` | Solid directed line to the worker resolved by the runtime’s trim and case-fold matching. If multiple names match, show the first slot match that runtime uses, with an ambiguity warning. If that first match is ineligible, show the failure at the source. A self-link, when present in existing data, appears as a labeled loop. |
| `pass:random` | Dashed arrows to every eligible cardinal neighbor, up to four. Group the branches visually and describe them as alternatives. Show a warning for zero candidates. |
| `random:NAME` or `random:` | Dashed arrows to all possible candidates for pools of up to four. Larger pools show a labeled `Random worker · N candidates` endpoint at the source. Selecting the source reveals the candidate list and highlights the outgoing branches that fit the display budget. The name filter is an exact normalized match. A blank filter includes every other ticket-accepting worker. A pool of one retains its random style. Show a warning for zero candidates. |
| `activation: on_queue` with `watch_column` | Labeled input endpoint with an arrow from the ticket-board column to the watcher. An unset or missing column has a warning in place of a valid input. |
| Disposition matching a configured ticket column key | Solid arrow from the worker to a labeled output endpoint for that column. A missing or invalid column has an unresolved output with the configured value and, if available from the same runtime rules, the fallback in the details. |

Use the server’s effective defaults, including the normal `review` default. An explicitly blank Marker disposition has no outgoing edge. If another worker targets that Marker, show the incoming edge with a note that the Marker needs an output configured to run the ticket. Report unknown or stale directives next to their source. A warning represents configuration that needs attention even when the runtime has a fallback.

### Ticket column queues

Ticket-column inputs are centered above their worker cards, and outputs are centered below. Use a queue icon and the ticket column’s display name, keyed by the column’s status key. The pill outline and its arrow use the color set in Manage Columns. Arrows point from input queues to cards and from cards to output queues. The same column name can appear beside multiple cards. Put full labels in the connection details if space requires truncating them on the grid.

For example, if Intake outputs to `review` and two Reviewer workers watch it, Intake points to a **Review** output endpoint and each Reviewer receives an arrow from a **Review** input endpoint. The details explain that eligible watchers compete for tickets in that shared column. A single ticket can be claimed by one watcher. An arrow from a producer directly to each watcher would imply a direct handoff and skip the queue.

Keep configured watcher links visible through pauses, empty queues, and active runs. The graph shows a configured claim path. Live counts, queue priority, and which watcher can claim next are candidates for a separate status treatment.

### Random outputs

Use one source color and a shared random label for the branches of a random output. Include all candidates in the details, including those outside the viewport. For a large pool, selecting the source draws up to twelve branches to visible candidates, with the number drawn in the details. Selecting a candidate there can locate its card using the existing navigation. The cutoff of four keeps random worker pools comparable in visual density to random direction.

`random:` can prefer idle, unpaused candidates with empty queues at dispatch and fall back to the broader matching set. The candidate graph stays stable through those state changes. Multiple dashed arrows represent possible destinations for one ticket, and their styles carry no probability ranking. See the [runtime routing and column claim logic](../server/workers.py).

## Grid geometry and live updates

### Shared layout geometry

Use one grid geometry model for cards, row and column headers, resize handles, gutters, pointer conversion, drag images and previews, drop targets, viewport bounds, minimap viewport, and connectors. `BullpenTab` currently mixes uniform column arithmetic with variable row offsets and fractional viewport origins. Extend the existing layout calculations so every caller uses the same positions. See [BullpenTab](../static/components/BullpenTab.js), [GridGeometry](../static/gridGeometry.js), and the [worker grid design](worker-grid.md).

- In flow mode, column pitch is `columnWidth + horizontalGutter`. Row pitch is the effective height of that row plus `verticalGutter`. Position each row by accumulating actual preceding pitches, with a sparse offset calculation for far-apart rows. Use the same pitch when projecting a fractional viewport origin. Gutters contribute to pitch, while configured widths and heights continue to describe the cells themselves.
- Use effective dimensions during pointer resize and while a resize update is pending. Respect individual row overrides, global and Shift resize, card-edge row resize, and reset controls. Support the existing range of row heights and global column widths. The card bounds used by the router include any temporary card expansion.
- Keep header boundaries aligned with the cell tracks. Use the same pixel-to-cell mapping for panning, hover, group drag, and drop previews. A gutter click can start panning. For a worker drop in a gutter, snap to the nearest cell using a consistent midpoint rule, then validate and preview that cell. Coordinates used for adjacency and saves still come from the logical grid.
- Reproject on viewport size changes, wheel or pointer pan, navigation, and mode switch. Keep the canvas clipped to the grid viewport. Suppress or redraw the existing repeating row background in flow mode so its lines follow the variable row tracks.

### Drag preview and reconciliation

Reuse the existing singleton and group drop logic. For each valid snapped destination, derive a temporary placement and draw preview card outlines at the prospective cells. Dim the original positions so the operator can tell where the connectors attach during the preview. An occupied singleton drop previews both workers swapping. A group move uses all proposed coordinates from `buildGroupMovePlan`. Route against that same placement, including the projected slot order for a swap where duplicate worker names make order relevant.

Re-resolve positional routes against the preview occupancy, including routes from stationary neighbors. Name-based links follow their resolved worker as it moves, with the existing slot-order rule applied to any ambiguous names. Re-evaluate neighbor-based random pools. Reproject queue endpoint positions and named-pool branches as affected cards move. Update connectors as the snapped target changes during the drag, using at most one layout and paint per animation frame. Use the proposed card outlines as the connector anchors while the drag image follows the pointer.

Invalid targets, drag leave, drag cancel, and workspace switches clear the preview. A valid drop uses the existing worker move event. Keep the preview outlines and their connectors together during a brief pending interval and reconcile them with the authoritative `layout:updated` snapshot. Clear or recompute an incompatible preview when an incoming workspace update invalidates its source or target. The move’s Socket.IO acknowledgement or timeout ends the pending state and redraws from the current workspace layout.

Drag preview is local to the operator. Drawing a connection or previewing a move makes no routing or ticket changes. Layout and configuration updates from other clients refresh the graph through the existing workspace socket events. See [app state and move events](../static/app.js) and the [move handlers](../server/events.py).

## Connector layout

Render one SVG in the grid canvas, beneath worker cards, headers, menus, and drop overlays. Keep compact cards readable even where their backgrounds are transparent. Use the actual card rectangles plus a small clearance as obstacles so general paths stay out of card interiors. A path starts at the source boundary and its arrowhead ends on the destination boundary, with enough clearance for the marker and stroke.

1. Connect adjacent pass routes through their shared gutter using facing ports. Offset reciprocal routes into separate lanes so each arrowhead remains visible.
2. Route longer links along orthogonal gutter lanes. Start with simple paths and search nearby gutter intersections when a turn or lane is blocked. Prefer shorter routes with fewer turns and fewer occupied segments. Use stable tie-breaking so a resize, small pan, or unrelated update causes minimal lane movement.
3. Spread links arriving through the same gutter across separate lanes and entry ports. Keep colors consistent per source through pan and resize. Use a brighter palette on dark themes and maintain contrast on light themes. Prefer distinct colors for links sharing a worker. Allow crossings where the layout requires them and reserve junction marks for actual shared branches.
4. Check obstacles at the final stroke and arrowhead clearance, including group previews and expanded cards. If the router runs out of space or search budget, show a short labeled stub and leave the full connection in the details. The fallback must remain readable beside the card.
5. Use continuation indicators when a visible route leads to an offscreen worker. Keep exact endpoint names and cells in the details. An offscreen continuation and a broken route use distinct styles and text. The first release draws connectors with at least one visible endpoint.

Resolve configured relationships independently of pixel layout. Rebuild route candidates when relevant worker configuration, occupancy, or ticket columns change. Reproject and reroute visible segments when geometry changes. Avoid enumerating a rectangle spanning the minimum and maximum occupied cell. Build paths from relevant endpoints and bounded visible gutter lanes. Keep large random pools as candidate groups and expand a limited set of visible paths on demand. Worker log output, heartbeats, and ticket count changes should leave cached topology and paths valid when their inputs are identical. As a starting performance check, exercise a 200-worker workspace, including broad random pools and distant sparse cells, and verify that dragging and resizing remain responsive with work bounded to the viewport and a small buffer.

## Implementation sequence

1. Add the toggle and shared gutter geometry. Verify coordinate conversion and sizing in both modes before adding paths.
2. Build a pure resolver for configured routes and an independent connector renderer. Verify parity with the server for worker type, name normalization, slot order, legacy coordinates, and invalid defaults. Add deterministic worker links, text details, missing-target diagnostics, and offscreen states.
3. Add live drag projection and resize invalidation. Test singleton moves, swaps, group moves, cancellation, and server reconciliation.
4. Add ticket-column endpoints, random candidate display, and dense-route behavior once the review decisions below are settled. Check theme contrast and keyboard access across the complete mode.

## Acceptance criteria

| Scenario | Expected result |
| --- | --- |
| Enable, disable, and revisit the Workers tab | The mode reflects the agreed preference scope. Switching preserves the selected worker and logical viewport origin. The normal grid returns to its existing spacing and pass markers. |
| Inspect a valid, missing, duplicate-name, or ineligible target | The graph and details match runtime resolution, including a warning for ambiguity or a route failure. A distant worker resolves even when its card is outside the viewport. |
| Drag a flow-mode output handle onto another worker | An eligible destination with a unique name becomes the source’s output, even across empty cells. The cards stay in their cells and the graph shows the saved handoff. |
| Connect workers across occupied cells, in both directions, or in a loop | Each arrow points to its destination. Lines stay outside card interiors and connections that share a gutter remain distinguishable. |
| Preview a singleton move, an occupied-cell swap, or a group move | Connectors update during the gesture. Stationary neighbors show changed positional links, named links resolve correctly, and all moved nodes use the proposed coordinates. Cancel, invalid drop, server rejection, or workspace switch clears the preview. A successful move settles on the authoritative graph. |
| Resize a mix of compact and tall rows, resize all rows, or change column width | Ports, lanes, headers, and drop targets stay aligned throughout the gesture and after the saved update, including from a fractional viewport origin. |
| Inspect two watchers of one ticket column or an output to that column | Inputs are centered above their cards and outputs below. Vertically adjacent cards have room for both labels. Labels and arrows show one shared ticket column with separate producer and claim relationships. A rename updates labels. A removed column yields a warning when its key remains referenced. |
| Inspect random routes with zero, one, four, and many candidates | The details show every eligible candidate, and the canvas uses the agreed fan-out rule. Styling and copy indicate alternatives. Busy or paused status changes alone leave the configured pool intact. |
| Pan through a sparse workspace or resize a dense graph | Offscreen presentation distinguishes clipped valid paths from broken routes. Pointer movement, card controls, and keyboard navigation continue to work through the connection layer. |
| Use keyboard navigation and switch themes | The toggle and details are reachable and readable. Arrowheads, line styles, and text provide route information alongside color. |

Test geometry and routing with focused fixtures and use browser tests for the toolbar, drag paths, resize handles, and viewport clipping. Include light and dark visual fixtures for close parallel arrows, transparent compact cards, random pools, and multiple queue endpoints.

## Open issues for review

| Decision | Proposed starting point |
| --- | --- |
| Where should ticket-column inputs and outputs live? | Repeat labeled endpoints above and below the affected workers. Consider one shared node per column or a docked queue rail if tracing a producer through a queue to its watchers matters more than minimizing long paths. Decide whether queue counts or live claim eligibility belong in this view. |
| How much random fan-out should be visible? | Show all cardinal alternatives and all named-pool alternatives up to four. Above that, show a count by default, limited expanded paths for the selected source, and a complete list in details. Review the cutoffs with a crowded workspace. |
| What should happen when gutters fill? | Separate lanes first, then prioritize selected routes and use labeled stubs for paths that cannot fit. Decide whether wider gutters, an adjustable density setting, or an isolate-selected control is worth adding. |
| How should offscreen continuations behave? | Start with a short directional continuation and a go-to action in the connection details. Review whether persistent viewport-edge labels would earn their space during panning. |
| Which non-ticket dependencies belong here? | Start with ticket flow. Consider a separate style or layer for Value-change triggers, formula references, manual and scheduled entry points, and other dependencies once there is a concrete debugging need. |
| How should the view support test runs? | Start with live configuration and drag previews. Consider a later opt-in trace of one ticket’s actual handoffs, random choice, overrides, and failure path using observed events. |
| How should cycles and diagnostics be surfaced? | Draw cycles and self-loops as configured. Decide whether a workspace-wide issues list or a cycle warning would help without flagging intentional feedback loops as invalid. |
| What should persist across navigation? | Keep the toggle as a browser-local preference per workspace. Keep transient previews and selection emphasis tied to the current grid interaction. Review whether each entry to Workers should start in the standard grid instead. |
| How should the routing contract stay in sync? | Use parity fixtures initially. Revisit server-supplied routing metadata if the rules diverge, including differences in case-folding across browser and server Unicode versions. |
