"""Render .rm pages (v6 format) to PNG via rmscene/rmc -> SVG -> cairosvg."""

import io
import logging
import re
from xml.sax.saxutils import escape

import cairosvg
import rmscene
from rmc.exporters import svg as rmc_svg
from rmc.exporters import writing_tools
from rmc.exporters.svg import tree_to_svg
from rmscene.scene_items import PenColor

from . import config

# rmc's palette lacks the generic highlight colour (id 9) used by newer firmware.
writing_tools.RM_PALETTE.setdefault(PenColor.HIGHLIGHT, (251, 247, 25))


def _draw_text_escaped(text, output):
    """Replacement for rmc's draw_text, which writes typed text into SVG unescaped (& < > break it)."""
    output.write('\t\t<g class="root-text" style="display:inline"><style>'
                 "text.heading{font:14pt serif}text.bold{font:8pt sans-serif bold}"
                 "text,text.plain{font:7pt sans-serif}</style>\n")
    y_offset = rmc_svg.TEXT_TOP_Y
    for p in rmc_svg.TextDocument.from_scene_item(text).contents:
        y_offset += rmc_svg.LINE_HEIGHTS.get(p.style.value, 70)
        if str(p):
            output.write(f'\t\t\t<text x="{rmc_svg.xx(text.pos_x)}" y="{rmc_svg.yy(text.pos_y + y_offset)}" '
                         f'class="{p.style.value.name.lower()}">{escape(str(p).strip())}</text>\n')
    output.write("\t\t</g>\n")


rmc_svg.draw_text = _draw_text_escaped

# Claude downsizes images beyond ~1568px on the long edge; no point rendering bigger.
MAX_EDGE = 1568

logging.getLogger("rmscene").setLevel(logging.ERROR)
logging.getLogger("rmc").setLevel(logging.ERROR)


def png_path(doc_uuid: str, page_id: str):
    return config.RENDER / doc_uuid / f"{page_id}.png"


def render_page(doc_uuid: str, page_id: str) -> bytes:
    rm_file = config.MIRROR / doc_uuid / f"{page_id}.rm"
    with rm_file.open("rb") as f:
        tree = rmscene.read_tree(f)
    buf = io.StringIO()
    tree_to_svg(tree, buf)
    svg = buf.getvalue()
    # rmc uses x == -1.0 as a "no previous point" sentinel; a real point at exactly -1.0
    # leaves a <polyline> unclosed. Close any polyline that is directly followed by another.
    svg = re.sub(r'(?<=\d) \t\t\t<polyline ', ' "/>\n\t\t\t<polyline ', svg)
    w =float(re.search(r'width="([\d.]+)"', svg).group(1))
    h = float(re.search(r'height="([\d.]+)"', svg).group(1))
    scale = MAX_EDGE / max(w, h)
    png = cairosvg.svg2png(
        bytestring=svg.encode(), background_color="white",
        output_width=round(w * scale), output_height=round(h * scale),
    )
    out = png_path(doc_uuid, page_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(png)
    return png


def render_pending(con, progress=None) -> tuple[int, list[str]]:
    """Render every page whose ink changed since the last render."""
    rows = con.execute(
        """SELECT p.id, p.doc_uuid, p.rm_hash FROM pages p JOIN documents d ON d.uuid=p.doc_uuid
           WHERE p.rm_hash IS NOT NULL AND (p.rendered_hash IS NULL OR p.rendered_hash != p.rm_hash)
             AND d.deleted=0"""
    ).fetchall()
    done, errors = 0, []
    for r in rows:
        try:
            render_page(r["doc_uuid"], r["id"])
            con.execute("UPDATE pages SET rendered_hash=? WHERE id=?", (r["rm_hash"], r["id"]))
            done += 1
        except Exception as e:  # malformed/unsupported page: report, keep going
            errors.append(f"{r['doc_uuid']}/{r['id']}: {type(e).__name__}: {e}")
        if progress:
            progress()
    con.commit()
    return done, errors
