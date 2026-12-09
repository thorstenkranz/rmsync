import json
import os
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.progress import Progress
from rich.table import Table
from rich.text import Text

from . import batch, config, db, render, sync, transcribe
from . import ask as ask_mod
from . import search as search_mod
from . import wiki as wiki_mod
from . import wikifiles

app = typer.Typer(help="Sync reMarkable notes and make them searchable.", no_args_is_help=True)
con_out = Console()


@app.command("sync")
def sync_cmd(
    offline: bool = typer.Option(False, help="Skip pulling from the tablet; just re-index the local mirror."),
):
    """Pull changes from the tablet, index them and render changed pages."""
    con = db.connect()
    if not offline:
        with con_out.status("Pulling from tablet…"):
            try:
                changes = sync.pull()
            except sync.TabletUnreachable as e:
                con_out.print(f"[red]{e}[/red]")
                raise typer.Exit(1)
        n = sum(1 for line in changes.splitlines() if line.startswith(">f"))
        con_out.print(f"Pulled {n} changed file(s).")
    stats = sync.index(con)
    con_out.print(f"Indexed {stats['documents']} documents, {stats['pages']} pages "
                  f"([bold]{stats['changed_pages']}[/bold] new/changed, {stats['removed_docs']} removed).")
    todo = con.execute("SELECT count(*) FROM pages WHERE rm_hash IS NOT NULL AND "
                       "(rendered_hash IS NULL OR rendered_hash != rm_hash)").fetchone()[0]
    if todo:
        with Progress(console=con_out) as prog:
            task = prog.add_task("Rendering", total=todo)
            done, errors = render.render_pending(con, progress=lambda: prog.advance(task))
        con_out.print(f"Rendered {done} page(s).")
        for e in errors:
            con_out.print(f"[yellow]render error[/yellow] {e}")
    if con.execute("SELECT count(*) FROM batches WHERE collected = 0").fetchone()[0]:
        try:
            batch.refresh(con)
            _print_collect(batch.collect(con), con)
        except Exception as e:  # offline etc. - not fatal for sync
            con_out.print(f"[yellow]Could not check open batches: {e}[/yellow]")
    left = len(transcribe.pending(con))
    if left:
        con_out.print(f"{left} page(s) waiting for transcription → run [bold]rmsync transcribe[/bold]")


PER_PAGE_USD = 0.023  # measured with Opus 5.5, standard pricing


@app.command("transcribe")
def transcribe_cmd(
    limit: int = typer.Option(None, help="Only transcribe this many pages."),
    doc: str = typer.Option(None, help="Only documents whose path contains this text."),
    use_batch: bool = typer.Option(False, "--batch", help="Use the Batch API: half price, results within ~1 h (max 24 h)."),
    wait: bool = typer.Option(False, help="With --batch: wait for the batch and collect results."),
    workers: int = typer.Option(4, help="Parallel requests (live mode)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
):
    """Transcribe new/changed pages with Claude."""
    con = db.connect()
    rows = transcribe.pending(con, limit=limit, doc_filter=doc)
    if use_batch:
        # pages a batch already declined go through live mode, which has the refusal fallback
        refused = {r["page_id"] + r["rm_hash"] for r in con.execute(
            "SELECT page_id, rm_hash FROM batch_items WHERE result IN ('refused', 'invalid')")}
        skipped = [r for r in rows if r["id"] + r["rm_hash"] in refused]
        rows = [r for r in rows if r["id"] + r["rm_hash"] not in refused]
        if skipped:
            con_out.print(f"[yellow]{len(skipped)} page(s) failed in an earlier batch; run without --batch for those.[/yellow]")
    if not rows:
        queued = con.execute("SELECT count(*) FROM batches WHERE collected = 0").fetchone()[0]
        con_out.print("Nothing to transcribe." + (f" {queued} batch(es) still open → rmsync batch status" if queued else ""))
        return
    est = len(rows) * PER_PAGE_USD * (transcribe.BATCH_DISCOUNT if use_batch else 1)
    con_out.print(f"{len(rows)} page(s) to transcribe{' via Batch API' if use_batch else ''} (≈ ${est:.2f}).")
    if not yes and not typer.confirm("Continue?"):
        raise typer.Exit()
    if use_batch:
        with con_out.status("Uploading batch…"):
            ids = batch.submit(con, rows)
        con_out.print(f"Submitted {len(ids)} batch(es): {', '.join(ids)}")
        if wait:
            _wait_and_collect(con)
        else:
            con_out.print("Check with [bold]rmsync batch status[/bold]; results are collected by "
                          "[bold]rmsync batch collect[/bold] (or automatically on the next sync).")
        return
    with Progress(console=con_out) as prog:
        task = prog.add_task("Transcribing", total=len(rows))
        done, errors, cost = transcribe.transcribe_pending(con, rows, workers=workers,
                                                           on_done=lambda r: prog.advance(task))
    per = f", ${cost / done:.3f}/page" if done else ""
    con_out.print(f"Transcribed {done} page(s) for ${cost:.2f}{per}.")
    for e in errors:
        con_out.print(f"[red]error[/red] {e}")
    _auto_embed(con)


batch_app = typer.Typer(help="Manage Batch API transcription jobs.", no_args_is_help=True)
app.add_typer(batch_app, name="batch")


def _print_collect(stats, con=None):
    if not stats["batches"]:
        return
    con_out.print(f"Collected {stats['batches']} batch(es): {stats['saved']} page(s) saved for ${stats['cost']:.2f}"
                  + (f", {stats['stale']} skipped (edited since submit)" if stats["stale"] else "")
                  + (f", [red]{stats['failed']} failed[/red]" if stats["failed"] else "") + ".")
    for e in stats["errors"]:
        con_out.print(f"  [red]{e}[/red]")
    if stats["failed"]:
        con_out.print("Failed pages are retried with [bold]rmsync transcribe[/bold] (live mode, with fallback).")
    if con is not None and stats["saved"]:
        _auto_embed(con)


def _wait_and_collect(con, poll_seconds: int = 60):
    with con_out.status("Waiting for batch results…") as st:
        while True:
            info = batch.refresh(con)
            open_ = [b for b in info if b["status"] != "ended"]
            if not open_:
                break
            done = sum(b["succeeded"] + b["errored"] for b in info)
            total = done + sum(b["processing"] for b in info)
            st.update(f"Waiting for batch results… {done}/{total} done")
            time.sleep(poll_seconds)
    _print_collect(batch.collect(con), con)


@batch_app.command("status")
def batch_status():
    """Show open batches and their progress."""
    con = db.connect()
    info = batch.refresh(con)
    if not info:
        con_out.print("No open batches.")
    t = Table("Batch", "Status", "Processing", "Succeeded", "Errored")
    for b in info:
        t.add_row(b["id"], b["status"], str(b["processing"]), str(b["succeeded"]), str(b["errored"]))
    if info:
        con_out.print(t)
    spent = con.execute("SELECT coalesce(sum(cost_usd), 0) FROM batches").fetchone()[0]
    con_out.print(f"Total spent on collected batches: ${spent:.2f}")


@batch_app.command("collect")
def batch_collect(wait: bool = typer.Option(False, help="Wait until all open batches have ended.")):
    """Save results of finished batches."""
    con = db.connect()
    if wait:
        _wait_and_collect(con)
        return
    batch.refresh(con)
    stats = batch.collect(con)
    if not stats["batches"]:
        con_out.print("No finished batches to collect.")
    _print_collect(stats, con)


@batch_app.command("cancel")
def batch_cancel():
    """Cancel all open batches (finished requests are still collected and billed)."""
    con = db.connect()
    con_out.print(f"Canceled {batch.cancel_all(con)} batch(es).")


@app.command()
def status():
    """Show what's indexed, rendered and transcribed per document."""
    con = db.connect()
    t = Table("Document", "Type", "Pages", "Ink", "Transcribed")
    rows = con.execute(
        """SELECT d.path, d.type, count(p.id) AS pages, count(p.rm_hash) AS ink,
                  sum(p.transcribed_hash = p.rm_hash) AS done
           FROM documents d LEFT JOIN pages p ON p.doc_uuid = d.uuid
           WHERE d.type != 'folder' AND d.deleted = 0 AND d.trashed = 0
           GROUP BY d.uuid ORDER BY d.path""").fetchall()
    for r in rows:
        done = r["done"] or 0
        style = "green" if r["ink"] and done == r["ink"] else ""
        t.add_row(r["path"], r["type"], str(r["pages"]), str(r["ink"]), f"[{style}]{done}[/{style}]" if style else str(done))
    con_out.print(t)
    tot = con.execute("SELECT count(rm_hash), sum(transcribed_hash = rm_hash) FROM pages p "
                      "JOIN documents d ON d.uuid=p.doc_uuid WHERE d.deleted=0 AND d.trashed=0").fetchone()
    con_out.print(f"[bold]{tot[1] or 0}[/bold] of {tot[0]} pages with ink transcribed.")


def _auto_embed(con):
    """Embed fresh transcripts so semantic search stays current (skipped without an OpenAI key)."""
    if not os.getenv("OPENAI_API_KEY"):
        return
    try:
        n = search_mod.embed_pending(con)
        if n:
            con_out.print(f"Embedded {n} page(s) for semantic search.")
    except Exception as e:
        con_out.print(f"[yellow]Embedding failed: {e}[/yellow]")


@app.command()
def embed():
    """Create/refresh embeddings for semantic search."""
    con = db.connect()
    total = con.execute("SELECT count(*) FROM pages WHERE markdown IS NOT NULL").fetchone()[0]
    with Progress(console=con_out) as prog:
        task = prog.add_task("Embedding", total=total)
        n = search_mod.embed_pending(con, progress=lambda k: prog.advance(task, k))
        prog.update(task, completed=total)
    con_out.print(f"Embedded {n} page(s).")


@app.command()
def search(
    query: str,
    limit: int = typer.Option(10, "-n"),
    mode: str = typer.Option("hybrid", "--mode", "-m", help="hybrid | keyword | semantic"),
):
    """Search all transcribed pages (default: keyword + semantic combined)."""
    con = db.connect()
    fn = {"hybrid": search_mod.hybrid, "keyword": search_mod.keyword, "semantic": search_mod.semantic}.get(mode)
    if fn is None:
        raise typer.BadParameter("mode must be hybrid, keyword or semantic")
    hits = fn(con, query, limit)
    if not hits:
        con_out.print("No matches.")
    for h in hits:
        head = Text.assemble((h.doc_path, "bold cyan"), f" p.{h.idx + 1} — {h.title}  ", (h.page_id[:8], "dim"))
        con_out.print(head)
        con_out.print(Text("   ") + search_mod.snippet_text(h.snippet)[:300], "\n")


@app.command()
def ask(
    question: str = typer.Argument(None, help="Your question (omit with --upgrade)."),
    k: int = typer.Option(12, "-k", help="Number of pages given to Claude as context."),
    show_sources: bool = typer.Option(False, "--sources", help="List all retrieved pages, not just cited ones."),
    model: str = typer.Option(None, "--model", "-m",
                              help="haiku (default, cheapest) | sonnet | opus (best for questions spanning many pages)"),
    upgrade: bool = typer.Option(False, "--upgrade", "-u",
                                 help="Re-ask the previous question with Opus, using the same pages."),
):
    """Ask a question; Claude answers from your notes and cites the pages."""
    con = db.connect()
    model = config.MODEL_ALIASES.get(model, model) or config.ASK_MODEL
    if upgrade:
        last = ask_mod.load_last(con)
        if not last:
            con_out.print("No previous question to upgrade.")
            raise typer.Exit(1)
        question, sources, last_model = last
        model = config.MODEL_ALIASES["opus"]
        if last_model == model:
            con_out.print("The last answer already came from Opus; nothing to upgrade.")
            raise typer.Exit()
        con_out.print(f"[dim]Re-asking with Opus:[/dim] {question}\n")
    else:
        if not question:
            raise typer.BadParameter("Give a question, or use --upgrade.")
        with con_out.status("Searching notes…"):
            sources = ask_mod.retrieve(con, question, k)
    if not sources:
        con_out.print("No transcribed pages found.")
        raise typer.Exit(1)
    try:
        text, cost = ask_mod.answer(question, sources, model=model,
                                    on_text=lambda t: con_out.out(t, end="", highlight=False))
    except transcribe.Refused as e:
        con_out.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    ask_mod.save_last(question, sources, model)
    con_out.print("\n")
    for s in (sources if show_sources else ask_mod.cited(text, sources)):
        con_out.print(Text.assemble((f"[{s.n}] ", "bold"), (s.doc_path, "cyan"), f" p.{s.idx + 1} — {s.title}  ",
                                    (s.page_id[:8], "dim")))
    name = next((a for a, m in config.MODEL_ALIASES.items() if m == model), model)
    hint = "" if model == config.MODEL_ALIASES["opus"] else " · not detailed enough? rmsync ask --upgrade"
    con_out.print(f"[dim]{name} · ${cost:.3f}{hint}[/dim]")


@app.command()
def show(page: str = typer.Argument(..., help="Page id (prefix is enough)"),
         raw: bool = typer.Option(False, help="Show the structured JSON instead.")):
    """Show the transcription of one page."""
    con = db.connect()
    r = con.execute("SELECT p.*, d.path FROM pages p JOIN documents d ON d.uuid=p.doc_uuid "
                    "WHERE p.id LIKE ?", (page + "%",)).fetchone()
    if not r or not r["markdown"]:
        con_out.print("Page not found or not transcribed yet.")
        raise typer.Exit(1)
    body = json.dumps(json.loads(r["transcript_json"]), indent=2, ensure_ascii=False) if raw else Markdown(r["markdown"])
    con_out.print(Panel(body, title=f"{r['path']} — page {r['idx'] + 1}",
                        subtitle=str(render.png_path(r["doc_uuid"], r["id"]))))


@app.command()
def ui():
    """Interactive terminal UI: search, browse notebooks, sync."""
    from .tui import run

    run()


wiki_app = typer.Typer(help="LLM wiki: pages per person, topic and quarter.", no_args_is_help=True)
app.add_typer(wiki_app, name="wiki")


def _wiki_sections(section: str) -> list[str]:
    if section not in ("main", "private", "all"):
        raise typer.BadParameter("section must be main, private or all")
    return ["main", "private"] if section == "all" else [section]


@wiki_app.command("plan")
def wiki_plan(section: str = typer.Option("all", help="main | private | all")):
    """Let Claude build the catalogue: merge people names and tags into wiki entities."""
    con = db.connect()
    total = 0.0
    for sec in _wiki_sections(section):
        with con_out.status(f"Planning {sec} section…"):
            total += wiki_mod.plan(con, sec, log=con_out.print)
    con_out.print(f"Catalogue cost ${total:.2f}. Review with [bold]rmsync wiki list[/bold], then [bold]rmsync wiki build[/bold].")


@wiki_app.command("list")
def wiki_list(kind: str = typer.Option(None, help="person | topic | timeline | index")):
    """List wiki entities with their number of source pages and build state."""
    con = db.connect()
    t = Table("Slug", "Kind", "Section", "Title", "Sources", "Built")
    for e, src, h in wiki_mod.all_entities(con):
        if kind and e["kind"] != kind:
            continue
        row = con.execute("SELECT sources_hash FROM wiki_pages WHERE slug = ?", (e["slug"],)).fetchone()
        state = "–" if not row else ("[green]✓[/green]" if row["sources_hash"] == h else "[yellow]outdated[/yellow]")
        t.add_row(e["slug"], e["kind"], e["section"], e["title"], str(len(src)), state)
    con_out.print(t)


@wiki_app.command("build")
def wiki_build(
    section: str = typer.Option("all", help="main | private | all"),
    only: str = typer.Option(None, help="Build just this slug (always rebuilds)."),
    limit: int = typer.Option(None, help="Build at most this many pages."),
    live: bool = typer.Option(False, help="Write pages now instead of via the Batch API (double price)."),
    wait: bool = typer.Option(False, help="With batch: wait and collect the results."),
    yes: bool = typer.Option(False, "--yes", "-y"),
):
    """Write (or rewrite) wiki pages whose source notes changed."""
    con = db.connect()
    todo = [x for sec in _wiki_sections(section) for x in wiki_mod.stale(con, sec, only)]
    if limit:
        todo = todo[:limit]
    if not todo:
        wiki_mod.build_indexes(con)
        con_out.print("Wiki is up to date.")
        return
    est = wiki_mod.estimate_usd(todo, batch=not live)
    con_out.print(f"{len(todo)} page(s) to write with {config.WIKI_MODEL}{'' if live else ' via Batch API'} (≈ ${est:.2f}).")
    if not yes and not typer.confirm("Continue?"):
        raise typer.Exit()
    if live:
        with Progress(console=con_out) as prog:
            task = prog.add_task("Writing", total=len(todo))
            done, errors, cost = wiki_mod.build_live(con, todo, on_done=lambda e: prog.advance(task))
        con_out.print(f"Wrote {done} page(s) for ${cost:.2f}.")
        for e in errors:
            con_out.print(f"[red]{e}[/red]")
        return
    with con_out.status("Uploading batch…"):
        bid = wiki_mod.submit_batch(con, todo)
    con_out.print(f"Submitted {bid}.")
    if wait:
        wiki_collect(wait=True)
    else:
        con_out.print("Collect with [bold]rmsync wiki collect[/bold] (or --wait next time).")


@wiki_app.command("collect")
def wiki_collect(wait: bool = typer.Option(False, help="Wait until open wiki batches have ended.")):
    """Save finished wiki batches."""
    con = db.connect()
    with con_out.status("Waiting for wiki batch…") as st:
        while True:
            stats = wiki_mod.collect_batches(con)
            still = con.execute("SELECT count(*) FROM batches WHERE kind='wiki' AND collected=0").fetchone()[0]
            if stats["batches"] or not wait or not still:
                break
            time.sleep(60)
    if stats["batches"]:
        con_out.print(f"Saved {stats['saved']} wiki page(s) for ${stats['cost']:.2f}"
                      + (f", {stats['stale']} outdated" if stats["stale"] else "")
                      + (f", [red]{stats['failed']} failed[/red]" if stats["failed"] else "") + ".")
        for e in stats["errors"]:
            con_out.print(f"  [red]{e}[/red]")
    else:
        con_out.print("No finished wiki batches." + (" (still running)" if still else ""))


@wiki_app.command("todo")
def wiki_todo(as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
              section: str = typer.Option("all", help="main | private | all")):
    """List wiki pages that are missing or outdated."""
    con = db.connect()
    todo = [x for sec in _wiki_sections(section) for x in wiki_mod.stale(con, sec)]
    items = [{"slug": e["slug"], "kind": e["kind"], "section": e["section"], "title": e["title"],
              "sources": len(src)} for e, src, _ in todo]
    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=1))
        return
    for i in items:
        con_out.print(f"{i['slug']:40} {i['kind']:9} {i['section']:8} {i['sources']:4} sources")
    con_out.print(f"{len(items)} page(s) to write.")


@wiki_app.command("prompt")
def wiki_prompt(slug: str):
    """Print the full instructions and source notes for writing one wiki page."""
    p = wiki_mod.prompt_for(db.connect(), slug)
    if not p:
        con_out.print(f"Unknown wiki page: {slug}")
        raise typer.Exit(1)
    system, user = p
    print(f"<instructions>\n{system}\n</instructions>\n\n{user}")


@wiki_app.command("save")
def wiki_save(slug: str, file: str = typer.Argument(..., help="Markdown file with the page, or - for stdin"),
              model: str = typer.Option("claude-code", help="Recorded as author model.")):
    """Save a wiki page written outside the API (validates links and citations)."""
    import sys
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    try:
        n = wiki_mod.save_written(db.connect(), slug, text, model)
    except ValueError as e:
        con_out.print(f"[red]Not saved:[/red] {e}")
        raise typer.Exit(1)
    con_out.print(f"Saved {slug} ({n} sources).")


@wiki_app.command("show")
def wiki_show(slug: str):
    """Show a wiki page."""
    md = wiki_mod.render(db.connect(), slug, style="plain")
    if md is None:
        con_out.print("No such wiki page (built yet?).")
        raise typer.Exit(1)
    con_out.print(Markdown(md))


@wiki_app.command("export")
def wiki_export(force: bool = typer.Option(False, help="Overwrite pages that already exist as files.")):
    """Write the pages built in the database as Markdown files into the wiki folder (one-time migration
    to the file-based wiki; afterwards an agent maintains the files)."""
    con = db.connect()
    stats = wikifiles.export_db(con, force=force)
    src = wikifiles.export_sources(con)
    if stats["written"]:
        wikifiles.mark_ingested(con, None)  # the database pages were built from all current notes
        wikifiles.append_log(f"migrate | {stats['written']} pages from the database")
    wikifiles.build_index()
    con_out.print(f"{stats['written']} page(s) written, {stats['skipped']} skipped (exist; --force overwrites), "
                  f"{src['written']} note file(s) written → {config.WIKI_DIR}")


@wiki_app.command("sources")
def wiki_sources():
    """Write the raw layer: one Markdown file per transcribed note page (only changed files)."""
    s = wikifiles.export_sources(db.connect())
    con_out.print(f"Note files: {s['written']} written, {s['unchanged']} unchanged, {s['removed']} removed "
                  f"→ {config.WIKI_DIR / wikifiles.F['sources']}")


@wiki_app.command("pending")
def wiki_pending(as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
                 section: str = typer.Option("all", help="main | private | all")):
    """Note pages that are new or changed since they were worked into the wiki (updates the note files first)."""
    con = db.connect()
    wikifiles.export_sources(con)
    todo = [n for n in wikifiles.pending(con) if section == "all" or n["section"] == section]
    idx = wikifiles.page_index()
    rows = []
    for n in todo:
        pages, missing = wikifiles.affected(n, idx)
        rows.append({"id": n["nid"], "section": n["section"], "notebook": n["path"], "page": n["idx"] + 1,
                     "date": n["date"], "approx": n["approx"], "title": n["title"], "people": n["people"],
                     "tags": n["tags"], "file": str(wikifiles.note_path(n).relative_to(config.WIKI_DIR)),
                     "wiki_pages": pages, "people_without_page": missing})
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    if not rows:
        con_out.print("Nothing to ingest.")
        return
    t = Table("Id", "Section", "Notebook", "Page", "Date", "Title", "Wiki pages")
    for r in rows:
        t.add_row(r["id"], r["section"], r["notebook"], str(r["page"]),
                  wikifiles.fmt_date(r["date"], r["approx"]), r["title"], ", ".join(r["wiki_pages"]))
    con_out.print(t)
    con_out.print(f"{len(rows)} note page(s) to ingest.")


@wiki_app.command("ingested")
def wiki_ingested(ids: list[str] = typer.Argument(None, help="Note ids that are now worked into the wiki."),
                  all_: bool = typer.Option(False, "--all", help="Mark every current note page.")):
    """Record note pages as worked into the wiki, so `wiki pending` no longer lists them."""
    if not ids and not all_:
        raise typer.BadParameter("give note ids or --all")
    try:
        n = wikifiles.mark_ingested(db.connect(), None if all_ else ids)
    except ValueError as e:
        con_out.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    con_out.print(f"{n} note page(s) marked as ingested.")


@wiki_app.command("gaps")
def wiki_gaps(as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
              min_pages: int = typer.Option(None, help="Minimum number of note pages (default: 3 main, 2 private).")):
    """People, tags and quarters that appear on several note pages but have no wiki page yet."""
    rows = wikifiles.gaps(db.connect(), min_pages)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    t = Table("Section", "Kind", "Name / tag", "Pages")
    for r in rows:
        t.add_row(r["section"], r["kind"], r["value"], str(r["pages"]))
    con_out.print(t)


@wiki_app.command("index")
def wiki_index():
    """Regenerate index.md (and the private section's index) from the pages' frontmatter."""
    for p in wikifiles.build_index():
        con_out.print(f"Wrote {p.relative_to(config.WIKI_DIR)}")


@wiki_app.command("check")
def wiki_check(warnings: bool = typer.Option(True, help="Also list warnings.")):
    """Check links, citations and frontmatter, and that main pages never link private content."""
    errors, warns = wikifiles.check()
    for e in errors:
        con_out.print(f"[red]error[/red]   {e}", highlight=False)
    if warnings:
        for w in warns:
            con_out.print(f"[yellow]warning[/yellow] {w}", highlight=False)
    con_out.print(f"{len(wikifiles.page_files())} page(s): {len(errors)} error(s), {len(warns)} warning(s).")
    if errors:
        raise typer.Exit(1)
