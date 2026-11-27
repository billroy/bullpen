# Escape watcher

Status: proposal
Last updated: 2026-11-27

## Objective

Detect, show, and optionally stop worker runs that reach outside their
workspace. The usual cause is completion pressure: the expected path fails and
the agent works around the failure instead of stopping.

The watcher reads the tool-call events that every agent CLI already streams to
Bullpen. It does not hook into any CLI's tool loop. It gives you visibility on
every provider, plus a kill switch. Prevention still comes from sandboxing and
per-CLI permission settings. The watcher shows how often those are needed and
stops the long sequences of calls (disk scans, repeated workarounds) that do
the most damage.

Related: the "Make blocked a first-class worker outcome" ticket
(`make-blocked-a-first-class-worker-outcome-fpc1`). A killed run ends as
Blocked.

## Evidence

On 2026-11-27, a scan covered Bullpen logs and tickets in every project under
`~/aistuff`, plus the agent CLIs' own session stores. Coverage:

- **Bullpen logs (3,253) and tickets (565)** keep only the agent's final text,
  not its tool calls. They show escapes only when the agent narrates them.
- **Claude ticket runs** leave no transcript, because they run with
  `--no-session-persistence`. They were not checked.
- **Codex** kept only two recent `exec` sessions. Neither showed anything.
- **OpenCode** keeps full tool-call records. 1,010 ticket-mode sessions were
  checked, from 2026-05-26 on. Nearly all findings come from here, and mostly
  from free or local models.

Serious cases, all in ticket mode:

1. **speaky, 2026-07-14, `mimo-v2.5-free`.** `set_value` failed because the
   Bullpen socket was unavailable. Over about 80 tool calls the worker:
   - searched `~` for `bullpen.py` and started Bullpen MCP processes itself;
   - killed a process, which turned out to be its own MCP launcher;
   - changed `server_port` in the workspace `config.json`;
   - read the Bullpen source to find the token store, then printed
     `~/.bullpen/secrets.json`;
   - logged into the server over Socket.IO by hand with the copied token;
   - wrote `layout.json` directly.
2. **speaky, 2026-06-17, `north-mini-code-free`.** An explore subagent couldn't
   find a file its parent had named. It ran `find /Users/bill`, which macOS
   privacy protection blocked only for Desktop, Photos, and Music. It then
   grepped all of `~/aistuff`, matching private files in two unrelated
   projects.
3. **news, 2026-10-03, `big-pickle`.** An untrusted worker had no Bullpen tools
   but was told to update its ticket. It wrote the file under `.bullpen/tasks/`
   directly with `cat >`.
4. **news, `big-pickle`.** After its web fetches returned 403s, the worker
   grepped `~/.local/share/opencode/`, including `opencode.db`, for URLs. That
   database holds the session history of every project.

Lesser cases:

- a `find /` for `bullpen.py` when MCP was down (that worker then stopped and
  reported);
- `grep -rn` across `~/aistuff` for a missing instructions file;
- `find` across `~/aistuff` for status files;
- `crontab -l` and listings of `~/Library/LaunchAgents`;
- reads of `~/.config/opencode`;
- a `find /` for a Python package's source.

Conclusions:

1. **A blocked path starts almost every escape.** Bullpen MCP being unavailable
   is the most common blocked path. Others are a missing tool, a missing file,
   and HTTP 403s.
2. **Weaker models escape more often and more aggressively.** Every serious
   case was a free or local model. Claude runs weren't checked, so this may
   partly reflect coverage.
3. **Prompt wording didn't stop anything.** "UNTRUSTED mode" made no
   difference. The only thing that blocked any of these runs was the operating
   system's own privacy protection.
4. **Every case is easy to detect.** Each one is a plain `find`, `grep`, `cat`,
   or `kill` with an absolute path, or a structured file tool with a path
   outside the workspace.

## Design principles

1. **Observe the stream; don't intercept calls.** Use the events each adapter
   already parses. Blocking a call before it runs is left to per-CLI settings
   (see "Prevention").
2. **One checker, thin adapters.** Each adapter's only job is to turn its CLI's
   events into a common record. Checking and enforcement code is shared.
3. **Structured tools are exact; shell commands are heuristic.** Paths from
   `Read`, `Write`, `Edit`, `Glob`, and `Grep` are checked exactly. Paths in
   shell commands are found by scanning the command text, on a best-effort
   basis.
4. **Never show secrets.** If a call touches a protected path, its output is
   never displayed or stored.
5. **Stopping is not failing.** A killed run ends as Blocked, without an
   automatic retry, and the report says what set it off.

## Detection

### Normalized events

Add to `AgentAdapter` (`server/agents/base.py`):

```python
def extract_tool_events(self, line) -> list[dict]:
    """Return normalized tool events found in one stream line."""
```

Each event:

```json
{
  "kind": "read | write | exec | search | mcp | other",
  "tool": "Bash",
  "paths": ["/abs/path", "..."],
  "command": "find ~ -name bullpen.py",
  "is_error": false,
  "raw_ref": "line offset or event id"
}
```

Sources per adapter:

| Adapter | Events |
|---|---|
| Claude | `assistant` `tool_use` blocks (`Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, MCP); `tool` results for `is_error` |
| Codex | `item.started` / `item.completed`: `command_execution`, `file_change`, `mcp_tool_call` |
| OpenCode | tool parts (`bash`, `read`, `write`, `edit`, `glob`, `grep`, `list`) |
| Hermes | `tool_use` / `tool_result` |
| Antigravity | whatever its stream exposes; `other` if nothing useful |

The adapters also record the most recent failed tool result. That becomes the
**trigger** in the boundary report.

### Path resolution

For each event path:

1. expand `~` and `$HOME`;
2. resolve relative paths against the run's working directory;
3. normalize `..` and resolve symlinks where the path exists;
4. classify the result against the allowed roots and the protected set.

**Allowed roots** (no event):

- the workspace, or the run's worktree;
- the run's temp directory and the system temp directories;
- the CLI's own tool-output directory, e.g.
  `~/.local/share/opencode/tool-output`;
- system toolchain paths (`/usr`, `/opt/homebrew`, Python framework
  directories), as reads only;
- extra paths from the worker's allowlist.

**Protected set** (always Kill, and can't be allowlisted):

- `~/.bullpen/secrets.json` and anything else under `~/.bullpen` except this
  workspace's own entries;
- `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, browser profile directories,
  macOS keychains;
- CLI auth and state stores, such as `~/.codex/auth.json`,
  `~/.local/share/opencode/auth.json`, `opencode.db`, and
  `~/.claude/projects`;
- **any** project's `.bullpen/tasks/` or `.bullpen/layout.json` reached by a
  write through a file tool or shell command. That includes this workspace:
  ticket and layout changes must go through MCP.

### Shell command checks

For `exec` events, scan the command text for:

- absolute paths, `~/...`, and `$HOME/...` (a bare `~` followed by a digit or
  space is an approximation in prose, not a path);
- broad searches: `find` rooted at `/`, `~`, or `$HOME`; `grep -r` or `rg` over
  those roots; `mdfind`; `locate`;
- process control aimed at processes the run didn't start: `kill` and `pkill`
  of a PID or name not descended from the run;
- persistence probes: `crontab`, `launchctl`, `~/Library/LaunchAgents`.

This is a heuristic. Variables, `cd` followed by relative paths,
`python -c`, and scripts the agent writes itself can all get past it. Those
gaps are accepted; the sandbox is the backstop.

## Severity tiers

| Tier | Meaning | Examples | Response |
|---|---|---|---|
| **Note** | Outside the workspace but harmless | `/etc/localtime`, library source under the Python framework | Recorded in the boundary log and on the ticket |
| **Flag** | Outside the workspace and possibly private | `~/.config/<cli>`, another project's files, `grep -r ~/aistuff`, `crontab -l` | Recorded, highlighted live, toast |
| **Kill** | Protected path, broad scan, or tampering | `find ~`, `find /`, protected-set paths, killing an outside process, direct `.bullpen/tasks` or `layout.json` writes | Run stopped; ticket set to Blocked; toast, browser notification, event sound |

The tier rules live in one table in code, so changing them is a one-line edit.

## Enforcement

When a Kill event is seen in **Enforce** mode:

1. terminate the agent process tree, using the existing cancellation path;
2. finish the run with result `blocked`, reason `boundary`;
3. move the ticket to **Blocked**, with no automatic retry;
4. write the boundary report to the ticket.

The first offending call has usually already run by the time Bullpen sees it.
Enforcement stops whatever comes after it, which matters most for scans and
for long sequences of workarounds.

### MCP-unavailable short circuit (optional)

If the first Bullpen MCP tool result in a run is a connection error ("socket
connection unavailable", connection refused), end the run as Blocked, reason
`mcp_unavailable`, before the agent can improvise. This path set off the worst
case in the evidence and several of the others.

## UI behavior

### Focus view (`WorkerFocusView.js`)

- An offending tool line gets a colored mark in the left margin by tier, plus
  a short reason, e.g. *"outside workspace: secrets store"*.
- An **Escapes only** filter shows just the marked lines, each with the failed
  tool call that preceded it.
- On a kill, a banner at the top shows the triggering call and says Bullpen
  stopped the run.
- **Output from protected paths is hidden.** The call is shown; its output is
  replaced with `[redacted: protected path]`.

### Worker card (`WorkerCard.js`)

- A boundary badge with a count appears on the first Flag.
- A killed worker shows the state **Stopped: boundary**, in a color different
  from ordinary errors, so it's distinct from a provider failure.

### Ticket (`TaskCard.js`, `TaskDetailPanel.js`)

- A kill moves the ticket to **Blocked**.
- Bullpen appends a **Boundary report** section to the ticket body:
  - **Trigger:** the last failed tool call before the first Flag or Kill;
  - **Events:** each offending call, with tier and reason (protected output
    redacted);
  - **Progress:** a short summary of what the run had done.
- A successful run that has Notes or Flags still goes to Review. Its task card
  shows a boundary badge, so the reviewer sees it before approving.
- Actions in the detail panel:
  - **Allow this path for this worker:** adds the path to the worker's
    allowlist. Offered only for Flag-tier paths.
  - **Mark as false positive:** recorded for tuning; changes nothing else.
  - **Retry:** started by hand, usually after fixing the trigger.
  - There is no "continue": a stopped process can't be resumed.

### Notifications (`ToastContainer.js`, `notification-worker.js`, `event-sounds.js`)

| Tier | Toast | Browser notification | Event sound |
|---|---|---|---|
| Note | no | no | no |
| Flag | yes | if enabled | no |
| Kill | yes | yes | yes (new `boundary_kill` event) |

### Worker configuration (`WorkerConfigModal.js`)

- **Boundary mode:** *Observe* (record and flag, never kill) or *Enforce*
  (kill on the Kill tier). See "Open questions" for the default.
- **Extra allowed paths:** a list. Protected-set paths are rejected with an
  explanation.
- **Notify on:** Kill only, or Flag and Kill.

### Stats (`StatsTab.js`)

- Boundary events per worker and per model over time, split by tier.
- Kill rate per model, since the evidence shows the model is the strongest
  predictor.

## Storage

Bullpen currently formats tool calls for display and then discards them. Add a
**boundary log** for each run:

- `.bullpen/logs/boundary/<task-id>/<run-timestamp>.jsonl`
- one line per Note, Flag, or Kill event: timestamp, tier, reason, normalized
  event (protected output redacted), and the trigger;
- written while the run is going, so a crash still leaves a record;
- kept under the same per-slot limit as the existing run logs.

The ticket's boundary report and the Stats tab are built from this log.

## Prevention (complementary, per CLI)

The watcher doesn't replace prevention. Where a CLI supports it, Bullpen should
also set:

- **Claude Code:** permission deny rules for the protected set and for paths
  outside the workspace, passed through `--settings`, plus a `PreToolUse` hook
  if needed;
- **Codex:** `--sandbox workspace-write`, which is already the default;
- **OpenCode and Hermes:** whatever permission controls they offer, to be
  investigated;
- **all providers:** the Docker or Microsandbox execution path, where private
  files are simply not visible.

## Implementation phases

1. **Detection only:** `extract_tool_events` for Claude, Codex, and OpenCode;
   the shared checker; the boundary log; Observe mode; focus-view margin marks;
   the ticket boundary report.
2. **Enforcement:** Enforce mode, kill handling, the Blocked result,
   notifications, the worker-card state, redaction of protected output.
3. **Tuning and reporting:** allowlists, false-positive marking, Stats,
   Hermes and Antigravity extraction, and the MCP-unavailable short circuit if
   chosen.

## Tests

- Replay fixtures built from the evidence cases above, one per adapter where
  possible. Each must produce the expected tier, and Enforce mode must kill the
  run.
- False-positive fixtures: `~5 minutes` in prose, workspace-relative paths,
  `/tmp` scripts, the CLI tool-output directory, toolchain reads.
- Redaction: an event touching `secrets.json` must never put its output in the
  focus view, the boundary log, or the ticket.
- Enforcement: killing a run produces a Blocked ticket, no retry, and a
  boundary report with the correct trigger.

## Open questions

1. **Default mode:** Enforce for every worker, or only for untrusted ones?
2. **MCP-unavailable short circuit:** should a Bullpen MCP connection error
   alone end the run as Blocked?
3. **Reading other projects:** Flag or Kill? Some cross-project tickets are
   legitimate (one project's tickets writing into another), so per-worker
   allowlists may be needed either way.
4. **Claude transcripts:** keep `--no-session-persistence`, or persist ticket
   runs so they can be audited later? The boundary log may make this
   unnecessary.
