"""book_context 行為測試。只用暫存課程樹，不讀本機藏書。"""
from __future__ import annotations

from pathlib import Path

import pytest
from bs4 import BeautifulSoup

import book_context
import learn_audio
from book_context import BookContextError, get_section, get_toc


def _root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(book_context, "LEARNING", tmp_path)
    monkeypatch.setattr(learn_audio, "LEARNING", tmp_path)


def _write_chapter(root: Path, name: str, seq: int, role: str, body: str) -> None:
    folder = root / "book" / "chapters"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        f"---\nrole: {role}\nseq: {seq}\nsource: {name}\n---\n{body}\n",
        encoding="utf-8",
    )


def test_toc_keeps_only_body_chapters_in_seq_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    _write_chapter(tmp_path / "demo", "0002-b.md", 2, "body", "第二段正文")
    _write_chapter(tmp_path / "demo", "0001-a.md", 1, "body", "第一段正文")
    _write_chapter(tmp_path / "demo", "0099-nav.md", 99, "nav", "目錄不要")

    toc = get_toc("demo")

    assert toc["source"] == "book"
    assert [section["id"] for section in toc["sections"]] == ["0001-a", "0002-b"]


def test_book_section_is_nonempty_and_has_no_frontmatter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    _write_chapter(tmp_path / "demo", "0001-a.md", 1, "body", "正文在這裡")

    section = get_section("demo", "0001-a")

    assert section["content"].strip()
    assert not section["content"].lstrip().startswith("---")
    assert "role: body" not in section["content"]


def test_lesson_toc_uses_html_stems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    lessons = tmp_path / "slides" / "lessons"
    lessons.mkdir(parents=True)
    for name in ("0002-b.html", "0001-a.html"):
        (lessons / name).write_text(
            "<html><body><main><p>課文正文足夠長</p></main></body></html>",
            encoding="utf-8",
        )

    toc = get_toc("slides")

    assert toc["source"] == "lessons"
    assert [section["id"] for section in toc["sections"]] == ["0001-a", "0002-b"]


def test_lesson_section_does_not_leak_side_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    lessons = tmp_path / "video" / "lessons"
    lessons.mkdir(parents=True)
    html = (
        "<html><body><main><p>左欄書的句子</p>"
        "<div class='side'>右欄私人對照不該出現在家教回傳</div></main></body></html>"
    )
    (lessons / "0001-clip.html").write_text(html, encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    side_sample = max(el.get_text(strip=True) for el in soup.select(".side"))

    section = get_section("video", "0001-clip", 1)

    assert section["source"] == "lessons"
    assert side_sample not in section["content"]
    assert "左欄書的句子" in section["content"]


def test_existing_topic_without_material_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "empty-topic").mkdir()
    _root(monkeypatch, tmp_path)

    assert get_toc("empty-topic") == {
        "topic": "empty-topic",
        "source": "none",
        "sections": [],
    }


def test_missing_and_unsafe_topics_raise_safe_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)

    with pytest.raises(BookContextError, match="^topic not found$"):
        get_toc("__definitely-not-a-real-topic__")
    with pytest.raises(BookContextError, match="^topic not found$"):
        get_toc("../x")


def test_unknown_or_unsafe_section_id_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    _write_chapter(tmp_path / "demo", "0001-a.md", 1, "body", "正文")

    with pytest.raises(BookContextError, match="^section not found$"):
        get_section("demo", "__not-a-real-section__")
    with pytest.raises(BookContextError, match="^section not found$"):
        get_section("demo", "../chapter")


def test_part_out_of_range_is_rejected_for_short_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _root(monkeypatch, tmp_path)
    _write_chapter(tmp_path / "demo", "0001-a.md", 1, "body", "短正文")

    with pytest.raises(BookContextError, match="^part out of range$"):
        get_section("demo", "0001-a", 99)


def test_pagination_prefers_blank_lines_and_preserves_all_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chapter_dir = tmp_path / "topic" / "book" / "chapters"
    chapter_dir.mkdir(parents=True)
    (chapter_dir / "chapter.md").write_text(
        "---\nrole: body\nseq: 1\n---\nalpha beta\n\nsecond paragraph\n\nend",
        encoding="utf-8",
    )
    _root(monkeypatch, tmp_path)
    monkeypatch.setattr(book_context, "MAX_SECTION_CHARS", 12)

    first = get_section("topic", "chapter", 1)
    chunks = [
        get_section("topic", "chapter", index)["content"]
        for index in range(1, first["parts"] + 1)
    ]

    assert first["parts"] > 1
    assert all(len(chunk) <= 12 for chunk in chunks)
    assert "".join(chunks) == "alpha beta\n\nsecond paragraph\n\nend"
