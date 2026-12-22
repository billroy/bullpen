# OpenCode 2 support in Bullpen

## Decision

Users install one supported `opencode` on PATH and select OpenCode in Bullpen. Bullpen detects the installed version automatically. Keep the public provider ID `opencode`, existing worker records and subprocess adapter. No path setting, version selector or opt-in is needed.

Bullpen starts a fresh CLI run for each prompt. It does not embed OpenCode's TUI, load an OpenCode plugin or speak its HTTP API. Those three upstream breaking changes therefore do not require a Bullpen rewrite. Users who rely on V1 plugins for authentication or policy must verify replacements before switching. See the [upstream migration guide](https://github.com/anomalyco/opencode/blob/v2.6.7/services/site/src/docs/content/migrate-v1.mdx) and [Bullpen's V1 contract](opencode-contract.md).

## Implementation and validation

The adapter supports 1.x and the qualified 2.6.7 release. Each worker or chat gets an adapter instance with its own CLI descriptor. Successful version probes are shared for up to 60 seconds. Model refresh forces a new probe. Managed images remain on 1.19.6 until deployment validation is complete.

On macOS arm64 the same 572 regression tests passed before and after replacing 1.19.6 with 2.6.7. A subsequent fixture test also passed for complete and truncated V2 tool streams. Both installed binaries discovered ten OpenCode models and returned `OK` with terminal `stop` from `opencode/mimo-v2.6-flash-free` in an empty workspace.

Run the installed CLI test with the following command from the repository root. It needs permission to bind a loopback port.

```sh
BULLPEN_TEST_OPENCODE=1 python3 -m pytest -q tests/test_opencode_installed.py
```

This test passed for both versions in trusted and untrusted modes. It uses an isolated home, a loopback streaming model and Bullpen's real MCP launcher to call `list_formula_functions`. Worker and chat lifecycle tests use fake executables for deterministic assertions. Live model inference and the controlled MCP test are separate checks. Cross-platform deployment, concurrent cancellation and real model-driven ticket mutation remain rollout checks.

## Initial investigation

Local macOS arm64 checks used the installed 1.19.6 help, the existing 1.17.3 fixtures, and temporary official npm platform binaries for 2.0.0 and 2.6.7. V2 tests used separate homes and XDG directories, a loopback OpenAI-compatible streaming stub, and a dummy local stdio MCP server. The stub chose the tool call deterministically. This tests transport and parsing, leaving real model discovery of the tool, live authentication, Bullpen ticket behavior and platform coverage for acceptance testing.

| Contract | 2.0.0 | 2.6.7 |
| --- | --- | --- |
| Piped prompt, `run --standalone --format json --model mock/sample --title Bullpen` | Prompt reached mock | Prompt reached mock |
| Text only | Exit 0, text only, no terminal step | Start, text, finish with reason `stop` |
| Tool then text | Last finish was `tool-calls`, followed by text without final stop. Same echo path reported unknown tool. | Dummy MCP received `tools/call` in configured cwd. Model received echo result, then emitted text and final stop. |
| Replay tool trace through `OpenCodeAdapter.parse_output` | Failure, final reason `tool-calls` | Success, 22 input and 6 output tokens across two steps |
| Invalid model | Exit 1, `error.type=provider.no-route`, `error.message=Model unavailable: missing/no` | Same |
| `models --standalone` | Empty in this setup despite runnable mock | Listed `mock/sample` and slash-delimited IDs |
| Positional provider or `--refresh` on models | Both rejected independently | Both rejected independently |

A successful exit and some text cannot distinguish a completed answer from partial progress. Weakening the terminal check could allow an unfinished worker to advance a ticket. If exact 2.0.0 is mandatory, require an independently tested authoritative completion and usage source, such as a version-specific session API, before enabling it. That would also require server ownership, event correlation, cancellation and cleanup. Prefer the later CLI.

## Implementation sequence

### 1. Detect the installed CLI once per executable

- Add a shared resolver beside `_find_opencode()` in `server/agents/opencode_adapter.py`. Keep existing discovery order for backward compatibility. An existing valid `BULLPEN_OPENCODE_PATH` override wins, otherwise use the Bullpen process's PATH and then common install locations. Surface a diagnostic if an invalid override falls through. Keep the absolute launch path so npm shims work.
- Run the resolved executable with `--version`, closed stdin, captured output, a short timeout and no shell. Require success and parse a complete version line, accepting both observed formats, `1.19.6` and `opencode v2.6.7`. Use an immutable descriptor containing the launch path, version and capabilities. Share it across availability checks, worker and chat setup, and `server/opencode_models.py`. Pass it through each run so parsing and trust flags stay consistent even if a later call detects an upgrade.
- Keep V1 behavior for 1.x. Use 2.6.7 as the first qualified V2 build. Reject 2.0.0 with a specific missing-completion explanation. Qualify additional V2 versions with the contract suite before expanding support. Two samples do not establish the earliest compatible release. For unknown versions, probe errors or timeouts, report the path, detected version if available and supported releases before dispatch. Never guess V1 or retry a prompt under another command.
- Resolve the path before each new run or catalog lookup. Cache successful probes by launch path, real target and file identity (device, inode, size and nanosecond modification time). Bound cache lifetime for unchanged wrapper scripts whose underlying binary can change. Coalesce concurrent probes. Re-probe on model refresh and invalidate catalog entries on version or executable change. Do not cache failures indefinitely.
- Report the detected version and path in diagnostics. Return discovery failures through existing provider-unavailable and model-catalog error flows. Ensure a failed preflight releases any reserved worker slot.

### 2. Preserve the run contract

- Keep V1 argv. Add `--standalone` to V2 run and catalog commands to request a private server. Preserve stdin with EOF, workspace cwd, explicit model and title, per-run temporary directory, Python launcher and `OPENCODE_CONFIG`. A shared service could outlive the temporary launcher or reuse another workspace's environment. Verify child process cleanup on cancel, timeout and crash before deleting temporary files.
- Preserve the trust boundary in `server/prompt_hardening.py`. Use advertised `--auto` only for trusted non-chat V2 workers. The [2.6.7 run handler](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/cli/src/commands/handlers/run.ts) also maps the old bypass flag to auto. Keep chat and untrusted runs free of both flags. Verify explicit denies remain enforced and an approval request cannot hang a headless run.
- Keep `server/agents/mcp_config.py`'s local command, cwd and environment shape. In `server/workers.py` and `server/events.py`, tell V2 to discover the Bullpen namespace in Code Mode and use the advertised signature for `update_ticket`. Existing prompt examples give flattened names. In the probe the outer tool was `execute` and the nested call was `tools.bullpen.echo({})`. Do not assume every tool has the same spelling. Check project config collisions with the generated server of the same name.
- Reuse the existing JSONL parser and finalization rules. For V2 require structured completion even on plain diagnostic output. Keep nonzero exits, unresolved errors, missing stop, tool-only endings and empty responses as failures. In live output summarize nested calls when available at `part.state.metadata.metadata.toolCalls`, retain truncation and redact sensitive arguments. A completed outer call alone does not prove that a nested update succeeded.
- In `server/workers.py` recognize structured no-route failures as non-retryable after final parsing, including the observed message if only text survives. Preserve deferred handling for recoverable errors. Avoid matching assistant content. Confirm live and final accounting agree in `server/usage.py`. V2 supplied per-step input, output, reasoning and cache counts without a total. Keep the existing legacy input + output fallback and avoid counting cached or reasoning tokens twice.

### 3. Adapt discovery and deployment

- In `server/opencode_models.py` keep V1 provider and refresh arguments. For V2 run [models](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/cli/src/commands/handlers/models.ts) with `--standalone` only. Split IDs at the first slash, filter by exact provider locally and preserve nested IDs. Refresh bypasses Bullpen's cache and re-lists available models. It cannot promise a forced upstream models.dev refresh. Key cache entries by workspace, binary identity, version and provider filter. Distinguish an empty catalog from a command failure and retain manual model entry.
- Check `server/manager.py` and `deploy-docker.sh` assumptions about `auth.json`. Verify credentials with the detected CLI and its environment. Use the same path and environment for login, catalog and execution. Replace the fixed free-model smoke test in `deploy-sandbox.py` with a configured accessible model and check terminal JSON, not just exit code. Update Dockerfile, Sprite, sandbox, README and deployment tests together. Install one pinned CLI per managed image and verify automatic detection after installation.

## Upgrade and rollback

1. For an upgrade, drain active jobs and preserve the working package version, configuration and state. Replace the installed CLI using its package manager. Keep project configuration V1-compatible during the rollback window. Both versions can read shared configuration.
2. Refresh the model picker and verify the detected version. If the server inherited a different PATH from the user's shell, restart Bullpen from the updated environment. Smoke-test chat and a disposable worker before resuming dispatch.
3. To roll back, drain or cancel runs, reinstall the previous CLI, restore compatible configuration and state if needed, then refresh and verify detection. Reconcile partial changes before retrying any work. Never replay a prompt automatically because tools may already have made changes.

## Merge and rollout gates

- Save sanitized text, multi-step MCP, invalid-model and truncated traces per version under `tests/fixtures/opencode/`. Test with `test_agents.py`, `test_usage.py`, `test_workers.py`, `test_events.py`, `test_prompt_hardening.py` and `test_opencode_models.py`. Include PATH-only discovery with the override unset, legacy overrides, both version formats, malformed output, unsupported versions, concurrent probes, in-place upgrades and downgrades, wrapper replacement, version timeout, empty catalog, provider filtering, refresh, error recovery and missing terminal events.
- Run V1 and V2 against a disposable Bullpen server with an authenticated model. Verify live chat, trusted and untrusted workers, streamed tools, usage, model selection, an MCP read and one deferred status update through the server. Confirm exactly one board event for the intended change, no premature completion and no direct task-file writes.
- Run two isolated workspaces concurrently, cancel one mid-tool, and verify the other completes with its own MCP endpoint. Test cold-start latency, process cleanup and rollback on each supported deployment target. Change managed images to V2 only after these checks pass. Retain V1 detection for rollback.
