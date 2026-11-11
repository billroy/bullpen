# Hermes support

Status: proposal
Last reviewed: 2026-11-11

Normative defaults: [Open issues](#open-issues) is the single source of truth for
defaults. Other sections explain context; if wording conflicts, Open issues wins
and should be updated first.

Outstanding review items: [Review issues](#review-issues) #11–#12 from the
first pass and #13–#22 from the second pass.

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
the backend's picker through `GET /api/model/options`, persists picker catalogs
in `$HERMES_HOME/provider_models_cache.json`, and publishes a curated manifest
for OpenRouter and Nous. Combined, those give Bullpen an OpenCode-class catalog
without requiring the user to run a dashboard.

Recommendation: implement Hermes as a `ProcessAgentAdapter`, reusing the
Claude adapter's shape and the OpenCode adapter's isolated-run/env handling.
Split delivery into two independently accepted milestones:

1. **Core execution parity (v1).** Provider registration, adapter, auth/config
   isolation, MCP overlay, non-interactive approvals, usage, streaming, and a
   model picker backed by `provider_models_cache.json`, the curated manifest,
   free text, and optional provider probes. No supervised backend is required.
2. **Enhanced catalog discovery.** Auto-start `hermes serve`, query
   `/api/model/options`, and add the richer lifecycle and metadata path. This
   ships behind `BULLPEN_HERMES_AUTOSTART_DISCOVERY` (default off until its
   acceptance criteria pass). Cache/manifest discovery remains a supported
   degraded mode, not an error path.

Do not build a separate execution path. Each milestone has its own acceptance
criteria and failure budget; see [Success criteria](#success-criteria).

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
  (Windows: `install.ps1`). Deployment must pin/verify this artifact rather than
  pipe it unpinned. POSIX installs the launcher at `~/.local/bin/hermes`, a source
  checkout at `~/.hermes/hermes-agent`, and user data at `~/.hermes`.
  `HERMES_HOME` selects the user data directory.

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
- Worker and chat provider/model selectors, with cache/manifest discovery in
  v1 and the live backend catalog in the enhanced milestone.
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
combined. Two different orders matter: the fast response order and the refresh
authority.

| Tier | Source | Fast response | Refresh authority |
|------|--------|---------------|-------------------|
| A | `$HERMES_HOME/provider_models_cache.json` | First; may be stale | Never invents data; revalidated by B/C/D |
| B | Backend `GET /api/model/options` | If already warm; otherwise background | Highest when fresh and authenticated |
| C | Curated manifest (`model_catalog.url` or public URL) | When A/B are unavailable | Second |
| D | Provider `/v1/models` probe + declared `models:` | Last | Third; configured providers only |

**Fast response.** Return A immediately when present. If A is stale or empty,
use B when it is already warm; otherwise return C (and D for configured
providers not covered by C) without blocking, and start/refresh B in the
background when auto-start is enabled. Never hold the picker open for B.

**Refresh precedence and field-level conflicts.**

- **Membership.** When B is fresh and authenticated, B is authoritative for the
  providers it returns; do not add C-only models for those providers (B already
  filtered by tool support and pricing). For providers B does not cover, union
  A, C, and D.
- **Deletions.** A fresh B omission removes a model that only A/C had; do not
  resurrect it from a stale cache. A manifest version bump may also remove a
  model.
- **Ordering.** B order, then C curated order, then A cached order, then D.
- **Metadata.** Resolve each field independently in B > C > A > D order.
  Preserve `description`, `default`, `recommended`, and `free`; never synthesize
  a `default`.
- **Default model.** B's `/api/model/recommended-default`, then C's
  `"default": true`, then A's recorded default. If none, leave it unset.
- **Provider label.** B label, then C `metadata.display_name`, then the
  provider id.
- **Authentication.** B's authenticated set wins for display; otherwise infer
  from `auth.json`, `.env`, and configured `providers:`. Never show an
  unauthenticated provider unless the user asks to see all configured
  providers.
- **Provenance.** The response reports `source` and `stale` for the fast path,
  plus per-provider `source` when providers came from different tiers.

These rules are normative; the merge implementation must not choose a different
default from the same inputs.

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

> **REVIEW (PASS 2):** Reconcile “only authenticated providers appear” with
> the repeated “picker is never empty” acceptance criterion. A fresh or offline
> installation with no detectable credentials can legitimately have zero
> visible providers. Define the empty-state contract (for example, show curated
> providers disabled with setup guidance plus free text) rather than requiring
> an impossible non-empty authenticated list.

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
- Filter tools with `tools.include` using the profile selected for the run:
  `read` for untrusted workers, `interactive` for chat, and `all` for trusted
  workers (worker-specific MCP profiles can be threaded through later).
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
- Copy `$HERMES_HOME/mcp-tokens/` into the temp home only when user servers are
  merged (trusted runs), and sync changed token files back with the same
  compare-and-swap policy used for `auth.json`.
- MCP mode is selected by `prepare_env(trust_mode, chat)`: merge for trusted
  workers, `bullpen-only` for untrusted workers and chat. Untrusted workers use
  the `read` Bullpen profile; chat uses `interactive`.
  `BULLPEN_HERMES_MCP_MODE` remains an explicit deployment override rather than
  the primary mechanism.

> **REVIEW (PASS 2):** Define override precedence and fail-closed behavior.
> Allowing `BULLPEN_HERMES_MCP_MODE=merge` to relax an untrusted/chat run would
> invalidate the security invariant stated below. The deployment override
> should be tightening-only for those modes, or an explicitly named unsafe
> escape hatch that cannot be enabled accidentally.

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

The discovery backend must not start user MCP servers. `hermes_models.py` builds
an ephemeral discovery home that preserves model/provider/auth settings and the
picker caches but forces `mcp_servers: {}`. It runs `hermes serve` against that
home, never the user's live home, so opening the picker cannot execute an MCP
command, launch OAuth, or contact an unrelated service. Verify with fixtures
that `/api/model/options` is identical with and without the user's MCP servers
configured.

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
  - **Trusted workers:** merge MCP, keep the user's `toolsets` plus `bullpen`,
    and use the `all` Bullpen profile (worker-specific profiles can be threaded
    later).
  - **Untrusted workers:** `--toolsets safe,bullpen`, `bullpen-only` MCP, and
    the Bullpen `read` profile. No filesystem/shell execution and no ticket
    mutation. This is genuinely read-only.
  - **Agent Chat:** `--toolsets safe,bullpen` and `bullpen-only` MCP, with the
    Bullpen `interactive` profile so ticket/value operations still work. There
    is no filesystem/shell execution, but chat is not strictly read-only. Say
    "no filesystem/shell execution," not "read-only," for chat.
- `prepare_env()` receives optional `trust_mode` and `chat` keywords so it can
  select merge/bullpen-only and `read`/`interactive`/worker profile. Existing
  adapters ignore the keywords. This makes `bullpen-only` the config boundary
  for untrusted/chat; `--toolsets` is defense in depth, not the only boundary.
- `--yolo` removes prompts only; it does not add tools or capabilities. A
  restricted toolset still bounds what the agent can do.
- Untrusted workers are read-only in both filesystem and Bullpen terms. Code
  editing workers should run trusted or use a custom restricted toolset that
  includes `file`/`terminal` deliberately.
- Use `--ignore-rules` by default so Hermes does not re-inject `AGENTS.md`,
  `SOUL.md`, `.cursorrules`, memory, or preloaded skills on top of Bullpen's
  own prompt. Bullpen's prompt should remain the authority.
- Keep `--max-turns` explicit (configured, not Hermes' default 500) so a runaway
  agent is bounded by both turns and Bullpen's timeout.
- MCP mode is selected per run from `trust_mode`/`chat`: merge for trusted
  workers, `bullpen-only` for untrusted workers and chat. `BULLPEN_HERMES_MCP_MODE`
  remains an explicit override for deployments.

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
the adapter instance. Extend the per-run formatter contract with an explicit
finish hook:

```python
class AgentLineFormatter:
    def feed(self, line): ...
    def close(self): ...
```

`make_line_formatter()` returns one formatter per run. `workers.py` and
`events.py` call `close()` in a `finally` block after stdout drains and before
`finalize_env()`. `close()` must be idempotent and never raise; a formatter
exception is logged and the run continues. The Hermes formatter:

> **REVIEW (PASS 2):** Specify the return/emission contract for both `feed()`
> and `close()`. `close()` is said to “emit” a final fragment, but the interface
> has no return type or callback and the caller is not told to append the value
> to `combined_lines`, focus output, or chat batches. Without that contract the
> EOF fix can still silently discard the buffered text.

- buffers `text` deltas to line or 2 KB boundaries,
- flushes pending text **before** `tool_use`, `tool_result`, and unknown
  pass-through events, so prose never reorders around tool activity,
- flushes on `result`, abnormal EOF, cancellation, and timeout,
- emits the remaining fragment from `close()` when no `result` arrives.

Default adapters keep current behavior: their formatter wraps
`format_stream_line` and `close()` is a no-op.

### Result parsing and errors

`parse_output()` should:

- Treat the last `result` event as authoritative.
- Fail when `result.exit_code != 0` or `result.error` is set.
- Use `result.text` as the final output, falling back to accumulated `text`
  events.
- Treat `replay_gap: true` as a warning, not a failure; `result.text` is whole.
- Return usage from `result.tokens`.
- Return a structured `failure_class` and `completion_reason`:
  - `0` -> success,
  - `75` -> `retryable`,
  - `130` -> `cancelled`,
  - `1`, `78`, and other non-zero codes -> `non_retryable`.
- Ignore stderr diagnostics except as a fallback error message. Do not surface
  the `session_id:` line as agent output.

**Worker consumption.** `completion_reason` alone is not enough; the worker must
consume `failure_class`:

- `cancelled` uses the existing cancellation path and is never retried.
- `non_retryable` calls `_on_agent_error(..., non_retryable=True,
  max_retries_override=0)`.
- `retryable` calls `_on_agent_error(..., non_retryable=False)`.
- Missing/unknown classes fall back to `is_non_retryable_provider_error()` text
  matching.
- Agent Chat surfaces `cancelled`/`non_retryable` distinctly and does not retry.

Add tests for `75` retrying, `1` not retrying, `130` cancelling, and the same
behavior in Agent Chat.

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
| `prepare_env()` | Isolated `HERMES_HOME`, TMPDIR, MCP config, auth copy; optional `trust_mode`/`chat` |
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
`server/model_catalog_validator.py`) need one backward-compatible extension:
optional `trust_mode` and `chat` keywords on `prepare_env()` so Hermes can
select its MCP mode and Bullpen profile. Existing adapters ignore them.

> **REVIEW (PASS 2):** This is not backward-compatible as written. Claude,
> OpenCode, and Antigravity override `prepare_env()` with signatures that do not
> accept these keywords, so passing them from shared call sites raises
> `TypeError`; changing only the base method does not make subclasses ignore
> kwargs. Either update every override to accept the new keyword-only arguments
> (and test third-party adapters), branch the call for Hermes, or replace the
> growing signature with a run-context object.

| Provider | Isolation | Auth/config | MCP injection | Finalize |
|----------|-----------|-------------|---------------|----------|
| Claude | Temp config dir; OAuth refresh lock | Copies `.credentials.json` into `CLAUDE_CONFIG_DIR` | Temp JSON via `--mcp-config` | Syncs refreshed credentials back |
| Codex | None | Uses real `~/.codex` | `-c` overrides on argv | None |
| OpenCode | Temp `TMPDIR`; temp JSON config | Uses real auth file and env keys | `OPENCODE_CONFIG` JSON | None |
| Antigravity | Temp plugin dir; managed `.gemini` | Seeds minimal Gemini auth files | Generated plugin JSON | Uninstalls plugin |
| Hermes (proposed) | Temp `HERMES_HOME` | Copies config/env/auth/credentials; `mcp-tokens` only for trusted merge; keeps `HOME` real | Trusted: preserve + overlay `bullpen`; untrusted/chat: `bullpen-only` | Syncs auth and changed MCP tokens via compare-and-swap |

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
  must parse the copied config, preserve the user's servers for trusted runs,
  overlay its own, and rewrite the temp copy. PyYAML is genuinely required.
- **Plugin resources.** Codex/OpenCode use the real home and see plugins;
  Claude uses user settings. Hermes's temp home must symlink the plugin tree to
  preserve plugin-based providers without copying it.
- **Per-run state.** Antigravity passes its plugin name through `env[...]`.
  Hermes instead uses a runner-owned in-memory map keyed by `run_tmp` for the
  source home and cleanup metadata, so the child cannot observe the source path.
  Do not store it on the singleton adapter or in the child env.
- **Cleanup on failure.** Antigravity removes its temp tree and uninstalls on
  an exception; Claude releases its refresh lock. Hermes should do both.
- **MCP cleanup.** Hermes's MCP config lives inside `run_tmp`, so it is removed
  with the temp home; no separate `--mcp-config` argv-scan cleanup is needed
  (Claude uses a separate temp JSON file and relies on that scan).
- **Validation probes.** `model_catalog_validator` calls `prepare_env()` without
  `task_id` for real model probes. Keep the copy to config/env/auth/tokens and
  symlink plugins so several probes do not each copy a tree.

**Threat model.** The temporary `HERMES_HOME`, plugin symlinks, and file modes
are configuration hygiene and session isolation, not a security boundary.
Trusted runs execute as the user with the real `HOME`; they can read or modify
user files, including anything reachable through a plugin symlink. `0700`/`0600`
protects the temp copy from other OS users, not from the agent. Untrusted and
chat runs are bounded by `--toolsets safe,bullpen` and `bullpen-only` MCP, not
by OS containment. For stronger isolation, use Hermes's `terminal` backend
(`docker`/`ssh`) or run Bullpen in a container/sandbox; do not treat the temp
home as a boundary. The default plugin symlink is a startup-cost tradeoff; copy
the plugin tree or use a read-only bind if mutation resistance is required.

```python
def prepare_env(self, workspace, bp_dir=None, task_id=None, *,
                trust_mode=None, chat=False):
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
    # HOME is intentionally left unchanged so Hermes can still discover
    # cross-agent credentials (for example ~/.codex/auth.json).

    mcp_mode = "bullpen-only" if (
        chat or trust_mode == TRUST_MODE_UNTRUSTED
    ) else "merge"
    tool_profile = "interactive" if chat else (
        "read" if trust_mode == TRUST_MODE_UNTRUSTED else "all"
    )
    self._remember_source_home(run_tmp, source_home)  # runner-owned map

    try:
        self._copy_user_state(source_home, hermes_home)
        if bp_dir:
            self._write_mcp_config(
                hermes_home, bp_dir,
                mode=mcp_mode, tool_profile=tool_profile,
            )
    except Exception:
        self._forget_source_home(run_tmp)
        shutil.rmtree(run_tmp, ignore_errors=True)
        raise

    return env, run_tmp
```

`prepare_env()` gains optional `trust_mode` and `chat` keywords. This is a small
backward-compatible extension to `AgentAdapter`; existing adapters ignore the
keywords. The worker passes the worker's trust mode, and Agent Chat passes
`trust_mode=UNTRUSTED, chat=True`. `model_catalog_validator` passes
`trust_mode=UNTRUSTED` so probes use `bullpen-only`/`read` and do not start user
MCP servers. The source-home path lives in a runner-owned in-memory map keyed by
`run_tmp`, not in the child environment.

`_copy_user_state()` copies only the files needed to authenticate and resolve a
model: `config.yaml`, `.env`, `auth.json`, `credentials.json` when present, and
the `mcp-tokens/` directory when present. For trusted workers it preserves the
user's `mcp_servers`, overlays the generated `bullpen` server, and suppresses
same-workspace Bullpen aliases (see [MCP merge semantics](#mcp-integration)).
For untrusted workers and chat it uses `bullpen-only`, so third-party MCP
servers are not configured for that run. It also ensures `bullpen` is present in
the trusted worker's `toolsets` list (appended, or `hermes-cli,bullpen` when
unset); untrusted/chat use the `--toolsets safe,bullpen` argv restriction. It
does not copy sessions, logs, caches, checkpoints, or the source checkout.
Files containing secrets are mode `0600`.

Resource directories that Hermes needs for provider plugins are symlinked into
the temp home rather than copied. This is not a read-only boundary; see the
threat model above. `skills/`, `SOUL.md`, and `MEMORY.md` are not linked because
`--ignore-rules` disables their injection. If a provider plugin cannot run from
a symlinked tree, document the explicit "use real Hermes home" opt-in.

> **REVIEW (PASS 2):** The untrusted/chat boundary still loads the plugin tree.
> Hermes plugins are executable Python and can register tools during
> initialization, so `bullpen-only` only closes MCP; it does not prevent plugin
> startup code or plugin-defined behavior. Do not link/load plugins in
> untrusted/chat by default unless a compatibility test proves they are needed
> and the threat model explicitly accepts their execution.

`finalize_env()` syncs credentials with compare-and-swap, not a whole-file copy:

- At copy time, record each source credential file's content hash, mtime, and
  size in a runner-owned snapshot.
- After the run, take a per-home lock and compare the source against the
  snapshot:
  - source unchanged -> atomically replace it with the temp version (`os.replace`
    from a same-directory temp file);
  - source changed -> keep the source (source wins), log the discarded temp
    update;
  - both changed in a structured store (`auth.json`, `credentials.json`) ->
    merge per provider key, preferring the entry with the newer
    `expires_at`/`updated_at`; if the schema is opaque, keep the source.

> **REVIEW (PASS 2):** The decision tree overlaps: “source changed” already
> covers “both changed,” so an implementation could discard the temp update
> before reaching the merge case. Define all four source/temp states relative
> to the snapshot, including temp unchanged and source missing/deleted. Also
> specify schema/version validation before provider-key merges; timestamp-only
> merging can combine fields from incompatible OAuth records.

- Treat `mcp-tokens/` per file with the same compare-and-swap; never delete a
  source token.
- Never sync `config.yaml` or `.env`.
- If a format cannot be merged safely, do not sync it in v1.
- Keep the source-home path in the runner-owned map keyed by `run_tmp`, not in
  the child environment.
- Best-effort and never raise: `workers.py` catches finalize errors, but
  `model_catalog_validator.py` does not.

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
5. Build the ephemeral discovery home with `mcp_servers: {}`, then reuse or
   auto-start the discovery backend through `server/hermes_backend.py` and
   query `GET /api/model/options`.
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

> **REVIEW (PASS 2):** Constrain `BULLPEN_HERMES_DASHBOARD_URL`. As written it
> creates an authenticated server-side fetch and token-scraping path to an
> arbitrary operator-supplied URL. Require loopback by default, reject
> redirects and credentialed URLs, pin the host across status/root/API calls,
> and require an explicit unsafe/remote opt-in with HTTPS. Never forward a
> scraped token to a different origin.

Build an ephemeral **discovery home** for `hermes serve`: copy `config.yaml`
(with `mcp_servers: {}`), `.env`, `auth.json`, `credentials.json`,
`provider_models_cache.json`, and the `cache/` catalog files; symlink `plugins/`
only if a provider plugin needs it. Set `HERMES_HOME` to that home. Never point
discovery at the live home, and never pass `-p` with the temp home. This keeps
user MCP servers, OAuth flows, and arbitrary MCP commands out of the picker
path.

When `BULLPEN_HERMES_PROFILE` is set, resolve that profile's home first and copy
from it. Do not combine `-p <profile>` with a temp `HERMES_HOME`.

**Why `hermes serve`, not `hermes dashboard`.** `serve` is the same API surface
without the browser UI. It skips the Vite/pnpm build entirely, supports
`--port 0`, and announces readiness on stdout. `dashboard --no-open` still
builds and mounts the SPA and requires token scraping, so it is the wrong tool
for a short-lived discovery process.

**Validation gate.** Confirm in Phase 3 that headless `serve` exposes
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
  -> parent creates two pipes:
       lifeline_r/w  (parent keeps w; supervisor receives r via pass_fds)
       status_r/w    (supervisor keeps w; parent keeps r)
  -> parent spawns supervisor with start_new_session=True:
       python -m server.hermes_backend_supervisor
         --lifeline-fd <lifeline_r> --status-fd <status_w>
         --max-seconds 300 -- <hermes> serve --host 127.0.0.1 --port 0
     env: HERMES_HOME=<discovery-home>
          HERMES_SERVE_HEADLESS=1
          HERMES_DASHBOARD_SESSION_TOKEN=<token>
     argv: add -p <profile> only when the discovery home is not already
           profile-scoped
  -> parent closes lifeline_r and status_w after spawn
     supervisor closes lifeline_w and status_r after spawn
  -> supervisor starts hermes serve with start_new_session=True and records
       child_pid, child_pgid = os.getpgid(child.pid)
  -> supervisor drains child stdout, forwards lines to its own stdout for logs,
     and writes one JSON line to status_fd on readiness/error:
       {"state":"ready","pid":<child_pid>,"pgid":<child_pgid>,"port":<N>}
       {"state":"error","message":"..."}
  -> parent reads status_fd with BULLPEN_HERMES_BACKEND_START_TIMEOUT
  -> parent drains supervisor stdout/stderr in background threads
  -> poll GET http://127.0.0.1:<N>/api/status until 200
  -> verify the pinned token with GET /api/model/info
        X-Hermes-Session-Token: <token>
     a 401 means token pinning is unsupported; stop and fall back
   -> mark ready; start the idle timer
```

**Process and FD layout.**

- Bullpen runs in process group A. The supervisor runs in its own session/group
  B (`start_new_session=True`). The `hermes serve` child runs in its own
  session/group C (`start_new_session=True`). Killing C cannot kill B or A;
  killing B cannot kill A.
- Only the parent holds the write end of `lifeline`; only the supervisor holds
  the read end. Only the supervisor holds the write end of `status`; only the
  parent holds the read end. `pass_fds` (POSIX) transfers the supervisor's fds;
  `close_fds` defaults stay on for everything else.
- The supervisor records the child PID and PGID before reporting ready. Bullpen
  persists both, plus the supervisor PID/PGID, so it can terminate either layer
  without guessing from a port or command line.

`HERMES_DASHBOARD_SESSION_TOKEN` is the same spawn-env pin the Hermes Desktop
app uses. Treat it as a versioned contract: always verify with
`GET /api/model/info`; if it fails, disable auto-start and fall back rather than
serving an unauthenticated catalog.

**Stop sequence.**

```text
stop requested (idle timeout, max lifetime, fetch complete, error,
                Bullpen shutdown, or explicit refresh teardown)
  -> parent closes lifeline_w (or sends SIGTERM to the supervisor)
  -> supervisor forwards SIGTERM to child group C
  -> supervisor waits up to 5s, SIGKILLs group C, reaps the child, exits
  -> if the supervisor is unresponsive, parent SIGKILLs group B then group C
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
        """Terminate the owned supervisor and child groups, then clear state."""
```

The supervisor owns the child process group and guarantees cleanup. It monitors
the lifeline fd for EOF, its own SIGTERM, and the max-lifetime deadline. On any
of those it forwards SIGTERM to group C, waits 5 seconds, sends SIGKILL, reaps
the child, and exits. It forwards child stdout/stderr to its own streams and
reports exactly one ready/error JSON line on the status fd. A failure before
readiness is reported as `{"state":"error","message":...}`; the parent stops the
groups and falls back.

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
- Ownership state lives in a machine-local runtime directory, not workspace
  cache: `BULLPEN_HERMES_RUNTIME_DIR`, else `$XDG_RUNTIME_DIR/bullpen/hermes` on
  Linux, else `$TMPDIR/bullpen-hermes-<uid>` on macOS, else
  `%LOCALAPPDATA%\Bullpen\hermes\runtime` on Windows. Create it `0700`; write
  `state-<home-hash>-<profile-hash>.json` owner-only with no token.
- The state records `supervisor_pid`, `supervisor_pgid`, `child_pid`,
  `child_pgid`, `port`, `started_at`, `boot_id` (Linux) or boot time (macOS),
  `run_id`, `home_hash`, and `profile`.
- Orphan resolution requires the current boot identity and the recorded
  `run_id` to match; never kill from PID plus command-line matching alone. If
  ownership is ambiguous, leave it and report a warning.

> **REVIEW (PASS 2):** A `run_id` stored only in the state file proves nothing
> about the live PID. Define how it is bound to and verified against the
> supervisor (for example, an argv marker plus process start time, or an
> inherited identity channel). Also resolve the multi-process contradiction:
> one state filename per home/profile cannot represent the “second process
> starts its own backend” behavior described below without overwriting the
> first owner's record. Use per-owner state files or elect a single owner.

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
  racing the same runtime state file; a second process that cannot share the
  token simply starts its own ephemeral backend. Bullpen is single-process
  today; if it is ever run multi-process, designate one process to own discovery
  or revisit token sharing.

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
| `BULLPEN_HERMES_AUTOSTART_DISCOVERY` | `0` until Phase 3 acceptance, then `1` on POSIX | Enable on-demand `hermes serve` |
| `BULLPEN_HERMES_BACKEND_IDLE_SECONDS` | `30` | Keep alive for rapid repeat requests |
| `BULLPEN_HERMES_BACKEND_MAX_SECONDS` | `300` | Hard lifetime cap enforced by the supervisor |
| `BULLPEN_HERMES_BACKEND_START_TIMEOUT` | `10` | Readiness/status budget |
| `BULLPEN_HERMES_DASHBOARD_URL` | `http://127.0.0.1:9119` | Existing backend to reuse |
| `BULLPEN_HERMES_PROFILE` | unset | Profile for discovery home selection |
| `BULLPEN_HERMES_RUNTIME_DIR` | platform runtime dir | Owner-only backend state |

Docker and Microsandbox deployments may set
`BULLPEN_HERMES_AUTOSTART_DISCOVERY=0` if they prefer manifest/cache-only
discovery; the picker still works from cache and declared provider lists. Set
`BULLPEN_HERMES_BACKEND_IDLE_SECONDS=0` to stop the backend as soon as the
request batch completes; the default 30-second grace only avoids a restart
between the options/info/auxiliary calls.

**Manifest client.**

- Use `model_catalog.url` when set, else
  `https://hermes-agent.nousresearch.com/docs/api/model-catalog.json`.
- Cache the manifest in the owner-only host runtime directory
  (`hermes-model-catalog.json`) with the TTL from `model_catalog.ttl_minutes`
  (default 20 minutes); it contains no credentials.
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
- **Credential fingerprint.** Compute a keyed digest:
  `HMAC-SHA256(cache_secret, canonical_json(input))[:16]`, where `input` contains
  only `home_hash`, `profile`, sorted provider ids, per-credential-file
  SHA-256 content hashes, configured route hostnames, manifest URL/schema
  version, and a catalog schema version. The cache secret is a per-install
  random value stored in the owner-only runtime directory, not an env var or
  workspace file. Never include raw tokens, token prefixes/lengths, env values,
  account IDs, or base URLs.
- **Cache key.** `(workspace_id, home_hash, profile, fingerprint,
  catalog_schema_version)`.
- **Payload.** Persist only public model metadata: provider id, model id,
  description, badges, and order. Never persist `authenticated`, token presence,
  account identity, base URLs, or env names; compute `authenticated` live and
  keep it in memory.
- **Storage and bounds.** Put the cache in the owner-only host runtime
  directory, not workspace cache (which may be copied, backed up, or shared).
  Keep one file per key, prune entries unused for 7 days, and cap providers,
  models per provider, and total file size.
- Cache the merged payload for 1 hour; serve stale while refreshing.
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
  -> HermesAdapter.prepare_env(trust_mode, chat)
       creates isolated HERMES_HOME + TMPDIR
       resolves the profile source home; copies config/.env/auth/credentials/tokens
       trusted: merge user mcp_servers + overlay bullpen + all profile
       untrusted/chat: bullpen-only + read/interactive profile
  -> HermesAdapter.build_argv()
       hermes chat --oneshot --query-file - --format stream-json --yolo ...
  -> SubprocessRunner
       cwd = workspace
       prompt -> stdin
       stdout JSONL -> per-run formatter -> focus view
       formatter.close() in finally
  -> parse_output()
       result -> {success, output, error, usage, failure_class, completion_reason}
  -> _run_agent dispatches retryable / non_retryable / cancelled
  -> existing _on_agent_success / _on_agent_error / cancellation path
```

### Registration and provider metadata

Server files:

- `server/agents/base.py` — optional `prepare_env(trust_mode, chat)` keywords
  and `AgentLineFormatter.feed()/close()` contract.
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
- `server/workers.py` / `server/events.py` — pass `trust_mode`/`chat` to
  `prepare_env`, call formatter `close()`, dispatch `failure_class`, and add the
  `models:hermes` handler.
- `server/manager.py` — add the label, provider auth entry, and credential check.
- `server/model_catalog_validator.py` — pass `trust_mode=UNTRUSTED` to probes and
  add Hermes candidates from the catalog service when validation is available.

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

- Pin the installer artifact and the Hermes version; do not pipe an unpinned
  network script into `bash`:

  ```dockerfile
  ARG HERMES_VERSION=0.19.0
  ARG HERMES_INSTALLER_URL=https://hermes-agent.nousresearch.com/install.sh
  ARG HERMES_INSTALLER_SHA256=<pinned-sha256>

  RUN curl -fsSLo /tmp/hermes-install.sh "$HERMES_INSTALLER_URL" \
      && echo "$HERMES_INSTALLER_SHA256  /tmp/hermes-install.sh" | sha256sum -c - \
      && bash /tmp/hermes-install.sh --non-interactive --skip-browser --skip-computer-use \
      && test "$(hermes --version | awk '{print $2}')" = "$HERMES_VERSION"
  ```

- If the installer cannot select an exact version, clone the Hermes source at a
  pinned tag or commit (`HERMES_GIT_REF`) and run its documented setup instead.
  Verify the checked-out ref and assert `hermes --version` matches
  `HERMES_VERSION`; fail the build on drift. "Record the resulting version"
  alone is not reproducible.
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

- Install Hermes in the base snapshot from the same pinned artifact/ref and
  version assertion as the Dockerfile; do not use an unpinned installer.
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

1. Add `server/agents/hermes_adapter.py` with discovery, argv, trust/chat MCP
   selection, env isolation, streaming formatter, and output parsing.
2. Extend `AgentAdapter` with optional `prepare_env(trust_mode, chat)` keywords
   and the `AgentLineFormatter.feed()/close()` contract.
3. Add PyYAML and the `hermes_mcp_config()` / `merge_hermes_mcp_config()`
   helpers to `server/agents/mcp_config.py`.
4. Register `"hermes"` in `server/agents/__init__.py`.
5. Add `"hermes"` to `VALID_AGENTS` and `VALID_WORKER_COLOR_KEYS`.
6. Add the backend default color.
7. Implement `failure_class` parsing and worker/chat dispatch.
8. Add usage extraction.
9. Add CAS credential sync and the runner-owned source-home map.

### Phase 2 — Core catalog and picker (cache/manifest)

1. Add `server/hermes_models.py` with cache, manifest, and probe tiers. No
   supervised backend in this phase.
2. Add the `models:hermes` Socket.IO handler and `models:hermes:listed` /
   `models:hermes:error` events in `server/events.py`.
3. Add owner-only runtime cache files with TTL, stale-while-revalidate, keyed
   fingerprint, bounded cardinality, and no auth-derived fields.
4. Add the provider/model picker, refresh action, and color row to
   `WorkerConfigModal.js`, `LiveAgentChatTab.js`, `static/app.js`, and
   `static/utils.js`.
5. Add unit fixtures for the provider cache, manifest, and picker payload.
6. Feed `server/model_catalog_validator.py` from the catalog service.
7. Verify core execution parity works with auto-start disabled.

### Phase 3 — Enhanced discovery backend

1. Add `server/hermes_backend.py` and `server/hermes_backend_supervisor.py` for
   on-demand `hermes serve`, FD/status pipes, process groups, token pinning,
   idle/max-lifetime stop, runtime state, and boot-identity orphan handling.
2. Build the ephemeral discovery home (`mcp_servers: {}`) and query
   `/api/model/options`; verify payload parity and no MCP spawning.
3. Add supervisor/backend fixtures and lifecycle tests.
4. Keep `BULLPEN_HERMES_AUTOSTART_DISCOVERY=0` until the Phase 3 acceptance gate,
   then enable by default on POSIX.
5. Record the compatibility matrix results and gate the flag on them.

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

> **REVIEW (PASS 2):** Items 1–3 cannot be deferred to Phase 6: Phase 1 already
> claims structured failure dispatch, trust hardening, isolated state, and
> corresponding v1 safety guarantees. Move those items and their tests into
> Phase 1, leaving Phase 6 for additional hardening, or weaken the earlier phase
> acceptance criteria. The current plan can otherwise ship v1 before its own
> required controls exist.

## Compatibility and prerequisites

The Hermes surfaces used here are external contracts and must be version-gated.
This matrix is a Phase 3 go/no-go gate; fill in exact tested versions before
implementation and update it when Hermes changes.

| Surface | Provisional minimum | Verification | Fallback |
|---------|---------------------|--------------|----------|
| `hermes serve`, `--port 0`, `HERMES_BACKEND_READY` | 0.19.0 | `hermes serve --help` and smoke test | cache/manifest |
| `HERMES_DASHBOARD_SESSION_TOKEN` pin + `/api/model/options` | 0.19.0 | pinned token + `/api/model/info` | cache/manifest |
| `stream-json` event schema | 0.19.0 | fixtures from a live one-shot run | provider setup error |
| Exit codes `75`/`130`/`1` | 0.19.0 | integration test | text classifier |
| `provider_models_cache.json` shape | 0.19.0 | fixture | manifest/config |
| `--yolo`, `--toolsets safe,bullpen` | 0.19.0 | `hermes chat --help` + capability test | `approvals.mode: off` / bullpen-only |
| Installer/ref | pinned artifact | checksum + version assertion | build failure |

> **REVIEW (PASS 2):** Split the `--yolo` and `--toolsets` rows and fail
> closed. `approvals.mode: off` is a valid fallback for missing `--yolo`, but
> `bullpen-only` restricts only MCP and is not a fallback for missing/ignored
> `--toolsets`; Hermes' default CLI toolset includes file and terminal tools.
> If the restricted toolset cannot be positively verified, untrusted workers
> and Agent Chat must refuse to start. These execution capabilities are a Phase
> 1 gate, not a Phase 3 discovery gate.

- Add `BULLPEN_HERMES_MIN_VERSION` (provisional `0.19.0`) and
  `BULLPEN_HERMES_MAX_TESTED_VERSION` (set after Phase 3).
- Startup fails with setup guidance below the minimum. Above the max tested,
  warn and continue in cache/manifest mode unless the operator opts in.
- Each row needs a test or a documented manual check before Phase 3 closes.
- If a surface is absent, use the listed fallback; do not silently assume it.

The version numbers are provisional until the Phase 3 gate records the exact
tested build. Do not treat any row as a stable contract before that gate.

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
- trusted `prepare_env()` merges MCP and uses the `all` Bullpen profile;
  untrusted uses `bullpen-only` + `read`; chat uses `bullpen-only` +
  `interactive`,
- user `mcp_servers` entries survive for trusted runs with their `enabled`,
  `tools`, `headers`, `env`, `trust`, and timeout settings intact; untrusted and
  chat drop third-party servers,
- the generated `bullpen` entry overlays an existing `mcp_servers.bullpen` and
  wins; it is enabled and trusted, while user servers keep their own trust
  settings, and the source config is unchanged,
- a Bullpen-like alias for the same `--bp-dir` is suppressed for the run, while
  one for a different workspace (or a non-Bullpen server with a similar name) is
  preserved,
- malformed `mcp_servers` falls back to the generated entry with a warning,
- preserved user servers without `connect_timeout` get the bounded worker
  default; unauthenticated OAuth servers are skipped rather than blocking,
- `mcp-tokens/` is copied and changed token files are synced back per file,
- `BULLPEN_HERMES_MCP_MODE=bullpen-only` drops user servers when configured,
- capability test: with a dummy user MCP server configured, untrusted/chat
  cannot call its tools (toolsets + `bullpen-only`); trusted can,
- `plugins/` is symlinked and skills/SOUL/memory are not copied,
- the source-home path is held in the runner-owned map keyed by `run_tmp` and is
  absent from the child env,
- credential sync uses compare-and-swap: source unchanged -> atomic replace;
  source changed -> source wins; both changed -> schema-aware merge or keep
  source; no whole-file clobber,
- a partial copy failure removes the temp tree, forgets the source map, and
  releases the lock,
- `model_catalog_validator` calls `prepare_env()` with `task_id=None` and
  `trust_mode=UNTRUSTED`, so probes are `bullpen-only`/`read` and do not start
  user MCP servers,
- `finalize_env()` is idempotent, best-effort, and never raises,
- `AgentLineFormatter.close()` flushes pending text before tool events and on
  EOF; ordering, malformed JSON, missing `result`, timeout, cancellation, and
  formatter exceptions are covered,
- `format_stream_line()` for `system`, `text`, `tool_use`, `tool_result`,
  `result`, unknown events, and non-JSON lines,
- delta buffering across multiple `text` events and flush at `result`,
- `parse_output()` for success, `exit_code: 1`, `exit_code: 75`,
  `exit_code: 130`, `error`, missing `result`, `replay_gap`, and non-JSON crash
  output,
- `failure_class` drives worker behavior: `75` retries, `1` does not, `130`
  cancels, and Agent Chat never retries,
- usage extraction from `result.tokens`, including cache read and cache write,
- concurrent runs do not share formatter state.

Catalog service tests (`tests/test_hermes_models.py`):

- parse a representative `provider_models_cache.json` row (`fp`, `at`,
  `models`, `fallback`),
- parse the curated manifest, including `version`, `default`, `recommended`,
  and `description`,
- build a discovery home with `mcp_servers: {}` and preserved model/provider/auth
  settings; verify `/api/model/options` is identical with and without user MCP
  servers configured and that no MCP process is spawned,
- source precedence: fast response A then C/D; refresh authority B > C > D;
  field-level B > C > A > D,
- reuse of a running dashboard via SPA token scrape; a headless serve on the
  default port is left alone,
- auto-start uses `--port 0`, parses `HERMES_BACKEND_READY` (and the legacy
  `HERMES_DASHBOARD_READY`), and verifies the pinned token with
  `GET /api/model/info`,
- supervisor passes the lifeline fd, writes one ready/error JSON line on the
  status fd, and records supervisor/child PID and PGID,
- idle stop, max-lifetime stop, explicit stop, and error-path stop all remove
  the process and the runtime state file,
- runtime state is `0700`, outside workspace cache; orphan kill requires a
  matching boot identity and `run_id`, not PID alone,
- the supervisor kills the child when the parent lifeline closes (simulated
  parent death),
- `BULLPEN_HERMES_AUTOSTART_DISCOVERY=0` disables start; the default is off
  until the Phase 3 acceptance gate,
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
- credential fingerprint is keyed, deterministic, non-reversible, and contains
  no raw tokens, env values, account IDs, or base URLs,
- the serialized cache contains only public model metadata and no
  authentication-derived fields; cache cardinality is bounded and old entries
  are pruned,
- the installed version below the compatibility minimum fails setup; above the
  max tested warns and falls back unless opted in,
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
   `auth.json`, and `mcp-tokens/`. The isolated run copies only
   config/env/auth/credentials/MCP tokens (mode `0600`) into a `0700` temp home
   and deletes it after the run. Trusted runs preserve user MCP servers and
   overlay `bullpen`; untrusted/chat use `bullpen-only`. Credential sync uses
   atomic compare-and-swap per file, not a whole-file copy. `HOME` stays real so
   cross-agent credentials resolve; the temp home is configuration hygiene, not
   containment.
2. **Approvals.** Always pass `--yolo`; a non-interactive run cannot answer a
   prompt. Trust is enforced with `--toolsets safe,bullpen` for untrusted/chat
   and `bullpen-only` MCP when a closed surface is required. `--yolo` removes
   prompts only; it does not grant tools or capabilities.
3. **Rule injection.** `--ignore-rules` prevents workspace `AGENTS.md`,
   `SOUL.md`, `.cursorrules`, memory, and skills from silently changing worker
   behavior. Prompt content remains Bullpen-controlled.
4. **MCP scope.** Tool profiles limit which Bullpen tools Hermes can see:
   untrusted workers use `read` (no ticket mutation), chat uses `interactive`
   (ticket/value writes allowed), and trusted workers use `all`. Preserved user
   MCP servers add their own tools only in trusted/merge mode; untrusted/chat
   are `bullpen-only`.
5. **Secret leakage in logs.** Hermes diagnostics go to stderr; never echo
   `.env` values or auth tokens in focus output, errors, or tickets.
6. **Supply chain.** Pin a verified installer artifact/checksum or a git
   tag/commit, assert `hermes --version`, and fail the build on drift. Do not
   pipe an unpinned installer into `bash`, and do not run `hermes update` at
   container start.
7. **Isolation.** The temp `HERMES_HOME` is configuration hygiene, not a
   sandbox. Trusted runs keep the real `HOME` and user authority; plugin
   symlinks are writable. Use the Hermes `terminal` backend (`docker`/`ssh`) or
   a container for stronger isolation. Untrusted/chat rely on toolsets and
   `bullpen-only` MCP, not OS containment.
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
   **Default:** extend `prepare_env()` with optional `trust_mode`/`chat`
   keywords and use a per-run `HERMES_HOME` under the run temp dir. Resolve the
   profile-aware source home; copy `config.yaml`, `.env`, `auth.json`,
   `credentials.json`, and (for trusted merges) `mcp-tokens/` when present; keep
   `HOME` unchanged so cross-agent credentials still resolve. Trusted workers
   preserve the user's `mcp_servers`, overlay the generated `bullpen` entry,
   suppress same-workspace Bullpen aliases, and use the `all` profile.
   Untrusted workers and chat use `bullpen-only` with `read`/`interactive`
   profiles respectively. Symlink `plugins/` (configuration hygiene, not a
   sandbox) and skip skills/SOUL/memory (disabled by `--ignore-rules`); enforce
   `0700` directories and `0600` files. Keep the source-home path in a
   runner-owned map keyed by `run_tmp`, not the child env. Sync auth and changed
   MCP tokens with atomic compare-and-swap per file (source wins if it changed;
   schema-aware merge for structured stores; do not sync opaque formats in v1).
   Remove the temp tree, forget the map entry, and release locks on any failure.
   If a plugin-based provider cannot run from the symlink, require an explicit
   "use real Hermes home" opt-in rather than silently losing providers.

2. **Non-interactive approvals.**
   Problem: a non-interactive subprocess cannot answer an approval prompt, so
   omitting the bypass would let tools be refused or stall.
   **Default:** always pass `--yolo` for worker and chat runs, matching Claude
   (`--dangerously-skip-permissions` always), Codex (`approval_policy="never"`
   always), and OpenCode's default-allow policy. If a build lacks `--yolo`,
   write `approvals.mode: off` into the temp config; if neither works, fail
   setup. Enforce trust with `--toolsets safe,bullpen` for untrusted/chat;
   untrusted workers additionally use `bullpen-only` + `read`, while chat uses
   `bullpen-only` + `interactive` (ticket writes allowed, no filesystem/shell).
   Trusted workers keep their toolsets with `bullpen` appended. Never allocate
   a PTY for approvals. Add a regression test proving no trust mode waits on an
   approval prompt.

3. **Model catalog source of truth.**
   Problem: the CLI has no non-interactive `models list`; discovery must use the
   backend API and local caches without requiring the user to start a service.
   **Default:** implement the layered catalog (A cache, B auto-started headless
   backend or an existing dashboard, C manifest, D probe). Fast response is A
   then C/D; refresh authority is B > C > D; field conflicts resolve B > C > A >
   D. Discovery uses an ephemeral home with `mcp_servers: {}` and never starts
   user MCP servers. Never return an empty picker: fall back to
   declared/curated lists and surface `partial`/`stale`. Do not reimplement
   Hermes' provider-specific Python fetchers; read its caches and documented
   API.

4. **Per-run streaming formatter.**
   Problem: Hermes emits `text` deltas, Bullpen's formatter is line-oriented,
   and adapters are process-wide singletons.
   **Default:** add `make_line_formatter()` returning a per-run
   `AgentLineFormatter` with `feed()` and idempotent, non-raising `close()`.
   `workers.py`/`events.py` call `close()` in `finally` after stdout drains.
   The Hermes formatter buffers `text` deltas to line or 2 KB boundaries, flushes
   pending text before `tool_use`/`tool_result`/unknown events and on
   EOF/cancel/timeout, and emits the final fragment from `close()` when no
   `result` arrives. Existing adapters keep current behavior with a no-op
   `close()`.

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
   real config. Merge is used for trusted workers; untrusted/chat use
   `bullpen-only` automatically through `prepare_env(trust_mode, chat)`.
   `BULLPEN_HERMES_MCP_MODE` remains an explicit deployment override.

7. **Discovery backend lifecycle and token pinning.**
   Problem: the API only exists while `hermes dashboard` / `hermes serve` is
   running. Headless `serve` returns 404 at `/`, so the SPA token scrape cannot
   authenticate it; starting `dashboard` builds the UI; and a naive spawn can
   leave a stray process.
   **Default:** reuse a running backend when possible (a dashboard via its SPA
   token; a headless serve only when a token is already known). Otherwise
   auto-start `hermes serve --host 127.0.0.1 --port 0` against an ephemeral
   discovery home with `mcp_servers: {}`, under a supervisor with
   `HERMES_DASHBOARD_SESSION_TOKEN` pinned and `HERMES_SERVE_HEADLESS=1`. Parent
   and supervisor exchange a lifeline pipe and a status pipe; the supervisor
   starts the child in its own process group, reports `{pid, pgid, port}` on the
   status pipe, and enforces parent death plus a 300-second max lifetime. Keep
   the backend for a 30-second idle grace, then stop the supervisor/child groups
   (5-second grace, then SIGKILL). Ownership state lives `0700` in a
   machine-local runtime directory with `boot_id` + `run_id`; orphan kills
   require both to match, never PID alone. Auto-start defaults off until the
   Phase 3 acceptance gate and is POSIX-only in v1; Windows falls back to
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

9. **Catalog freshness, partial failure, cache, and fingerprint.**
   **Default:** serve stale-while-revalidate, expose `source` and `stale`, and
   make the Refresh action bypass the Bullpen cache. Respect
   `model_catalog.ttl_minutes` (default 20 for the manifest, one hour for
   provider caches). A failing provider contributes its declared/curated list
   with `status: "partial"`; never block the modal or return an empty list. Key
   the cache with a keyed, non-reversible fingerprint (no raw tokens/env
   values), persist only public model metadata (no `authenticated`/account
   data), store it in the owner-only runtime dir, and bound/prune entries.

10. **MCP overlay and tool profiles.**
    **Default:** generate `mcp_servers.bullpen` with `hermes_mcp_config()` and
    `tools.include` from the Bullpen profile. Trusted workers merge user servers
    and use the worker profile; untrusted workers use `bullpen-only` + `read`;
    chat uses `bullpen-only` + `interactive`. Verify `mcp_bullpen_*` names in a
    real run; user servers keep their own filters and settings. Test read,
    ticket-write, and interactive profiles.

11. **Usage accounting.**
    **Default:** use `result.tokens` for main-loop usage. Test `--usage-file`
    with `chat --oneshot`; if supported, read `total_including_auxiliary` for
    billing. Map `input`, `output`, `cache_read`, and `total`; leave
    `cache_write` out unless a canonical Bullpen field is added. Document that
    auxiliary calls are excluded from the stream result.

12. **Failure classification and retry mapping.**
    **Default:** `parse_output()` returns `failure_class`: `0` success, `75`
    retryable, `130` cancelled, `1`/`78`/other non-zero non-retryable. The worker
    consumes it: retryable allows `_on_agent_error`, non-retryable sets
    `non_retryable=True` + zero retries, cancelled uses the cancellation path.
    Agent Chat never retries and surfaces cancellation distinctly. Treat
    `replay_gap` as a warning. Keep the text classifier as a fallback.

13. **Session and state lifecycle.**
    **Default:** keep `state.db`, logs, checkpoints, and caches inside the
    ephemeral `HERMES_HOME` and delete it after the run. Keep `--source tool` so
    runs do not appear in user session lists. Do not prune the user's real
    store. Document that mounting a real home changes this behavior.

14. **Installer footprint and reproducibility.**
    **Default:** install at image build time from a pinned installer
    artifact/checksum or a pinned git tag/commit, with `--non-interactive
    --skip-browser --skip-computer-use`, `HOME`/`HERMES_HOME` set, and a
    `hermes --version` assertion that fails the build on drift. Never run
    `hermes update` at container start. If the size is unacceptable for the
    default image, ship an opt-in `bullpen:hermes` variant rather than bloating
    every deployment.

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
    **Default:** per-run homes, a per-home CAS lock for auth/token sync-back,
    and bounded catalog probes. Test at least four concurrent Hermes workers and
    one concurrent catalog refresh.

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
    **Default:** only trusted runs preserve user servers; copy `mcp-tokens/` for
    them, apply a bounded `connect_timeout` to entries that do not set one, skip
    unauthenticated OAuth servers instead of launching a browser, and
    log/continue on connection failure. Untrusted/chat are `bullpen-only` by
    default.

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

### Core execution parity (v1)

- A Hermes worker runs a real ticket end to end in local, Docker, and
  Microsandbox deployments.
- The model picker works from `provider_models_cache.json`, the curated
  manifest, and free text without starting a backend; it is never empty.
- Focus view shows live tool activity and a clean final answer.
- Token usage appears in ticket stats.
- Bullpen MCP tools are available and correctly filtered by tool profile.
- Trusted workers preserve user-configured MCP servers; untrusted/chat use
  `bullpen-only`, and untrusted workers cannot write tickets or files.
- No Hermes run waits on an approval prompt; trust is enforced by
  `--toolsets`/MCP scope.
- Credential sync cannot clobber a newer source file; opaque formats are not
  synced.
- Users can install and authenticate Hermes independently, with clear setup
  errors when they have not.
- No Hermes secret appears in Bullpen tickets, logs, or workspace config.

### Enhanced catalog discovery (flagged)

- Discovery works without the user starting a dashboard: Bullpen auto-starts a
  headless backend against a discovery home with `mcp_servers: {}`.
- Opening the picker never spawns a user MCP server, launches OAuth, or contacts
  an unrelated service; the catalog payload matches a run with MCP disabled.
- No auto-started backend process is left after the idle/max lifetime, Bullpen
  shutdown, or a Bullpen crash; orphan cleanup survives reboot.
- The richer picker matches or exceeds OpenCode's catalog UX, including
  metadata, default selection, stale/partial provenance, and refresh.
- The compatibility matrix passes; auto-start stays off until this milestone is
  accepted.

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

## Review issues

Status marks reflect the current revision. First-pass items #1–#10 are
addressed; #11–#12 and second-pass items #13–#22 remain open and are flagged at
the top of the document.

1. **Separate the core adapter from enhanced discovery.** The execution
   adapter is a bounded provider-parity change; the auto-started discovery
   backend is a new supervised subsystem. Give them separate milestones,
   feature flags, failure budgets, and acceptance criteria. A cache/manifest
   picker should remain a supported degraded mode, not merely an error path.
   **Status: addressed.** Delivery is split into core execution parity and
   enhanced catalog discovery, with `BULLPEN_HERMES_AUTOSTART_DISCOVERY` and
   separate success criteria.

2. **Define catalog consistency rules.** Specify fast-path versus authoritative
   sources, refresh behavior, per-field merge precedence, default selection,
   deletion/tombstone behavior, and credential-fingerprint construction. The
   current “priority order” conflicts with the later merge description.
   **Status: addressed.** Fast response order, refresh authority, field-level
   precedence, deletion behavior, default selection, and fingerprint rules are
   specified.

3. **Prevent model discovery from starting user MCP servers.** Discovery must
   use a generated config with MCP disabled. Merely opening a picker cannot be
   allowed to spawn arbitrary commands, initiate OAuth, or contact unrelated
   services from the user's Hermes configuration.
   **Status: addressed.** Discovery uses an ephemeral home with
   `mcp_servers: {}`; payload parity and no-MCP-spawn are test requirements.

4. **Close the trust-profile gap.** Bind untrusted workers and Agent Chat to a
   specific read-only Bullpen MCP profile, or stop calling them read-only.
   Decide whether preserved third-party MCP servers are permitted in those
   modes; `--toolsets` should not be the only asserted boundary without a
   verified Hermes capability test.
   **Status: addressed.** Untrusted workers use `bullpen-only` + `read`; chat
   uses `bullpen-only` + `interactive` and is described as no filesystem/shell
   execution, not read-only. `prepare_env(trust_mode, chat)` selects the config;
   `--toolsets` is defense in depth.

5. **Document the real isolation boundary.** A temporary `HERMES_HOME`, plugin
   symlinks, and file modes provide configuration hygiene, not containment.
   Trusted Hermes workers retain the user's `HOME` and terminal/file tools and
   can read or modify user data. State this explicitly and rely on the existing
   worker sandbox when stronger isolation is required.
   **Status: addressed.** An explicit threat model says the temp home is
   configuration hygiene, not a sandbox, and points at the terminal
   backend/container for stronger isolation.

6. **Complete the backend supervisor design.** Define inherited pipe/FD
   handling, supervisor and child process groups, readiness/error forwarding,
   shutdown races, state-file locking, and PID reuse protection. Store
   machine-local ownership state in a protected runtime directory rather than
   workspace cache. Do not implement orphan killing from PID plus command-line
   matching alone.
   **Status: addressed.** Lifeline/status pipe ownership, supervisor/child
   process groups, readiness JSON, shutdown order, `0700` runtime state,
   `boot_id` + `run_id` checks, and no PID-only orphan kill are specified.

7. **Make failure classification structured end to end.** The existing worker
   path does not consume `completion_reason` when deciding retries. Extend the
   result/worker contract so `75` is retryable, `1` is non-retryable, and `130`
   is cancellation, with equivalent Agent Chat behavior and tests.
   **Status: addressed.** `parse_output()` returns `failure_class`; workers and
   chat dispatch retryable/non-retryable/cancelled with tests.

8. **Specify safe credential synchronization.** Whole-file copy-back under a
   lock can lose concurrent refreshes. Use atomic, schema-aware merging with a
   version check, or omit sync-back initially. Keep runner bookkeeping such as
   the source-home path out of the child environment where possible.
   **Status: addressed.** Atomic compare-and-swap per file, schema-aware merge
   or source-wins, no sync for opaque formats, and a runner-owned map instead of
   a child env path are specified.

9. **Finish the streaming lifecycle contract.** A stateful formatter needs an
   explicit EOF/finalize hook and ordering rules that flush text before tool or
   pass-through events. Test malformed JSON, missing terminal results,
   cancellation, timeout, and formatter exceptions as well as the happy path.
   **Status: addressed.** `AgentLineFormatter.feed()/close()`, flush-before-tool
   ordering, idempotent non-raising close, and the full failure matrix are
   specified.

10. **Pin deployment inputs.** Replace the unpinned `curl | bash` image build
    with a fixed Hermes version and verified installer artifact/checksum. Record
    the supported CLI and stream-schema range and fail clearly outside it.
    **Status: addressed.** The Dockerfile uses a pinned installer checksum or
    pinned git ref plus a `hermes --version` assertion that fails on drift.

11. **Turn external claims into versioned prerequisites.** The proposal relies
    on recent backend sentinels, token-pinning, exit codes, cache formats, and
    endpoint behavior. Pin each claim to the minimum tested Hermes version (or
    commit), add a compatibility matrix, and make the discovery milestone spikes explicit
    go/no-go gates before treating these surfaces as stable contracts.
    **Status: open.** A compatibility matrix and Phase 3 go/no-go gate are added;
    the exact min/max tested versions still must be recorded by that gate.

12. **Reduce duplication after decisions are made.** The same defaults appear
    in the recommendation, detailed design, implementation plan, testing,
    security section, and Open issues. Once blockers are resolved, designate
    one normative section and link to it elsewhere so later edits cannot create
    contradictory requirements.
    **Status: open.** Open issues is now designated normative; editorial
    consolidation of repeated defaults remains.

### Second review pass

13. **Define a truthful empty-catalog state.** “Only authenticated providers
    appear” conflicts with “the picker is never empty” for a fresh, offline, or
    unauthenticated installation. Specify whether curated providers appear
    disabled with setup guidance, whether free text alone satisfies the
    criterion, and what `status`/`error` the UI receives.
    **Status: open.**

14. **Make MCP-mode overrides tightening-only.** An environment override must
    not silently change an untrusted/chat run from `bullpen-only` to `merge`.
    Define precedence and either prohibit relaxation or require an explicitly
    unsafe, separately named opt-in.
    **Status: open.**

15. **Define formatter output ownership.** Give `feed()` and `close()` explicit
    return types (or an emission callback) and require callers to append and
    emit close-time fragments through worker and chat output paths. Idempotence
    alone does not prevent buffered output loss.
    **Status: open.**

16. **Fix the `prepare_env()` extension contract.** Existing adapter overrides
    do not accept `trust_mode`/`chat`, so shared keyword calls raise `TypeError`.
    Update every implementation and extension contract, branch for Hermes, or
    introduce a run-context object.
    **Status: open.**

17. **Exclude plugins from restricted runs by default.** Plugin initialization
    executes code and can register tools independently of MCP. Do not link/load
    the user's plugin tree for untrusted workers or chat unless the required
    plugin and its security implications are explicitly validated.
    **Status: open.**

18. **Make credential CAS a complete decision table.** Distinguish source-only,
    temp-only, both-changed, unchanged, missing, and deleted cases relative to
    the snapshot. Validate store schema/version before provider-key merging;
    otherwise keep the newer source without attempting a structural merge.
    **Status: open.**

19. **Constrain existing-dashboard reuse.** Restrict the dashboard URL to
    loopback by default, reject redirects and embedded credentials, pin the
    origin across all calls, and never forward a scraped token cross-origin.
    Remote HTTPS reuse should require an explicit opt-in.
    **Status: open.**

20. **Bind runtime ownership to the live process.** A `run_id` stored only in a
    state file cannot authenticate a PID. Specify a verifiable process identity
    and creation time, and use per-owner state files or single-owner election so
    multiple Bullpen processes cannot overwrite one home/profile record.
    **Status: open.**

21. **Fail closed when restricted toolsets are unavailable.** Separate `--yolo`
    compatibility from `--toolsets`. `approvals.mode: off` can replace the
    former; `bullpen-only` cannot replace the latter because built-in file and
    terminal tools remain. Untrusted/chat runs must refuse to start unless the
    restricted capability is positively verified.
    **Status: open.**

22. **Align gates with the implementation phases.** Execution-version checks,
    failure classification, trust hardening, and session cleanup are Phase 1
    requirements, not Phase 3/6 follow-ups. Move their gates and tests earlier
    so “core execution parity” cannot ship before its required safety and retry
    behavior.
    **Status: open.**
