"""Health checks for a parsed work: convergence, core-fact survival, thread turnover.

These are the objective invariants that decide whether a run is self-converging
or just being patched chapter by chapter. They read an existing database, so
they cost no model calls.

Usage:
    python scripts/verify_health.py --database data/kb.sqlite3 --work 斗罗大陆
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fxi_novel.knowledge import archive  # noqa: E402
from fxi_novel.storage.database import Database  # noqa: E402

DEFAULT_SLOT_BUDGET = 8


def _canonical(db, work_id: str) -> list[dict]:
    return archive.list_story_records(db, work_id, layer="canonical", status="active")


def slot_convergence(db, work_id: str, protagonist: str) -> dict:
    """Metric 1: a fixed slot schema collapses a character to a bounded key set."""
    records = _canonical(db, work_id)
    predicates = sorted({
        str(record["payload"].get("predicate") or "")
        for record in records
        if str(record["payload"].get("subject") or "") == protagonist
    } - {""})
    per_subject: dict[str, set[str]] = {}
    for record in records:
        subject = str(record["payload"].get("subject") or "")
        predicate = str(record["payload"].get("predicate") or "")
        if subject and predicate:
            per_subject.setdefault(subject, set()).add(predicate)
    duplicates = archive.find_canonical_duplicates(db, work_id)
    return {
        "protagonist_slots": predicates,
        "protagonist_slot_count": len(predicates),
        "slot_budget": DEFAULT_SLOT_BUDGET,
        "slot_converged": len(predicates) <= DEFAULT_SLOT_BUDGET,
        "subjects": len(per_subject),
        "avg_slots_per_subject": round(
            sum(len(value) for value in per_subject.values()) / len(per_subject), 2,
        ) if per_subject else 0.0,
        "duplicate_groups": len(duplicates),
        "total_canonical": len(records),
    }


def core_fact_survival(
    db, work_id: str, protagonist: str, *, seed_chapters: tuple[int, ...],
    checkpoints: tuple[int, ...],
) -> dict:
    """Metric 2: facts written in the opening chapters must not be overwritten."""
    seed_keys = {
        record["entry_key"]
        for record in _canonical(db, work_id)
        if record["chapter_index"] in seed_chapters
    }
    survival = {}
    for checkpoint in checkpoints:
        state = {
            item["entry_key"]
            for item in archive._canonical_entries_from_changes(db, work_id, checkpoint)
        }
        kept = seed_keys & state
        survival[checkpoint] = {
            "present": len(kept),
            "seed_total": len(seed_keys),
            "rate": round(len(kept) / len(seed_keys), 3) if seed_keys else None,
        }
    rates = [item["rate"] for item in survival.values() if item["rate"] is not None]
    return {
        "seed_chapters": list(seed_chapters),
        "seed_keys": len(seed_keys),
        "survival": survival,
        "min_rate": min(rates) if rates else None,
        "all_survived": bool(rates) and min(rates) >= 1.0,
    }


def thread_turnover(db, work_id: str) -> dict:
    """Metric 3: threads must be reused across chapters, not invented per chapter."""
    rows = archive.list_story_records(db, work_id, category="thread")
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        name = str(row["payload"].get("thread") or "").strip()
        if name:
            by_name.setdefault(name, []).append(row)
    reused = {
        name: len(items) for name, items in by_name.items() if len(items) > 1
    }
    transitions = {"new": 0, "advanced": 0, "blocked": 0, "resolved": 0, "other": 0}
    for items in by_name.values():
        for item in items:
            transition = str(item["payload"].get("transition") or "other")
            transitions[transition if transition in transitions else "other"] += 1
    total = len(by_name)
    return {
        "threads": total,
        "reused_threads": len(reused),
        "reuse_rate": round(len(reused) / total, 3) if total else None,
        "resolved": transitions["resolved"],
        "transitions": transitions,
        "thread_budget": [8, 20],
        "within_budget": 8 <= total <= 20 if total else False,
    }


def run(db_path: Path, work: str, protagonist: str) -> dict:
    db = Database(db_path)
    db.initialize()
    archive.ensure_schema(db)
    profile = None
    with db.connection() as connection:
        row = connection.execute(
            "SELECT id, title FROM knowledge_project WHERE title=?", (work,),
        ).fetchone()
    if row is None:
        raise SystemExit(f"work not found: {work}")
    work_id = row["id"]
    chapters = sorted({
        record["chapter_index"]
        for record in _canonical(db, work_id)
        if record["chapter_index"]
    })
    last = chapters[-1] if chapters else 0
    report = {
        "work": work,
        "chapters_covered": [chapters[0], last] if chapters else [],
        "slot_convergence": slot_convergence(db, work_id, protagonist),
        "core_fact_survival": core_fact_survival(
            db, work_id, protagonist,
            seed_chapters=tuple(range(1, min(3, last) + 1)),
            checkpoints=tuple(sorted({5, 10, last} - {0})),
        ),
        "thread_turnover": thread_turnover(db, work_id),
    }
    db.close()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--work", required=True)
    parser.add_argument("--protagonist", default="唐三")
    args = parser.parse_args()
    report = run(args.database, args.work, args.protagonist)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    checks = {
        "slot_converged": report["slot_convergence"]["slot_converged"],
        "core_facts_survived": report["core_fact_survival"]["all_survived"],
        "threads_within_budget": report["thread_turnover"]["within_budget"],
        "threads_reused": (report["thread_turnover"]["reuse_rate"] or 0) >= 0.4,
        "no_duplicate_groups": report["slot_convergence"]["duplicate_groups"] == 0,
    }
    print("\n=== verdict ===")
    for name, passed in checks.items():
        print(f"{'PASS' if passed else 'FAIL'}  {name}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
