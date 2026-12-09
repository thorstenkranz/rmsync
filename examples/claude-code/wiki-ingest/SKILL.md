---
name: wiki-ingest
description: Work new or changed reMarkable notes into the notes wiki (Karpathy-style LLM wiki in wiki/). Use when the user asks to update, ingest into or refresh the wiki, or after syncing new notes.
---

# Ingest new notes into the wiki

Read `wiki/CLAUDE.md` first (template: `examples/claude-code/wiki/CLAUDE.md`): it is the schema (page format, citations, rules, workflows). Run commands
from the repository root as `uv run rmsync …`.

## 1. What is new

1. If the user hasn't just done it: `uv run rmsync sync` and `uv run rmsync transcribe` (the latter costs API
   money; ask first if more than ~20 pages are untranscribed).
2. `uv run rmsync wiki pending --json` (also refreshes `wiki/sources/`). Each entry: note id, section,
   notebook, page, date, title, people, tags, `file`, `wiki_pages` (existing pages it touches) and
   `people_without_page`.
3. Tell the user how many note pages are pending (main/private) and how many wiki pages they touch.
   Nothing pending → stop.

## 2. Plan the changes (you, not sub-agents)

Invert the list into **page → notes**. Add pages to create (schema rule 6: an entity without a page that
now has enough note pages, `uv run rmsync wiki gaps` helps) and pages the notes affect beyond the
automatic matches (skim the notes: a topic discussed without its tag, a person named only in the text).
Point out doubtful cases to the user (a new first name that may be an existing person under another spelling,
a person page about to mix two people).

## 3. Update the pages

- Up to ~10 pages: do it yourself.
- More: split the **pages** (not the notes) into groups of ~8 and give each group to a sub-agent, several
  in parallel. Pages are disjoint between groups, so agents never edit the same file. Each sub-agent gets:
  the repo path, "read `wiki/CLAUDE.md` first and follow it", its page slugs (existing paths or "new:
  `<folder>/<slug>.md`, kind, title"), for each page the note files to work in, and: "Edit only your
  pages. For each page: read it, read the notes, add what's new (timeline entries with citations, update
  the overview if it changes the picture, links), keep everything else. Run `uv run rmsync wiki check`
  and fix errors in your pages. Report one line per page: `updated|created: <slug>` or
  `failed: <slug> — reason`, plus at most 3 lines on contradictions or doubtful identities."

## 4. Finish

1. `uv run rmsync wiki ingested <all pending ids that are worked in>` (notes that touch no page and need
   none count as worked in too).
2. `uv run rmsync wiki index`, then `uv run rmsync wiki check` → 0 errors (fix them).
3. Append one `ingest` entry to `wiki/log.md`.
4. Report: note pages ingested, pages updated/created, failures, contradictions or doubtful points.
   Don't commit unless asked.
