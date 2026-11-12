# Hermes 0.23.1 P0 contract spike

Date: 2026-11-12

## Decision

**Proceed to implementation planning with one required spec correction:** use a
short-lived Hermes named profile with `gateway.standalone: true` under the
selected Hermes root, not a fresh standalone `HERMES_HOME` for every run.

Named profiles are Hermes' supported isolation unit. They share the installed
machine runtime, while keeping configuration, sessions, logs, MCP discovery,
and gateway state profile-scoped. This is both smaller and more reliable than
teaching Bullpen to copy or link Hermes' private runtime layout.

The adapter should remain a single execution path:

1. Resolve the operator-selected Hermes root.
2. Create a uniquely named directory under `<root>/profiles/` containing the
   generated config and `0700` permissions.
3. Set `gateway.standalone: true` and a short
   `gateway.unmanaged_idle_exit_seconds` in that profile's config.
4. Invoke `hermes --profile <name> chat ...` with the root as `HERMES_HOME`.
5. Wait for the one-shot child and profile gateway to retire, then remove only
   that named profile. Cleanup should tolerate a late `state.db` recreation and
   retry once after the gateway has exited.

No runtime symlinks, copied dependency trees, gateway supervisor, or credential
write-back are justified by this spike.

## Tested artifact

- Version: `Hermes Agent v0.23.1 (2026.9.24) · stable · local 3b4215785882`
- Provider: local LM Studio at `127.0.0.1:1234`
- Model: `qwen/qwen3.8-27b`
- Bullpen MCP: local server at `127.0.0.1:5050`
- Harness: `run_probe.py` in this directory; the final named-profile checks
  reused its config, execution, redaction, stream-summary, and gateway probes

All recorded streams are redacted. Source credential files were hashed before
and after the runs; none changed. No credential values were printed or written
to the repository.

## Gate results

| Gate | Result | Evidence and consequence |
| --- | --- | --- |
| stdin and stream JSON | Pass | Successful runs emitted `system`, text/tool events, and one terminal `result` with token usage. |
| documented argv | Pass with narrowing | `--yolo`, `--ignore-rules`, `--max-turns`, provider, model, toolsets, workspace, and stream JSON worked. The gateway rejects `--run-budget`; Bullpen must use its existing external timeout. |
| toolsets | Pass with narrowing | `safe,bullpen` worked. `coding,bullpen` completed a real `mcp__bullpen__list_tickets` call. `hermes-cli,bullpen` produced provider `invalid_params` with the local model's oversized tool surface, so trusted workers should use `coding,bullpen`. |
| MCP names and filtering | Pass | Hermes exposed `mcp__bullpen__<tool>`. Its cache contained exactly 17 trusted, 8 read-only, and 15 chat tools from the generated include lists. |
| fresh standalone home | Fail | A cold home materialized about 638 MB. Sharing only `installs/` and `cache/uv` still materialized about 469 MB per run and modified the shared runtime. With lazy repair disabled, startup failed because no dependency environment was committed. |
| named profile | Pass | A cold standalone named profile completed in 17.5 seconds and occupied about 9.5 MB, with no dependency bootstrap. A separate MCP run completed real Bullpen tool use. |
| concurrent isolation | Pass | Two new standalone named profiles completed concurrently (31.3 and 34.0 seconds), each with its own terminal result and about 10.3 MB of state. |
| gateway retirement | Pass with required setting | With `gateway.standalone: true` and a three-second unmanaged idle exit, each profile gateway was alive immediately after its run, gone after six seconds, and deletion stayed deleted. Plain named profiles instead started the default multiplexer, which used the root's 600-second idle setting and retained deleted-profile files. |
| cancellation | Pass | SIGINT produced process exit 130 and a terminal stream `result` with `exit_code: 130`; no gateway remained. |
| provider failure | Pass with timeout requirement | A provider `invalid_params` response produced a nonzero terminal result. An unreachable local endpoint emitted `system` only and remained pending until the 120-second harness timeout, so Bullpen must handle a missing terminal result after its own deadline. |
| exit 75 | Not an adapter contract | Hermes maps transient provider failures to 75 only when `HERMES_KANBAN_TASK` identifies a Hermes-owned Kanban worker. Bullpen does not set that authority context. Ordinary one-shot failures are nonzero failures; the adapter need not synthesize or depend on 75. |
| credential refresh | Pass without sync | Source `.env`, `auth.json`, `credentials.json`, and `config.yaml` hashes were unchanged. Named profiles can use Hermes' root credential fallback; no compare-and-swap write-back is warranted. |

## Important observations

- A nonexistent model name was accepted by the local LM Studio configuration,
  which selected its loaded model. Missing-model tests are not portable
  provider-error tests.
- A one-shot result is not guaranteed on transport failure. The formatter must
  flush buffered text and report a bounded subprocess failure when the process
  exits or Bullpen terminates it without a `result` event.
- The generated MCP include lists are an effective capability boundary. The
  model saw no mutating Bullpen tools in the read-only profile.
- `--ignore-rules` does not prevent a standalone home from seeding bundled
  skills and runtime data. Named profiles avoid relying on that behavior for
  filesystem isolation.
- Without `gateway.standalone: true`, the default-profile multiplexer retained
  profile log handles and recreated deleted profile databases. Standalone mode
  is therefore part of the isolation contract, not a performance preference.
  Cleanup must happen after that profile gateway retires and must never
  recursively target the Hermes root or the whole `profiles/` directory.

## Fixture provenance

Files under `tests/fixtures/hermes/` are compacted from the redacted live
streams:

- successful text, trusted MCP, read-only MCP, and Agent Chat MCP;
- provider `invalid_params` and unreachable-provider/no-result shapes;
- concurrent standalone-home startup failure;
- live SIGINT/exit-130 cancellation;
- one deliberately malformed JSONL stream for parser tests.

Assistant text, tool output, timestamps, session IDs, tool-call IDs, account
data, and credentials are replaced with stable placeholders.

## Implementation-planning delta

Before Phase 1, amend the proposal in three places:

1. Replace the standalone temporary-home design with short-lived standalone
   named profiles and explicit bounded cleanup.
2. Use `coding,bullpen` for trusted workers; retain `safe,bullpen` for
   untrusted workers and Agent Chat.
3. Remove live exit 75 from the adapter acceptance contract and explicitly
   require external timeout handling for streams with no terminal result.

With those changes, no unresolved P0 risk requires additional adapter
machinery. The remaining work is ordinary implementation planning and test
design.
