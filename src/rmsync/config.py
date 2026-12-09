"""Settings.

Run rmsync from your notes project folder. It reads:
  .env          secrets (ANTHROPIC_API_KEY, OPENAI_API_KEY)
  rmsync.toml   everything else (optional; see README for all keys)
Any setting can also be given as environment variable RMSYNC_<KEY> (e.g. RMSYNC_OWNER), which wins.
"""

import os
import tomllib
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(os.getenv("RMSYNC_HOME", Path.cwd()))
load_dotenv(ROOT / ".env")

_toml_path = ROOT / "rmsync.toml"
_toml = tomllib.loads(_toml_path.read_text(encoding="utf-8")) if _toml_path.exists() else {}


def setting(key: str, default=None):
    """Env var RMSYNC_<KEY> > rmsync.toml (flat keys, or "section.key") > default."""
    env = os.getenv("RMSYNC_" + key.upper().replace(".", "_"))
    if env is not None:
        return env
    node = _toml
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def setting_list(key: str, default=()) -> list[str]:
    v = setting(key, list(default))
    if isinstance(v, str):  # from env: comma-separated
        v = v.split(",")
    return [x.strip() for x in v if x and x.strip()]


MODEL_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}


def _model(key: str, default: str) -> str:
    v = setting(key, default)
    return MODEL_ALIASES.get(v.lower(), v)


DATA = Path(setting("data", ROOT / "data"))
MIRROR = DATA / "mirror"  # raw copy of the tablet's xochitl folder
RENDER = DATA / "render"  # rendered page PNGs
DB_PATH = DATA / "rmsync.db"

TABLET_HOST = setting("host", "reMarkable")
TABLET_USER = setting("user", "root")
TABLET_DIR = "/home/root/.local/share/remarkable/xochitl/"

CLAUDE_MODEL = _model("claude_model", "opus")  # transcription
ASK_MODEL = _model("ask_model", "haiku")        # answering questions (cheap; -m opus for hard ones)
WIKI_MODEL = _model("wiki.model", "opus")       # writing wiki pages via the API (`rmsync wiki build`)
EMBED_MODEL = setting("embed_model", "text-embedding-3-small")

# Free text about you and your notes, given to Claude for transcription and the wiki,
# e.g. "I write in German and English, often mixed. I lead a data science team."
NOTES_CONTEXT = setting("notes_context", "")
OWNER = setting("owner")  # your name as it appears in the notes; never gets a person page

# Wiki
WIKI_LANGUAGE = setting("wiki.language", "en")  # "en" or "de" (labels/slugs); pages are written in it
# notebook folders whose pages form a separate "private" wiki section (never mixed into the main one)
PRIVATE_PREFIXES = setting_list("wiki.private_notebooks")
# subjects that must not get a topic page (described in words; given to Claude and matched against titles)
WIKI_EXCLUDE_TOPICS = setting_list("wiki.exclude_topics")
# folder of the Markdown wiki (see wikifiles.py); relative paths are relative to the notes project folder
_wiki_dir = Path(setting("wiki.dir", "wiki"))
WIKI_DIR = _wiki_dir if _wiki_dir.is_absolute() else ROOT / _wiki_dir
# page dates set by hand, where the inferred one is wrong: {note id (first 8 hex of the page id): "YYYY-MM-DD"}
DATE_OVERRIDES = {str(k): str(v) for k, v in (setting("wiki.date_overrides", {}) or {}).items()}
