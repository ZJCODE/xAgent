# Dynamic context in xAgent

Every chat turn uses the same context builder. It combines recent conversation, working context, attributed memories and relevant historical statements within an estimated budget. The builder reads the existing experience stream and makes no additional model request.

## Budget settings

Set these optional environment variables before starting the Agent.

| Setting | Default | Meaning |
| --- | ---: | --- |
| XAGENT_CONTEXT_LIMIT | 16000 | Estimated token cap for initial turn messages |
| XAGENT_CONTEXT_WINDOW | 0 | Set to the actual provider window to subtract instructions, tools, configured maximum output and margin |
| XAGENT_CONTEXT_MARGIN | 1500 | Extra reserve when the window is known |

The estimator uses UTF-8 bytes and a fixed image allowance. It cannot guarantee model-specific token counts. If the initial input cannot fit, the turn ends with an explicit input error. With a configured window, a later oversized tool or steering update stops before the next provider call. Earlier actions are not rolled back. No tool pairs are truncated. Debug logging for xagent.core.context.diagnostics shows timing, estimates, candidate counts and removed layers without prompt bodies. Selected is measured before budget pruning.

## Persistent context

The Context inspector counts verified facts before budget trimming. For the current speaker’s card, the Agent can recover a missing citation when the entire claim matches an earlier permitted private message after trimming whitespace. It checks the first 64 uncited claims, skips text under four characters, text over 8192 characters and questions ending in ? or ？. The background index adds hashed full-message keys. Recent messages are checked during backfill. Cached matches always require a live source check. This recovery lasts only for the turn and never overrides a failed citation.

For paraphrases, a later memory update can attach new evidence to the same claim ID when the person independently confirms the entire fact. The update does not infer a citation from keyword overlap or document-level references.

Eligible private turns load today’s and yesterday’s diary by default, the current speaker’s verified relationship card and any available prior context summary independently of query terms. The local diary window still respects the configured number of days. Changes to daily files and the last card invalidate their cached text. Citation checks run on every turn.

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

## Storage and recovery

Runtime startup schedules background indexing. Writes wake the same worker. Each transaction processes up to 512 messages. Queries never advance the cursor. Until catch-up finishes, an older record may be missing. Reads can inspect up to 128 recent unindexed rows. Date-only reads use the same bounded window. The adjacent .recall.db contains sensitive hashed terms and timestamps. It is disposable and unencrypted. Stop the Agent before rebuilding after manual edits or corruption.

Automatic recall considers up to 12 candidates and returns at most three quotes with a soft target of 800 estimated tokens, with a 50 ms time budget. Active search considers up to 40 candidates, ten quotes and 3,000 estimated tokens in 300 ms. Both check live originals and may include supporting cited judgments and diary confirmations. They use Unicode normalization, Han bigrams and identifier components. Audience is part of each key. FTS5 ranks indexed evidence by BM25 before limiting, breaking ties by timestamp then ID. Very common terms may exhaust the budget. An empty result does not imply the event never happened.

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
- Private recall uses user statements. Rooms use the channel transcript and current message. The executor rejects search_memory, search_note and read_note in rooms.
- Diary corroboration checks exact quotes on the source date without exposing surrounding entries. Daily writing and corrections remain in the existing maintenance path.
- Memory stays unified. The cache is disposable and stores no alternative narrative.
- The Agent decides what to express from eligible evidence. Mixed-audience turns skip global summaries, restrict diary paragraphs to exact verified quotes from the current speaker, keep matching direct exchanges and shared device observations, and require live evidence for added relationship claims. A device observation stays an observation. A cited proactive delivery requires an original record matching the recipient before reserving a receipt.
- Built-in notebook tools require every paragraph of a visible note to have matching sources. A missing or mixed citation hides the card. Source checks cover at most 800 references per snapshot. Uncited spontaneous messages, custom tools and arbitrary generated text are outside these provenance checks.
- Added judgments require all citations in the verified selection. Source IDs, date and speaker accompany historical evidence. Statements are dated, not automatically treated as current facts.
- Calendar filters use local dates. Queries use the current message alone. The index has no domain synonym or fact replacement rules. Search again with alternate wording or translations and check dates, questions and later corrections before drawing conclusions. The evaluation keeps the original strict current-fact checks and reports scripted follow-up searches separately.
