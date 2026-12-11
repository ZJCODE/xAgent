# xAgent

[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

xAgent is a local-first AI agent platform that gives each agent its own identity, memory, workspace, and ongoing life.

An Agent remains the same individual across conversations with one or many people, observations, and private reflection. Its diary is one continuing experience stream, with clear attribution to people and settings; what it remembers and what it chooses to share with a particular audience are separate decisions.

Interact with your agents through the terminal, Web UI, voice, Weixin, or Feishu, and manage them from a unified interactive launcher.

## Features

- **Local-first** — Agent data is stored on your own machine.
- **Independent agents** — Each agent has its own identity, memory, diary, workspace, skills, tasks, logs, and channel state.
- **Multiple interfaces** — Use xAgent from the terminal, Web UI, voice, Weixin, or Feishu.
- **Unified management** — Create, configure, and manage agents from one interactive launcher.
- **External execution** — Connect hardware or software devices to the Agent API and call their declared capabilities through one generic tool.

## Requirements

- Python 3.10 or later

## Installation

### Install with the official script

```bash
curl -fsSL https://raw.githubusercontent.com/ZJCODE/xagent/main/install.sh | bash
```

### Install with pip

```bash
pip install myxagent
```

Voice uses the browser’s microphone and speaker or a paired WebSocket voice device. Configure shared voice settings in Agent, then open Voice; no separate Host voice startup is needed. The Agent server does not capture local audio.

Browser voice includes Opus support by default. A startup codec self-test selects Opus for both directions, with a fixed PCM profile available when native browser codecs are unsupported. Current browsers with AudioWorklet support and audio protocol 2 are required.

## Getting Started

After installation, launch xAgent with:

```bash
xagent
```

The interactive launcher will guide you through creating and managing your agents.

### Feishu

In the Web UI, open **Settings → Chat channels → Feishu**, scan the QR code with Feishu and confirm the application. You can also choose **Use existing app**. From a terminal, run:

```bash
xagent feishu setup --agent my-agent
xagent start --agent my-agent
xagent channel feishu connect --agent my-agent
```

If the Agent is already running when you bind it, restart it before connecting. For an existing Feishu application, use `xagent feishu setup --app-id cli_xxx` and enter the secret at the prompt. Enable its bot capability, subscribe to `im.message.receive_v1` over WebSocket, and publish the configuration. The QR flow requests application scopes for direct messages, group mentions, sending as the bot, and reading the chat mode (`im:message.p2p_msg:readonly`, `im:message.group_at_msg:readonly`, `im:message:send_as_bot`, `im:chat:read`).

Each Agent connects its own bot. Send the bot a text message privately or @mention it in a group or topic. Ask for a reminder in that conversation to have it delivered there. Topic delivery requires the original reply target to remain available. The Agent and Feishu connection must be available for delivery.

For natural participation, grant the existing Feishu app the tenant scope `im:message.group_msg` and publish the change. In each group, the group owner can @mention the bot with **开启自然参与** or **关闭自然参与**. Alternatively run `xagent feishu group oc_GROUP_ID on --agent my-agent` (also accepts `off` and `status`). Changes take effect immediately. Other groups keep mention-only behavior. In an enabled group the Agent uses recent messages from the current conversation to decide whether to join. Mention it or reply directly to its message to request an action.

### Image generation

Enable **Image** in the agent settings to use OpenAI or Qwen. OpenAI defaults to `gpt-image-2.6-flare` for everyday generation. Set `image_generation.model` to `gpt-image-2.6-sunburst` for more detailed compositions. Qwen defaults to `qwen-image-3.0-pro`. With `size: auto`, Qwen 3.0 chooses dimensions from the prompt.

If an existing agent has a model pinned in `config.yaml`, update `image_generation.model` or remove that key to follow the provider default, then restart the agent.

## Updating

Update xAgent without changing how it was installed:

```bash
xagent update
```

## Local Data

All xAgent data is stored locally in:

```text
~/.xagent/
```

Agent-specific data is stored under:

```text
~/.xagent/agents/
```

## Uninstallation

If xAgent was installed with the official installation script:

```bash
uv tool uninstall myxagent
```

If xAgent was installed with pip:

```bash
pip uninstall myxagent
```

Uninstalling the CLI does not delete data stored under:

```text
~/.xagent/
```

Remove that directory manually only when you no longer need your local agent data.

## License

xAgent is released under the [MIT License](LICENSE).
