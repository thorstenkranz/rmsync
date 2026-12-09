"""Transcription via the Message Batches API (50% cheaper, asynchronous, usually < 1 h)."""

from datetime import datetime, timezone

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

from . import config, render, transcribe

# Keep each batch well below the 256 MB request limit (a page is ~150 KB as base64).
MAX_PER_BATCH = 300


def submit(con, rows) -> list[str]:
    """Submit pages in one or more batches; returns the batch ids."""
    client = anthropic.Anthropic()
    ids = []
    for start in range(0, len(rows), MAX_PER_BATCH):
        chunk = rows[start:start + MAX_PER_BATCH]
        requests = [
            Request(
                custom_id=r["id"],
                params=MessageCreateParamsNonStreaming(**transcribe.request_params(
                    render.png_path(r["doc_uuid"], r["id"]).read_bytes(),
                    r["path"], r["idx"] + 1, r["page_count"])),
            )
            for r in chunk
        ]
        b = client.messages.batches.create(requests=requests)
        con.execute("INSERT INTO batches (id, created_at, status, n_requests) VALUES (?,?,?,?)",
                    (b.id, datetime.now(timezone.utc).isoformat(timespec="seconds"), b.processing_status, len(chunk)))
        con.executemany("INSERT INTO batch_items (batch_id, page_id, rm_hash) VALUES (?,?,?)",
                        [(b.id, r["id"], r["rm_hash"]) for r in chunk])
        con.commit()
        ids.append(b.id)
    return ids


def refresh(con) -> list[dict]:
    """Update status of all uncollected batches from the API."""
    client = anthropic.Anthropic()
    out = []
    for row in con.execute("SELECT id FROM batches WHERE collected = 0").fetchall():
        b = client.messages.batches.retrieve(row["id"])
        con.execute("UPDATE batches SET status=? WHERE id=?", (b.processing_status, b.id))
        c = b.request_counts
        out.append({"id": b.id, "status": b.processing_status, "processing": c.processing,
                    "succeeded": c.succeeded, "errored": c.errored + c.expired + c.canceled})
    con.commit()
    return out


def collect(con) -> dict:
    """Write results of all ended, uncollected batches into the pages table."""
    client = anthropic.Anthropic()
    stats = {"batches": 0, "saved": 0, "stale": 0, "failed": 0, "cost": 0.0, "errors": []}
    for row in con.execute("SELECT id FROM batches WHERE collected = 0 AND status = 'ended' "
                           "AND kind = 'transcribe'").fetchall():
        bid = row["id"]
        submitted = {r["page_id"]: r["rm_hash"] for r in
                     con.execute("SELECT page_id, rm_hash FROM batch_items WHERE batch_id=?", (bid,))}
        batch_cost = 0.0
        for res in client.messages.batches.results(bid):
            pid, kind, err = res.custom_id, res.result.type, None
            if kind == "succeeded":
                msg = res.result.message
                batch_cost += transcribe.cost_usd(config.CLAUDE_MODEL, msg.usage, batch=True)
                current = con.execute("SELECT rm_hash FROM pages WHERE id=?", (pid,)).fetchone()
                if current is None or current["rm_hash"] != submitted.get(pid):
                    stats["stale"] += 1  # page was edited/removed after submitting; next run picks it up
                else:
                    try:
                        transcribe.save_transcript(con, pid, submitted[pid], transcribe.parse_message(msg))
                        stats["saved"] += 1
                    except transcribe.Refused as e:
                        kind, err = "refused", str(e)
                    except Exception as e:
                        kind, err = "invalid", f"{type(e).__name__}: {e}"
            elif kind == "errored":
                err = f"{res.result.error.error.type}: {res.result.error.error.message}"
            if err or kind in ("expired", "canceled"):
                stats["failed"] += 1
                stats["errors"].append(f"{pid[:8]} {kind} {err or ''}".strip())
            con.execute("UPDATE batch_items SET result=?, error=? WHERE batch_id=? AND page_id=?",
                        (kind, err, bid, pid))
        con.execute("UPDATE batches SET collected=1, cost_usd=? WHERE id=?", (batch_cost, bid))
        con.commit()
        stats["batches"] += 1
        stats["cost"] += batch_cost
    return stats


def cancel_all(con) -> int:
    client = anthropic.Anthropic()
    n = 0
    for row in con.execute("SELECT id FROM batches WHERE collected = 0 AND status != 'ended'").fetchall():
        client.messages.batches.cancel(row["id"])
        n += 1
    return n
