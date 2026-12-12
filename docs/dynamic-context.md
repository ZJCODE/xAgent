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

The estimator uses UTF-8 bytes and a fixed image allowance. It cannot guarantee model-specific token counts. A fixed input that cannot fit raises ContextOverflow. Later tool iterations keep their existing behavior. Debug logging for xagent.core.context.diagnostics shows timing, estimates, candidate counts and removed layers without prompt bodies. Selected is measured before budget pruning.

## Storage and recovery

Each eligible lookup checks up to 128 recent private rows and up to 80 indexed hits. The sidecar beside the messages database has the suffix .recall.db. Its hashed terms are sensitive and are not encrypted. Treat it like the source database. Each term lookup advances up to 256 rows, so old histories can take many turns to populate. Only original records that still exist and pass audience and text checks can be returned. A missing FTS5 extension or damaged cache falls back to bounded history. Rebuild after manual edits or corruption, with the Agent stopped.

```sh
python -m xagent.components.message.recall_index /absolute/path/to/messages.db
python -m scripts.benchmark_context --rows 100000
python -m unittest discover -s tests -p test_dynamic_context.py
```

The benchmark measures repeated retrieval of one known record among synthetic unrelated messages after a full rebuild. It does not measure model latency or corpus-wide recall.

## Goal check

- Identity remains a single Agent with one first-person diary.
- Speaker identity uses channel and stable sender ID. Only explicit local relationship bindings extend lookup, up to three peers. Feishu requires the same app namespace and does not follow cross-channel aliases.
- Private recall uses user statements. Dynamic rooms use the channel transcript and current message. The executor rejects search_memory, search_note and read_note in rooms.
- Diary corroboration checks exact quotes on the source date without exposing surrounding entries. Daily writing and corrections remain in the existing maintenance path.
- Memory stays unified. The cache is disposable and stores no alternative narrative.
- The Agent decides what to express from eligible evidence. Restrictions on new recall do not constitute a global privacy filter over pre-existing private prompts, unrelated tools, proactive sends or background actions.
- Added judgments require all citations in the verified selection. Source IDs, date and speaker accompany historical evidence. Statements are dated, not automatically treated as current facts.
- Calendar filters use local dates. Topic expansion is lexical and limited. Free-form contradictions still require the model and existing correction pipeline.

## Release gates

Keep legacy as default pending a representative multilingual recall evaluation, disclosure tests covering outbound paths, provider token calibration and live channel integration tests. Current diagnostics use logs only.
