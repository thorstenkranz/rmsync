"""Answer questions from the notes: hybrid retrieval → Claude answer with page citations."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import anthropic

from . import config, search, transcribe

SYSTEM = """You answer questions about the owner's handwritten notes from a reMarkable tablet.
You get the most relevant pages as transcriptions, numbered [1], [2], …

Rules:
- Answer only from these pages. If they don't contain the answer, say so plainly and mention
  what related information you did find. Never fill gaps with general knowledge about the owner.
- Cite every statement with the page number(s) in square brackets, e.g. "… agreed on a pilot [2][5]."
- Answer in the language of the question. Be concise; use bullet points for lists.
- Mention dates when they matter (meeting dates in the notes, or the notebook's last change).
- Transcriptions come from handwriting recognition: "[unclear]" marks unreadable words, and names
  may be misspelled. Point out uncertainty where it affects the answer."""


@dataclass
class Source:
    n: int
    page_id: str
    doc_path: str
    idx: int
    title: str
    markdown: str
    modified: str


def retrieve(con, question: str, k: int = 12) -> list[Source]:
    hits = search.hybrid(con, question, limit=k)
    out = []
    for n, h in enumerate(hits, 1):
        r = con.execute(
            """SELECT p.markdown, d.last_modified FROM pages p JOIN documents d ON d.uuid = p.doc_uuid
               WHERE p.id = ?""", (h.page_id,)).fetchone()
        modified = datetime.fromtimestamp((r["last_modified"] or 0) / 1000, timezone.utc).date().isoformat()
        out.append(Source(n, h.page_id, h.doc_path, h.idx, h.title, r["markdown"] or "", modified))
    return out


LAST_ASK = config.DATA / "last_ask.json"


def save_last(question: str, sources: list[Source], model: str) -> None:
    LAST_ASK.write_text(json.dumps({"question": question, "model": model,
                                    "pages": [s.page_id for s in sources]}, ensure_ascii=False))


def load_last(con) -> tuple[str, list[Source], str] | None:
    """The previous question with exactly the same pages (same numbering) it was answered from."""
    if not LAST_ASK.exists():
        return None
    data = json.loads(LAST_ASK.read_text())
    sources = []
    for n, pid in enumerate(data["pages"], 1):
        r = con.execute(
            """SELECT p.id, p.idx, coalesce(p.title, '') AS title, p.markdown, d.path, d.last_modified
               FROM pages p JOIN documents d ON d.uuid = p.doc_uuid WHERE p.id = ?""", (pid,)).fetchone()
        if r:
            modified = datetime.fromtimestamp((r["last_modified"] or 0) / 1000, timezone.utc).date().isoformat()
            sources.append(Source(n, r["id"], r["path"], r["idx"], r["title"], r["markdown"] or "", modified))
    return data["question"], sources, data["model"]


def _context(sources: list[Source]) -> str:
    return "\n\n".join(
        f'<page n="{s.n}" notebook="{s.doc_path}" page="{s.idx + 1}" notebook_last_changed="{s.modified}">\n'
        f"{s.markdown.strip()}\n</page>"
        for s in sources)


# Models that support the server-side refusal fallback (Haiku 5.5 doesn't).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"}


def answer(question: str, sources: list[Source], on_text=None, model: str | None = None) -> tuple[str, float]:
    """Stream Claude's answer; on_text receives each text delta. Returns (answer, cost in USD)."""
    model = model or config.ASK_MODEL
    client = anthropic.Anthropic()
    extra = ({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
             if model in FALLBACK_MODELS else {})
    with client.beta.messages.stream(
        model=model,
        max_tokens=16000,
        **extra,
        output_config={"effort": "medium"},
        system=SYSTEM,
        messages=[{"role": "user", "content": f"{_context(sources)}\n\nQuestion: {question}"}],
    ) as stream:
        for text in stream.text_stream:
            if on_text:
                on_text(text)
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise transcribe.Refused("Claude declined to answer this question.")
    text = "".join(b.text for b in msg.content if b.type == "text")
    return text, transcribe.cost_usd(model, msg.usage)


def cited(text: str, sources: list[Source]) -> list[Source]:
    """Sources actually referenced in the answer, in order of number."""
    nums = {int(n) for n in re.findall(r"\[(\d+)\]", text)}
    return [s for s in sources if s.n in nums]
