# Hermes support

Status: proposal
Last reviewed: 2026-11-11

## Objective

Add Hermes (`hermes`, the Nous Research `hermes-agent` CLI) as a first-class
Bullpen AI provider alongside `antigravity`, `claude`, `codex`, and `opencode`.

The goal is provider parity, not a Hermes-specific workflow. A user should be
able to:

- pick "Hermes" in the worker provider dropdown,
- choose or type a model,
- assign a ticket and watch the agent stream in the focus view,
- get the same ticket lifecycle, usage reporting, MCP ticket tools, retries,
  cancellation, and auto-commit behavior as the existing providers,
- use Agent Chat with Hermes.

This proposal describes the functional surface, the adapter design, deployment
changes, testing, and the issues that must be resolved before implementation.

## Summary and recommendation

Hermes is a strong fit for Bullpen's process-backed adapter model. Its
`hermes chat --oneshot --query-file - --format stream-json` path is close to a
drop-in counterpart to `claude --print --output-format stream-json`:

- non-interactive one-shot execution with the prompt on stdin,
- line-delimited JSON events on stdout,
- explicit terminal `result` record with `exit_code`, final `text`, and token
  usage,
- structured tool events,
- MCP server configuration in `config.yaml`,
- a local CLI under the user's own account/credentials.

Model discovery is also stronger than the CLI reference implies. Hermes exposes
the dashboard's picker through `GET /api/model/options`, persists picker
catalogs in `$HERMES_HOME/provider_models_cache.json`, and publishes a curated
manifest for OpenRouter and Nous. Combined, those give Bullpen an OpenCode-class
catalog without requiring the user to run a dashboard.

Recommendation: implement Hermes as a `ProcessAgentAdapter`, reusing the
Claude adapter's shape and the OpenCode adapter's isolated-run/env handling.
Add a layered model catalog service (local cache → on-demand headless backend →
curated manifest → provider probe) so the picker is never empty. When no
dashboard is running, the catalog service auto-starts `hermes serve` on an
ephemeral loopback port, fetches `/api/model/options`, and stops it again. Do
not build a separate execution path.

The primary blockers are configuration isolation (`HERMES_HOME`, credentials,
MCP), trust-to-toolset mapping (approvals are always bypassed), deployment size,
and the discovery backend lifecycle (starting and reliably stopping `hermes
serve`). The catalog work is design-heavy but well supported by documented APIs
and caches. Those are covered in [Open issues](#open-issues).

## What Hermes provides

Verified from the current Hermes CLI reference and MCP docs:

- Entrypoint: `hermes`, with a legacy single-query runner `hermes-agent`.
- One-shot chat:

  ```bash
  hermes chat --oneshot --query-file - --format stream-json
  ```

- `--query-file -` reads the prompt from stdin. `--format stream-json` requires
  `-q` / `--query` or `--query-file`, implies quiet mode, and writes one JSON
  object per stdout line. Diagnostics and the `session_id:` line stay on
  stderr.
- Per-run overrides: `--model`, `--provider`, `--max-turns`, `--toolsets`,
  `--yolo`, `--ignore-rules`, `--ignore-user-config`, `--source`.
- Scripted one-shot alternative: `hermes -z "<prompt>"`, which returns only the
  final answer and supports `--usage-file`. It does not emit structured tool
  events, so it is not the primary worker path.
- MCP servers live under `mcp_servers` in `$HERMES_HOME/config.yaml`; stdio
  servers support `command`, `args`, `cwd`, `env`, and `tools.include` /
  `tools.exclude` filtering.
- Provider authentication is Hermes-owned: API keys in `$HERMES_HOME/.env`,
  OAuth credentials managed by `hermes auth`, `hermes model`, or
  `hermes setup --portal`.
- Installer: `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash`
  (Windows: `install.ps1`). POSIX installs the launcher at
  `~/.local/bin/hermes`, a source checkout at `~/.hermes/hermes-agent`, and user
  data at `~/.hermes`. `HERMES_HOME` selects the user data directory.

### Model discovery surfaces

Hermes has more usable discovery than its CLI reference suggests. There are
four independent sources Bullpen can combine.

**1. Backend REST API (authoritative, documented for scripting).**

The same API is served by `hermes dashboard` (browser UI plus API) and by
`hermes serve` (headless backend, no SPA). Bullpen should use `hermes serve`
for discovery because it is much cheaper to start: it never builds or mounts the
web UI, supports `--port 0`, and prints a machine-readable readiness line.

`hermes dashboard` defaults to `http://127.0.0.1:9119`. Model endpoints accept
`X-Hermes-Session-Token` (dashboard: also
`window.__HERMES_SESSION_TOKEN__` in the SPA) and an optional
`?profile=<name>`:

| Endpoint | Returns |
|----------|---------|
| `GET /api/model/options` | Authenticated providers plus each provider's curated model list |
| `GET /api/model/auxiliary` | Current main and auxiliary model assignments |
| `GET /api/model/info` | Current main model info |
| `GET /api/model/recommended-default` | The model Hermes would silently land on |
| `POST /api/model/set` | Set main or auxiliary model (`scope`, `provider`, `model`) |

This is the same data behind the dashboard Models page and its Change picker,
including `default`, `recommended`, and `free` badges. The docs explicitly call
these endpoints useful for scripting.

`hermes serve` startup contract:

- `hermes serve --host 127.0.0.1 --port 0` binds a free ephemeral port.
- On success it prints `HERMES_BACKEND_READY port=<N>` to stdout (older builds
  may print `HERMES_DASHBOARD_READY port=<N>`).
- If a requested port is taken, it prints `BACKEND_PORT_IN_USE port=<N>` and
  exits `75`; `--port 0` avoids that path.
- `GET /` returns a 404 JSON body in headless mode, so the SPA token cannot be
  scraped. The server token can be pinned with the
  `HERMES_DASHBOARD_SESSION_TOKEN` spawn environment variable.
- `hermes serve --status` lists running backends; `hermes serve --stop` stops
  the backend for that Hermes home (SIGTERM, 10s grace, SIGKILL). `--stop` is
  home-scoped, so Bullpen should prefer killing the process tree it owns and
  reserve `--stop` for explicit operator recovery.

**2. On-disk caches (fast, offline, no server required).**

The dashboard, TUI, and CLI pickers read these files:

- `$HERMES_HOME/provider_models_cache.json` — live per-provider catalogs from
  the same code path as the picker. Shape is a dict keyed by normalized
  provider slug, each row `{fp, at, models: [...], fallback?: true}`. `fp` is a
  credential fingerprint, `at` is the fetch epoch, and entries have a 1-hour TTL
  with stale-while-revalidate up to 7 days. Only non-empty results are cached.
- `$HERMES_HOME/cache/model_catalog.json` — cached copy of the remote curated
  manifest.
- `$HERMES_HOME/cache/openrouter_curated_catalog.json` — curated OpenRouter
  rows with picker descriptions.
- `$HERMES_HOME/cache/nous_recommended_cache.json` — Portal-recommended models.

**3. Curated remote manifest.**

`https://hermes-agent.nousresearch.com/docs/api/model-catalog.json` (source:
`website/static/api/model-catalog.json`) is a versioned JSON manifest:

```json
{
  "version": 1,
  "updated_at": "2026-11-09T21:03:18Z",
  "providers": {
    "openrouter": {
      "metadata": {"display_name": "OpenRouter"},
      "models": [{"id": "z-ai/glm-5.3", "description": "default", "default": true}]
    },
    "nous": {"models": [{"id": "anthropic/claude-opus-5.5"}]}
  }
}
```

`model_catalog.url`, `model_catalog.ttl_minutes`, per-provider override URLs,
and `model_catalog.excluded_providers` are all configurable. When the manifest
is unreachable, Hermes falls back to its in-repo snapshot. Nous Portal exposes
300+ models through this path.

**4. Provider live probes and declared lists.**

For configured providers, Hermes probes the provider's `/models` endpoint using
the configured credential. `providers.<name>` supports `api`/`base_url`,
`api_key`, `key_env`, `api_mode`, `extra_headers`, and `discover_models: false`.
When discovery is disabled, the provider's declared `models:` list is the
catalog. `custom_providers` remains supported as a legacy list. This is what
makes local models (LM Studio, Ollama) and custom gateways appear in the
picker.

`hermes config get model --json` returns the current main model/provider
selection, and `hermes status` shows the active provider. There is no
non-interactive `hermes models list` CLI equivalent; the backend endpoints and
the on-disk caches are the supported discovery paths.

### Stream-json events

| Event | Fields | Use in Bullpen |
|-------|--------|----------------|
| `system` | `subtype: "init"`, `model`, `session_id` | Skip in focus view; optional diagnostics |
| `text` | `text` (streamed delta) | Assistant text; needs aggregation |
| `tool_use` | `name`, `input` | Compact tool summary |
| `tool_result` | `name`, `output` (capped 5000), `duration_ms`, `is_error` | Tool output, truncated |
| `result` | `session_id`, `exit_code`, `text`, `tokens`, `duration_ms`, `error`, `replay_gap` | Final result, usage, failure |

`result` is always the terminal record, including on interruption
(`exit_code: 130`) and when `replay_gap: true` means early `text` deltas were
dropped. Process exit code matches `result.exit_code` for one-shot runs.

Exit codes: `0` completed, `1` failed/partial/budget/no run, `130`
interrupted, `75` temporary provider failure (rate limit, overload, 5xx,
timeout, billing/quota) intended for requeue.

## Functional proposal

### Provider parity surface

Hermes should be added everywhere the current providers appear:

- AI worker slots and queued ticket execution.
- Agent Chat.
- Worker and chat provider/model selectors, including a live model catalog.
- Provider colors, pill styles, badges, and minimap dots.
- Usage and token reporting.
- Manager setup/auth panel.
- Docker and Microsandbox deployment.
- Model validation.
- Bullpen MCP ticket tools.
- Trust-mode hardening and retry classification.

### User experience

1. "Hermes" appears in the worker provider picker alongside Antigravity,
   Claude, Codex, and OpenCode.
2. Selecting Hermes loads the catalog picker: authenticated providers on the
   left, a searchable model list on the right, with `default`/`recommended`/`free`
   badges and a Refresh action. This is the same UX shape as the OpenCode
   picker, backed by the layered catalog described below.
3. The selected value is `provider:model` (for example
   `anthropic:claude-sonnet-4.6`). The adapter passes `--provider` and
   `--model`. A free-text fallback accepts any unlisted ID; if the catalog is
   unavailable, the field still works.
4. Profiles and system prompts are passed as the prompt, same as other
   providers.
5. Focus view streams tool activity live and renders final assistant text at
   completion (see the delta aggregation issue below).
6. Usage is captured from the terminal `result` record and shown in ticket
   stats.

### Authentication

Bullpen must treat Hermes as bring-your-own installation and credentials.

Supported auth paths:

- Hermes OAuth/API-key setup via `hermes auth add <provider>`,
  `hermes model`, or `hermes setup --portal`.
- `$HERMES_HOME/.env` provider keys.
- `$HERMES_HOME/auth.json` (OAuth credential store).
- Provider keys already present in the Bullpen process environment.

Bullpen must not:

- bundle or broker Hermes credentials,
- copy secrets into ticket files or workspace config,
- log secret values in focus output or errors.

Note that Hermes has its own credential store. Authenticating Claude Code
(`~/.claude`) or Codex (`~/.codex`) does not authenticate Hermes, even when
Hermes uses the same upstream provider.

### Model selection and discovery

Bullpen must match or exceed OpenCode's catalog experience. An empty model
dropdown plus free text is not acceptable for Hermes: the provider is
model-agnostic, so discovery is the primary UX problem.

Hermes is at least as discoverable as OpenCode once the four surfaces above are
combined. The design is a layered catalog, in priority order:

| Tier | Source | When used | What it gives |
|------|--------|-----------|---------------|
| A | `$HERMES_HOME/provider_models_cache.json` | Always tried first | Live per-provider model lists, already credential-scoped |
| B | Backend `GET /api/model/options` | Reuse a running dashboard; otherwise auto-start `hermes serve` on demand | Authoritative picker payload with badges and descriptions |
| C | Curated manifest (`model_catalog.url` or public URL) | Cache miss / stale / backend unavailable | OpenRouter and Nous lists, 300+ models |
| D | Provider `/v1/models` probe + declared `models:` | Configured providers with no other source | Custom gateways, LM Studio, Ollama, local endpoints |

Tier B is now self-sufficient: if no dashboard or backend is running, Bullpen
starts a headless `hermes serve` instance on an ephemeral loopback port, fetches
the catalog, and stops it. The next section defines that lifecycle.

The catalog service merges and dedupes these sources per provider, preserving
Hermes' curated ordering (curated first, live-only extras after, except
live-first providers). It must return something useful even when offline: last
known cache, then manifest cache, then the provider's declared list, then a
small built-in fallback.

**Parity with OpenCode.**

| Capability | OpenCode | Hermes |
|------------|----------|--------|
| Primary listing | `opencode models [provider]` | Local picker caches plus `GET /api/model/options` |
| Provider grouping | Yes | Yes |
| Free-text custom ID | Yes | Yes |
| Refresh | `opencode models --refresh` | Manual refresh; live backend refresh when available |
| Metadata | Model IDs | IDs, descriptions, `default`/`recommended`/`free` badges |
| Offline behavior | Cached catalog | Cached catalog, manifest cache, declared provider lists |
| Requires a service | No | No; a headless backend is auto-started on demand and stopped after use |

The Bullpen contract should be the intersection: provider-grouped, searchable,
refreshable, offline-tolerant, and never empty. Hermes can exceed OpenCode on
metadata because its caches and manifest carry descriptions and default
markers.

**Provider and model identity.**

- The model field uses `provider:model`, matching Hermes' own `/model` syntax.
  The colon is a delimiter only when the left side is a known provider or alias,
  so a model ID containing a colon stays intact. This mirrors
  `hermes_cli.models.parse_model_input()`.
- Model IDs may contain `/` (`anthropic/claude-opus-4.7`,
  `lmstudio/qwen/qwen3.8-27b`). Do not truncate, reject, or alias them.
- The UI should render a provider selector and a searchable model list, with a
  free-text fallback for unlisted IDs. This is the same shape as the OpenCode
  picker, not a plain `<select>`.
- Show the current selection, the provider's label, and any `default`,
  `recommended`, or `free` badge from the catalog. Show `stale` when serving an
  expired cache without a successful refresh.

**Filtering.**

- Only authenticated providers appear, unless the user explicitly asks to see
  all configured providers. Authentication is determined from
  `$HERMES_HOME/auth.json`, `.env` provider keys, and `providers:` entries.
- Honor `model_catalog.excluded_providers`.
- Honor `discover_models: false`: use the provider's declared `models:` list and
  never probe its endpoint.
- Exclude non-chat rows when the source marks them (generation, embedding, TTS,
  rerank). The curated manifest and OpenRouter filtered catalog already do this.

**Refresh and caching.**

- Default TTL is 1 hour, matching Hermes' provider cache; read
  `model_catalog.ttl_minutes` when present.
- A manual **Refresh models** action bypasses Bullpen's cache and re-runs the
  tiers. Reuse a running dashboard/backend if present; otherwise auto-start
  `hermes serve` (or re-read the caches, refetch the manifest, and re-probe
  configured providers if auto-start is unavailable).
- Stale-while-revalidate: serve an expired cache immediately and refresh in the
  background, matching Hermes' behavior. Never block the worker config modal on
  a slow provider.
- A provider that fails to probe contributes its declared/curated list and a
  warning, not an empty picker.

**Selection is per run.**

Bullpen passes `--provider` and `--model` on each invocation. It does not need
to mutate the user's `config.yaml` to run a worker. A future "set as Hermes
default" action can call `POST /api/model/set` or write
`model.provider`/`model.default`, but that is out of scope for the first
integration.

The backend's Model Settings also shows auxiliary task assignments and Mixture
of Agents references. When a backend is available (reused or auto-started),
Bullpen can read
`GET /api/model/auxiliary` and display the main/aux assignments read-only in
the provider details, so the user sees what Hermes will actually use. Bullpen
does not edit auxiliary or MoA slots in v1; those remain Hermes configuration.

### MCP integration

Bullpen should expose its ticket/value tools through Hermes' `mcp_servers`
config:

```yaml
mcp_servers:
  bullpen:
    command: "<python>"
    args: ["<root>/server/mcp_tools.py", "--bp-dir", "...", "--host", "...", "--port", "..."]
    cwd: "<root>"
    env:
      PYTHONPATH: "<root>"
    enabled: true
    trust: full
    tools:
      include: ["list_tickets", "get_ticket", "create_ticket", "update_ticket", "..."]
```

This is the overlay entry only. The generated run config keeps the user's other
`mcp_servers` entries alongside it. Bullpen's entry is enabled and trusted so
its tools work without an interactive approver, matching the Codex adapter's
auto-approved Bullpen MCP server; user servers keep their own trust settings.

Requirements:

- Reuse `server/agents/mcp_config.py` (`bullpen_mcp_server_spec`) as the single
  source of truth for command, args, cwd, env, and tool names.
- Add a `hermes_mcp_config()` helper rather than open-coding a second spec.
- Filter tools with `tools.include` using the profile selected by the worker
  (`read`, `ticket-write`, `interactive`, or all), matching existing behavior.
- Hermes registers MCP tools with an `mcp_<server>_<tool>` prefix. Prompt
  hardening and worker instructions should continue to say "use the Bullpen MCP
  tools"; no code should assume bare tool names.
- Write the config into the per-run `HERMES_HOME`, not the user's real
  `~/.hermes/config.yaml`.

**Merge semantics.** Hermes users may configure their own MCP servers for
unrelated purposes. Worker isolation must preserve them and overlay Bullpen on
top:

- Start from the user's `mcp_servers` mapping and copy every non-Bullpen entry
  verbatim, including `enabled`, `tools`, `headers`, `env`, `trust`,
  `spend_limit`, `lazy`, and timeout settings.
- Overlay the generated `bullpen` entry. The generated entry wins for that key.
- If the user already has an `mcp_servers.bullpen` entry, replace it for this
  run only. The generated entry sets `enabled: true` and `trust: full` so the
  worker can use Bullpen tools without an approver; log a warning when the
  original differs. The source config is never modified, so the user's manual
  entry remains for their own Hermes use.
- If a Bullpen-like server exists under another name and resolves to the same
  `--bp-dir` as this workspace, suppress it for the run to avoid duplicate
  Bullpen tools. If it points at a different `--bp-dir`, preserve it and log
  that overlapping tool names may appear; users may legitimately run Bullpen
  MCP servers for multiple workspaces. Do not suppress entries with
  `enabled: false`. Log the suppressed names.
- Preserve all other top-level config keys. If `mcp_servers` is malformed, use
  only the generated entry and log a warning.
- Bound preserved-server startup: if an enabled user entry has no
  `connect_timeout`, set a worker default (for example 10 seconds) in the temp
  copy. Never launch interactive OAuth from a worker; an unauthenticated or
  unreachable server is logged and skipped, not allowed to hang the run.
- Copy `$HERMES_HOME/mcp-tokens/` into the temp home so OAuth-authenticated
  user MCP servers still work, and sync changed token files back under the same
  per-home lock used for `auth.json`.
- Default to merge mode for worker runs. `BULLPEN_HERMES_MCP_MODE=bullpen-only`
  drops user servers for deployments or trust policies that do not want
  third-party tool surfaces. A trust-aware automatic default would require
  passing trust mode into `prepare_env()`; keep that as a follow-up rather than
  silently changing behavior.

```python
def merge_hermes_mcp_config(config, bullpen_server, *, bp_dir, mode="merge"):
    config = dict(config)
    if mode == "bullpen-only":
        config["mcp_servers"] = {"bullpen": bullpen_server}
        return config, []

    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        config["mcp_servers"] = {"bullpen": bullpen_server}
        return config, ["mcp_servers was not a mapping"]

    merged, warnings = {}, []
    for name, entry in servers.items():
        if name == "bullpen":
            if entry != bullpen_server:
                warnings.append("replaced existing mcp_servers.bullpen for this run")
            continue
        if _is_same_bullpen(entry, bp_dir) and not _is_disabled(entry):
            warnings.append(f"suppressed duplicate Bullpen MCP server {name!r}")
            continue
        merged[name] = entry

    merged["bullpen"] = bullpen_server
    config["mcp_servers"] = merged
    return config, warnings
```

`_is_same_bullpen()` should stay conservative: match a stdio command/args list
that references the Bullpen MCP entrypoint **and** carries a `--bp-dir` that
resolves to this workspace's `bp_dir`. Accept both `--bp-dir PATH` and
`--bp-dir=PATH`, and compare with `realpath`/`normcase` so symlinked or
differently-cased paths match. A user server named `bullpen-prod` that points
somewhere else, or a Bullpen server for another workspace, is preserved. Both
helpers must tolerate non-mapping entries and never raise.

Record merge warnings in the run diagnostics (and optionally a one-time setup
hint); do not print them into the assistant transcript. Call it with the
generated entry:

```python
entry = hermes_mcp_config(bp_dir)["mcp_servers"]["bullpen"]
config, warnings = merge_hermes_mcp_config(config, entry, bp_dir=bp_dir)
```

The discovery backend uses the real Hermes home, so `hermes serve` may connect
the user's MCP servers at startup. It does not need them for
`/api/model/options`; if that causes latency or side effects, run discovery from
a temp home whose config sets `mcp_servers: {}`.

### Trust model and approvals

Bullpen does not run agents in a user-approval-required mode. Claude always
passes `--dangerously-skip-permissions`; Codex always sets
`approval_policy="never"`; OpenCode's base permission policy allows actions and
its skip flag only covers `ask` exceptions; Antigravity uses sandboxing rather
than approval prompts. A non-interactive subprocess has nobody to answer a
prompt. Hermes should follow that model:

- Always pass `--yolo` for one-shot worker and chat runs, regardless of trust
  mode. This bypasses dangerous-command approval prompts, matching the existing
  providers.
- If an installed Hermes version lacks `--yolo`, write `approvals.mode: off`
  into the temp config. If neither works, fail setup with guidance rather than
  running in approval-required mode.
- Enforce trust through toolsets and MCP, not approvals:
  - Trusted workers: keep the user's `toolsets` and ensure `bullpen` is present
    (append it, or use `hermes-cli,bullpen` when the user has no list) so
    Bullpen MCP tools are enabled without replacing the user's other choices.
  - Untrusted workers and Agent Chat: pass `--toolsets safe,bullpen`. `safe`
    provides read-only web/vision tools; `bullpen` provides the Bullpen ticket
    tools. No file writes, terminal, or code execution. This mirrors Claude's
    untrusted `--disallowedTools` restriction.
- `--yolo` removes prompts only; it does not add tools or capabilities. A
  restricted toolset still bounds what the agent can do.
- This makes untrusted Hermes workers read-only, matching Claude's untrusted
  tool restrictions. Code-editing workers should run trusted or use a custom
  restricted toolset that includes `file`/`terminal` deliberately.
- Use `--ignore-rules` by default so Hermes does not re-inject `AGENTS.md`,
  `SOUL.md`, `.cursorrules`, memory, or preloaded skills on top of Bullpen's
  own prompt. Bullpen's prompt should remain the authority.
- Keep `--max-turns` explicit (configured, not Hermes' default 500) so a runaway
  agent is bounded by both turns and Bullpen's timeout.
- MCP mode defaults to merge. Untrusted/chat's `--toolsets safe,bullpen`
  restricts the session to those toolsets, so user MCP tools are not exposed
  even though their servers remain configured. Use
  `BULLPEN_HERMES_MCP_MODE=bullpen-only` if you also want user servers removed
  from the config entirely; trust-aware automatic switching needs `trust_mode`
  plumbed into `prepare_env()` and is a follow-up.

### Streaming and focus view

`format_stream_line()` maps events as follows:

| Hermes event | Focus view |
|--------------|------------|
| `system` | Skip (optionally emit `[hermes] model=...` once) |
| `text` | Assistant text delta; aggregate into lines |
| `tool_use` | `$ command`, `[Read] path`, `[Edit] path`, `[Grep] pattern`, etc. |
| `tool_result` | Tool output, truncated at 2000 chars, prefixed `[tool error]` when `is_error` |
| `result` | Skip; consumed by `parse_output()` |
| Non-JSON | Pass through |

Important difference from Claude: Hermes emits `text` as incremental deltas, not
complete assistant messages. Returning every delta as a line would fragment the
focus view. The adapter must buffer deltas into line-sized chunks. Because
adapters are process-wide singletons (`server/agents/__init__.py` keeps one
instance per provider) and workers run concurrently, delta state cannot live on
the adapter instance. The clean fix is a per-run formatter hook on
`AgentAdapter`:

```python
def make_line_formatter(self):
    """Return a per-run formatter callable for this execution."""
    return self.format_stream_line
```

`server/workers.py` and `server/events.py` call `adapter.make_line_formatter()`
once per run instead of passing `adapter.format_stream_line` directly. The
Hermes implementation returns a closure holding a pending-text buffer, flushing
on sentence/paragraph boundaries or a size cap, and flushing the remainder when
`result` arrives. Default behavior for existing adapters is unchanged.

### Result parsing and errors

`parse_output()` should:

- Treat the last `result` event as authoritative.
- Fail when `result.exit_code != 0` or `result.error` is set.
- Use `result.text` as the final output, falling back to accumulated `text`
  events.
- Treat `replay_gap: true` as a warning, not a failure; `result.text` is whole.
- Return usage from `result.tokens`.
- Return `completion_reason` from the exit code so retry policy can distinguish
  `75` (retryable temp failure) from `1` (hard failure) and `130`
  (cancellation).
- Ignore stderr diagnostics except as a fallback error message. Do not surface
  the `session_id:` line as agent output.

Add Hermes to Bullpen's retry classification so `75` requeues instead of
counting a hard failure, and `130` is treated as an interruption.

### Usage

Add `extract_hermes_usage_event()` in `server/usage.py` and dispatch it from
`extract_stream_usage_event()` for `provider == "hermes"`:

```python
def extract_hermes_usage_event(event_obj):
    if not isinstance(event_obj, dict) or event_obj.get("type") != "result":
        return {}
    tokens = event_obj.get("tokens")
    if not isinstance(tokens, dict):
        return {}
    return normalize_usage({
        "input_tokens": tokens.get("input"),
        "output_tokens": tokens.get("output"),
        "cached_input_tokens": tokens.get("cache_read"),
        "total_tokens": tokens.get("total"),
    })
```

`normalize_usage()` sums aliases, so pass canonical field names only. Hermes
reports `cache_write` separately; Bullpen's canonical field set has no cache
write bucket. Decide whether to fold it into `cached_input_tokens` or drop it
(open issue).

`result.tokens` covers the main agent loop. Auxiliary calls (title generation,
context compression, vision) are excluded. `chat --oneshot` may accept
`--usage-file`, which reports `total_including_auxiliary`; if that works on the
one-shot path, capture it after the run to bill accurately. This needs a spike.

## Design

### Adapter contract

No breaking changes to `AgentAdapter` are required for the MVP beyond the
per-run formatter hook described above. The adapter will implement:

| Method | Behavior |
|--------|----------|
| `name` | `"hermes"` |
| `available()` | `BULLPEN_HERMES_PATH`, `PATH`, then common install locations |
| `unavailable_message()` | Install/auth guidance and `BULLPEN_HERMES_PATH` hint |
| `build_argv()` | Build the `hermes chat` argv |
| `prompt_via_stdin()` | `True` (`--query-file -`) |
| `prepare_env()` | Isolated `HERMES_HOME`, TMPDIR, MCP config, auth copy |
| `finalize_env()` | Mirror refreshed credentials back; cleanup |
| `make_line_formatter()` | Per-run delta-buffering formatter |
| `parse_output()` | Parse JSONL and the terminal `result` |

### Binary discovery

```python
def _find_hermes():
    configured = os.environ.get("BULLPEN_HERMES_PATH")
    if configured and _is_executable(os.path.expanduser(configured)):
        return os.path.expanduser(configured)
    found = shutil.which("hermes")
    if found:
        return found
    for path in _HERMES_SEARCH_PATHS:
        if _is_executable(path):
            return path
    return None
```

Search paths:

- POSIX: `~/.local/bin/hermes`, `/usr/local/bin/hermes`,
  `/opt/homebrew/bin/hermes`.
- Windows: `%LOCALAPPDATA%\hermes\bin\hermes.cmd` and common npm/uv shims.

### argv

```python
def build_argv(self, prompt, model, workspace, bp_dir=None):
    argv = [
        _find_hermes() or "hermes",
        "chat",
        "--oneshot",
        "--query-file", "-",
        "--format", "stream-json",
        "--source", "tool",
        "--ignore-rules",
        "--yolo",
        "--max-turns", str(self.max_turns),
    ]
    provider, model_id = _split_provider_model(model)
    if provider:
        argv.extend(["--provider", provider])
    if model_id:
        argv.extend(["--model", model_id])
    return argv
```

`prepare_env()` ensures `bullpen` is present in a trusted worker's `toolsets`
config (appended, or `hermes-cli,bullpen` when unset). `harden_agent_argv()`
adds `--toolsets safe,bullpen` for untrusted workers and chat. Approvals are
always bypassed, so there is no approval-dependent path.

```python
if provider == "hermes" and (chat or normalized == TRUST_MODE_UNTRUSTED):
    hardened.extend(["--toolsets", "safe,bullpen"])
```

If an installed Hermes build does not accept `--yolo` (probe `hermes chat
--help` once per process and cache the result), the adapter writes
`approvals.mode: off` into the temp config instead. If neither is available,
startup fails with setup guidance rather than launching an approval-required
process.

`--source tool` keeps one-shot runs out of the user's Hermes session lists.
`--ignore-rules` prevents duplicate rule/skill/memory injection.

### Isolated run environment

**Interface fit with the existing adapters.**

`AgentAdapter` already supports everything issue 1 needs:
`prepare_env()` may return `(env, cleanup_path)`, and `finalize_env(env,
cleanup_path)` runs before the caller deletes that path. The three call sites
(`server/workers.py`, `server/events.py`, and
`server/model_catalog_validator.py`) need no interface change.

| Provider | Isolation | Auth/config | MCP injection | Finalize |
|----------|-----------|-------------|---------------|----------|
| Claude | Temp config dir; OAuth refresh lock | Copies `.credentials.json` into `CLAUDE_CONFIG_DIR` | Temp JSON via `--mcp-config` | Syncs refreshed credentials back |
| Codex | None | Uses real `~/.codex` | `-c` overrides on argv | None |
| OpenCode | Temp `TMPDIR`; temp JSON config | Uses real auth file and env keys | `OPENCODE_CONFIG` JSON | None |
| Antigravity | Temp plugin dir; managed `.gemini` | Seeds minimal Gemini auth files | Generated plugin JSON | Uninstalls plugin |
| Hermes (proposed) | Temp `HERMES_HOME` | Copies `config.yaml`/`.env`/`auth.json`/`mcp-tokens`, keeps `HOME` real | Preserves user servers; overlays and wins on `bullpen` | Syncs `auth.json`, `credentials.json`, and changed MCP tokens via env-recorded source |

What is new relative to the existing providers:

- **Profile-aware source home.** No current adapter has profiles. Resolve the
  profile home first, copy from it, and do not pass `-p` with the temp home.
- **Cross-agent credentials.** Hermes can borrow credentials from
  `~/.codex/auth.json`, `~/.claude/.credentials.json`, and plugin credential
  files. Leaving `HOME` unchanged preserves that discovery; overriding it would
  silently break those providers. It also keeps user MCP client certificates and
  key paths outside `HERMES_HOME` resolvable.
- **YAML config merge.** Claude/Codex/OpenCode all have a separate MCP flag or
  config surface. Hermes only reads `mcp_servers` from `config.yaml`, so Bullpen
  must parse the copied config, preserve the user's servers, overlay its own,
  and rewrite the temp copy. PyYAML is genuinely required.
- **Plugin resources.** Codex/OpenCode use the real home and see plugins;
  Claude uses user settings. Hermes's temp home must symlink the plugin tree to
  preserve plugin-based providers without copying it.
- **Per-run state.** Antigravity already passes its plugin name through
  `env[...]`; Hermes should put `BULLPEN_HERMES_SOURCE_HOME` in the env for the
  same reason. Do not store it on the singleton adapter.
- **Cleanup on failure.** Antigravity removes its temp tree and uninstalls on
  an exception; Claude releases its refresh lock. Hermes should do both.
- **MCP cleanup.** Hermes's MCP config lives inside `run_tmp`, so it is removed
  with the temp home; no separate `--mcp-config` argv-scan cleanup is needed
  (Claude uses a separate temp JSON file and relies on that scan).
- **Validation probes.** `model_catalog_validator` calls `prepare_env()` without
  `task_id` for real model probes. Keep the copy to config/env/auth/tokens and
  symlink plugins so several probes do not each copy a tree.

```python
def prepare_env(self, workspace, bp_dir=None, task_id=None):
    run_tmp = _make_isolated_tmpdir("bullpen-hermes-")
    hermes_home = os.path.join(run_tmp, "hermes-home")
    os.makedirs(hermes_home, mode=0o700)

    source_home = self._resolve_source_home()  # profile-aware
    env = os.environ.copy()
    self._remove_source_pythonpath(env)
    self._set_workspace_pwd(env, workspace)
    env["TMPDIR"] = run_tmp
    env["TMP"] = run_tmp
    env["TEMP"] = run_tmp
    env["HERMES_HOME"] = hermes_home
    env["BULLPEN_HERMES_SOURCE_HOME"] = source_home  # for finalize_env
    # HOME is intentionally left unchanged so Hermes can still discover
    # cross-agent credentials (for example ~/.codex/auth.json).

    try:
        self._copy_user_state(source_home, hermes_home)
        if bp_dir:
            self._write_mcp_config(hermes_home, bp_dir)
    except Exception:
        shutil.rmtree(run_tmp, ignore_errors=True)
        raise

    return env, run_tmp
```

`_copy_user_state()` copies only the files needed to authenticate and resolve a
model: `config.yaml`, `.env`, `auth.json`, `credentials.json` when present, and
the `mcp-tokens/` directory when present. It preserves the user's
`mcp_servers` entries, overlays the generated `bullpen` server, and suppresses
same-workspace Bullpen aliases for the run (see [MCP merge
semantics](#mcp-integration)). It also ensures `bullpen` is present in the
temp config's `toolsets` list (appended, or `hermes-cli,bullpen` when unset) so
trusted workers can use Bullpen MCP tools. It does not copy sessions, logs,
caches, checkpoints, or the source checkout. Files containing secrets are mode
`0600`.

Read-only resource directories that Hermes needs for provider plugins are
symlinked into the temp home rather than copied. `skills/`, `SOUL.md`, and
`MEMORY.md` are not linked because `--ignore-rules` disables their injection.
If a provider is implemented by a plugin that cannot run from a symlinked tree,
document that it requires an explicit opt-in "use real Hermes home" mode.

`finalize_env()` copies a refreshed `auth.json` (and `credentials.json` if
Hermes rewrote it), plus any changed `mcp-tokens/` files, back to the source
location recorded in `env["BULLPEN_HERMES_SOURCE_HOME"]`. It never syncs
`config.yaml` or `.env`, so the user's MCP configuration is untouched.
This mirrors the Claude adapter's refreshed-credential sync, but the source
path travels in the environment rather than on the adapter instance, because
adapter objects are process-wide singletons and workers run concurrently.
Make it best-effort and never raise: `workers.py` catches finalize errors, but
`model_catalog_validator.py` does not, so a sync failure must be logged and
swallowed.

If `BULLPEN_HERMES_PROFILE` is set, `_resolve_source_home()` returns that
profile's home and the temp `HERMES_HOME` is treated as that profile. Do not
also pass `-p <profile>` to the child, or Hermes will look for a profile
directory inside the temp home.

`server/agents/mcp_config.py` gains:

```python
def hermes_mcp_config(bp_dir, *, tool_profile="all"):
    spec = bullpen_mcp_server_spec(bp_dir, tool_profile=tool_profile)
    return {
        "mcp_servers": {
            "bullpen": {
                "command": spec.command,
                "args": spec.args,
                "cwd": spec.cwd,
                "env": spec.env,
                "enabled": True,
                "trust": "full",
            },
        },
    }
```

The config is written as JSON into `HERMES_HOME/config.yaml`. JSON is valid
YAML, so a fresh isolated home needs no YAML dependency. If the user's existing
`config.yaml` is copied in, Bullpen parses it with PyYAML, preserves the user's
`mcp_servers`, overlays the generated `bullpen` entry (which wins on collision),
and suppresses same-workspace Bullpen aliases. Never overwrite the user's real
config; only the temp copy is modified. Add `merge_hermes_mcp_config()` next to
`hermes_mcp_config()` and unit-test the collision cases.

### Model catalog service

Add `server/hermes_models.py`, modeled on `server/opencode_models.py` but with
Hermes' multi-source fallback chain. The backend lifecycle lives in
`server/hermes_backend.py` (manager) and
`server/hermes_backend_supervisor.py` (parent-death watchdog and max-lifetime
enforcer), so discovery can start and stop `hermes serve` without leaving a
stray process.

Responsibilities:

1. Resolve the Hermes home:
   `BULLPEN_HERMES_HOME`, else `HERMES_HOME`, else `~/.hermes`.
2. Read `provider_models_cache.json` and `cache/model_catalog.json`.
3. Read `config.yaml` for `model`, `providers`, `custom_providers`,
   `model_aliases`, and `model_catalog` settings.
4. Determine authenticated providers from `auth.json`, `.env`, and configured
   `providers:` entries.
5. Reuse or auto-start the discovery backend through
   `server/hermes_backend.py`, then query `GET /api/model/options`.
6. Fetch the curated manifest (configured URL, per-provider overrides, or the
   public default) with a TTL and stale fallback.
7. Probe configured providers' `/models` endpoints only when
   `discover_models` is not `false`.
8. Merge, dedupe, filter, sort, and return a normalized payload.

Suggested public function:

```python
def fetch_hermes_models(
    workspace,
    *,
    hermes_home=None,
    refresh=False,
    dashboard_url=None,
    timeout=3.0,
):
    """Return a normalized provider/model catalog for the Hermes picker."""
```

Response shape:

```json
{
  "status": "ok",
  "source": "cache",
  "stale": false,
  "providers": [
    {
      "id": "openrouter",
      "label": "OpenRouter",
      "authenticated": true,
      "models": [
        {"id": "z-ai/glm-5.3", "description": "default", "default": true},
        {"id": "anthropic/claude-opus-5.5", "description": "recommended"}
      ]
    }
  ],
  "default": {"provider": "openrouter", "model": "z-ai/glm-5.3"},
  "error": null
}
```

`status` is `ok`, `partial` (some providers failed), or `unavailable` (no
sources). The picker must render `partial` with a warning rather than hiding
the usable providers.

**Discovery backend client and lifecycle.**

Use two modes, in this order:

1. **Reuse an existing backend.** Probe `BULLPEN_HERMES_DASHBOARD_URL` (else
   `http://127.0.0.1:9119`) with `GET /api/status` (public). A full dashboard
   serves the SPA, so scrape `window.__HERMES_SESSION_TOKEN__` from `GET /` and
   use it. A headless `hermes serve` returns 404 for `/`, so its token cannot be
   recovered; leave it alone.
2. **Auto-start a private backend.** If no reusable backend is found and
   auto-start is enabled, start a headless `hermes serve` with a pinned token,
   fetch the catalog, and stop it.

Use the **source** Hermes home (`~/.hermes` or `BULLPEN_HERMES_HOME`), not the
per-run worker home, so the backend sees the user's auth and picker caches. The
backend is used GET-only; it may write logs/cache into that home, which is
acceptable for a short-lived process. Never mutate `config.yaml` during
discovery.

When `BULLPEN_HERMES_PROFILE` is set, pass `-p <profile>` against the root home
rather than pointing `HERMES_HOME` at the profile directory. Do not combine both
addressing modes; resolve the effective home once in the manager.

**Why `hermes serve`, not `hermes dashboard`.** `serve` is the same API surface
without the browser UI. It skips the Vite/pnpm build entirely, supports
`--port 0`, and announces readiness on stdout. `dashboard --no-open` still
builds and mounts the SPA and requires token scraping, so it is the wrong tool
for a short-lived discovery process.

**Validation gate.** Confirm in Phase 2 that headless `serve` exposes
`/api/model/options` (the API surface is shared, but this must be tested). If a
Hermes build omits it, fall back to `hermes dashboard --no-open --skip-build` on
a free port with SPA token scraping and the same lifecycle. Never run
`dashboard` without `--skip-build` for discovery: that triggers a UI build.

**Alternatives considered.**

| Option | Verdict |
|--------|---------|
| Start `hermes dashboard` and leave it running | Rejected: hidden long-lived process, UI build, token scrape, and the user did not ask for a dashboard. |
| Start `hermes dashboard --no-open --skip-build` per fetch | Workable fallback, but still mounts the SPA and needs token scraping. |
| Start `hermes serve` per fetch | Chosen: headless, no build, `--port 0`, ready sentinel, token pin. |
| Require the user to run a backend | Rejected: the goal is transparent discovery. |
| Use only caches/manifest | Kept as fallback, but loses live provider catalogs. |

**Start sequence.**

```text
acquire per-home single-flight lock
  -> generate 32-byte url-safe token (memory only)
  -> spawn supervisor:
       python -m server.hermes_backend_supervisor
         --parent-pid <bullpen-pid> --max-seconds 300
         -- <hermes> serve --host 127.0.0.1 --port 0
     env: HERMES_HOME=<home>
          HERMES_SERVE_HEADLESS=1
          HERMES_DASHBOARD_SESSION_TOKEN=<token>
     argv: add -p <profile> when BULLPEN_HERMES_PROFILE is set
     cwd: workspace or the Hermes install dir
     start_new_session=True (own process group)
  -> read supervisor/child stdout until:
       HERMES_BACKEND_READY port=<N>
       (accept HERMES_DASHBOARD_READY for older builds)
     timeout: BULLPEN_HERMES_BACKEND_START_TIMEOUT (default 10s)
  -> keep draining stdout/stderr in a background thread so the pipe cannot fill
  -> poll GET http://127.0.0.1:<N>/api/status until 200
   -> verify the pinned token with GET /api/model/info
        X-Hermes-Session-Token: <token>
     a 401 means token pinning is unsupported; stop and fall back
   -> mark ready; start the idle timer
```

`HERMES_DASHBOARD_SESSION_TOKEN` is the same spawn-env pin the Hermes Desktop
app uses. Treat it as a versioned contract: always verify with
`GET /api/model/info`; if it fails, disable auto-start and fall back rather than
serving an unauthenticated catalog.

**Stop sequence.**

```text
stop requested (idle timeout, max lifetime, fetch complete, error,
                Bullpen shutdown, or explicit refresh teardown)
  -> SIGTERM the owned process group
  -> wait up to 5s; SIGKILL if still alive
  -> verify /api/status is no longer reachable on the port
  -> remove the state file
```

Manager shape:

```python
class HermesDiscoveryBackend:
    def ensure(self) -> tuple[str, str] | None:
        """Return (base_url, token), starting one if needed."""

    def release(self) -> None:
        """Drop one in-flight reference; arm the idle timer at zero."""

    def stop(self) -> None:
        """Terminate the owned process group and clear state."""
```

The supervisor's only job is to own the child process group and guarantee
cleanup: read the parent pipe; on EOF, max lifetime, or SIGTERM, forward
SIGTERM to the child group, wait 5 seconds, SIGKILL, and exit.

**Ownership and orphan prevention.** This is the part that makes auto-start
safe:

- Bullpen only stops backends it started. A user-started dashboard or `serve`
  is reused (if usable) but never terminated.
- The supervisor is a separate process that holds a pipe from Bullpen. If
  Bullpen exits or is SIGKILLed, the pipe closes and the supervisor terminates
  the `hermes serve` process group. This is the primary guarantee that no
  unmanageable backend is left behind.
- The supervisor also enforces `BULLPEN_HERMES_BACKEND_MAX_SECONDS` (default
  300) independently of Bullpen.
- A state file at `<bp_dir>/cache/hermes-backend-<home-hash>.json` records
  `pid`, `pgid`, `port`, `started_at`, `home`, and `profile` (never the token).
  On the next start, a live PID whose command line matches the supervisor
  marker is treated as an orphan from a previous crash and terminated; a dead
  PID is cleared. If ownership is ambiguous, leave it and report a warning.
- Do **not** call `hermes serve --stop` automatically. It is scoped to the
  Hermes home, not to our process, so it could stop a backend the user started.
  Offer the command as a manual recovery hint instead.
- POSIX is the supported auto-start platform for v1. On Windows, process-tree
  cleanup needs a Job Object; until that exists, auto-start defaults to off and
  discovery uses cache/manifest/probe. This is safer than leaving a stray
  `hermes serve` behind.

**Reuse and concurrency.**

- One in-process manager per `(hermes_home, profile)`. Concurrent catalog
  requests wait on a condition variable and share one start.
- The backend stays up for a short idle grace (`BULLPEN_HERMES_BACKEND_IDLE_SECONDS`,
  default 30s) so opening the picker, then Agent Chat, does not spawn twice. It
  is always stopped at the max lifetime.
- Refcount in-flight requests; the idle timer starts only when the count reaches
  zero.
- Do not block the picker on startup. Return the cached/manifest catalog
  immediately, start the backend in the background, and emit an updated
  `models:hermes:listed` when it is ready. An explicit Refresh may wait up to
  `BULLPEN_HERMES_BACKEND_START_TIMEOUT` before falling back.
- Do not persist the token for cross-process reuse. Each Bullpen server process
  starts and stops its own backend. The file lock prevents two processes from
  racing the same state file; a second process that cannot share the token
  simply starts its own ephemeral backend. Bullpen is single-process today; if
  it is ever run multi-process, designate one process to own discovery or
  revisit token sharing.

**Failure handling.**

- `hermes serve` unsupported (old version, missing `--port`/`--stop`, or exit
  code 2): skip auto-start and use cache/manifest/probe. Do not silently fall
  back to `hermes dashboard`, which would trigger a UI build.
- `[web]` extra missing or backend exits early: log the captured stderr, kill
  the tree, and fall back to caches with a setup hint.
- `BACKEND_PORT_IN_USE` despite `--port 0`: retry once, then fall back.
- Another backend already owns the Hermes home and refuses a second start
  (host-ownership refusal or exit 78): reuse it only if a token is known;
  otherwise fall back to cache/manifest. Use `hermes serve --status` for
  diagnostics; do not kill it.
- Any startup failure clears the state file and releases the lock; the catalog
  request still returns cached/curated data.
- A 401 from the pinned token disables auto-start for that process and surfaces
  "Hermes version does not support token-pinned discovery" once, not per
  request.

**Settings.**

| Env var | Default | Purpose |
|---------|---------|---------|
| `BULLPEN_HERMES_AUTOSTART_DISCOVERY` | `1` on POSIX, `0` on Windows | Enable on-demand `hermes serve` |
| `BULLPEN_HERMES_BACKEND_IDLE_SECONDS` | `30` | Keep alive for rapid repeat requests |
| `BULLPEN_HERMES_BACKEND_MAX_SECONDS` | `300` | Hard lifetime cap enforced by the supervisor |
| `BULLPEN_HERMES_BACKEND_START_TIMEOUT` | `10` | Readiness budget |
| `BULLPEN_HERMES_DASHBOARD_URL` | `http://127.0.0.1:9119` | Existing backend to reuse |
| `BULLPEN_HERMES_PROFILE` | unset | Profile for `-p` and `?profile=` |

Docker and Microsandbox deployments may set
`BULLPEN_HERMES_AUTOSTART_DISCOVERY=0` if they prefer manifest/cache-only
discovery; the picker still works from cache and declared provider lists. Set
`BULLPEN_HERMES_BACKEND_IDLE_SECONDS=0` to stop the backend as soon as the
request batch completes; the default 30-second grace only avoids a restart
between the options/info/auxiliary calls.

**Manifest client.**

- Use `model_catalog.url` when set, else
  `https://hermes-agent.nousresearch.com/docs/api/model-catalog.json`.
- Cache to `<bp_dir>/cache/hermes-model-catalog.json` with the TTL from
  `model_catalog.ttl_minutes` (default 20 minutes).
- Respect `model_catalog.enabled: false`: do not fetch remotely; use only the
  local cache and configured providers.
- Per-provider override URLs from `model_catalog.providers.<name>.url`.
- Refuse manifest `version` values newer than the supported schema; fall back
  to the cached copy.

**Provider probe.**

- Only for providers present in `providers`/`custom_providers` with usable
  credentials.
- Honor `discover_models: false` by returning the declared `models:` list.
- Use the configured `api`/`base_url` (or the provider's canonical endpoint),
  `api_key`/`key_env`, and `api_mode`. Never forward a credential to a host
  that is not the configured endpoint.
- Allow `http://` only for loopback/host-local endpoints; require HTTPS
  otherwise.
- Probe providers concurrently with a short timeout. A failed probe contributes
  the declared/curated list, not an error for the whole picker.

**Filtering and ordering.**

- Merge provider rows by normalized id and model rows by exact id.
- Curated rows first in manifest order; live-only extras after. For providers
  Hermes marks live-first, reverse that.
- Drop rows excluded by `model_catalog.excluded_providers` and non-chat rows the
  source marks.
- Preserve `description`, `default`, and `recommended` badges.
- Return `default` from `GET /api/model/recommended-default` when a dashboard is
  available; otherwise use the manifest's `default: true` entry.

**Transport and cache.**

- Add Socket.IO events mirroring OpenCode: client emits `models:hermes` with
  `{request_id, refresh, provider?}`; server emits `models:hermes:listed` or
  `models:hermes:error`.
- Cache the merged payload for 1 hour in the workspace cache, keyed by Hermes
  home plus credential fingerprint. Serve stale while refreshing.
- A manual refresh bypasses the Bullpen cache but still respects the Hermes
  manifest TTL unless the user explicitly asks for a remote refresh.

**Model validation.**

`server/model_catalog_validator.py` gains a `hermes` entry populated from
`fetch_hermes_models()`, so the existing validation UI can probe a curated
subset of real models instead of a hardcoded guess. If the catalog is
unavailable, omit the provider from validation rather than inventing IDs.

### Execution flow

```
Run clicked on a Hermes worker
  -> workers.py / events.py resolves adapter "hermes"
  -> HermesAdapter.prepare_env()
       creates isolated HERMES_HOME + TMPDIR
       resolves the profile source home; copies config/.env/auth/credentials/tokens
       preserves user mcp_servers; overlays bullpen
  -> HermesAdapter.build_argv()
       hermes chat --oneshot --query-file - --format stream-json ...
  -> SubprocessRunner
       cwd = workspace
       prompt -> stdin
       stdout JSONL -> per-run formatter -> focus view
  -> parse_output()
       result -> {success, output, error, usage, completion_reason}
  -> existing _on_agent_success / _on_agent_error path
```

### Registration and provider metadata

Server files:

- `server/agents/hermes_adapter.py` — new.
- `server/agents/mcp_config.py` — add `hermes_mcp_config()`.
- `server/agents/__init__.py` — register `"hermes"`.
- `server/hermes_models.py` — new layered catalog service.
- `server/hermes_backend.py` — auto-start/reuse/stop manager for the discovery
  backend.
- `server/hermes_backend_supervisor.py` — parent-death watchdog and max-lifetime
  enforcer for `hermes serve`.
- `server/validation.py` — add `"hermes"` to `VALID_AGENTS` and
  `VALID_WORKER_COLOR_KEYS`.
- `server/init.py` — add the default provider color.
- `server/model_aliases.py` — optional empty `hermes` aliases entry.
- `server/usage.py` — add `extract_hermes_usage_event()` and dispatch.
- `server/prompt_hardening.py` — add the Hermes trust-to-toolset branch.
- `server/workers.py` / `server/events.py` — use the per-run formatter hook;
  add the `models:hermes` handler and Hermes provider failure classification.
- `server/manager.py` — add the label, provider auth entry, and credential check.
- `server/model_catalog_validator.py` — add Hermes candidates from the catalog
  service when validation is available.

Frontend files:

- `static/utils.js` — keep `MODEL_OPTIONS.hermes = []` only as a loading
  fallback, add `"hermes"` to `AI_PROVIDER_OPTIONS`, and add the color to
  `DEFAULT_AGENT_COLORS`.
- `static/app.js` — add the `models:hermes` request helper and listeners,
  mirroring `models:opencode`.
- `static/components/WorkerConfigModal.js` — provider label map, provider
  selector, searchable model list, refresh button, and free-text fallback.
- `static/components/LiveAgentChatTab.js` — same catalog picker for chat.
- `static/components/TopToolbar.js` — provider color rows, if driven by a
  hardcoded list rather than `AI_PROVIDER_OPTIONS`.

Proposed color: `#9b7bf5` (violet), distinct from Antigravity teal
`#0f8b8d`, Claude orange `#da7756`, Codex blue `#5b6fd6`, and OpenCode light
blue `#63b3ed`.

### Deployment

Docker (`Dockerfile`):

- Run the official installer non-interactively, skipping the heavy optional
  browser and computer-use payloads:

  ```dockerfile
  RUN curl -fsSL https://hermes-agent.nousresearch.com/install.sh | \
        bash -s -- --non-interactive --skip-browser --skip-computer-use
  ```

- Ensure `HOME=/home/bullpen` and `HERMES_HOME=/home/bullpen/.hermes` are set
  before the installer so the launcher lands under the unprivileged user's home.
- Add `~/.local/bin` to the container `PATH`.
- Chown the install and data directories to `bullpen`.
- Validate image size and build duration; this installer pulls its own pinned
  Python/uv/Node and is substantially heavier than the npm CLIs.

`docker-compose.yml`:

- Add an optional `~/.hermes` mount for users who want their existing auth,
  config, and MCP servers inside the container.
- Document that mounting replaces the image's empty Hermes home.

`deploy-sandbox.py`:

- Install Hermes in the base snapshot using the same non-interactive flags.
- Add `BULLPEN_HERMES_PATH` to the runtime env.
- Add `"hermes"` to the `auth` and `test` target choices.
- Add a `verify_hermes_auth()` probe:

  ```bash
  timeout 60s bash -lc 'printf "Reply OK only." | HOME=/home/bullpen hermes -z "Reply OK only."'
  ```

- Add `"hermes"` to `first-light` if the operator wants a full end-to-end probe.
- Forward provider keys through the existing `SECRET_ENV_NAMES` path; do not add
  a second secret-forwarding mechanism.

`server/manager.py`:

- Add `"hermes": "Hermes"` to `AI_PROVIDER_LABELS`.
- Add a `hermes` entry to `provider_auth_info()`.
- Implement `hermes_credentials_authenticated(home)`: check
  `$HERMES_HOME/auth.json`, `$HERMES_HOME/.env` for configured provider keys, or
  call `hermes auth status <provider>` if the file check is too weak.

## Implementation plan

### Phase 1 — Core adapter and registration

1. Add `server/agents/hermes_adapter.py` with discovery, argv, env isolation,
   MCP config, streaming formatter, and output parsing.
2. Add `hermes_mcp_config()` to `server/agents/mcp_config.py`.
3. Register `"hermes"` in `server/agents/__init__.py`.
4. Add `"hermes"` to `VALID_AGENTS` and `VALID_WORKER_COLOR_KEYS`.
5. Add the backend default color.
6. Add the per-run formatter hook and update workers/events to use it.
7. Add usage extraction.

### Phase 2 — Model catalog and discovery

1. Add `server/hermes_models.py` with cache, manifest, backend, and probe
   tiers.
2. Add `server/hermes_backend.py` and `server/hermes_backend_supervisor.py` for
   on-demand `hermes serve`, token pinning, idle/max-lifetime stop, and orphan
   reaping.
3. Add the `models:hermes` Socket.IO handler and `models:hermes:listed` /
   `models:hermes:error` events in `server/events.py`.
4. Add PyYAML for config parsing and implement the `mcp_servers` merge with
   Bullpen overlay and collision handling.
5. Add cache files under `<bp_dir>/cache/` with TTL and stale-while-revalidate.
6. Add unit fixtures for the provider cache, manifest, dashboard, and
   `hermes serve` lifecycle payloads.
7. Feed `server/model_catalog_validator.py` from the catalog service.

### Phase 3 — Frontend parity and catalog picker

1. Add Hermes to `AI_PROVIDER_OPTIONS`, the color maps, and the loading
   fallback in `MODEL_OPTIONS`.
2. Add the `models:hermes` request helper in `static/app.js`.
3. Add the provider + searchable model picker and refresh button to
   `WorkerConfigModal.js` and `LiveAgentChatTab.js`, modeled on the OpenCode
   catalog picker.
4. Add the color row to the toolbar color menu.
5. Verify saved worker configs with `agent: "hermes"` round-trip.

### Phase 4 — Auth, manager, and MCP

1. Add the manager label, auth detection, and setup guidance.
2. Verify Bullpen MCP tools appear inside a Hermes run
   (`mcp_bullpen_list_tickets`).
3. Verify tool profile filtering.
4. Verify secret redaction in output and errors.

### Phase 5 — Deployment

1. Add Hermes to the Docker image and compose docs.
2. Add Hermes to the Microsandbox base snapshot, runtime env, auth, test, and
   first-light paths.
3. Measure image size and first-run latency.
4. Verify a Docker worker and a Microsandbox worker end to end.

### Phase 6 — Hardening and docs

1. Retry/exit-code classification (`75`, `1`, `130`).
2. Trust-to-toolset hardening and the no-approval-prompts regression.
3. Session/state cleanup strategy.
4. User docs in `docs/hermes.md` covering install, auth, model/provider
   selection, MCP, and troubleshooting.
5. Update README provider lists.

## Testing

Mirror the existing adapter tests in `tests/test_agents.py`:

- discovery precedence (`BULLPEN_HERMES_PATH`, PATH, fallback paths),
- `available()` and `unavailable_message()`,
- argv for trusted, untrusted, and chat runs: every run includes `--yolo`,
- untrusted/chat includes `--toolsets safe,bullpen`; trusted workers keep their
  toolsets with `bullpen` appended (or `hermes-cli,bullpen` when unset),
- a build without `--yolo` falls back to `approvals.mode: off`, and startup
  fails if neither is available,
- no trust mode relies on an approval prompt or PTY,
- `provider:model` splitting, including model IDs containing `/` but no `:`,
- `prompt_via_stdin()` is true,
- `prepare_env()` creates an isolated `HERMES_HOME`, copies only the expected
  files, sets modes, and writes MCP config,
- the profile-aware source home is resolved and no `-p` is passed with the temp
  home,
- `HOME` is unchanged, so cross-agent credential paths remain discoverable,
- user `mcp_servers` entries survive with their `enabled`, `tools`, `headers`,
  `env`, `trust`, and timeout settings intact,
- the generated `bullpen` entry overlays an existing `mcp_servers.bullpen` and
  wins; it is enabled and trusted, while user servers keep their own trust
  settings, and the source config is unchanged,
- a Bullpen-like alias for the same `--bp-dir` is suppressed for the run, while
  one for a different workspace (or a non-Bullpen server with a similar name) is
  preserved,
- malformed `mcp_servers` falls back to the generated entry with a warning,
- preserved user servers without `connect_timeout` get the bounded worker
  default; unauthenticated OAuth servers are skipped rather than blocking,
- `mcp-tokens/` is copied and changed token files are synced back,
- `BULLPEN_HERMES_MCP_MODE=bullpen-only` drops user servers when configured,
- `plugins/` is symlinked and skills/SOUL/memory are not copied,
- `BULLPEN_HERMES_SOURCE_HOME` is present in the returned env and
  `finalize_env()` syncs only `auth.json`, `credentials.json`, and changed
  `mcp-tokens/` files,
- a partial copy failure removes the temp tree and releases the lock,
- `model_catalog_validator` can call `prepare_env()` with `task_id=None`,
- `finalize_env()` syncs refreshed auth and leaves user config untouched,
- `format_stream_line()` for `system`, `text`, `tool_use`, `tool_result`,
  `result`, unknown events, and non-JSON lines,
- delta buffering across multiple `text` events and flush at `result`,
- `parse_output()` for success, `exit_code: 1`, `exit_code: 75`,
  `exit_code: 130`, `error`, missing `result`, `replay_gap`, and non-JSON crash
  output,
- usage extraction from `result.tokens`, including cache read and cache write,
- concurrent runs do not share formatter state.

Catalog service tests (`tests/test_hermes_models.py`):

- parse a representative `provider_models_cache.json` row (`fp`, `at`,
  `models`, `fallback`),
- parse the curated manifest, including `version`, `default`, `recommended`,
  and `description`,
- source precedence: cache, then auto-started serve/dashboard, then manifest,
  then probe,
- reuse of a running dashboard via SPA token scrape; a headless serve on the
  default port is left alone,
- auto-start uses `--port 0`, parses `HERMES_BACKEND_READY` (and the legacy
  `HERMES_DASHBOARD_READY`), and verifies the pinned token with
  `GET /api/model/info`,
- headless `serve` actually serves `GET /api/model/options`; the
  `dashboard --no-open --skip-build` fallback works if it does not,
- idle stop, max-lifetime stop, explicit stop, and error-path stop all remove
  the process and the state file,
- the supervisor kills the child when the parent pipe closes (simulated parent
  death),
- orphan reaping kills a matching stale PID and leaves a user-started backend
  alone,
- `BULLPEN_HERMES_AUTOSTART_DISCOVERY=0` disables start,
- `hermes serve` unsupported falls back to cache/manifest without starting a
  dashboard or building the UI,
- concurrent catalog requests start exactly one backend and share it,
- a 401 from the pinned token disables auto-start once and falls back,
- `discover_models: false` uses the declared list and performs no probe,
- `model_catalog.excluded_providers` filters providers,
- probes never forward credentials to a host other than the configured
  endpoint; HTTPS required except loopback,
- stale cache is served while a background refresh runs, with `stale: true`,
- one failed provider yields `status: "partial"` and keeps the rest,
- fully offline with no cache returns declared/curated lists, never an empty
  dropdown,
- refresh bypasses the Bullpen cache,
- merge order and dedupe (curated first, live extras after),
- `provider:model` parsing with `:` and `/` in model IDs,
- the payload matches the frontend contract.

Provider-surface tests:

- validation accepts `agent: "hermes"`,
- provider color validation accepts `hermes`,
- manager auth info includes Hermes,
- frontend provider enumeration tests (if present),
- retry classification for exit code `75`.

## Security considerations

1. **Credentials.** Hermes keeps secrets in `$HERMES_HOME/.env`,
   `auth.json`, and `mcp-tokens/`. The isolated run copies only config/env/auth/
   credentials/MCP tokens (mode `0600`) into a `0700` temp home and deletes it
   after the run. User MCP servers are preserved by design; only the `bullpen`
   entry is overlaid. Sync back only auth state and changed MCP tokens.
   Deployments that do not want third-party tool surfaces can set
   `BULLPEN_HERMES_MCP_MODE=bullpen-only`. `HOME` stays real so cross-agent
   credentials resolve, but nothing under those paths is copied into the temp
   home.
2. **Approvals.** Always pass `--yolo`; a non-interactive run cannot answer a
   prompt. Trust is enforced with `--toolsets safe,bullpen` for untrusted/chat
   and `bullpen-only` MCP when a closed surface is required. `--yolo` removes
   prompts only; it does not grant tools or capabilities.
3. **Rule injection.** `--ignore-rules` prevents workspace `AGENTS.md`,
   `SOUL.md`, `.cursorrules`, memory, and skills from silently changing worker
   behavior. Prompt content remains Bullpen-controlled.
4. **MCP scope.** Tool profiles limit which Bullpen tools Hermes can see.
   Hermes can still write tickets when the `ticket-write` or `interactive`
   profile is selected, exactly as Claude and Codex can today. Preserved user
   MCP servers add their own tools outside Bullpen's filtering; they are the
   user's configuration. `bullpen-only` mode removes them for deployments that
   want a closed tool surface.
5. **Secret leakage in logs.** Hermes diagnostics go to stderr; never echo
   `.env` values or auth tokens in focus output, errors, or tickets.
6. **Supply chain.** The installer pulls a pinned toolchain and dependencies at
   image build time. Pin the Hermes version or channel and record it in the
   image; do not run `hermes update` at container start.
7. **Isolation.** Do not expose the user's real `~/.hermes` to a worker unless
   the deployment explicitly opts into that mount.
8. **Catalog egress.** The catalog service reads credentials to probe
   `/models`. Probe only configured endpoints, honor `discover_models: false`,
   require HTTPS except for loopback, reject redirects that change host, and
   never log keys. A manifest is data, not a credential allowlist: a model list
   from a remote manifest must never cause a key to be sent to a new host.
9. **Discovery backend token and lifetime.** The pinned
   `HERMES_DASHBOARD_SESSION_TOKEN` and a scraped dashboard token grant full
   backend access. Keep both in process memory, never write them to tickets,
   caches, state files, or logs. Bind the auto-started backend to `127.0.0.1` on
   an ephemeral port, cap its lifetime, and always terminate its process group.
   The token is visible to same-user processes through the child environment;
   the loopback bind and short lifetime bound that exposure. A headless
   `hermes serve` on the default port is never adopted without a known token.

## Open issues

Prioritized. **P0** decisions block implementation. **P1** is required for a
shippable integration. **P2** is follow-up. Each item states the default
proposal the implementation will follow unless review overrides it.

### P0 — architecture blockers

1. **Credentialed config isolation.**
   Problem: Hermes reads model/provider config, `.env`, `auth.json`, MCP
   servers, and skills from `HERMES_HOME`. An empty isolated home loses auth and
   provider config; copying the whole home drags in sessions, logs, caches, and
   checkpoints.
   **Default:** keep `prepare_env()` / `finalize_env()` unchanged and use a
   per-run `HERMES_HOME` under the run temp dir. Resolve the profile-aware
   source home; copy `config.yaml`, `.env`, `auth.json`, `credentials.json`, and
   `mcp-tokens/` when present; keep `HOME` unchanged so cross-agent credentials
   still resolve. Preserve the user's `mcp_servers`, overlay the generated
   `bullpen` entry (Bullpen wins), suppress same-workspace Bullpen aliases for
   the run, and leave every other server and setting intact; never modify the
   source config. Symlink `plugins/` read-only and skip skills/SOUL/memory
   (disabled by `--ignore-rules`); enforce `0700` directories and `0600` files.
   Put `BULLPEN_HERMES_SOURCE_HOME` in the returned env and sync back only
   `auth.json`, `credentials.json`, and changed `mcp-tokens/` files under a
   per-home lock. Remove the temp tree and release the lock on any failure. If a
   plugin-based provider cannot run from the symlink, require an explicit "use
   real Hermes home" opt-in rather than silently losing providers.

2. **Non-interactive approvals.**
   Problem: a non-interactive subprocess cannot answer an approval prompt, and
   the earlier proposal to omit `--yolo` for untrusted/chat would have let tools
   be refused or stall.
   **Default:** always pass `--yolo` for worker and chat runs, matching Claude
   (`--dangerously-skip-permissions` always), Codex (`approval_policy="never"`
   always), and OpenCode's default-allow policy. If a build lacks `--yolo`,
   write `approvals.mode: off` into the temp config; if neither works, fail
   setup. Enforce trust with `--toolsets safe,bullpen` for untrusted/chat and
   the user's toolsets (with `bullpen` appended) for trusted workers. Never
   allocate a PTY for approvals. Add a regression test proving no trust mode
   waits on an approval prompt.

3. **Model catalog source of truth.**
   Problem: the CLI has no non-interactive `models list`; discovery must use the
   backend API and local caches without requiring the user to start a service.
   **Default:** implement the layered catalog (A cache, B auto-started headless
   backend or an existing dashboard, C manifest, D probe). Treat
   `provider_models_cache.json` as the primary source, the backend as optional
   and on demand, the manifest as the network/offline fallback, and provider
   probes as last. Never return an empty picker: fall back to declared/curated
   lists and surface `partial`/`stale`. Do not reimplement Hermes'
   provider-specific Python fetchers; read its caches and documented API.

4. **Per-run streaming formatter.**
   Problem: Hermes emits `text` deltas, Bullpen's formatter is line-oriented,
   and adapters are process-wide singletons.
   **Default:** add `make_line_formatter()` to `AgentAdapter` and call it once
   per run from `workers.py` and `events.py`. The Hermes implementation returns
   a stateful closure that buffers `text` deltas to line or 2 KB boundaries,
   flushes at `result`, and passes tool events through immediately. Existing
   adapters keep current behavior.

5. **Model identity and `provider:model` parsing.**
   Problem: Bullpen has one model field; Hermes needs a provider and a model,
   and IDs may contain `/` and `:`.
   **Default:** use `provider:model` and mirror
   `hermes_cli.models.parse_model_input()`: split on the first colon only when
   the left side is a known provider or alias. Keep the model string intact
   otherwise. The UI exposes a separate provider selector plus a model list, so
   the encoding is invisible; free text remains for unlisted IDs.

### P1 — required for a shippable integration

6. **YAML config merge and collision handling.**
   **Default:** add PyYAML to `requirements.txt`, `safe_load` the copied
   `config.yaml`, preserve every user `mcp_servers` entry, overlay the generated
   `bullpen` entry (Bullpen wins), suppress only same-`--bp-dir` Bullpen aliases,
   then `safe_dump` the temp copy. Preserve unknown top-level keys. Losing
   comments in the temp copy is acceptable; never parse or rewrite the user's
   real config. Default to merge mode; `BULLPEN_HERMES_MCP_MODE=bullpen-only` is
   opt-in, and trust-aware automatic switching is a follow-up.

7. **Discovery backend lifecycle and token pinning.**
   Problem: the API only exists while `hermes dashboard` / `hermes serve` is
   running. Headless `serve` returns 404 at `/`, so the SPA token scrape cannot
   authenticate it; starting `dashboard` builds the UI; and a naive spawn can
   leave a stray process.
   **Default:** reuse a running backend when possible (a dashboard via its SPA
   token; a headless serve only when a token is already known). Otherwise
   auto-start `hermes serve --host 127.0.0.1 --port 0` under a supervisor with
   `HERMES_DASHBOARD_SESSION_TOKEN` pinned, `HERMES_SERVE_HEADLESS=1`, and
   `HERMES_HOME` set. Parse `HERMES_BACKEND_READY port=N`, verify the token with
   `GET /api/model/info`, keep the backend for a 30-second idle grace, then
   SIGTERM the owned process group (5-second grace, then SIGKILL). The
   supervisor also enforces parent death and a 300-second max lifetime; a state
   file reaps orphans from a previous crash; user-started backends are never
   stopped. Auto-start is POSIX-only in v1; Windows falls back to
   caches/manifest until a Job Object implementation lands. If `serve` or token
   pinning is unsupported, or `serve` omits the model endpoint, use
   `dashboard --no-open --skip-build` on a free port with SPA token scraping;
   otherwise fall back to cache/manifest.

8. **Provider probe egress and credentials.**
   **Default:** probe only providers configured in `providers` /
   `custom_providers`, resolve keys through `api_key`, `key_env`, or the
   provider's env var, and honor `discover_models: false` by returning the
   declared `models:` list. Require HTTPS except loopback, refuse cross-host
   redirects, use a 2-3 second timeout and bounded concurrency, and never log
   keys. Cache results for one hour.

9. **Catalog freshness, partial failure, and refresh.**
   **Default:** serve stale-while-revalidate, expose `source` and `stale`, and
   make the Refresh action bypass the Bullpen cache. Respect
   `model_catalog.ttl_minutes` (default 20 for the manifest, one hour for
   provider caches). A failing provider contributes its declared/curated list
   with `status: "partial"`; never block the modal or return an empty list.

10. **MCP overlay and tool profiles.**
    **Default:** generate `mcp_servers.bullpen` with `hermes_mcp_config()` and
    `tools.include` from the Bullpen profile, then merge per issue 6 so the
    user's other servers are preserved and Bullpen wins on collision. Verify
    `mcp_bullpen_*` names in a real run; user servers keep their own filters and
    settings. Test read, ticket-write, and interactive profiles.

11. **Usage accounting.**
    **Default:** use `result.tokens` for main-loop usage. Test `--usage-file`
    with `chat --oneshot`; if supported, read `total_including_auxiliary` for
    billing. Map `input`, `output`, `cache_read`, and `total`; leave
    `cache_write` out unless a canonical Bullpen field is added. Document that
    auxiliary calls are excluded from the stream result.

12. **Exit codes and retry mapping.**
    **Default:** parse `result.exit_code` first and the process code second:
    `0` success, `1` hard failure, `75` retryable provider failure, `130`
    cancellation. Treat `replay_gap` as a warning, not a failure. Feed these
    into the retry classifier and run metadata.

13. **Session and state lifecycle.**
    **Default:** keep `state.db`, logs, checkpoints, and caches inside the
    ephemeral `HERMES_HOME` and delete it after the run. Keep `--source tool` so
    runs do not appear in user session lists. Do not prune the user's real
    store. Document that mounting a real home changes this behavior.

14. **Installer footprint and reproducibility.**
    **Default:** install at image build time with `--non-interactive
    --skip-browser --skip-computer-use`, pin the version/channel, set
    `HOME`/`HERMES_HOME`, and never run `hermes update` at container start. If
    the size is unacceptable for the default image, ship an opt-in
    `bullpen:hermes` variant rather than bloating every deployment.

15. **Sandbox base compatibility.**
    **Default:** add `git`, `curl`, `tar`, `libatomic1`, and any
    installer-discovered system libraries to the base; install as the `bullpen`
    user with `HOME` set; ensure `~/.local/bin` is on `PATH`. Add `hermes` to
    the `auth`, `test`, and `first-light` paths.

16. **Gateway dependency.**
    **Default:** treat one-shot `hermes chat` as in-process and verify with a
    spike. If a gateway is required, do not spawn one per worker; fail with
    setup guidance and design gateway sharing separately. Do not silently fall
    back to a different execution model.

### P2 — follow-up

17. **Windows support.**
    **Default:** support `%LOCALAPPDATA%\hermes\bin\hermes.cmd`, drive-letter
    paths, and `;`-separated `PATH`. No PTY requirement for one-shot. Keep
    discovery auto-start off by default on Windows until cleanup uses a Job
    Object; use cache/manifest/probe there. Mark Windows best-effort for v1 if
    installer or MCP paths differ.

18. **Manager auth detection.**
    **Default:** run `hermes auth status <provider>` with a 2-second timeout and
    cache the result for 60 seconds; fall back to `auth.json` / `.env` file
    checks when the command fails. Never block the manager UI; report "unknown"
    rather than "authenticated" on timeout.

19. **Concurrency and credential refresh.**
    **Default:** per-run homes, a per-provider refresh lock around auth
    sync-back, and bounded catalog probes. Test at least four concurrent Hermes
    workers and one concurrent catalog refresh.

20. **Cancellation.**
    **Default:** kill the process group, expect `130`, wait briefly, then
    `SIGKILL`; reap MCP children. Test cancel and timeout separately.

21. **Stream schema versioning.**
    **Default:** pin a supported Hermes version range and record the version in
    run metadata. Add stream-json fixtures. Ignore unknown events with a debug
    log, fail if no `result` appears, and treat `replay_gap` as a warning.

22. **Prompt duplication and `--ignore-rules`.**
    **Default:** always pass `--ignore-rules` so Bullpen's prompt is
    authoritative, with `BULLPEN_HERMES_IGNORE_RULES=0` as an explicit opt-out.
    Document that Hermes skills and memory are skipped. Verify MCP loading is
    unaffected.

23. **Catalog UX polish.**
    **Default:** a provider-grouped, searchable model list with
    source/stale/partial badges, default preselection, a visible Refresh action,
    and a free-text fallback. Use the same picker in worker config and Agent
    Chat. This is the acceptance bar for "at least as good as OpenCode".

24. **Preserved user MCP startup behavior.**
    **Default:** copy `mcp-tokens/`, apply a bounded `connect_timeout` to
    entries that do not set one, skip unauthenticated OAuth servers instead of
    launching a browser, and log/continue on connection failure. Trust-aware
    automatic `bullpen-only` switching is a follow-up.

25. **OpenCode approval parity.**
    OpenCode's adapter only adds `--dangerously-skip-permissions` for trusted
    non-chat workers; its base policy allows most actions but `.env` reads can
    still resolve to `ask`. **Default:** pass the skip flag for every
    non-interactive OpenCode run, or set an allow policy, so chat/untrusted runs
    cannot hit an `ask`. Antigravity already uses sandboxing rather than
    approval prompts.

## Non-goals

- Building a Bullpen-native Hermes tool loop or direct API integration.
- Bundling Hermes credentials or pooling accounts.
- Reimplementing Hermes' gateway, messaging, skill, cron, or kanban features
  inside Bullpen.
- Automating the interactive `hermes model` / `hermes setup` wizards from the
  Bullpen UI.

## Success criteria

- A Hermes worker runs a real ticket end to end in local, Docker, and
  Microsandbox deployments.
- The model picker shows authenticated providers and their real model lists,
  works offline from cache, and matches or exceeds OpenCode's catalog UX.
- Discovery works without the user starting a dashboard: Bullpen auto-starts a
  headless backend, and no auto-started backend process is left running after
  the idle/max lifetime, Bullpen shutdown, or a Bullpen crash.
- Focus view shows live tool activity and a clean final answer.
- Token usage appears in ticket stats.
- Bullpen MCP tools are available and correctly filtered by tool profile.
- User-configured Hermes MCP servers still work in isolated runs; a pre-existing
  `bullpen` entry is overlaid for the run without mutating the source config.
- Cancellation, timeout, hard failure, and rate-limit/requeue behave like the
  existing providers.
- No Hermes run waits on an approval prompt; trust mode is enforced by
  `--toolsets`/MCP scope instead.
- Users can install and authenticate Hermes independently, with clear setup
  errors when they have not.
- No Hermes secret appears in Bullpen tickets, logs, or workspace config.

## Sources

- Hermes CLI commands, including `hermes serve`, `--port 0`, ready sentinels,
  `--stop`, and `--status`:
  <https://github.com/NousResearch/hermes-agent/blob/main/website/docs/reference/cli-commands.md>
- Hermes headless backend (`serve` vs `dashboard`, no SPA, pinned token):
  <https://github.com/NousResearch/hermes-agent/pull/55923>
- Headless token-pinning behavior and the SPA-scrape limitation:
  <https://github.com/NousResearch/hermes-agent/issues/62666>
- Hermes MCP:
  <https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp>
- Hermes installation:
  <https://hermes-agent.nousresearch.com/docs/getting-started/installation>
- Hermes model configuration and REST catalog endpoints:
  <https://hermes-agent.nousresearch.com/docs/user-guide/configuring-models>
- Hermes model catalog reference (manifest schema, caches, TTLs):
  <https://hermes-agent.nousresearch.com/docs/reference/model-catalog>
- Hermes web dashboard REST API:
  <https://hermes-agent.nousresearch.com/docs/user-guide/features/web-dashboard>
- Live curated manifest:
  <https://hermes-agent.nousresearch.com/docs/api/model-catalog.json>
- Hermes model discovery implementation (`provider_models_cache.json`,
  `provider_model_ids()`):
  <https://github.com/NousResearch/hermes-agent/blob/main/hermes_cli/models.py>
- Hermes toolsets reference (`safe`, `file`, `terminal`, dynamic `mcp-<server>`):
  <https://hermes-agent.nousresearch.com/docs/reference/toolsets-reference>
- OpenCode permissions (`allow`/`deny`/`ask`, non-interactive clients):
  <https://opencode.ai/docs/permissions/>
- Hermes CLI overview: <https://hermes-agent.ai/tools/hermes-agent-cli>
