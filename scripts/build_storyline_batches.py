"""Generate storyline_network batches for a range of the reference canon.

Each batch runs two LLM passes (draft + correction against the next three
chapters) and is cached as a kb_document, so re-running is free.

Usage:
    python scripts/build_storyline_batches.py --database kb.sqlite3 --work 斗罗大陆 \
        --from-chapter 1 --to-chapter 60 --batch-size 10
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import kb_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--from-chapter", type=int, default=1)
    parser.add_argument("--to-chapter", type=int, default=60)
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    server = kb_server.KnowledgeServer(args.database)
    work = server.resolve_work(args.work)
    results = []
    started = time.perf_counter()
    for start in range(
        args.from_chapter, args.to_chapter + 1, args.batch_size,
    ):
        end = min(start + args.batch_size - 1, args.to_chapter)
        batch_started = time.perf_counter()
        try:
            report = server.storyline_network_for_range(
                work["title"], start, end,
            )
        except Exception as exc:  # noqa: BLE001 - keep going, report failures
            results.append({
                "range": [start, end], "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            })
            print(f"batch {start}-{end} FAILED: {type(exc).__name__}: {exc}", flush=True)
            continue
        elapsed = round(time.perf_counter() - batch_started, 1)
        item = {
            "range": [start, end],
            "ok": bool(report.get("available")),
            "cached": report.get("cached"),
            "round": report.get("round"),
            "chars": report.get("chars"),
            "issues": report.get("issues"),
            "elapsed": elapsed,
        }
        results.append(item)
        print(f"batch {start}-{end} " + json.dumps(item, ensure_ascii=False), flush=True)
    summary = {
        "work": work["title"],
        "batches": len(results),
        "ok": sum(1 for item in results if item.get("ok")),
        "chars_total": sum(int(item.get("chars") or 0) for item in results),
        "elapsed_total": round(time.perf_counter() - started, 1),
        "results": results,
    }
    print("done: " + json.dumps(
        {key: value for key, value in summary.items() if key != "results"},
        ensure_ascii=False,
    ))
    if args.report:
        args.report.write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8",
        )
    server.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
