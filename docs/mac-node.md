# Connect a Mac

Open **Settings → Devices → Mac**. Use the Agent API URL reachable from the
Mac, choose a mode, copy the command and run it in Terminal while signed in.
No sudo or package manager is required. The command detects Intel or Apple
Silicon and checks SHA-256 before running the downloaded client. It contains
a private, single-use code valid for five minutes.

The command tries GitHub first and falls back to the Agent after a download
failure or five seconds. The Agent serves the binary and SHA-256 digest.
Remote connections require WSS. For Computer Use, also forward PUT requests under `/api/device-media/`.
Forward `/api/mac-node`, `/api/mac-node/{arch}.sha256`,
`/api/mac-node/{arch}` and WebSocket upgrades under `/ws/devices/{device_id}`
to the Agent API. Plain WS works on loopback for a local Agent or an
[SSH tunnel](linux-node.md). The client reconnects after network interruptions.
Its per-user LaunchAgent starts at login. It is unavailable while the Mac is
asleep or the user is signed out.

## Shared access

All users of this Agent share the selected access. Observer reports CPU count,
one-minute load, estimated memory usage and disk usage. Operator also allows
listing, reading and creating small text files under
`~/Library/Application Support/xAgentNode/workspace`.

**Full mode runs arbitrary shell commands as the signed-in Mac user.**
Everyone using this Agent can access files, credentials and network resources
available to that account. Only enable it for trusted users. A dedicated
standard Mac account can limit exposure. macOS privacy controls still apply.
The client does not request Full Disk Access. Shell and job limits follow
the [Linux Node protocol](linux-node.md#shared-access), without Linux systemd isolation.

## Local management

```sh
~/.local/bin/xagent-node status
~/.local/bin/xagent-node logs
~/.local/bin/xagent-node restart
~/.local/bin/xagent-node uninstall
```

The LaunchAgent is `~/Library/LaunchAgents/com.xagent.node.plist`. The private
credential and settings are in `~/Library/Application Support/xAgentNode/node.json`.
Keep this file private. To change permissions without removing the device, use
`~/.local/bin/xagent-node mode observer` (or `operator` / `full`). This restarts
the service and ends running jobs. Older clients can edit the `mode` field
locally and restart.

Removing a device revokes pairing but leaves the LaunchAgent installed.
Run a new installation command for the same Agent URL to pair again.
For a different Agent URL, uninstall locally first.

Uninstall removes the LaunchAgent,
binary and credential while preserving the workspace and log. Remove the
paired entry in Devices to revoke its credential as well.

## Computer Use

Select **Shell & desktop** (`full`) when pairing. The packaged Mac Node advertises
`computer.step` alongside its other capabilities using the same device ID at
pairing and on every reconnect. Observer and operator modes do not expose it.
The installed binary includes the Swift helper. No separate pairing or Terminal
session is needed.

Bring a non-sensitive window to the front and ask the Agent to take a screenshot
on that Mac. Approve one step or grant control of that window for up to five
minutes. All users of the Agent share the grant. The first request starts the
helper in `~/Library/Application Support/xAgentNode/`. macOS may require Screen
Recording and Accessibility permission. A disconnect, denial, restart or expiry
ends the grant. After expiry or a window change, request a fresh screenshot.
Restarting the node also ends running jobs.

### Upgrade an existing paired Mac from source

Build on macOS with Go 1.26 and Swift. From the repository root, run the following
as the signed-in user when no jobs are running. This replaces the binary while
keeping `node.json`, the device ID and the selected access mode.

```sh
scripts/build-nodes.sh darwin
case "$(uname -m)" in
  arm64) arch=arm64 ;;
  x86_64) arch=amd64 ;;
  *) exit 1 ;;
esac
bin="$HOME/.local/bin/xagent-node"
install -m 755 "xagent/integrations/devices/bin/xagent-node-mac-$arch" "$bin.new" &&
  mv "$bin.new" "$bin" &&
  "$bin" restart
```

Ask the Agent to list devices supporting `computer.step` to verify the upgrade.

### Optional foreground demo

Build on macOS with Swift, Go 1.26 and the project Python environment. Run
from the repository root:

```sh
scripts/build-mac-computer.sh
XAGENT_COMPUTER_NODE=.venv/bin/xagent-node .venv/bin/python -m unittest tests.test_computer_use
```

The smoke test starts a temporary Agent API and Device Gateway on loopback,
pairs the Go client, and renders a 640×360 AppKit fixture offscreen. It sends a
fixed click and checks the image changes and an old frame is rejected. To have
DeepSeek choose the click and read the result, set `XAGENT_FLASH_CONFIG` to an
Agent config.yaml with a DeepSeek provider and API key for api.deepseek.com.
Only the fixture images, test task and device tool schema go to the model.
Demo mode renders the fixture anew for each action and never controls other apps.

To try it with a running Agent, use the updated Python code and select
`deepseek-flash`. Generate a fresh one-time device pairing code in Devices.
Use the actual Gateway URL including the Agent prefix, then enter the code
on stdin. Use WSS remotely. The Gateway must proxy both WebSocket and media PUT.

```sh
.venv/bin/xagent-node computer wss://devices.example.org/a/alpha demo
```

Ask the Agent to list devices with capability `computer.step`, take a screenshot
of the demo, click Tokyo, and report the selected city from the returned image.
For an experimental live window replace `demo` with e.g. `com.apple.TextEdit`.
Keep a disposable document frontmost on the Mac and use a separate chat client.
macOS Screen Recording and Accessibility permissions may be needed. The first live
step asks locally before input and capture. Choose Cancel, Allow once, or allow
this window for the remaining session. The last option requires Accessibility
access and covers **all Agent users**. Window control includes mouse and keyboard.
No grant is saved to disk. A prompt denial, helper failure, disconnect or timeout
ends the grant. Ctrl-C
stops the Node. The session ends after five minutes or disconnect, without
reconnecting. Remove the offline device in Devices afterwards.

All Agent users can request steps. Use a dedicated trusted test Agent and
non-sensitive windows. Captures are stored as regular device media in the
workspace and sent to the configured model. Ending the session does not erase
them. Window identity, geometry and available Accessibility document/title
are checked. Safari also checks the active web area URL. Changes within the same
page may be invisible to those checks. After a window or document change request
a new screenshot and approve the new scope. This is not a sandbox. Input can have effects even when capture fails.

### Action contract

Use `device(action="call", device_id=..., capability="computer.step", params=...)`.
Start with `{"type":"screenshot"}`. Successful results contain a PNG attachment
queued automatically for vision and `data.frame_id`, `width`, `height` and
`target`. Supply the last frame ID for exactly one action or batch. For example:

```json
{"type":"click","x":245,"y":210,"frame_id":"<latest>"}
```

Coordinates are pixels from the image's top left. Live windows also accept
`type` with single-line `text` and `keypress` with `key` (enter, tab, escape,
backspace). Stop on errors and never replay uncertain input. The Node knows
nothing about providers. A future Responses computer adapter can translate
supported actions to these steps and return the last PNG with the provider's
call ID. Native computer calls and automatic retries are not implemented.

### Stable-layout batches

When the last frame advertises `max_batch: 6`, send two to six ordered actions
under one frame ID and one local approval. DeepSeek Flash can use the short
`computer` tool without copying the frame or device ID. For the generic tool:

```json
{"type":"batch","frame_id":"<latest>","actions":[{"type":"click","x":130,"y":210},{"type":"type","text":"Mac 42"}]}
```

The Node checks the entire list before input. Enter can only be last. Nested
batches and intermediate screenshots are invalid. Between actions the Mac
checks the foreground window, its geometry, available Accessibility window
title and document attributes, and dialogs. A page can change without any of
those signals. Split at navigation and layout changes. Check the final PNG;
`dispatched` counts input actions, not confirmed effects. After interruption
some actions may already have run. Never retry the list automatically.

### Session performance

The Node reuses one Swift helper over private pipes for the session.
Rebuild both binaries together. The helper does not listen on a socket. Its state
is discarded on shutdown. Failed commands are never replayed.

Target selection is visual across applications. Window and process checks
use Accessibility for authorization and input safety only. No button names,
control trees or app-specific keys are supplied to the model. For windows up
to 512 points on the long side, the helper renders at two pixels per point
and converts clicks back to points. On explicit screenshots of those windows,
it labels clusters of similar solid-color tiles with their center coordinates
in cyan. These hints use only PNG pixels and can miss targets or cover detail.
The post-action screenshot is unmarked for visual verification.

With no explicit provider reasoning setting, DeepSeek Flash can skip thinking
for a short direct motor instruction on a requested screenshot. A keyword
heuristic recognizes common English and Chinese requests. Subsequent result
checks, steered turns and complex tasks keep the normal model policy.
Set provider reasoning explicitly to disable automatic selection.

### Live Mac checks

Clicks use the system mouse. PID-directed clicks could report success without
changing Calculator. The helper now checks the Accessibility hit at the
requested screen position and rechecks the foreground window before posting
the mouse down/up pair. Keep the mouse idle during a step. Text and key events
remain PID-directed. A successful event dispatch does not prove the UI changed.
Inspect the returned screenshot before continuing.

For a manual regression check, approve each step locally and use disposable
content. Check mixed Chinese and ASCII input in a new TextEdit document, clear
Calculator and click 2 + 3 = (expect 5), then click a local Safari page button
whose label changes. Check the visible result, not just the command status.
Use a clean browser window because window capture includes browser controls.
