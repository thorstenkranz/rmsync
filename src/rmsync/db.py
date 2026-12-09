"""SQLite storage. One file holds everything so the PHP site can later read it directly."""

import sqlite3

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    uuid          TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    path          TEXT NOT NULL,          -- folder path incl. name, e.g. "Work/Meetings"
    type          TEXT NOT NULL,          -- notebook | pdf | epub | folder
    parent        TEXT,
    last_modified INTEGER,                -- ms since epoch, from tablet metadata
    trashed       INTEGER NOT NULL DEFAULT 0,
    deleted       INTEGER NOT NULL DEFAULT 0  -- gone from tablet
);

CREATE TABLE IF NOT EXISTS pages (
    id            TEXT PRIMARY KEY,       -- page uuid from .content
    doc_uuid      TEXT NOT NULL REFERENCES documents(uuid),
    idx           INTEGER NOT NULL,       -- 0-based position in document
    rm_hash       TEXT,                   -- sha256 of the .rm file (NULL = no ink)
    rendered_hash TEXT,                   -- rm_hash the PNG was rendered from
    transcribed_hash TEXT,                -- rm_hash the transcript was made from
    title         TEXT,
    summary       TEXT,
    markdown      TEXT,                   -- full searchable text of the page
    transcript_json TEXT,                 -- structured Claude output
    transcribed_at TEXT
);
CREATE INDEX IF NOT EXISTS pages_doc ON pages(doc_uuid, idx);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    page_id UNINDEXED, doc_path, title, markdown,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS batches (
    id          TEXT PRIMARY KEY,         -- Anthropic message batch id
    created_at  TEXT NOT NULL,
    status      TEXT NOT NULL,            -- in_progress | canceling | ended
    collected   INTEGER NOT NULL DEFAULT 0,  -- results written to pages
    n_requests  INTEGER NOT NULL,
    cost_usd    REAL
);

CREATE TABLE IF NOT EXISTS batch_items (
    batch_id  TEXT NOT NULL REFERENCES batches(id),
    page_id   TEXT NOT NULL,              -- = custom_id
    rm_hash   TEXT NOT NULL,              -- ink version that was submitted
    result    TEXT,                       -- succeeded | errored | expired | canceled | refused | invalid
    error     TEXT,
    PRIMARY KEY (batch_id, page_id)
);

CREATE TABLE IF NOT EXISTS wiki_entities (    -- catalogue: who/what gets a wiki page
    slug        TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,                -- person | topic | timeline
    section     TEXT NOT NULL,                -- main | private
    title       TEXT NOT NULL,
    description TEXT,
    aliases     TEXT NOT NULL DEFAULT '[]',   -- JSON: name variants / tags / notebook names
    notebooks   TEXT NOT NULL DEFAULT '[]'    -- JSON: notebook paths that belong to a topic
);

CREATE TABLE IF NOT EXISTS wiki_pages (
    slug         TEXT PRIMARY KEY REFERENCES wiki_entities(slug),
    markdown     TEXT NOT NULL,               -- body with [[slug]] links and [n] citations
    sources      TEXT NOT NULL,               -- JSON list of note page ids; [n] = sources[n-1]
    sources_hash TEXT NOT NULL,               -- changes when a source page's transcript changes
    model        TEXT,
    cost_usd     REAL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS embeddings (
    page_id   TEXT PRIMARY KEY REFERENCES pages(id),
    src_hash  TEXT NOT NULL,              -- transcribed_hash the vector was built from
    model     TEXT NOT NULL,
    dim       INTEGER NOT NULL,
    vector    BLOB NOT NULL               -- little-endian float32, L2-normalised
);
"""


def connect() -> sqlite3.Connection:
    config.DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.DB_PATH, timeout=30)  # wait for concurrent writers (e.g. batch collector)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode = WAL")  # readers don't block the writer
    except sqlite3.OperationalError:
        pass  # another process holds a lock right now; WAL is persistent once set
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    # migrations for databases created by earlier versions
    cols = {r["name"] for r in con.execute("PRAGMA table_info(batches)")}
    if "kind" not in cols:
        con.execute("ALTER TABLE batches ADD COLUMN kind TEXT NOT NULL DEFAULT 'transcribe'")
        con.commit()
    return con


def update_fts(con: sqlite3.Connection, page_id: str) -> None:
    con.execute("DELETE FROM pages_fts WHERE page_id = ?", (page_id,))
    con.execute(
        """INSERT INTO pages_fts (page_id, doc_path, title, markdown)
           SELECT p.id, d.path, coalesce(p.title, ''), coalesce(p.markdown, '')
           FROM pages p JOIN documents d ON d.uuid = p.doc_uuid WHERE p.id = ?""",
        (page_id,),
    )
