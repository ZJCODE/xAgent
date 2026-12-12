# Experience-grounded memory

Daily diary entries, relationship cards and notebook conclusions draw on the same
attributed experience records. Each serves a different purpose.

| View | Question | Content |
| --- | --- | --- |
| Diary | What happened? | Experiences, attribution, important details and reasons |
| Relationships | How do I understand and interact with this person? | Relevant background, preferences, boundaries, important shared experience |
| Notes | What conclusion can I reuse about this topic? | Project constraints, decisions and reasons, verified methods, grounded understanding |

A quiet exchange can leave all three unchanged. Skip routine checks, greetings
and passing status updates. A diary entry usually needs only one to three sentences.
The writer skips consecutive identical entries and keeps later reversals.
Weekly reflections recall a moment or an open promise. Monthly reflections look
for changes across several encounters. Yearly reflections keep the turning points.
There is no minimum length.

For example, suppose Lin asks for one instruction at a time while scanning family
photos. The first scan that includes the handwritten date on the back makes her
laugh. The scanner needs duplex mode to capture both sides.

- Diary — “Lin laughed when the date on the back finally showed up. I’d only seen the portrait until then.”
- Relationship — “When we scan photos, Lin wants me to give her one step at a time.”
- Note — “For photos with writing on the back, turn on duplex scanning to capture both sides.”

Each detail needs its own support. Keep ordinary commitments in the task system
when they require execution. Storing a recollection never grants permission to
disclose it to another person.

## Updating memory from original experiences

After the diary worker checkpoints a message window, the projector reads memory-worthy
records directly from message storage through that cursor. An empty diary slice still
advances the window. The model sees numbered records with speaker, setting and time,
the relevant cards, editable notes and bounded one-hop note summaries. Existing memory
context has a 6000-character budget. Only notes supplied in full are editable.

A relationship card records how the Agent knows one person. Each proposed judgment
must cite a current record from that person; surrounding messages can supply context.
The notebook holds reusable conclusions, conditions and reasons. A recorded private
reflection can support the Agent's own reasoning. The writer distinguishes a person's
statements from observations and inferences, and retains temporary scope and audience.
Citation validation checks record IDs and attribution; the model evaluates their meaning.

The writer sees the person's current claims and proposes edits only for the judgments
affected by the new experience. For example, if Alice clarifies when she prefers short
instructions, the writer copies the ID of that judgment from her card.

```json
{
  "relationships": {
    "api:alice": {
      "claims": [{
        "id": "d27f5ef4635940da9c451252ffc8e7f1",
        "body": "Alice prefers short instructions when operating the scanner.",
        "messages": [42]
      }]
    }
  },
  "notes": []
}
```

Omit the claim ID to add a judgment. The runtime allocates its ID. Supply an existing
ID with a null body to remove that judgment. Each revision cites the current evidence
and may retain relevant evidence previously attached to that ID. The runtime applies
the edits for one card together and preserves the order and evidence of untouched
claims. Removing its final claim removes the card.

Notebook edits still identify a paragraph by its exact `previous` text. Note changes
carry a title, optional existing note ID, keys, links and claim edits. To retire a
whole note, return its ID, a null body and current evidence. An empty changes object
leaves the files alone.

## Files

Cards live under `memory/relationships/<channel>/`. Each card's YAML frontmatter
stores an ordered list of claims. The ID, prose and original message IDs belong to
the same record. Conversation context renders the prose in list order.

```yaml
claims:
  - id: d27f5ef4635940da9c451252ffc8e7f1
    body: Alice prefers short instructions when operating the scanner.
    messages: [42]
```

Older cards still load from Markdown paragraphs and their optional text-keyed
`source.claims`. Reading assigns each paragraph a repeatable ID in memory. The
next write stores those IDs in the file. Old whole-card message references and
diary dates stay at document scope in `legacy_source`. A paragraph without
attributable evidence carries an empty message list until a supported revision.

Notes live under `memory/notes/`. Their Markdown paragraphs remain the keys in
`source.claims`, and `source.messages` indexes the document's evidence. Older
whole-note evidence stays at document scope during partial revisions.

Relationship cards use stable channel and user identities. Notebook entries keep
their 12-digit IDs and filenames across title edits. Each note supports an 80-character
title, a 2000-character body and up to five trigger keys of at least two characters.

## Meaningful links, derived backlinks

A note may reference an existing note when it explains, supports, constrains,
contradicts or applies that conclusion. State the reason in the prose. Shared
keywords alone are insufficient, and an independent note needs no link.

The `links` field and body `[[id]]` references form one normalized, deduplicated
outgoing set. Backlinks are derived from that set at read time, never stored in
another file. Invalid targets and self-links are excluded from effective links;
a dangling reference does not prevent reading the body. Cycles do not recurse.
New notes may link to supplied existing ids; subsequent experience can add links
between notes created in an earlier pass. There is no model call just to fill in
a graph, generate a category hub, or connect orphans.

## Find, open, follow

- `search_note(query, limit)`: keyword search over title, keys and body, returning
  only ids, titles and short snippets. An empty query browses recent notes.
  Default limit 8, maximum 20, snippet limit 140 characters plus an ellipsis.
- `read_note(note_id)`: the full note and sources, plus at most three deduplicated
  one-hop summaries, marked `outgoing`, `incoming`, or `both`. Open another id
  to follow a reference. No recursive expansion or extra tool is needed.
- Automatic recall: match declared topic/project keys to the current text and
  inject at most four title/snippet rows within 1500 characters. It does not
  expand the graph. Relationship cards follow the current speaker and room peers.

Subconscious turns use the same notebook index and the same unified diary.
Neither an internal thought nor an existing note proves that a message was sent.

## Failure recovery

`memory/.memory_projection.json` holds a message cursor and an optional pending
write batch containing the chosen IDs, exact bodies and citations. The projector
persists the batch before writing files. After a restart it can replay those writes
and advance the cursor without generating new claims or IDs. Generation failures
are retried by maintenance. Invalid items receive one correction attempt; valid
items from the final response can be committed while errors are recorded.

## Verification and goal check

Tests cover source ordering, no-change files, correction/removal, distinct
conclusions under the same topic, bounded search/read results, references and
backlinks, ambiguous identities, model failure, partial writes, cancellation,
and restart recovery. Fixture responses validate the runtime contract; assessing
semantic selectivity also requires reviewing real model outputs.
The opt-in `scripts/subconscious_review.py` scenarios `memory_correction` and
`memory_selectivity` exercise the configured model with synthetic text and retain
raw journal outputs for human review.

- **Identity:** prose is the Agent's recollection; other people's facts stay attributed.
- **Multi-user:** stable person keys remain distinct, including same-name contacts.
- **1:1 and group:** one shared policy applies to private and room experiences.
- **Memory/journal perspective:** the diary preserves first-person experiences and evidence.
- **Unified memory:** one diary and one topic notebook, not per-user memory silos.
- **Agent-governed sharing:** retrieval is not consent; disclosure remains contextual.
- **Evidence:** each new relationship and notebook judgment cites original experience records.
- **Attribution and continuity:** stable note ids, explicit subjects, scoped preferences and corrections.
