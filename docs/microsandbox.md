# Microsandbox deployment specification

## Objective

Provide a secure Microsandbox deployment path for Bullpen where Antigravity,
Claude, Codex, OpenCode, GitHub CLI, and project commands run inside a microVM,
with only the intended host paths mounted.

Microsandbox should become the preferred secure local deployment path.
`deploy-docker.sh` remains the behavior model for prompts, defaults, workspace
mounting, health checks, and success output. It is **not** the credential
model. Provider credentials must be created inside the sandbox by running the
provider's native setup flow as the sandbox user. The implementation must not
install heavyweight CLIs during every deploy.

This document describes running the whole Bullpen application in one
Microsandbox. It is not the isolation layout for a Pi worker. Pi uses a fresh
per-run microVM whose sole host mount is the active project; see
[pi-worker.md](pi-worker.md) and [pi-security.md](pi-security.md). In
particular, the Pi runner must not reuse this deployment's `/app`, `/workspace`,
or persistent `/home/bullpen` mount set.

## Architecture

Use a two-phase flow behind one command-line entrypoint:

1. **Prepare phase:** one-time local setup that creates a reusable Bullpen Microsandbox base with all tooling installed.
2. **Run phase:** fast per-project startup that mounts the project and persistent auth home, syncs credentials, bootstraps Bullpen login, starts Bullpen, and exits.

The prepare phase may take time and use network/package managers. The run phase should be nearly instant after the base is prepared.

No registry is required. The prepared base must live on the local machine.

## Upgrading from 0.7

Stop old Bullpen sandboxes before making a consistent backup of the
Microsandbox runtime home (`MSB_HOME`, default `~/.microsandbox`), the
Bullpen sandbox home, and important workspace data. Upgrade SDK and CLI
clients sharing that catalog together. A running VM keeps the runtime it
booted with until restarted.

Install the pinned host SDK and build the `bullpen-microsandbox-0.8`
base with `python3 deploy-sandbox.py --prepare-base`. Existing Manager
profiles keep their saved base selection. Select the new base before
replacing an existing deployment. The default build leaves the older base
history in place. To roll back the runtime, restore the backed-up catalog
with its matching 0.7 clients and runtime. An upgraded catalog may be
incompatible with older clients.

## Commands

Provide one primary script:

```bash
python3 deploy-sandbox.py [options]
```

`deploy-sandbox.py` owns both the reusable base setup and the normal deploy path.
By default it prepares the base only when the requested local snapshot is
missing. `--prepare-base` prepares the base and exits, `--rebuild-base`
rebuilds before deploying, and `--no-prepare-base` restores the old fail-fast
behavior for operators who want setup to be explicit.

## Prepare phase

`python3 deploy-sandbox.py --prepare-base` creates a local reusable Bullpen Microsandbox base containing:

- Python 3 and pip
- Bullpen Python dependencies
- Node.js and npm
- Git
- curl
- bash
- ripgrep
- GitHub CLI
- Claude Code CLI
- Codex CLI
- Antigravity CLI
- OpenCode CLI

Antigravity is installed with Google's official CLI installer, not npm:

```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash -s -- --dir /usr/local/bin
```

The installed executable is `agy`; the prepared base verifies both
`command -v agy` and `agy --version`. Runtime config sets
`BULLPEN_ANTIGRAVITY_GEMINI_DIR=/home/bullpen/.gemini`.

The prepare phase should support users who have not cloned the Bullpen repo yet. A user should be able to run a single downloaded shell script, or an equivalent command documented in the README, and have it fetch whatever Bullpen files are needed.

Preferred behavior:

- Use the Bullpen GitHub repo as the default source.
- Avoid any external container registry.
- Start from `node:22-bookworm` as the preferred source image. It is Debian-based, multi-arch, and includes Node.js 22 plus npm, which avoids the biggest failure-prone part of the bare `debian` bootstrap.
- Add Python 3, pip/venv, git, curl, bash, ripgrep, GitHub CLI, Bullpen Python dependencies, and the agent CLIs during prepare.
- Do not require Docker to be installed. The prepare script should use Microsandbox's image/rootfs/snapshot capabilities directly. If the chosen Microsandbox primitive cannot consume `node:22-bookworm` without Docker, pick the nearest Microsandbox-native equivalent rather than adding Docker as a host dependency.
- If `node:22-bookworm` does not work cleanly with Microsandbox on Apple Silicon, fall back to `python:3.12-bookworm` and add only the missing Node/npm/GitHub CLI pieces during prepare.
- Do not use bare `debian` for the prepared Bullpen base except as a diagnostic fallback.
- Store the prepared result as the head of the local snapshot history `bullpen-microsandbox-0.8`, with initial checkpoint `bullpen-microsandbox-0.8`. An explicit `group:member` still selects a specific checkpoint.
- Verify all installed CLIs before declaring success:

```bash
python3 --version
git --version
gh --version
claude --version
codex --version
agy --version
opencode --version
```

The prepare phase must keep tool installation separate from user auth/config state. Do not install npm global packages into `/home/bullpen`; use image filesystem paths or a dedicated tooling path baked into the prepared base.

## Run phase

`deploy-sandbox.py` is command-line driven. Prompting is only for secrets.

```bash
python3 deploy-sandbox.py [options]
```

Options:

```text
--sandbox-name NAME          Sandbox name. Default: bullpen
--workspace-root PATH        Host directory containing project directories; mounted as /workspace. Required for deploy.
--bullpen-port PORT          Host and guest Bullpen port. Default: 8080
--app-port PORT              Host and guest client app port. Default: 3000
--admin-user USER            Bullpen admin user. Default: admin
--admin-password PASSWORD    Bullpen admin password. If omitted, prompt securely.
--base NAME                  Prepared Microsandbox base. Default: bullpen-microsandbox-0.8
--source-image IMAGE         OCI image for base preparation. Default: node:22-bookworm
--source-dir PATH            Bullpen source checkout for base preparation
--prepare-base               Prepare the reusable base and exit
--rebuild-base               Rebuild the reusable base before deploy
--no-prepare-base            Do not auto-prepare a missing base
--sandbox-home PATH          Persistent sandbox home. Default: ~/.bullpen/microsandbox-home
--vcpus N                    Virtual CPUs for the final sandbox. Default: 4
--memory-mib N               Memory for the final sandbox in MiB. Default: 4096
--host-nofile N              Target host process RLIMIT_NOFILE before creating the runtime. Default: 12000
--guest-nofile N             Target bullpen user RLIMIT_NOFILE inside the sandbox. Default: 65536
--network-max-connections N  Microsandbox TCP and UDP connection tracker cap. Default: 4096
--replace                    Replace an existing sandbox without prompting.
--no-replace                 Abort if the sandbox already exists.
--open                       Open the Bullpen UI in a host browser after startup. Default.
--no-open                    Do not open a browser; only print URLs.
-h, --help                   Show usage.
```

If `--admin-password` is omitted, prompt once and confirm it. No other option should require an interactive prompt because every non-secret value has a default or flag.

## Defaults

- Sandbox name: `bullpen`
- Workspace root: required for deploy
- Bullpen port: `8080`
- Client app port: `3000`
- Admin user: `admin`
- Prepared base group/member: `bullpen-microsandbox-0.8:bullpen-microsandbox-0.8`
- Sandbox home: `~/.bullpen/microsandbox-home`
- Host process `RLIMIT_NOFILE` target: `12000`
- Guest `bullpen` user `RLIMIT_NOFILE`: `65536`
- Microsandbox TCP and UDP connection limits: `4096`
- Browser opening: enabled
- Replacement behavior: prompt if a sandbox with the same name exists, unless `--replace` or `--no-replace` is provided

The deployer does not infer a workspace root. Require `--workspace-root` so the
user explicitly chooses the host directory that will be visible as
`/workspace`.

## Validation

Validate before creating or replacing the sandbox:

- Python is 3.10+
- The pinned host SDK is `microsandbox==0.8.3`, installed with `python3 -m pip install -r requirements-microsandbox.txt`. The SDK and selected runtime must match. Bullpen uses an explicit local context for deployment and base management.
- The selected `msb` launcher patch version matches the Python SDK; use the bundled launcher when an unconfigured home install has drifted
- Microsandbox runtime is installed; install it through the SDK when missing
- Host is supported by Microsandbox: Apple Silicon macOS or Linux with KVM
- Prepared Microsandbox base exists locally, or auto-prepare is enabled
- Workspace root path exists and is a directory
- Bullpen source path exists and contains `bullpen.py`, unless Bullpen source is baked into the prepared base
- Ports are numeric and in `1..65535`
- Bullpen port and app port are different
- `--replace` and `--no-replace` are not both set

Fail fast with one clear error message per problem. Do not run apt or npm during the per-project run phase; package managers belong only to the base preparation path in `deploy-sandbox.py`.

## Microsandbox implementation

Use the native Microsandbox Python SDK.

The final sandbox restore call should have this shape:

```python
sandbox = await Sandbox.restore(
    prepared_base_snapshot,
    name=sandbox_name,
    cpus=vcpus,
    memory=memory_mib,
    ports={
        bullpen_port: bullpen_port,
        app_port: app_port,
    },
    volumes={
        "/workspace": Volume.bind(workspace_path),
        "/home/bullpen": Volume.bind(sandbox_home),
    },
    network_policy=Network.allow_all().policy,
    max_tcp_connections=network_max_connections,
    max_udp_connections=network_max_connections,
)
```

Before creating the final sandbox, the deployer raises its own soft
`RLIMIT_NOFILE` toward `--host-nofile` so the detached `msb` runtime inherits a
larger host FD budget. Separate TCP and UDP connection limits are set from
`--network-max-connections`. Inside the guest,
`/etc/security/limits.d/bullpen-fd.conf` sets `--guest-nofile` for the
`bullpen` user. These values are startup diagnostics as well as launch
settings; Bullpen writes them to the sandbox logs before starting the server
and proxy.

If Bullpen source is not baked into the prepared base, also mount the local Bullpen checkout read-only:

```python
"/app": Volume.bind(bullpen_source_path, readonly=True)
```

Use `ports={host_port: guest_port}`. Host exposure is localhost-only. Do not publish Bullpen to all host interfaces.
Before creating the sandbox, fail fast if either requested host port is already listening. The script must not treat an existing Docker container, stale Bullpen process, or stale Microsandbox port-forward as a successful health check.

Use `Network.allow_all()` for the first implementation because the sandbox must call AI APIs, GitHub, and package managers during the prepare phase. The microVM is the security boundary.

The script starts Bullpen as a detached process inside the sandbox, verifies health and credentials, then calls `sandbox.detach()` before returning success. This is required because a normal attached Microsandbox can stop when the Python SDK process exits; `nohup` only keeps the Bullpen process alive inside a guest that is still running. After `sandbox.detach()`, verify that the sandbox status is still running and that `/health` still answers on the host port.

## Filesystem layout

Run phase mounts:

```text
<host workspace root>            -> /workspace                 writable
~/.bullpen/microsandbox-home     -> /home/bullpen              writable
<Bullpen source checkout>        -> /app                       read-only, only if not baked into base
```

`/workspace` is the host workspace root bind mount. Bullpen starts without a
registered project. Use the app's Add Project, New Project, or Clone Project
command to configure one or more projects under `/workspace`, for example
`/workspace/bullpen` or `/workspace/client-site`.

File browser edits, worker changes, git worktrees, generated files, and task
outputs inside a configured `/workspace/<project>` path must mutate the
corresponding real host project directory. The deployer must not create
`/workspace/.bullpen`, chown `/workspace`, or register `/workspace` itself as a
project.

`/home/bullpen` persists across sandbox replacement. Create it if needed and restrict it to the current user. Store CLI auth state, Bullpen global config, and logs there.

Do not install toolchains into `/home/bullpen`. Tooling belongs in the prepared base. Auth/config belongs in `/home/bullpen`.

Provider auth follows the sandbox-native topology: login commands run inside
the VM as the `bullpen` user and write their native Linux state under
`/home/bullpen`. Do not add nested provider-specific host bind mounts over
paths like `/home/bullpen/.codex` or `/home/bullpen/.claude`; overlapping
mounts can hide state and break refresh persistence.

## Credentials

Provider setup state must originate in the VM. Desktop auth stores,
provider-managed host sessions, and legacy runtime homes are not part of the
Microsandbox setup model.

The installer owns a host-assisted, sandbox-native setup flow:

- run `claude auth login` inside the sandbox as `bullpen`
- run `codex login` inside the sandbox as `bullpen`
- run `gh auth login --hostname github.com --git-protocol https --web` inside
  the sandbox as `bullpen`
- use the launcher only as browser and terminal assistance
- persist resulting provider state only under `/home/bullpen`

Claude verification must use a real headless model call, not account metadata:

```bash
timeout 60s bash -lc 'printf "Reply OK only." | claude --print --output-format stream-json --verbose --no-session-persistence --setting-sources user'
```

`claude auth status` is not sufficient because it can report local account
metadata even when the headless runtime path cannot authenticate.

When sandbox-local `/home/bullpen/.claude/.credentials.json` exists, Bullpen
Claude subprocesses run with a per-run `CLAUDE_CONFIG_DIR` under a private temp
directory and copy only that credentials file into the temp directory. This is
run isolation inside the VM. It exists to avoid loading user hooks, plugins,
project settings, or session history during headless runs. Any future
replacement must preserve that hardening or provide a stronger one.

Codex auth is created inside the sandbox and persisted under
`/home/bullpen/.codex`. Configure Codex to use its file-backed credential store
and point `BULLPEN_CODEX_PATH` at the real sandbox Codex binary. Do not install
an extra copy/sync wrapper around Codex; direct shared-home invocations have
been verified sequentially and concurrently inside Microsandbox, and the old
wrapper added a large per-command cost by copying caches, logs, plugins, and
sessions.

After Codex login, deploy must verify the sandbox can use its own persisted
Codex auth before declaring success:

```bash
test -w /home/bullpen/.codex/auth.json
timeout 45s bash -lc 'printf "Reply OK only." | HOME=/home/bullpen BULLPEN_CODEX_SANDBOX=none "$BULLPEN_CODEX_PATH" exec --dangerously-bypass-approvals-and-sandbox --json --skip-git-repo-check -'
timeout 45s bash -lc 'printf "Reply OK only." | HOME=/home/bullpen BULLPEN_CODEX_SANDBOX=none "$BULLPEN_CODEX_PATH" exec --dangerously-bypass-approvals-and-sandbox --json --skip-git-repo-check -'
```

Do not forward Claude auth override variables into the sandbox deploy
environment. They can silently switch Claude Code away from VM-created OAuth
state and obscure the failure mode being tested.

For GitHub and git operations, support:

- `GH_TOKEN`
- `GITHUB_TOKEN`
- `GIT_AUTHOR_NAME`
- `GIT_AUTHOR_EMAIL`
- `GIT_COMMITTER_NAME`
- `GIT_COMMITTER_EMAIL`
- `~/.gitconfig`
- `~/.config/gh`

If GitHub setup is selected, authenticate GitHub CLI inside the sandbox. Do not
import external tokens, SSH keys, git credential helpers, or git auth caches.

The deploy may start Bullpen before provider setup. The sandbox is not
considered provider-ready until every selected provider setup and verification
step succeeds.

## Bullpen runtime

Start Bullpen inside the sandbox:

```bash
cd /app
python3 bullpen.py \
  --workspace /workspace \
  --start-without-project \
  --host 0.0.0.0 \
  --port "$BULLPEN_PORT" \
  --no-browser
```

Write stdout/stderr to:

```text
/home/bullpen/logs/bullpen.log
```

Bind Bullpen to `0.0.0.0` inside the microVM so Microsandbox port publishing can reach the guest service. Host exposure remains localhost-only through Microsandbox port publishing.

Set these environment variables inside the sandbox:

- `BULLPEN_BOOTSTRAP_USER`
- `BULLPEN_BOOTSTRAP_PASSWORD`
- `BULLPEN_BOOTSTRAP_FORCE=1`
- `BULLPEN_PORT`
- `APP_PORT`
- `BULLPEN_HIDE_UNAVAILABLE_PROJECTS=1`
- `BULLPEN_PROJECTS_ROOT=/workspace`
- `BULLPEN_START_WITHOUT_PROJECT=1`
- `BULLPEN_PRODUCTION=0`, unless the host environment overrides it
- `BULLPEN_CODEX_SANDBOX=none`, unless the host environment overrides it
- `BULLPEN_CODEX_PATH=/usr/local/bin/codex`

The run phase bootstraps Bullpen login credentials, starts Bullpen, checks `/health`, verifies credentials, prints success output, and exits.

The script does not start the user's client app. It only exposes the client app port so Bullpen workers, shells, or user commands inside the sandbox can run an app on that port.

## Port exposure

Expose:

```text
host localhost:$BULLPEN_PORT -> guest 0.0.0.0:$BULLPEN_PORT
host localhost:$APP_PORT     -> guest 0.0.0.0:$APP_PORT
```

Do not add LAN/public binding in the first implementation.

## Lifecycle

If the named sandbox already exists:

- With `--replace`: replace it.
- With `--no-replace`: exit nonzero without changing it.
- With neither flag: ask `Sandbox 'bullpen' already exists. Replace it? [Y/n]`.

If the user answers no, exit successfully without changing the existing sandbox.

Replacement means:

- Stop and remove the existing sandbox runtime
- Keep `~/.bullpen/microsandbox-home`
- Keep the host workspace untouched
- Create a fresh sandbox with the requested mounts, ports, prepared base, env, and command

Do not attach to an existing sandbox for normal deploy. Deployment should produce a known runtime.

## Health and verification

After starting Bullpen, wait for:

```text
http://127.0.0.1:<BULLPEN_PORT>/health
```

Treat HTTP 200 as success. Retry for up to 20 seconds, matching `deploy-docker.sh`.

After health passes, verify admin credentials inside the sandbox by running a short Python check against Bullpen's auth module and confirming the entered username/password matches the stored hash.

If health or credential verification fails:

- Print `/home/bullpen/logs/bullpen.log`
- Print the failed command or HTTP status
- Exit nonzero

## Success output

After health and credential verification pass, print:

```text
Bullpen is up.
UI:   http://127.0.0.1:8080
App:  http://127.0.0.1:3000
User: admin
Sandbox: bullpen
Sandbox home: ~/.bullpen/microsandbox-home
Credential sources attached: N
Git auth sources attached: N
```

Then open `http://127.0.0.1:$BULLPEN_PORT` in the host browser unless `--no-open` was supplied. Browser opening is best-effort; printing the URL is required.

## Acceptance criteria

- `python3 deploy-sandbox.py --prepare-base` creates a local prepared Bullpen Microsandbox base without requiring an external registry
- After prepare succeeds, `python3 deploy-sandbox.py --workspace-root /path/to/projects --admin-password test-password --no-open` starts Bullpen on `http://127.0.0.1:8080` without running apt or npm
- `--sandbox-name`, `--workspace-root`, `--bullpen-port`, `--app-port`, `--admin-user`, `--admin-password`, `--base`, `--replace`, `--no-replace`, and `--no-open` work without prompts
- Omitting `--admin-password` prompts securely and confirms the password
- Bullpen starts with no active project and prompts the user to add a project
- Adding `/workspace/<project>` in Bullpen registers that project without rebuilding the sandbox
- Creating or editing files through Bullpen changes the matching host project directory
- Bullpen and client app ports are both exposed on host localhost
- Bullpen starts with authentication enabled using the requested admin credentials
- Antigravity, Claude, Codex, OpenCode, and GitHub credentials are available
  inside the sandbox when current credentials are present on the host and the
  relevant provider CLI is installed
- The script refuses invalid ports and refuses to use the same port for Bullpen and the app
- `--no-replace` exits nonzero without modifying an existing sandbox
- Answering no to the replacement prompt exits successfully without modifying an existing sandbox
- After success, `deploy-sandbox.py` exits while the Microsandbox runtime and Bullpen process keep running
- Failure to start Bullpen prints useful logs and exits nonzero
- The implementation uses the Microsandbox Python SDK directly and does not require `msb server start --dev`

## References

- Docker deployment model: `deploy-docker.sh`
- Current remediation plan: [microsandbox-remediation-plan.md](microsandbox-remediation-plan.md)
- Microsandbox repo: https://github.com/superradcompany/microsandbox
- Microsandbox getting started: https://docs.microsandbox.dev/guides/getting-started/
- Microsandbox Python SDK: https://docs.microsandbox.dev/references/python-sdk/
