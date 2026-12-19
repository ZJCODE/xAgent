# Notebook memory

A note is one reusable conclusion. It is not a diary entry, a task, a person profile, or a transcript.

## The only rules

1. Keep a note only when the conclusion will change a future decision or save meaningful rediscovery.
2. Write one independently revisable conclusion per note.
3. Put the conclusion in one short paragraph. If two parts can change separately, split them.
4. Revise the existing note when the same question gets a new answer. Create a new note only for a different question.
5. Remove routine events, progress logs, duplicates, credentials, and temporary context.
6. The operator owns sharing decisions. Notes are reusable private knowledge and are not filtered by the conversation that produced them.

Age does not expire a note. Retire one when its conclusion is explicitly obsolete or its subject no longer exists. Retired copies may be kept outside the active notebook for manual recovery.

## One file, one format

The active notebook is `memory/notes/`. Every note is a normal Markdown file named after its title. There is no `.metadata` directory, index, link graph, permission database, or second notebook.

```markdown
---
id: 202612190624
title: 任务交付先报结果
keys: [交付, 结果]
updated: 2026-12-19
---

先报告已经完成的结果，再说明细节和后续事项。
```

The `id` is an internal stable identifier used by memory tools. It stays in the file when the title changes. `title`, `keys`, and `updated` are the only other fields. The body is the conclusion a person should be able to read without surrounding context.

The reader scans Markdown files directly. A hand-edited file remains a valid note when its frontmatter is valid. A title rename changes only the filename and title field. A backup is simply a copy of `memory/notes/`.

## Retrieval

Search checks the title, keys, and body. Automatic recall returns a small set of matching notes. A note does not need links to be found, and the system does not build or maintain a graph between notes.

## Updating

The projection layer compares the incoming conclusion with the existing notebook. It can leave the notebook unchanged, revise one note, create one note, or retire one note. It never creates numbered continuations or writes a status log into the notebook.

The message journal and projection cursor remain the source of evidence for how a note was formed. That operational history belongs in the journal, not in each note file.

## Recovery

Projection state is kept in `memory/.memory_projection.json` so an interrupted update can be replayed. It is separate from the notebook because it is runtime state, not knowledge. If a retired note must be recovered, restore the Markdown file and let the reader assign its existing `id`.
