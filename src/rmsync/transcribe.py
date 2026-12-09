"""Turn a rendered page image into structured, searchable Markdown using Claude vision."""

import base64
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import anthropic
from pydantic import BaseModel, Field

from . import config, db, render

SYSTEM = """You transcribe handwritten pages from a reMarkable tablet so they become searchable.
Notes are often written in a personal shorthand and may mix languages.

Rules:
- Transcribe the handwriting faithfully in its original language. Do not translate or "improve" it.
- Preserve structure as Markdown: headings, bullet lists, numbering, indentation, tables, arrows (→).
- Mark words you cannot read as [unclear] or [unclear: best guess]. Never invent content.
- Drawings, diagrams, mind maps, sketches, charts: describe what they show and what they mean
  (boxes, labels, connections, flow), so someone could find the page by searching for the concept.
- Underlined, boxed, circled or starred items are emphasis: keep them as **bold**.
- Checkboxes become "- [ ]" / "- [x]".
- A blank or nearly blank page gets an empty transcription and a summary saying so."""
if config.NOTES_CONTEXT:
    SYSTEM += f"\n\nAbout the owner and the notes: {config.NOTES_CONTEXT}"


class Drawing(BaseModel):
    kind: str = Field(description="e.g. diagram, mind map, flowchart, sketch, chart, table, doodle")
    description: str = Field(description="What it shows and means, including any labels in it")


class PageTranscript(BaseModel):
    title: str = Field(description="Short title for the page; use a written heading if there is one")
    summary: str = Field(description="1-3 sentences on what the page is about, in the page's language")
    transcription: str = Field(description="Faithful Markdown transcription of all handwriting")
    drawings: list[Drawing]
    people: list[str] = Field(description="Names of people mentioned")
    dates: list[str] = Field(description="Dates mentioned, ISO format where possible")
    todos: list[str] = Field(description="Action items / todos found on the page")
    tags: list[str] = Field(description="3-8 lowercase topic keywords for search")
    language: str = Field(description="de, en or mixed")


def to_markdown(t: PageTranscript) -> str:
    parts = [f"# {t.title}", "", f"_{t.summary}_", "", t.transcription.strip()]
    if t.drawings:
        parts += ["", "## Drawings"] + [f"- **{d.kind}**: {d.description}" for d in t.drawings]
    if t.todos:
        parts += ["", "## Todos"] + [f"- [ ] {x}" for x in t.todos]
    meta = []
    if t.people:
        meta.append("People: " + ", ".join(t.people))
    if t.dates:
        meta.append("Dates: " + ", ".join(t.dates))
    if t.tags:
        meta.append("Tags: " + ", ".join(t.tags))
    if meta:
        parts += [""] + meta
    return "\n".join(parts).strip() + "\n"



class Refused(RuntimeError):
    pass


# USD per million tokens (input, output), standard (non-batch) list prices
PRICE = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
BATCH_DISCOUNT = 0.5


def cost_usd(model: str, usage, batch: bool = False) -> float:
    pin, pout = PRICE.get(model, (4.0, 20.0))
    c = (usage.input_tokens * pin + usage.output_tokens * pout) / 1e6
    return c * BATCH_DISCOUNT if batch else c


def strict_schema(model: type[BaseModel]) -> dict:
    """Pydantic JSON schema -> structured-outputs schema: $refs inlined, no extra keys allowed."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def fix(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return fix(defs[node["$ref"].split("/")[-1]])
            # drop pydantic's "title" annotations, but not a property that happens to be called title
            node = {k: ({pk: fix(pv) for pk, pv in v.items()} if k == "properties" else fix(v))
                    for k, v in node.items() if k != "title"}
            if node.get("type") == "object":
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}))
            return node
        if isinstance(node, list):
            return [fix(x) for x in node]
        return node

    return fix(schema)


TRANSCRIPT_SCHEMA = strict_schema(PageTranscript)


def request_params(png: bytes, doc_path: str, page_no: int, page_count: int) -> dict:
    """Messages API params shared by the live and the batch path."""
    return {
        "model": config.CLAUDE_MODEL,
        "max_tokens": 16000,
        "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": TRANSCRIPT_SCHEMA}},
        "system": SYSTEM,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.standard_b64encode(png).decode()}},
                {"type": "text", "text": f'Notebook: "{doc_path}", page {page_no} of {page_count}. Transcribe this page.'},
            ],
        }],
    }


def parse_message(msg) -> PageTranscript:
    if msg.stop_reason == "refusal":
        cat = msg.stop_details.category if getattr(msg, "stop_details", None) else None
        raise Refused(f"refused (category={cat})")
    if msg.stop_reason == "max_tokens":
        raise RuntimeError("output truncated (max_tokens)")
    text = next((b.text for b in msg.content if b.type == "text"), None)
    if not text:
        raise RuntimeError(f"no text output (stop_reason={msg.stop_reason})")
    return PageTranscript.model_validate_json(text)


def transcribe_image(client: anthropic.Anthropic, png: bytes, doc_path: str, page_no: int, page_count: int) -> tuple[PageTranscript, float]:
    """Live request, with server-side fallback if the model declines."""
    msg = client.beta.messages.create(
        **request_params(png, doc_path, page_no, page_count),
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    return parse_message(msg), cost_usd(config.CLAUDE_MODEL, msg.usage)


def save_transcript(con, page_id: str, rm_hash: str, t: PageTranscript) -> None:
    con.execute(
        """UPDATE pages SET transcribed_hash=?, title=?, summary=?, markdown=?,
           transcript_json=?, transcribed_at=? WHERE id=?""",
        (rm_hash, t.title, t.summary, to_markdown(t), t.model_dump_json(),
         datetime.now(timezone.utc).isoformat(timespec="seconds"), page_id),
    )
    db.update_fts(con, page_id)
    con.commit()


def pending(con, limit: int | None = None, doc_filter: str | None = None, include_queued: bool = False):
    """Pages whose current ink has no transcript yet (and, by default, isn't already in an open batch)."""
    sql = """SELECT p.id, p.doc_uuid, p.idx, p.rm_hash, d.path,
                    (SELECT count(*) FROM pages q WHERE q.doc_uuid = p.doc_uuid) AS page_count
             FROM pages p JOIN documents d ON d.uuid = p.doc_uuid
             WHERE p.rendered_hash = p.rm_hash
               AND (p.transcribed_hash IS NULL OR p.transcribed_hash != p.rm_hash)
               AND d.deleted = 0 AND d.trashed = 0"""
    if not include_queued:
        sql += """ AND NOT EXISTS (SELECT 1 FROM batch_items bi JOIN batches b ON b.id = bi.batch_id
                                   WHERE bi.page_id = p.id AND bi.rm_hash = p.rm_hash AND b.collected = 0)"""
    args: list = []
    if doc_filter:
        sql += " AND d.path LIKE ?"
        args.append(f"%{doc_filter}%")
    sql += " ORDER BY d.path, p.idx"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return con.execute(sql, args).fetchall()


def transcribe_pending(con, rows, workers: int = 4, on_done=None) -> tuple[int, list[str], float]:
    client = anthropic.Anthropic()
    done, errors, cost = 0, [], 0.0

    def work(r):
        png = render.png_path(r["doc_uuid"], r["id"]).read_bytes()
        return r, transcribe_image(client, png, r["path"], r["idx"] + 1, r["page_count"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, r): r for r in rows}
        for fut in as_completed(futures):
            try:
                r, (t, c) = fut.result()
                cost += c
                save_transcript(con, r["id"], r["rm_hash"], t)
                done += 1
            except Exception as e:
                r = futures[fut]
                errors.append(f"{r['path']} p.{r['idx'] + 1}: {type(e).__name__}: {e}")
            if on_done:
                on_done(r)
    return done, errors, cost
