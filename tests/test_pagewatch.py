from jarvis import pagewatch

PAGE = """<html><head><title>Drops</title><script>var x = "not text";</script>
<script type="application/ld+json">{"@type":"Product","name":"Air Jordan 1 \\"Velvet\\"","offers":{"price":"180"}}</script>
</head><body><nav><a href="/launch">Upcoming</a></nav>
<div class="card"><a href="/t/am90">Air Max 90 Triple White</a><span>3 min ago</span></div>
<p>Free shipping over 100</p></body></html>"""


def test_a_page_becomes_text_lines_links_and_product_names():
    items = pagewatch.items_of(PAGE, "https://shop.example/launch")
    assert "Air Max 90 Triple White → https://shop.example/t/am90" in items
    assert 'Air Jordan 1 "Velvet"' in items           # from the page's data, not its text
    assert "Free shipping over 100" in items
    assert not any("not text" in x for x in items)    # code is not text
    assert "3 min ago" not in items                   # times change on every look


def _watch(tmp_path, monkeypatch, pages, answer):
    monkeypatch.setattr(pagewatch, "FILE", tmp_path / "pw.json")
    monkeypatch.setattr(pagewatch, "_ensure_loop", lambda: None)
    monkeypatch.setattr(pagewatch, "_loaded", True)
    monkeypatch.setattr(pagewatch, "_watches", {})
    reads = iter(pages)
    monkeypatch.setattr(pagewatch, "read", lambda url: next(reads))
    asked = []
    monkeypatch.setattr(pagewatch.quickai, "ask", lambda prompt, max_tokens=300: asked.append(prompt) or answer)
    return asked


def test_only_what_is_new_after_the_first_look_is_judged(tmp_path, monkeypatch):
    asked = _watch(tmp_path, monkeypatch, [["Old shoe", "Banner"], ["Old shoe", "Banner"],
                                           ["Old shoe", "Banner", "AJ1 x Travis Scott → https://s.example/aj1"]],
                   "Travis Scott AJ1 is out!\nhttps://s.example/aj1")
    text = pagewatch.add("s.example/drops", "a Travis Scott drop", every_minutes=1)
    assert "every 2 minutes" in text   # never more often than that
    w = next(iter(pagewatch._watches.values()))
    assert w["url"] == "https://s.example/drops"
    assert pagewatch.check(w) is None and not asked        # nothing new: no AI asked
    assert pagewatch.check(w) == ("Travis Scott AJ1 is out!", "https://s.example/aj1")
    assert "AJ1 x Travis Scott" in asked[0] and "Old shoe" not in asked[0]


def test_the_ai_saying_none_means_no_news(tmp_path, monkeypatch):
    _watch(tmp_path, monkeypatch, [["a"], ["a", "Sock sale"]], "NONE")
    pagewatch.add("https://s.example", "new sneakers")
    assert pagewatch.check(next(iter(pagewatch._watches.values()))) is None


def test_without_an_ai_every_word_has_to_be_in_one_new_line(tmp_path, monkeypatch):
    _watch(tmp_path, monkeypatch, [["a"], ["a", "Samba OG black → https://s.example/samba", "Samba socks"]], None)
    assert pagewatch.judge("Adidas Samba black", "https://s.example", ["Samba socks"]) is None
    pagewatch.add("https://s.example", "samba black")
    assert pagewatch.check(next(iter(pagewatch._watches.values()))) == \
        ("New on s.example: Samba OG black", "https://s.example/samba")


def test_watches_are_saved_listed_and_stopped(tmp_path, monkeypatch):
    _watch(tmp_path, monkeypatch, [["a"], ["b"]], None)
    pagewatch.add("https://www.nike.com/launch", "Travis Scott")
    pagewatch.add("https://sizeer.bg/", "Samba")
    assert (tmp_path / "pw.json").exists()
    assert "nike.com: Travis Scott" in pagewatch.listing()
    assert pagewatch.cancel("nike") == "Stopped watching 1 page."
    assert pagewatch.count() == 1
    assert pagewatch.cancel("all") == "Stopped watching 1 page."
    assert pagewatch.listing() == "No pages are being watched."


def test_a_bad_address_is_refused():
    assert "address" in pagewatch.add("my favourite shop", "shoes")
