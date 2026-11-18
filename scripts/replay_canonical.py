"""Replay a parsed work's canonical table from its own change log.

No chapter re-parsing: every write the parser made is replayed through the
*current* rules (plus the work's semantic alignment table), so a rule or
alignment change can be applied to an existing library without spending a
single token on chapter extraction.

Usage:
    python scripts/replay_canonical.py --database kb.sqlite3 --work 斗罗大陆 \
        [--align] [--align-only] [--dry-run] [--from-chapter N] [--no-backup]

``--align`` runs the per-book semantic pass (one or two batched LLM calls) and
caches the result in ``kb_semantic_map``; later replays reuse it for free.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import kb_server  # noqa: E402
from fxi_novel.knowledge import archive, archive_extraction, semantic  # noqa: E402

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


def collect_deltas(
    db, work_id: str, from_chapter: int | None,
) -> tuple[dict[int, list[dict]], int]:
    """Rebuild one ``deltas`` list per chapter from the change log."""
    by_chapter: dict[int, list[dict]] = defaultdict(list)
    seen: set[tuple] = set()
    skipped_legacy = 0
    with db.connection() as connection:
        rows = connection.execute(
            """
            SELECT chapter_index, entry_key, op, module, after_json
            FROM kb_archive_change
            WHERE work_id=? AND after_json IS NOT NULL
              AND COALESCE(info_type, '') NOT LIKE '%|replay'
            ORDER BY chapter_index, rowid
            """,
            (work_id,),
        ).fetchall()
    for row in rows:
        entry_key = str(row["entry_key"] or "")
        parts = entry_key.split(":", 2)
        chapter = int(row["chapter_index"] or 0)
        if not chapter:
            continue
        if from_chapter is not None and chapter < from_chapter:
            continue
        if str(row["op"] or "") in {"archive", "delete"}:
            continue
        payload = json.loads(row["after_json"] or "{}")
        if len(parts) == 3 and parts[0] in NAMESPACES:
            ns, subject, key = parts
        else:
            # Legacy row with no namespaced key: bridge it deterministically.
            subject = str(payload.get("subject") or (parts[1] if len(parts) > 2 else ""))
            key = str(payload.get("predicate") or (parts[2] if len(parts) > 2 else ""))
            ns = str(payload.get("ns") or "") or (
                semantic.guess_namespace(row["module"], key, payload.get("value")) or ""
            )
            if not (ns and subject and key):
                skipped_legacy += 1
                continue
        predicate = str(payload.get("predicate") or key)
        value = str(payload.get("value") or "")
        if payload.get("members"):
            value = "、".join(payload["members"])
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
    return by_chapter, skipped_legacy


def backup_database(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = path.with_name(f"{path.stem}_backup_{stamp}.sqlite3")
    shutil.copy2(path, target)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--from-chapter", type=int, default=None)
    parser.add_argument("--align", action="store_true")
    parser.add_argument("--align-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    server = kb_server.KnowledgeServer(args.database)
    row = server.resolve_work(args.work)
    work_id = row["id"]

    backup = None
    if not args.dry_run and not args.no_backup:
        backup = backup_database(args.database)
        print(f"backup: {backup}")
    before_rows = archive.list_story_records(server.db, work_id, layer="canonical")
    before_active = [item for item in before_rows if item.get("status") == "active"]

    align_report = None
    if args.align or args.align_only:
        started = time.perf_counter()
        align_report = semantic.run_alignment(
            server.db, work_id,
            base_url=os.environ.get("FXI_KB_LLM_BASE_URL"),
            api_key=os.environ.get("FXI_KB_LLM_API_KEY"),
            model=os.environ.get("FXI_KB_LLM_MODEL"),
            force=True,
        )
        align_report["elapsed"] = round(time.perf_counter() - started, 1)
        print("align: " + json.dumps(align_report, ensure_ascii=False))
    if args.align_only:
        server.db.close()
        return 0

    by_chapter, skipped_legacy = collect_deltas(
        server.db, work_id, args.from_chapter,
    )
    chapters = sorted(by_chapter)
    total_deltas = sum(len(items) for items in by_chapter.values())
    print(
        f"replay: {len(chapters)} chapters, {total_deltas} deltas, "
        f"legacy skipped={skipped_legacy}, canonical before={len(before_active)}"
    )
    if args.dry_run:
        server.db.close()
        return 0

    with server.db.transaction() as connection:
        connection.execute(
            "DELETE FROM kb_story_record WHERE work_id=? AND layer='canonical'",
            (work_id,),
        )

    semantic_map = archive.load_semantic_map(server.db, work_id)
    known = {
        entity["canonical_name"] for entity in archive.list_entities(server.db, work_id)
    }
    skipped = 0
    for chapter in chapters:
        rows, _warnings = archive_extraction.normalize_unified_rows(
            {"deltas": by_chapter[chapter]},
            known_entities=known, semantic_map=semantic_map,
        )
        skipped += len(by_chapter[chapter]) - len(rows)
        changes = []
        for item in rows:
            key = archive_extraction.unified_entry_key(item)
            value = (
                archive_extraction.clean_cog_content(item["val"])
                if item["ns"] == "cog" else item["val"]
            )
            payload = {
                "subject": item["sub"], "predicate": item["key"],
                "value": value, "evidence": item["ev"], "ns": item["ns"],
            }
            if item["ns"] == "thread":
                payload.update(archive_extraction._parse_thread_value(item["val"]))
                payload["status"] = item["op"]
            if item["ns"] == "cog":
                payload["type"] = archive_extraction._parse_cog_type(item["val"])
            if item.get("related_keys"):
                payload["related_keys"] = list(item["related_keys"])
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
                "value": value,
                "evidence": item["ev"],
                "payload": payload,
                "_unified": item,
            })
        if changes:
            archive.apply_canonical_rows(
                server.db, work_id, chapter, changes, origin="replay",
            )
    with server.db.transaction() as connection:
        connection.execute(
            """
            UPDATE kb_story_record
            SET module = COALESCE(json_extract(payload_json, '$.ns'), module)
            WHERE work_id=? AND layer='canonical' AND module IS NULL
            """,
            (work_id,),
        )
    fold_report = archive.fold_mentioned_children(server.db, work_id)
    fold_report["related_links"] = archive.attach_related_keys(server.db, work_id)
    after = [
        item for item in archive.list_story_records(
            server.db, work_id, layer="canonical",
        )
        if item.get("status") == "active"
    ]
    by_module: dict[str, int] = defaultdict(int)
    for item in after:
        by_module[str(item.get("module") or "<null>")] += 1
    summary = {
        "work_id": work_id,
        "work": row["title"],
        "chapters": len(chapters),
        "deltas": total_deltas,
        "normalisation_skipped": skipped,
        "legacy_skipped": skipped_legacy,
        "canonical_before": len(before_active),
        "canonical_after": len(after),
        "fold": fold_report,
        "modules": dict(sorted(by_module.items())),
        "backup": str(backup) if backup else None,
    }
    print("replay done: " + json.dumps(summary, ensure_ascii=False))
    if args.report:
        args.report.write_text(
            json.dumps(
                {"summary": summary, "align": align_report}, ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    server.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



