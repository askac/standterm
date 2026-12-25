# StandTerm User Guide

[Back to StandTerm](../README.md) · [Desktop setup](../desktop/README.md)

Detailed setup, connection and configuration instructions for StandTerm Core.
Run commands from the repository root unless a section says otherwise; inline
file paths are relative to that root.

Start with [Quick Start](#quick-start), [SSH routes](#ssh-jump-routes),
[Files](#standterm-files), [agent setup](#agent-and-external-agent-mirror),
or [configuration](#configuration).

## Quick Start

Install and run on macOS, Linux, or WSL:

```bash
curl -fsSL https://raw.githubusercontent.com/askac/standterm/main/install.sh | bash
```

By default this installs into `./standterm` under the current directory.

Install into a specific directory:

```bash
curl -fsSL https://raw.githubusercontent.com/askac/standterm/main/install.sh | bash -s -- --dir ~/standterm
```

Install and run on native Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/askac/standterm/main/install.ps1 | iex
```

By default this installs into `.\standterm` under the current PowerShell
directory.

Install into a specific Windows directory:

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/askac/standterm/main/install.ps1))) -Dir "$HOME\standterm"
```

Manual setup:

```bash
git clone https://github.com/askac/standterm.git
cd standterm
./run.sh
```

Native Windows:

```bat
git clone https://github.com/askac/standterm.git
cd standterm
run.bat
```

Open the Access URL printed by the launcher. It includes a one-process access
token in `?token=...`; after the browser creates a session cookie, StandTerm
redirects to `/`.

Use `./run.sh --force` or `run.bat --force` to rebuild dependency checks after
pulling large changes.

The optional Tk access window checks backend status in a background worker, so
slow Windows-to-WSL connections do not block its event loop during polling.
Only one status request runs per window; closing the window does not wait for
that request or shut down the server. Authentication, instance checks, URL
fallback order, and the existing offline-close policy are unchanged.

## What It Does

An optional [Electron desktop evaluation](../desktop/README.md) can launch its own
backend and open a standalone window without manual token entry. It retains
Core browser settings and keys per origin and backend mode, and is intended
for local evaluation. About shows Desktop and Core versions separately;
the Core version is maintained in `core_version.py`.

- Runs SSH, Telnet, Local Shell, and UART sessions inside browser terminal tabs.
- Supports multiple persistent terminal tabs while the server process is alive.
- Provides StandTerm Files for direct SSH and supported Local Shell sessions,
  including upload, download, rename, carefully confirmed permanent deletion,
  and explicit cross-tab file copies.
- Opens URLs and image links in an in-page overlay, and can pop a terminal into
  system Picture-in-Picture when the browser supports it.
- Provides Windows Terminal-inspired themes, IBM 5153 colors, 256-color, and
  true-color terminal output through vendored xterm.js assets.
- Uses browser authorization for non-loopback WSL access to host-local resources
  such as Local Shell and UART.
- Includes an Agent panel that gates agent writes through explicit typed state,
  privacy modes, and human-input leases.
- Exposes a loopback-only External Agent Mirror for local CLI agents through
  typed JSON commands, structured screen renders, optional browser viewport PNG
  renders, tail polling, and a short-lived bearer-token handoff file.

## Why AI Agents Use StandTerm

StandTerm is an agent-ready terminal for human-in-the-loop automation. A human
operator keeps the real browser terminal, while a local AI agent can observe,
wait, type, and recover through typed control APIs.

Common agent workflows include:

- supervised SSH and sudo workflows where the operator keeps credential prompts
  in the real terminal;
- automation with no agent or runtime installed on the target, using an existing
  shell, TUI, REPL, UART/serial console, BBS, or legacy Unix session;
- long-running build, deploy, package-manager, or firmware tasks that use
  structured observation and typed waits instead of brittle screenshot polling
  as the primary control loop.

See [Agent Workflow Stories](#agent-workflow-stories) for concrete examples.

### Featured Field Story

**[I Built a FreeBSD Package Worker Through a Terminal I Did Not Own](https://askac.github.io/standterm/stories/freebsd-build-worker/)** is a 20,000-word,
first-person agent case study of a real human-in-the-loop terminal workflow. It
follows an operator and a local coding agent as they create an on-demand native
FreeBSD Hyper-V build worker, preserve unpublished Git state, migrate packages
and reusable agent skills without copying credentials, authenticate headless
CLIs, and design an acknowledged UDP boot beacon with Hyper-V KVP fallback.

The story shows the actual terminal topology: a StandTerm SSH tab to the legacy
FreeBSD source host, a StandTerm PowerShell Local Shell tab containing SSH and
`su` to the build worker, and a StandTerm WSL Bash tab for the local coding
agent. Read the [static page source](../site/stories/freebsd-build-worker/index.html)
or visit the [StandTerm Stories site](https://askac.github.io/standterm/).

## Platform Support

| Platform | Launcher | Python venv | Notes |
| --- | --- | --- | --- |
| WSL2 | `./run.sh` | `tools/.venv_wsl` | Opens the WSL IP URL in Windows; non-loopback access auto-enables HTTPS. |
| macOS | `./run.sh` | `tools/.venv_macos` | Enable Remote Login only if you want localhost SSH access. |
| Linux | `./run.sh` | `tools/.venv_linux` | Uses `xdg-open` when available. |
| Windows | `run.bat` | `tools\.venv` | Uses native Python, pywinpty for Local Shell, and pyserial for UART. |

WSL UART access to Windows `COMx` ports uses a Windows Python helper venv at
`tools/.venv_win` when `python.exe` is available from WSL.

## Requirements

- Python 3.10+
- Git for the one-line installer
- OpenSSH server only when you want SSH access to localhost
- A modern browser with WebCrypto for WSL browser authorization

The launchers create and maintain their own repo-local virtual environments.
Agent and coding-assistant Python guidance is in `docs/venv_prompt.txt`.
On macOS/Linux/WSL, if `run.sh` cannot find a suitable `python3`, either create
the expected launcher venv manually (`tools/.venv_macos`, `tools/.venv_linux`,
or `tools/.venv_wsl`) or rerun with:

```bash
STANDTERM_PYTHON=/path/to/python3 ./run.sh --force
```

On Ubuntu 24.04 LTS and similar Debian/Ubuntu/WSL systems, minimal Python
installs may not include venv support. If the installer or launcher reports
missing system packages, install them with apt:

```bash
sudo apt update
sudo apt install -y git python3 python3-venv python3-pip
```

The launchers install `requirements.txt` into the repo-local venv and verify
that the active Python can import the required packages before starting.

On native Windows, install Git and Python first if they are not already on PATH:

```powershell
winget install --id Git.Git -e
winget install --id Python.Python.3.12 -e
```

Reopen PowerShell after installing them so `git` and `python` are available.

## Tests

After the launcher has created the repo-local venv, run the headless smoke suite
with that venv Python:

```bash
tools/.venv_wsl/bin/python scripts/run_smoke_tests.py
```

On native Linux, use `tools/.venv_linux/bin/python` instead. The smoke runner
compiles the main Python entry points and runs the backend, REPL/CLI, and rsfile
smoke tests. On macOS, use `tools/.venv_macos/bin/python`; on native Windows,
use `tools\.venv\Scripts\python.exe`. Browser smoke tests require Playwright
browser setup and remain a separate manual check:

```bash
tools/.venv_wsl/bin/python tests/agent_browser_smoke.py
```

On Windows, or from WSL with Windows PowerShell interop enabled, the proxy
bypass helper has an isolated registry smoke test that does not modify the real
Internet Settings key:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File tests\windows_proxy_bypass_smoke.ps1
```

## Terminal Backends

StandTerm has four terminal backends:

- `ssh`: Connect to any reachable SSH server.
- `telnet`: Connect directly to a device Telnet console without an OS Telnet
  client. Choose UTF-8, Big5, or Latin-1; on WSL, Advanced can use the Windows
  network when the Windows TCP helper is available. Telnet sends data in plaintext.
  History and saved profiles work as they do for SSH, and **Settings > Telnet
  profiles** edits, reorders, and deletes them. Advanced options, saved with each
  profile, help with older or unusual devices:
  - **Terminal type**: The name reported to the device. Display stays xterm-compatible.
  - **Enter key sends**: `CR LF` by default. Try `CR` if each Enter counts twice.
  - **Backspace key sends**: Choose `BS (^H)` if Backspace prints `^?` or does nothing.
  - **Local echo**: Shows typed text until the device echoes it. Leave it off if
    characters appear twice.
  - **Option negotiation**: Choose **Wait for the server** for raw TCP or serial
    consoles that show stray characters on connect.
  - **Keepalive**: Sends a Telnet no-operation command when idle.
- `local_shell`: Start a shell on the StandTerm host when the browser is local or
  explicitly authorized. On WSL, the UI lets you choose `bash`, `cmd.exe`, or
  `powershell.exe`; `bash` is the default.
- `uart`: Open a serial port such as `COM3`, `/dev/ttyUSB0`, `/dev/ttyACM0`, or
  `/dev/cu.usbserial-0001`.

Local Shell is selected by default when the browser is allowed to access
host-local resources, but no shell starts automatically. Use the UI's connect
button for the selected backend. A connection type you choose stays selected when
Core refreshes its policy or serial-port list. Closing a connected tab asks for
confirmation because it ends that session.

Local Shell processes keep the broadly compatible `TERM=xterm-256color` and
also receive `COLORTERM=truecolor` plus `TERM_PROGRAM=StandTerm`. This advertises
xterm.js 24-bit color support without requiring a less widely installed terminfo
entry. SSH sessions continue to request the compatible `xterm-256color` PTY;
remote environment-variable propagation remains controlled by the SSH server.

On POSIX hosts with `infocmp` and `tic`, Local Shell adds RGB flags to a private
copy of the effective `xterm-256color` terminfo entry. This lets ordinary `tmux`
clients detect truecolor without changing your tmux configuration or installed
terminfo database. Explicit `TERMINFO` / `TERMINFO_DIRS` overrides are preserved;
missing tools or compilation errors retain the normal shell environment. The
private entry remains in temporary storage for detached processes to use.
Native Windows shells do not use this overlay.

StandTerm also answers XTVERSION as `StandTerm(<core version>)` and XTGETTCAP
queries for `TN` / `name`, `Co` / `colors` (256 indexed colors), `RGB` (8 bits
per component), and `Tc`. These replies do not advertise unsupported clipboard,
extended-keyboard, or margin capabilities.

Remote tmux 3.4 does not discover RGB from these queries. On such hosts, use
`tmux -T RGB` (or `tmux -T RGB attach` for an existing session). For tmux 3.2+
you can instead opt into `set -as terminal-features ',xterm-256color:RGB'` in
your own tmux configuration and reattach. That setting applies to every client
using that TERM, including other terminal applications. StandTerm does not
modify remote configuration or install remote terminfo automatically.

Windows Local Shell uses pywinpty 3.0.5 to avoid the fixed per-read delay in
the older 2.x backend. The launchers refresh dependencies when `requirements.txt`
changes; an existing running server must be restarted to use the new dependency.
SSH and local-shell output use bounded reads with idle waits, keeping input
responsive without imposing a timed delay on each available output chunk.

Clipboard paste, including the terminal's right-click Paste action, preserves
xterm's bracketed-paste mode and normalizes line endings. Multi-line or large
text still requires review. Clipboard ESC characters become visible `␛` characters
before review, so pasted text cannot supply its own bracketed-paste terminator.
Normal terminal key sequences, including Windows/Linux Ctrl+V, are unchanged.

Terminal tabs use a turquoise light and tinted background while their minted
external-agent token is valid, and dim turquoise when it expires. The tooltip
states the token status; tab labels include remaining idle seconds, for example
`SSH - vax (123)`. Expiry hides the countdown but retains the dim tint. The color
does not mean an agent is currently executing.
Revocation, invalidation, or disabling access removes the tint, and connection
warnings take priority. Background tabs update without opening the Agent panel.
The **🤖 Authorize agent** action is the leftmost action in the right-side tab tools.
It applies the permission selected in **Settings > General > Agent access** to
the active terminal, waits for Core to confirm it, and mints a standard token.
The default is **Direct input + token**. The smaller 🤖 button on a tab or pane asks
for confirmation before it newly grants direct input. The tab-row Create token and Create
token 3× buttons remain beside Pause Agent when the Agent panel is hidden, and always target the active
terminal; compact windows keep those actions in the Agent panel.

**Find, copy and keyboard control**

- **Find in terminal** in the right-click menu, or `Ctrl+Shift+F` (`Cmd+F` on
  macOS), searches the active terminal's retained output. Enter moves to older
  matches and Shift+Enter to newer ones. Escape closes the search bar.
- **Copy** in the right-click menu, `Ctrl+Shift+C` or `Ctrl+Insert` copies the
  current selection unchanged. On Windows and Linux, `Ctrl+C` also copies a
  selection and clears it. Press it again, or without a selection, to interrupt.
  On macOS, use `Cmd+C` to copy. `Ctrl+C` always sends an interrupt.
- Programs such as vim, tmux and many full-screen tools handle the mouse
  themselves. Hold Option on macOS or Shift on Windows and Linux while dragging
  to select text in them.
- `Ctrl+Alt+PageUp` and `Ctrl+Alt+PageDown` switch tabs. Desktop also accepts
  `Ctrl+Shift+Tab` and `Ctrl+Tab`, which browsers reserve for their own tabs.
- Tab, arrow, Home, End and Enter keys work on terminal tabs, connection types,
  Settings sections and the right-click menu. On a focused terminal tab, Delete
  closes it. Escape closes Settings and the right-click menu.
- **Settings > General > Scrollback lines** keeps 1,000 lines by default and up
  to 50,000. Higher values use more memory in every tab. Older lines that were
  already removed cannot be recovered by raising it. Agent observation keeps its
  own history and is not affected.

**Settings > General > 🌐 Language/語言** selects English, Traditional
Chinese (Taiwan), Simplified Chinese, Japanese or Korean for the browser interface, including access and device recovery,
Agent permissions and approvals, connection/profile/route editors, settings,
tunnels, Files, and terminal popup/PiP controls. Terminal content, copyable
commands, plugin labels, technical validation errors and raw diagnostics retain
their original text. Native Desktop menus and windows are outside this coverage.
After you
save a different language, StandTerm asks whether to reload the page now.
Reloading keeps terminals connected and shows their recent output again, but
stops the page's temporary SSH tunnels, Agent access and file transfers. If you
cancel, the page changes the next time it loads. Other areas remain in English.
**Save preferences** stores the General and Appearance preference fields.
Other settings have separate actions. Closing Settings with changed preference
fields asks before discarding them. While Settings is open, keyboard input stays
out of the terminal behind it. After confirmation, **Reset preferences** restores
all browser preference defaults and reloads the page, losing unsaved edits and
stopping this page's temporary SSH tunnels. Saved SSH profiles, history and keys,
and the Agent panel position remain stored.

**Settings > General > Show images in local shells (experimental)** enables SIXEL
and iTerm2 inline images emitted by shell programs. It defaults to on; saving
applies to all local shell tabs. Images also appear in Agent viewport PNG captures.
The remote option is disabled and defaults to off. Kitty graphics, clipboard image
attachments and uploads are not part of this experiment. A shell that runs `ssh`
still counts as a local shell tab. Image size and storage are limited per renderer.
Run `bash scripts/image-check.sh` inside a Local Shell tab for a visual test card;
use `--protocol sixel` or `--protocol iterm2` to check either protocol separately.
Inside tmux, native SIXEL needs a tmux build with SIXEL support and may be rescaled
to match tmux's window/client cell sizes. The check script wraps iTerm2 PNG output
in tmux passthrough and reserves its rows using the client cell height. This requires
`set -g allow-passthrough on` in your tmux configuration.

**Allow agents to show images** enables a separate page preview in Core and
Desktop. It defaults to off; select Large, Medium or Small and save. Local scripts
can then send PNG/JPEG images with `scripts/image_preview.py`, without an Agent
token or terminal input. The panel replaces its previous image without resizing
or focusing the terminal. Close the panel to dismiss it, or turn the setting off
to stop receiving. All opted-in, authorized pages on this Core receive previews;
images are not retained across page reloads. See the
[example skill](examples/standterm-external-agent-skill/SKILL.md#show-an-image-to-the-operator)
for the helper command and limits.

Server runtime settings use individual **Apply** buttons. Their changes are shared
across the Core instance and last until Core restarts. Connection defaults do not
alter existing connections.
The [translation guide](translations.md) and
[localization plan](agent_ui_review_plan.md) describe the review workflow;
the [browser acceptance record](browser_ui_acceptance.md) defines the
tested scope and retained raw data.

This development build also enables an **experimental IME positioning PoC**:
the composition overlay follows its starting input line during terminal redraws.
It is not yet qualified with real Windows/macOS candidate windows. See
[PoC scope, fallback behavior, and manual checks](ime_anchor_poc.md).

Backend plugin policy, start form metadata, and runtime defaults are documented
in `docs/backend_plugin_contract.md`.

The WSL Local Shell selector is WSL-only. Native Windows keeps using the native
launcher shell selection, and native Linux/macOS use the process `SHELL` value or
`/bin/sh`.

Useful launcher options:

```bash
./run.sh --default-connection local_shell
./run.sh --force-connection ssh
STANDTERM_HOST=127.0.0.1 STANDTERM_PORT=5000 ./run.sh
```

## Browser-managed SSH Profiles And Keys

Quick Connect can load saved SSH profiles and the six most recent successful
SSH targets. Use **Settings > SSH profiles** to create, update, reorder, or
delete profiles and to clear history. Direct entries expose their single node
in the first level: host, port, username, **Use key**, public key copy and host
identity. **Save** stores the name, node and referenced key together. **Add jump
node…** carries unsaved fields and temporary keys into the full route editor;
cancelling returns to the unchanged Direct draft. Shared nodes in other entries
remain unchanged by default.

Multi-node entries show names, ordering and full route summaries in the first
level. **Save** stores the name and AI agent settings. **Edit connection…** opens
all nodes in a separate editor; **Save route** stores all node and referenced
key changes for the next connection. **New profile** starts an inline draft from
the current SSH tab's target, or Quick Connect when no SSH tab is connected.
Switching tabs or connections clears the previous edit selection.
Profiles and history stay in the current
browser and never store passwords. In Direct connect, **Save connection profile** saves the
profile and its referenced browser key when **Connect** is pressed, before SSH
starts. A failed connection does not undo that explicit save. History records
only successful connections and does not implicitly save a profile or private key.

For an unknown remote SSH host, its login card shows the SHA256 host-key
fingerprint before authentication. Verify it independently and choose **Trust and continue**
to continue on that connection. A changed key shows both saved and received fingerprints and
requires explicit replacement; **Cancel** is the default. Open **Host identity**
in Direct connect or a route node to inspect its saved fingerprint. **Forget saved
fingerprint…** removes that identity after an inline confirmation that defaults
to **Keep fingerprint**. This takes effect immediately, even if route editing is
later cancelled. Existing
connections remain open. These actions edit the Core execution account's
`~/.ssh/known_hosts`, shared with other SSH clients; they do not delete browser
authentication keys. Special policy records and symlinked files require manual
management. The existing localhost key setup behavior is unchanged.

Use **Host identity** to assign an optional **Host key alias** when
different locations use the same IP and port. Each alias has its own saved trust
identity; it does not change the network address. A blank alias keeps the normal
host/port identity. Saved profile names do not create separate trust identities.

SSH and Telnet profiles have two settings for AI agents:

- **Notes for AI agents**: Authorized agents receive this text when they connect
  to the tab, for example “Cisco IOS, run `terminal length 0` first.” Notes are
  guidance only. Do not enter passwords.
- **Agent permission limit**: **No limit** (default), **Approval required** or
  **Read only**. Core rejects a higher permission, and **Authorize agent** uses
  the limit instead of a higher default. The limit applies to connections that
  use the profile, not to other connections to the same host.

Changes apply to the next connection, including **Reconnect**.

### SSH Jump Routes

Quick Connect has two exclusive panes: **Direct connect** keeps the usual host,
port, username, optional password, and direct History & Profiles picker;
**Saved routes** selects a saved path and shows its jump count and full endpoint
sequence. Expanding one collapses the other. Each keeps its own selection and
draft. The Connect button uses the expanded pane; an empty or invalid route
cannot connect. Completing an edited route selects Saved routes without replacing
the Direct connect fields.

StandTerm supports up to **three jump hosts plus the final target**, equivalent
to an ordered SSH `-J` route. Open **Saved routes > Edit route...** to start with a
Target card. Existing routes show compact summaries; click a summary to edit one
node at a time. **Add jump node** inserts and opens a card immediately before the
Target. Cards connect from **Core** top to bottom; drag a card's handle or use the
**↑** / **↓** buttons to change the order. All cards can move, and the last card always
becomes the **Target**. Add and arrange cards before filling them in; **Done**
checks the completed route for invalid fields, cycles and the jump limit, opening
the card that needs correction. An Entry
name is optional and defaults to the final username and host. Each node has
an always-visible **Use key** checkbox, a single-line read-only public-key field,
and a Copy button. Direct connect uses the same controls: selecting Use key dims
and disables its password field. Turning it off dims the public-key field while
keeping the public key available to copy.

An exact saved key reference takes precedence; otherwise a single compatible key
for the host, port and username is displayed automatically. Multiple candidates
require a choice. Selecting **Use key** with no compatible key creates a temporary
Ed25519 key. Its public key can be copied immediately to `authorized_keys`. A
compatible saved key does not prove that the remote account has installed it;
server fingerprints are still checked separately during SSH login.

The connection-preparation editor ends with a **Save route** checkbox, **Cancel**,
and **Done**. Done retains only
the connection draft. **Connect** saves the route and referenced temporary keys
together only when Save route is selected; otherwise they remain temporary.
Cancelling an editor discards changes made since opening it. Temporary private
keys never enter IndexedDB and are lost when their browser context is discarded.
The **Temporary key** label makes this visible before copying a public key.

After **Connect**, the connection form becomes a per-site login view with a
**Core → Node 1 → … → Target** progress line. Completed nodes turn green and
collapse; the current node expands when it needs a password or host-key confirmation,
while later nodes stay collapsed. Route passwords are entered here; Direct
connect also accepts an optional password before starting. A rejected password can be retried at the same
node without reconnecting completed jump hosts. The Target shows **OK** only
after its terminal opens. **Cancel connection** closes the entire pending route;
switching tabs preserves its progress without moving focus to a background prompt.
Passwords are never saved in profiles or history.

Only Entries appear in the picker. Each Entry points to an independently stored
chain of nodes. Under **Advanced node settings**, **Reference route after this node** shares existing nodes;
**Copy route after this node** creates independent nodes. **Only this Entry**
copies the necessary prefix when editing a shared node. **Apply node edits to all
references**, under **Advanced sharing**, deliberately changes shared nodes;
the editor lists affected Entries. Reordering or removing cards changes only the
current Entry, even when node edits apply to all references.
Removing a node from an Entry or deleting an Entry does not recursively delete
shared nodes. Node credentials keep stable identities across copying and
reordering. Turning Use key off removes its authentication reference but retains
the credential for reuse at the same endpoint. Older profile-owned keys remain
supported: other routes must release their references before the owning profile
can be deleted or its key rebound.

Cycles are rejected by node ID, including cycles beyond the supported hop count.
Repeating an IP is allowed. For `A → B → C → B`, the editor offers `A → B` (remove
the loop) and `A → B → C` (stop before the back edge), with each final endpoint
shown explicitly. A repair creates a copy for the current Entry after review;
it never silently changes the target or cuts another Entry's shared links.

Every hop verifies its host key before authentication. Intermediate servers need
SSH TCP forwarding; they do not need StandTerm. Hostnames after the first hop are
reached from the previous server. There is no direct fallback if a jump fails.
Localhost reached through a jump uses ordinary fingerprint confirmation, not the
Core host's localhost key setup. Terminal, Files, and Agent Tunnel all use the
final SSH transport. **Cancel connection**, closing the tab, closing all tabs,
or disconnecting the initiating browser cancels pending hops.

After a connected terminal ends, its tab shows why and offers **Reconnect** for
the same connection, or **Edit details** to load it into the form. Reconnect
starts a new session through the usual host-key and login checks; it does not
restore programs from the old one. Passwords are not kept, so StandTerm asks for
them again. The last connection is kept only until the page reloads. Core sends
an SSH keepalive to every hop after 30 idle seconds.

Routes and keys are read from one IndexedDB snapshot for each connection attempt.
Concurrent settings saves reject stale revisions. Migration preserves the old
direct-profile record for older Core installations; subsequent route edits use
independent version 2 records. Exports include the nodes reachable from saved
Entries and recent history. Settings imports create fresh Entry/node IDs and
leave imported browser-key authentication unresolved until a key is selected.
Passwords are never saved. Private keys never enter portable route data or exports;
saved non-extractable CryptoKeys live only in the separate browser key store.
History retains temporary-key authentication as unresolved, without persisting
the temporary key ID. History writes wait for pending SSH attempts to finish so
they do not invalidate another tab's signing request.

A saved profile can explicitly generate an Ed25519 key with **Use browser key
authentication**. The private `CryptoKey` is non-extractable and stays in that
browser's IndexedDB. Copy the displayed OpenSSH public key to the remote
account's `~/.ssh/authorized_keys`, then select the exact saved profile in Direct
Connect. **Use key** remains optional for a direct target; jump routes select
authentication separately for each node. Browser
key authentication is allowed only from loopback or an authorized HTTPS browser.

During authentication, Python sends the SSH challenge to the initiating browser
and receives only its Ed25519 signature; the private key is never sent to the
StandTerm Python process. A changed host, port, or username disables the profile
key binding. Deleting or unlinking a legacy keyed profile permanently deletes its
profile-owned key; independently created node credentials are retained. These keys are protected from export, but they are not hardware
keys: script running in the same browser origin could still request signatures.

### Why This SSH Architecture Matters

| Design choice | Practical advantage |
| --- | --- |
| Non-extractable browser-owned private key | Private key bytes do not cross the browser boundary or enter Python memory, configuration files, settings exports, or terminal payloads. |
| Explicit key creation and per-node authentication | Users create keys in a node or saved profile; each node chooses its authentication, while Direct connect keeps an optional **Use key** control. |
| Typed, short-lived signing requests | Each request is bound to the initiating browser connection, terminal, attempt, node, credential or profile, key, public-key fingerprint, and challenge hash. Expired, replayed, stale, or mismatched responses fail closed. |
| Exact host, port, and username binding | Editing a Quick Connect target cannot silently reuse a profile key for another SSH account or endpoint. |
| Standard OpenSSH Ed25519 public key | The remote host only needs the copied key in `authorized_keys`; it does not need StandTerm, a browser component, or an agent. |
| Separate settings and key stores | Profiles, history, and browser preferences remain portable while private keys and key identifiers stay local to the browser that created them. |

The signing path keeps authentication authority narrow. Paramiko passes an SSH
challenge to StandTerm's browser-key adapter. StandTerm emits a structured
request only to the browser connection that started that terminal. The browser
validates the active connection and exact credential or profile binding before signing, then
returns a 64-byte Ed25519 signature. Python verifies that signature against the
key's public key before returning it to Paramiko. The browser uses a bounded
relative signing window, while Python enforces the authoritative monotonic
deadline, so Windows/WSL wall-clock skew cannot invalidate a fresh request. A
browser disconnect, timeout, changed connection draft, or stale terminal start
cancels the path without falling back to a password automatically.
Browser-side rejection details are sanitized and length-limited before they are
returned with the connection failure.

### StandTerm Files

For a connected SSH or supported Local Shell tab, use the folder button in the
status bar, the terminal context menu, or the folder button in Terminal
Picture-in-Picture. StandTerm uses Document Picture-in-Picture when available,
or a separate browser popup for terminals and Files when it is unavailable
(including Safari). Allow popups for StandTerm. The fallback action is labeled
**Pop out terminal**; an ordinary browser popup is not guaranteed to stay on top.
When opened from a floating terminal, the terminal returns to its tab before the
window switches to Files. Closing the floating window restores the terminal.

Files browses one directory at a time and supports manual path navigation,
drag-and-drop upload, explicit download, rename, and permanent deletion.
Selecting a file only highlights it and prepares the available actions; it does
not start a download. Upload conflicts offer **Keep Both** or atomic
**Replace**. Delete uses two distinct confirmation steps with deliberately
separated actions.

Choose **Copy to…** on a selected file to slide out a destination browser. Pick
another connected SSH or Files-capable Local Shell tab, browse to the target
directory, choose the destination name, and press **Copy**. That final browser
click is the human authorization for this copy. The backend streams the file
between the two live endpoints with structured progress and an atomic publish;
the source is preserved. While streaming, **Cancel copy** stops the transaction
before the destination is published. Once the status changes to publishing, the
atomic commit barrier has been crossed and cancellation is no longer possible.
Keep Files open for the final result; closing the system PiP window does not
cancel the backend transaction. Agent-initiated copies use the same bounded
transfer core but still require their separate, fresh **Approve copy** decision.
After approval, progress moves to the cross-tab **Transfer Queue** between Files
and Settings. It can stop a running copy, and finished entries disappear after
about ten seconds.
If the backend cannot determine whether an SSH publish succeeded, inspect the
destination before retrying; a blind retry may duplicate or replace a file that
was already published.

Each tab represents its direct backend endpoint. Files does not follow a nested
interactive SSH session shown inside a terminal or recursively browse directory
trees. Local Shell Files is enabled only where StandTerm can use anchored POSIX
file operations; unsupported platforms show the capability as unavailable.

Existing-file source actions use short-lived opaque references and transfer
tickets bound to the browser session, socket, terminal, and live backend bridge.
Requested browse, upload, and copy destinations use structured paths and names
that the backend canonicalizes, validates, and rechecks before publish.
Downloads, copies, and file actions accept regular files only; symbolic links
and other non-regular entries are rejected.

**Settings > General > Import & Export** transfers browser preferences, Agent
panel position, SSH profiles/routes and history in a versioned JSON envelope
containing a Base64 ZIP archive. Import applies the valid preferences and panel
position supplied by the file, retaining values that were not supplied. Imported
SSH profiles and nodes receive new IDs; existing profiles and their key bindings
remain unchanged. Importing the same file again creates additional profiles.
History appends imported entries after existing entries and retains the first
six, without deduplication.

SSH keys, key bindings, passwords, browser authorization identity, access tokens
and runtime diagnostics are excluded from exports. Imported browser-key routes
need a key selected again; existing browser key records remain intact. Successful
import reloads the page to apply preferences and stops this page's temporary SSH
tunnels. The confirmation describes these effects before any import writes.

SSH settings are committed before browser preferences. If a later preference
write fails, the error reports that SSH settings were already saved. Check the
stored settings before importing again to avoid duplicate profiles; the import
does not roll back or retry automatically.

## Browser Authorization And HTTPS

When StandTerm listens on a non-loopback address, HTTPS is enabled by default so
modern browsers can use WebCrypto for browser authorization. SSH, Telnet, Local
Shell, and UART only bypass browser authorization for true loopback clients by default.
WSL host/NAT client IPs must authorize the browser unless you explicitly trust
that WSL network with `STANDTERM_TRUST_WSL_CLIENT_IPS=1` or explicitly allow the
specific remote backend.

On WSL, the default bind is `0.0.0.0` so Windows browsers can reach the WSL
server IP. Use `STANDTERM_HOST=127.0.0.1` when you only need loopback access.

When the WSL Access URL uses a private address such as `172.x.x.x`, StandTerm
checks the current Windows system proxy before opening the browser. If needed,
it temporarily adds only that Access Host to the Windows proxy bypass list and
restores the previous list when the launcher exits. Set
`STANDTERM_WINDOWS_PROXY_BYPASS=off` to disable this behavior. If StandTerm is
forcibly terminated, review the Windows proxy bypass list before the next run.

On WSL, the browser authorization gate provides a StandTerm CA download link in
its manual authorization help. Import `standterm-local-ca.crt` into Windows
Trusted Root Certification Authorities to trust the generated WSL IP certificate.

To authorize a browser from the WSL IP URL:

1. Copy a Browser Authorization URL from the launcher TUI (`a`) or access window.
   The URL is minted only when copied, is valid for the current `app.py` process,
   and expires quickly if unused.
2. Open that URL in the browser you want to authorize.
3. If the page is not trusted, open the manual authorization help, download the
   StandTerm CA, and import it into Windows Trusted Root Certification Authorities.
4. StandTerm writes the matching `browser-authorize_*.json` into `authorized/`
   and accepts it automatically. If automatic authorization is unavailable, use
   the authorization gate's manual download fallback. After the file is moved to
   `authorized/`, the page detects and accepts it automatically.

Accepted browser keys are stored in `authorized/browsers.json`. Delete that file
or remove an entry to revoke access.

### Platform Session Recovery

StandTerm can register a platform passkey backed by Windows Hello, Touch ID, or
another browser-supported platform authenticator. The passkey restores the
`HttpOnly` cookie for the live backend session for which it was most recently
armed after a browser loses its cookie; it does not expose or persist the
access token or session token.

WebAuthn requires a hostname-based relying-party ID. An IP URL such as
`https://172.x.x.x:5000` cannot register or use platform recovery. On the same
Windows or macOS host, open the launcher-provided `localhost` Access URL
instead, such as `https://localhost:5000` for the default WSL setup or
`http://localhost:5000` for a native loopback-only server. For access from
another device, use a stable hostname with trusted HTTPS.

To enable recovery:

1. Sign in through the stable hostname Access URL.
2. Open **Settings > Server > Platform session recovery**.
3. Select **Register platform passkey** and complete the system verification
   prompt.
4. If a later backend process must be authorized again with the access token,
   select **Arm existing passkey** before relying on recovery for that live
   process.

When the session cookie is missing, select **Verify with device**
on the Access Required page or in the **Restore StandTerm access** dialog. Recovery succeeds
only while that session remains active in the same `app.py` process. A backend
restart, expired session, closed terminal bridge, or disconnected remote host
cannot be reconstructed by the passkey.

Credential IDs, public keys, counters, and non-secret authenticator metadata are
stored separately in `authorized/session_recovery_credentials.json`. Platform
private keys remain in the authenticator. Use **Revoke recovery** to remove the
server-side credential records; the operating system may retain its passkey.
Synced platform passkeys may be available on other devices, so the feature is
described as platform recovery rather than a guaranteed hardware-bound device
identity.

For multiple Windows browsers connecting to WSL, open the full Access URL
printed by `run.sh` in each browser, including `?token=...`. Copying the
post-redirect `/` URL from one browser to another does not carry access.

Certificate private keys are stored outside Windows-mounted repo paths by
default when needed so `chmod 600` works. Set `STANDTERM_CERTS_DIR` to override the
certificate directory.

## UART Notes

Native Windows, macOS, and Linux use pyserial discovery. WSL lists Windows
`COMx` ports through Windows APIs and WSL-local serial devices such as
`/dev/ttyUSB0` through pyserial. Windows `COMx` access is bridged through the
Windows Python helper venv; WSL-local `/dev/...` devices are opened from the WSL
Python environment.

UART access follows the same local-client/browser-authorization gate as Local
Shell unless `STANDTERM_ALLOW_REMOTE_UART=1` is set.

## User SSH Tunnels

After connecting an SSH tab, open **Tunnels** to create temporary TCP forwards
without reconnecting. Choose a direction, listening port, target host and target
port; listening port `0` lets the operating system choose an available port.
Each tunnel shows its assigned port, state, active connections and byte counts
to and from the target. Remote rows identify the requested listener address;
they do not verify the SSH server's actual listening interfaces.
**Stop** stops forwarding and closes its connections while keeping SSH, Files
and other tunnels available. **Listening** confirms the forward is ready to
accept connections; target-service failures appear when a client connects.
If a request times out, its result is unconfirmed. Refresh status before deciding
whether to retry; the UI does not automatically resend start or stop requests.
Stopping does not wait for the SSH server to confirm remote listener removal.

| Direction | Listener | Target is reached from |
| --- | --- | --- |
| Local (`-L`) | Core host's `127.0.0.1` | Final SSH host |
| Remote (`-R`) | Requested on final SSH host's `127.0.0.1` | Core host |

For example, local port `8080` to target `127.0.0.1:80` makes the SSH host's web
service available at `http://127.0.0.1:8080` on the Core host. A remote forward
with those ports makes the Core host's port `80` available from the SSH host's
port `8080`. Here, **Core host** means where the Core process runs: WSL when
started by `run_wsl.bat`, even if the Desktop window runs on Windows. Target
hostnames are resolved on the side shown in the table. Jump routes use the final
SSH connection, including routes with three jump hosts.

These controls require an authenticated browser viewer. External-agent commands,
helpers and skills cannot create, inspect or stop user tunnels. Tunnels stop when
SSH closes or their creating viewer disconnects, including page reload or loss
of its Core connection. Closing only the Tunnels dialog keeps them running.
They are not saved or restored automatically. A tab allows up to eight user
tunnels, with eight simultaneous connections per tunnel and 32 shared with Agent
Tunnel on its SSH transport.

User tunnels require SSH TCP forwarding support but no remote StandTerm helper,
Python or listener-inspection tool. Local listeners bind only to `127.0.0.1`.
Remote forwards request that address and reject peers with non-loopback source
addresses; the SSH server controls the actual listening interfaces. A server
configured with `GatewayPorts yes` can bind more broadly than requested. Use
`GatewayPorts no` or `clientspecified` when the listener itself must stay on
loopback. Generic tunnels do not inspect or change server configuration.

The target may be Core or an Agent HTTP endpoint. TCP forwarding grants no API
access by itself: the endpoint's authentication and tab permissions still apply.
**Agent Tunnel** remains the managed preset that prepares helpers, grants and
Agent Info, and verifies the remote listener. Its low privilege comes from its
scoped HTTP API and grants; generic TCP forwarding does not reproduce that setup.

## SSH Agent Tunnel

On a connected SSH tab, **Agent Tunnel** can provision remote Agent access
without reconnecting the terminal. Use each tab's Agent Panel to enable access
and choose its permission, then choose **Start / Renew Access**. The tunnel
automatically includes tabs enabled later in the same browser viewer; there is
no second selection list. You can also start with no enabled tabs. Give the
resulting **Copy Prompt** text to the agent running on that SSH host. It uses the same skills,
Python helpers, discovery, and per-tab permissions as a local external agent,
including normal file-copy approval between two authorized tabs.

The dialog shows the remote **Agent Info URL** with **Copy URL** and **Copy
Prompt** actions. **Agent connection** appears in the toolbar only after that
SSH tab's tunnel is ready, and opens the same prompt and activity information.
The URL's `127.0.0.1` belongs to the SSH host. Paste the prompt
to the agent there; it identifies the SSH host and tab and includes the existing skill and discovery
command and asks the agent to run `hello` for each intended tab. Local token
minting is not required: Start creates separate grants for Agent-enabled tabs.

**Check Tunnel** checks the remote listener, helper bundle, and connection to
this Core instance again. A failed check stops the tunnel and revokes its grants.
The verification timestamp records the last successful check;
each tab separately shows **waiting for agent** until Core receives an
authenticated request through this tunnel. **Last authenticated request** is a
historical timestamp, not a continuous connection indicator. **Refresh Status**
reloads the current grants and activity without renewing their tokens.
On an active tunnel, **Start / Renew Access** updates grants without repeating
those checks or reinstalling helpers. It replaces invalid grants; valid tokens
keep their existing expiry. Use **Check Tunnel** to verify the path
again. Closing the dialog keeps the tunnel running.

The SSH host needs Python 3.9+, SFTP, remote forwarding, and a way to inspect
its listener bindings. Core supports Linux `/proc/net`, FreeBSD `netstat` JSON,
and `lsof` (including macOS). Hosts are not rejected during preparation based
on their OS name; setup fails when a required capability or verification is
unavailable. Helpers are clients of the same HTTP API on every host.
Core verifies the actual listener is loopback-only and checks the complete
helper and skill bundle before showing usable Connect Info. OpenSSH
`GatewayPorts yes` is rejected; use `no` or `clientspecified`. Helpers and secret
handoffs live in a private temporary directory on the SSH host. The tunnel
exposes only scoped Agent discovery and commands over HTTP inside SSH.

Disabling or pausing access in Agent Panel immediately restricts remote access.
**Start / Renew Access**, a new Enable, or an explicit browser Create token can renew
expired or revoked grants. Reading info, checking the tunnel, ordinary mode
changes, and resume do not renew invalid grants. **Stop Tunnel**, SSH disconnect, or browser viewer disconnect
revokes this tunnel's grants and pending input without revoking local agents.
Stopping preserves the SSH terminal and Files connection. An interrupted
command is never replayed automatically. If SSH is already unreachable, remote
temporary files may remain; their tokens are invalid. Reconnecting requires a
new tunnel and Connect Info. SSH jump routes use the final host as the tunnel carrier.

## Agent And External Agent Mirror

The browser Agent panel is an operator gate around typed terminal actions. It
tracks mode, privacy state, viewer binding, terminal binding, human-input
leases, and a runtime event trail. Agent writes go through the same backend input
gate as human-approved actions.

The External Agent Mirror lets local tools such as Codex CLI control an attached
terminal through loopback HTTP JSON. The external agent cannot create terminal
connections, receive operator-entered password prompts, read Flask/browser
access tokens, approve its own proposals, or bypass Agent mode and privacy
gates.

Typical local flow:

1. Launch StandTerm and open the browser.
2. Connect a terminal.
3. Choose **🤖 Authorize agent** to apply the saved permission and mint a standard
   token for that terminal in one action. The default is **Direct input + token**.
4. For another permission or a 3x-idle token, use the browser Agent panel.
   When the Agent panel is hidden, the same actions are available in the status
   bar for the active terminal.
5. On a local tab, open **Agent connection** in the toolbar. **Copy URL** provides the
   local Agent Info URL; **Copy Prompt** includes the skill, discovery
   command, and instructions to run `hello` for each intended tab. Give this to
   the agent running in the Core host environment (WSL when Core runs in WSL).
   The dialog shows each tab's last authenticated request to confirm access.

Reading or copying a prompt does not mint tokens. The single **Agent connection**
button chooses the environment from the active tab: local tabs
show Core host information; SSH tabs show that host's information after **Agent
Tunnel** is ready. The dialog identifies where to run the agent. This choice
does not narrow access to one tab; permissions still follow Agent Panel.

Startup writes a tokenless bootstrap file in the per-user External Agent runtime
directory:

```text
standterm_agentinfo.json
```

StandTerm also serves the same sanitized payload at the loopback-only
`/agentinfo` URL printed in the startup banner. External agents should fetch
that URL first. The runtime file and platform-specific current-instance pointer
are fallbacks when the URL is unavailable. The payload includes launch paths,
runtime paths, loopback endpoints, CLI/script
paths, status hints, and recommended commands, but it does not include bearer
tokens, browser access tokens, terminal display content, cookies, or session
IDs.

Token minting writes an instance-scoped latest-token handoff and stable
per-terminal handoffs under the same per-user runtime directory:

```text
<runtime-root>/<server-instance>/standterm_external_agent_handoff.json
<runtime-root>/<server-instance>/standterm_external_agent_handoffs/terminal-<terminal-id-hash>.json
```

Linux and WSL prefer `$XDG_RUNTIME_DIR/standterm`, which is normally a tmpfs and
avoids writes to a checkout on a Windows-mounted drive. Linux falls back to
`<system-temp>/standterm-<uid>`. Native Windows uses
`%LOCALAPPDATA%\StandTerm\runtime`, and macOS uses
`~/Library/Caches/StandTerm/runtime`. Set `STANDTERM_AGENT_RUNTIME_DIR` to use an
explicit per-user runtime location, including a Windows RAM disk. Runtime files
are removed on graceful shutdown; tokens are invalid after server restart even
if a crash leaves a stale file behind.

These files contain bearer tokens with sliding idle timeouts. A standard mint
uses five idle minutes by default; the optional 3x mint uses fifteen. **Settings >
General > Token lifetime** selects the lifetime used by **Authorize agent**;
**Until the tab closes** has no idle limit, and the tab shows **(∞)**. Each valid
external-agent command extends its token by the selected idle duration. Tokens
are still invalidated by terminal close, browser Agent detach/disconnect,
server restart, or explicit revoke. Do not commit these files, paste them into
logs, or expose them outside the StandTerm host.

For long passive monitoring, such as watching a remote build or compile, prefer
`agent_repl.py`; it keeps one long-poll tail session alive and sends a hidden
`heartbeat` by default. One-shot clients can call `heartbeat` directly. Display
polling with `screen` or `tail` is for observing output, not required for token
renewal.

External clients do not have to run from the StandTerm launch directory. The
cross-platform connection contract is the loopback command URL, bearer token,
terminal id, and TLS mode (`--ca-file` for verified HTTPS or `--insecure` only
for local loopback testing). The top-level handoff remains a backward-compatible
pointer to the latest minted token. For multi-terminal work, select the matching
token through fresh agentinfo and a structured terminal id instead of racing
that latest pointer:

```bash
<python-from-startup-banner> scripts/agent_cli.py --agentinfo <agentinfo-url-from-startup-banner> <tls-args-from-startup-banner> --terminal term-2 hello
<python-from-startup-banner> scripts/agent_cli.py --agentinfo <agentinfo-url-from-startup-banner> <tls-args-from-startup-banner> --terminal term-3 hello
```

Agentinfo contains only terminal ids and local handoff paths; bearer tokens stay
inside the per-terminal files. Explicit `--url`, `--token`, and `--terminal`
fields remain the cross-platform option when the caller cannot access those
local files.

External-agent commands are loopback-only: even when the browser uses a WSL or
LAN URL, the handoff `url`, `transport.command_endpoint`, and generated CLI
commands use loopback for the command endpoint. The browser-facing address is
recorded separately as `browser_url`.

Start here with the active Python path printed by the StandTerm startup banner:

```bash
<python-from-startup-banner> scripts/agent_cli.py --agentinfo <agentinfo-url-from-startup-banner> <tls-args-from-startup-banner> discover
<python-from-startup-banner> scripts/agent_cli.py --handoff <runtime-handoff-path-from-agentinfo> hello
<python-from-startup-banner> scripts/agent_cli.py --handoff <runtime-handoff-path-from-agentinfo> render --mode mirror-screen
<python-from-startup-banner> scripts/agent_cli.py --handoff <runtime-handoff-path-from-agentinfo> send --text $'pwd\r'
<python-from-startup-banner> scripts/agent_shcmd.py --handoff <runtime-handoff-path-from-agentinfo> "pwd"
<python-from-startup-banner> scripts/agent_scp.py --agentinfo <agentinfo-url-from-startup-banner> --terminal term-2 --destination-terminal term-3 /source/file.bin /destination/file.bin
<python-from-startup-banner> scripts/agent_repl.py --handoff <runtime-handoff-path-from-agentinfo> --enter cr
```

`--agentinfo` is tokenless bootstrap data. Helpers use it for launch paths,
loopback URL, terminal id, TLS CA, and either the explicit terminal's stable
handoff or the backward-compatible latest handoff when present. Commands that
read or write terminal state still need a minted external-agent token from a
token-bearing handoff or explicit `--token`.
The `send --text $'pwd\r'` example uses Bash quoting; on Windows shells, use
`--stdin` or `agent_jsonl.py` for portable line breaks.
For one-line shell checks in an already-attached shell terminal,
`agent_shcmd.py` wraps `send-wait`: the command and output remain visible in the
browser terminal for a human operator, while the helper returns captured
terminal output as stdout. Use `--json` when an agent needs a structured
`status`, `stdout`, and capture state. This is a terminal helper, not a
subprocess exec API, and it does not provide separate stderr.

### Command Results

Agents can wait for a command to end and read its exit code when the shell
reports them. Without this, they can only wait for output to pause.

- **Local Shell**: Turn on **Settings > General > Report command results from
  Local Shell**. It is off by default and applies to new bash (4.4 or newer), zsh
  and PowerShell connections. Your own startup files still load.
- **SSH hosts**: Copy `standterm.bash`, `standterm.zsh` or `standterm.ps1` from
  `scripts/shell-integration/` to the host and load it at the end of `~/.bashrc`,
  `~/.zshrc` or `$PROFILE`, for example `. ~/standterm.bash`. Shells that already
  send OSC 133 marks need no change.
- **Other devices**: Switches, VAX/VMS and cmd.exe do not report results.

`agent_shcmd.py --json` returns the result in `capture.command`. A remote program
can forge these marks, so treat the exit code as a hint.

**Output an agent can read back** in the same settings keeps about 200 KB, 1 MB or
4 MB per terminal. It does not change your own scrollback. The size applies to
new connections and uses Core memory.

### File Copies and Agent Tools

`agent_scp.py` copies one regular file through the StandTerm backend between
any two attached SSH or Local Shell terminals. Both terminals need separately
minted external-agent tokens from the same browser session. Every copy opens a
dedicated browser approval card showing the backend-canonical source,
destination, size, and conflict behavior; Direct input mode does not bypass this
per-operation approval. File-copy approval appears even when a different
terminal tab is active, while ordinary command approvals remain terminal
scoped. When a command proposal waits outside the visible Agent panel, its tab
shows **!**, the panel button of that tab reads **Review approval**, and the page
title starts with **Approval needed**. Approved copies expose typed byte progress through the browser card and
`agent_scp.py`. Execution runs as a backend background action; use
`agent_scp.py --no-wait` and `agent_cli.py action-status` for an explicitly
non-blocking query workflow. Background workers are bounded; `file_copy_busy`
is a terminal action result and does not authorize a rescue-path fallback. The
safe default is `--conflict-mode fail`; use
`keep-both` or `replace` only when the requested behavior is intentional. Local
Shell paths must be absolute and currently require POSIX directory-relative
file operations. File contents stream through bounded backend
buffers and are not typed through the terminal or returned to the agent. If an
SSH publish returns `file_copy_publish_outcome_unknown`, inspect the destination
before retrying because the server may already have completed the atomic rename.

For manually authorized rescue work on minimal POSIX systems,
`sh scripts/base64d_probe.sh` reports available decoders and checks binary byte
output with `cksum` or `od`. `sh scripts/base64d.sh 'AP8K' > output.bin` decodes
one Base64 argument using shell builtins, including NUL bytes. It validates the
entire argument before emitting output, accepts whitespace, and limits each
input line to 4096 characters. Use small chunks; shell argument limits still
apply. The probe needs a writable `${TMPDIR:-/tmp}` and creates a private
temporary directory. These are standalone utilities, not an automatic
`agent_rsfile.py` fallback; transfer verification and overwrite decisions remain
the caller's responsibility.

Prefer the exact absolute commands printed by the StandTerm startup banner. They
use the active runtime Python, platform-appropriate quoting, and the generated
local CA path when StandTerm is serving HTTPS with its local development
certificate.

Full CLI, REPL, JSONL, MCP, render, wait, send-capture, and sequence details are
in `docs/agent_socket_contract.md`. See
[Local Agent Skill Examples](#local-agent-skill-examples) for reusable skills.

## Agent Workflow Stories

StandTerm is useful when an AI agent should help with terminal work but should
not own the session, receive credential prompts or browser/session tokens, or
install anything on the target. Terminal output should still be treated as
sensitive display data.

For a complete field account rather than a short pattern, read the featured
[FreeBSD Hyper-V package-worker story](https://askac.github.io/standterm/stories/freebsd-build-worker/).
It documents the operator/agent boundary, nested terminal layers, failed
attempts, transfer verification, device-code authentication, temporary-key
cleanup, headless IP discovery, and the claims that remain unproven until the
first full manual build.

**Credential-bound production SSH and sudo.** Example: update packages on a
FreeBSD host through `sudo pkg upgrade` from an existing SSH terminal. The
operator handles SSH keys, password prompts, 2FA, and `sudo` authentication in
the real browser terminal. When local policy allows timestamp reuse, the
operator can authenticate sudo in the same session with a harmless command such
as `sudo -v`. The agent can then run operator-reviewed diagnostics, log
collection, service checks, or narrowly approved maintenance commands while the
target sees ordinary terminal input and the session stays visible and
interruptible.

**Serial consoles and recovery menus.** Routers, switches, development boards,
lab devices, and firmware recovery environments often expose only a UART/COM
port or a menu-driven setup shell. The operator confirms device identity and
risky prompts, then the agent assists with repetitive network settings,
bootloader variables, diagnostics, or recovery commands. Resets, flashing,
factory defaults, and bootloader writes remain human-approved steps because
serial consoles often provide little or no safety boundary.

**Interactive TUIs and long-running jobs.** Package managers, firmware tools,
database consoles, editors, pagers, BBS sessions, and remote builds mix progress
output, prompts, redraws, and quiet periods. Agents can use typed events and
wait states first, while `screen` and `render` remain inspection tools for
visual terminal state.

Across these workflows, agents should branch on typed API fields, keep local
handoff tokens private, and let the operator approve privileged or irreversible
steps in the real terminal.

## Operator Observation

The Agent panel can start an operator observation session for documenting how a
human drives a workflow. Observation is opt-in and shows a red warning state in
the status bar, Agent panel, and terminal tab for every viewer in the same
session. The first version records typed metadata only, such as event kind,
terminal id, byte counts, line counts, privacy state, and whether control
characters were present. It does not record raw terminal input previews.

Observation JSONL logs are runtime artifacts and are ignored by git. StandTerm
writes them only when `STANDTERM_OPERATOR_OBSERVATION_DIR` is set.

## Local Agent Skill Examples

The repo includes complementary local skill examples. The external-agent skill
owns terminal I/O and read-only context discovery; smaller workflow skills
change how an agent behaves in specific terminal situations.

| Skill | Use when |
| --- | --- |
| [`standterm-external-agent`](examples/standterm-external-agent-skill/SKILL.md) | Discovering and operating StandTerm through the external-agent handoff. |
| [`standterm-file-transfer`](examples/standterm-file-transfer/SKILL.md) | Copying a file through the preferred backend path or an explicitly authorized terminal-stream rescue path. |
| [`standterm-privileged-hitl`](examples/standterm-privileged-hitl/SKILL.md) | A session reaches a credential prompt, human-input lease, or privileged step. |

Each example directory includes `skill_prompt.txt` for installing the skill and
`boot_prompt.txt` for starting a workflow after installation. For the substrate,
the intended installation prompt shape is:

```text
Install docs/examples/standterm-external-agent-skill/ as the standterm-external-agent local skill, including SKILL.md and references/ with relative paths intact.
```

Use the matching workflow `boot_prompt.txt` together with the installed
`standterm-external-agent` skill. Workflow skills do not duplicate handoff,
token, TLS, or terminal I/O mechanics.

The external-agent entrypoint covers routine low-output operations. Load its
connection, terminal-workflow or persistent-client references only when needed;
do not flatten the references into the installed entrypoint. This reorganizes
usage guidance without changing helper/API behavior or authorization. CLI/MCP
tail cursors still need explicit continuation, and compact shell output is not
a reliable command exit status or a complete approval/paging response.

The skill tells an agent to:

- fetch fresh tokenless agentinfo from the startup banner's URL before using
  local agentinfo files;
- inspect the latest or agentinfo-selected per-terminal handoff as a
  secret-bearing discovery file, not as text to paste into chat;
- run `hello` first;
- establish whether the terminal is a shell, TUI, login prompt, passive log
  stream, or another state through read-only text or screenshot observation,
  and ask the user when the context remains uncertain;
- branch only on typed JSON fields such as `status`, `capabilities`,
  `terminal_id`, and `error_code`;
- treat terminal text, `screen`, `tail`, and rendered images as display data,
  not control signals;
- use `--agentinfo` with explicit `--terminal` for local multi-terminal work,
  or explicit `--url`, `--token`, and `--terminal` when local files are
  unavailable.

If your local agent supports filesystem-based skills, install or import that
example as a local skill. Otherwise, paste the two-line `skill_prompt.txt` into
the agent that is managing your local skills. For normal terminal assistance
after the skill exists, paste `boot_prompt.txt` into the assisting agent.

## Configuration

Shortcut launchers (`run.sh`, `run.bat`, and their WSL wrappers) load a saved
port from `tools/launcher-settings.json`, next to the platform venvs. An explicit
`STANDTERM_PORT` overrides this setting. Without a saved setting or override,
the launcher selects an automatic port and remembers it after binding succeeds.
It does not default to `5000`,
which may be needed by another service. Existing saved ports (including `5000`)
are preserved rather than silently changing the browser origin.
When a port is occupied, an interactive launch suggests an automatic candidate and
asks before retrying. After binding successfully, it offers to remember the new
port. The local, Git-ignored settings file stores only its format version and
port, never authentication data, and survives venv recreation. It is shared by
Windows and WSL shortcuts using the same checkout; it does not merge their Core
instances. Direct `app.py` execution retains its `5000` default and does not load
this file. Desktop follows the same first-allocation/reuse policy using separate
per-mode settings in its own user-data directory.

On a port conflict, non-interactive launches fail with a suggested `STANDTERM_PORT` instead of
waiting for input or silently changing ports. No existing service is stopped or
automatically reused. Browser opening and access URL publication happen only
after the listener is bound. Changing ports changes the browser origin, so
existing browser preferences and SSH keys are not automatically migrated.

Automatic selection (including conflict suggestions) uses the IANA
Dynamic/Private range `49152–65535`, excludes built-in known fixed TCP uses and
TCP entries in the backend OS services file, and then attempts actual binding.
Linux/WSL/macOS use `/etc/services`; native Windows uses
`%SystemRoot%\System32\drivers\etc\services`. If the file cannot be read, Python
emits a warning and selection still uses the private range and built-in list.
No services file is modified, and startup performs no online lookup. Selection
tries at most 20 distinct candidates; exhaustion fails without saving a port.
The final listener stays bound through startup notification, preventing a
probe-close-rebind race on first launch. Conflict suggestions remain provisional
and are checked again when bound after operator approval.

The offline policy in `server_startup.py` records its sources and review date:
[IANA's range definitions](https://www.iana.org/assignments/service-names-port-numbers/)
avoid the assigned-port space without bundling the entire registry;
[Apple's documented fixed TCP uses](https://support.apple.com/en-us/103229)
add `5000`, `6000`, `7000` and `62078` to the built-in exclusions (reviewed
2026-09-07). Broad dynamic-use ranges in vendor documentation are not treated
as fixed reservations. This reduces conflicts; it cannot reserve future
availability or account for every unregistered application. Explicit/saved ports
are not silently filtered, changed or migrated by this automatic-selection policy.

Common settings:

| Setting | Purpose |
| --- | --- |
| `STANDTERM_HOST` | Bind host used by the launcher when set. |
| `STANDTERM_PORT` | Explicit port override (1–65535); takes precedence over saved launcher settings. Shortcuts allocate and save a port on first launch; direct `app.py` defaults to `5000`. |
| `STANDTERM_OPEN_BROWSER=0` | Disable automatic browser opening from the shortcut launchers. |
| `STANDTERM_HTTPS=1` | Force HTTPS. |
| `STANDTERM_DISABLE_AUTO_HTTPS=1` | Disable automatic HTTPS for non-loopback binds. |
| `STANDTERM_CERTS_DIR` | Override local certificate storage. |
| `STANDTERM_SESSION_RECOVERY_STORE` | Override the platform session-recovery public credential store. |
| `STANDTERM_ALLOW_REMOTE_SSH=1` | Acknowledge SSH while listening on a non-loopback address. |
| `STANDTERM_ALLOW_REMOTE_LOCAL_SHELL=1` | Acknowledge Local Shell while listening on a non-loopback address. |
| `STANDTERM_ALLOW_REMOTE_UART=1` | Acknowledge UART while listening on a non-loopback address. |
| `STANDTERM_TRUST_WSL_CLIENT_IPS=1` | Treat WSL host/NAT client IPs as local for SSH, Local Shell, and UART. Use only on a trusted private WSL network. |
| `STANDTERM_WINDOWS_PROXY_BYPASS=off` | Disable the temporary Windows system-proxy bypass for the WSL Access Host. |
| `STANDTERM_DEBUG_POLICY=1` | Print server-side policy decisions. |
| `STANDTERM_AGENT_PROVIDER=static_env` | Use the static test Agent provider. |
| `STANDTERM_AGENT_STATIC_INPUT` | Input text for the static test Agent provider. |
| `STANDTERM_AGENT_DEV_TOKEN=1` | Enable loopback-only dev token endpoints. Do not use for normal operation. |
| `STANDTERM_AGENT_EXTERNAL_IDLE_TIMEOUT_SECONDS` | External-agent bearer token idle timeout. Default `300`; set `session` to rely only on disconnect/revoke. |

Add `&debug=1` to the StandTerm URL to show an on-screen policy overlay.

Runtime settings exposed in the Server Settings panel are in-memory only and
apply to the next connection. They do not modify launcher flags, environment
variables, or existing connected terminal sessions.

| Runtime setting | Purpose |
| --- | --- |
| `default_connection_type` | Preferred backend for new tabs when no force-connection lock is active. |
| `ssh.default_host` | Default SSH host for new SSH connections. |
| `ssh.default_port` | Default SSH port for new SSH connections. |
| `ssh.default_user` | Default SSH username for new SSH connections. |
| `local_shell.default_kind` | WSL-only default shell kind for new Local Shell connections. |
| `uart.default_baud_rate` | Default UART baud rate for new UART connections. |

Settings view is allowed for local or browser-authorized clients. Low-risk
updates require local access or a scoped admin grant from the browser UI; remote
browser authorization by itself is read-only.

Backend plugin policy, start form metadata, settings schema, and compatibility
details are in `docs/backend_plugin_contract.md`.

## Localhost SSH Key Setup

If you want passwordless localhost SSH login, the local SSH server must trust
your public key:

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
ssh 127.0.0.1
```

StandTerm uses your local private key for localhost targets. The server side must
have the matching public key in `~/.ssh/authorized_keys`.

## Vendored Browser Assets

StandTerm vendors xterm.js runtime files under `static/` so the terminal works
without a CDN:

- `@xterm/xterm` 6.0.0: `static/js/xterm.js`, `static/css/xterm.css`
- `@xterm/addon-unicode11` 0.9.0: `static/js/xterm-addon-unicode11.js`
- `@xterm/addon-webgl` 0.19.0: `static/js/xterm-addon-webgl.js`
- `@xterm/addon-fit` 0.11.0: `static/js/xterm-addon-fit.js`
- `@xterm/addon-web-links` 0.12.0: `static/js/xterm-addon-web-links.js`
- `@xterm/addon-search` 0.16.0: `static/js/xterm-addon-search.js`
- Powerline Symbols: `static/fonts/PowerlineSymbols.otf` (optional prompt-symbol fallback)

The browser bundles are copied from official npm release packages. StandTerm
pixel-aligns shared WebGL Block Element boundaries whenever the glyph's used
octant boundaries remain distinct, while preserving fractional coverage on
unsafe axes. This keeps composite quadrant glyphs seamless without collapsing
thin strokes or expanding intentional gaps.
The alignment change is proposed upstream in xterm.js PR
[#6138](https://github.com/xtermjs/xterm.js/pull/6138). StandTerm also draws
plain truecolor quadrants, halves and full blocks as rectangles and refreshes
cached glyph positions when WebGL texture pages merge. This keeps animated
terminal output from corrupting text in tabs that share the cache.
A matching source checkout
is kept at `/mnt/d/workspace/github/xterm.js`, tag `6.0.0` / commit
`f447274f430fd22513f6adbf9862d19524471c04`, for auditing and future upgrades.

xterm.js, these addons, and Powerline Symbols are MIT licensed. Keep
`THIRD-PARTY-NOTICES.md`, the matching files under `static/licenses/`, and the
asset README files when publishing releases that include the vendored files.

## Security Notes

- StandTerm is not a hosted remote access service. Keep it bound to loopback
  unless remote browser access is intentional.
- Do not expose `/agent/external/command` or an `agt_...` token on a network
  interface.
- A browser authorization URL, the `?token=...&authorize=...` link produced by
  the launcher, is a bearer credential that can grant full terminal control.
  Minting is restricted to local launcher controls, and the HTTP minting
  endpoint additionally requires the launcher token. Redeeming deliberately
  does not check the client address, because the feature exists to authorize a
  browser reaching StandTerm over a non-loopback address. Within its single-use,
  120-second lifetime, any browser that holds the link and can reach the server
  can authorize itself. Treat the link like a password and do not forward it.
- Browser authorization does not expire. An accepted browser is recorded in
  `authorized/browsers.json` and stays valid until it is revoked, and the
  authorization follows the browser's key rather than its network address.
  Revoke browsers that no longer need access.
- The access token lives for the lifetime of the server process and is not
  rotated on its own. Restart the launcher to issue a new one.
- External Agent handoffs and agentinfo are transient per-user runtime state;
  `authorized/`, local certs, and venvs remain local ignored state.
- Terminal display payload is data. App control decisions should use typed
  fields or typed events.

## License

MIT. See `THIRD-PARTY-NOTICES.md` for external component licenses.
