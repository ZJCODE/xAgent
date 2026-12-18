# Connect a Linux server

In **Agent → Devices → Linux**, enter the address reachable
from the server, choose the access level, copy the command and run it in a
POSIX shell on the server. The server needs Linux x86_64 or ARM64, systemd
247 or later, curl, sha256sum, an executable temporary directory and root or
sudo. No Python, Go or inbound port is needed on the server.

The command tries GitHub for the installer first. If the download fails or
takes over five seconds, it uses the copy bundled with the Agent. Neither
download URL includes the pairing code. Use a trusted WSS endpoint. Forward
`GET /api/linux-node`, `GET /api/linux-node/{arch}.sha256`,
`GET /api/linux-node/{arch}`, attachment PUTs under `/api/device-media/`
and WebSocket upgrades for `/ws/devices/{device_id}`
to the Agent API. Only expose the routes you need. The command obtains the
binary from that same origin over HTTPS and checks its SHA-256 against the
digest supplied by that Agent. Use a trusted UI connection.
The command includes a single-use code valid for five minutes. It may appear
in your terminal history. Generating another code invalidates the first.

Plain WS is limited to loopback. For example, if xAgent is on your laptop
listening on 127.0.0.1:8010, open a reverse tunnel from the laptop and use
`ws://127.0.0.1:18010` in the form. Keep the tunnel up while using the node.

```sh
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:18010:127.0.0.1:8010 user@server
```

The installer pairs once and saves a random stable ID and device credential
in `/etc/xagent-node/node.json` (root only). The online indicator waits for
the actual service to connect. The service uses a non-root systemd dynamic
user and starts on boot. It reconnects with backoff up to one minute.
One installation per server is supported.

## Shared access

**Every user of this Agent can invoke every enabled capability.** The same
applies to Agent actions triggered by other context, including device events.
Choose the lowest level that supports your use case.

| Local mode | Available operations |
| --- | --- |
| observer (default) | Empty capability list. |
| operator | Only `filesystem`. Use `action` of `list`, `read` or `write` with `path` under `/var/lib/xagent-node`. Write requires `content` and creates a new file. UTF-8 text up to 8 KiB per file. |
| full | Only `shell`. Runs /bin/sh as the service user. |

All modes report CPU count, one-minute load, RAM and root disk usage in
`metadata.metrics` at registration and every 20 seconds. Read them with
`device(action="list")`. Node and Agent versions are independent. Use the same registration protocol on both ends.

Full mode gives all Agent users arbitrary command execution with access to the
service credential, readable host files, shared jobs and network. Use it only
on a trusted host with trusted users. The unit protects home directories,
makes the system filesystem read-only and limits the service to 512 MiB and
128 tasks. Shell commands are not confined to the file API's workspace.
To switch permissions without removing the device, run
`sudo xagent-node mode observer` (or `operator` / `full`). The service restarts.

For `shell`, send `{"action":"exec","command":"uname -a"}`. Quick commands
return the result immediately. After two seconds a running command continues
in the same process and returns `state=running` and a `job_id`. Use
`{"action":"status","job_id":"…"}` to poll or `action=cancel` to stop the
process group. Never resubmit a running command. Results include state,
exit code and up to 8 KiB of combined output. A nonzero exit is recorded in
the result. Up to four concurrent jobs may run for an hour each. The 32 most
recent records (retaining running jobs) survive reconnects in memory. A service
restart ends jobs and clears records. Completion events are best effort and
omit output. An Agent timeout or device removal does not cancel work.
Cancellation targets the original process group. Stop the service to end
all remaining work, including detached children.

### Returning files

Use [Shell attachments](device-execution.md#return-files-from-a-mac-or-linux-node)
to return existing or generated files. The working directory is
`/var/lib/xagent-node`. The service sees its own private `/tmp` and cannot
read protected home directories. Capturing a screen requires a capture tool
and access to a graphical session. The default system service has no such session.

## Local administration

```sh
xagent-node version
sudo xagent-node update
sudo xagent-node doctor
xagent-node status
sudo xagent-node logs
sudo xagent-node restart
sudo xagent-node uninstall
```

The journal records command IDs, capabilities and outcomes. The service
does not log arguments or output. Uninstall removes the unit, binary and
credential, retaining workspace files in `/var/lib/private/xagent-node`.
Remove the device in the Agent UI as well to revoke its credential. If
installation fails after pairing, inspect the unit and remove the stale
pairing before reinstalling. After removal, a fresh installation command
for the same Agent URL replaces the revoked credentials and restarts the service.
For a different Agent URL, uninstall locally first.

## Updating a paired Node

Run `sudo xagent-node update` on Linux or `~/.local/bin/xagent-node update`
on macOS. Each Node trusts its configured Agent origin to distribute executable
code. The Agent returns the version in the `X-XAgent-Node-Version` header of the
architecture's SHA-256 response. Preserve this header on any reverse proxy.
The updater rejects redirects, checks the download digest and build target,
and checks the Mac signature. Identical files leave the running process alone.

When tracked commands or jobs are active, retry the update after they finish.
A real upgrade restarts the service and clears in-memory job history. Configuration,
pairing and workspace files stay in place. If activation fails or the new process
does not reconnect within 25 seconds the updater restores the original executable
and restarts the service. Check with `sudo xagent-node doctor` on Linux.

Both sides use the same registration contract. The Agent sends `node_ready`
with the device ID and media limits after accepting the registration.
Use matching builds when rolling out protocol changes.

## Independent Node releases

The Linux and Mac clients each start at 1.0.0. Each reports its own version in
`metadata.version` and in the Devices panel. Keep the Agent version separate.
When releasing changed Node code, bump `node/version_linux.go` or
`node/version_darwin.go` for each affected platform. Shared changes affect both.
Run the build script with Python 3 and the toolchain for any missing builds.

Each architecture has a JSON manifest beside the executable. The build checks
the platform's source files, version, build recipe, Mac signing identity and
binary SHA-256 before reusing it. Tests and Agent-only edits do not affect
the cache. CI caches both platforms separately. Use `--force` after a required
toolchain or SDK update. On a clean checkout supply a trusted previous wheel
to reuse its matching builds, for example
`scripts/build-nodes.sh all --reuse-wheel /path/to/previous.whl`.

Packaging rejects stale or corrupt binaries. The Agent checks the digest before
serving a build. The installer verifies the staged file against the Agent's
SHA-256 and reuses an identical installed binary. Pairing still requires a
valid single-use code. Keep existing paired devices installed for Agent-only updates.

## Building from source

Use Go 1.26+ and run `scripts/build-nodes.sh linux` for Linux clients.
To build all clients before packaging xAgent, run `scripts/build-nodes.sh`
on macOS with `codesign`. All four Linux and Mac binaries are generated under
`xagent/integrations/devices/bin/`. CI builds them before the Python
distribution. For local integration testing on Linux or macOS:

```sh
work=$(mktemp -d)
(cd node && go test -race ./... && go test -c -o "$work/node.test")
XAGENT_NODE_TEST_BINARY="$work/node.test" uv run python -m unittest tests.test_linux_node
```

The integration test pairs a temporary client and executes fixed test commands
in a temporary directory. It requires no systemd installation.
