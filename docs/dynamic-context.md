# Dynamic context in xAgent

Every chat turn uses the same context builder. It combines recent conversation, working context, attributed memories and relevant historical statements within an estimated budget. The builder reads the existing experience stream and makes no additional model request.

## Group speaker cards

In Feishu groups, addressed replies and participation decisions use the current speaker’s group display name and up to two earlier short messages by that speaker from the last 24 room messages. Each topic has its own room. The normal group transcript still contains messages from other members. The profile may include explicitly shared facts and up to six matching notebook paragraphs. Every notebook citation must resolve to an earlier message by this speaker in this exact application and room. Without an identified speaker and channel binding, the group gets no profile.

Both addressed and spontaneous group replies can use private portraits. The Agent resolves the speaker by stable identity and explicit bindings. It also looks for up to two people named in the latest message, using unique display names from relationship cards. Duplicate names are skipped. A textual match is an inference and can be wrong. The model sees these impressions under `private_background`, separate from facts shared with this room.

On addressed turns the model can use `search_memory` and `read_memory` for these people's portraits, direct exchanges, earlier statements in this room and notebook paragraphs supported by those room statements. A diary search in a room can return a paragraph up to 1,000 characters long containing a matching user statement of at least ten characters verbatim on the same day. Other details in that paragraph may also be visible to the model. The tool checks both the participant and the application namespace. A tool argument cannot add a new person. Full diary browsing, the global working summary and unrestricted notebook access stay out of group turns.

**Privacy tradeoff.** The model decides what to disclose in the group. A mention alone grants no permission to share. Instructions ask the model to keep private details out of replies and external lookups, but accidental disclosure remains possible.

To share selected facts, create `memory/relationships/room_profiles.json` in the Agent directory. Use the exact application namespace, the exact room ID (including the topic ID where applicable), and the speaker’s person key. If that key has an explicit binding, use the primary key. For example:

```json
{
  "feishu:cli_example": {
    "oc_example/omt_topic": {
      "feishu:cli_example:ou_example": ["Coordinates the release in this group."]
    }
  }
}
```

Only publish information every member of that room may see. Up to six nonempty strings of at most 240 characters each are included. Changes apply on the next turn. Removing a fact stops future profile inclusion but does not erase previously sent replies. The Context inspector shows whether a room profile was used on an addressed turn without showing its contents.

## Budget settings

Set these optional environment variables before starting the Agent.

| Setting | Default | Meaning |
| --- | ---: | --- |
| XAGENT_CONTEXT_LIMIT | 16000 | Estimated token cap for initial turn messages |
| XAGENT_CONTEXT_WINDOW | 0 | Set to the actual provider window to subtract instructions, tools, configured maximum output and margin |
| XAGENT_CONTEXT_MARGIN | 1500 | Extra reserve when the window is known |

The estimator counts roughly four ASCII characters or one Han character per token and uses a fixed image allowance. The same estimate applies to instructions, tools, history and individual memory entries. It cannot guarantee model-specific token counts. If the initial input cannot fit, the turn ends with an explicit input error. With a configured window, a later oversized tool or steering update stops before the next provider call. Earlier actions are not rolled back. No tool pairs are truncated. Debug logging for xagent.core.context.diagnostics shows timing, estimates, candidate counts and removed layers without prompt bodies. Selected is measured before budget pruning.

## Persistent context

A private turn reads only the current speaker’s card, including uncited statements, before budget trimming. An explicit identity binding resolves to the primary card. Other participants in recent history never add cards. Scheduled work, missing identities and memory-disabled messages cannot load private cards. Information on a card may come from other conversations.

The local operator Web UI uses the API identity namespace. Trusted runtime integrations can set identity_verified in message metadata after authenticating the speaker. Public chat requests cannot set this flag or unlock a whole card with a user ID alone. Feishu uses feishu:APP_ID:SENDER_ID for both new projections and private reads. Older unscoped cards require an explicit binding after the operator confirms ownership.

Eligible private turns load today’s and yesterday’s diary by default, the current speaker’s relationship card and any available prior context summary independently of query terms. The local diary window still respects the configured number of days. Changes to daily files and the last card invalidate their cached text. Diary, notebook and history evidence retain their own checks.

| Layer | Estimated token target |
| --- | ---: |
| Recent diary, newest end first when shortened | 2000 |
| Speaker relationship | 1000 |
| Prior context summary | 1500 |
| Matching notes | 800 |
| Historical evidence | 800 |

The 16,000-token default is shared. The builder first estimates the rendered prompt with all selected entries intact. If it fits, individual targets do not truncate anything. Otherwise the builder reclaims borrowed space from complete entries, dropping the oldest diary entries and lower-ranked matches first within each layer. Speaker headers travel with their first claim and note titles with their snippets. Single entries larger than the entire budget are omitted immediately. The builder then reduces recall, notes and older history before sacrificing the prior context summary, diary or card. The background summarizer controls summary length at generation time. During prompt assembly the summary stays whole. The current request must fit. Recall excludes the raw transcript selected by the renderer before budget pruning. The default 12-message target may be exceeded until compaction catches up.

## Inspect a turn

Open the runtime overview after a chat and expand **Context inspector**. The latest 12 chat turns live in memory on each Agent. Use the selector to pin a turn while status refreshes. Restarting clears this view. The inspector explains empty layers and reports follow-up memory searches and returned quote counts separately. It contains no prompt text.

The budget meter covers dynamic turn messages, while the provider input also includes fixed instructions and tools. The layer rows are estimates before formatting and do not sum to the total. Actual usage is recorded for the first model iteration when Chat Completions, Responses or Anthropic return it. A dash indicates missing data. Retries and later tool iterations are not a billing ledger.

### Response efficiency

The inspector and the `Turn timing` log entry track the same per-turn counters. First text starts at context preparation and ends when the Agent emits its first nonblank text, including an explicit update. This includes waiting for the model to finish the response so the core can distinguish a reply from text accompanying tools. Queueing before the turn and delivery to the user are outside this measurement. A silent turn has no first-text value.

The turn report and log sum provider-reported `tokens_in` and `tokens_out` across model rounds and retries. Streaming updates replace earlier values for the same request. `tokens_cached` is the cache-hit portion of input. Anthropic cache writes count only toward input. Missing counts remain null (`None` in logs), while an explicit zero stays zero. `tokens_partial` lists totals reported by only some attempts. These counters cannot capture usage hidden by the SDK. The inspector's provider counts describe the last attempt of the first model round.

Each model duration sums time waiting for events in one model round. Tool calls count requests handed to the executor, including denied requests. A repeat uses the same tool and JSON arguments in one turn, ignoring object key order. Polling may intentionally repeat a request. A different page cursor is a distinct request. Tool characters count text returned to the model across all batches. The new metrics store no arguments or results.

Use `python -m scripts.benchmark_live_chat --case diary --samples 1` for a synthetic day recap or `--case both` for a rewrite and a skill-assisted lookup. These use the configured model and may incur charges. Compare calls, time to first text and answer quality across several samples.

### Optional telemetry

With Langfuse enabled, the SDK exports batches on its worker thread. Chat
turns and heartbeat cycles never force a flush. The SDK request timeout is
two seconds. Media upload defaults to off unless the operator explicitly
sets `LANGFUSE_MEDIA_UPLOAD_ENABLED=true` before startup. The SDK controls
its own retry and process-exit behavior. On normal runtime shutdown xAgent
waits up to two seconds for a worker-thread flush. A timeout stops the
application-level wait and cannot interrupt an SDK call already in progress.
Telemetry may be incomplete when the collector is unavailable.

## Explicit history tools

Use current context when it answers the question. Choose the most direct available tool for missing information or requested actions. Batch independent work, reuse valid results and verify consequential outcomes. There is no new call limit or result cache.

For a day recap in a private conversation, open its diary first. Search original exchanges if a specific detail matters or the user wants a fuller account. Keep time constraints in `date`. A query such as “yesterday” matches literal words in the content.

- Use `search_memory(query=["book", "reading"], source="messages")` to check what was said, including explicitly addressed replies. Omit the query to browse recent items. Terms use literal OR matching. Try synonyms and check later corrections.
- Select `all` (default), `messages`, `diary`, `notes` or `relationships`. The optional `person` filter selects conversations and portraits by name or ID. The optional `date` filter takes local YYYY, YYYY-MM, YYYY-MM-DD or an inclusive range such as `2026-08 to 2026-09`. Dates refer to message time, daily diary page, note creation or portrait update. Undated private diary searches include periodic summaries.
- Pass the returned `ref` to `read_memory`. A message opens the requested record first and up to two nearby records on either side from the same conversation. A diary passage reference identifies the matching text and expires on rewrite. A note opens its sources and linked summaries. Access is checked again when opening.
- In private turns use `read_memory(ref="diary:recent")` for daily pages, `diary:2026-08-20 to 2026-08-31` for a daily range, or open one calendar page with `diary:2026-08-20`, `diary:2026-W34`, `diary:2026-08` or `diary:2026`.
- Search defaults to five hits. Message excerpts include up to 200 characters plus ellipses. If more evidence is needed, repeat the same search or paged read with `cursor=next_cursor`. A null cursor ends the results. Search, message and diary pages contain up to 20 items and 6,000 characters of evidence excluding metadata. Long entries continue on the next page.
- The workspace shell guard redirects common direct history probes to the memory tools. Run storage maintenance from the operator CLI. The command guard cannot isolate arbitrary scripts. Use OS isolation for untrusted shell access.

## Storage and recovery

Runtime startup schedules background indexing. Writes wake the same worker. Each transaction processes up to 512 messages. Queries never advance the cursor. Until catch-up finishes, an older record may be missing. Reads can inspect up to 128 recent unindexed rows. Date-only reads use the same bounded window. The adjacent .recall.db contains sensitive hashed terms and timestamps. It is disposable and unencrypted. Stop the Agent before rebuilding after manual edits or corruption.

Automatic recall considers up to 12 candidates and returns at most three quotes with a soft target of 800 estimated tokens, with a 50 ms time budget. Explicit search queries live records independently of this cache. Automatic recall checks live originals and may include supporting cited judgments and diary confirmations. It uses Unicode normalization, Han bigrams and identifier components. Audience is part of each key. FTS5 ranks indexed evidence by BM25 before limiting, breaking ties by timestamp then ID. Very common terms may exhaust the budget. An empty result does not imply the event never happened.

```sh
python -m xagent.components.message.recall_index /absolute/path/to/messages.db
python -m scripts.benchmark_context --rows 100000
python -m scripts.evaluate_recall
python -m unittest discover -s tests -p test_dynamic_context.py
```

The offline regression suite checks 13 English and Chinese synthetic queries against dated statements, multiple speakers and 300 distractors. It checks source IDs, not generated replies. The benchmark measures repeated retrieval of one known record among synthetic unrelated messages after a full rebuild. It does not measure model latency or corpus-wide recall.

## Goal check

- Identity remains a single Agent with one first-person diary.
- Speaker identity uses channel and stable sender ID. Only explicit local relationship bindings extend lookup, up to three peers. Feishu requires the same app namespace and does not follow cross-channel aliases.
- Automatic private recall uses user statements. Verified rooms can search relevant personal exchanges. Both tools require a verified group speaker in room turns.
- Automatic diary corroboration checks exact quotes on the source date without exposing surrounding entries. Daily writing and corrections remain in the existing maintenance path.
- Memory stays unified. The cache is disposable and stores no alternative narrative.
- Private turns read the shared working summary and trigger its background refresh. Recent messages beyond the summary cursor retain their speaker, channel, room, application namespace and recipient when available. A change of audience does not remove earlier messages or ordinary diary context. The model must decide what it can disclose to the current audience. This carries a risk of unintended disclosure. Speaker cards, notebook queries, recall and proactive delivery keep their separate access checks. A device observation stays an observation. A cited proactive delivery requires an original record matching the recipient before reserving a receipt.
- Notebook search, reading and prompt recall share the same private-turn rules. Diary-only notes are shared across eligible private turns. Each cited paragraph requires every referenced message to be available to the current audience. A missing or restricted source hides that paragraph. Document-level references still apply together to unassigned text. A citation key must match a complete trimmed paragraph exactly, including punctuation. Reconfirming unchanged text preserves its existing citations. Notes without either source stay hidden. Uncited spontaneous messages, custom tools and arbitrary generated text are outside these provenance checks.
- Added judgments require all citations in the verified selection. Source IDs, date and speaker accompany historical evidence. Statements are dated, not automatically treated as current facts.
- Calendar filters use local dates. Queries use the current message alone. For narrow questions about current residence or preferred name, automatic recall expands search terms and prefers the most recent matching first-person statement among retrieved candidates. This heuristic can miss corrections. Dated queries preserve historical alternatives. Search again with alternate wording or translations and check dates, questions and later corrections before drawing conclusions. The evaluation keeps the original strict current-fact checks and reports scripted follow-up searches separately.
