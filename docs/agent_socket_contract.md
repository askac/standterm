# Agent Socket Contract

This document describes the internal Agent Socket.IO contract and the backend
External Agent Mirror command boundary. The current UI contains a mock Agent
panel for exercising the typed contract; no external provider is connected yet.
Terminal backend policy, start form metadata, runtime settings, and
plugin-declared settings schema are documented separately in
`docs/backend_plugin_contract.md`.

## Scope

Agent state is scoped to:

```text
session_id + terminal_id + viewer_id + agent_binding_id
```

The live backend still uses the authenticated session cookie and Socket.IO sid
internally. Agent/provider-facing context uses non-secret identifiers instead:
`session_id`, `viewer_id`, `agent_binding_id`, `run_id`, `proposal_id`, and
`mode_version`.

The target architecture follows a `screen -x` style shared terminal model:

- one PTY / terminal session;
- one authoritative terminal size;
- one terminal output stream with monotonically increasing `output_seq`;
- multiple viewers;
- multiple input producers.

Human input may write directly to the terminal bridge after existing validation.
Agent input must always be a typed action proposal and must pass the
approval/direct/pause gate before it can write to the terminal.

External agent mirror clients are secondary viewers/input producers for a
terminal the human viewer already connected. They are not providers and are not
raw telnet/SSH clients. They can see only the terminal state permitted by the
human-controlled Agent mode and privacy state, and their input is always a
typed `terminal_input` proposal.

Terminal output and browser-visible text are display data only. They must not
create, approve, reject, pause, resume, or upgrade Agent actions.

The frontend may keep hidden Agent state for each terminal and may show a
bottom `[ PAUSE ]` control while structured Agent state says terminal input is
direct-active or has pending actions. It must base that control only on typed
`agent_state`, `agent_action_request`, and `agent_action_result` payloads, not
terminal display text.

The mock Agent panel may send `agent_mode_set`, `agent_suggestion_request`,
`agent_provider_run_request`, `agent_action_approve`, `agent_action_reject`,
`agent_action_cancel`,
`agent_privacy_set`, and `agent_pause`. The approval panel must display only
the public action metadata returned by the backend, including `escaped_preview`;
it must not receive or render the raw terminal input payload.

The mock panel is opened manually from the status bar `Show Agent Panel` /
`Hide Agent Panel` toggle. A terminal connection must not automatically expand
the panel when Agent state is not attached.

The frontend may send xterm screen snapshots as typed Agent context. The
frontend now builds these snapshots from a dedicated hidden xterm mirror that
consumes the same terminal output stream as human viewers, rather than from the
human viewer scroll position. The backend also keeps a provisional headless
terminal grid from the same terminal output stream, so `screen` can return a
server-side display view when no browser snapshot is available. Snapshot and
headless-grid text are untrusted display data and must not be used as a control
signal.

## Opt-In Image Previews

This display-only feature is separate from External Agent Mirror permissions.
It works in Core browsers and Desktop without attaching Agent mode or minting
an external token. An already authenticated page subscribes with Socket.IO
`image_preview_set: {"enabled": true}` after the operator enables **Allow agents
to show images** and saves. The browser stores its opt-in and Large/Medium/Small
size locally. HTTPS subscribers must also have browser authorization. Disable
or disconnect removes the subscription; disabled pages ignore queued images.

Local helpers POST JSON to `/preview/image` with `title` and `image_base64`.
The endpoint accepts only loopback clients, rejects browser Origin headers, and
does not enable CORS. It accepts PNG/JPEG bytes up to 2 MiB and 16 megapixels,
with a title up to 160 characters. It derives MIME and dimensions from the bytes;
it never reads a caller-supplied filesystem path or remote URL. The request body
is bounded before JSON decoding. No image or title is written to audit logs or
persisted by this endpoint.

Core sends `image_preview` to all current, authorized, opted-in browser sockets.
Its payload contains `title`, `image_base64`, `mime_type`, `width`, `height` and
`byte_length`. A page decodes it to a temporary Blob URL and shows a single panel,
replacing its previous image. Close, opt-out, disconnect and page unload release
the URLs. Incoming images do not focus or resize terminals; titles use text only.

The HTTP response is `{"status":"sent","viewers":1,"preview":{...}}` with MIME,
dimensions and byte length only. This confirms delivery was queued to browsers,
not image decoding or human acknowledgement. No eligible viewer returns 409
`preview_disabled`; invalid images return 400 `preview_invalid`; oversized HTTP
bodies return 413 `preview_too_large`; nonlocal/browser requests return 403
`preview_origin_blocked`. Terminal Agent permissions remain unchanged.

Use `scripts/image_preview.py <PNG-or-JPEG> --agentinfo <known-agentinfo>` or
`--url <exact-Core-origin>`, optionally `--ca-file` and `--title`. The helper
reads images on its own machine and sends bytes over loopback without using an
HTTP proxy. A same-user Linux current-instance pointer can supply the default
instance; specify the target explicitly when more than one Core is running.

## Agent Connection Info Controls

An authenticated local or authorized browser may send `agent_connect_info`
without a payload. Its acknowledgement returns `status: "ok"`, the Core host's
loopback `agentinfo_url`, tokenless `connect_info`, and `terminals` entries with
`terminal_id`, `mode`, and nullable `last_request_at` (Unix seconds). Only valid
local grants for that browser viewer are included. Reading info neither mints
nor renews tokens. Failures return `status: "failed"` with `message`.

`agent_connection_activity` is sent only to the granting viewer after token
and binding validation, with `terminal_id`, `carrier_id` (null for local access),
and `last_request_at`. A tunnel grant records activity only through its own
tunnel ingress. This marks receipt of an authenticated request, not successful
terminal input or a persistent connection. Tunnel self-checks do not count as
agent activity. Local and remote Connect Info use the same tokenless format,
skill and helper workflow, with paths and URL belonging to the stated runtime.

## SSH Agent Tunnel Controls

The browser can send `agent_tunnel` with an SSH carrier `terminal_id` and
`operation: "status" | "apply" | "check" | "stop"`. `apply` derives authorized
tabs from Agent Panel state for the same session and browser viewer; client
`targets` are ignored. An empty set is valid. New Enable events automatically
provision the tab's handoff in active tunnels, with binding validation before
publication. Agent mode, privacy, and human-input gates still apply to every
command. These are browser controls, not external agent operations.

The acknowledgement has `status: "ready" | "stopped" | "failed"`, current
`terminal_ids`, and tokenless `connect_info` only when ready. Ready responses
also include `carrier_id`, remote `agentinfo_url`, `verified_at` (Unix seconds),
`ssh_context` (`ssh_tab` plus available `host`, `port`, and `user`),
and per-tab `terminals` activity in the same format as `agent_connect_info`.
`check` verifies the remote listener, helper bundle, and Core instance again
without renewing grants or sending terminal input; a failed check revokes the
tunnel and reports failure while preserving the SSH terminal. A stopped response
can have `cleanup_pending: true`; local access is already revoked. Failures
carry `message`. `agent_tunnel_state` includes `terminal_id` and `carrier_id`
and notifies the owning viewer when a carrier stops (`status: "stopped"`) or a
background enrollment fails (`status: "sync_failed"`, with `message`). Starting while an earlier SSH forwarding request or cleanup is pending
fails until that operation settles or the operator reconnects SSH.

The tunnel exposes the same `/agentinfo` schema and `/agent/external/command`
dispatcher with runtime-specific paths and URL. Only fully provisioned target
handoffs are advertised; existing targets remain usable during enrollment.
Info reads, status, checks, and resume never reissue expired or revoked grants.
Explicit Start, new Enable, and browser Mint may do so; queued enrollment does
not override a later revoke. Disabling access immediately denies commands even
when an obsolete handoff file remains in the private remote runtime until Stop.
Each grant is bound to its SSH connection instance and viewer, independently of
local tokens. Both endpoints of file-copy must belong to the same tunnel.
Stop/disconnect fences grants and queued actions before asynchronous remote
cleanup. An already dispatched input chunk cannot be withdrawn; subsequent
chunks are rejected and revocation is never overwritten by late completion.
Clients must not replay input after an interrupted response.

## External Agent Mirror Boundary

The External Agent Mirror is the local CLI boundary for tools such as Codex CLI
or Claude Code. The current testable transport is a loopback-only HTTP command
bridge plus `scripts/agent_cli.py`. OS transports such as Unix domain
sockets or Windows named pipes can be layered on top of the same command
boundary later.

The human StandTerm viewer remains the controller:

- the external agent cannot create terminal connections;
- the external agent cannot read SSH passwords, Flask access tokens, browser
  cookies, Socket.IO sids, browser DOM state, paste dialogs, selection, or human
  scroll position;
- the external agent cannot approve its own proposal;
- the external agent cannot change Agent mode or resume/unpause itself;
- recent human terminal input creates a short backend lease that blocks Agent
  writes until it expires;
- closing the Agent panel by setting mode to `disabled` blocks external screen,
  tail, and send commands;
- `private_input`, `paste_review`, and `paused` block external screen, tail,
  and send commands.

Attach uses a separate high-entropy `agt_...` capability token minted by the
already attached human viewer for one terminal. Agent identifiers such as
`session_id`, `viewer_id`, and `agent_binding_id` are not secrets and are not
sufficient for attach authorization. Tokens use a sliding idle timeout, scoped
to the terminal and authorizing browser binding, and are invalidated by terminal
close, viewer detach/disconnect, session expiry, explicit revoke, or binding
changes. The default idle timeout is five minutes and can be changed with
`STANDTERM_AGENT_EXTERNAL_IDLE_TIMEOUT_SECONDS`. The browser offers standard
1x and optional 3x mints. `POST /agent/external/token` accepts the structured
`idle_timeout_multiplier` field only when it is the integer `1` or `3`; the 3x
choice multiplies the configured base timeout without changing other tokens.
`token_lifetime: "session"` instead mints a token without an idle timeout: its
`token_lifetime` is `session` and `expires_at` is `null`. It still ends on every
other event listed above.

The browser mints tokens through `POST /agent/external/token` using the current
authenticated StandTerm session cookie and public Agent state fields for the active
terminal. External clients submit commands through `POST /agent/external/command`,
which is accepted only from loopback clients and still requires the `agt_...`
token. When a token is minted, the server writes both the latest handoff
`standterm_external_agent_handoff.json` and a stable handoff for that terminal
under `standterm_external_agent_handoffs/` in an instance-scoped per-user
runtime directory. These transient local files are only conveniences for CLI
agents on the StandTerm host; they do not
bypass the short-lived token, loopback-only command endpoint, or Agent panel
mode gates. Each is a machine-readable discovery document for non-StandTerm
agents and includes `handoff_schema:
"standterm_external_agent_handoff"`, `schema_version`, `protocol_version`,
`transport`, `capabilities`, operation templates, and ready-to-run CLI commands.
Because `/agent/external/command` only accepts loopback clients, the handoff
`url`, `transport.command_endpoint`, and generated CLI commands use a loopback
host even when the browser-facing StandTerm URL is a WSL or LAN address. The
browser-facing address is retained as `browser_url`.
Tokenless agentinfo exposes only a structured terminal-id-to-handoff-path index,
never the token-bearing file contents. A caller can therefore use
`--agentinfo <path-or-url> --terminal <id>` to resolve the matching local token.
Omitting `--terminal` preserves the latest-handoff behavior. An explicit
`--terminal`, including `main`, takes precedence over the handoff terminal.
An explicit token also takes precedence over the handoff token; the server
validates that the effective token belongs to the selected terminal before
allowing a write. Per-terminal files are written atomically with restrictive
permissions and removed when their matching token is revoked or its
terminal/viewer binding is invalidated. Each
server process uses a distinct directory so an old launch is never selected as
the current instance; graceful shutdown removes the current directory, while
fresh agentinfo generation prunes handoffs whose tokens expired or became
invalid during the launch. Linux and WSL prefer
`$XDG_RUNTIME_DIR/standterm`, Linux falls back to
`<system-temp>/standterm-<uid>`, native Windows uses
`%LOCALAPPDATA%\StandTerm\runtime`, and macOS uses
`~/Library/Caches/StandTerm/runtime`. `STANDTERM_AGENT_RUNTIME_DIR` overrides the
runtime root. Graceful shutdown removes the current instance directory; a
token left by a crash is invalid after server restart.
Agents should call `hello` first when possible and branch only on the typed
`capabilities` field, not on displayed terminal text.
The tokenless `/agentinfo` document reports `instance_id`, `launch_dir`,
`python_path` and absolute `scripts` paths for the active backend. `skills` maps
`standterm-external-agent`, `standterm-file-transfer` and
`standterm-privileged-hitl` to `path` (SKILL.md), `boot_prompt_path`,
`install_prompt_path` and `available` (all three entry files exist). The existing
singular `skill` remains an alias for the external-agent entry. Support helpers
include `agent_rsfile` and `agent_mcp`; advertising their paths does not enable
rescue transfers or install optional MCP dependencies.

Clients given a connection prompt must verify the reported instance ID before
using its paths. Paths belong to the backend OS/filesystem, not necessarily the
agent's environment. If documents are absent, identity differs or paths cannot
be accessed, report the limitation rather than guessing endpoints or overwriting
an existing skill. Desktop bundles include these public documents and helpers;
skill installation remains separate from terminal authorization.

See `docs/examples/standterm-external-agent-skill/SKILL.md` and the adjacent
`skill_prompt.txt` for a local skill example that wraps this workflow for CLI
agents.

The command endpoint is loopback-only. If an external agent runs on another
machine, route it through an SSH tunnel or equivalent loopback tunnel to the
StandTerm host; do not expose the command endpoint or bearer token directly on a
network interface.

External clients do not have to run from the StandTerm launch directory. The
cross-platform connection contract is the loopback command URL, bearer token,
terminal id, and TLS mode (`--ca-file` for verified HTTPS or `--insecure` only
for local loopback testing). Runtime files such as
`standterm_agentinfo.json`, `standterm_external_agent_handoff.json`,
`standterm_external_agent_handoffs/`, and any current-instance pointer are
conveniences for agents on the StandTerm host.
Pointer file locations are platform-specific. When the Agent Info URL is
available, clients should fetch the tokenless HTTP `/agentinfo` endpoint first;
local agentinfo files are fallbacks.

The CLI wrapper is intentionally small and speaks this JSON command contract.
It can read the generated handoff file directly. When StandTerm serves HTTPS with
its generated local development certificate, the handoff includes the local CA
path and the wrapper uses it for TLS verification.

Use the active Python path printed by the StandTerm startup banner or stored in
the handoff metadata. Directly executing `scripts/*.py` may work on a machine
whose ambient `python3` already has the dependencies installed, but automation
should treat that as unsupported because it can bypass the repo-local virtual
environment.

```bash
tools/.venv_wsl/bin/python scripts/agent_cli.py \
  --handoff <runtime-handoff-path-from-agentinfo> \
  hello

tools/.venv_wsl/bin/python scripts/agent_cli.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner> \
  --terminal term-2 \
  hello
```

Or receive the connection fields explicitly:

```bash
tools/.venv_wsl/bin/python scripts/agent_cli.py \
  --url http://127.0.0.1:5010 \
  --token agt_... \
  --terminal main \
  send --text $'pwd\r'
```

For HTTPS loopback sessions without a handoff file, pass the local CA with
`--ca-file` when available. `--insecure` is acceptable only for explicit local
loopback testing where the token is still kept secret.

CLI `--text` is sent verbatim. Normal quoted strings do not decode backslash
escapes, so `--text "pwd\n"` sends literal backslash and `n` bytes. In bash,
use `$'...'` to send a real control byte such as carriage return. On Windows
shells, prefer `--stdin` or the JSONL wrapper for portable line breaks.
PTY-style interactive programs usually expect carriage return (`\r`) for Enter.
For navigation-only input, the CLI also accepts repeated named keys such as
`send --key Down --key Enter`; these are converted client-side into terminal
control bytes before the same typed `send` command is posted.
The CLI also exposes generic automation aliases over the same protocol:
`key --key Down --key Enter` maps to `send --key ...`, `wait-output` maps to
long-poll `tail`, and `wait-quiet` maps to `screen --wait-ms --quiet-ms`. These
aliases are client-side conveniences; they do not add text-matching or branch on
terminal display payloads.
For backend-level synchronization without returning display payloads by
default, clients can call `op: "wait"` with `condition: "output"` or
`condition: "quiet"`. The response contains a typed `wait` object with status,
timeout, and sequence metadata. `condition: "command"` with `since_output_seq`
waits for a command that ends after that point, when the shell reports it (see
[Command Results](#command-results)).
For bounded multi-step automation, clients can call `op: "sequence"` with a
fixed `steps` array. Sequence steps inherit the outer token and terminal and may
use `state`, `screen`, `render`, `tail`, `wait`, `send`, or `send-wait`. The
response includes one typed result per executed step. Execution stops
deterministically on a failed step, pending human approval, a typed wait
timeout, a quiet-screen timeout, or a timed-out send capture. It does not branch
on terminal display text.

For terminal-like interaction, use the persistent REPL wrapper instead of
starting one CLI process per line:

```bash
tools/.venv_wsl/bin/python scripts/agent_repl.py \
  --handoff <runtime-handoff-path-from-agentinfo> \
  --enter cr

tools/.venv_wsl/bin/python scripts/agent_repl.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner> \
  --enter cr
```

The REPL keeps one local process alive, coalesces local keyboard input before
calling `send`, and renders remote output from long-poll `tail` using
`output_seq` as its cursor. Its attach banner includes typed token lifetime
metadata when the server provides it, such as remaining idle seconds, plus the
local-only controls, currently `detach=Ctrl-] help=Ctrl-^`. Press `Ctrl-^` to
print REPL help locally without sending bytes to the remote terminal; press
`Ctrl-]` to detach/quit locally without sending bytes to the remote terminal.
In non-interactive pipe/batch stdin mode, a single line containing `/quit`,
`/exit`, `:quit`, or `:q` exits locally without sending that line to the
terminal. The REPL also runs a hidden `heartbeat` by default to renew the
external-agent token during passive monitoring without writing terminal input
or reading terminal display; use `--keepalive-ms` or `--no-keepalive` to tune
it. Older servers that do not support `heartbeat` fall back to `state`
keepalive. `screen` is only a provisional initial viewport/debug source; it is
not the authoritative terminal stream. In dev
servers started with `STANDTERM_AGENT_DEV_TOKEN=1`, the REPL may omit `--token` and
use the loopback-only dev command endpoint. `--enter cr` is the default because
PTY-style interactive programs generally expect carriage return for Enter; use
`--enter lf` for line-oriented shell pipe behavior and `--enter crlf` only for
targets that explicitly require both bytes. The REPL stops itself on fatal Agent
errors such as revoked/expired tokens, paused/privacy-blocked state, disabled
external access, or a missing terminal. A short human-input lease is transient:
the REPL reports `agent_human_input_active` but does not detach automatically.
Rejected input is not retried automatically, because replaying stale keystrokes
after the human lease expires can put bytes into the wrong prompt or editor
state.

For one-line checks in a terminal that is already known to be a shell,
`scripts/agent_shcmd.py` wraps `send-wait` with shell-command defaults:

```bash
tools/.venv_wsl/bin/python scripts/agent_shcmd.py \
  --handoff <runtime-handoff-path-from-agentinfo> \
  --json \
  "pwd"
```

The command is still written into the attached terminal, so the browser
operator sees the same command and output. The helper returns captured terminal
output as stdout by default, or a compact `{status, stdout, capture}` JSON
object with `--json`. Use `--full-json` for the raw backend response. This is a
terminal helper rather than a subprocess exec API: it does not provide separate
stderr, and captured text remains display data rather than StandTerm control
state. It requests `until: "command"`, so `capture.command` holds the exit code
when the shell reports one. The helper's own exit code is unchanged.

For direct backend file copies, use the dedicated `scripts/agent_scp.py`
wrapper. It supports SSH-to-SSH, SSH-to-Local-Shell, Local-Shell-to-SSH, and
Local-Shell-to-Local-Shell copies between two distinct attached terminals:

```bash
tools/.venv_wsl/bin/python scripts/agent_scp.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner> \
  --terminal term-2 \
  --destination-terminal term-3 \
  /source/file.bin \
  /destination/file.bin
```

Both terminals need their own current token-bearing handoff, and both tokens
must belong to the same StandTerm browser session and viewer. Local Shell paths
must be absolute and currently require POSIX directory-relative file operations.
The helper waits for the typed action result by default; use
`--no-wait` to return the pending action id. It never prints either bearer
token or the transferred file content. While an approved copy runs, it reports
backend byte progress to stderr. Reaching `--wait-seconds` stops only the local
wait and returns the last typed action status with `wait_timed_out: true`; it
does not report the backend copy as failed or authorize a retry. Browser
approval schedules the copy as a backend background task, so the approval
handler does not wait for the transfer. Callers may use `--no-wait` and query
the returned action id with `action-status` instead.

For workflows that need one paced text entry before interactive follow-up, the
REPL can run `--type-text` or `--type-file` after attaching and then continue
the same live session. It uses the shared `scripts/agent_input.py` pacing
helpers and supports `--type-wait-quiet-ms` for a typed quiet-screen wait after
the paced input. Normal interactive REPL keystrokes are still raw/coalesced and
are not paced.

For paced input into a full-screen editor or TUI, use the dedicated typer helper
instead of REPL pipe mode:

```bash
tools/.venv_wsl/bin/python scripts/agent_type.py \
  --handoff <runtime-handoff-path-from-agentinfo> \
  --from-file body.txt \
  --cps 3 \
  --newline cr

tools/.venv_wsl/bin/python scripts/agent_type.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner> \
  --from-file body.txt \
  --cps 3 \
  --newline cr
```

The typer posts one normal `send` operation per text unit and stops on rejected
input such as paused/privacy-blocked state, revoked tokens, missing terminals,
or active human-input leases. Its shared pacing helpers live in
`scripts/agent_input.py`; `agent_type.py` is the CLI wrapper. The default
cadence profile is generic. Use `--cadence-profile ptt` only when a target
application needs that optional whole-second cadence guard. The typer does not
provide an exclusive multi-character write lease. StandTerm terminal input is
one shared stream, so another writer can move the cursor or change editor state
between typed units. While a paced typer is running, avoid concurrent
cursor-moving input from browser viewers, CLI, REPL, JSONL, or other helpers.
Use `tail` for progress checks; `screen` remains a provisional browser snapshot
and `render` requires a live browser viewport.

For machine-to-machine repeated commands, use the persistent JSONL wrapper
instead of the terminal-style REPL. It keeps stdout as JSON only and still
forwards each command to the same loopback HTTP command endpoint:

```bash
tools/.venv_wsl/bin/python scripts/agent_jsonl.py \
  --handoff <runtime-handoff-path-from-agentinfo>

tools/.venv_wsl/bin/python scripts/agent_jsonl.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner>
```

`--agentinfo` is tokenless bootstrap data. Helpers use it for launch paths,
loopback URL, terminal id, TLS CA, and either the explicitly selected terminal's
stable handoff or the latest handoff when no terminal is selected. Commands that
read or write terminal state still need a minted external-agent token from a
token-bearing handoff or explicit `--token`.

Each stdin line is a JSON command object. The wrapper fills in the default
`token` and `terminal_id` from the handoff when omitted, preserves an optional
caller-supplied `id`, and returns one JSON response per stdout line:

```json
{"id":"1","op":"send-wait","data":"pwd\r","wait_ms":2000}
```

```json
{"id":"1","ok":true,"http_status":200,"result":{"status":"completed"}}
```

The JSONL wrapper is sequential in its first version. Long-poll commands such
as `send-wait` block the next stdin command until their HTTP response returns.
It must not print the bearer token or full handoff JSON.
JSONL `data` is JSON-decoded, so escapes such as `\r` and `\n` become real
control bytes before sending; this is intentionally different from raw CLI
`--text`.

For clients that speak the Model Context Protocol, `scripts/agent_mcp.py`
provides an optional stdio MCP adapter over this same command boundary:

```bash
tools/.venv_wsl/bin/python scripts/agent_mcp.py \
  --handoff <runtime-handoff-path-from-agentinfo>

tools/.venv_wsl/bin/python scripts/agent_mcp.py \
  --agentinfo <agentinfo-url-from-startup-banner> \
  <tls-args-from-startup-banner>
```

The adapter is a facade, not a second terminal-control protocol. It does not
mint external-agent tokens, write handoff files, or bypass the browser Agent
mode/privacy gates. It reads the existing handoff or tokenless agentinfo data,
redacts bearer tokens from discovery output, and forwards MCP tools through
`/agent/external/command`. The first tools are `standterm_discover`,
`standterm_hello`, `standterm_state`, `standterm_heartbeat`,
`standterm_observe`, `standterm_wait`, `standterm_send`,
`standterm_action_status`, `standterm_file_copy`, `standterm_render`,
`standterm_sequence`, and `standterm_revoke`.

`standterm_observe` defaults to `mode: "since_cursor"`, which maps to `tail`
with `since_output_seq`; this is the preferred low-token observation mode for
high-interaction terminals. `viewport`, `full`, and `render` modes are display
inspection tools and should be requested only when visual terminal state is
needed. MCP responses include structured typed results and mark terminal
display payloads as display data, not control signals.

### External Command Shape

The command boundary is JSON object based. Future IPC transports should carry
these objects as newline-delimited JSON or length-prefixed JSON; terminal output
text must not be parsed as control state.

Discover protocol/capabilities:

```json
{
  "op": "hello",
  "token": "agt_...",
  "terminal_id": "main"
}
```

`hello` returns `version`, `external_agent_id`, `terminal_id`, current public
Agent state, and a typed `capabilities` array such as `state`, `heartbeat`, `screen`,
`headless_screen`, `screen_wait`, `wait`, `sequence`, `render`, `tail`, `send`,
`send_capture`, `submit_after`, `strip_ansi`, `action_status`, `file_copy`, and
`revoke`.

Attach:

```json
{
  "op": "attach",
  "token": "agt_...",
  "terminal_id": "main"
}
```

Read state:

```json
{
  "op": "state",
  "token": "agt_...",
  "terminal_id": "main"
}
```

Renew token lease without reading display:

```json
{
  "op": "heartbeat",
  "token": "agt_...",
  "terminal_id": "main"
}
```

`heartbeat` returns `external_agent_token` and `monitoring_policy`, but no
`screen`, `events`, `render`, or terminal display payload. It is the preferred
keepalive for passive monitoring of long builds or compiles. It does not bypass
token revocation, expiry, terminal disconnect, or disabled/paused Agent state.

`state`, `attach`, and the nested `hello.state` include a `terminal_session`
object when the terminal bridge is still present. It includes the current
`output_seq`, `last_output_at`, and `terminal_quiet_ms` so CLI clients can
distinguish an idle terminal from a slow task without scraping display text.
When the operator's connection profile has notes, they also include
`operator_notes`. The operator wrote this text for the agent; it is guidance and
grants no permission.
They also include `external_agent_token` with typed idle-timeout metadata:
`token_lifetime`, `idle_timeout_seconds`, `expires_at`, `last_used_at`,
`remaining_idle_ms`, and `recommended_keepalive_ms`. These fields are not
secrets and do not include the bearer token or token hash. Use `tail` with
`wait_ms` when the caller also wants to wait for terminal output; do not poll
display operations purely to renew the token.

Read screen:

```json
{
  "op": "screen",
  "token": "agt_...",
  "terminal_id": "main"
}
```

`screen` returns the latest browser mirror viewport snapshot when available, or
a server-side headless terminal grid (`source: "server_headless_terminal_grid"`)
when no browser snapshot exists. Both sources are marked `provisional: true`:
they are useful display data for observation, but are not authoritative control
signals. The headless grid implements a small
VT/ANSI display subset for printable text, cursor movement, line clears, screen
clears, and scrolling; `render` remains the xterm/browser path when pixel-level
fidelity matters. To reduce repeated full viewport payloads, clients may
request a slice of the latest screen:

```json
{
  "op": "screen",
  "token": "agt_...",
  "terminal_id": "main",
  "tail_lines": 12
}
```

```json
{
  "op": "screen",
  "token": "agt_...",
  "terminal_id": "main",
  "region": {
    "top": 0,
    "bottom": 12
  }
}
```

`region.top` is inclusive and `region.bottom` is exclusive. Sliced responses
preserve screen metadata such as `source`, `provisional`, `snapshot_seq` when
present, `screen_seq`, `output_seq`, `rows`, and `cols`, and add `region`,
`original_line_count`, and `truncated` fields. `tail_lines` and `region` are
mutually exclusive. Diff reads are intentionally not defined yet; use `tail`
with `output_seq` for event-cursor reads.

Callers may ask `screen` to wait for a stable TUI display by passing `wait_ms`
and `quiet_ms`:

```json
{
  "op": "screen",
  "token": "agt_...",
  "terminal_id": "main",
  "wait_ms": 3000,
  "quiet_ms": 500
}
```

The server returns after the terminal has produced no output for `quiet_ms`, or
after `wait_ms` expires. Responses that requested waiting include a typed
`screen_wait` object with `wait_ms`, `quiet_ms`, `settled`, `timed_out`,
`terminal_quiet_ms`, and `output_seq`. This is only a timing contract for the
display stream; it is not a semantic prompt detector.

Read rendered xterm viewport:

```json
{
  "op": "render",
  "token": "agt_...",
  "terminal_id": "main",
  "render_mode": "visible_xterm_png",
  "wait_ms": 3000
}
```

`render_mode` is optional and defaults to `auto`. The current `auto` policy
resolves to `mirror_screen`. Supported modes are:
`visible_xterm_png`, which returns the terminal viewport as PNG using the
visible xterm DOM when available and a terminal-mirror canvas when the target
is in a background tab, and `mirror_screen`, which returns structured terminal
screen data from the Agent mirror path without PNG bytes. The discovery payload
includes `render_policy.default_mode`, `effective_auto_mode`, and
`supported_modes`.

If browser PNG rendering fails with `agent_render_timeout`,
`agent_render_stale`, or `agent_render_not_visible`, clients that do not require
PNG output should retry with `mirror_screen` or use the `screen` operation.

The CLI wrapper can save the returned PNG directly when using the PNG mode:

```bash
tools/.venv_wsl/bin/python scripts/agent_cli.py \
  --handoff <runtime-handoff-path-from-agentinfo> \
  render --mode visible-xterm-png --save viewport.png
```

When `--save` is used, the CLI writes `render.image_base64` to the given path,
omits `image_base64` from stdout, and adds `render.saved_path` to the printed
JSON metadata. `--save` requires `--mode visible-xterm-png`; it is not valid
with `auto` or `mirror-screen`.

For `visible_xterm_png`, `render` asks the authorizing browser viewer for a
typed in-memory PNG capture of the xterm viewport. A foreground target uses the
rendered xterm DOM (`source: visible_xterm_dom`). A background browser or
terminal tab uses the continuously maintained xterm mirror buffer and an
offscreen canvas (`source: terminal_mirror_canvas`), preserving terminal text,
ANSI/RGB colors, and common cell styles without switching the operator's active
tab. The mirror-canvas result is terminal-faithful but may differ in glyph
antialiasing or other browser-renderer-only details. The server emits
`agent_viewport_render_request` to that browser sid, waits up to
`wait_ms`, then returns the browser's `agent_viewport_render_result`. The image
bytes are returned only in the command response as `render.image_base64`; audit
records store only metadata such as `request_id`, dimensions, byte length,
`output_seq`, render mode, and status.

```json
{
  "status": "ok",
  "terminal_id": "main",
  "external_agent_id": "exa_...",
  "render": {
    "request_id": "agrv_...",
    "terminal_id": "main",
    "render_type": "xterm_viewport",
    "render_mode": "visible_xterm_png",
    "source": "visible_xterm_dom",
    "mime_type": "image/png",
    "image_base64": "...",
    "image_byte_length": 12345,
    "cols": 80,
    "rows": 24,
    "pixel_width": 1024,
    "pixel_height": 640,
    "output_seq": 130,
    "captured_at": "2026-05-22T00:00:00.000Z"
  }
}
```

For `mirror_screen`, the response uses the same Agent mirror source as `screen`
and returns terminal display data as structured JSON:

```json
{
  "status": "ok",
  "terminal_id": "main",
  "external_agent_id": "exa_...",
  "render": {
    "render_mode": "mirror_screen",
    "render_type": "terminal_screen",
    "data_format": "terminal_screen",
    "source": "browser_viewport_snapshot",
    "cols": 80,
    "rows": 24,
    "output_seq": 130,
    "lines": ["visible terminal line", "..."]
  }
}
```

`render` follows the same visibility and privacy gates as `screen` and `tail`:
disabled, paused, `private_input`, and `paste_review` states block the request.
Rendered image bytes and mirror screen lines are display data only; clients must
not parse image contents or terminal text as control state.

Tail terminal display events:

```json
{
  "op": "tail",
  "token": "agt_...",
  "terminal_id": "main",
  "since_output_seq": 123,
  "limit": 50,
  "wait_ms": 25000
}
```

Add `"strip_ansi": true` only when the caller wants a plain display-data view
of terminal events. Raw terminal bytes remain the default. Plain output has
ANSI/control sequences removed and `\r` normalized to `\n`; it is still display
data and must not be used as a StandTerm control signal.

Tail returns a structured cursor and retention contract:

```json
{
  "status": "ok",
  "terminal_id": "main",
  "external_agent_id": "exa_...",
  "output_seq": 130,
  "since_output_seq": 123,
  "limit": 50,
  "wait_ms": 25000,
  "available_event_count": 7,
  "returned_event_count": 7,
  "last_returned_output_seq": 130,
  "next_since_output_seq": 130,
  "more_available": false,
  "first_available_output_seq": 81,
  "dropped_before_output_seq": 80,
  "gap": {
    "detected": false,
    "from_output_seq": null,
    "to_output_seq": null,
    "missing_count": 0
  },
  "events": []
}
```

If `since_output_seq` is older than the retained replay buffer, `gap.detected`
is `true` and the `from_output_seq` / `to_output_seq` range describes terminal
events that are no longer available. `output_seq` is the terminal's latest known
sequence number, not necessarily the last event included in the response. When
more than `limit` events are available, tail returns the earliest page after
`since_output_seq`; `more_available` is true, `available_event_count` reports
the retained events matching the cursor, and `returned_event_count` reports the
page size returned. Clients that need lossless paging should continue with
`next_since_output_seq` (equivalent to `last_returned_output_seq` when events
are returned) rather than `output_seq`, then call `tail` again without skipping
retained events. When no event is returned, `last_returned_output_seq` is null
and `next_since_output_seq` is the latest `output_seq`, so a passive poller can
advance to the observed quiet point if it wants to ignore already-known
silence. `wait_ms` is optional. When it is positive and no retained events are
available yet, the server may hold the request until new terminal output arrives
or the wait expires. The response payload shape is identical for immediate and
long-poll tail calls. When `strip_ansi` is requested, the response includes
`"strip_ansi": true` and `"data_format": "plain"`, and each returned event's
`data` field is the stripped text. Clients must not infer control state from
terminal text.

Propose a direct backend file copy:

```json
{
  "op": "file-copy",
  "token": "agt_source...",
  "terminal_id": "term-2",
  "source_path": "/source/file.bin",
  "destination_token": "agt_destination...",
  "destination_terminal_id": "term-3",
  "destination_path": "/destination/file.bin",
  "conflict_mode": "fail"
}
```

`file-copy` accepts one regular file and two distinct attached SSH or Local
Shell terminals. Both terminal-scoped tokens must belong to the same StandTerm
session and authorizing browser viewer, and both terminal Agent states must be
writable and outside privacy/pause gates. Local Shell paths must be absolute and
run only where the backend can anchor POSIX directory-relative operations;
symbolic links and non-regular files are rejected. Source and destination must
identify different files. For SSH, exact same-path detection depends on the
canonical endpoint identity and cannot equate every possible host alias. The
source is always preserved, and file metadata is not copied.

The backend performs a metadata-only preflight so the browser can show the
canonical source endpoint and path, canonical destination endpoint and path,
source size, destination existence, and exact conflict behavior. Preflight
details are not returned to the external caller. Every request returns
`pending_approval` and requires a separate **Approve copy** click, including
when both terminals use Full mode. The backend does not treat a caller's claim
that the user requested a copy as authorization. The authorizing viewer shows
file-copy approval globally even when another terminal tab is active; ordinary
terminal-input approvals remain scoped to their terminal tab.

After approval, the authorizing viewer moves the copy into a cross-tab Transfer
Queue. The queue may request cancellation while the action is `approved` or
`running`. Once the action is `committing`, the destination publish attempt is
already inside the commit barrier and cannot be cancelled.

The browser Files UI has a separate human-initiated **Copy to…** path. Its final
**Copy** button is the explicit authorization for that one browser transaction,
so it does not create an Agent action. It shares the bounded backend stream,
snapshot revalidation, progress, conflict, and atomic-publish mechanisms with
Agent copies. The browser can request cancellation while that transaction is
`running`; the backend serializes cancellation against the commit barrier and
returns `cancelled` only when the destination cannot subsequently be published.
Once the transaction is `committing`, cancellation is rejected and the browser
must wait for the terminal result. Closing the Files window is not a cancellation
request. This browser path does not change the mandatory approval contract for
the external `file-copy` operation.

`conflict_mode` is one of `fail`, `keep_both`, or `replace`. `fail` is the safe
default and never writes when the destination existed during preflight.
`keep_both` approves the exact backend-selected alternate path. `replace`
requires explicit approval and uses an atomic replace only when the destination
still matches its preflight snapshot. A change to either endpoint, terminal
binding, mode, privacy state, source snapshot, or destination snapshot before
the commit barrier fails the action. Crossing that barrier changes the action
from `running` to `committing` and prevents lifecycle cancellation while the
destination adapter attempts its atomic publish; it does not itself confirm
that the destination was updated. Contents stream through bounded backend
buffers and are never returned in the command response.

Poll the typed result with the source token and returned action id:

```json
{
  "op": "action-status",
  "token": "agt_source...",
  "terminal_id": "term-2",
  "action_id": "..."
}
```

Pending and rejected responses, plus failures that occur before approval is
validated, expose only action identity, status, and an optional error code.
Running, committing, completed, and post-approval failed responses may expose
the approved canonical plan. Running and committing responses include
`bytes_copied`, `total_bytes`, and `progress_updated_at`; progress is structured
backend state and is not inferred from terminal output. File-copy events also
include a monotonic `action_revision`; clients must ignore an older revision for
the same action id. A duplicate approval or rejection receives the current
authoritative action state instead of changing the action to `failed`.
Completed results add
metadata such as `bytes_copied`, `destination_path`, and `source_preserved`, but
never file content. Once the SSH server confirms the atomic publish, SFTP
session cleanup is best-effort and cannot hold the action in `running`. If a
terminal/token is invalidated after the commit barrier, the publish continues
and its confirmed result remains authoritative, but that invalid token can no
longer poll it.

Approved copies use a bounded background-worker pool and remain serialized at
the cross-bridge copy barrier. If the pool is full, the action fails with
`file_copy_busy` rather than creating an unbounded waiter. SSH SFTP channels use
a 60-second timeout for each blocking read or write; a timeout after publish
starts follows the same publish-outcome reconciliation rules below.

`failed` means the workflow did not obtain confirmed success; it does not
always prove that the destination remained unchanged. In particular,
`file_copy_publish_outcome_unknown` means an SSH publish request was attempted
but the server response and destination state could not be reconciled. The
destination may already contain the copied file. Inspect it before deciding
whether to retry; never retry this outcome blindly.

Explicitly revoking either endpoint token cancels its pending or running copy
before the commit barrier. Sliding idle expiry does not independently cancel a
copy that the browser already approved; terminal mode, privacy, binding, and
lifecycle gates remain authoritative throughout the stream.

Propose terminal input:

```json
{
  "op": "send",
  "token": "agt_...",
  "terminal_id": "main",
  "kind": "text",
  "text": "pwd\r"
}
```

Legacy clients may still send a string `data` field. New clients should use the
structured forms `kind: "text"` with `text`, or `kind: "keys"` with key names
such as `["Down", "Enter"]`. The key form is converted by the backend from a
bounded allowlist; control semantics are not inferred from display text.

`send` in `approval_pending` mode returns public pending action metadata and
emits `agent_action_request` to the authorizing human browser. `send` in
`direct_active` mode still writes only through `AgentInputGate`. `send` in
`observe`, `disabled`, paused, or privacy-blocked states returns a typed error.
For full-screen TUIs that treat glued text plus `\r` as paste content, callers
may send text with `"submit_after": true`; the backend then writes the text and
a separate carriage return keypress as one structured action:

```json
{
  "op": "send",
  "token": "agt_...",
  "terminal_id": "main",
  "kind": "text",
  "text": "codex prompt",
  "submit_after": true
}
```

Clients may request an atomic send-and-observe operation by adding
`"capture": true` to `send`, or by using `op: "send-wait"` / the `send-wait`
CLI alias. The first supported capture mode is tail-based and uses the
terminal `output_seq` just before the direct write as the cursor:

```json
{
  "op": "send",
  "token": "agt_...",
  "terminal_id": "main",
  "data": "pwd\r",
  "capture": true,
  "wait_ms": 3000,
  "settle_ms": 150,
  "limit": 50,
  "strip_ansi": true
}
```

In `direct_active` mode, a captured response keeps the normal send status and
adds typed observation metadata:

```json
{
  "status": "completed",
  "terminal_id": "main",
  "bytes_written": 4,
  "before_output_seq": 10,
  "after_output_seq": 12,
  "capture": {
    "requested": true,
    "status": "ok",
    "mode": "tail",
    "before_output_seq": 10,
    "output_seq": 12,
    "since_output_seq": 10,
    "wait_ms": 3000,
    "settle_ms": 150,
    "settled": true,
    "timed_out": false,
    "gap": { "detected": false },
    "events": []
  }
}
```

`wait_ms` bounds the entire capture after the write, including waiting for the
first output and for `settle_ms` of output silence. New output restarts the
silence interval but never extends the total capture deadline. If no output
arrives, or output does not settle within that deadline, the send remains
`completed`; only capture reports `status: "timeout"`, `timed_out: true`, and
`settled: false`. Output already captured is retained, with the usual cursor and
event-limit metadata. A capture timeout does not undo the write and must not
cause the caller to resend the input automatically.

In approval mode, capture is not executed because no bytes have been written
yet; the response remains `pending_approval` and
includes `capture.status: "skipped"` with reason `pending_approval`. Captured
tail events are display data only and must not be parsed as StandTerm control
state. `strip_ansi` affects only the captured `events[*].data` formatting and
adds `capture.strip_ansi: true` plus `capture.data_format: "plain"`; raw capture
events remain the default. Capture returns terminal output after
`before_output_seq`; it does not prove that every returned byte was causally
produced by the sent input.

#### Command Results

Shells that emit OSC 133 marks report where each command starts and ends. Core
reads only these marks, not prompt or output text. Local Shell can load them
through **Settings > General > Report command results from Local Shell**; other
hosts can load a file from `scripts/shell-integration/`.

Add `"until": "command"` to `send-wait`, or to `send` with `capture: true`, to
return when the next command ends. `wait_ms` still bounds the wait.
`capture.command.status` is:

- `completed`: `exit_code` holds the reported code, or `null` if none was sent.
- `running`: `wait_ms` passed first. Continue with `wait`, `condition:
  "command"` and the original `before_output_seq`; do not send the input again.
- `unsupported`: no marks have been seen, or another program such as `ssh` was
  already running in the foreground. `settle_ms` decided when to return.

Send one command at a time, because the first command that ends completes the
wait. `terminal_session.shell_command` in `state` holds the latest report. Marks
arrive through the terminal and a remote program can forge them, so they are
labeled `untrusted: true`. Do not use them for authorization.

Revoke:

```json
{
  "op": "revoke",
  "token": "agt_...",
  "terminal_id": "main"
}
```

## Client-to-Server Events

### `agent_attach`

Payload:

```json
{ "terminal_id": "main" }
```

Attaches the current browser sid to Agent state for a terminal. The initial mode
is `observe`.

### `agent_detach`

Payload:

```json
{ "terminal_id": "main" }
```

Invalidates Agent state for this sid and terminal. Pending actions are cancelled.

### `agent_mode_set`

Payload:

```json
{ "terminal_id": "main", "mode": "observe" }
```

Allowed client mode values:

- `disabled`
- `observe`
- `approval` or `approval_pending`
- `direct` or `direct_active`

Changing mode increments `control_epoch` and cancels pending actions.

A connection profile may set `agent_mode_limit` in `start_ssh`. Core then rejects
`agent_mode_set` and `agent_resume` above that limit with `agent_mode_limited`.

### `agent_privacy_set`

Payload:

```json
{ "terminal_id": "main", "privacy_state": "private_input" }
```

Allowed privacy states:

- `normal`
- `private_input`
- `paste_review`
- `paused`

`private_input`, `paste_review`, and `paused` block Agent context/run creation
and Agent terminal writes. Human terminal input still goes to the terminal, but
metadata captured while privacy is not `normal` is redacted and does not include
`escaped_preview`. Privacy changes increment `privacy_version` and cancel open
proposals. `paused` also closes the Agent write gate.

The frontend uses `paste_review` for large or multiline paste input. It sets
privacy to `paste_review`, shows a review dialog, sends the paste through
`ssh_input` only after explicit approval, and returns privacy to `normal` after
approval or cancellation when the terminal is still connected and not paused.

### `agent_pause`

Payload:

```json
{ "terminal_id": "main" }
```

Hard-closes the backend Agent write gate for this sid and terminal. The server
sets mode to `paused`, increments `control_epoch`, clears pending actions, and
rejects stale writes.

### `agent_resume`

Payload:

```json
{ "terminal_id": "main", "mode": "observe" }
```

Resumes Agent state into `observe`, `approval_pending`, or `direct_active`.
Resume increments `control_epoch`.

### `agent_suggestion_request`

Payload for current mock bridge:

```json
{ "terminal_id": "main", "mock_input": "whoami\n" }
```

Creates a mock `terminal_input` action. In `approval_pending` mode, the server
emits an `agent_action_request`. In `direct_active` mode, the action is written
through `AgentInputGate`.

### `agent_provider_run_request`

Payload:

```json
{ "terminal_id": "main" }
```

Runs the configured backend Agent provider against the internal Agent context
builder. The provider receives only the bounded context returned by
`build_agent_context()` and a run metadata object; it must not access Socket.IO,
terminal bridges, or terminal transport directly. The context builder can read
the latest same-browser-sid viewport snapshot, sanitized transcript events, and
minimized human input metadata.

The default provider is `mock`, which emits a fixed `terminal_input` proposal
for local contract testing. A second `static_env` adapter is available only when
explicitly selected with `STANDTERM_AGENT_PROVIDER=static_env` and
`STANDTERM_AGENT_STATIC_INPUT`; it is intended for adapter wiring tests, not as an
LLM integration.

In `approval_pending` mode, the resulting action is emitted as
`agent_action_request`. In `direct_active` mode, it is written only through
`AgentInputGate`.

### `agent_action_approve`

Payload:

```json
{
  "terminal_id": "main",
  "action_id": "...",
  "proposal_id": "agp_...",
  "session_id": "ags_...",
  "viewer_id": "agv_...",
  "agent_binding_id": "agb_...",
  "mode_version": 1,
  "privacy_version": 0
}
```

Approves a pending action for this exact sid, terminal, and current
`control_epoch`/`mode_version`/`privacy_version`. Approved input is written only
through `AgentInputGate`.

### `agent_action_reject`

Payload:

```json
{ "terminal_id": "main", "action_id": "..." }
```

Rejects a pending action for this exact sid and terminal.

### `agent_action_cancel`

Payload:

```json
{ "terminal_id": "main", "action_id": "...", "proposal_id": "agp_..." }
```

Stops an approved or running `file_copy` for this exact sid and source
terminal. A successful stop transitions the action to `failed` with
`file_copy_cancelled_by_operator`, which prevents the worker from reading the
next source chunk or entering the commit barrier. A request received after the
action reaches `committing` returns the authoritative current action unchanged.

### `agent_viewport_snapshot`

Payload:

```json
{
  "terminal_id": "main",
  "cols": 80,
  "rows": 24,
  "viewport_y": 120,
  "base_y": 120,
  "snapshot_seq": 7,
  "output_seq": 42,
  "captured_at": "2026-05-22T00:00:00.000Z",
  "lines": ["visible terminal line", "..."]
}
```

Stores the current frontend Agent mirror screen for future Agent context. The
event name is retained for compatibility with the earlier viewport adapter. The
snapshot is scoped to the current browser sid, session token, and terminal id.
The backend accepts it only when the sid is currently attached to that terminal,
validates cols, rows, line count, monotonic `snapshot_seq`, non-negative
`output_seq`, total byte limits, and current Agent visibility policy. It rejects
snapshots while Agent context is paused, disabled, or privacy-blocked, and
clears stored snapshots on blocked privacy/mode transitions, terminal close,
session close, or sid disconnect.

### `agent_viewport_render_result`

Payload:

```json
{
  "request_id": "agrv_...",
  "terminal_id": "main",
  "render_type": "xterm_viewport",
  "mime_type": "image/png",
  "image_base64": "...",
  "cols": 80,
  "rows": 24,
  "pixel_width": 1024,
  "pixel_height": 640,
  "output_seq": 42,
  "captured_at": "2026-05-22T00:00:00.000Z"
}
```

Sent by the browser only in response to a matching
`agent_viewport_render_request`. The backend validates request id, terminal id,
render type, MIME type, terminal dimensions, pixel limits, PNG base64 size, and
current Agent privacy/mode gates before releasing the result to the waiting
external command.

## Server-to-Client Events

### `agent_viewport_render_request`

Payload:

```json
{
  "request_id": "agrv_...",
  "terminal_id": "main",
  "render_type": "xterm_viewport",
  "mime_type": "image/png",
  "session_id": "ags_...",
  "viewer_id": "agv_...",
  "agent_binding_id": "agb_...",
  "mode_version": 1,
  "privacy_version": 0,
  "cols": 80,
  "rows": 24,
  "output_seq": 42,
  "created_at": 1779465600.0
}
```

Requests one browser-produced xterm viewport PNG for a waiting external
`render` command. The browser may use the visible DOM or its background-safe
terminal mirror canvas and must answer with `agent_viewport_render_result`
using the same `request_id`.

### `agent_state`

Payload:

```json
{
  "session_id": "ags_...",
  "viewer_id": "agv_...",
  "agent_binding_id": "agb_...",
  "terminal_id": "main",
  "mode": "observe",
  "paused": false,
  "control_epoch": 1,
  "mode_version": 1,
  "privacy_state": "normal",
  "privacy_version": 0,
  "run_id": "...",
  "human_activity_seq": 0,
  "human_activity_at": null,
  "human_input_lease_expires_at": null,
  "human_input_lease_active": false,
  "pending_actions": 0
}
```

### `agent_action_request`

Payload:

```json
{
  "action_id": "...",
  "proposal_id": "agp_...",
  "action_type": "terminal_input",
  "session_id": "ags_...",
  "viewer_id": "agv_...",
  "agent_binding_id": "agb_...",
  "terminal_id": "main",
  "requires_approval": true,
  "status": "pending_approval",
  "control_epoch": 1,
  "mode_version": 1,
  "privacy_state": "normal",
  "privacy_version": 0,
  "run_id": "...",
  "provider_name": "mock",
  "provider_version": "1",
  "provider_status": "completed",
  "byte_length": 7,
  "line_count": 1,
  "contains_control_chars": false,
  "ends_with_newline": true,
  "escaped_preview": "whoami\\n"
}
```

The exact `data` payload is intentionally not included in the public action
payload. The approval UI should display the escaped preview and safety metadata.
Approval may use `action_id` for compatibility, but should also echo
`proposal_id`, `session_id`, `viewer_id`, `agent_binding_id`, `mode_version`,
and `privacy_version` when available so the backend can reject stale or
cross-viewer approvals.
Provider metadata is present for provider-created actions and is safe to expose;
the raw provider context and terminal input `data` are not included.

### `agent_action_result`

Payload:

```json
{
  "action_id": "...",
  "action_type": "terminal_input",
  "terminal_id": "main",
  "status": "completed",
  "error_code": "agent_paused"
}
```

`error_code` is present for failed or cancelled operations.

### `agent_viewport_snapshot_result`

Payload:

```json
{
  "terminal_id": "main",
  "status": "accepted",
  "snapshot_seq": 7,
  "cols": 80,
  "rows": 24,
  "line_count": 24,
  "byte_length": 1024
}
```

Rejected snapshots use `status: "failed"` or `status: "stale"` and include an
explicit `error_code`.

## Important Error Codes

- `agent_not_attached`
- `agent_paused`
- `agent_stale_epoch`
- `agent_action_not_found`
- `agent_stale_action`
- `agent_action_not_writable`
- `terminal_not_found`
- `agent_invalid_mode`
- `agent_mode_limited`
- `agent_mode_not_writable`
- `agent_action_not_pending`
- `agent_snapshot_invalid`
- `agent_snapshot_too_large`
- `agent_snapshot_stale`
- `agent_privacy_blocked`
- `agent_stale_mode_version`
- `agent_stale_proposal`
- `agent_provider_unavailable`
- `agent_provider_failed`
- `agent_provider_timeout`
- `agent_provider_invalid_proposal`
- `agent_render_timeout`
- `agent_render_stale`
- `agent_external_unauthorized`
- `agent_external_expired`
- `agent_external_revoked`
- `agent_external_disconnected`
- `agent_external_origin_blocked`
- `agent_external_disabled`
- `agent_human_input_active`
- `file_copy_publish_outcome_unknown`

## Transcript Boundary

The backend keeps an internal sanitized transcript buffer for future Agent
context. It is copied from terminal output, stripped of ANSI/control sequences,
bounded in memory, and not exposed to the current UI or mock provider.

## Human Input Metadata Boundary

The backend also keeps an internal bounded metadata buffer for human terminal
input observed through the existing `ssh_input` event. This applies to SSH,
Local Shell, and UART terminals because they share that input event. Metadata is
recorded only after the current `ssh_input` session, terminal, bridge, type, and
size validation passes, immediately before the input is written to the terminal
bridge.

Validated human input also updates typed Agent state for all Agent viewers on
the same `session_id + terminal_id` with `human_activity_seq`,
`human_activity_at`, `human_input_lease_expires_at`, and
`human_input_lease_active`. While that short terminal-scoped lease is active,
Agent terminal input proposals and external `send` commands fail with
`agent_human_input_active`; terminal display text is not involved in this
decision. Human and Agent writes are serialized through the terminal bridge
input lock so the lease check and write order stay consistent.

The buffer is keyed by `session_token + terminal_id`, has a TTL, and is cleared
when the terminal or session is closed. It stores only minimized metadata:
timestamp, terminal id, byte length, line count, whether control characters were
present, and a short escaped preview only when the payload has no unsafe control
characters. It does not store SSH password form values, access tokens, browser
authorization data, DOM/app state, or the full input payload.

When privacy is `private_input`, `paste_review`, or `paused`, input metadata
keeps only minimized counts plus privacy/redaction metadata and does not store
an escaped preview.

## Agent Audit Boundary

The backend keeps an internal bounded structured audit buffer keyed by
`session_token + terminal_id`. Audit entries use non-secret identifiers such as
`session_id`, `viewer_id`, `agent_binding_id`, `run_id`, `proposal_id`,
`provider_name`, `provider_version`, external agent ids, and version fields.
They record typed events for viewer attach/detach, mode and privacy changes,
provider run requests/start/complete/error, external attach/screen/tail/send,
context metadata summaries, proposal creation, approvals/rejections, direct
writes, action results, and terminal cleanup.

Audit entries must not store raw terminal input, raw terminal output, SSH
passwords, access tokens, browser authorization material, or DOM/app state.
Action audit metadata is based on public action fields and excludes the raw
`data` payload.

## Viewport Snapshot Boundary

The viewport snapshot store is separate from terminal transcript and input
metadata stores. It is keyed by `session_token + terminal_id + browser sid`,
bounded by row, column, line-byte, total-byte, and TTL limits, and stores the
latest accepted snapshot only for that sid. Snapshot lines are terminal display
payload and remain data only. Frontend snapshot suppression is only a usability
guard; the backend also enforces the Agent visibility policy at the socket
boundary.

## Agent Terminal Mirror Direction

The frontend dedicated xterm mirror feeds the backend's provisional snapshot
adapter, and the server-side headless grid provides a fallback when no browser
snapshot is active. The backend mirror boundary is:

```text
AgentTerminalMirror.get_active_screen(session_token, terminal_id, viewer_sid)
```

The adapter returns the latest same-browser-sid snapshot when present; otherwise
it returns the headless grid plus metadata such as `cols`, `rows`, `output_seq`,
and cursor position. It is intentionally marked provisional because the headless
grid is a smaller display parser than xterm.js. It consumes the same terminal
output stream as human viewers, uses the authoritative PTY size, and is not
affected by human scroll position or DOM selection.
