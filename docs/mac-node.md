# Connect a Mac

Open **Settings → Devices → Mac**. Use the Agent API URL reachable from the
Mac, choose a mode, copy the command and run it in Terminal while signed in.
No sudo or package manager is required. The command detects Intel or Apple
Silicon and checks SHA-256 before running the downloaded client. It contains
a private, single-use code valid for five minutes.

The command tries GitHub first and falls back to the Agent after a download
failure or five seconds. The Agent serves the binary and SHA-256 digest.
Remote connections require WSS. Forward `/api/mac-node`, `/api/mac-node/{arch}.sha256`,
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
