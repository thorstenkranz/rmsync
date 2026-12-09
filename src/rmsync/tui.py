"""Interactive terminal UI: rmsync ui"""

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (Button, Footer, Header, Input, Label, Markdown, OptionList, Select,
                             Static, TabbedContent, TabPane, Tree)
from textual.widgets.option_list import Option

import time

from . import ask, batch, config, db, pipeline, render, search, transcribe, wikiview
from . import wikifiles as wf

MODES = [("hybrid", "hybrid"), ("keyword", "keyword"), ("semantic", "semantic")]
ASK_MODELS = [("haiku", "claude-haiku-5-5"), ("sonnet", "claude-sonnet-5-5"), ("opus", "claude-opus-5-5")]


class Confirm(ModalScreen[bool]):
    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.question)
            with Horizontal(id="buttons"):
                yield Button("Yes", variant="primary", id="yes")
                yield Button("No", id="no")

    @on(Button.Pressed)
    def done(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class RmsyncApp(App):
    TITLE = "rmsync"
    CSS = """
    #left { width: 45%; min-width: 40; }
    #searchbar { height: 3; }
    #query { width: 1fr; }
    #mode { width: 16; }
    #results { height: 1fr; }
    #tree { height: 1fr; }
    #wiki-filter { margin-bottom: 1; }
    #wiki-tree { height: 1fr; }
    #askbar { height: 3; margin-bottom: 1; }
    #question { width: 1fr; }
    #ask-model { width: 14; }
    #answer-scroll { height: 1fr; padding: 0 1; }
    #sources { height: 12; }
    #right { width: 1fr; border-left: solid $primary-darken-2; }
    #pagehead { height: auto; padding: 0 1; background: $boost; }
    #preview { padding: 0 1; }
    Confirm { align: center middle; }
    #dialog { width: 64; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
    #buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #buttons Button { margin-left: 2; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("slash", "focus_search", "Search"),
        Binding("a", "focus_ask", "Ask"),
        Binding("u", "upgrade", "Re-ask with Opus"),
        Binding("o", "open_image", "Open image"),
        Binding("n", "page(1)", "Next page"),
        Binding("p", "page(-1)", "Prev page"),
        Binding("s", "sync", "Sync"),
        Binding("b", "batch", "Transcribe (batch)"),
        Binding("w", "focus_wiki", "Wiki"),
        Binding("backspace", "back", "Back"),
        Binding("escape", "leave_input", show=False),
    ]

    def __init__(self):
        super().__init__()
        self.con = db.connect()
        self.current: str | None = None  # page id shown in preview
        self.hits: list[search.Hit] = []
        self._debounce = None
        self.last_ask: tuple[str, list, str] | None = None  # (question, sources, model) of the last answer
        self.wiki: dict[str, wikiview.Page] = {}
        self.wiki_backlinks: dict[str, list[str]] = {}
        self.history: list[tuple[str, str]] = []  # ("wiki"|"page", slug or page id) shown before
        self.shown: tuple[str, str] | None = None

    # ---------- layout ----------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            with TabbedContent(id="left"):
                with TabPane("Search", id="tab-search"):
                    with Horizontal(id="searchbar"):
                        yield Input(placeholder="Search your notes…", id="query")
                        yield Select(MODES, value="hybrid", allow_blank=False, id="mode")
                    yield OptionList(id="results")
                with TabPane("Notebooks", id="tab-tree"):
                    yield Tree("reMarkable", id="tree")
                with TabPane("Ask", id="tab-ask"):
                    with Horizontal(id="askbar"):
                        yield Input(placeholder="Ask your notes a question, then Enter…", id="question")
                        models = ASK_MODELS + ([] if config.ASK_MODEL in dict(ASK_MODELS).values()
                                               else [(config.ASK_MODEL, config.ASK_MODEL)])  # custom model id from .env
                        yield Select(models, value=config.ASK_MODEL, allow_blank=False, id="ask-model")
                    with VerticalScroll(id="answer-scroll"):
                        yield Markdown("Claude answers from your notes and cites the pages; "
                                       "the cited pages appear below.", id="answer")
                    yield OptionList(id="sources")
                with TabPane("Wiki", id="tab-wiki"):
                    yield Input(placeholder="Filter pages…", id="wiki-filter")
                    yield Tree("Wiki", id="wiki-tree")
            with Vertical(id="right"):
                yield Static("", id="pagehead")
                with VerticalScroll(id="preview-scroll"):
                    yield Markdown("", id="preview", open_links=False)
        yield Footer()

    def on_mount(self) -> None:
        self.build_tree()
        self.load_wiki()
        self.show_recent()
        self.update_status()
        self.query_one("#query", Input).focus()

    def update_status(self) -> None:
        s = pipeline.stats(self.con)
        parts = [f"{s['done']}/{s['ink']} pages transcribed"]
        if s["pending"]:
            parts.append(f"{s['pending']} pending")
        if s["open_batches"]:
            parts.append(f"{s['open_batches']} batch(es) running")
        self.sub_title = " · ".join(parts)

    # ---------- notebook tree ----------

    def build_tree(self) -> None:
        tree = self.query_one("#tree", Tree)
        tree.clear()
        tree.root.expand()
        docs = self.con.execute(
            """SELECT uuid, name, type, parent FROM documents
               WHERE deleted = 0 AND trashed = 0 ORDER BY type != 'folder', name COLLATE NOCASE""").fetchall()
        pages: dict[str, list] = {}
        for p in self.con.execute("SELECT id, doc_uuid, idx, title, rm_hash FROM pages ORDER BY idx"):
            pages.setdefault(p["doc_uuid"], []).append(p)
        children: dict[str | None, list] = {}
        for d in docs:
            children.setdefault(d["parent"], []).append(d)

        def add(node, parent_id):
            for d in children.get(parent_id, []):
                if d["type"] == "folder":
                    add(node.add(f"📁 {d['name']}", data={"kind": "folder"}), d["uuid"])
                    continue
                ps = pages.get(d["uuid"], [])
                if d["type"] == "notebook":
                    icon, count = "📓", f"({len(ps)})"
                else:  # PDFs/EPUBs: only the pages you wrote on are interesting
                    total = len(ps)
                    ps = [p for p in ps if p["rm_hash"] is not None]
                    icon, count = "📄", f"({len(ps)} annotated / {total})"
                dn = node.add(f"{icon} {d['name']} [dim]{count}[/dim]", data={"kind": "doc", "uuid": d["uuid"]})
                for p in ps:
                    label = Text(f"p.{p['idx'] + 1} ", style="dim")
                    label.append(p["title"] or ("(no ink)" if p["rm_hash"] is None else "(not transcribed)"),
                                 style="" if p["title"] else "dim italic")
                    dn.add_leaf(label, data={"kind": "page", "id": p["id"]})

        add(tree.root, None)

    @on(Tree.NodeHighlighted, "#tree")
    def tree_highlight(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data or {}
        if data.get("kind") == "page":
            self.show_page(data["id"])
        elif data.get("kind") == "doc":
            self.show_doc(data["uuid"])

    # ---------- wiki ----------

    def load_wiki(self) -> None:
        self.wiki = wikiview.pages()
        self.wiki_backlinks = wikiview.backlinks(self.wiki)
        self.build_wiki_tree()

    def build_wiki_tree(self, query: str = "") -> None:
        tree = self.query_one("#wiki-tree", Tree)
        tree.clear()
        tree.root.expand()
        if not self.wiki:
            tree.root.add_leaf(Text(f"No wiki pages in {wf.root()}", style="dim italic"))
            return
        q = query.lower().strip()
        hits = [p for p in self.wiki.values()
                if not q or q in p.title.lower() or q in p.slug or q in p.description.lower()]
        for section in ("main", "private"):
            in_section = [p for p in hits if p.section == section]
            if not in_section:
                continue
            node = tree.root if section == "main" else tree.root.add("🔒 Private", data={"kind": "folder"})
            for kind in ("person", "topic", "timeline", "answer"):
                group = sorted((p for p in in_section if p.kind == kind),
                               key=lambda p: p.slug if kind == "timeline" else p.title.lower())
                if not group:
                    continue
                label = wf.KIND_LABELS.get(kind, kind)
                kn = node.add(f"{label} [dim]({len(group)})[/dim]", data={"kind": "folder"},
                              expand=bool(q) or len(group) <= 12)
                for p in group:
                    kn.add_leaf(p.title, data={"kind": "wiki", "slug": p.slug})
            if section == "private":
                node.expand()

    @on(Input.Changed, "#wiki-filter")
    def wiki_filter(self, event: Input.Changed) -> None:
        self.build_wiki_tree(event.value)

    @on(Input.Submitted, "#wiki-filter")
    def wiki_filter_submitted(self) -> None:
        self.query_one("#wiki-tree", Tree).focus()

    @on(Tree.NodeHighlighted, "#wiki-tree")
    def wiki_highlight(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data or {}
        if data.get("kind") == "wiki":
            self.show_wiki(data["slug"])

    def show_wiki(self, slug: str, remember: bool = True) -> None:
        p = self.wiki.get(slug)
        if not p:
            self.notify(f"No wiki page '{slug}'.", severity="warning")
            return
        self._remember(("wiki", slug), remember)
        self.current = None  # n/p/o work on note pages only
        meta, body = wf.read(p.path)
        head = Text.assemble((wf.KIND_LABELS.get(p.kind, p.kind), "bold cyan"), f"  {p.slug}")
        if p.section == "private":
            head.append("   private", style="yellow")
        if meta.get("updated"):
            head.append(f"   updated {meta['updated']}", style="dim")
        n_cites = len(wf.citations(body))
        if n_cites:
            head.append(f"   {n_cites} note page(s) cited", style="dim")
        self.query_one("#pagehead", Static).update(head)
        linked_from = [(s, self.wiki[s].title) for s in self.wiki_backlinks.get(slug, [])]
        self.query_one("#preview", Markdown).update(wikiview.render(body, set(self.wiki), linked_from))
        self.query_one("#preview-scroll").scroll_home(animate=False)

    def note_page_id(self, note_id: str) -> str | None:
        r = self.con.execute("SELECT id FROM pages WHERE id LIKE ? ORDER BY id LIMIT 1", (note_id + "%",)).fetchone()
        return r["id"] if r else None

    @on(Markdown.LinkClicked, "#preview")
    def preview_link(self, event: Markdown.LinkClicked) -> None:
        href = event.href
        if href.startswith("wiki:"):
            self.show_wiki(href[5:])
        elif href.startswith("note:"):
            page_id = self.note_page_id(href[5:])
            if page_id:
                self.show_page(page_id)
            else:
                self.notify(f"Note page {href[5:]} is not in the database.", severity="warning")
        elif href.startswith(("http://", "https://")):
            self.open_url(href)

    def _remember(self, item: tuple[str, str], remember: bool) -> None:
        if remember and self.shown and self.shown != item:
            self.history = (self.history + [self.shown])[-50:]
        self.shown = item

    def action_back(self) -> None:
        if not self.history:
            self.bell()
            return
        kind, ref = self.history.pop()
        self.show_wiki(ref, remember=False) if kind == "wiki" else self.show_page(ref, remember=False)

    def action_focus_wiki(self) -> None:
        self.query_one("#left", TabbedContent).active = "tab-wiki"
        self.query_one("#wiki-filter", Input).focus()

    # ---------- search ----------

    def show_recent(self) -> None:
        rows = self.con.execute(
            """SELECT p.id AS page_id, d.path AS doc_path, p.idx, coalesce(p.title, '') AS title,
                      coalesce(p.summary, '') AS snippet
               FROM pages p JOIN documents d ON d.uuid = p.doc_uuid
               WHERE p.markdown IS NOT NULL AND d.deleted = 0 AND d.trashed = 0
                 AND length(json_extract(p.transcript_json, '$.transcription')) > 5  -- skip blank pages
               ORDER BY d.last_modified DESC, p.idx DESC LIMIT 40""").fetchall()
        self.set_results([search.Hit(r["page_id"], r["doc_path"], r["idx"], r["title"], r["snippet"], 0) for r in rows],
                         "Recently changed")

    def set_results(self, hits: list[search.Hit], heading: str | None = None) -> None:
        self.hits = hits
        ol = self.query_one("#results", OptionList)
        ol.clear_options()
        ol.border_title = heading or f"{len(hits)} result(s)"
        for h in hits:
            t = Text.assemble((h.doc_path, "bold cyan"), (f"  p.{h.idx + 1}", "dim"), "\n", (h.title, "bold"), "\n")
            t.append_text(search.snippet_text(h.snippet, "bold yellow")[:160])
            ol.add_option(Option(t, id=h.page_id))
            ol.add_option(None)  # separator
        if hits:
            ol.highlighted = 0

    @on(Input.Changed, "#query")
    def query_changed(self, event: Input.Changed) -> None:
        if self._debounce:
            self._debounce.stop()
        self._debounce = self.set_timer(0.4, self.start_search)

    @on(Select.Changed, "#mode")
    def mode_changed(self) -> None:
        self.start_search()

    @on(Input.Submitted, "#query")
    def query_submitted(self) -> None:
        self.start_search()
        self.query_one("#results", OptionList).focus()

    def start_search(self) -> None:
        q = self.query_one("#query", Input).value.strip()
        if len(q) < 2:
            self.show_recent()
            return
        self.run_search(q, self.query_one("#mode", Select).value)

    @work(exclusive=True, thread=True, group="search")
    def run_search(self, query: str, mode: str) -> None:
        con = db.connect()  # sqlite connections are per thread
        fn = {"hybrid": search.hybrid, "keyword": search.keyword, "semantic": search.semantic}[mode]
        try:
            hits = fn(con, query, 30)
        except Exception as e:
            self.call_from_thread(self.notify, f"Search failed: {e}", severity="error")
            return
        self.call_from_thread(self.set_results, hits)

    @on(OptionList.OptionHighlighted, "#results")
    def result_highlight(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            self.show_page(event.option.id)

    # ---------- ask ----------

    @on(Input.Submitted, "#question")
    def question_submitted(self, event: Input.Submitted) -> None:
        q = event.value.strip()
        if len(q) < 3:
            return
        self.query_one("#answer", Markdown).update("_Searching your notes…_")
        self.query_one("#sources", OptionList).clear_options()
        self.run_ask(q, self.query_one("#ask-model", Select).value)

    @work(exclusive=True, thread=True, group="ask")
    def run_ask(self, question: str, model: str, sources: list | None = None) -> None:
        """Retrieve (unless sources are given, e.g. for an upgrade) and stream the answer."""
        if sources is None:
            sources = ask.retrieve(db.connect(), question)
            if not sources:
                self.call_from_thread(self.query_one("#answer", Markdown).update, "_No transcribed pages found._")
                return
        self.call_from_thread(self.set_sources, sources, None)
        name = self.model_name(model)
        header = f"_Answering with **{name}**…_\n\n"
        self.call_from_thread(self.query_one("#answer", Markdown).update, header)
        buf, last = [], 0.0

        def on_text(t: str) -> None:
            nonlocal last
            buf.append(t)
            if time.monotonic() - last > 0.15:  # throttle re-rendering while streaming
                last = time.monotonic()
                self.call_from_thread(self.query_one("#answer", Markdown).update, header + "".join(buf))

        try:
            text, cost = ask.answer(question, sources, on_text, model=model)
        except Exception as e:
            self.call_from_thread(self.notify, str(e), title="Ask failed", severity="error", timeout=15)
            return
        hint = "" if model == config.MODEL_ALIASES["opus"] else " · press **u** to re-ask with Opus"
        footer = f"\n\n---\n_Answered by {name} · ${cost:.3f}{hint}_"
        self.call_from_thread(self.query_one("#answer", Markdown).update, text + footer)
        self.call_from_thread(self.finish_ask, question, sources, model, text)

    @staticmethod
    def model_name(model: str) -> str:
        return next((k for k, v in config.MODEL_ALIASES.items() if v == model), model)

    def finish_ask(self, question: str, sources: list, model: str, text: str) -> None:
        self.last_ask = (question, sources, model)
        self.set_sources(sources, ask.cited(text, sources))
        self.query_one("#sources", OptionList).focus()  # so n/p/o/u work right away

    def action_upgrade(self) -> None:
        opus = config.MODEL_ALIASES["opus"]
        if not self.last_ask:
            self.notify("Ask a question first.")
            return
        question, sources, model = self.last_ask
        if model == opus:
            self.notify("That answer already came from Opus.")
            return
        self.query_one("#left", TabbedContent).active = "tab-ask"
        self.run_ask(question, opus, sources)

    def set_sources(self, sources: list, cited: list | None) -> None:
        ol = self.query_one("#sources", OptionList)
        ol.clear_options()
        cited_ids = {s.page_id for s in cited} if cited is not None else None
        ordered = sorted(sources, key=lambda s: (cited_ids is not None and s.page_id not in cited_ids, s.n))
        for s in ordered:
            used = cited_ids is None or s.page_id in cited_ids
            t = Text.assemble((f"[{s.n}] ", "bold" if used else "dim"), (s.doc_path, "cyan" if used else "dim"),
                              (f" p.{s.idx + 1} — {s.title}", "" if used else "dim"))
            ol.add_option(Option(t, id=s.page_id))
        ol.border_title = (f"{len(cited_ids)} cited · {len(sources)} retrieved" if cited_ids is not None
                           else f"{len(sources)} pages retrieved")
        if cited_ids and ordered:
            ol.highlighted = 0  # first cited page → shown in the preview

    @on(OptionList.OptionHighlighted, "#sources")
    def source_highlight(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            self.show_page(event.option.id)

    # ---------- preview ----------

    def show_page(self, page_id: str, remember: bool = True) -> None:
        r = self.con.execute(
            """SELECT p.*, d.path, (SELECT count(*) FROM pages q WHERE q.doc_uuid = p.doc_uuid) AS n
               FROM pages p JOIN documents d ON d.uuid = p.doc_uuid WHERE p.id = ?""", (page_id,)).fetchone()
        if not r:
            return
        self._remember(("page", page_id), remember)
        self.current = page_id
        head = Text.assemble((r["path"], "bold cyan"), f"  page {r['idx'] + 1} of {r['n']}")
        if r["transcribed_at"]:
            head.append(f"   transcribed {r['transcribed_at'][:10]}", style="dim")
        if r["transcribed_hash"] and r["transcribed_hash"] != r["rm_hash"]:
            head.append("   (changed since transcription)", style="yellow")
        self.query_one("#pagehead", Static).update(head)
        if r["markdown"]:
            body = r["markdown"]
        elif r["rm_hash"] is None:
            body = "_This page has no ink._"
        else:
            body = "_Not transcribed yet._ Press **b** to transcribe pending pages, or **o** to view the image."
        self.query_one("#preview", Markdown).update(body)
        self.query_one("#preview-scroll").scroll_home(animate=False)

    def show_doc(self, uuid: str) -> None:
        d = self.con.execute("SELECT * FROM documents WHERE uuid = ?", (uuid,)).fetchone()
        ink_only = "" if d["type"] == "notebook" else " AND rm_hash IS NOT NULL"
        ps = self.con.execute(f"SELECT id, idx, title, summary FROM pages WHERE doc_uuid = ?{ink_only} ORDER BY idx",
                              (uuid,)).fetchall()
        total = self.con.execute("SELECT count(*) FROM pages WHERE doc_uuid = ?", (uuid,)).fetchone()[0]
        self.current = ps[0]["id"] if ps else None
        info = f"  {total} pages · {d['type']}" + (f" · {len(ps)} annotated" if ink_only else "")
        self.query_one("#pagehead", Static).update(Text.assemble((d["path"], "bold cyan"), info))
        lines = [f"# {d['name']}", ""]
        if ink_only and not ps:
            lines.append("_No handwritten annotations in this document._")
        for p in ps:
            lines.append(f"**p.{p['idx'] + 1}** {p['title'] or '–'}  \n{p['summary'] or ''}\n")
        self.query_one("#preview", Markdown).update("\n".join(lines))
        self.query_one("#preview-scroll").scroll_home(animate=False)

    # ---------- actions ----------

    def action_leave_input(self) -> None:
        """Esc in a text field → the list of the current tab, so single-key shortcuts work; elsewhere → search."""
        if not isinstance(self.focused, Input):
            self.action_focus_search()
            return
        target = {"tab-search": "#results", "tab-tree": "#tree", "tab-ask": "#sources",
                  "tab-wiki": "#wiki-tree"}.get(self.query_one("#left", TabbedContent).active)
        if target:
            self.query_one(target).focus()

    def action_focus_search(self) -> None:
        self.query_one("#left", TabbedContent).active = "tab-search"
        self.query_one("#query", Input).focus()

    def action_focus_ask(self) -> None:
        self.query_one("#left", TabbedContent).active = "tab-ask"
        self.query_one("#question", Input).focus()

    def action_page(self, delta: int) -> None:
        if not self.current:
            return
        r = self.con.execute("SELECT doc_uuid, idx FROM pages WHERE id = ?", (self.current,)).fetchone()
        nxt = self.con.execute("SELECT id FROM pages WHERE doc_uuid = ? AND idx = ?",
                               (r["doc_uuid"], r["idx"] + delta)).fetchone()
        if nxt:
            self.show_page(nxt["id"])
        else:
            self.bell()

    def action_open_image(self) -> None:
        if not self.current:
            return
        r = self.con.execute("SELECT doc_uuid FROM pages WHERE id = ?", (self.current,)).fetchone()
        path = render.png_path(r["doc_uuid"], self.current)
        if not path.exists():
            self.notify("No rendered image for this page.", severity="warning")
            return
        pipeline.open_file(path)

    def action_sync(self) -> None:
        self.notify("Syncing with tablet…")
        self.run_sync()

    @work(exclusive=True, thread=True, group="sync")
    def run_sync(self) -> None:
        con = db.connect()
        log = lambda msg: self.call_from_thread(self.notify, msg)
        try:
            pipeline.full_sync(con, log)
        except Exception as e:
            self.call_from_thread(self.notify, str(e), title="Sync failed", severity="error", timeout=15)
        self.call_from_thread(self.after_sync)

    def after_sync(self) -> None:
        self.build_tree()
        self.load_wiki()
        self.update_status()
        if not self.query_one("#query", Input).value.strip():
            self.show_recent()

    def action_batch(self) -> None:
        rows = transcribe.pending(self.con)
        if not rows:
            self.notify("Nothing to transcribe.")
            return
        est = len(rows) * 0.023 * transcribe.BATCH_DISCOUNT

        def answer(yes: bool | None) -> None:
            if yes:
                self.notify(f"Submitting {len(rows)} page(s)…")
                self.run_batch()

        self.push_screen(Confirm(f"Transcribe {len(rows)} page(s) via Batch API for about ${est:.2f}?\n"
                                 "Results usually arrive within an hour; press s to collect them."), answer)

    @work(exclusive=True, thread=True, group="batch")
    def run_batch(self) -> None:
        con = db.connect()
        try:
            ids = batch.submit(con, transcribe.pending(con))
            self.call_from_thread(self.notify, f"Submitted {len(ids)} batch(es).")
        except Exception as e:
            self.call_from_thread(self.notify, str(e), title="Batch failed", severity="error", timeout=15)
        self.call_from_thread(self.update_status)


def run() -> None:
    RmsyncApp().run()
