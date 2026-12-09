---
name: wiki-ask
description: Answer a question from the notes wiki (wiki/), citing pages and note pages, and optionally file the answer back into the wiki as a page. Use when the user asks something about their notes, colleagues, projects or what happened when, and wants a thorough answer.
---

# Answer from the wiki

Read `wiki/CLAUDE.md` first (template: `examples/claude-code/wiki/CLAUDE.md`) (schema and rules). The wiki is the compiled knowledge; the note files in
`wiki/sources/` are the evidence.

1. Read `wiki/index.md` (and `wiki/private/index.md` only if the question is about private matters).
2. Read the pages that matter; follow `[[links]]` where they help. For details, quotes or doubtful points,
   open the cited note files (`[^id]` → `wiki/sources/**/<id>.md`).
3. If the wiki doesn't cover it, search the raw notes: `uv run rmsync search "<query>"` (hybrid search
   over all transcripts); read hits via their file in `wiki/sources/`.
4. Answer in the language of the question, compact, with links to wiki pages and the note pages you used
   (notebook, page, date). Say clearly what the notes don't say.
5. Offer to file the answer if it is worth keeping (a synthesis, comparison or timeline across several
   pages, not a one-line lookup). If the user agrees: write `wiki/answers/<slug>.md` per the schema
   (kind: answer, German, citations as footnotes), add a link to it from the 1–3 pages it draws on most,
   `uv run rmsync wiki index`, `uv run rmsync wiki check` (0 errors), and a `query` entry in
   `wiki/log.md`.

Sensitive personnel matters stay neutral in answers too (schema rule 2); never repeat credentials.
