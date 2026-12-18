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

All users of this Agent share the selected access. All modes report system metrics in
`metadata.metrics` every 20 seconds. Observer has no callable capabilities.
Operator exposes only `filesystem` for
listing, reading and creating small text files under
`~/Library/Application Support/xAgentNode/workspace`.

Full mode exposes `shell` and, when authorized, `computer`.
**Shell commands run as the signed-in Mac user.**
Everyone using this Agent can access files, credentials and network resources
available to that account. Only enable it for trusted users. A dedicated
standard Mac account can limit exposure. macOS privacy controls still apply.
The client does not request Full Disk Access. Shell and job limits follow
the [Linux Node protocol](linux-node.md#shared-access), without Linux systemd isolation.

## Local management

```sh
~/.local/bin/xagent-node version
~/.local/bin/xagent-node update
~/.local/bin/xagent-node doctor
~/.local/bin/xagent-node status
~/.local/bin/xagent-node logs
~/.local/bin/xagent-node restart
~/.local/bin/xagent-node uninstall
```

Use **Devices → Copy update command** to install the build served by your
paired Agent. The command preserves the device ID, credentials, local desktop
grant, mode and workspace. It skips identical downloads and refuses to restart
during active commands. Read the [update checks](linux-node.md#updating-a-paired-node)
before updating.

Run **Copy doctor command** locally to check the running LaunchAgent, its Agent
connection and its actual permissions. For approved desktops the command requests
missing grants, reveals the binary and opens the corresponding settings pane if
needed. It checks for up to 90 seconds, then offers a restart and verification.
It cannot approve permissions for you. It never enables desktop access on its own.

The LaunchAgent is `~/Library/LaunchAgents/com.xagent.node.plist`. The private
credential and settings are in `~/Library/Application Support/xAgentNode/node.json`.
Keep this file private. To change permissions without removing the device, use
`~/.local/bin/xagent-node mode observer` (or `operator` / `full`). This restarts
the service and ends running jobs.

Removing a device revokes pairing but leaves the LaunchAgent installed.
Run a new installation command for the same Agent URL to pair again.
For a different Agent URL, uninstall locally first.

Uninstall removes the LaunchAgent,
binary and credential while preserving the workspace and log. Remove the
paired entry in Devices to revoke its credential as well.

## Computer Use

Live control requires macOS 14 or newer. Select **Shell & desktop** (`full`)
and choose one grant in the Mac terminal when pairing.

- Press Return for shell only.
- Type `ALLOW` for shell plus capture and control of the frontmost window.
- Type `ALLOW DISPLAY` to also permit read-only screenshots of the entire
  main display, including other apps and notifications.

To change your choice, run `~/.local/bin/xagent-node mode full` locally.
Choosing `ALLOW` again removes display capture. Upgrading never expands an
existing grant. Observer and operator have no desktop access.
All users of the Agent share the grant without additional prompts.
Screenshots are saved in the Agent workspace and sent to the configured model.
Only use this with trusted Agent users and a dedicated account.

The node links the Swift implementation into one executable. It uses
ScreenCaptureKit for window capture. In System Settings → Privacy & Security,
allow Accessibility and Screen Recording for `~/.local/bin/xagent-node`.
After local desktop approval on installation or `mode full`, the installed
LaunchAgent requests missing permissions once. Approve them in macOS. Normal
restarts and reconnects only check status. While connected, full desktop nodes
check every three seconds and report changes to the Agent. The Devices panel
refreshes every five seconds. If macOS requires a relaunch after a grant, run
`~/.local/bin/xagent-node restart`. If macOS no longer shows a prompt, enable
the permissions in System Settings.
If a previously approved executable fails after upgrading, remove its stale
entry, add the installed binary again and restart the node. Running a test
from an authorized Terminal can have different permissions from a LaunchAgent.

The local grant persists across reconnects. Restarting invalidates old frames.
Run `~/.local/bin/xagent-node mode operator` to revoke both desktop and shell
access. Mode changes restart the node and interrupt jobs. Revocation does
not delete previously uploaded screenshots.

### Read-only screenshots

With local desktop approval and Screen Recording enabled, a request with empty
params can capture the frontmost window even if Accessibility is disabled.
The Node checks the window before and after capture. If it cannot establish a
safe input context it returns `read_only: true` without a frame ID. No click,
typing, keypress or batch can use this image. Observe again after granting
Accessibility. Full mode still includes arbitrary shell access.

For an explicit full-screen request, use `{"action":"observe","scope":"display"}`
only when advertised. The main display always returns `read_only: true`
and `target: "display"`. This invalidates the previous window frame. Request
a new window observation before input. A window error never switches to display.

### Screenshot transport and delivery

The Mac caps the long edge at 1920 pixels. It keeps PNG for small images.
Above 128 KiB it uses JPEG at quality 0.84 if that saves more than 25%.
The Node uploads the binary once with a SHA-256 checksum to the authenticated
Gateway media endpoint. Only an attachment reference travels over WebSocket.
The model sees the latest image for that device. Earlier files can remain in
the workspace. When the user requests delivery, call `attach_artifact` with
the returned attachment path to send that same file.

Transient capture failures during observation get one retry on the same target.
Input and post-input capture are never replayed. Stop and report remaining errors.
Do not use shell capture, Base64 chunks or temporary upload servers as a fallback.

### Code signing

Set `XAGENT_MAC_SIGN_IDENTITY` to a Developer ID Application identity in the
build keychain to sign both architectures with the identifier `com.xagent.node`.
Keep the same signing team and identity across releases. Without a signing
identity the build explicitly uses ad-hoc signing. Its code hash can change
on every upgrade and macOS may require fresh grants.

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

Ask the Agent to list devices with capability `computer`, take a screenshot
of the demo, click Tokyo, and report the selected city from the returned image.
A bundle ID instead of `demo` starts an explicit five-minute foreground session
limited to that app. Ctrl-C or a disconnect ends the temporary session. Remove
the offline device afterwards. For regular use, use the paired node above.

Window identity, geometry and available Accessibility document/title
are checked. Safari also checks the active web area URL. Changes within the same
page may be invisible to those checks. After a window or document change request
a new screenshot. This is not a sandbox. Input can have effects even when capture fails.

### Action contract

Use `device(action="call", device_id=..., capability="computer", params=...)`.
Omit params or pass `{}` to observe. Each input or batch returns a fresh image. Successful interactive results contain a PNG or JPEG attachment
queued automatically for vision and `data.frame_id`, `width`, `height` and
`target`. The Agent binds the latest frame to the next computer action. Direct Gateway clients must supply the ID once per action or batch.

```json
{"action":"click","x":245,"y":210,"frame_id":"<latest>"}
```

Coordinates are pixels from the image's top left. Live windows also accept
`type` with single-line `text` and `keypress` with `key` (enter, tab, escape,
backspace). Stop on errors and never replay uncertain input. The Node knows
nothing about providers. A future Responses computer adapter can translate
supported actions to these steps and return the last screenshot with the provider's
call ID. Native provider computer calls are not implemented.

### Stable-layout batches

When the last frame advertises `max_batch: 6`, send two to six ordered actions
under one single-use frame ID. Vision models can use the short
`computer` tool without copying the frame or device ID. For the generic tool:

```json
{"action":"batch","frame_id":"<latest>","actions":[{"action":"click","x":130,"y":210},{"action":"type","text":"Mac 42"}]}
```

The Node checks the entire list before input. Enter can only be last. Nested
batches and intermediate screenshots are invalid. Between actions the Mac
checks the foreground window, its geometry, available Accessibility window
title and document attributes, and dialogs. A page can change without any of
those signals. Split at navigation and layout changes. Check the final image.
`dispatched` counts input actions, not confirmed effects. After interruption
some actions may already have run. Never retry the list automatically.

### Session performance

Each connection owns its frame state. Frames expire after five minutes or
one action. A separate goroutine sends WebSocket pings during desktop work.
A disconnect cancels pending input. Failed commands are never replayed.

Target selection is visual across applications. Window and process checks
use Accessibility for authorization and input safety only. No button names,
control trees or app-specific keys are supplied to the model. For windows up
to 512 points on the long side, the node requests two pixels per point.
If capture returns the exact 1× window instead, it keeps the native image.
Clicks use the scale of the frame that the model saw. Cropped or unexpectedly
scaled images are rejected. On 2× screenshots,
it labels clusters of similar solid-color tiles with their center coordinates
in cyan. These hints use only screenshot pixels and can miss targets or cover detail.
Post-action frames retain these hints for the next step.

With no explicit provider reasoning setting, DeepSeek Flash can skip thinking
for a short direct motor instruction on a requested screenshot. A keyword
heuristic recognizes common English and Chinese requests. Subsequent result
checks, steered turns and complex tasks keep the normal model policy.
Set provider reasoning explicitly to disable automatic selection.

### Live Mac checks

Clicks use the system mouse. PID-directed clicks could report success without
changing Calculator. The node checks the Accessibility hit at the requested screen position.
Only when AX reports an unimplemented hit test (-25208), the node checks
the actual AppKit mouse target against the CoreGraphics window ID, owner PID,
layer and geometry. A mismatch or unknown target blocks the event. The node
rechecks the frontmost window before posting the mouse down/up pair. Keep the mouse idle during a step. Text and key events
remain PID-directed. A successful event dispatch does not prove the UI changed.
Inspect the returned screenshot before continuing.

For a manual regression check, use disposable
content. Check mixed Chinese and ASCII input in a new TextEdit document, clear
Calculator and click 2 + 3 = (expect 5), then click a local Safari page button
whose label changes. Check the visible result, not just the command status.
Use a clean browser window because window capture includes browser controls.
