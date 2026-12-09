"""Pull the tablet's notes folder and index documents/pages into SQLite."""

import hashlib
import json
import subprocess
from dataclasses import dataclass, field

from . import config


class TabletUnreachable(RuntimeError):
    pass


def pull() -> str:
    """rsync tablet -> local mirror. Read-only on the tablet side."""
    config.MIRROR.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rsync", "-az", "--delete", "--itemize-changes",
        "-e", "ssh -o BatchMode=yes -o ConnectTimeout=8",
        f"{config.TABLET_USER}@{config.TABLET_HOST}:{config.TABLET_DIR}",
        f"{config.MIRROR}/",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise TabletUnreachable(
            f"rsync failed ({res.returncode}): {res.stderr.strip()}\n"
            "Is the tablet awake and on WiFi? After a firmware update you may need "
            "to run `rm-ssh-over-wlan on` again via USB."
        )
    return res.stdout


@dataclass
class Doc:
    uuid: str
    name: str
    type: str
    parent: str | None
    last_modified: int
    pages: list[str] = field(default_factory=list)  # page ids in order
    path: str = ""
    trashed: bool = False


def _load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _page_ids(content: dict) -> list[str]:
    cp = content.get("cPages")
    if cp:
        pages = [p for p in cp.get("pages", []) if not p.get("deleted")]
        pages.sort(key=lambda p: p.get("idx", {}).get("value", ""))
        return [p["id"] for p in pages]
    return list(content.get("pages") or [])  # older format


def scan_mirror() -> dict[str, Doc]:
    docs: dict[str, Doc] = {}
    for meta_file in config.MIRROR.glob("*.metadata"):
        uuid = meta_file.stem
        meta = _load_json(meta_file)
        if not meta or meta.get("deleted"):
            continue
        content = _load_json(config.MIRROR / f"{uuid}.content")
        is_folder = meta.get("type") == "CollectionType"
        docs[uuid] = Doc(
            uuid=uuid,
            name=meta.get("visibleName", "?"),
            type="folder" if is_folder else content.get("fileType") or "notebook",
            parent=meta.get("parent") or None,
            last_modified=int(meta.get("lastModified") or 0),
            pages=[] if is_folder else _page_ids(content),
        )
    for d in docs.values():
        parts, cur, seen = [], d, set()
        while cur and cur.uuid not in seen:
            seen.add(cur.uuid)
            parts.append(cur.name)
            if cur.parent == "trash":
                d.trashed = True
            cur = docs.get(cur.parent) if cur.parent else None
        d.path = "/".join(reversed(parts))
    return docs


def file_hash(path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def index(con) -> dict:
    """Upsert documents and pages; returns counts of what changed."""
    docs = scan_mirror()
    stats = {"documents": 0, "pages": 0, "changed_pages": 0, "removed_docs": 0}
    for d in docs.values():
        con.execute(
            """INSERT INTO documents (uuid, name, path, type, parent, last_modified, trashed, deleted)
               VALUES (?,?,?,?,?,?,?,0)
               ON CONFLICT(uuid) DO UPDATE SET name=excluded.name, path=excluded.path,
                 type=excluded.type, parent=excluded.parent, last_modified=excluded.last_modified,
                 trashed=excluded.trashed, deleted=0""",
            (d.uuid, d.name, d.path, d.type, d.parent, d.last_modified, int(d.trashed)),
        )
        stats["documents"] += 1
        for idx, pid in enumerate(d.pages):
            h = file_hash(config.MIRROR / d.uuid / f"{pid}.rm")
            row = con.execute("SELECT rm_hash FROM pages WHERE id=?", (pid,)).fetchone()
            if row is None or row["rm_hash"] != h:
                stats["changed_pages"] += 1
            con.execute(
                """INSERT INTO pages (id, doc_uuid, idx, rm_hash) VALUES (?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET doc_uuid=excluded.doc_uuid,
                     idx=excluded.idx, rm_hash=excluded.rm_hash""",
                (pid, d.uuid, idx, h),
            )
            stats["pages"] += 1
        # pages removed from this document
        if d.pages:
            q = ",".join("?" * len(d.pages))
            con.execute(f"DELETE FROM pages_fts WHERE page_id IN (SELECT id FROM pages WHERE doc_uuid=? AND id NOT IN ({q}))", (d.uuid, *d.pages))
            con.execute(f"DELETE FROM embeddings WHERE page_id IN (SELECT id FROM pages WHERE doc_uuid=? AND id NOT IN ({q}))", (d.uuid, *d.pages))
            con.execute(f"DELETE FROM pages WHERE doc_uuid=? AND id NOT IN ({q})", (d.uuid, *d.pages))
    gone = [r["uuid"] for r in con.execute("SELECT uuid FROM documents WHERE deleted=0") if r["uuid"] not in docs]
    for uuid in gone:
        con.execute("UPDATE documents SET deleted=1 WHERE uuid=?", (uuid,))
        stats["removed_docs"] += 1
    con.commit()
    return stats
