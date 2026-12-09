"""Keyword (FTS5), semantic (embeddings) and hybrid search.

Kept deliberately simple (brute-force cosine over all pages) so the PHP site can
do exactly the same: vectors are little-endian float32, L2-normalised -> dot product.
"""

import re
from dataclasses import dataclass

import numpy as np
import openai

from . import config

EMBED_BATCH = 64
MAX_CHARS = 24000  # ~6k tokens; well below the 8k-token input limit


HL_START, HL_END = "\x01", "\x02"  # highlight markers in keyword snippets


def snippet_text(snippet: str, style: str = "bold yellow"):
    """Snippet -> rich Text with highlights; never parses note content as markup."""
    from rich.text import Text
    out, on = Text(), False
    for part in re.split("([\x01\x02])", " ".join(snippet.split())):
        if part in (HL_START, HL_END):
            on = part == HL_START
        elif part:
            out.append(part, style=style if on else "")
    return out


@dataclass
class Hit:
    page_id: str
    doc_path: str
    idx: int
    title: str
    snippet: str
    score: float


# ---------- embeddings ----------

def embed_text_for(row) -> str:
    return f"Notebook: {row['path']} (page {row['idx'] + 1})\n\n{row['markdown']}"[:MAX_CHARS]


def embed_texts(client: openai.OpenAI, texts: list[str]) -> np.ndarray:
    resp = client.embeddings.create(model=config.EMBED_MODEL, input=texts)
    vecs = np.array([d.embedding for d in sorted(resp.data, key=lambda d: d.index)], dtype=np.float32)
    return vecs / np.linalg.norm(vecs, axis=1, keepdims=True)


def embed_pending(con, progress=None) -> int:
    """Embed every transcribed page whose transcript changed since its last embedding."""
    rows = con.execute(
        """SELECT p.id, p.idx, p.markdown, p.transcribed_hash, d.path
           FROM pages p JOIN documents d ON d.uuid = p.doc_uuid
           LEFT JOIN embeddings e ON e.page_id = p.id
           WHERE p.markdown IS NOT NULL
             AND (e.page_id IS NULL OR e.src_hash != p.transcribed_hash OR e.model != ?)""",
        (config.EMBED_MODEL,)).fetchall()
    if not rows:
        return 0
    client = openai.OpenAI()
    for start in range(0, len(rows), EMBED_BATCH):
        chunk = rows[start:start + EMBED_BATCH]
        vecs = embed_texts(client, [embed_text_for(r) for r in chunk])
        con.executemany(
            """INSERT INTO embeddings (page_id, src_hash, model, dim, vector) VALUES (?,?,?,?,?)
               ON CONFLICT(page_id) DO UPDATE SET src_hash=excluded.src_hash, model=excluded.model,
                 dim=excluded.dim, vector=excluded.vector""",
            [(r["id"], r["transcribed_hash"], config.EMBED_MODEL, v.shape[0], v.astype("<f4").tobytes())
             for r, v in zip(chunk, vecs)])
        con.commit()
        if progress:
            progress(len(chunk))
    return len(rows)


# ---------- search ----------

def _fts_query(q: str) -> str:
    # user input as plain words with prefix match, never as FTS syntax
    return " OR ".join(f'"{w}"*' for w in re.findall(r"\w+", q, flags=re.UNICODE))


def keyword(con, query: str, limit: int = 20) -> list[Hit]:
    fq = _fts_query(query)
    if not fq:
        return []
    rows = con.execute(
        """SELECT f.page_id, f.doc_path, p.idx, coalesce(p.title, '') AS title,
                  snippet(pages_fts, 3, char(1), char(2), ' … ', 14) AS snip,
                  bm25(pages_fts, 0, 2.0, 5.0, 1.0) AS rank
           FROM pages_fts f JOIN pages p ON p.id = f.page_id
           JOIN documents d ON d.uuid = p.doc_uuid
           WHERE pages_fts MATCH ? AND d.deleted = 0 AND d.trashed = 0
           ORDER BY rank LIMIT ?""", (fq, limit)).fetchall()
    return [Hit(r["page_id"], r["doc_path"], r["idx"], r["title"], r["snip"], -r["rank"]) for r in rows]


def semantic(con, query: str, limit: int = 20) -> list[Hit]:
    rows = con.execute(
        """SELECT e.page_id, e.vector, d.path, p.idx, coalesce(p.title, '') AS title, p.summary
           FROM embeddings e JOIN pages p ON p.id = e.page_id JOIN documents d ON d.uuid = p.doc_uuid
           WHERE e.model = ? AND d.deleted = 0 AND d.trashed = 0""", (config.EMBED_MODEL,)).fetchall()
    if not rows:
        return []
    matrix = np.frombuffer(b"".join(r["vector"] for r in rows), dtype="<f4").reshape(len(rows), -1)
    q = embed_texts(openai.OpenAI(), [query])[0]
    scores = matrix @ q
    top = np.argsort(-scores)[:limit]
    return [Hit(rows[i]["page_id"], rows[i]["path"], rows[i]["idx"], rows[i]["title"],
                rows[i]["summary"] or "", float(scores[i])) for i in top]


def hybrid(con, query: str, limit: int = 10, k: int = 60) -> list[Hit]:
    """Reciprocal rank fusion of keyword and semantic results."""
    kw, sem = keyword(con, query, 50), semantic(con, query, 50)
    fused: dict[str, float] = {}
    best: dict[str, Hit] = {}
    for hits in (kw, sem):
        for rank, h in enumerate(hits):
            fused[h.page_id] = fused.get(h.page_id, 0.0) + 1.0 / (k + rank + 1)
            best.setdefault(h.page_id, h)  # keyword hit first → keeps its highlighted snippet
    order = sorted(fused, key=fused.get, reverse=True)[:limit]
    return [Hit(**{**best[p].__dict__, "score": fused[p]}) for p in order]
