"""UI-independent sync pipeline steps, reporting progress through a log callback."""

import os
import subprocess
from pathlib import Path

from . import batch, render, search, sync, transcribe


def full_sync(con, log, pull: bool = True) -> None:
    """pull → index → render → collect finished batches → embed."""
    if pull:
        log("Pulling from tablet…")
        changes = sync.pull()
        log(f"Pulled {sum(1 for l in changes.splitlines() if l.startswith('>f'))} changed file(s).")
    s = sync.index(con)
    log(f"Indexed {s['documents']} documents, {s['changed_pages']} new/changed page(s).")
    done, errors = render.render_pending(con)
    if done or errors:
        log(f"Rendered {done} page(s)" + (f", {len(errors)} failed." if errors else "."))
    if con.execute("SELECT count(*) FROM batches WHERE collected = 0").fetchone()[0]:
        batch.refresh(con)
        st = batch.collect(con)
        if st["batches"]:
            log(f"Collected {st['saved']} transcript(s) from batches (${st['cost']:.2f}).")
        else:
            log("Batches still running.")
    if os.getenv("OPENAI_API_KEY"):
        n = search.embed_pending(con)
        if n:
            log(f"Embedded {n} page(s).")
    left = len(transcribe.pending(con))
    log(f"Done. {left} page(s) waiting for transcription." if left else "Done. Everything is transcribed.")


def stats(con) -> dict:
    r = con.execute(
        """SELECT count(p.rm_hash) AS ink, sum(p.transcribed_hash = p.rm_hash) AS done
           FROM pages p JOIN documents d ON d.uuid = p.doc_uuid WHERE d.deleted = 0 AND d.trashed = 0""").fetchone()
    open_batches = con.execute("SELECT count(*) FROM batches WHERE collected = 0").fetchone()[0]
    return {"ink": r["ink"] or 0, "done": r["done"] or 0, "open_batches": open_batches,
            "pending": len(transcribe.pending(con))}


def open_file(path: Path) -> None:
    """Open a file in the desktop's default viewer (Windows viewer when running under WSL)."""
    if "microsoft" in Path("/proc/version").read_text().lower():
        win = subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True).stdout.strip()
        subprocess.Popen(["explorer.exe", win], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
