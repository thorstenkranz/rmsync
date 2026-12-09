# rmsync — make your reMarkable notes searchable

`rmsync` pulls your handwritten notebooks from a **reMarkable 2** over SSH on your local WiFi.
Claude transcribes each page, including descriptions of drawings, people, dates, todos and tags.
After that you can:

- **search** your notes by keyword and meaning (hybrid search with embeddings),
- **ask questions** and get answers that cite the exact pages,
- **browse** everything in a terminal UI,
- **build a wiki** with a page per person, topic and quarter, written from your notes and maintained
  by an LLM agent as Markdown files (Karpathy's "LLM wiki").

Everything lives in one SQLite file. Only pages whose ink changed are processed again, and the
tablet is only ever read from.

```
┌ Search ─ Notebooks ─ Ask ───────────┬ Meetings/Weekly — page 3 of 12 ──────────────────┐
│ roadmap q3_________________ hybrid  │ # Roadmap review                                 │
│ ▸ Meetings/Weekly  p.3              │ _Priorities for Q3 and open questions …_         │
│   Projects/Atlas   p.12             │ - Ship search beta by **15.07.**                 │
│   …                                 │ ## Drawings                                      │
│                                     │ - **flowchart**: Ingest → Index → Ranking → …    │
└─────────────────────────────────────┴──────────────────────────────────────────────────┘
```

## Requirements

- reMarkable 2 with SSH over WiFi enabled (firmware 3.x, `.rm` v6 format)
- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- An Anthropic API key (transcription, answers) and an OpenAI API key (embeddings)

## Setup

1. **Tablet:** connect via USB, then `ssh root@10.11.99.1` (the password is under *Settings → Help →
   Copyrights and licenses*) and run `rm-ssh-over-wlan on`. Install your key with
   `ssh-copy-id root@<tablet-ip>`. Firmware updates may reset the WiFi setting.
2. **Your notes folder:** rmsync works on the folder you run it in. Create one, e.g. `~/notes`, with:
   - `.env` containing `ANTHROPIC_API_KEY=…` and `OPENAI_API_KEY=…`
   - optionally `rmsync.toml` (see [`rmsync.example.toml`](rmsync.example.toml)): your name, languages,
     private notebooks, models
3. **Install:** `uv tool install git+https://github.com/thorstenkranz/rmsync`, or add it as a dependency
   of your notes project: `uv add git+https://github.com/thorstenkranz/rmsync`.

## Usage

```
rmsync sync                    # pull changes, index, render changed pages
rmsync transcribe --batch      # transcribe new/changed pages via Batch API (half price, async)
rmsync transcribe              # … or right away
rmsync ui                      # terminal UI: search, browse notebooks, ask, read the wiki, sync
rmsync search "roadmap"        # hybrid search (-m keyword | semantic)
rmsync ask "What did we decide about the Q3 roadmap?"   # answer with cited pages
rmsync ask --upgrade           # same question and pages, answered by Opus
rmsync show <page-id>          # one transcribed page
rmsync status                  # progress per notebook
```

**Costs** (approximate, Claude Opus 5.5 for transcription): ~2.3¢ per page live, ~1.1¢ via the Batch API.
Questions cost ~0.1¢ with Haiku (the default) and ~4¢ with Opus.

**TUI keys:** `/` search · `a` ask · `u` re-ask with Opus · `n`/`p` next/previous page ·
`o` open the page image · `w` wiki · `Backspace` back · `s` sync · `b` transcribe pending pages via batch · `q` quit.
`Esc` leaves a text field (so these keys work), a second `Esc` goes back to the search field.
The **Wiki** tab lists the pages of the file-based wiki (filterable, private section separate); in a page,
`[[links]]` open other pages, numbered citations open the cited note page, and backlinks are listed at the end.

## Wiki

The wiki follows Andrej Karpathy's [LLM wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)
pattern: a folder of Markdown pages (default `wiki/`, setting `wiki.dir`) that an LLM agent writes and
maintains, with your notes as the read-only raw layer. Open the folder in Obsidian to browse it.

**1. Bootstrap** a first version of every page from all notes, via the API or a Claude Code session:

```
rmsync wiki plan               # Claude merges name variants and tags into people and topics
rmsync wiki list               # review the catalogue
rmsync wiki build --wait       # write all pages via the Batch API
rmsync wiki export             # → Markdown files in wiki/, plus one file per note page in wiki/sources/
```

Instead of `wiki build`, `rmsync wiki todo`, `rmsync wiki prompt <slug>` and `rmsync wiki save <slug> <file>`
let a Claude Code session write the pages (e.g. on a Claude subscription), see
[`examples/claude-code/wiki-update`](examples/claude-code/wiki-update/SKILL.md).

**2. Maintain** the files with an agent. Put a schema file into the wiki folder
([template](examples/claude-code/wiki/CLAUDE.md)) and use the skills in
[`examples/claude-code`](examples/claude-code): `wiki-ingest` (new notes → pages), `wiki-ask`
(answer from the wiki, optionally filed back as a page) and `wiki-lint` (health check). rmsync does the
bookkeeping:

```
rmsync wiki pending            # note pages not yet worked in, with the pages they touch
rmsync wiki ingested <ids>     # mark them as worked in
rmsync wiki gaps               # people/tags/quarters on several note pages without a page
rmsync wiki index              # regenerate index.md from the pages' frontmatter
rmsync wiki check              # broken links/citations, private content linked from main pages
```

Pages link each other with `[[slug|Title]]` and cite note pages with footnotes labelled by note id
(`[^1a2b3c4d]` → `[[1a2b3c4d|Notebook, p. 3]]`). Notebook folders listed in `wiki.private_notebooks`
form a separate section that main pages never link, so the main section can be published on its own.
HR-type subjects can be excluded with `wiki.exclude_topics`, and person pages only mention reviews,
salary or leave neutrally.

**Page dates** come from the dates written on the page. Notebooks are assumed to be written front to back:
dates that break the order (misread years, deadlines) are ignored, year-less dates ("Tue, 16.05.") get
the year of their neighbours, and undated pages inherit the previous date (marked approximate).

## How it works

- **Sync:** `rsync` of `/home/root/.local/share/remarkable/xochitl/`, change detection by SHA-256 of each
  `.rm` page file.
- **Rendering:** `rmscene` + `rmc` → SVG → PNG (`cairosvg`), with fixes for newer highlighter colours and
  escaping of typed text.
- **Transcription:** Claude vision with structured output (title, summary, Markdown transcription,
  drawings, people, dates, todos, tags), live or via the Message Batches API.
- **Search:** SQLite FTS5 (BM25) plus OpenAI embeddings (brute-force cosine), combined by reciprocal
  rank fusion.
- **Ask:** single-shot RAG over the top 12 pages, answers cite pages as `[n]`.

## Known gaps

- Pages still in the pre-v6 format (never edited since firmware 3) don't render; a tiny edit on the
  tablet converts them.
- Annotated PDFs are rendered as ink only, without the PDF page underneath.
- Only tested with the reMarkable 2.
