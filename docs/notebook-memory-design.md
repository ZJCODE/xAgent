# Experience-grounded memory

Daily diary entries, relationship cards and notebook conclusions draw on the same
attributed experience records. Each serves a different purpose.

| View | Question | Content |
| --- | --- | --- |
| Diary | What happened? | Experiences, attribution, important details and reasons |
| Relationships | How do I understand and interact with this person? | Relevant background, preferences, boundaries, important shared experience |
| Notes | What conclusion can I reuse about this topic? | Project constraints, decisions and reasons, verified methods, grounded understanding |

A quiet exchange can leave all three unchanged. Skip routine checks, greetings
and passing status updates. A small moment may take one line. An important
exchange can span several paragraphs, including the original question, my own
response and any change or promise. Length alone never triggers a rewrite.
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

## What earns a note

Ask what I would decide differently next time. Keep grounded decisions, boundary
conditions and methods that would be costly to rediscover. Leave a routine success
in the diary, a person's traits in their portrait, a commitment in the scheduler
and maintained procedures in the appropriate skill. Keep credentials out of memory.

One note answers one independently revisable question. A condition, reason and
exception may all support the same answer. For instance, the package used to upgrade
a service and the signal used to verify recovery change independently. Give them
separate titles such as “Install myxagent from PyPI” and “Check each channel after
restarting”. Use phrases someone would actually search for as keys.

Before creating, compare the recalled notes and related summaries. Reconfirmation
needs no write. A correction edits the existing ID, replaces the obsolete paragraph
and updates the title if the answer changes. Changing the topic calls for a separate
note. Exact duplicate creations with the same text and evidence collapse even under
different titles. Conflicting titles and numbered continuations of an existing title
go through correction and deferred review. Never merge on keyword similarity alone.

## When does a note stop applying?

Use the existing projection pass. Ask whether the same decision still applies.

- Keep it when the evidence is unchanged or inconclusive. Age and inactivity alone
  never justify retirement.
- Revise the same ID when the question remains and the answer changes.
- Retire it when new evidence shows the rule was revoked or the need ended.
  Closing a service can end its setup instructions while retention obligations remain.

The model judges meaning and scope. The runtime requires a full editable note,
an unchanged draft and a current citation from a participant or device event.
A title or `notes:<id>` mentioned directly is considered before keyword matches.
There is no separate expiry timer, sweep or model request. Without relevant new
evidence, stale knowledge may persist.

Before removing the active files, the store atomically saves the original note,
its source and retirement message IDs to `memory/notes/.archive/<id>.json`.
Keep this private directory with backups. Archives are outside search, recall
and active links. IDs remain reserved. To restore a reviewed archive, pass its
`note` object to `NoteStore.write(Note(**record["note"]))` after verifying that
the ID is inactive. Retirement retains private data and is distinct from erasure.

## Updating memory from original experiences

After the diary worker checkpoints a message window, the projector reads memory-worthy
records directly from message storage through that cursor. An empty diary slice still
advances the window. The model sees numbered records with speaker, setting and time,
the relevant cards, editable notes and bounded one-hop note summaries. Existing memory
context has a 6000-character budget. Only notes supplied in full are editable.

The model sees the previous private portrait as prose. It returns a complete replacement
only when its understanding changes. A person key must match an eligible participant.
The runtime checks the proposed change against current records, including at least one
from that person, then discards the references. Only a null body can delete the card.
No change leaves the original file and date untouched. The writer is responsible for
preserving unaffected details and boundaries.

For example, when Alice clarifies a preference, the model can propose this update.

```json
{
  "relationships": {
    "api:alice": {"body": "When we scan photos, Alice likes one instruction at a time.", "messages": [42]}
  },
  "notes": []
}
```

Notebook edits still identify a paragraph by its exact `previous` text. Note changes
carry a title, optional existing note ID, keys, links and claim edits. To retire a
whole note, return its ID, a null body and current evidence. An empty changes object
leaves the files alone.

## Reviewing a relationship card

Ask whether the encounter changed how to understand or relate to this person.
Keep chosen names, explicit preferences, boundaries and meaningful shared history.
A single errand gives little evidence of a habit. Silence grants no permission.
Dates, quotations and operational details usually belong in the underlying records.
A brief card can be a sentence. For familiar people, aim for 100–300 characters.

When a participant's portrait exceeds 600 characters or 10 paragraphs, the writer
reviews it separately, even when no change was proposed. This pass sees one person's
prose. It merges related ideas and removes passing events. Runtime validation checks
format and length. The model decides which impressions are meaningful.

An invalid review gets one correction attempt. If it still fails, validated drafts
up to 1,000 characters can be saved and reviewed on a later encounter. Above that
limit the original card and projection cursor stay intact for a retry. The diary
checkpoint is independent. Existing cards are never truncated on read.

## Files

Cards live under `memory/relationships/<channel>/`. Each is editable Markdown.

```markdown
---
key: api:alice
name: Alice
updated: '2026-12-12'
---

When we scan photos, Alice likes one instruction at a time.
```

The reader also understands older prose, structured claims and pending writes.
Reading leaves existing files untouched. The next write stores just the identity,
optional display name, update date and prose. Back up older files before conversion
if their citation history is needed. Identified rooms can use the speaker’s portrait and unambiguously mentioned people’s portraits as private background.
Use `room_profiles.json` to share specific details with a room.

Keep one notebook in `memory/notes/`. Use the diary for events and version history.
The workspace holds project documentation in `docs/`, generated reports in
`reports/` and script state in `var/`. It has no second notebook. Use memory tools
for recall. A workspace file never becomes a memory by virtue of its location.

A note contains three fields and the conclusion itself.

```markdown
---
title: Offline storage
keys: [SQLite, offline]
updated: 2026-12-19
---

Use SQLite for offline deployments where no database server is available.
```

The Markdown file uses the title, for example `Offline storage.md`. Unsafe
characters become hyphens. Collisions get a filename-only suffix such as ` (2)`.
Rename through the notebook writer so references follow the new title.
Keep the hidden `notes/.metadata/` directory in backups. It maps each stable ID
to the current filename, links, file digest and evidence. Without that directory,
standalone Markdown remains readable to humans but lacks its managed identity. Paragraph digests bind citations to exact text. The reader rebuilds
the message index for audience checks. Missing metadata grants no visibility.
Hand editing invalidates document-wide evidence. Only identical paragraphs can
keep their own citations. Both older inline formats remain readable.

The writer stages metadata as `<id>.pending`, atomically replaces the Markdown,
then renames the staged file to `<id>.json`. An interrupted write uses the staged
record only if its digest matches the Markdown. Upgrade readers before migrating.
To roll back, restore the old reader and matching notebook backup together.

Relationship cards use stable channel and user identities. Notebook entries keep
their 12-digit IDs across title edits. Legacy names migrate on write. Each note supports an 80-character
title, a 2000-character body and up to five trigger keys of at least two characters.

## Meaningful links, derived backlinks

A note may reference an existing note when it explains, supports, constrains,
contradicts or applies that conclusion. State the reason in the prose. Shared
keywords alone are insufficient, and an independent note needs no link.

Internal links and body `[[id]]` references form one normalized, deduplicated
outgoing set. Backlinks are derived from that set at read time, never stored in
another file. Invalid targets and self-links are excluded from effective links;
a dangling reference does not prevent reading the body. Cycles do not recurse.
New notes may link to supplied existing ids; subsequent experience can add links
between notes created in an earlier pass. There is no model call just to fill in
a graph, generate a category hub, or connect orphans.

## Find, open, follow

- `search_memory(source="notes", query=["project"])` searches visible titles, keys and bodies.
  Omit the query for recent notes. Results include a `notes:<id>` reference.
- `read_memory(ref="notes:<id>")` returns the visible note, evidence references and
  up to three linked summaries marked `outgoing`, `incoming` or `both`. Pass another
  reference to the same tool to follow it. `notes:title:Exact Title` returns choices
  if more than one visible note matches.
- Automatic recall: match declared topic/project keys to the current text and
  inject at most four title/snippet rows within 1500 characters. It does not
  expand the graph. Private turns use only the current speaker’s portrait.

Subconscious turns use the same notebook index and the same unified diary.
Neither an internal thought nor an existing note proves that a message was sent.

## Failure recovery

`memory/.memory_projection.json` holds a message cursor and an optional pending
write batch containing the chosen IDs, exact bodies and citations. The projector
persists the batch before writing files. After a restart it can replay those writes
and advance the cursor without generating new claims or IDs. Generation failures
before any draft exists leave the cursor in place for a future maintenance pass.

An invalid projection receives one immediate repair attempt with original messages,
validation feedback and a bounded, untrusted draft. Independently valid siblings
still go through the usual citation and edit checks. If condensing a note fails,
keep the original intact and defer the change. A distinct topic deserves its
own descriptive title. The writer never generates numbered continuation files. Free text cannot authorize changes or deletions.

Remaining failures enter the private `deferred` queue in the same atomic state
write as the successful siblings. Each entry contains an exclusive starting
cursor, inclusive ending cursor, source fingerprint, reason, draft and retry
time. Drafts use best-effort credential filtering and a 24,000-character cap.
Treat these files and any archives as sensitive. The runtime shows counts only.

After five minutes, an idle maintenance pass can attempt one more repair if
the batch is still at the projection cursor and its source fingerprint matches.
If later updates have advanced the cursor, the source changed or the delayed
attempt failed, the draft stays available for operator review. No older batch
can overwrite a later correction automatically.

Use the local operator CLI to inspect a batch. Replace 123 with the ending
cursor shown by the first command. The second command displays private text.

```sh
xagent memory repairs --agent assistant
xagent memory repairs --agent assistant --show 123
```

After checking the original messages and resolving the issue, use
`xagent memory repairs --agent assistant --resolve 123` to archive the draft
under `memory/.projection-reviewed/`. This action leaves cards and the cursor
unchanged. Releases that discarded drafts recorded no exact recovery ranges.
Avoid rewinding a live projection cursor to reconstruct those updates.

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
- **Evidence:** portrait updates validate the speaker at write time. Notebook judgments retain their original record IDs.
- **Attribution and continuity:** stable note ids, explicit subjects, scoped preferences and corrections.
