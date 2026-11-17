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


def _ns_key(record: dict) -> tuple[str, str, str]:
    parts = str(record.get("entry_key") or "").split(":", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    subject = str(record["payload"].get("subject") or "")
    predicate = str(record["payload"].get("predicate") or "")
    return "", subject, predicate


def slot_convergence(db, work_id: str, protagonist: str, *, chapters: int = 0) -> dict:
    """Metric 1: fixed slots stay bounded; open-set namespaces are counted apart."""
    records = _canonical(db, work_id)
    char_slots: set[str] = set()
    ability_slots: set[str] = set()
    asset_slots: set[str] = set()
    rel_targets: set[str] = set()
    other_subjects: set[str] = set()
    for record in records:
        ns, subject, key = _ns_key(record)
        if ns == "char" and subject == protagonist:
            char_slots.add(key)
        elif ns == "ability" and subject == protagonist:
            ability_slots.add(key)
        elif ns == "asset" and subject == protagonist:
            asset_slots.add(key)
        elif ns == "rel" and subject == protagonist:
            rel_targets.add(key)
        elif ns:
            other_subjects.add(f"{ns}:{subject}")
    duplicates = archive.find_canonical_duplicates(db, work_id)
    # Abilities legitimately grow with the book, so the budget scales with
    # length instead of pretending a long book keeps twelve skills.
    ability_budget = [6, 12 + max(0, (chapters - 20) // 5)]
    return {
        "protagonist_char_slots": sorted(char_slots),
        "char_slot_count": len(char_slots),
        "char_slot_budget": DEFAULT_SLOT_BUDGET,
        "slot_converged": 0 < len(char_slots) <= DEFAULT_SLOT_BUDGET,
        "protagonist_abilities": len(ability_slots),
        "ability_budget": ability_budget,
        "abilities_within_budget": (
            ability_budget[0] <= len(ability_slots) <= ability_budget[1]
        ),
        "protagonist_assets": len(asset_slots),
        "protagonist_relations": len(rel_targets),
        "namespaced_subjects": len(other_subjects),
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


TRANSITION_ALIASES = {
    "open": "new",
    "new": "new",
    "progressing": "advanced",
    "advanced": "advanced",
    "blocked": "blocked",
    "resolved": "resolved",
}


def thread_turnover(db, work_id: str, *, chapters: int) -> dict:
    """Metric 3: threads must be reused across chapters, not invented per chapter."""
    rows = archive.list_story_records(
        db, work_id, category="thread", layer="evidence",
    )
    by_name: dict[str, list[dict]] = {}
    for row in rows:
        name = str(row["payload"].get("thread") or "").strip()
        if name:
            by_name.setdefault(name, []).append(row)
    reused = {name: len(items) for name, items in by_name.items() if len(items) > 1}
    transitions = {"new": 0, "advanced": 0, "blocked": 0, "resolved": 0, "other": 0}
    for items in by_name.values():
        for item in items:
            raw = str(item["payload"].get("transition") or "other").strip().lower()
            transitions[TRANSITION_ALIASES.get(raw, "other")] += 1
    total = len(by_name)
    upper = max(8, chapters)
    return {
        "threads": total,
        "reused_threads": len(reused),
        "reuse_rate": round(len(reused) / total, 3) if total else None,
        "resolved": transitions["resolved"],
        "transitions": transitions,
        "thread_budget": [2, upper],
        "within_budget": total <= upper,
    }


def run(db_path: Path, work: str, protagonist: str) -> dict:
    db = Database(db_path)
    db.initialize()
    archive.ensure_schema(db)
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
        "slot_convergence": slot_convergence(
            db, work_id, protagonist, chapters=len(chapters),
        ),
        "core_fact_survival": core_fact_survival(
            db, work_id, protagonist,
            seed_chapters=tuple(range(1, min(3, last) + 1)),
            checkpoints=tuple(sorted({5, 10, last} - {0})),
        ),
        "thread_turnover": thread_turnover(db, work_id, chapters=len(chapters)),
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
        "abilities_within_budget": report["slot_convergence"]["abilities_within_budget"],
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



