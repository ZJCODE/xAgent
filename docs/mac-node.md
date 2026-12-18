# Connect a Mac

Open **Settings → Devices → Mac**. Use the Agent API URL reachable from the
Mac, choose a mode, copy the command and run it in Terminal while signed in.
No sudo or package manager is required. The command detects Intel or Apple
Silicon and checks SHA-256 before running the downloaded client. It contains
a private, single-use code valid for five minutes.

The command tries GitHub first and falls back to the Agent after a download
failure or five seconds. The Agent serves the binary and SHA-256 digest.
Remote connections require WSS. For attachment uploads, also forward PUT requests under `/api/device-media/`.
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

Full mode exposes only `shell`.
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
paired Agent. The command preserves the device ID, credentials,
mode and workspace. It skips identical downloads and refuses to restart
during active commands. Read the [update checks](linux-node.md#updating-a-paired-node)
before updating.

Run **Copy doctor command** locally to check the installed service, its
identity and the Agent connection. It can start a stopped service.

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

## Returning files and screenshots

Use [Shell attachments](device-execution.md#return-files-from-a-mac-or-linux-node)
for both existing files and command output. A screenshot is an ordinary image
file. For example, to capture a specific window, replace 123 with its current
window ID and pass these parameters to `shell` in full mode.

```json
{"action":"exec","command":"/usr/sbin/screencapture -x -o -l123 window.png","attachments":["window.png"]}
```

For an explicitly requested main display capture, use
`/usr/sbin/screencapture -x -D1 -t jpg display.jpg` and return `display.jpg`.
Prefer a fresh output name. Files remain on the Mac until removed.
A signed-in graphical session and macOS Screen Recording permission may
be required for capture. Check permissions for the process running the command.
Terminal and the LaunchAgent may have different grants. Pairing and ordinary
file transfers do not request screen access or Accessibility.

## Building

Run `scripts/build-nodes.sh darwin` on macOS with Go 1.26+, Python 3 and
`codesign`. Set `XAGENT_MAC_SIGN_IDENTITY` to a Developer ID Application
identity to sign both architectures with the identifier `com.xagent.node`.
Without one the build uses ad-hoc signing and macOS may require fresh grants
after a binary change.
