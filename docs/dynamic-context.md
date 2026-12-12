# Dynamic initial context

The shared diary, original messages, working summary and attributed projections remain authoritative. This branch adds optional retrieval to the first model call. It does not change the format of memory files or require an additional model call.

## Trial and rollback

Restart the Agent process with one of these environment settings. Start in shadow mode.

```sh
XAGENT_CONTEXT_MODE=shadow xagent
XAGENT_CONTEXT_MODE=dynamic xagent
XAGENT_CONTEXT_MODE=legacy xagent
```

Use the checkout's Python environment. Unset or invalid mode selects legacy. Shadow runs the proposal and can populate the cache, but sends the legacy prompt. Dynamic also restricts rooms and may omit optional blocks. Shadow is therefore a retrieval comparison, not an exact simulation of room policy. Legacy still benefits from the new SQLite indexes.

| Setting | Default | Meaning |
| --- | ---: | --- |
| XAGENT_CONTEXT_LIMIT | 16000 | Estimated token cap for initial turn messages |
| XAGENT_CONTEXT_WINDOW | 0 | Set to the actual provider window to subtract instructions, tools, configured maximum output and margin |
| XAGENT_CONTEXT_MARGIN | 1500 | Extra reserve when the window is known |

The estimator uses UTF-8 bytes and a fixed image allowance. It cannot guarantee model-specific token counts. If the initial input cannot fit, the turn ends with an explicit input error. With a configured window, a later oversized tool or steering update stops before the next provider call. Earlier actions are not rolled back. No tool pairs are truncated. Debug logging for xagent.core.context.diagnostics shows timing, estimates, candidate counts and removed layers without prompt bodies. Selected is measured before budget pruning.

## Inspect a turn

Open the runtime overview after a chat and expand **Context inspector**. The latest 12 chat turns live in memory on each Agent. Use the selector to pin a turn while status refreshes. Restarting clears this view. It contains aggregate numbers and layer names only.

The budget meter covers dynamic turn messages, while the provider input also includes fixed instructions and tools. The layer rows are estimates before formatting and do not sum to the total. Shadow mode shows the candidate budget alongside the usage of the legacy prompt. Actual usage is recorded for the first model iteration when Chat Completions, Responses or Anthropic return it. A dash indicates missing data. Retries and later tool iterations are not a billing ledger.

## Storage and recovery

Each eligible lookup checks up to 128 recent private rows and up to 80 indexed hits. The sidecar beside the messages database has the suffix .recall.db. Its hashed terms are sensitive and are not encrypted. Treat it like the source database. Each term lookup advances up to 256 rows, so old histories can take many turns to populate. Only original records that still exist and pass audience and text checks can be returned. A missing FTS5 extension or damaged cache falls back to bounded history. Rebuild after manual edits or corruption, with the Agent stopped.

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
- Private recall uses user statements. Dynamic rooms use the channel transcript and current message. The executor rejects search_memory, search_note and read_note in rooms.
- Diary corroboration checks exact quotes on the source date without exposing surrounding entries. Daily writing and corrections remain in the existing maintenance path.
- Memory stays unified. The cache is disposable and stores no alternative narrative.
- The Agent decides what to express from eligible evidence. Dynamic mixed-audience turns skip global summaries and diary text, keep matching direct exchanges and shared device observations, and require live evidence for added relationship claims. A device observation stays an observation. A cited proactive delivery requires an original record matching the recipient before reserving a receipt.
- Built-in notebook tools require every paragraph of a visible note to have matching sources. A missing or mixed citation hides the card. Source checks cover at most 800 references per snapshot. Uncited spontaneous messages, custom tools and arbitrary generated text are outside these provenance checks.
- Added judgments require all citations in the verified selection. Source IDs, date and speaker accompany historical evidence. Statements are dated, not automatically treated as current facts.
- Calendar filters use local dates. Topic expansion is lexical and limited. Retrieval prefers the latest explicit first-person residence or preferred-name statement when asking about the present. Historical queries keep older evidence. No statements are rewritten. Free-form contradictions still require the model and existing correction pipeline.

## Release gates

Keep legacy as default pending a representative multilingual recall evaluation, disclosure tests covering outbound paths, provider token calibration and live channel integration tests.
