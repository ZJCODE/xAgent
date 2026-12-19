# xAgent

[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

xAgent is a local-first AI agent platform that gives each agent its own identity, memory, workspace, and ongoing life.

An Agent remains the same individual across conversations with one or many people, observations, and private reflection. Its diary is one continuing experience stream, with clear attribution to people and settings; what it remembers and what it chooses to share with a particular audience are separate decisions.

Interact with your agents through the terminal, Web UI, voice, Weixin, or Feishu, and manage them from a unified interactive launcher.

## Mac and Linux Nodes

Pairing a Mac or Linux Node gives every Agent user full Shell access under
the Node account. Pair only with a trusted Agent. Both Nodes expose just
`shell` and report system metrics in device metadata.

Use `shell` with `action="exec"` and an `attachments` list to return files.
Include a command to generate the files or omit it to fetch existing files.
The Node sends bytes to the paired Agent through Device Media. Screenshots use
the same path as reports, logs and other files. After two seconds, poll the
returned job ID instead of repeating the command.

Use matching Agent and Node builds for this protocol. See the
[Mac guide](https://github.com/ZJCODE/xAgent/blob/main/docs/mac-node.md),
[Linux guide](https://github.com/ZJCODE/xAgent/blob/main/docs/linux-node.md)
and [file transfer examples](https://github.com/ZJCODE/xAgent/blob/main/docs/device-execution.md#return-files-from-a-mac-or-linux-node).

## What changed in 0.5.36

- Notes are self-contained Markdown files. Each file stores only its stable ID, title, search keys, date and one conclusion.
- Removed the `.metadata` directory, evidence sidecars, permission filtering and note-link graph. The operator decides where a note is reused.
- Projection updates replace one complete atomic note at a time. Existing notes remain readable and hand-editable.

## What changed in 0.5.35

- Each long-term note covers one reusable conclusion. Its title becomes the filename, and existing notes keep their IDs when rewritten.
- New evidence can correct or retire an obsolete conclusion. Archived notes leave search and recall. Age alone never expires a note.
- Long-term notes live in `memory/notes/`. Back up the whole directory, including `.metadata/` for access checks and `.archive/` for recovery. Keep a pre-upgrade snapshot for rollback to an older reader.

## What changed in 0.5.34

With streaming enabled, xAgent can show the beginning of an answer while the
model finishes writing it. This works automatically when the Responses API
labels the message as a final answer. Tool drafts stay private. You can still
ask follow-up questions and use skills as usual.

This release also improves connection reuse and prompt caching across tool
calls. In a [60-pair comparison with 0.5.33](https://github.com/ZJCODE/xAgent/blob/main/docs/pypi-0.5.33-comparison.md),
median time to the first visible answer text fell from 3.09 to 1.99 seconds.
Median completion time fell from 2.82 to 2.35 seconds. These figures come
from one model and ten synthetic tasks. Results vary by provider and workload.

## What changed in 0.5.33

Agents decide when to share updates and can use timing information without
routinely quoting an estimate. They are prompted to check that reminders
and follow-ups are arranged before promising them. Built-in tools have
shorter descriptions. If your prompts reference `attach_artifact` or
`see_image`, update them to `send_file` or `view_image`, respectively.

## What changed in 0.5.32

Agents can send a brief update while continuing to work. They use the expected
wait and the time since your latest message and their last update to decide
when to speak. Tool calls stay quiet unless the agent explicitly shares an
update or a file. To keep text accompanying tools private, ordinary replies
begin displaying or playing aloud once the model finishes that response.

## What changed in 0.5.31

Weixin can resume an interrupted request before model execution using the
original message and its preceding history. Scheduled tasks keep their full
instructions when the working summary advances. The Web UI flags interrupted
follow-ups for review, and tool batches wait for running synchronous tools
to finish before releasing the turn.

## What changed in 0.5.30

This release bundles Mac and Linux Node 1.0.3 for arm64 and amd64.
Both platforms now use full Shell access only. Pairing shows the shared
access warning before installation. The device list groups the update and
diagnostic commands together and shows a checkmark when a command is copied.

## What changed in 0.5.29

This release bundled Mac and Linux Node 1.0.2 for arm64 and amd64. It removed
the built-in desktop controller and added file return to Shell.

## What changed in 0.5.23

When a model generates invalid tool arguments, xAgent gives it up to two chances to correct the pending batch. It checks corrections against completed calls to prevent replay and reports blocked duplicates separately from invalid arguments.

## What changed in 0.5.21

Added a provider-agnostic global gateway configuration (`~/.xagent/config.yaml`), an isolated allowlist-only Device Gateway (`127.0.0.1:1416`) routing devices by `/a/<agent>/...`, and a same-origin browser voice WebSocket proxy (`/ws/voice/{session_id}`) so xAgent works cleanly behind dual-subdomain reverse proxies (such as Cloudflare Tunnel, Nginx, or Caddy). Devices UI now includes an inline public device URL editor with `/api/ready` readiness diagnostics, and per-agent `config.yaml` files are simplified by removing redundant `web:` blocks, legacy fields, and default boilerplate.

## What changed in 0.5.20

Consolidated daily diary pages now use a date-only `## YYYY-MM-DD` heading instead of carrying over the final slice's `HH:MM` timestamp, making it clear at a glance which past days have been rolled up while keeping `HH:MM` timestamps on live in-progress slices.

## What changed in 0.5.19

Daily diaries now wait for natural pauses instead of splitting active conversations every few minutes, ignore preface acknowledgments and empty attachment receipts in flush counts, and bucket cross-midnight windows under their actual message date. Completed multi-slice days consolidate into a single cohesive narrative during maintenance (archiving raw slices under `memory/.daily_raw/`), monthly summaries build on weekly summaries with chunked reduction, earlier-entry recall works across Chinese and English topics, and credential redaction no longer masks everyday mentions such as `token 统计` or `token budget`.

## What changed in 0.5.18

Generate pairing commands and codes from the host CLI with `xagent device pair linux`, `mac`, or a plain custom device. Copy the printed install command to the target computer. Each code lasts five minutes and replaces the previous unused one; use `--url` for a remote address and `--agent` to pick an Agent.

## What changed in 0.5.17

Linux and Mac nodes can now pair again after removal without losing workspace files. The pairing page opens custom devices directly on the pairing code.

## What changed in 0.5.16

**Settings → Devices** now offers Linux, Mac and Custom device. Copy one command to pair a server or Mac and see live resource usage. Custom hardware has a guided pairing flow.

## What changed in 0.5.15

`see_image` now keeps its images in a three-slot sliding window instead of counting against a fixed per-turn budget. Looking at a fourth image opens it and closes the oldest `see_image` image, replacing it with a one-line note carrying the path so it can be re-opened later; at most three new paths open per tool step, and user-sent images take priority over the agent's own. The five-image limit per message is unchanged.

## What changed in 0.5.14

Non-streaming channels such as Weixin and Feishu now send the text an agent writes alongside a tool call before the tool runs, so a short note like “checking now” reaches the chat instead of waiting until the turn is over. A turn that ends with `finish_without_reply` stays silent, and scheduled tasks no longer mistake that preface text for their final result.

## What changed in 0.5.13

Turn timing logs now total provider-reported input and output tokens across tool rounds and retries. Streaming updates count once per request. The log shows cache hits separately within input, preserves explicit zeros and flags incomplete totals when usage is missing.

## What changed in 0.5.12

xAgent now requires Python 3.11 or later and Pillow 13 or later. The installation includes PySocks for Trafilatura. Model requests use the timeout type exported by each provider SDK.

During idle moments the agent can follow up on shared interests or plans even without a new message. It considers contact preferences and unanswered messages before reaching out. The default interval remains 30 minutes. Set `agent.subconscious_interval_seconds` to 0 to disable proactive outreach.

## What changed in 0.5.11

`web_fetch` now reads long pages in sections of about 4,000 estimated tokens. It shares concurrent requests, caches eligible pages for up to five minutes and checks each redirect. Fetching uses direct public connections with a 12-second deadline. The DeepSeek fetch fallback is gone. DeepSeek web search remains available.

The device tool appears when a device is paired. Scheduled tasks use a shorter tool definition and still accept existing interval arguments. Built-in image generation has been removed. Existing image settings are ignored, and agents can still inspect and share saved images. Code calling the old storage methods `MarkdownMemory.search_keyword` or `MessageStorage.search_messages` should migrate to `search_memory`.

## What changed in 0.5.10

Failed memory updates now retain drafts for repair and review. Oversized notes can split at paragraph boundaries while keeping their citations. The runtime overview shows pending repairs. Use `xagent memory repairs` to list them.

Chat and heartbeat cycles no longer force telemetry exports. Langfuse media uploads default to off. This release also improves Weixin reconnection, retries transient HTTP 522 model errors, cleans up timed-out shell pipelines on POSIX and limits runtime log reads.

## What changed in 0.5.9

The Agent now favors direct answers when context is sufficient and uses targeted tool calls for missing details. Memory searches return five results by default, with shorter message excerpts. The Context inspector shows time to first text, model rounds, repeated tool calls and tool output size.

## What changed in 0.5.8

The Agent uses `search_memory` to find conversations, diary passages, notes and portraits, then `read_memory` to open a reference or browse the diary. Existing files stay in place.

In verified group conversations, the model can use private background about the speaker and up to two people uniquely identified by name in the latest message. The model decides what to share. Misidentification and unintended disclosure are possible. See [memory access and examples](docs/dynamic-context.md#explicit-history-tools).

## What changed in 0.5.7

Diary entries can now span several paragraphs when a conversation, a change of mind or a promise needs more context. Short observations can stay brief. The writer no longer rewrites entries automatically at 180 characters and can see more of the previous entries when following up.

## What changed in 0.5.6

Diary entries focus on one memorable moment and get a second editing pass when they exceed 180 characters. Diaries and periodic summaries filter common credential formats. This filter cannot catch every secret.

Relationship cards now keep a short private portrait. The Agent checks the speaker against original messages during updates and leaves message IDs out of the portrait. Room conversations use explicitly shared facts and eligible room notebook entries.

## What changed in 0.5.5

Private turns now read and refresh the working summary even when several people or rooms share the Agent. Recent messages retain their source labels while waiting for summary coverage.

**Privacy change for shared Agents** — Private turns can include other conversations and diary entries. The model decides what to disclose, so unintended disclosure is possible. Room turns, speaker cards and notebook access retain their existing restrictions.

## What changed in 0.5.4

Diary entries focus on memorable moments and skip consecutive repeats. Notes keep reusable conclusions, and relationship cards preserve preferences in context. Weekly, monthly and yearly reflections can be brief.

Context estimates now account for differences between ASCII and Chinese text. A restricted paragraph no longer hides a whole notebook card. Group replies can recall facts supported by the same speaker’s earlier messages in that room and app.

## What changed in 0.5.3

Private conversations can now search, open and recall notes backed only by diary entries. These notes are shared across eligible private conversations. Each cited paragraph requires access to all its sources. Other readable paragraphs stay available. No migration is needed.

## What changed in 0.5.2

Private conversations with an identified speaker now load that person’s relationship card directly, including older entries without citations. Explicit identity bindings resolve to the primary card. Feishu identities are scoped to the app, so older cards without an app ID need an explicit binding.

Use [history tools](docs/dynamic-context.md#explicit-history-tools) to browse diary pages and search both sides of conversations.

**Group privacy.** Feishu group replies can draw on private impressions and direct conversations with the speaker and people named in the message. The model decides what to disclose, so unintended disclosure is possible. See [group speaker cards](docs/dynamic-context.md#group-speaker-cards) for identity checks and explicitly shared facts.

## What changed in 0.5.1

The Context inspector now shows estimated token usage when collapsed. Expand it to see a responsive breakdown, including **Prior context summary**, the condensed record of earlier conversations and observations.

## What changed in 0.5.0

Every conversation now uses [dynamic context](docs/dynamic-context.md). The Agent can recall relevant historical statements, distinguish current facts from dated recollections, and check the audience before drawing on private evidence. Open **Context inspector** in the Web UI runtime overview to review token estimates, reported model usage and memory selection for recent turns.

## Features

- **Local-first** — Agent data is stored on your own machine.
- **Independent agents** — Each agent has its own identity, memory, diary, workspace, skills, tasks, logs, and channel state.
- **Multiple interfaces** — Use xAgent from the terminal, Web UI, voice, Weixin, or Feishu.
- **Unified management** — Create, configure, and manage agents from one interactive launcher.
- **External execution** — Connect a [Linux server](docs/linux-node.md) or [Mac](docs/mac-node.md) from the Devices panel with one command, or register custom hardware and software through the [Device API](docs/device-execution.md).

## Requirements

- Python 3.11 or later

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

If the Agent is already running when you bind it, restart it before connecting. For an existing Feishu application, use `xagent feishu setup --app-id cli_xxx` and enter the secret at the prompt. Enable its bot capability, subscribe to `im.message.receive_v1` over WebSocket, and publish the configuration. The QR flow requests application scopes for direct messages, group mentions and ordinary group messages, sending as the bot, reading the chat mode, resolving group sender names, and exchanging attachments (`im:message.p2p_msg:readonly`, `im:message.group_at_msg:readonly`, `im:message.group_msg`, `im:message:send_as_bot`, `im:chat:read`, `im:chat.members:read`, `im:message:readonly`, `im:resource`).

Each Agent connects its own bot. Send the bot a text message privately or @mention it in a group or topic. Ask for a reminder in that conversation to have it delivered there. Topic delivery requires the original reply target to remain available. The Agent and Feishu connection must be available for delivery.

The bot can receive images, files, video, and voice messages in direct messages and groups. Received files are saved in the Agent workspace. The Agent can inspect images when its model supports vision and can reply with workspace attachments in the same conversation. In the [Feishu developer console](https://open.feishu.cn/app), enable `im:message:readonly` to download attachments from incoming messages. To upload attachments for replies, enable `im:resource`. Publish a new app version after changing the scopes.

Add the bot to a group and it will use that group's recent conversation to decide when to speak. Mention it or reply to its message to request an action. If an existing app only receives mentions, enable the tenant scope `im:message.group_msg` in the Feishu developer console and publish a new version. To show group speakers by name, enable `im:chat.members:read` and publish the app. Group messages still work if a name is unavailable.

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
