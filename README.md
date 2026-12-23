# xAgent

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

xAgent is a local-first AI agent platform that gives each agent its own identity, memory, workspace, and ongoing life.

An Agent remains the same individual across conversations with one or many people, observations, and private reflection. Its diary is one continuing experience stream, with clear attribution to people and settings; what it remembers and what it chooses to share with a particular audience are separate decisions.

## Install

Requires Python 3.11 or later.

```bash
curl -fsSL https://raw.githubusercontent.com/ZJCODE/xagent/main/install.sh | bash
# or
pip install myxagent
```

## Getting started

```bash
xagent
```

The interactive launcher creates and manages agents. You can reach an agent from the terminal, Web UI, voice, Weixin, or Feishu, and pair a [Linux server](docs/linux-node.md) or [Mac](docs/mac-node.md) from the Devices panel.

### Model provider

Creating an agent asks for a provider, model, and API key: OpenAI, DeepSeek, Qwen (DashScope), Anthropic, or any OpenAI- or Anthropic-compatible endpoint. Settings live under `provider` in `~/.xagent/agents/<name>/config.yaml`; after editing, run `xagent config validate` and restart the agent.

### Autonomy and permissions

Open **Settings → Autonomy & permissions** for the selected Agent. Changes take effect on restart. Both settings default to off, including for existing configurations.

```yaml
agent:
  subconscious_tools_enabled: false
  allow_outside_workspace: false
```

- Enable idle tools to let the Agent use its regular tool loop when it wakes without a request. It can work silently, run local commands, manage tasks, and use paired devices. The default wake interval is 1,800 seconds. Set `agent.subconscious_interval_seconds` to 0 to stop idle wakes entirely.
- Local commands can always use the network, including reachable local services. A script in `workspace/` can call an HTTPS API with both switches off. Commands can also send workspace data over the network.
- By default, local commands can read and write the Agent's `workspace/` and `skills/`. Commands start in `workspace/` and can run scripts in `../skills/`. Disabling a skill hides it from the catalog and `read_skill`. Its files and the skill enablement state remain accessible to local commands.
- Use `$TMPDIR` for temporary files. Each sandboxed command gets a private `/tmp` on Linux or a temporary directory inside the workspace on macOS. Save anything needed by later commands in the workspace.
- Sandboxed commands use the host's local time zone and have read-only access to system tools, libraries, time zone data, DNS settings and public CA certificates. macOS requires a working `/usr/bin/sandbox-exec`. Linux requires `/usr/bin/bwrap` (the `bubblewrap` package) and permission to create namespaces. If the sandbox cannot start, restricted commands do not run.
- Enable outside access only for a trusted Agent. Local commands then run with the host account's file permissions. Enabling both switches permits unattended changes outside the workspace. Paired nodes have independent permissions. Web file browsing, attachment delivery, and image viewing remain workspace-only.

Workspace isolation only applies to local file access. Commands can reach management services on the network, including local services. Keep administrative endpoints protected.

See [idle execution and delivery](docs/subconscious-design.md) for interruption, activity history, and recipient handling.

### Weixin

Run `xagent weixin setup --agent <name>`, or open **Settings → Chat channels → Weixin** in the Web UI and scan the QR code. Credentials are stored in the agent's `weixin/` directory. Direct messages only; by default only the account that scanned the code can trigger the agent. See [Weixin integration notes](xagent/integrations/weixin/README.md).

### Feishu

Scan the QR code in **Settings → Chat channels → Feishu**, or run `xagent feishu setup --agent <name>`, then `xagent channel feishu connect --agent <name>`. The QR flow requests the scopes it needs. Each agent connects its own bot; message it privately or @mention it in a group. Restart the agent after binding.

### Voice

The Voice page in the Web UI uses the browser's microphone and speaker, or a paired WebSocket voice device. No separate host process is needed.

## Mac and Linux Nodes

Pairing a node gives every Agent user full Shell access as the node account, so pair only with a trusted Agent and use matching builds. See the [Mac guide](docs/mac-node.md), [Linux guide](docs/linux-node.md), and [file transfer examples](docs/device-execution.md#return-files-from-a-mac-or-linux-node). Custom hardware and software can register through the [Device API](docs/device-execution.md).

## Updating and data

Run `xagent update` to upgrade. All data stays local under `~/.xagent/`; uninstalling the CLI (`uv tool uninstall myxagent` or `pip uninstall myxagent`) does not delete it.

## Changelog

Release notes live in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).
