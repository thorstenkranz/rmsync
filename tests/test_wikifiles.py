from rmsync import config, wikifiles


def page(path, title, kind, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(wikifiles.dump({"title": title, "kind": kind}, body), encoding="utf-8")


def note(root, nid, section):
    p = root / wikifiles.F["sources"] / "Notebook" / f"{nid}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(wikifiles.dump({"title": "n", "id": nid, "section": section}, "# n"), encoding="utf-8")


def test_check(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIKI_DIR", tmp_path)
    F = wikifiles.F
    note(tmp_path, "aaaa1111", "main")
    note(tmp_path, "bbbb2222", "private")
    page(tmp_path / F["person"] / "jane.md", "Jane", "person",
         "# Jane\n\nWorks on [[atlas|Atlas]] [^aaaa1111].\n\n[^aaaa1111]: [[aaaa1111|Notebook, p. 1]]")
    page(tmp_path / F["topic"] / "atlas.md", "Atlas", "topic",
         "# Atlas\n\nWith [[jane]] and [[nobody]] [^bbbb2222] [^cccc3333].\n\n"
         "[^bbbb2222]: [[bbbb2222|Notebook, p. 2]]")
    page(tmp_path / F["private"] / F["topic"] / "secret.md", "Secret", "topic",
         "# Secret\n\nSee [[jane]] [^bbbb2222].\n\n[^bbbb2222]: [[bbbb2222|Notebook, p. 2]]")
    errors, warnings = wikifiles.check()
    text = "\n".join(errors)
    assert "broken link [[nobody]]" in text
    assert "links the private note bbbb2222" in text           # main page citing a private note
    assert "[^cccc3333] has no definition" in text
    assert not any("jane.md" in e or "secret.md" in e for e in errors)  # private may link main
    assert len(errors) == 3


def test_index_lists_sections_separately(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WIKI_DIR", tmp_path)
    F = wikifiles.F
    page(tmp_path / F["person"] / "jane.md", "Jane", "person", "# Jane")
    page(tmp_path / F["private"] / F["topic"] / "secret.md", "Secret", "topic", "# Secret")
    wikifiles.build_index()
    main = (tmp_path / "index.md").read_text()
    assert "[[jane|Jane]]" in main and "secret" not in main
    assert "[[secret|Secret]]" in (tmp_path / F["private"] / "index.md").read_text()
