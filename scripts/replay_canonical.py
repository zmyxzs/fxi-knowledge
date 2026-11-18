"""Replay a parsed work's canonical table from its own change log.

No model calls: every write the parser made is replayed through the *current*
normalisation rules, so a rule change can be applied to an existing library.

Usage:
    python scripts/replay_canonical.py --database kb.sqlite3 --work 斗罗大陆 \
        [--dry-run] [--from-chapter N] [--keep-evidence]

The change log (``kb_archive_change``) is the source of truth: it holds one row
per canonical write with the chapter that produced it. Evidence rows (scenes,
chapter memories) are left untouched.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import kb_server  # noqa: E402
from fxi_novel.knowledge import archive, archive_extraction  # noqa: E402

NAMESPACES = {"char", "ability", "asset", "rel", "cog", "thread", "rule", "map"}


def _thread_value(payload: dict) -> str:
    parts = []
    if payload.get("status"):
        parts.append(f"status:{payload['status']}")
    if payload.get("who"):
        parts.append(f"who:{payload['who']}")
    if payload.get("summary"):
        parts.append(f"summary:{payload['summary']}")
    return ";".join(parts) or str(payload.get("value") or "")


def collect_deltas(db, work_id: str, from_chapter: int | None) -> dict[int, list[dict]]:
    """Rebuild one ``deltas`` list per chapter from the change log."""
    by_chapter: dict[int, list[dict]] = defaultdict(list)
    seen: set[tuple] = set()
    with db.connection() as connection:
        rows = connection.execute(
            """
            SELECT chapter_index, entry_key, op, module, after_json
            FROM kb_archive_change
            WHERE work_id=? AND after_json IS NOT NULL
            ORDER BY chapter_index, rowid
            """,
            (work_id,),
        ).fetchall()
    for row in rows:
        entry_key = str(row["entry_key"] or "")
        parts = entry_key.split(":", 2)
        if len(parts) != 3 or parts[0] not in NAMESPACES:
            continue
        chapter = int(row["chapter_index"] or 0)
        if not chapter:
            continue
        if from_chapter is not None and chapter < from_chapter:
            continue
        if str(row["op"] or "") in {"archive", "delete"}:
            continue
        payload = json.loads(row["after_json"] or "{}")
        ns, subject, key = parts
        if ns == "char":
            predicate = str(payload.get("predicate") or key)
            value = str(payload.get("value") or "")
            if payload.get("members"):
                value = "、".join(payload["members"])
        else:
            predicate = str(payload.get("predicate") or key)
            value = str(payload.get("value") or "")
        if ns == "thread":
            value = _thread_value(payload)
            op = str(payload.get("status") or "open")
        else:
            op = "set"
        if not subject or not predicate or not value:
            continue
        fingerprint = (chapter, ns, subject, predicate, value)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        by_chapter[chapter].append({
            "ns": ns, "sub": subject, "key": predicate, "op": op,
            "val": value, "ev": str(payload.get("evidence") or ""),
        })
    return by_chapter


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--from-chapter", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    server = kb_server.KnowledgeServer(args.database)
    row = server.resolve_work(args.work)
    work_id = row["id"]
    before = archive.list_story_records(server.db, work_id, layer="canonical")
    by_chapter = collect_deltas(server.db, work_id, args.from_chapter)
    chapters = sorted(by_chapter)
    total_deltas = sum(len(items) for items in by_chapter.values())
    print(
        f"replay: {len(chapters)} chapters, {total_deltas} deltas, "
        f"canonical before={len(before)}"
    )
    if args.dry_run:
        return 0

    with server.db.transaction() as connection:
        connection.execute(
            "DELETE FROM kb_story_record WHERE work_id=? AND layer='canonical'",
            (work_id,),
        )

    known = {entity["canonical_name"] for entity in archive.list_entities(server.db, work_id)}
    skipped = 0
    for chapter in chapters:
        rows, warnings = archive_extraction.normalize_unified_rows(
            {"deltas": by_chapter[chapter]}, known_entities=known,
        )
        skipped += len(by_chapter[chapter]) - len(rows)
        changes = []
        for item in rows:
            key = archive_extraction.unified_entry_key(item)
            payload = {
                "subject": item["sub"], "predicate": item["key"],
                "value": archive_extraction.clean_cog_content(item["val"])
                if item["ns"] == "cog" else item["val"],
                "evidence": item["ev"], "ns": item["ns"],
            }
            if item["ns"] == "thread":
                payload.update(archive_extraction._parse_thread_value(item["val"]))
                payload["status"] = item["op"]
            if item["ns"] == "cog":
                payload["type"] = archive_extraction._parse_cog_type(item["val"])
            changes.append({
                "entry_key": key,
                "subject": item["sub"],
                "predicate": item["key"],
                "category": archive_extraction.UNIFIED_CATEGORY_BY_NS.get(
                    item["ns"], "fact",
                ),
                "module": item["ns"],
                "info_type": "dynamic" if item["ns"] in {
                    "char", "ability", "asset", "rel",
                } else "rule",
                "op": "upsert",
                "value": payload["value"],
                "evidence": item["ev"],
                "payload": payload,
                "_unified": item,
            })
        if changes:
            archive.apply_canonical_rows(
                server.db, work_id, chapter, changes, origin="replay",
            )
    # Backfill the module column for anything the replay did not touch.
    with server.db.transaction() as connection:
        connection.execute(
            """
            UPDATE kb_story_record
            SET module = COALESCE(json_extract(payload_json, '$.ns'), module)
            WHERE work_id=? AND layer='canonical' AND module IS NULL
            """,
            (work_id,),
        )
    after = archive.list_story_records(server.db, work_id, layer="canonical")
    print(f"replay done: canonical after={len(after)}, normalisation skipped={skipped}")
    server.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
