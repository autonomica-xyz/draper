"""Typefully thread beat splitting — --- / N/ / N/M / four-newlines."""

from integrations.typefully_provider import TypefullyProvider


def _texts(content, content_type="", limit=280):
    return [p["text"] for p in TypefullyProvider._split_into_posts(content, content_type, limit)]


def test_nm_markers_with_thread_type():
    content = "1/3\nAlpha\n\n2/3\nBeta\n\n3/3\nGamma"
    assert _texts(content, "thread") == ["Alpha", "Beta", "Gamma"]


def test_bare_n_slash_splits_even_without_content_type():
    content = "1/\nHook about docs\n\n2/\nDocs drift\n\n3/\nFix it"
    assert _texts(content, "") == ["Hook about docs", "Docs drift", "Fix it"]
    assert _texts(content, "post") == ["Hook about docs", "Docs drift", "Fix it"]


def test_triple_dash_separators():
    content = "Hook about docs\n\n---\n\nDocs drift\n\n---\n\nFix it"
    assert _texts(content, "") == ["Hook about docs", "Docs drift", "Fix it"]


def test_mixed_dashes_and_indexes():
    content = "1/\nHook\n\n---\n\n2/\nBody beat\n\n---\n\n3/\nCTA"
    assert _texts(content, "thread") == ["Hook", "Body beat", "CTA"]


def test_four_newlines_typefully_native():
    content = "Beat one\n\n\n\nBeat two\n\n\n\nBeat three"
    assert _texts(content, "") == ["Beat one", "Beat two", "Beat three"]


def test_single_post_untouched():
    content = "Just one tweet under 280."
    assert _texts(content, "") == [content]
    assert _texts(content, "thread") == [content]


def test_long_beat_still_breaks_to_limit():
    beat = "word " * 100  # > 280
    content = f"1/\n{beat.strip()}\n\n2/\nShort"
    posts = _texts(content, "")
    assert len(posts) >= 2
    assert posts[-1] == "Short"
    assert all(len(p) <= 280 for p in posts)
