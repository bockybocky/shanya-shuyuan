"""Resolve table-of-contents and section text for learning-vault topics."""
from __future__ import annotations

import os
import re
from pathlib import Path

from learn_audio import _extract_teaching_text, _safe

LEARNING = Path(os.environ.get("SHUYUAN_ROOT", "learning"))
MAX_SECTION_CHARS = 24_000


class BookContextError(Exception):
    """An API-safe error that never exposes absolute filesystem paths."""


def _chapter_data(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    closing = next(
        (i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None
    )
    if closing is None:
        return {}, text
    fields: dict[str, str] = {}
    # ponytail: Intentionally parse only flat ``key: value`` scalars; upgrade to
    # a YAML parser if nested frontmatter is ever introduced.
    for line in lines[1:closing]:
        scalar = line.rstrip("\r\n")
        if ": " in scalar:
            key, value = scalar.split(": ", 1)
            fields[key.strip()] = value.strip()
    return fields, "".join(lines[closing + 1 :])


def _integer(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _heading(body: str) -> str | None:
    for line in body.splitlines():
        match = re.match(r"^#+\s*(.*)$", line)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return None


def _discover(topic: str) -> tuple[str, list[dict]]:
    if not _safe(topic):
        raise BookContextError("topic not found")
    topic_dir = LEARNING / topic
    if not topic_dir.is_dir():
        raise BookContextError("topic not found")

    chapter_paths = sorted(
        (topic_dir / "book" / "chapters").glob("*.md"), key=lambda path: path.name
    )
    if chapter_paths:
        records: list[dict] = []
        for path in chapter_paths:
            try:
                fields, body = _chapter_data(path)
            except OSError:
                raise BookContextError("unable to read topic") from None
            if fields.get("role") != "body":
                continue
            seq = _integer(fields.get("seq"))
            chars = _integer(fields.get("chars"))
            records.append({
                "id": path.stem,
                "title": fields.get("source") or _heading(body) or path.stem,
                "chars": chars if chars is not None else len(body),
                "_path": path,
                "_body": body,
                "_seq": seq,
            })
        records.sort(key=lambda record: (
            record["_seq"] is None,
            record["_seq"] if record["_seq"] is not None else 0,
            record["_path"].name,
        ))
        return "book", records

    lesson_paths = sorted(
        (topic_dir / "lessons").glob("*.html"), key=lambda path: path.name
    )
    if lesson_paths:
        records = []
        for path in lesson_paths:
            try:
                # Privacy gate: TOC character counts also use sanitized text.
                content = _extract_teaching_text(topic, path.name).strip()
            except Exception:  # noqa: BLE001 - skip only the malformed lesson
                continue
            records.append({
                "id": path.stem,
                "title": path.stem.replace("-", " ").replace("_", " "),
                "chars": len(content),
                "_path": path,
            })
        return "lessons", records
    return "none", []


def get_toc(topic: str) -> dict:
    source, records = _discover(topic)
    return {
        "topic": topic,
        "source": source,
        "sections": [
            {"id": item["id"], "title": item["title"], "chars": item["chars"]}
            for item in records
        ],
    }


def _paginate(content: str) -> list[str]:
    if len(content) <= MAX_SECTION_CHARS:
        return [content]
    chunks: list[str] = []
    remaining = content
    blank_line = re.compile(r"\r?\n[ \t]*\r?\n")
    while len(remaining) > MAX_SECTION_CHARS:
        boundary = None
        for match in blank_line.finditer(remaining, 0, MAX_SECTION_CHARS + 1):
            if match.end() <= MAX_SECTION_CHARS:
                boundary = match.end()
        cut = boundary if boundary is not None else MAX_SECTION_CHARS
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    chunks.append(remaining)
    return chunks


def get_section(topic: str, section_id: str, part: int = 1) -> dict:
    source, records = _discover(topic)
    if source == "none" or not _safe(section_id):
        raise BookContextError("section not found")
    record = next((item for item in records if item["id"] == section_id), None)
    if record is None:
        raise BookContextError("section not found")

    if source == "book":
        content = record["_body"]
    else:
        try:
            # Privacy gate: lessons content is never read or returned as raw HTML.
            content = _extract_teaching_text(topic, record["_path"].name)
        except Exception:  # noqa: BLE001 - return only a path-free API error
            raise BookContextError("unable to read section") from None

    chunks = _paginate(content)
    if part < 1 or part > len(chunks):
        raise BookContextError("part out of range")
    return {
        "topic": topic,
        "source": source,
        "id": record["id"],
        "title": record["title"],
        "part": part,
        "parts": len(chunks),
        "content": chunks[part - 1],
    }
