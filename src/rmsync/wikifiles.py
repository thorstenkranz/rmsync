"""The wiki as a folder of Markdown files, following Andrej Karpathy's "LLM wiki" pattern.

An LLM agent (e.g. Claude Code) maintains the pages by editing files; rmsync does the bookkeeping:

  <wiki dir>/
    <sources>/<notebook path>/<id>.md   raw layer: one file per transcribed note page (generated, read-only)
    <people>/<slug>.md                   pages written by the LLM, one folder per kind
    <topics>/… <timeline>/… <answers>/…
    <private>/…                          the private section (pages built from private notebooks only)
    index.md, <private>/index.md         catalogue, generated from the pages' frontmatter
    log.md                               append-only change log, written by the LLM
    .ingested.json                       note id → transcript hash already worked into the wiki

Pages link each other with [[slug|Title]] and cite note pages with footnotes whose label is the note id:
"… agreed on the roadmap [^1a2b3c4d]." plus a definition "[^1a2b3c4d]: [[1a2b3c4d|Notebook, p. 3]] · 2024-05-02".
Obsidian and Quartz resolve [[…]] by file name, so slugs and note ids are unique across folders.
"""

import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from . import config, wiki

FOLDERS = {
    "en": {"sources": "sources", "person": "people", "topic": "topics", "timeline": "timeline",
           "answer": "answers", "private": "private"},
    "de": {"sources": "quellen", "person": "personen", "topic": "themen", "timeline": "zeitleiste",
           "answer": "antworten", "private": "privat"},
}
F = FOLDERS.get(config.WIKI_LANGUAGE, FOLDERS["en"])
L = wiki.L
KIND_LABELS = {"topic": L["topics"], "person": L["people"], "timeline": L["timeline"],
               "answer": {"de": "Antworten"}.get(config.WIKI_LANGUAGE, "Answers")}
SPECIAL = {"index.md", "log.md", "CLAUDE.md", "AGENTS.md", "README.md"}  # not wiki pages

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---[ \t]*\n?", re.S)
LINK = re.compile(r"!?\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")
REF = re.compile(r"\[\^([^\]\s]+)\](?!:)")
DEF = re.compile(r"^\[\^([^\]\s]+)\]:[ \t]*(.*)$", re.M)


def root() -> Path:
    return config.WIKI_DIR


def state_path() -> Path:
    return root() / ".ingested.json"


# ---------------------------------------------------------------- files


def read(path: Path) -> tuple[dict, str]:
    """(frontmatter, body) of a Markdown file."""
    text = path.read_text(encoding="utf-8")
    m = FRONTMATTER.match(text)
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), text[m.end():]


def dump(meta: dict, body: str) -> str:
    fm = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, width=10_000).strip()
    return f"---\n{fm}\n---\n\n{body.strip()}\n"


def write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def fmt_date(iso: str | None, approx: bool = False) -> str:
    if not iso:
        return ""
    d = date.fromisoformat(str(iso))
    s = d.strftime("%d.%m.%Y") if config.WIKI_LANGUAGE == "de" else d.isoformat()
    return f"{L['approx']} {s}" if approx else s


# ---------------------------------------------------------------- raw layer: note pages


def _safe(part: str) -> str:
    return re.sub(r'[\\:*?"<>|#^\[\]]', "-", part).strip(" .") or "_"


def notes(con) -> list[dict]:
    """All transcribed note pages of both sections, each with a short stable id ("nid")."""
    out = []
    for section in ("main", "private"):
        for n in wiki.note_pages(con, section):
            out.append({**n, "section": section})
    short = defaultdict(list)
    for n in out:
        short[n["id"].replace("-", "")[:8]].append(n)
    for sid, group in short.items():
        for n in group:  # on a (rare) collision, both get a longer id
            n["nid"] = sid if len(group) == 1 else n["id"].replace("-", "")[:12]
    return out


def note_label(n: dict) -> str:
    return f"{n['path']}, {L['page']} {n['idx'] + 1}"  # full path: the last folder alone can be just a number


def note_path(n: dict) -> Path:
    parts = [_safe(p) for p in n["path"].split("/")]
    return root() / F["sources"] / Path(*parts) / f"{n['nid']}.md"


def note_text(n: dict) -> str:
    meta = {"title": n["title"] or note_label(n), "id": n["nid"], "page_id": n["id"], "notebook": n["path"],
            "page": n["idx"] + 1, "date": n["date"], "date_approx": n["approx"], "section": n["section"],
            "people": n["people"], "tags": n["tags"], "hash": n["hash"]}
    return dump(meta, n["markdown"])


def export_sources(con) -> dict:
    """Write the raw layer: one file per note page; only changed files are touched, vanished ones removed."""
    base = root() / F["sources"]
    stats = {"written": 0, "unchanged": 0, "removed": 0}
    keep = set()
    for n in notes(con):
        p = note_path(n)
        keep.add(p)
        stats["written" if write_if_changed(p, note_text(n)) else "unchanged"] += 1
    if base.exists():
        for p in base.rglob("*.md"):
            if p not in keep:
                p.unlink()
                stats["removed"] += 1
        for d in sorted((d for d in base.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
    return stats


# ---------------------------------------------------------------- ingest bookkeeping


def load_state() -> dict[str, str]:
    p = state_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_state(state: dict[str, str]) -> None:
    state_path().parent.mkdir(parents=True, exist_ok=True)
    state_path().write_text(json.dumps(dict(sorted(state.items())), indent=0) + "\n", encoding="utf-8")


def pending(con) -> list[dict]:
    """Note pages that are new or changed since they were last worked into the wiki."""
    state = load_state()
    return [n for n in notes(con) if state.get(n["nid"]) != n["hash"]]


def mark_ingested(con, ids: list[str] | None) -> int:
    """Record note pages (by id; None = all current ones) as worked into the wiki."""
    state = load_state()
    current = {n["nid"]: n["hash"] for n in notes(con)}
    unknown = [i for i in ids or [] if i not in current]
    if unknown:
        raise ValueError(f"unknown note id(s): {', '.join(unknown)}")
    for nid in ids if ids is not None else current:
        state[nid] = current[nid]
    for nid in [k for k in state if k not in current]:  # note pages that no longer exist
        del state[nid]
    save_state(state)
    return len(ids) if ids is not None else len(current)


# ---------------------------------------------------------------- pages


def page_files() -> dict[str, Path]:
    """slug → path of every wiki page (everything except the raw layer and special files)."""
    out: dict[str, Path] = {}
    if not root().exists():
        return out
    sources = root() / F["sources"]
    for p in sorted(root().rglob("*.md")):
        if sources in p.parents or p.name in SPECIAL or any(part.startswith(".") for part in p.relative_to(root()).parts):
            continue
        out.setdefault(p.stem, p)
    return out


def section_of(path: Path) -> str:
    return "private" if (root() / F["private"]) in path.parents else "main"


def note_files() -> dict[str, dict]:
    """note id → frontmatter of the raw-layer files."""
    out = {}
    base = root() / F["sources"]
    if base.exists():
        for p in base.rglob("*.md"):
            meta, _ = read(p)
            out[str(meta.get("id") or p.stem)] = {**meta, "path": p}
    return out


def citations(body: str) -> list[str]:
    """Note ids cited in a page body, in order of first use."""
    seen = []
    for m in REF.finditer(body):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def build_index() -> list[Path]:
    """Write index.md (main) and <private>/index.md from the pages' frontmatter."""
    files = page_files()
    written = []
    for section in ("main", "private"):
        rows = []
        for slug, p in files.items():
            if section_of(p) != section:
                continue
            meta, body = read(p)
            rows.append((slug, meta, len(citations(body))))
        if not rows and section == "private":
            continue
        by_kind = defaultdict(list)
        for r in rows:
            by_kind[str(r[1].get("kind") or "page")].append(r)
        title = L["private_title"] if section == "private" else "Wiki"
        counts = " · ".join(f"{len(v)} {KIND_LABELS.get(k, k)}" for k, v in by_kind.items())
        md = [f"# {title}", "", f"_{counts}_", ""]
        order = ["topic", "person", "timeline", "answer"] + sorted(set(by_kind) - set(KIND_LABELS))
        for kind in order:
            items = by_kind.get(kind)
            if not items:
                continue
            items.sort(key=lambda r: r[0] if kind == "timeline" else str(r[1].get("title", r[0])).lower())
            md += [f"## {KIND_LABELS.get(kind, kind.capitalize())}", ""]
            for slug, meta, n in items:
                desc = f" — {meta['description']}" if meta.get("description") else ""
                src = f" _({n} {L['sources']})_" if n else ""
                md.append(f"- [[{slug}|{meta.get('title', slug)}]]{desc}{src}")
            md.append("")
        out = root() / (F["private"] if section == "private" else "") / "index.md"
        write_if_changed(out, dump({"title": title, "kind": "index"}, "\n".join(md)))
        written.append(out)
    return written


def check() -> tuple[list[str], list[str]]:
    """Mechanical lint: (errors, warnings). Errors break links/citations or leak private content."""
    errors, warnings = [], []
    files = page_files()
    nfiles = note_files()
    seen: dict[str, Path] = {}
    sources = root() / F["sources"]
    for p in root().rglob("*.md") if root().exists() else []:
        if sources in p.parents or p.name in SPECIAL or p.name.startswith("."):
            continue
        if p.stem in seen:
            errors.append(f"{p.relative_to(root())}: slug also used by {seen[p.stem].relative_to(root())}")
        seen.setdefault(p.stem, p)
        if p.stem in nfiles:
            errors.append(f"{p.relative_to(root())}: slug collides with a note id")

    inbound = defaultdict(int)
    for slug, p in files.items():
        rel = p.relative_to(root())
        meta, body = read(p)
        section = section_of(p)
        if not meta.get("title") or not meta.get("kind"):
            errors.append(f"{rel}: frontmatter needs 'title' and 'kind'")
        for m in LINK.finditer(body):
            target = m.group(1).strip()
            if target in files:
                inbound[target] += 1
                if section == "main" and section_of(files[target]) == "private":
                    errors.append(f"{rel}: links the private page [[{target}]]")
            elif target in nfiles:
                if section == "main" and nfiles[target].get("section") == "private":
                    errors.append(f"{rel}: links the private note {target}")
            else:
                errors.append(f"{rel}: broken link [[{target}]]")
        refs, defs = set(citations(body)), dict(DEF.findall(body))
        for r in sorted(refs - set(defs)):
            errors.append(f"{rel}: citation [^{r}] has no definition")
        for d in sorted(set(defs) - refs):
            warnings.append(f"{rel}: unused footnote [^{d}]")
        for label, text in defs.items():
            targets = [m.group(1).strip() for m in LINK.finditer(text)]
            if not any(t in nfiles for t in targets):
                warnings.append(f"{rel}: footnote [^{label}] does not link a note page")
            elif (m := re.search(r"·\s*(.+?)\s*$", text)) and (note := nfiles.get(label)) and note.get("date"):
                expected = fmt_date(note["date"], bool(note.get("date_approx")))
                if m.group(1) != expected:  # e.g. after a date correction: the page text may need updating too
                    warnings.append(f"{rel}: footnote [^{label}] says '{m.group(1)}', the note's date is '{expected}'")
        if not refs and meta.get("kind") not in ("index", "answer"):
            warnings.append(f"{rel}: no citations")
    for slug, p in files.items():
        if not inbound[slug] and read(p)[0].get("kind") != "timeline":  # quarters are reached via the index
            warnings.append(f"{p.relative_to(root())}: no other page links here")
    return errors, warnings


# ---------------------------------------------------------------- migration from the database wiki


def export_db(con, force: bool = False) -> dict:
    """Write the pages built in the database (`wiki build` / `wiki save`) as files in the new format."""
    stats = {"written": 0, "skipped": 0}
    by_page_id = {n["id"]: n for n in notes(con)}
    titles = {r["slug"]: r["title"] for r in con.execute("SELECT slug, title FROM wiki_entities")}
    rows = con.execute("""SELECT w.slug, w.markdown, w.sources, w.updated_at, e.* FROM wiki_pages w
                          JOIN wiki_entities e ON e.slug = w.slug WHERE e.kind != 'index'""").fetchall()
    for r in rows:
        folder = Path(F["private"]) if r["section"] == "private" else Path()
        out = root() / folder / F.get(r["kind"], r["kind"]) / f"{r['slug']}.md"
        if out.exists() and not force:
            stats["skipped"] += 1
            continue
        sources = json.loads(r["sources"])

        def link(m):
            slug = m.group(1).strip()
            return f"[[{slug}|{titles[slug]}]]" if slug in titles else m.group(0)

        cited: list[dict] = []

        def cite(m):
            k = int(m.group(1))
            n = by_page_id.get(sources[k - 1]) if 1 <= k <= len(sources) else None
            if not n:
                return m.group(0)
            if n not in cited:
                cited.append(n)
            return f"[^{n['nid']}]"

        body = LINK.sub(link, r["markdown"])
        body = re.sub(r"\[(\d+)\](?!\()", cite, body)
        defs = [f"[^{n['nid']}]: [[{n['nid']}|{note_label(n)}]]"
                + (f" · {fmt_date(n['date'], n['approx'])}" if n["date"] else "") for n in cited]
        aliases = json.loads(r["aliases"])
        meta = {"title": r["title"], "kind": r["kind"], "description": r["description"] or ""}
        if r["kind"] == "person":
            meta["names"] = aliases
        elif r["kind"] == "topic":
            meta["tags"] = aliases
            if json.loads(r["notebooks"]):
                meta["notebooks"] = json.loads(r["notebooks"])
        meta["updated"] = (r["updated_at"] or "")[:10]
        write_if_changed(out, dump(meta, body.strip() + ("\n\n" + "\n".join(defs) if defs else "")))
        stats["written"] += 1
    return stats


def append_log(line: str) -> None:
    p = root() / "log.md"
    head = "" if p.exists() else "# Log\n\n"
    stamp = datetime.now(timezone.utc).date().isoformat()
    with p.open("a", encoding="utf-8") as f:
        f.write(f"{head}## [{stamp}] {line}\n\n")


# ---------------------------------------------------------------- which pages a note page touches


def page_index() -> dict:
    """Lookup tables from the pages' frontmatter: names, tags, notebooks and quarters → slugs."""
    idx = {"names": defaultdict(set), "tags": defaultdict(set), "notebooks": [], "quarters": {}}
    for slug, p in page_files().items():
        meta, _ = read(p)
        section = section_of(p)
        kind = meta.get("kind")
        if kind == "person":
            for name in [meta.get("title", "")] + list(meta.get("names") or []):
                if name:
                    idx["names"][(section, str(name).lower())].add(slug)
        elif kind == "topic":
            for tag in meta.get("tags") or []:
                idx["tags"][(section, str(tag).lower())].add(slug)
            for nb in meta.get("notebooks") or []:
                idx["notebooks"].append((section, str(nb), slug))
        elif kind == "timeline" and (m := re.search(r"(\d{4})-q(\d)$", slug)):
            idx["quarters"][(section, f"{m[1]}-Q{m[2]}")] = slug
    return idx


def affected(n: dict, idx: dict) -> tuple[list[str], list[str]]:
    """(slugs of existing pages this note page belongs to, people named on it without a page).
    Private notes only touch private pages; main notes only main pages."""
    sec, pages, missing = n["section"], set(), []
    for person in n["people"]:
        hits = idx["names"].get((sec, person.lower()))
        if hits:
            pages |= hits
        elif not _is_owner(person):
            missing.append(person)
    for tag in n["tags"]:
        pages |= idx["tags"].get((sec, tag), set())
    for s, nb, slug in idx["notebooks"]:
        if s == sec and (n["path"] == nb or n["path"].startswith(nb + "/")):
            pages.add(slug)
    if n["date"] and (q := idx["quarters"].get((sec, wiki.quarter_of(n["date"])))):
        pages.add(q)
    return sorted(pages), missing


def _is_owner(name: str) -> bool:
    if not config.OWNER:
        return False
    o, name = config.OWNER.lower(), name.lower()
    return name == o or name.split()[0] == o.split()[0]


def gaps(con, min_pages: int | None = None) -> list[dict]:
    """People and tags on at least `min_pages` note pages that no page covers yet, plus quarters without a page."""
    idx = page_index()
    counts: dict[tuple, set] = defaultdict(set)
    for n in notes(con):
        sec = n["section"]
        for person in n["people"]:
            if not idx["names"].get((sec, person.lower())) and not _is_owner(person):
                counts[(sec, "person", person)].add(n["nid"])
        for tag in n["tags"]:
            if not idx["tags"].get((sec, tag)):
                counts[(sec, "tag", tag)].add(n["nid"])
        if n["date"] and (sec, wiki.quarter_of(n["date"])) not in idx["quarters"]:
            counts[(sec, "quarter", wiki.quarter_of(n["date"]))].add(n["nid"])
    out = []
    for (sec, kind, value), ids in counts.items():
        if len(ids) >= (min_pages or wiki.MIN_PAGES[sec]):
            out.append({"section": sec, "kind": kind, "value": value, "pages": len(ids), "ids": sorted(ids)})
    order = {"quarter": 0, "person": 1, "tag": 2}
    return sorted(out, key=lambda g: (g["section"], order[g["kind"]], -g["pages"], g["value"].lower()))
