"""Read-only view of the file-based wiki for the TUI: page list, backlinks, and page bodies rewritten
so that a Markdown widget can follow [[links]] (``wiki:<slug>``) and citations (``note:<id>``)."""

import re
from dataclasses import dataclass
from pathlib import Path

from . import config
from . import wikifiles as wf

NOTE_ID = re.compile(r"[0-9a-f]{8}")
SOURCES_HEADING = {"de": "Quellen"}.get(config.WIKI_LANGUAGE, "Sources")
LINKED_FROM = {"de": "Verlinkt von"}.get(config.WIKI_LANGUAGE, "Linked from")


@dataclass
class Page:
    slug: str
    title: str
    kind: str
    section: str  # "main" | "private"
    description: str
    path: Path


def pages() -> dict[str, Page]:
    out = {}
    for slug, path in wf.page_files().items():
        meta, _ = wf.read(path)
        out[slug] = Page(slug, str(meta.get("title") or slug), str(meta.get("kind") or "topic"),
                         wf.section_of(path), str(meta.get("description") or ""), path)
    return out


def backlinks(all_pages: dict[str, Page]) -> dict[str, list[str]]:
    """slug → slugs of the pages linking to it (sorted by title)."""
    out: dict[str, set[str]] = {}
    for slug, p in all_pages.items():
        _, body = wf.read(p.path)
        for m in wf.LINK.finditer(body):
            target = m.group(1).strip()
            if target != slug and target in all_pages:
                out.setdefault(target, set()).add(slug)
    return {k: sorted(v, key=lambda s: all_pages[s].title.lower()) for k, v in out.items()}


def _escape(label: str) -> str:
    return label.replace("[", "\\[").replace("]", "\\]")


def link(target: str, label: str, known: set[str]) -> str:
    """One [[target|label]] as a Markdown link: wiki page, note page, or plain text if unknown."""
    target = target.strip()
    label = _escape(label or target)
    if target in known:
        return f"[{label}](wiki:{target})"
    if NOTE_ID.fullmatch(target):
        return f"[{label}](note:{target})"
    return label


def render(body: str, known: set[str], linked_from: list[tuple[str, str]] | None = None) -> str:
    """Page body → Markdown for the TUI: links clickable, footnotes as numbered [n] links to the note pages
    and a numbered source list at the end, then the backlinks ((slug, title) pairs)."""
    defs = {m.group(1): m.group(2) for m in wf.DEF.finditer(body)}
    body = wf.DEF.sub("", body).rstrip()
    order = wf.citations(body)
    num = {ref: i + 1 for i, ref in enumerate(order)}

    def cite(m: re.Match) -> str:
        ref = m.group(1)
        n = num[ref]
        return f"[\\[{n}\\]](note:{ref})" if NOTE_ID.fullmatch(ref) else f"\\[{n}\\]"

    def wikilink(m: re.Match) -> str:
        return link(m.group(1), m.group(2) or "", known)

    body = wf.REF.sub(cite, body)
    body = wf.LINK.sub(wikilink, body)
    parts = [body]
    if order:
        lines = [f"## {SOURCES_HEADING}", ""]
        for ref in order:
            text = wf.LINK.sub(wikilink, defs.get(ref, "")) or (f"[{ref}](note:{ref})" if NOTE_ID.fullmatch(ref) else ref)
            lines.append(f"{num[ref]}. {text}")
        parts.append("\n".join(lines))
    if linked_from:
        parts.append(f"## {LINKED_FROM}\n\n" + " · ".join(f"[{_escape(t)}](wiki:{s})" for s, t in linked_from))
    return "\n\n".join(parts) + "\n"
