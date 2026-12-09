from rmsync import config, wikifiles, wikiview

from test_wikifiles import page


def test_render_links_citations_and_backlinks():
    body = ("# Jane\n\nWorks on [[atlas|Atlas]] [^aaaa1111] with [[nobody|Bob]] [^bbbb2222] [^aaaa1111].\n\n"
            "[^aaaa1111]: [[aaaa1111|Notebook, p. 1]] · 2024-05-02\n"
            "[^bbbb2222]: [[bbbb2222|Notebook, p. 2]]\n")
    md = wikiview.render(body, {"atlas", "jane"}, [("atlas", "Atlas [beta]")])
    assert "[Atlas](wiki:atlas)" in md
    assert "with Bob " in md                                   # unknown page → plain text
    assert md.count("[\\[1\\]](note:aaaa1111)") == 2          # same note keeps its number
    assert "[\\[2\\]](note:bbbb2222)" in md
    assert "1. [Notebook, p. 1](note:aaaa1111) · 2024-05-02" in md
    assert "2. [Notebook, p. 2](note:bbbb2222)" in md
    assert "[^" not in md                                      # footnote definitions replaced
    assert "[Atlas \\[beta\\]](wiki:atlas)" in md              # backlink, brackets escaped


def test_pages_and_backlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIKI_DIR", tmp_path)
    F = wikifiles.F
    page(tmp_path / F["person"] / "jane.md", "Jane", "person", "# Jane\n\nSee [[atlas]].")
    page(tmp_path / F["topic"] / "atlas.md", "Atlas", "topic", "# Atlas\n\nSelf [[atlas]], [[jane|J]].")
    page(tmp_path / F["private"] / F["topic"] / "secret.md", "Secret", "topic", "# Secret\n\n[[atlas]]")
    pages = wikiview.pages()
    assert pages["secret"].section == "private" and pages["jane"].kind == "person"
    links = wikiview.backlinks(pages)
    assert links["atlas"] == ["jane", "secret"]                # no self-link
    assert links["jane"] == ["atlas"]
