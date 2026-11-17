"""Import a whole book and parse it chapter by chapter with resume support.

Two phases, both idempotent:

1. ``--import`` splits every source chapter into 2,000-3,500 character chunks
   (a 10,000 character "mega chapter" must never reach one LLM call) and keeps
   ``chapter_index`` strictly increasing.
2. Parsing skips chapters that already have an active ``chapter_memory``
   document, commits each wave, and prints progress, elapsed time, tokens and
   the failed chapter list so a crash never costs more than one wave.

Example:
    python scripts/kb_ingest_book.py --database kb.sqlite3 --work 斗罗大陆 \
        --source "D:\\文本\\斗罗大陆" --parse --max-chapters 500
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import kb_server  # noqa: E402
from fxi_novel.knowledge import archive  # noqa: E402

MAX_CHAPTER_CHARS = 4_500
CHUNK_MIN_CHARS = 2_000
CHUNK_MAX_CHARS = 3_500
MIN_TAIL_CHARS = 300
# Front-matter files that are not story chapters.
SKIP_TITLE_HINTS = ("简介", "目录", "版权", "作者的话")
CHAPTER_PATTERN = re.compile(
    r"^\s*(第[零一二三四五六七八九十百千万\d]+[章节回])\s*(.*)$", re.MULTILINE,
)
SUBPART_PATTERN = re.compile(r"[（(]\s*[上中下]\s*[)）]\s*$")


def read_book(source: Path) -> list[tuple[str, str]]:
    """Return ``(title, text)`` pairs from a directory or a single file."""
    if source.is_dir():
        files = sorted(
            (
                path for path in source.iterdir()
                if path.suffix in {".txt", ".md"}
                and not any(hint in path.stem for hint in SKIP_TITLE_HINTS)
            ),
            key=lambda path: path.name,
        )
        return [(path.stem, path.read_text(encoding="utf-8", errors="ignore"))
                for path in files]
    text = source.read_text(encoding="utf-8", errors="ignore")
    matches = list(CHAPTER_PATTERN.finditer(text))
    if len(matches) < 3:
        return [(source.stem, text)]
    chapters: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        title = f"{match.group(1)} {match.group(2).strip()}".strip()
        chapters.append((title, text[match.start(): end]))
    return chapters


def split_paragraphs(text: str) -> list[str]:
    parts = re.split(r"\n\s*\n", text)
    if len(parts) < 3:
        parts = [line for line in text.splitlines() if line.strip()]
    return [part.strip() for part in parts if part.strip()]


def split_oversized(title: str, text: str) -> list[tuple[str, str]]:
    """Split one source chapter into standard sized chapters.

    Prefers the author's own （上/中/下） markers, then paragraph boundaries.
    """
    if len(text) <= MAX_CHAPTER_CHARS:
        return [(title, text)]
    markers = [
        index for index, line in enumerate(text.splitlines())
        if SUBPART_PATTERN.search(line.strip())
    ]
    if len(markers) >= 2:
        lines = text.splitlines(keepends=True)
        starts = [0] + markers[1:]
        points = [sum(len(line) for line in lines[:start]) for start in starts]
        bounds = points + [len(text)]
        parts = [
            text[bounds[i]: bounds[i + 1]].strip()
            for i in range(len(bounds) - 1)
        ]
        if all(len(part) >= 800 for part in parts):
            return [
                (f"{title}（{label}）", part)
                for label, part in zip("上中下" * 3, parts)
            ]
    chunks: list[str] = []
    buffer: list[str] = []
    size = 0
    for paragraph in split_paragraphs(text):
        if size + len(paragraph) > CHUNK_MAX_CHARS and size >= CHUNK_MIN_CHARS:
            chunks.append("\n\n".join(buffer))
            buffer, size = [], 0
        if len(paragraph) > CHUNK_MAX_CHARS:
            for offset in range(0, len(paragraph), CHUNK_MAX_CHARS):
                piece = paragraph[offset: offset + CHUNK_MAX_CHARS]
                if buffer:
                    chunks.append("\n\n".join(buffer))
                    buffer, size = [], 0
                chunks.append(piece)
            continue
        buffer.append(paragraph)
        size += len(paragraph)
    if buffer:
        chunks.append("\n\n".join(buffer))
    chunks = _merge_short_chunks(chunks)
    if len(chunks) == 1:
        return [(title, chunks[0])]
    return [
        (f"{title}（{index}/{len(chunks)}）", chunk)
        for index, chunk in enumerate(chunks, start=1)
    ]


def _merge_short_chunks(chunks: list[str]) -> list[str]:
    """Fold fragments under MIN_TAIL_CHARS into a neighbour.

    A 10-character chunk is never a chapter: it appears when a single paragraph
    boundary lands right after a heading, and it wastes one LLM call.
    """
    merged = list(chunks)
    while len(merged) > 1:
        short = next(
            (index for index, chunk in enumerate(merged)
             if len(chunk) < MIN_TAIL_CHARS),
            None,
        )
        if short is None:
            break
        if short == 0:
            merged[1] = merged[0] + "\n\n" + merged[1]
            merged.pop(0)
        else:
            merged[short - 1] = merged[short - 1] + "\n\n" + merged[short]
            merged.pop(short)
    return merged


def pending_chapters(
    server: kb_server.KnowledgeServer, work_id: str,
    limit: int | None = None,
) -> list[dict]:
    """Chapters whose unified memory has not been written yet."""
    done: set[int] = set()
    with server.db.connection() as connection:
        rows = connection.execute(
            """
            SELECT scope_key FROM kb_document
            WHERE work_id=? AND kind='chapter_memory' AND status='active'
            """,
            (work_id,),
        ).fetchall()
    for row in rows:
        match = re.match(r"chapter:(\d+)$", str(row["scope_key"] or ""))
        if match:
            done.add(int(match.group(1)))
    with server.db.connection() as connection:
        sources = connection.execute(
            """
            SELECT m.source_id AS id, m.chapter_index AS chapter_index,
                   s.title AS title
            FROM kb_source_meta AS m
            JOIN source AS s ON s.id = m.source_id
            WHERE m.work_id=? AND m.chapter_index IS NOT NULL
            ORDER BY m.chapter_index
            """,
            (work_id,),
        ).fetchall()
    todo = [
        {"id": row["id"], "chapter_index": int(row["chapter_index"]),
         "title": row["title"]}
        for row in sources if int(row["chapter_index"]) not in done
    ]
    return todo[:limit] if limit else todo


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--import-only", action="store_true")
    parser.add_argument("--parse", action="store_true")
    parser.add_argument("--from-chapter", type=int, default=None)
    parser.add_argument("--max-chapters", type=int, default=None)
    parser.add_argument("--wave", type=int, default=6)
    parser.add_argument("--concurrency", type=int, default=6)
    args = parser.parse_args()

    server = kb_server.KnowledgeServer(args.database)
    try:
        row = server.resolve_work(args.work)
    except ValueError:
        server.create_work(args.work)
        row = server.resolve_work(args.work)
    work_id = row["id"]

    if args.source is not None:
        chapters: list[tuple[str, str]] = []
        for title, text in read_book(args.source):
            chapters.extend(split_oversized(title, text))
        existing = {
            int(item["chapter_index"])
            for item in archive.list_story_records(server.db, work_id)
            if item.get("chapter_index")
        }
        start = (max(existing) + 1) if existing else 1
        if args.from_chapter:
            start = args.from_chapter
        print(f"import: {len(chapters)} chunks detected, first chapter_index={start}")
        oversized = [title for title, text in chapters if len(text) > MAX_CHAPTER_CHARS]
        if oversized:
            print(f"warning: {len(oversized)} chunks still exceed {MAX_CHAPTER_CHARS} chars")
        imported = 0
        for offset, (title, text) in enumerate(chapters):
            index = start + offset
            server.add_source(args.work, title, text, chapter_index=index)
            imported += 1
            if imported % 50 == 0:
                print(f"  imported {imported}/{len(chapters)} (up to ch{index})")
        print(f"import done: {imported} chapters, last chapter_index={start + imported - 1}")
        if args.import_only:
            return 0

    if not args.parse:
        return 0

    server.memory_concurrency = args.concurrency
    todo = pending_chapters(server, work_id, args.max_chapters)
    if not todo:
        print("parse: nothing pending")
        return 0
    print(f"parse: {len(todo)} chapters pending, wave={args.wave}")
    started = time.perf_counter()
    total_tokens = 0
    failed: list[dict] = []
    for offset in range(0, len(todo), args.wave):
        wave = todo[offset: offset + args.wave]
        ids = [item["id"] for item in wave]
        result = asyncio.run(server._run_chapter_memory(server.knowledge, row, ids))
        chapters = result.get("chapters") or []
        tokens = sum(
            int((item.get("usage") or {}).get("completion_tokens") or 0)
            for item in chapters
        )
        total_tokens += tokens
        failed.extend(result.get("failed_chapters") or [])
        elapsed = time.perf_counter() - started
        done = offset + len(wave)
        print(
            f"wave {done // args.wave:>3} ch{wave[0]['chapter_index']}-"
            f"{wave[-1]['chapter_index']} status={result.get('status')} "
            f"done={done}/{len(todo)} elapsed={elapsed:.0f}s "
            f"tokens={total_tokens} failed={len(failed)}",
            flush=True,
        )
        if (done // args.wave) % 5 == 0:
            with server.db.connection() as connection:
                connection.execute("PRAGMA wal_checkpoint(FULL)")
    print(json.dumps({
        "status": "completed" if not failed else "partial",
        "chapters": len(todo),
        "elapsed": round(time.perf_counter() - started, 1),
        "tokens": total_tokens,
        "failed_chapters": failed,
    }, ensure_ascii=False))
    return 0 if not failed else 1


if __name__ == "__main__":
    if not os.environ.get("PYTHONIOENCODING"):
        os.environ["PYTHONIOENCODING"] = "utf-8"
    raise SystemExit(main())


