# xAgent

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

xAgent is a local-first AI agent platform that gives each agent its own identity, memory, workspace, and ongoing life.

An Agent remains the same individual across conversations with one or many people, observations, and private reflection. Its diary is one continuing experience stream, with clear attribution to people and settings; what it remembers and what it chooses to share with a particular audience are separate decisions.

Interact with your agents through the terminal, Web UI, voice, Weixin, or Feishu, and manage them from a unified interactive launcher.

## Installation

Requires Python 3.11 or later.

```bash
# official script
curl -fsSL https://raw.githubusercontent.com/ZJCODE/xagent/main/install.sh | bash

# or pip
pip install myxagent
```

## Getting Started

```bash
xagent
```

The interactive launcher guides you through creating and managing agents.

### Model provider

Creating an agent asks for a provider, model, and API key. Setup supports OpenAI, DeepSeek, Qwen (DashScope), Anthropic, and custom OpenAI- or Anthropic-compatible endpoints. The result is written under `provider` in `~/.xagent/agents/<name>/config.yaml`; edit that file to change `api_key`, `model`, or `base_url` later, then check it with `xagent config validate` and restart the agent. `xagent setup --agent <name> --force` rewrites `config.yaml` and `identity.md` from scratch.

### Feishu

In the Web UI, open **Settings → Chat channels → Feishu** and scan the QR code with Feishu. From a terminal, run:

```bash
xagent feishu setup --agent my-agent
xagent start --agent my-agent
xagent channel feishu connect --agent my-agent
```

Restart a running agent after binding it. For an existing Feishu app, use `xagent feishu setup --app-id cli_xxx` and enter the secret at the prompt; enable the bot capability, subscribe to `im.message.receive_v1` over WebSocket, and publish the app. The QR flow requests the scopes it needs, including reading messages and sending or downloading attachments.

Each agent connects its own bot. Message it privately or @mention it in a group or topic; the bot reads recent messages in a group to decide when to speak. To download attachments from incoming messages, enable `im:message:readonly`; to upload replies, enable `im:resource`. To show group speakers by name, enable `im:chat.members:read`. Publish a new app version after changing scopes.

### Weixin

In the Web UI, open **Settings → Chat channels → Weixin** and scan the QR code with Weixin, or run:

```bash
xagent weixin setup --agent my-agent
xagent start --agent my-agent
xagent channel weixin connect --agent my-agent
```

Setup logs in to the Weixin iLink Bot API with a QR code and stores credentials in the agent's `weixin/` directory. Direct messages only; group messages are ignored. By default only the account that scanned the code can trigger the agent. See the [Weixin integration notes](xagent/integrations/weixin/README.md) for access options, media, and delivery behavior.

### Voice

Open the Voice page in the Web UI; it uses the browser's microphone and speaker, or a paired WebSocket voice device. Shared voice settings live under Agent. No separate host voice process is needed.

## Features

- **Local-first** — Agent data is stored on your own machine.
- **Independent agents** — Each agent has its own identity, memory, diary, workspace, skills, tasks, logs, and channel state.
- **Multiple interfaces** — Use xAgent from the terminal, Web UI, voice, Weixin, or Feishu.
- **Unified management** — Create, configure, and manage agents from one interactive launcher.
- **External execution** — Connect a [Linux server](docs/linux-node.md) or [Mac](docs/mac-node.md) from the Devices panel with one command, or register custom hardware and software through the [Device API](docs/device-execution.md).

## Mac and Linux Nodes

Pairing a Mac or Linux Node gives every Agent user full Shell access as the Node account, so pair only with a trusted Agent. Use matching Agent and Node builds. See the [Mac guide](docs/mac-node.md), [Linux guide](docs/linux-node.md), and [file transfer examples](docs/device-execution.md#return-files-from-a-mac-or-linux-node).

## Updating

```bash
xagent update
```

## Local Data

All xAgent data is stored locally in `~/.xagent/`, with each agent under `~/.xagent/agents/`.

## Uninstallation

```bash
# installed with the official script
uv tool uninstall myxagent

# installed with pip
pip uninstall myxagent
```

Uninstalling the CLI does not delete data under `~/.xagent/`. Remove that directory manually only when you no longer need it.

## Changelog

Release notes for every version live in [CHANGELOG.md](CHANGELOG.md). Recent releases:

- **[0.5.36](CHANGELOG.md#0536)** — Notes are self-contained Markdown files; `.metadata`, evidence sidecars, permission filtering and the note-link graph were removed.
- **[0.5.35](CHANGELOG.md#0535)** — Each note holds one reusable conclusion, its title becomes the filename, and existing notes keep their IDs when rewritten.
- **[0.5.34](CHANGELOG.md#0534)** — Final answers stream while the model writes them, with connection reuse and prompt caching across tool calls.

## License

xAgent is released under the [MIT License](LICENSE).
