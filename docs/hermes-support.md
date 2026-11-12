# Hermes support

Status: implementation proposal
Last updated: 2026-11-12

## Objective

Add Hermes (`hermes`, the Nous Research `hermes-agent` CLI) as a first-class
Bullpen AI provider alongside Antigravity, Claude, Codex, and OpenCode.

Hermes support should follow Bullpen's existing process-adapter model:

- run one non-interactive CLI process for each worker or Agent Chat turn,
- send the assembled Bullpen prompt on stdin,
- stream readable assistant and tool activity,
- expose Bullpen MCP tools,
- collect the final result and token usage,
- use the existing ticket lifecycle, retries, cancellation, and auto-commit
  behavior.

The integration is intentionally limited to adapting the Hermes CLI. Bullpen
does not reproduce Hermes's model catalog service, gateway, plugin system,
dashboard, or provider-specific discovery logic.

## Design principles

1. **Keep the adapter comparable to OpenCode.** Hermes-specific code is
   justified only where the CLI contract differs: YAML-based configuration,
   incremental text deltas, provider-plus-model selection, and non-interactive
   tool restrictions.
2. **One execution path.** Workers and Agent Chat use
   `hermes chat --oneshot`; there is no Bullpen-native Hermes loop or direct
   provider API path.
3. **Bullpen owns only its MCP entry.** A run exposes Bullpen MCP tools and no
   user-configured MCP servers. This matches the isolated configuration used by
   the OpenCode adapter and avoids launching unrelated services.
4. **Hermes owns authentication.** Bullpen reads/copies the minimum Hermes state
   needed for a short-lived named profile but does not broker, inspect deeply,
   or persist secrets in a workspace.
5. **Model discovery is advisory.** Existing local Hermes cache/config data may
   populate suggestions. Free-text provider and model entry always remains
   available. Discovery failure never blocks a configured run.
6. **No managed background services.** Bullpen does not start or adopt
   `hermes serve`, scrape dashboard tokens, or probe provider APIs.

## Scope

### Included in the first cut

- Hermes in worker and Agent Chat provider selectors.
- Binary discovery and setup guidance.
- Provider and model selection, including custom values.
- Non-interactive one-shot execution with JSONL streaming.
- Bullpen-only MCP configuration with trust-specific tool profiles.
- Non-interactive approval handling and bounded turns.
- Per-run configuration isolation.
- Assistant text and tool activity in the focus view.
- Terminal result, usage, retry, failure, and cancellation mapping.
- Local installation support and an opt-in deployment path for Docker and
  Microsandbox.
- Unit fixtures plus a real-CLI compatibility smoke test when Hermes is
  installed.

### Not included in the first cut

- Starting, supervising, reusing, or stopping `hermes serve` or the dashboard.
- Fetching the remote curated manifest.
- Calling provider `/models` endpoints.
- A Bullpen-managed persistent model catalog or stale-while-revalidate cache.
- Preserving user-configured MCP servers or syncing `mcp-tokens/`.
- Loading Hermes plugins, skills, memory, `SOUL.md`, or workspace rule files.
- Displaying or editing auxiliary-model or Mixture-of-Agents assignments.
- Setting the user's Hermes default model.
- Managing Hermes authentication flows in the Bullpen UI.
- Native Hermes session continuation.

These features require separate evidence that they materially improve Bullpen
workflows before they are added.

## Hermes CLI contract

The supported execution command is:

```bash
hermes --profile <run-profile> chat --oneshot --query-file - --format stream-json
```

The integration relies on the following Hermes behavior, verified against
Hermes 0.23.1:

- `--query-file -` reads the prompt from stdin.
- `--format stream-json` emits one JSON object per stdout line.
- diagnostics and the `session_id:` line are written to stderr.
- a terminal `result` event contains the final text, exit code, token usage,
  duration, and optional error.
- `--provider` and `--model` select the route for a run without changing the
  user's default configuration.
- `--yolo` disables interactive approval prompts.
- `--toolsets` restricts tools available to an untrusted or chat run.
- `--ignore-rules` prevents Hermes rules, skills, and memory from being added
  to Bullpen's assembled prompt.

The initial supported and maximum-tested version is Hermes 0.23.1. Older
versions fail setup. Newer versions log a compatibility warning but may run;
supporting a newer version requires rerunning the compatibility gates and
updating the recorded maximum.

### Stream events

| Event | Relevant fields | Bullpen behavior |
|---|---|---|
| `system` | `subtype`, `model`, `session_id` | Ignore for transcript output |
| `text` | `text` | Buffer incremental assistant text |
| `tool_use` | `name`, `input` | Emit a compact tool summary |
| `tool_result` | `name`, `output`, `is_error` | Emit bounded tool output |
| `result` | `exit_code`, `text`, `tokens`, `error`, `replay_gap` | Parse as the terminal result |

Unknown JSON events are ignored with a debug log. Non-JSON stdout is retained
as diagnostic output and may be displayed safely. Stderr is used only as a
fallback error source and is never treated as assistant text.

### Exit behavior

| Exit code | Meaning | Bullpen behavior |
|---|---|---|
| `0` | Completed | Success when a valid terminal result exists |
| `130` | Interrupted | Cancellation; never retry |
| other non-zero | Failure | Do not retry unless the existing text classifier identifies a retryable provider error |

Agent Chat never retries automatically.

Hermes uses exit `75` for transient failures only when its own Kanban worker
authority is active through `HERMES_KANBAN_TASK`. Bullpen does not set that
environment, so exit `75` is not part of the adapter contract. If it is ever
observed, it is handled as an ordinary non-zero exit by the existing fallback
classifier.

## User experience

### Provider and model selection

Hermes appears in the existing worker and Agent Chat provider selectors.
Selecting it shows:

- a provider field,
- a searchable model suggestion field,
- free-text entry for both fields,
- a setup hint when no local suggestions are available.

Bullpen stores the selection in the existing worker `model` field as:

```text
provider:model
```

The first colon separates the provider from the model. Additional colons remain
part of the model ID. A model ID containing a colon therefore requires an
explicit provider. If the stored value contains no colon, Bullpen passes only
`--model` and Hermes uses its configured provider.

Model IDs may contain slashes and are passed through unchanged.

### Model suggestions

Suggestions come only from local, already-materialized Hermes state:

1. `$HERMES_HOME/provider_models_cache.json` for provider/model rows.
2. `config.yaml` for the configured provider and current/default model.

Bullpen performs no network access while opening the picker. It does not infer
authentication by parsing secret values. A provider present in local Hermes
state is shown as a suggestion, not asserted to be authenticated.

The response contract is deliberately small:

```json
{
  "status": "ok",
  "providers": [
    {
      "id": "openrouter",
      "models": ["z-ai/glm-5.3", "anthropic/claude-opus-5.5"]
    }
  ],
  "default": {"provider": "openrouter", "model": "z-ai/glm-5.3"},
  "guidance": null
}
```

`status` is `ok`, `empty`, or `unavailable`. Malformed or missing cache files
produce an empty result plus guidance; they do not raise into the worker modal.
Duplicate provider/model rows are removed while preserving source order.

There is no Bullpen **Refresh models** action in the first cut because Hermes
does not expose a simple stateless model-list command comparable to
`opencode models --refresh`. The UI directs users to Hermes's own model setup
command when they want to refresh its catalog. Free-text entry remains enabled.

### Authentication and setup

Users install and authenticate Hermes independently using Hermes-supported
commands such as `hermes auth`, `hermes model`, or `hermes setup`.

Bullpen must not:

- store Hermes secrets in tickets or workspace configuration,
- print `.env`, auth, or credential contents,
- claim that Claude Code or Codex authentication automatically authenticates
  the same provider in Hermes,
- run an interactive browser or OAuth flow from a worker.

The Manager setup panel reports:

- whether the Hermes executable is available,
- the detected Hermes version,
- the resolved Hermes home,
- setup guidance when no provider/model configuration is visible.

It reports authentication as `configured` or `unknown`, not as a guarantee that
a credential is currently valid. A real one-shot smoke test is the authoritative
auth check.

## Adapter design

Add `server/agents/hermes_adapter.py` implementing the existing `AgentAdapter`
contract plus the two small per-run extensions described below.

### Binary discovery

Resolution order:

1. executable `BULLPEN_HERMES_PATH`,
2. `hermes` on `PATH`,
3. common install locations.

Common POSIX locations are `~/.local/bin/hermes`, `/usr/local/bin/hermes`, and
`/opt/homebrew/bin/hermes`. Windows support checks the Hermes installer location
under `%LOCALAPPDATA%` and executable shims on `PATH`.

An invalid configured path produces an actionable unavailable message that
names `BULLPEN_HERMES_PATH` without falling back silently to a different binary.

### argv

The base argv is:

```text
hermes --profile <generated-name> chat
  --oneshot
  --query-file -
  --format stream-json
  --source tool
  --ignore-rules
  --yolo
  --max-turns <configured-limit>
  [--provider <provider>]
  [--model <model>]
```

The default maximum is 100 turns and may be configured with
`BULLPEN_HERMES_MAX_TURNS`. Values are clamped to the range 1 through 500.
Bullpen's existing wall-clock timeout remains authoritative.

If the tested minimum Hermes version does not support `--yolo`, the adapter is
unavailable. The first cut does not maintain a second approval-bypass mechanism
for older Hermes versions.

### Trust modes

Approval prompts are disabled for every run because Bullpen launches Hermes
non-interactively. Trust is enforced through tool availability:

| Run type | Hermes toolsets | Bullpen MCP profile |
|---|---|---|
| Trusted worker | `coding,bullpen` | `all` |
| Untrusted worker | `safe,bullpen` | `read` |
| Agent Chat | `safe,bullpen` | `interactive` |

The temporary config contains only the generated `mcp_servers.bullpen` entry.
Untrusted and chat runs do not load plugins or third-party MCP servers. The
restricted toolset name is deterministic because Bullpen always creates an MCP
server named `bullpen` before spawning the process.

An integration fixture and a real-CLI smoke test must prove that:

- `coding,bullpen` exposes Hermes's coding tools and Bullpen MCP,
- `safe,bullpen` resolves,
- untrusted workers have no filesystem or terminal tools,
- the `read` profile cannot mutate tickets or values,
- Agent Chat can use its interactive Bullpen tools but has no filesystem or
  terminal tools.

If the toolset does not resolve, Hermes exits before performing work and the run
fails closed with setup guidance.

### Per-run context

Hermes needs trust and chat information while preparing its config. Add a
backward-compatible entry point:

```python
@dataclass(frozen=True)
class AgentRunContext:
    workspace: str
    bp_dir: str | None
    task_id: str | None
    trust_mode: str
    chat: bool

class AgentAdapter:
    def prepare_env_for_run(self, context):
        return self.prepare_env(
            context.workspace,
            bp_dir=context.bp_dir,
            task_id=context.task_id,
        )
```

Existing adapters inherit the default. Hermes overrides it to select the MCP
tool profile and create its isolated named profile.

Workers and Agent Chat may continue building argv before entering the subprocess
runner. The runner must call `prepare_env_for_run(context)` before `Popen`.
There is no requirement to create the config before constructing argv: the
server name is fixed, and the config is present before Hermes starts.

### Isolated run profile

Each run receives a uniquely named Hermes profile under the selected Hermes
root:

```text
<hermes-root>/profiles/bullpen-<pid>-<random>/
```

The adapter leaves the process `HOME` unchanged, sets `HERMES_HOME` to the
selected root, and invokes Hermes with `--profile <name>`. Named profiles are
Hermes's supported isolation unit and reuse the installed machine runtime. The
Phase 0 spike rejected a standalone temporary `HERMES_HOME`: it materialized
638 MB cold, still materialized about 469 MB with partial runtime links, and
caused shared dependency-state contention during concurrent startup.

The adapter resolves the Hermes root in this order:

1. `BULLPEN_HERMES_HOME`,
2. `HERMES_HOME`,
3. `~/.hermes`.

The profile contains only:

- `config.yaml`, after parsing and replacing `mcp_servers`,
- `.env`,
- `auth.json`,
- `credentials.json`,
- a Bullpen ownership marker used only for safe stale-profile cleanup.

It does not copy or link `installs/`, `tools/`, caches, sessions, logs,
checkpoints, `mcp-tokens`, plugins, skills, memory, or rule files from the root.
Hermes may create profile-local runtime state while running; the spike measured
about 10 MB per completed standalone profile.

The profile directory is `0700`; copied secret files and the ownership marker
are `0600`. The profile name is generated internally and is never derived from
a ticket title, assignee, or workspace path. The selected root and its
`profiles/` directory must be writable; otherwise Hermes is unavailable with
actionable setup guidance.

### YAML configuration

Hermes reads MCP and gateway configuration from the profile's `config.yaml`,
so Bullpen parses the root file with `yaml.safe_load`. It preserves
provider/model settings and unknown top-level keys, replaces the entire
`mcp_servers` value with the generated Bullpen entry, and sets:

```yaml
gateway:
  standalone: true
  unmanaged_idle_exit_seconds: 3
```

Existing unrelated `gateway` keys are preserved. The two lifecycle keys above
are authoritative for the run profile. A missing or empty root file starts
from an empty mapping so an environment-authenticated run with explicit
provider/model values can work. A non-empty malformed file or non-mapping root
fails with an actionable configuration error rather than silently discarding
provider setup.

Bullpen writes only the named profile copy. Comments and formatting do not need
to be preserved because the source file is never rewritten.

Add `hermes_mcp_config()` to `server/agents/mcp_config.py`. It reuses
`bullpen_mcp_server_spec()` and emits:

```yaml
mcp_servers:
  bullpen:
    command: <python executable>
    args: [<mcp entrypoint>, --bp-dir, <path>, --host, <host>, --port, <port>]
    cwd: <Bullpen root>
    env:
      PYTHONPATH: <Bullpen root>
    enabled: true
    trust: full
    tools:
      include: [<names selected by the Bullpen profile>]
```

### Credential behavior

The first cut never synchronizes credentials back from a run profile. Phase 0
observed no source credential changes and found no reason for compare-and-swap
write-back. Bullpen copies the supported credential files as opaque bytes,
never merges their structures, and never synchronizes `config.yaml`, `.env`,
caches, or token directories. It never logs credential contents.

### Gateway lifecycle

Each generated profile sets `gateway.standalone: true`. This is required, not a
performance preference. Without it, Hermes 0.23.1 starts the default-profile
multiplexing gateway, applies the root's 600-second idle setting, retains
profile log handles, and can recreate a deleted profile database.

The verified standalone behavior is:

- the profile gateway may remain alive briefly after the one-shot child exits,
- it observes `unmanaged_idle_exit_seconds: 3`,
- two concurrent profiles create independent gateways and both complete,
- the gateways retire within the bounded cleanup window,
- deleting the profile after retirement stays deleted.

Bullpen polls the exact profile gateway PID for up to 15 seconds after the
one-shot process exits. It does not kill or adopt unrelated Hermes gateways. If
the PID remains live, Bullpen keeps the profile, logs a redacted cleanup warning,
and treats cleanup as non-fatal. A later conservative stale-profile sweep may
remove only Bullpen-marked profiles whose recorded gateway PID is no longer
live.

## Streaming

Hermes emits assistant text as small deltas rather than complete display lines.
Adapter instances are process-wide singletons, so buffering cannot live on the
adapter object.

Add a backward-compatible per-run formatter:

```python
class AgentLineFormatter:
    def feed(self, line: str) -> list[str]: ...
    def close(self) -> list[str]: ...

class AgentAdapter:
    def make_line_formatter(self): ...
```

The default formatter delegates each line to the existing
`format_stream_line()` and returns no buffered data from `close()`. Hermes
returns a new formatter for every run.

The Hermes formatter:

- buffers text until a newline or 2 KiB boundary,
- flushes pending text before tool events so output order is preserved,
- emits compact summaries for common file, shell, search, and web tools,
- truncates displayed tool output to 2,000 characters,
- marks `is_error` tool results,
- flushes on the terminal result and on `close()`,
- makes `close()` idempotent and non-raising.

Workers and Agent Chat call `close()` after stdout drains and before environment
finalization, emitting any remaining chunks through the normal output path.

## Result and usage parsing

`parse_output()` uses the last valid `result` event as authoritative.

- `result.text` is the final assistant response.
- Accumulated text deltas are a fallback only when terminal text is absent.
- A missing terminal result is a failure, even when the process exits zero.
- `result.error` or a non-zero `result.exit_code` is a failure.
- `replay_gap: true` is recorded as a warning; terminal `result.text` remains
  authoritative.
- stderr supplies a fallback error after the terminal result and stdout
  diagnostics.

The adapter result may include optional `retryable` and `cancelled` booleans.
The worker runner consumes them before falling back to the existing provider
error text classifier. This is a small generic extension and avoids embedding
Hermes exit-code knowledge in `workers.py`.

Map `result.tokens` as follows:

| Hermes | Bullpen |
|---|---|
| `input` | `input_tokens` |
| `output` | `output_tokens` |
| `cache_read` | `cached_input_tokens` |
| `total` | `total_tokens` |

`cache_write` and auxiliary-call usage are not represented in Bullpen's current
canonical usage fields and are omitted. Bullpen does not add a second usage-file
path in the first cut.

## Cancellation and cleanup

Hermes runs use the existing subprocess-runner cancellation and timeout paths.
On POSIX, cancellation targets the process group, waits for a short grace
period, and then sends `SIGKILL` if necessary. Windows uses the existing process
termination behavior until Bullpen has a shared Job Object implementation.

Cleanup order is:

1. drain stdout/stderr,
2. close the line formatter,
3. parse the terminal result,
4. wait up to 15 seconds for the standalone profile gateway to retire,
5. delete the exact Bullpen-owned profile directory when its gateway is dead.

Preparation failures delete any partially created profile. Cleanup failures are
logged without masking the primary run result. Cleanup never targets the Hermes
root or the whole `profiles/` directory.

## Model suggestion service

Add `server/hermes_models.py` with responsibilities limited to local parsing:

- resolve the Hermes home,
- parse `provider_models_cache.json` defensively,
- parse configured provider/default model fields from `config.yaml`,
- normalize provider/model rows,
- return errors as response data.

The service has no background threads, persistent Bullpen cache, network client,
credential fingerprint, or subprocess lifecycle.

Expose Socket.IO request/response events consistent with the existing OpenCode
picker:

- client: `models:hermes`
- success: `models:hermes:listed`
- failure: `models:hermes:error`

Reading the small local files may be cached in memory by `(home, mtime, size)`.
An explicit test helper clears that cache. The service must bound file size,
provider count, and models per provider before parsing or returning data.

## Registration and UI changes

Server changes:

- `server/agents/hermes_adapter.py`: adapter and formatter.
- `server/agents/base.py`: `AgentRunContext`, `prepare_env_for_run()`, and
  `make_line_formatter()` defaults.
- `server/agents/mcp_config.py`: `hermes_mcp_config()`.
- `server/agents/__init__.py`: register `hermes`.
- `server/hermes_models.py`: local suggestion parsing.
- `requirements.txt`: add the pinned PyYAML dependency used for safe config
  parsing.
- `server/validation.py`: allow Hermes workers and provider colors.
- `server/init.py`: default Hermes color.
- `server/usage.py`: Hermes terminal usage extraction.
- `server/prompt_hardening.py`: Hermes trust-to-toolset argv branch.
- `server/workers.py` and `server/events.py`: construct `AgentRunContext`, use
  per-run formatters, and consume optional retry/cancellation metadata.
- `server/manager.py`: label, binary/version status, and setup guidance.

Frontend changes:

- add Hermes to provider options and default colors,
- add provider/model fields with local suggestions and free-text fallback,
- use the same selection component for worker configuration and Agent Chat,
- show local-catalog guidance without blocking custom entry.

Default color: `#9b7bf5`.

## Deployment

Hermes is a bring-your-own installation for local development.

The Hermes installer has a substantially larger dependency footprint than the
existing npm-based CLIs. It must not increase the default Bullpen image until
image size, build time, license, and reproducibility have been measured.

The first deployment path is opt-in:

- Hermes 0.23.1 pinned by release tag or source commit,
- a verified installer checksum or pinned source checkout,
- non-interactive installation as the unprivileged `bullpen` user,
- `~/.local/bin` on `PATH`,
- `hermes --version` asserted during the build,
- no `hermes update` at container start,
- a writable Hermes root mount for credentials, provider configuration, and
  short-lived Bullpen profiles.

Docker may provide a separate Hermes-enabled target or image variant.
Microsandbox may add an explicit Hermes installation option to its base snapshot.
Both reuse the existing secret-environment forwarding mechanism and must pass a
real first-light one-shot test before being documented as supported.

## Security

- The temporary Hermes profile is configuration isolation, not an OS sandbox.
- Trusted workers run with the user's operating-system authority.
- Untrusted workers and Agent Chat rely on restricted Hermes toolsets,
  Bullpen-only MCP, and filtered Bullpen tools.
- No user plugins or MCP servers are loaded.
- Config is parsed with `yaml.safe_load`; no YAML constructors execute.
- MCP commands use argv lists and never invoke a shell.
- Secret files retain owner-only permissions.
- Bullpen writes only uniquely named, marked children of the selected Hermes
  root's `profiles/` directory and removes only those exact children.
- Error messages and diagnostics must redact known credential values and must
  never dump environment variables or auth files.
- Model suggestions require no network egress.
- The adapter never writes under `.bullpen/tasks`; ticket operations continue
  through the running Bullpen server and MCP tools.

## Compatibility gates

Phase 0 is complete for Hermes 0.23.1. The recorded report and redacted fixtures
are under `investigations/hermes-p0-spike/` and `tests/fixtures/hermes/`.

The real CLI verified:

1. stdin prompt transport, JSONL events, terminal results, and token usage;
2. the selected non-interactive argv flags, excluding unsupported
   `--run-budget`;
3. `coding,bullpen` and `safe,bullpen` toolset resolution;
4. Bullpen MCP naming and the 17-tool trusted, 8-tool read-only, and 15-tool
   Agent Chat profiles;
5. concurrent standalone named profiles without dependency-runtime copies;
6. standalone gateway idle exit and stable profile deletion;
7. SIGINT cancellation with a terminal result and exit `130`;
8. provider failures both with and without a terminal result;
9. unchanged source credentials.

Every Hermes-enabled release reruns the real-CLI smoke suite against its pinned
artifact. A failed gate narrows support or raises the supported version; it does
not add a second adapter path.

## Readiness

This proposal is ready for implementation. The product boundaries, adapter
contract, trust behavior, profile lifecycle, discovery behavior, and deployment
envelope are decided. Phase 0 passed after narrowing isolation to standalone
named profiles and the trusted tool surface to `coding,bullpen`.

Implementation remains comparable in scope to the OpenCode adapter. The only
generic framework changes are the per-run context and formatter factories.
Hermes-specific profile, YAML, stream, and model-cache behavior stays in Hermes
modules.

## Issues

No issue currently blocks implementation planning. The following issues must be
tracked during the build:

1. **Crash-orphaned profiles.** A process crash can bypass normal cleanup and
   leave roughly 10 MB under the Hermes root. First-cut proposal: write a
   `0600` ownership marker containing a schema version and creation time, then
   perform a bounded startup sweep of marked `bullpen-*` profiles older than 24
   hours only when their recorded gateway PID is absent or dead. Never infer
   ownership from the name alone. This needs failure-injection tests before it
   is enabled.
2. **Writable Hermes root.** Named profiles require write access to
   `<hermes-root>/profiles`. Read-only credential mounts therefore cannot run
   Hermes workers. First-cut proposal: fail setup with direct guidance; do not
   fall back to a copied runtime or a second home strategy. Docker and
   Microsandbox documentation must call out the writable profile requirement.
3. **Terminal-less provider failure.** An unreachable endpoint emitted `system`
   and then remained pending until the external deadline. The shared Bullpen
   wall-clock timeout must terminate the process group, close the formatter,
   and return a useful failure even without `result`. Fake-CLI integration tests
   must make this deterministic.
4. **Hermes version drift.** The lifecycle contract is verified only for
   0.23.1. Newer versions may run with a warning, but the supported maximum is
   not raised until the release-gated profile, gateway, cancellation, and MCP
   tests pass.

## Implementation plan

### Phase 0: contract spike — complete

1. Record the exact Hermes 0.23.1 artifact and real CLI behavior.
2. Capture redacted success, tool-use, provider-error, timeout, cancellation,
   concurrent-startup, and malformed-stream fixtures.
3. Verify MCP filtering, named-profile isolation, concurrent gateways,
   cancellation, cleanup, and credential non-mutation.
4. Record the go/narrow/block result for every compatibility gate.

Exit evidence: `investigations/hermes-p0-spike/README.md` and
`tests/fixtures/hermes/`.

### Phase 1: shared run plumbing

1. Add `AgentRunContext` and the default `prepare_env_for_run()` implementation
   to `AgentAdapter`.
2. Add the default `make_line_formatter()` factory and move worker/Agent Chat
   subprocess consumption to one formatter instance per run.
3. Preserve the exact behavior of every existing adapter through default
   implementations and regression tests.
4. Add optional result metadata for `cancelled` and `retryable` without moving
   provider-specific policy into `workers.py`.

Exit condition: all existing adapter and worker/chat tests pass unchanged in
behavior, including concurrent output formatting.

### Phase 2: core Hermes adapter

1. Add binary discovery, version gates, provider/model parsing, argv
   construction, and actionable setup errors.
2. Add pinned PyYAML and safe root-config parsing.
3. Implement the standalone named-profile manager: permissions, ownership
   marker, opaque credential copies, Bullpen-only MCP replacement, gateway
   overrides, exact cleanup, and conservative stale-profile sweep.
4. Add `hermes_mcp_config()` and the trusted/read/chat include lists.
5. Implement per-run JSONL formatting, bounded tool summaries, terminal-result
   parsing, missing-result failure, usage normalization, and exit `130`
   cancellation.
6. Register Hermes and add validation, manager status, usage extraction, and
   the default color.
7. Exercise all redacted fixtures and a fake executable covering success,
   malformed output, no result, timeout, cancellation, gateway delay, and
   profile cleanup.
8. Run the installed Hermes smoke tests for trusted, untrusted, concurrent, and
   cancellation paths.

Exit condition: trusted and untrusted workers complete through one adapter path
with correct MCP capabilities, output, usage, timeout behavior, and no live
profile gateway after cleanup.

### Phase 3: Agent Chat and model selection

1. Add Hermes to worker and Agent Chat selectors using the same
   `provider:model` representation.
2. Add provider/model fields, local suggestions, free-text fallback, and setup
   guidance.
3. Implement `server/hermes_models.py` and the bounded Socket.IO picker events.
4. Verify Agent Chat streaming, interactive Bullpen tools, stop/cancel,
   conversation logging, and empty/malformed model caches.
5. Add UI and server tests for provider switching and saved worker edits.

Exit condition: workers and Agent Chat share selection semantics, Agent Chat
has only `safe,bullpen` plus its interactive MCP profile, and custom values work
without catalog state or network access.

### Phase 4: deployment, release gates, and documentation

1. Build and measure the opt-in Docker target/image with a writable Hermes
   profile root.
2. Add the opt-in Microsandbox installation path and the same writable-root
   contract.
3. Run first-light profile, MCP, timeout, cancellation, and cleanup tests in
   each advertised environment.
4. Document installation, authentication, provider/model selection, profile
   lifecycle, trust behavior, and troubleshooting.
5. Update README provider lists and record the maximum verified Hermes version.

Exit condition: every environment advertised as Hermes-capable passes the
release-gated real one-shot suite using the pinned artifact.

## Testing

### Unit tests

- binary resolution and unavailable messages;
- version parsing and compatibility warnings;
- `provider:model` splitting, including additional model colons and slashes;
- argv for trusted, untrusted, and chat runs;
- YAML parsing, unknown-key preservation, and complete MCP replacement;
- generated Bullpen MCP profiles;
- profile naming, ownership marker, permissions, exact cleanup, dead-PID
  detection, and conservative stale-profile sweep;
- root config preservation plus authoritative MCP and standalone-gateway
  overrides;
- credential copy and non-sync behavior;
- stream delta buffering, tool formatting, truncation, and final flush;
- result success, missing result, malformed JSON, `130`, and other
  failures;
- usage normalization;
- local cache/config model parsing and bounded malformed inputs;
- registry, validation, color, worker UI, and Agent Chat UI coverage.

### Integration tests with a fake executable

The fake Hermes executable must exercise:

- prompt delivery through stdin,
- environment and named-profile layout,
- MCP config contents,
- concurrent formatter isolation,
- timeout and cancellation,
- gateway-idle delay and profile cleanup,
- non-zero terminal results.

### Release-gated real-CLI tests

Tests against the pinned Hermes binary are mandatory for Phase 0 and before a
Hermes-enabled release. They may be skipped in ordinary CI when the binary or
credentials are unavailable.

## Success criteria

- A trusted Hermes worker completes a real ticket and can use Bullpen MCP tools.
- An untrusted worker cannot use filesystem, terminal, or mutating Bullpen tools.
- Agent Chat can use interactive Bullpen tools without filesystem or terminal
  tools.
- No run waits for user approval.
- Focus view shows ordered assistant text and bounded tool activity.
- The final answer and main-loop token usage are recorded once.
- Cancellation exit `130` is never retried; other failures use the existing
  worker policy and text classifier.
- Model selection works with local suggestions or free text and performs no
  network access.
- Concurrent runs do not share formatter or profile state.
- A run leaves no unbounded per-run process, temporary directory, or copied
  runtime tree.
- No Hermes secret appears in tickets, logs, workspace config, or model caches.
- Existing adapters retain their current behavior through default base-class
  implementations.

## Sources

- Hermes CLI commands:
  <https://github.com/NousResearch/hermes-agent/blob/main/website/docs/reference/cli-commands.md>
- Hermes MCP:
  <https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp>
- Hermes installation:
  <https://hermes-agent.nousresearch.com/docs/getting-started/installation>
- Hermes model configuration:
  <https://hermes-agent.nousresearch.com/docs/user-guide/configuring-models>
- Hermes toolsets:
  <https://hermes-agent.nousresearch.com/docs/reference/toolsets-reference>
