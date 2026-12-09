"""LLM wiki: Claude-written pages per person, topic and quarter, built from the transcribed notes.

Flow:  plan  → catalogue of people/topics/quarters (wiki_entities), 2 Claude calls per section
       build → one Claude-written page per entity (wiki_pages), via Batch API or live
       index pages are assembled in code. Only entities whose source pages changed are rebuilt.

Sections: "main" (all notebooks except private ones) and "private" (config.PRIVATE_PREFIXES).
Main pages never see private notes, so the main section can go on a website on its own.
"""

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request
from pydantic import BaseModel, Field

from . import config, dates, transcribe

MIN_PAGES = {"main": 3, "private": 2}  # an entity needs this many source pages to get a page
FULL_TEXT_MAX = 60                      # above this many sources, pass title+summary only
FALLBACK = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

# ---------------------------------------------------------------- note pages


def is_private(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in config.PRIVATE_PREFIXES)


def note_pages(con, section: str) -> list[dict]:
    """Transcribed, non-blank pages of a section, each with an (approximate) date."""
    rows = con.execute(
        """SELECT p.id, p.idx, p.title, p.summary, p.markdown, p.transcript_json, p.transcribed_hash,
                  d.path, d.uuid, d.last_modified
           FROM pages p JOIN documents d ON d.uuid = p.doc_uuid
           WHERE p.transcript_json IS NOT NULL AND d.deleted = 0 AND d.trashed = 0
           ORDER BY d.path, p.idx""").fetchall()
    rows = [r for r in rows if is_private(r["path"]) == (section == "private")]
    transcripts = [json.loads(r["transcript_json"]) for r in rows]
    by_doc = defaultdict(list)
    for r, t in zip(rows, transcripts):
        by_doc[r["uuid"]].append((r, t))
    page_date = {}
    for items in by_doc.values():  # dates need the whole notebook (see dates.py)
        lm = items[0][0]["last_modified"]
        lm = datetime.fromtimestamp(lm / 1000, timezone.utc).date() if lm else None
        fixed = {k: config.DATE_OVERRIDES[pid] for k, (r, _) in enumerate(items)
                 if (pid := r["id"].replace("-", "")[:8]) in config.DATE_OVERRIDES}
        for (r, _), d in zip(items, dates.notebook_dates([t["dates"] for _, t in items], lm, fixed)):
            page_date[r["id"]] = d
    out = []
    for r, t in zip(rows, transcripts):
        if len(t["transcription"].strip()) < 5:  # blank page
            continue
        date, approx = page_date[r["id"]]
        out.append({
            "id": r["id"], "idx": r["idx"], "path": r["path"], "title": r["title"] or "",
            "summary": r["summary"] or "", "markdown": r["markdown"] or "",
            "people": [p.strip() for p in t["people"]], "tags": [g.strip().lower() for g in t["tags"]],
            "date": date, "approx": approx, "hash": r["transcribed_hash"],
            "changed": datetime.fromtimestamp((r["last_modified"] or 0) / 1000, timezone.utc).date().isoformat(),
        })
    return out


def slugify(text: str) -> str:
    text = text.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:60] or "x"


def quarter_of(date: str) -> str:
    return f"{date[:4]}-Q{(int(date[5:7]) - 1) // 3 + 1}"


# ---------------------------------------------------------------- Claude calls


def _client() -> anthropic.Anthropic:
    return anthropic.Anthropic()


def _structured(system: str, user: str, schema: type[BaseModel]) -> tuple[BaseModel, float]:
    with _client().beta.messages.stream(
        model=config.WIKI_MODEL, max_tokens=64000, **FALLBACK,
        output_config={"effort": "medium",
                       "format": {"type": "json_schema", "schema": transcribe.strict_schema(schema)}},
        system=system, messages=[{"role": "user", "content": user}],
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason != "end_turn":
        raise RuntimeError(f"catalogue call stopped: {msg.stop_reason}")
    text = next(b.text for b in msg.content if b.type == "text")
    return schema.model_validate_json(text), transcribe.cost_usd(config.WIKI_MODEL, msg.usage)


# ---------------------------------------------------------------- plan: catalogue


LABELS = {
    "en": {
        "language": "English", "private_slug": "private", "private_title": "Private", "home": "Home",
        "timeline_slug": "timeline", "timeline_desc": "What happened in {q} {y}", "sources": "Sources",
        "topics": "Topics & projects", "people": "People", "timeline": "Timeline", "pages": "pages", "page": "p.",
        "generated": "Generated from {n} source references · {p} people · {t} topics · {q} quarters.",
        "date_format": "YYYY-MM-DD", "approx": "approx.",
        "templates": {
            "person": """# {title}
_One sentence: who this is and in which context they appear in the notes._
## Overview
(3–6 sentences: role, collaboration, recurring subjects)
## Timeline
(chronological list: **date** – what was discussed/agreed [n])
## Agreements & open items
(only if there are any)
## Topics & connections
(linked topics and people, each with half a sentence why)""",
            "topic": """# {title}
_One sentence: what this is about._
## Overview
(what it is, goal, status – as far as the notes show)
## Key decisions & insights
## Timeline
(chronological: **date** – event [n])
## People involved
(linked people with their role in this topic)
## Open questions & todos
(only if there are any)
## Related topics""",
            "timeline": """# {title}
_One sentence: the defining subjects of this quarter._
## Overview
(4–8 sentences)
## Events
(chronological: **date** – event [n]; summarise what matters, skip trivia)
## People & topics
(the most important linked people and topics of the quarter)""",
        },
    },
    "de": {
        "language": "German", "private_slug": "privat", "private_title": "Privat", "home": "Startseite",
        "timeline_slug": "zeitleiste", "timeline_desc": "Was im {q} {y} passiert ist", "sources": "Quellen",
        "topics": "Themen & Projekte", "people": "Personen", "timeline": "Zeitleiste", "pages": "Seiten", "page": "S.",
        "generated": "Automatisch aus {n} Quellenverweisen erzeugt · {p} Personen · {t} Themen · {q} Quartale.",
        "date_format": "TT.MM.JJJJ", "approx": "ca.",
        "templates": {
            "person": """# {title}
_Ein Satz: wer ist das, in welchem Kontext tauchen sie/er in den Notizen auf._
## Überblick
(3–6 Sätze: Rolle, Zusammenarbeit, wiederkehrende Themen)
## Zeitleiste
(chronologische Liste: **Datum** – was besprochen/vereinbart wurde [n])
## Vereinbarungen & offene Punkte
(nur wenn vorhanden)
## Themen & Verbindungen
(verlinkte Themen und Personen, je mit Halbsatz warum)""",
            "topic": """# {title}
_Ein Satz: worum es geht._
## Überblick
(was ist es, Ziel, Stand – soweit aus den Notizen ersichtlich)
## Wichtige Entscheidungen & Erkenntnisse
## Zeitleiste
(chronologisch: **Datum** – Ereignis [n])
## Beteiligte
(verlinkte Personen mit ihrer Rolle im Thema)
## Offene Fragen & Todos
(nur wenn vorhanden)
## Verwandte Themen""",
            "timeline": """# {title}
_Ein Satz: die prägenden Themen dieses Quartals._
## Überblick
(4–8 Sätze)
## Ereignisse
(chronologisch: **Datum** – Ereignis [n]; Wichtiges zusammenfassen, Kleinkram weglassen)
## Personen & Themen
(die wichtigsten verlinkten Personen und Themen des Quartals)""",
        },
    },
}
L = LABELS.get(config.WIKI_LANGUAGE, LABELS["en"])


class Person(BaseModel):
    name: str = Field(description="Canonical full name, as complete as the notes allow")
    aliases: list[str] = Field(description="Every name variant from the list that refers to this person, exactly as listed")
    role: str = Field(description=f"Short description in {L['language']} of who this is, from the notebook context")


class PeopleCatalogue(BaseModel):
    owner_aliases: list[str] = Field(description="Name variants that refer to the notebook owner themself")
    people: list[Person]


class Topic(BaseModel):
    title: str = Field(description=f"Short title in {L['language']} (keep established names/acronyms as they are)")
    tags: list[str] = Field(description="Tags from the list that belong to this topic, exactly as listed")
    notebooks: list[str] = Field(description="Notebook paths from the list that are mainly about this topic (may be empty)")
    description: str = Field(description=f"One sentence in {L['language']}: what this topic/project is")


class TopicCatalogue(BaseModel):
    topics: list[Topic]


PLAN_SYSTEM = """You build the catalogue for a personal wiki generated from handwritten notes (reMarkable tablet).
Be precise: merge only what clearly belongs together, never invent names, tags or notebooks.""" + (
    f"\n\nAbout the owner and the notes: {config.NOTES_CONTEXT}" if config.NOTES_CONTEXT else "")


def _plan_people(pages: list[dict]) -> tuple[PeopleCatalogue, float]:
    counts, where = Counter(), defaultdict(Counter)
    for p in pages:
        for n in set(p["people"]):
            counts[n] += 1
            where[n][p["path"]] += 1
    lines = [f"- {n} ({c}) — " + ", ".join(nb for nb, _ in where[n].most_common(3)) for n, c in counts.most_common()]
    owner = f'The owner is called "{config.OWNER}". ' if config.OWNER else ""
    user = f"""Below are all person names found in the notes, with the number of pages and the notebooks they appear in.

Group the variants that refer to the same person (first name only, full name, typos, initials), using
the notebook context to decide; e.g. a first name in a notebook called "1on1s/Jane Doe" is Jane Doe.
If a first name clearly refers to several different people, don't merge them. {owner}Put the owner's own
name variants into owner_aliases. Include every person that appears on at least 2 pages in total;
skip one-off mentions.

{chr(10).join(lines)}"""
    return _structured(PLAN_SYSTEM, user, PeopleCatalogue)


def _plan_topics(pages: list[dict]) -> tuple[TopicCatalogue, float]:
    counts = Counter(t for p in pages for t in set(p["tags"]))
    notebooks = Counter(p["path"] for p in pages)
    tag_lines = ", ".join(f"{t} ({c})" for t, c in counts.most_common() if c >= 2)
    nb_lines = "\n".join(f"- {nb} ({c} pages)" for nb, c in sorted(notebooks.items()))
    exclude = ("\n- Do NOT create topics about: " + "; ".join(config.WIKI_EXCLUDE_TOPICS) + "."
               if config.WIKI_EXCLUDE_TOPICS else "")
    user = f"""Derive the topics and projects for the wiki from these page tags and notebooks.

Rules:
- Merge synonyms and languages (e.g. "genai", "generative ai", "gen ai" → one topic).
- Topics are subjects, projects, programmes, customers, events or methods worth a page of their own.
- Skip generic or format tags (meeting, notes, feedback, blank, title page, doodle, todo, …)
  and person names. People get their own pages.
- Aim for roughly 30–70 topics, each backed by several pages.{exclude}

Tags (number of pages):
{tag_lines}

Notebooks:
{nb_lines}"""
    return _structured(PLAN_SYSTEM, user, TopicCatalogue)


def excluded(title: str) -> bool:
    t = title.lower()
    return any(x.lower() in t or t in x.lower() for x in config.WIKI_EXCLUDE_TOPICS)


def sources_for(entity, pages: list[dict]) -> list[dict]:
    kind, aliases = entity["kind"], set(json.loads(entity["aliases"]))
    if kind == "person":
        hits = [p for p in pages if aliases & set(p["people"])]
    elif kind == "topic":
        nbs = json.loads(entity["notebooks"])
        hits = [p for p in pages if aliases & set(p["tags"])
                or any(p["path"] == nb or p["path"].startswith(nb + "/") for nb in nbs)]
    elif kind == "timeline":
        q = re.search(r"(\d{4})-q(\d)$", entity["slug"])
        hits = [p for p in pages if q and p["date"] and quarter_of(p["date"]) == f"{q[1]}-Q{q[2]}"]
    else:
        hits = []
    return sorted(hits, key=lambda p: (p["date"] or "9999", p["path"], p["idx"]))


def plan(con, section: str, log=print) -> float:
    """(Re)build the catalogue of a section. Existing slugs are kept where the title stays the same."""
    pages = note_pages(con, section)
    if not pages:
        log(f"[{section}] no pages.")
        return 0.0
    log(f"[{section}] {len(pages)} pages → asking Claude to merge people and topics…")
    people, c1 = _plan_people(pages)
    topics, c2 = _plan_topics(pages)
    prefix = L["private_slug"] + "-" if section == "private" else ""
    owner = {a.lower() for a in people.owner_aliases}
    entities: dict[str, dict] = {}

    def add(kind, title, description, aliases, notebooks=(), slug=None):
        base = slug or prefix + slugify(title)
        slug, i = base, 2
        while slug in entities:
            slug, i = f"{base}-{i}", i + 1
        entities[slug] = {"slug": slug, "kind": kind, "section": section, "title": title,
                          "description": description, "aliases": json.dumps(sorted(set(aliases)), ensure_ascii=False),
                          "notebooks": json.dumps(list(notebooks), ensure_ascii=False)}

    for p in people.people:
        if p.name.lower() in owner or not set(p.aliases) - owner:
            continue
        add("person", p.name, p.role, [a for a in p.aliases if a.lower() not in owner])
    for t in topics.topics:
        if not excluded(t.title):
            add("topic", t.title, t.description, [x.lower() for x in t.tags], t.notebooks)
    quarters = Counter(quarter_of(p["date"]) for p in pages if p["date"])
    for q, n in sorted(quarters.items()):
        if n >= MIN_PAGES[section]:
            y, qq = q.split("-")
            # slug ends with the quarter; sources_for() relies on that
            add("timeline", f"{qq} {y}", L["timeline_desc"].format(q=qq, y=y), [], (),
                slug=f"{prefix}{L['timeline_slug']}-{q.lower()}")

    # keep only entities with enough sources
    kept = {s: e for s, e in entities.items() if len(sources_for(e, pages)) >= MIN_PAGES[section]}
    index_slug = prefix + "index"
    kept[index_slug] = {"slug": index_slug, "kind": "index", "section": section,
                        "title": L["private_title"] if section == "private" else "Wiki", "description": L["home"],
                        "aliases": "[]", "notebooks": "[]"}
    old = {r["slug"] for r in con.execute("SELECT slug FROM wiki_entities WHERE section = ?", (section,))}
    for slug in old - set(kept):
        con.execute("DELETE FROM wiki_pages WHERE slug = ?", (slug,))
        con.execute("DELETE FROM wiki_entities WHERE slug = ?", (slug,))
    for e in kept.values():
        con.execute(
            """INSERT INTO wiki_entities (slug, kind, section, title, description, aliases, notebooks)
               VALUES (:slug, :kind, :section, :title, :description, :aliases, :notebooks)
               ON CONFLICT(slug) DO UPDATE SET kind=excluded.kind, section=excluded.section, title=excluded.title,
                 description=excluded.description, aliases=excluded.aliases, notebooks=excluded.notebooks""", e)
    con.commit()
    kinds = Counter(e["kind"] for e in kept.values())
    log(f"[{section}] catalogue: {kinds['person']} people, {kinds['topic']} topics, "
        f"{kinds['timeline']} quarters (${c1 + c2:.2f}).")
    return c1 + c2


# ---------------------------------------------------------------- build: write pages

WRITE_SYSTEM = f"""You write pages for a personal wiki built from the owner's handwritten notes (reMarkable tablet).
You get the relevant note pages as transcriptions, numbered [1], [2], …

Rules:
- Write in {L['language']}, factual and compact, in the style of a good internal wiki. Technical terms
  stay as they are in the notes.
- Only what the notes say. No guesses presented as facts; mark uncertainty as such.
- Cite every statement with the note page number in square brackets, e.g. "… [3][7]".
- Link other wiki pages with [[slug]], using only slugs from the list "Available wiki pages".
  Link sparingly: at the first mention of a person/topic.
- Dates: use the page dates; dates marked "{L['approx']}" are inferred from the notebook. Write dates as
  {L['date_format']}. Order timelines chronologically.
- If you need to address the owner of the notes, use the second person ("you").
- Sensitive personnel matters (performance reviews, salary, promotions, personal criticism, health,
  family/leave): only mention neutrally that such a conversation/subject took place (date, occasion) —
  no ratings, numbers, quotes or personal judgements.
- Transcriptions contain recognition errors: "[unclear]" is illegible, names may be misspelled.
- Follow the given structure; leave out sections that would be empty (marked "only if there are any").
- Start directly with "# <title>". No preface, no closing remarks.""" + (
    f"\n\nAbout the owner and the notes: {config.NOTES_CONTEXT}" if config.NOTES_CONTEXT else "")

TEMPLATES = L["templates"]


def sources_hash(sources: list[dict]) -> str:
    return hashlib.sha256("|".join(f"{s['id']}:{s['hash']}" for s in sources).encode()).hexdigest()


def _catalogue_text(con, section: str) -> str:
    sections = ("main", "private") if section == "private" else ("main",)  # main never links private
    q = ",".join("?" * len(sections))
    rows = con.execute(f"""SELECT slug, title, kind, description FROM wiki_entities
                           WHERE kind != 'index' AND section IN ({q}) ORDER BY kind, title""", sections)
    return "\n".join(f"- [[{r['slug']}]] {r['title']} ({r['kind']}) — {r['description'] or ''}" for r in rows)


def _source_block(n: int, s: dict, full: bool) -> str:
    date = (f"{L['approx']} {s['date']}" if s["approx"] else s["date"]) if s["date"] else "unknown"
    head = f'<page n="{n}" notebook="{s["path"]}" page="{s["idx"] + 1}" date="{date}">'
    body = s["markdown"].strip() if full else f"# {s['title']}\n{s['summary']}"
    return f"{head}\n{body}\n</page>"


def request_params(con, entity, sources: list[dict], catalogue: str) -> dict:
    full = entity["kind"] != "timeline" and len(sources) <= FULL_TEXT_MAX
    blocks = "\n\n".join(_source_block(n, s, full) for n, s in enumerate(sources, 1))
    note = "" if full else "\n(For this page you only get the title and summary of each note page.)"
    aliases = json.loads(entity["aliases"])
    user = f"""Available wiki pages (for [[slug]] links):
{catalogue}

Now write the page [[{entity['slug']}]]: "{entity['title']}" ({entity['kind']}).
Catalogue description: {entity['description'] or '–'}
{"Name variants in the notes: " + ", ".join(aliases) if entity["kind"] == "person" and aliases else ""}

Structure:
{TEMPLATES[entity['kind']].format(title=entity['title'])}
{note}
Note pages ({len(sources)}):

{blocks}"""
    return {"model": config.WIKI_MODEL, "max_tokens": 32000, "output_config": {"effort": "medium"},
            "system": WRITE_SYSTEM, "messages": [{"role": "user", "content": user}]}


def stale(con, section: str | None = None, only: str | None = None) -> list[tuple]:
    """Entities whose page is missing or whose sources changed: [(entity, sources, hash)]."""
    out, pages_by_section = [], {}
    sql = "SELECT * FROM wiki_entities WHERE kind != 'index'"
    args: list = []
    if section:
        sql += " AND section = ?"
        args.append(section)
    if only:
        sql += " AND slug = ?"
        args.append(only)
    for e in con.execute(sql, args).fetchall():
        if e["section"] not in pages_by_section:
            pages_by_section[e["section"]] = note_pages(con, e["section"])
        src = sources_for(e, pages_by_section[e["section"]])
        h = sources_hash(src)
        row = con.execute("SELECT sources_hash FROM wiki_pages WHERE slug = ?", (e["slug"],)).fetchone()
        if only or row is None or row["sources_hash"] != h:
            out.append((e, src, h))
    return out


def estimate_usd(todo: list[tuple], batch: bool) -> float:
    chars = sum(sum(len(s["markdown"]) for s in src) for _, src, _ in todo)
    tokens_in = chars / 3.5 + 4000 * len(todo)        # notes + catalogue/prompt per page
    tokens_out = 3500 * len(todo)                       # page + thinking
    pin, pout = transcribe.PRICE.get(config.WIKI_MODEL, (4.0, 20.0))
    usd = (tokens_in * pin + tokens_out * pout) / 1e6
    return usd * transcribe.BATCH_DISCOUNT if batch else usd


def save_page(con, slug: str, sources: list[dict], h: str, msg, batch: bool) -> float:
    """Store an API response as wiki page."""
    if msg.stop_reason == "refusal":
        raise transcribe.Refused("refused")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("output truncated")
    text = "".join(b.text for b in msg.content if b.type == "text")
    cost = transcribe.cost_usd(config.WIKI_MODEL, msg.usage, batch=batch)
    save_text(con, slug, text, sources, h, config.WIKI_MODEL, cost)
    return cost


def save_text(con, slug: str, text: str, sources: list[dict], h: str, model: str, cost: float = 0.0) -> None:
    text = text.strip()
    if not text.startswith("#"):
        raise ValueError("a wiki page must start with a '# Title' heading")
    unknown = set(re.findall(r"\[\[([^\]|]+)", text)) - {r["slug"] for r in con.execute("SELECT slug FROM wiki_entities")}
    if unknown:
        raise ValueError(f"links to unknown wiki pages: {', '.join(sorted(unknown))}")
    bad = [n for n in map(int, re.findall(r"\[(\d+)\](?!\()", text)) if not 1 <= n <= len(sources)]
    if bad:
        raise ValueError(f"citations out of range (1–{len(sources)}): {sorted(set(bad))}")
    con.execute(
        """INSERT INTO wiki_pages (slug, markdown, sources, sources_hash, model, cost_usd, updated_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(slug) DO UPDATE SET markdown=excluded.markdown, sources=excluded.sources,
             sources_hash=excluded.sources_hash, model=excluded.model, cost_usd=excluded.cost_usd,
             updated_at=excluded.updated_at""",
        (slug, text, json.dumps([s["id"] for s in sources]), h, model, cost,
         datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.commit()


# ---------------------------------------------------------------- interface for writing pages outside the API
# (e.g. a Claude Code skill): `wiki todo` → `wiki prompt <slug>` → write → `wiki save <slug> file`


def entity_with_sources(con, slug: str) -> tuple | None:
    e = con.execute("SELECT * FROM wiki_entities WHERE slug = ?", (slug,)).fetchone()
    if not e or e["kind"] == "index":
        return None
    src = sources_for(e, note_pages(con, e["section"]))
    return e, src, sources_hash(src)


def prompt_for(con, slug: str) -> tuple[str, str] | None:
    """(system, user) prompt for writing one page — exactly what the API path sends."""
    item = entity_with_sources(con, slug)
    if not item:
        return None
    e, src, _ = item
    params = request_params(con, e, src, _catalogue_text(con, e["section"]))
    return params["system"], params["messages"][0]["content"]


def save_written(con, slug: str, text: str, model: str = "claude-code") -> int:
    """Save a page written outside the API; sources are recomputed now. Returns the number of sources."""
    item = entity_with_sources(con, slug)
    if not item:
        raise ValueError(f"unknown wiki page: {slug}")
    e, src, h = item
    save_text(con, slug, text, src, h, model)
    build_indexes(con)
    return len(src)


def build_live(con, todo: list[tuple], workers: int = 6, on_done=None) -> tuple[int, list[str], float]:
    client = _client()
    catalogues = {}
    for e, _, _ in todo:
        catalogues.setdefault(e["section"], _catalogue_text(con, e["section"]))

    def work(item):
        e, src, h = item
        params = request_params(con, e, src, catalogues[e["section"]])
        with client.beta.messages.stream(**params, **FALLBACK) as stream:
            return item, stream.get_final_message()

    done, errors, cost = 0, [], 0.0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, item): item for item in todo}
        for fut in as_completed(futures):
            e = futures[fut][0]
            try:
                (e, src, h), msg = fut.result()
                cost += save_page(con, e["slug"], src, h, msg, batch=False)
                done += 1
            except Exception as ex:
                errors.append(f"{e['slug']}: {type(ex).__name__}: {ex}")
            if on_done:
                on_done(e)
    build_indexes(con)
    return done, errors, cost


def submit_batch(con, todo: list[tuple]) -> str:
    catalogues = {}
    requests = []
    for e, src, h in todo:
        cat = catalogues.setdefault(e["section"], _catalogue_text(con, e["section"]))
        requests.append(Request(custom_id=e["slug"][:64],
                                params=MessageCreateParamsNonStreaming(**request_params(con, e, src, cat))))
    b = _client().messages.batches.create(requests=requests)
    con.execute("INSERT INTO batches (id, created_at, status, n_requests, kind) VALUES (?,?,?,?, 'wiki')",
                (b.id, datetime.now(timezone.utc).isoformat(timespec="seconds"), b.processing_status, len(todo)))
    con.executemany("INSERT INTO batch_items (batch_id, page_id, rm_hash) VALUES (?,?,?)",
                    [(b.id, e["slug"][:64], h) for e, _, h in todo])  # page_id = wiki slug here
    con.commit()
    return b.id


def collect_batches(con) -> dict:
    client = _client()
    stats = {"batches": 0, "saved": 0, "stale": 0, "failed": 0, "cost": 0.0, "errors": []}
    for row in con.execute("SELECT id FROM batches WHERE kind = 'wiki' AND collected = 0").fetchall():
        b = client.messages.batches.retrieve(row["id"])
        con.execute("UPDATE batches SET status = ? WHERE id = ?", (b.processing_status, b.id))
        if b.processing_status != "ended":
            continue
        submitted = {r["page_id"]: r["rm_hash"] for r in
                     con.execute("SELECT page_id, rm_hash FROM batch_items WHERE batch_id = ?", (b.id,))}
        current = {e["slug"][:64]: (e, src, h) for e, src, h in all_entities(con)}
        bcost = 0.0
        for res in client.messages.batches.results(b.id):
            slug, kind, err = res.custom_id, res.result.type, None
            if kind == "succeeded":
                item = current.get(slug)
                if not item or item[2] != submitted.get(slug):
                    stats["stale"] += 1
                else:
                    try:
                        bcost += save_page(con, item[0]["slug"], item[1], item[2], res.result.message, batch=True)
                        stats["saved"] += 1
                    except Exception as ex:
                        kind, err = "invalid", f"{type(ex).__name__}: {ex}"
            elif kind == "errored":
                err = res.result.error.error.message
            if err or kind in ("expired", "canceled"):
                stats["failed"] += 1
                stats["errors"].append(f"{slug}: {kind} {err or ''}".strip())
            con.execute("UPDATE batch_items SET result = ?, error = ? WHERE batch_id = ? AND page_id = ?",
                        (kind, err, b.id, slug))
        con.execute("UPDATE batches SET collected = 1, cost_usd = ? WHERE id = ?", (bcost, b.id))
        con.commit()
        stats["batches"] += 1
        stats["cost"] += bcost
    if stats["saved"]:
        build_indexes(con)
    return stats


def all_entities(con) -> list[tuple]:
    """Every entity with its current sources and hash: [(entity, sources, hash)]."""
    out, pages_by_section = [], {}
    for e in con.execute("SELECT * FROM wiki_entities WHERE kind != 'index'").fetchall():
        if e["section"] not in pages_by_section:
            pages_by_section[e["section"]] = note_pages(con, e["section"])
        src = sources_for(e, pages_by_section[e["section"]])
        out.append((e, src, sources_hash(src)))
    return out


# ---------------------------------------------------------------- index pages (no LLM)


def build_indexes(con) -> None:
    for section in ("main", "private"):
        idx = con.execute("SELECT slug FROM wiki_entities WHERE section = ? AND kind = 'index'", (section,)).fetchone()
        if not idx:
            continue
        rows = con.execute(
            """SELECT e.slug, e.title, e.kind, e.description, json_array_length(w.sources) AS n
               FROM wiki_entities e JOIN wiki_pages w ON w.slug = e.slug
               WHERE e.section = ? AND e.kind != 'index' ORDER BY e.title COLLATE NOCASE""", (section,)).fetchall()
        by_kind = defaultdict(list)
        for r in rows:
            by_kind[r["kind"]].append(r)
        title = L["private_title"] if section == "private" else "Wiki"
        n_refs = sum(r["n"] for r in rows if r["kind"] != "timeline")
        md = [f"# {title}", "", "_" + L["generated"].format(n=n_refs, p=len(by_kind["person"]),
                                                            t=len(by_kind["topic"]), q=len(by_kind["timeline"])) + "_", ""]
        pg = L["pages"]
        if by_kind["topic"]:
            md += [f"## {L['topics']}", ""] + [
                f"- [[{r['slug']}]] — {r['description'] or ''} _({r['n']} {pg})_" for r in by_kind["topic"]] + [""]
        if by_kind["person"]:
            md += [f"## {L['people']}", ""] + [
                f"- [[{r['slug']}]] — {r['description'] or ''} _({r['n']} {pg})_" for r in by_kind["person"]] + [""]
        if by_kind["timeline"]:
            md += [f"## {L['timeline']}", ""] + [
                f"- [[{r['slug']}]] _({r['n']} {pg})_" for r in sorted(by_kind["timeline"], key=lambda r: r["slug"])] + [""]
        con.execute(
            """INSERT INTO wiki_pages (slug, markdown, sources, sources_hash, model, cost_usd, updated_at)
               VALUES (?, ?, '[]', '', NULL, 0, ?)
               ON CONFLICT(slug) DO UPDATE SET markdown=excluded.markdown, updated_at=excluded.updated_at""",
            (idx["slug"], "\n".join(md), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.commit()


# ---------------------------------------------------------------- rendering


def render(con, slug: str, style: str = "tui") -> str | None:
    """Wiki page → Markdown with a list of the cited sources.
    style 'tui':      links as [Title](wiki:slug), citations as [n](note:<page id>)
    style 'obsidian': [[slug|Title]] links, citations as footnotes [^n]
    style 'plain':    links as **Title**, citations stay [n] (terminal output)"""
    row = con.execute("SELECT w.*, e.title FROM wiki_pages w JOIN wiki_entities e ON e.slug = w.slug "
                      "WHERE w.slug = ?", (slug,)).fetchone()
    if not row:
        return None
    titles = {r["slug"]: r["title"] for r in con.execute("SELECT slug, title FROM wiki_entities")}
    sources = json.loads(row["sources"])

    def link(m):
        s = m.group(1).split("|")[0].strip()
        t = titles.get(s)
        if not t:
            return m.group(1)
        return {"tui": f"[{t}](wiki:{s})", "obsidian": f"[[{s}|{t}]]"}.get(style, f"**{t}**")

    md = re.sub(r"\[\[([^\]]+)\]\]", link, row["markdown"])

    def cite(m):
        n = int(m.group(1))
        if not 1 <= n <= len(sources):
            return m.group(0)
        return {"tui": f"[\\[{n}\\]](note:{sources[n - 1]})", "obsidian": f"[^{n}]"}.get(style, f"[{n}]")

    cited = sorted({int(n) for n in re.findall(r"\[(\d+)\](?!\()", md) if 1 <= int(n) <= len(sources)})
    md = re.sub(r"\[(\d+)\](?!\()", cite, md)
    if cited:
        info = {r["id"]: r for r in con.execute(
            f"SELECT p.id, p.idx, p.title, d.path FROM pages p JOIN documents d ON d.uuid = p.doc_uuid "
            f"WHERE p.id IN ({','.join('?' * len(sources))})", sources)}
        md += f"\n\n## {L['sources']}\n"
        for n in cited:  # only sources the page actually cites; numbers stay those of the text
            r = info.get(sources[n - 1])
            label = f"{r['path']} {L['page']} {r['idx'] + 1} — {r['title']}" if r else sources[n - 1]
            md += f"\n[^{n}]: {label}\n" if style == "obsidian" else f"\n- **[{n}]** {label}"
    return md
