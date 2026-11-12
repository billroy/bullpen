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
   needed for a run but does not broker, inspect deeply, or persist secrets in a
   workspace.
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
hermes chat --oneshot --query-file - --format stream-json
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
| `75` | Temporary provider failure | Retry through the existing worker policy |
| `130` | Interrupted | Cancellation; never retry |
| other non-zero | Failure | Do not retry unless the existing text classifier identifies a retryable provider error |

Agent Chat never retries automatically.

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
hermes chat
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
| Trusted worker | `hermes-cli,bullpen` | `all` |
| Untrusted worker | `safe,bullpen` | `read` |
| Agent Chat | `safe,bullpen` | `interactive` |

The temporary config contains only the generated `mcp_servers.bullpen` entry.
Untrusted and chat runs do not load plugins or third-party MCP servers. The
restricted toolset name is deterministic because Bullpen always creates an MCP
server named `bullpen` before spawning the process.

An integration fixture and a real-CLI smoke test must prove that:

- `hermes-cli,bullpen` exposes the normal built-in tools and Bullpen MCP,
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
tool profile and create its isolated home.

Workers and Agent Chat may continue building argv before entering the subprocess
runner. The runner must call `prepare_env_for_run(context)` before `Popen`.
There is no requirement to create the config before constructing argv: the
server name is fixed, and the config is present before Hermes starts.

### Isolated run home

Each run receives a private temporary directory containing a temporary
`HERMES_HOME`. The adapter leaves the process `HOME` unchanged so Hermes can use
its documented cross-agent credential lookup behavior.

The adapter resolves the source home in this order:

1. `BULLPEN_HERMES_HOME`,
2. `HERMES_HOME`,
3. `~/.hermes`.

It copies only:

- `config.yaml`, after parsing and replacing `mcp_servers`,
- `.env`,
- `auth.json`,
- `credentials.json`.

It does not copy sessions, logs, checkpoints, `mcp-tokens`, plugins, skills,
memory, or rule files.

The compatibility spike first runs with no shared runtime links. Hermes
installations may keep a large runtime under `installs/` and dependency cache
directories such as `cache/uv`; if the minimal home cannot start without
rebuilding that runtime, the spike may test links to the exact directories that
are required. It must not link the entire mutable Hermes cache, including MCP
schemas, model state, or session data. Any accepted links are a performance
optimization, not a security boundary, and must be shown not to receive
unexpected run state. Bullpen must not copy hundreds of megabytes per run.

Directory mode is `0700`; copied secret files are `0600`. The temporary home is
deleted after the run.

### YAML configuration

Hermes reads MCP configuration from `config.yaml`, so Bullpen parses the copied
file with `yaml.safe_load`. It preserves provider/model settings and unknown
top-level keys, then replaces the entire `mcp_servers` value with the generated
Bullpen entry. A missing or empty source file starts from an empty mapping so an
environment-authenticated run with explicit provider/model values can work. A
non-empty malformed file or non-mapping root fails with an actionable
configuration error rather than silently discarding provider setup.

Bullpen writes only the temporary copy. Comments and formatting do not need to
be preserved because the source file is never rewritten.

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

### Credential refresh

The first-cut default is no credential synchronization. The compatibility spike
records whether Hermes changes `auth.json`, `credentials.json`, or another auth
store during a one-shot run and whether discarding that change causes a later
run to refresh repeatedly or fail.

Synchronization is added only when the spike proves it is necessary. It is then
limited to the specific observed file and follows the narrow pattern used by the
Claude adapter:

1. Copy the known source file and record its hash.
2. Serialize refresh attempts for that source home with one process-local lock.
3. At finalize, do nothing when the temporary file is unchanged.
4. If the temporary file changed and the source hash is unchanged, validate the
   expected top-level shape and atomically replace the source file.
5. If the source changed or was deleted concurrently, keep the source and log
   that the run's refresh was discarded.

Bullpen never merges opaque credential structures and never synchronizes
`config.yaml`, `.env`, caches, or token directories. Finalization is best-effort
and must not change a successful agent result into a failure. It never logs
credential contents.

### Gateway lifecycle compatibility gate

Hermes 0.23.1 may route one-shot chat through a gateway process associated with
the active Hermes home. Before implementation, a compatibility test must record:

- whether a one-shot run leaves a gateway alive,
- whether that gateway retains the temporary home or MCP registration,
- whether two concurrent temporary homes create independent gateways,
- whether an idle gateway exits without Bullpen intervention,
- whether deleting the temporary home after the one-shot child exits is safe.

The accepted first-cut behavior is the simplest verified behavior that leaves
no unbounded per-run processes. Bullpen will not implement a general gateway
supervisor. If Hermes cannot satisfy that condition with one-shot mode and its
documented idle-exit behavior, Hermes support is blocked pending an upstream
CLI lifecycle option or a separately approved persistent-home design.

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
4. finalize the one observed credential file, if the spike requires sync,
5. delete the temporary run directory.

Preparation failures delete any partially created directory. Cleanup failures
are logged without masking the primary run result.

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
- an optional Hermes home mount for credentials and provider configuration.

Docker may provide a separate Hermes-enabled target or image variant.
Microsandbox may add an explicit Hermes installation option to its base snapshot.
Both reuse the existing secret-environment forwarding mechanism and must pass a
real first-light one-shot test before being documented as supported.

## Security

- The temporary Hermes home is configuration isolation, not an OS sandbox.
- Trusted workers run with the user's operating-system authority.
- Untrusted workers and Agent Chat rely on restricted Hermes toolsets,
  Bullpen-only MCP, and filtered Bullpen tools.
- No user plugins or MCP servers are loaded.
- Config is parsed with `yaml.safe_load`; no YAML constructors execute.
- MCP commands use argv lists and never invoke a shell.
- Secret files retain owner-only permissions.
- Error messages and diagnostics must redact known credential values and must
  never dump environment variables or auth files.
- Model suggestions require no network egress.
- The adapter never writes under `.bullpen/tasks`; ticket operations continue
  through the running Bullpen server and MCP tools.

## Compatibility gates

Implementation begins with recorded fixtures and the following real-CLI checks
against the version selected for deployment:

1. stdin prompt transport and terminal `result` shape;
2. `--yolo`, `--ignore-rules`, `--max-turns`, `--provider`, and `--model`;
3. `safe,bullpen` toolset resolution after writing the MCP config;
4. Bullpen MCP tool naming and tool-profile filtering;
5. temporary-home startup cost with no runtime links first, then only exact
   verified dependency-runtime links if required;
6. two concurrent isolated runs;
7. gateway idle-exit and temporary-home cleanup behavior;
8. cancellation and exit codes `75` and `130`;
9. credential refresh behavior for the supported auth stores.

A failed gate is resolved by narrowing support or raising the minimum Hermes
version. It does not trigger a second execution path.

## Readiness

This proposal is ready for implementation planning. The product boundaries,
adapter contract, trust behavior, discovery behavior, and deployment envelope
are decided. Phase 0 is a mandatory compatibility gate, not an invitation to
expand scope. Its gateway and runtime-layout checks must pass before production
code relies on per-run homes. A failure either narrows supported Hermes behavior
or blocks the integration; it does not add a supervisor or alternate execution
architecture to the first cut.

## Implementation plan

### Phase 0: contract fixtures and lifecycle gate

1. Confirm Hermes 0.23.1 and record its exact version output and artifact/ref.
2. Capture successful, provider-error, cancellation, tool-use, and malformed
   stream fixtures under `tests/fixtures/hermes/`.
3. Verify the trust/MCP matrix.
4. Verify the temporary-home runtime layout and gateway cleanup contract.
5. Verify which credential files may change during a run.
6. Write a short contract report recording commands, timings, filesystem
   changes, descendant-process behavior, and the go/block decision for each
   compatibility gate.

The spike operates only on copied temporary configuration. It never executes
against mutable source configuration. Fixtures and the report must redact
tokens, credential contents, account identifiers, session IDs, and other
user-specific values before they are written to the repository.

Exit condition: one-shot execution can run concurrently with no approval prompt,
no missing Bullpen tools, and no unbounded per-run process or disk growth.

### Phase 1: core adapter

1. Add binary discovery, argv construction, provider/model parsing, and setup
   errors.
2. Add `AgentRunContext` and `prepare_env_for_run()`.
3. Add temporary-home preparation and Bullpen-only YAML config. Add narrow
   credential finalization only if Phase 0 proves it necessary.
4. Add the pinned PyYAML dependency.
5. Add per-run stream formatting and terminal result parsing.
6. Add usage and optional retry/cancellation metadata.
7. Register Hermes and add validation/default color entries.

Exit condition: a fake CLI and an installed Hermes CLI can complete trusted and
untrusted worker runs with correct output, usage, and cleanup.

### Phase 2: Agent Chat and UI

1. Add Hermes to worker and Agent Chat selectors.
2. Add provider/model entry and free-text fallback.
3. Add the local model suggestion service and picker events.
4. Verify streaming, stop/cancel, conversation logging, and interactive Bullpen
   tools in Agent Chat.

Exit condition: workers and Agent Chat share the same selection rules and both
remain usable when no model cache exists.

### Phase 3: deployment and documentation

1. Build and measure the opt-in Docker target/image.
2. Add the opt-in Microsandbox installation path.
3. Run first-light tests in each supported environment.
4. Document install, auth, provider/model selection, trust behavior, and
   troubleshooting.
5. Update README provider lists.

Exit condition: every environment advertised as Hermes-capable passes a real
one-shot worker smoke test using the pinned version.

## Testing

### Unit tests

- binary resolution and unavailable messages;
- version parsing and compatibility warnings;
- `provider:model` splitting, including additional model colons and slashes;
- argv for trusted, untrusted, and chat runs;
- YAML parsing, unknown-key preservation, and complete MCP replacement;
- generated Bullpen MCP profiles;
- temporary file permissions and cleanup after preparation failures;
- credential non-sync behavior and, only if Phase 0 requires synchronization,
  the selected file's lock/validation/compare-and-swap cases;
- stream delta buffering, tool formatting, truncation, and final flush;
- result success, missing result, malformed JSON, `75`, `130`, and other
  failures;
- usage normalization;
- local cache/config model parsing and bounded malformed inputs;
- registry, validation, color, worker UI, and Agent Chat UI coverage.

### Integration tests with a fake executable

The fake Hermes executable must exercise:

- prompt delivery through stdin,
- environment and temporary-home layout,
- MCP config contents,
- concurrent formatter isolation,
- timeout and cancellation,
- observation of credential changes during a run,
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
- Exit `75` follows normal retry policy; cancellation is never retried.
- Model selection works with local suggestions or free text and performs no
  network access.
- Concurrent runs do not share formatter state. If credential synchronization
  is required, it cannot overwrite a concurrently changed source file.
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
