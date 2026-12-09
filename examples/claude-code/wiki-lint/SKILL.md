---
name: wiki-lint
description: Health check of the notes wiki (wiki/) - find and fix broken links, wrong dates, contradictions, pages mixing several people, wrong page kinds and missing pages. Use when the user asks to lint, check, clean up or improve the wiki.
---

# Lint the wiki

Read `wiki/CLAUDE.md` first (template: `examples/claude-code/wiki/CLAUDE.md`). Run commands from the repository root.

## 1. Mechanical checks

- `uv run rmsync wiki check` — errors (broken links/citations, private leaks) must be fixed first.
- `uv run rmsync wiki gaps` — people/quarters/tags on several note pages without a page. Ignore generic
  tags (meeting, feedback, …) and HR tags (schema rule 2).

## 2. Content checks (sub-agents, ~10 pages each, several in parallel)

Each sub-agent reads `wiki/CLAUDE.md`, its pages and, where needed, the cited note files, and reports
findings only, without editing, one per line as `<slug>: <type> — <evidence>`. Types:

- `date` — a date in the text differs from the footnote/note date
- `contradiction` — two statements (on this or a linked page) contradict each other
- `mixed-identity` — the page combines several different people (or a person and a non-person)
- `wrong-kind` — not a person (chatbot, company, abbreviation) or not really a topic
- `unsupported` — a statement without citation, or the cited note doesn't say it
- `sensitive` — violates schema rules 2 or 4
- `missing-link` — mentions a person/topic that has a page but doesn't link it

## 3. Fix

Show the user the findings grouped by type. Fix `date`, `unsupported`, `sensitive` and `missing-link` directly.
For `mixed-identity`, `wrong-kind` and `contradiction`, propose the change (e.g. "split `alex` into
`alex-meyer` and `alex-k`, keep `alex` as disambiguation page") and do it after the user agrees. When
splitting or renaming, update every link to the old slug (`grep -rl "\[\[old-slug" wiki`).

Then `uv run rmsync wiki index`, `uv run rmsync wiki check` (0 errors) and a `lint` entry in
`wiki/log.md`. Report what was fixed and what is left open.
