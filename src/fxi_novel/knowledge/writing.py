"""Writing and plot-planning views over the knowledge base.

Four consumers, all hard-locked to ``chapter_index <= at_chapter`` so a planner
can never see the future:

* :func:`plan_pack`     — a ten-chapter outline brief (4,000–6,500 chars)
* :func:`query`         — on-demand retrieval router for tool calling
* :func:`fanfic_horizon`— canon state at a fork plus the interceptable future
* :func:`scene_pack`    — a per-chapter performance brief (1,500–2,500 chars)

Everything is built from canonical rows (with ``sub_items`` / ``related_keys``
expanded), evidence rows (scenes, cognition, relations, threads) and the
storyline network. No chapter text is re-read and nothing is written.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from . import archive

PLAN_PACK_MIN_CHARS = 4_000
PLAN_PACK_MAX_CHARS = 6_500
SCENE_PACK_MIN_CHARS = 1_500
SCENE_PACK_MAX_CHARS = 2_500
SCENE_PACK_BUDGET = 2_400
COG_WINDOW = 25
INFORMATION_GAP_LIMIT = 18
ACTIVE_THREAD_LIMIT = 12
RULE_LIMIT = 10
MAP_LIMIT = 4
BENCHMARK_CHAPTER_LIMIT = 12
EVENT_LIMIT = 8
SCENE_ABILITY_LIMIT = 5
SCENE_ASSET_LIMIT = 4
SCENE_RELATION_LIMIT = 8
SCENE_COG_LIMIT = 8


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _entries(
    db: Any, work_id: str, at_chapter: int | None,
) -> list[dict]:
    """Canonical rows as of a chapter, two-layer aware, newest first.

    For an author work bound to a reference canon the base is the parent cut at
    ``fork_at_chapter`` and the author's own rows overlay it by ``entry_key``.
    """
    rows = archive.layered_canonical_rows(db, work_id, at_chapter)
    rows.sort(key=lambda row: int(row.get("chapter_index") or 0), reverse=True)
    return rows


def _split(rows: Iterable[dict]) -> dict[str, list[dict]]:
    buckets: dict[str, list[dict]] = {}
    for row in rows:
        payload = row.get("payload") or {}
        ns = str(payload.get("ns") or row.get("module") or "")
        buckets.setdefault(ns, []).append(row)
    return buckets


def _name_of(row: dict) -> str:
    payload = row.get("payload") or {}
    return str(payload.get("predicate") or row.get("entry_key") or "").split(":")[-1]


def _subject_of(row: dict) -> str:
    payload = row.get("payload") or {}
    subject = str(payload.get("subject") or "")
    if subject:
        return subject
    parts = str(row.get("entry_key") or "").split(":", 2)
    return parts[1] if len(parts) > 1 else ""


def _value_of(row: dict) -> str:
    return str((row.get("payload") or {}).get("value") or "")


def _sub_items_of(row: dict) -> list[dict]:
    payload = row.get("payload") or {}
    items = payload.get("sub_items") or {}
    return [
        {"name": name, "value": _clip(detail.get("val"), 60), "chapter": detail.get("chapter")}
        for name, detail in items.items()
    ]


def _char_slot(rows: list[dict], name: str) -> dict[str, str]:
    slots: dict[str, str] = {}
    for row in rows:
        if _subject_of(row) != name:
            continue
        for field in ("identity", "status", "realm_power", "location", "voiceprint"):
            if _name_of(row) == field:
                slots[field] = _value_of(row)
    slots.setdefault("status", archive.STATUS_HEALTHY)
    return slots


def _ability_lines(rows: list[dict], name: str) -> list[str]:
    lines: list[str] = []
    for row in rows:
        if _subject_of(row) != name:
            continue
        key = _name_of(row)
        value = _clip(_value_of(row), 70)
        line = f"{key}：{value}"
        children = _sub_items_of(row)
        if children:
            line += "（子项：" + "；".join(
                f"{child['name']}" for child in children
            ) + "）"
        lines.append(line)
    return lines


def _asset_lines(rows: list[dict], name: str) -> list[str]:
    return [
        f"{_name_of(row)}：{_clip(_value_of(row), 60)}"
        for row in rows
        if _subject_of(row) == name
    ]


def _chapter_of(item: dict) -> int:
    """Evidence rows carry ``chapter``, canonical rows carry ``chapter_index``."""
    return int(item.get("chapter_index") or item.get("chapter") or 0)


def _thread_items(db: Any, work_id: str, at_chapter: int) -> list[dict]:
    items = archive.list_thread_records(
        db, work_id, max_chapter=at_chapter, limit=400,
    )
    open_items = [
        item for item in items
        if str(item.get("status") or item.get("transition") or "").lower()
        not in {"resolved", "closed"}
    ]
    open_items.sort(key=_chapter_of, reverse=True)
    return open_items


def _cog_items(
    db: Any, work_id: str, at_chapter: int, names: Iterable[str],
) -> list[dict]:
    wanted = {name for name in names if name}
    items = archive.list_cognition_records(
        db, work_id, max_chapter=at_chapter, limit=400,
    )
    picked = [
        item for item in items
        if str(item.get("holder") or "") in wanted
        and at_chapter - _chapter_of(item) <= COG_WINDOW
    ]
    picked.sort(key=_chapter_of, reverse=True)
    return picked


def _relation_items(
    db: Any, work_id: str, names: Iterable[str],
) -> list[dict]:
    wanted = {name for name in names if name}
    items = archive.list_relation_records(db, work_id, limit=400)
    return [
        item for item in items
        if str(item.get("from_name") or item.get("from") or "") in wanted
        or str(item.get("to_name") or item.get("to") or "") in wanted
    ]


def _rules_and_maps(
    db: Any, work_id: str, at_chapter: int, seed_rows: list[dict],
) -> dict:
    """Second hop: rules and places reachable from the given rows."""
    buckets = _split(_entries(db, work_id, at_chapter))
    rules = {_name_of(row): row for row in buckets.get("rule", [])}
    maps = {_name_of(row): row for row in buckets.get("map", [])}
    matched_rules: dict[str, dict] = {}
    matched_maps: dict[str, dict] = {}
    for row in seed_rows:
        payload = row.get("payload") or {}
        related = list(payload.get("related_keys") or [])
        text = " ".join([
            str(payload.get("value") or ""),
            " ".join(_sub_items_of(row) and [
                child["name"] for child in _sub_items_of(row)
            ] or []),
        ])
        for key in related:
            parts = str(key).split(":", 2)
            if len(parts) != 3:
                continue
            ns, subject, name = parts
            if ns == "rule" and name in rules:
                matched_rules[name] = rules[name]
            elif ns == "map" and name in maps:
                matched_maps[name] = maps[name]
        for name, rule_row in rules.items():
            if len(name) >= 2 and name in text:
                matched_rules[name] = rule_row
        for name, map_row in maps.items():
            if len(name) >= 2 and name in text:
                matched_maps[name] = map_row
    return {
        "rules": list(matched_rules.values())[:RULE_LIMIT],
        "maps": list(matched_maps.values())[:MAP_LIMIT],
    }


def _benchmark_rhythm(
    db: Any, benchmark_work_id: str, chapter_range: list[int],
) -> dict | None:
    """Beat sheet of a reference book, names masked to placeholders."""
    documents = archive.list_documents(
        db, benchmark_work_id, kind="storyline_network",
    )
    if not documents:
        return None
    network = sorted(
        documents, key=lambda doc: int(doc.get("version") or 0),
    )[-1]
    start, end = int(chapter_range[0]), int(chapter_range[1])
    beats: list[dict] = []
    for chapter in range(start, end + 1):
        for scene in archive.list_scene_records(
            db, benchmark_work_id, chapter_index=chapter, limit=8,
        ):
            beats.append({
                "chapter": chapter,
                "name": scene.get("name"),
                "tag": scene.get("tag"),
                "turn": f"{_clip(scene.get('cause'), 60)} → {_clip(scene.get('outcome'), 60)}",
            })
            if len(beats) >= BENCHMARK_CHAPTER_LIMIT * 3:
                break
    return {
        "work": benchmark_work_id,
        "range": [start, end],
        "storyline_network": _clip(network.get("content_markdown"), 1_600),
        "beats": beats[: BENCHMARK_CHAPTER_LIMIT * 2],
        "masked": True,
        "mask_rule": "对标书人名一律替换为 [主角]/[角色A]/[反派B]，避免风格串味",
    }


def plan_pack(
    db: Any, work_id: str, *,
    at_chapter: int,
    plan_window: int = 10,
    focus_entities: Iterable[str] | None = None,
    benchmark_work_id: str | None = None,
    benchmark_range: list[int] | None = None,
) -> dict:
    """Ten-chapter planning brief, sized for one prompt block."""
    rows = _entries(db, work_id, at_chapter)
    buckets = _split(rows)
    focus = [str(name).strip() for name in (focus_entities or []) if str(name).strip()]
    people = list(dict.fromkeys(focus))
    boundary = []
    for name in people:
        boundary.append({
            "entity": name,
            "char": _char_slot(rows, name),
            "ability": _ability_lines(buckets.get("ability", []), name),
            "asset": _asset_lines(buckets.get("asset", []), name),
        })
    threads = [
        {
            "key": item.get("thread") or item.get("name") or item.get("key"),
            "status": item.get("transition") or item.get("status"),
            "last_chapter": _chapter_of(item),
            "who": item.get("who") or item.get("audience"),
            "summary": _clip(
                item.get("next_condition") or item.get("summary"), 90,
            ),
        }
        for item in _thread_items(db, work_id, at_chapter)[:ACTIVE_THREAD_LIMIT]
    ]
    cognition = [
        {
            "holder": item.get("holder"),
            "topic": item.get("topic") or item.get("key")
            or _clip(item.get("content"), 14),
            "type": item.get("type"),
            "content": _clip(item.get("content"), 90),
            "chapter": _chapter_of(item),
        }
        for item in _cog_items(db, work_id, at_chapter, people)[:INFORMATION_GAP_LIMIT]
    ]
    relations = [
        {
            "from": item.get("from") or item.get("from_name"),
            "to": item.get("to") or item.get("to_name"),
            "type": item.get("relation") or item.get("relation_type"),
            "attitude": _clip(item.get("value") or item.get("summary"), 70),
            "chapter": _chapter_of(item),
        }
        for item in _relation_items(db, work_id, people)[:INFORMATION_GAP_LIMIT]
    ]
    seeds = [
        row for row in buckets.get("ability", []) + buckets.get("asset", [])
        if _subject_of(row) in people
    ]
    linked = _rules_and_maps(db, work_id, at_chapter, seeds)
    pack = {
        "work": work_id,
        "at_chapter": at_chapter,
        "plan_window": plan_window,
        "window_range": [at_chapter + 1, at_chapter + plan_window],
        "capability_boundary_lock": boundary,
        "active_threads": threads,
        "information_gaps": {"cognition": cognition, "relations": relations},
        "linked_rules_and_maps": {
            "rules": [
                f"{_name_of(row)}：{_clip(_value_of(row), 80)}"
                for row in linked["rules"]
            ],
            "maps": [
                f"{_name_of(row)}：{_clip(_value_of(row), 80)}"
                for row in linked["maps"]
            ],
        },
        "benchmark_rhythm": (
            _benchmark_rhythm(db, benchmark_work_id, benchmark_range)
            if benchmark_work_id and benchmark_range else None
        ),
    }
    return _fit(pack, PLAN_PACK_MAX_CHARS, PLAN_PACK_MIN_CHARS)


def _fit(pack: dict, max_chars: int, min_chars: int = 0) -> dict:
    """Trim the fat until the JSON payload fits the prompt budget."""
    import json

    def size(payload: dict) -> int:
        return len(json.dumps(payload, ensure_ascii=False))

    # Leave slack for the metadata keys that are added after trimming.
    limit = max_chars - 80
    shrink_order = [
        ("information_gaps", "cognition"),
        ("information_gaps", "relations"),
        ("active_threads", None),
        ("capability_boundary_lock", None),
        ("linked_rules_and_maps", "rules"),
        ("benchmark_rhythm", "beats"),
    ]
    for outer, inner in shrink_order:
        while size(pack) > limit:
            container = pack.get(outer)
            if not container:
                break
            if inner is None:
                target = container
            elif isinstance(container, dict):
                target = container.get(inner)
            else:
                break
            if isinstance(target, list) and len(target) > 1:
                target.pop()
            else:
                break
    # A late-book protagonist can carry dozens of abilities and items; when the
    # list-level trims are exhausted, thin each person's panel instead.
    while size(pack) > limit:
        trimmed = False
        for person in pack.get("capability_boundary_lock") or []:
            for field in ("asset", "ability"):
                if len(person.get(field) or []) > 4:
                    person[field].pop()
                    trimmed = True
                    break
            if trimmed:
                break
        if not trimmed:
            break
    pack["chars"] = size(pack)
    pack["within_budget"] = size({**pack, "within_budget": True}) <= max_chars
    if min_chars and size(pack) < min_chars:
        pack["under_target"] = True
    return pack


def query(
    db: Any, work_id: str, *,
    at_chapter: int,
    intent: str,
    targets: Iterable[str] | None = None,
    query_text: str = "",
    expand_related: bool = True,
) -> dict:
    """Retrieval router; every branch is capped at ``at_chapter``."""
    rows = _entries(db, work_id, at_chapter)
    buckets = _split(rows)
    names = [str(name).strip() for name in (targets or []) if str(name).strip()]
    intent = str(intent or "").strip()
    result: dict[str, Any] = {
        "intent": intent, "work": work_id, "at_chapter": at_chapter,
        "targets": names,
    }
    if intent == "character_dossier":
        dossiers = []
        for name in names:
            dossiers.append({
                "name": name,
                "char": _char_slot(rows, name),
                "abilities": _ability_lines(buckets.get("ability", []), name),
                "assets": _asset_lines(buckets.get("asset", []), name),
                "relations": [
                    {
                        "from": item.get("from_name"), "to": item.get("to_name"),
                        "value": _clip(item.get("value") or item.get("summary"), 70),
                    }
                    for item in _relation_items(db, work_id, [name])[:10]
                ],
                "recent_events": [
                    {
                        "chapter": scene.get("chapter"),
                        "name": scene.get("name"),
                        "tag": scene.get("tag"),
                        "outcome": _clip(scene.get("outcome"), 80),
                    }
                    for scene in archive.list_scene_records(
                        db, work_id, max_chapter=at_chapter, participant=name, limit=5,
                    )
                ],
            })
        result["dossiers"] = dossiers
        return result

    if intent == "conflict_fuel":
        rel_items = _relation_items(db, work_id, names)
        hostile = [
            item for item in rel_items
            if any(
                hint in str(item.get("value") or "") + str(item.get("relation_type") or "")
                for hint in ("敌", "仇", "忌", "对立", "威胁", "竞争", "警惕", "不满")
            )
        ]
        cog_items = _cog_items(db, work_id, at_chapter, names)
        blind_spots = [
            item for item in cog_items
            if str(item.get("type") or "") in {"false_belief", "unknown", "misjudge"}
        ]
        thread_items = [
            item for item in _thread_items(db, work_id, at_chapter)
            if any(name and name in str(item.get("who") or "") for name in names)
        ]
        result.update({
            "hostile_relations": [
                {
                    "from": item.get("from_name"), "to": item.get("to_name"),
                    "value": _clip(item.get("value") or item.get("summary"), 80),
                }
                for item in hostile[:12]
            ],
            "blind_spots": [
                {
                    "holder": item.get("holder"),
                    "topic": item.get("topic") or item.get("key"),
                    "content": _clip(item.get("content"), 90),
                }
                for item in blind_spots[:12]
            ],
            "shared_threads": [
                {
                    "key": item.get("name") or item.get("key"),
                    "who": item.get("who"),
                    "status": item.get("status"),
                }
                for item in thread_items[:10]
            ],
        })
        return result

    if intent == "item_lineage":
        heritage = []
        for name in names:
            for row in buckets.get("ability", []) + buckets.get("asset", []):
                if _name_of(row) != name and _subject_of(row) not in names:
                    continue
                payload = row.get("payload") or {}
                entry = {
                    "entry_key": row.get("entry_key"),
                    "value": _clip(_value_of(row), 120),
                    "sub_items": _sub_items_of(row),
                    "last_application": payload.get("last_application"),
                    "applications": (payload.get("applications") or [])[-3:],
                    "related_keys": payload.get("related_keys") or [],
                }
                if expand_related:
                    # Both directions: what this row points at, and who points
                    # back at it (a hammer naming the technique it needs).
                    entry["related"] = _expand_related(
                        db, rows,
                        [str(entry["entry_key"]), *entry["related_keys"]],
                    )
                heritage.append(entry)
        result["lineage"] = heritage
        return result

    if intent == "lore_check":
        keyword = str(query_text or "").strip() or (names[0] if names else "")
        lore = []
        for ns in ("rule", "map"):
            for row in buckets.get(ns, []):
                text = _value_of(row) + _name_of(row)
                if keyword and keyword not in text:
                    continue
                lore.append({
                    "module": ns, "name": _name_of(row),
                    "value": _clip(_value_of(row), 120),
                    "chapter": row.get("chapter_index"),
                })
        result["keyword"] = keyword
        result["lore"] = lore[:12]
        result["evidence"] = [
            {"chapter": scene.get("chapter"), "name": scene.get("name"),
             "evidence": _clip(scene.get("evidence"), 80)}
            for scene in archive.list_scene_records(
                db, work_id, max_chapter=at_chapter, limit=200,
            )
            if keyword and keyword in (str(scene.get("evidence") or "") + str(scene.get("name") or ""))
        ][:10]
        return result

    result["error"] = (
        "未知 intent，可选：character_dossier / conflict_fuel / "
        "item_lineage / lore_check"
    )
    return result


def _expand_related(db: Any, rows: list[dict], keys: list[str]) -> list[dict]:
    """Forward (declared) and reverse (declaring) links, one hop only."""
    wanted = set(keys)
    found: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        entry_key = str(row.get("entry_key"))
        payload = row.get("payload") or {}
        declares = set(payload.get("related_keys") or []) & wanted
        if entry_key not in wanted and not declares:
            continue
        if entry_key in seen:
            continue
        seen.add(entry_key)
        found.append({
            "entry_key": entry_key,
            "module": payload.get("ns"),
            "value": _clip(_value_of(row), 90),
            "direction": "declared" if entry_key in wanted else "refers_to_target",
        })
    return found[:10]


def fanfic_horizon(
    db: Any, canon_work_id: str, *,
    divergence_chapter: int,
    lookahead: int = 25,
    fanfic_work_id: str | None = None,
) -> dict:
    """Canon state at the fork plus what canon does next (interception list)."""
    state_rows = archive.overlay_canonical_rows(
        db, fanfic_work_id or canon_work_id, divergence_chapter,
    )
    buckets = _split(state_rows)
    world_state = {
        "characters": [
            {
                "name": _subject_of(row),
                "slot": _name_of(row),
                "value": _clip(_value_of(row), 60),
            }
            for row in buckets.get("char", [])[:60]
        ],
        "abilities": [
            f"{_subject_of(row)}·{_name_of(row)}" for row in buckets.get("ability", [])[:60]
        ],
        "assets": [
            f"{_subject_of(row)}·{_name_of(row)}" for row in buckets.get("asset", [])[:60]
        ],
        "open_threads": [
            {
                "key": item.get("name") or item.get("key"),
                "status": item.get("status"),
                "who": item.get("who"),
            }
            for item in _thread_items(db, canon_work_id, divergence_chapter)[:15]
        ],
    }

    future_rows = [
        row for row in archive.list_story_records(
            db, canon_work_id, layer="canonical", status="active",
        )
        if divergence_chapter < int(row.get("chapter_index") or 0)
        <= divergence_chapter + lookahead
    ]
    future_rows.sort(key=lambda row: int(row.get("chapter_index") or 0))
    opportunities = []
    for row in future_rows:
        ns = str((row.get("payload") or {}).get("ns") or row.get("module") or "")
        if ns not in {"asset", "ability", "map"}:
            continue
        opportunities.append({
            "chapter": row.get("chapter_index"),
            "kind": ns,
            "name": _name_of(row),
            "owner_in_canon": _subject_of(row),
            "value": _clip(_value_of(row), 90),
            "first_seen": True,
        })
    events = []
    for row in future_rows:
        ns = str((row.get("payload") or {}).get("ns") or row.get("module") or "")
        if ns == "thread" and str((row.get("payload") or {}).get("status")) == "open":
            events.append({
                "chapter": row.get("chapter_index"),
                "kind": "new_thread",
                "name": _name_of(row),
                "who": (row.get("payload") or {}).get("who"),
                "value": _clip(_value_of(row), 90),
            })
    for scene in archive.list_scene_records(
        db, canon_work_id, min_chapter=divergence_chapter + 1,
        max_chapter=divergence_chapter + lookahead, limit=EVENT_LIMIT * 3,
    ):
        events.append({
            "chapter": scene.get("chapter"),
            "kind": "event",
            "name": scene.get("name"),
            "tag": scene.get("tag"),
            "turn": f"{_clip(scene.get('cause'), 50)} → {_clip(scene.get('outcome'), 50)}",
        })
    events.sort(key=lambda item: int(item.get("chapter") or 0))
    taken: set[str] = set()
    if fanfic_work_id:
        # Anything the author already grabbed (or invented) stops being an
        # interception target: the butterfly effect has already landed.
        for row in archive.layered_canonical_rows(db, fanfic_work_id, None):
            payload = row.get("payload") or {}
            ns = str(payload.get("ns") or row.get("module") or "")
            if ns in {"asset", "ability"}:
                taken.add(_name_of(row))
        opportunities = [
            item for item in opportunities if item["name"] not in taken
        ]
    return {
        "canon_work": canon_work_id,
        "fanfic_work": fanfic_work_id,
        "divergence_chapter": divergence_chapter,
        "lookahead": lookahead,
        "future_range": [divergence_chapter + 1, divergence_chapter + lookahead],
        "world_state_at_divergence": world_state,
        "interceptable_opportunities": opportunities[:40],
        "upcoming_canon_events": events[:40],
        "already_intercepted": sorted(taken & set(
            _future_names(db, canon_work_id, divergence_chapter, lookahead)
        )),
        "zero_copy": True,
    }


def _future_names(
    db: Any, canon_work_id: str, divergence_chapter: int, lookahead: int,
) -> list[str]:
    return [
        _name_of(row)
        for row in archive.list_story_records(
            db, canon_work_id, layer="canonical", status="active",
        )
        if divergence_chapter < int(row.get("chapter_index") or 0)
        <= divergence_chapter + lookahead
        and str((row.get("payload") or {}).get("ns") or row.get("module") or "")
        in {"asset", "ability", "map"}
    ]


def locate_anchor(
    db: Any, parent_work_id: str, query: str, *, limit: int = 5,
) -> dict:
    """Find the canon chapter whose content best matches a natural-language hook.

    Scored by how many times the anchor phrase appears in the chapter's scenes
    and chapter memory; ties break towards the earlier chapter, because a fork
    should start where the reader first meets the place.
    """
    needle = str(query or "").strip()
    if not needle:
        raise ValueError("start_anchor_query 不能为空")
    scores: dict[int, int] = {}
    participants: dict[int, list[str]] = {}
    name_hits: set[int] = set()
    for scene in archive.list_scene_records(db, parent_work_id, limit=20000):
        chapter = _chapter_of(scene)
        title = str(scene.get("name") or "")
        body = " ".join([
            str(scene.get("cause") or ""),
            str(scene.get("narrative") or ""),
            str(scene.get("outcome") or ""),
        ])
        if needle in title:
            # A scene literally named after the anchor is the strongest signal.
            scores[chapter] = scores.get(chapter, 0) + 5
            name_hits.add(chapter)
        elif needle in body:
            scores[chapter] = scores.get(chapter, 0) + 2
        if needle in title or needle in body:
            participants.setdefault(chapter, [])
            for name in scene.get("participants") or []:
                if name not in participants[chapter]:
                    participants[chapter].append(name)
    for document in archive.list_documents(
        db, parent_work_id, kind="chapter_memory",
    ):
        match = re.match(r"(?:batch|chapter):(\d+)", str(document.get("scope_key") or ""))
        chapter = int(match.group(1)) if match else 0
        text = str(document.get("content_markdown") or "")
        hits = text.count(needle)
        if hits and chapter:
            scores[chapter] = scores.get(chapter, 0) + min(hits, 5)
    if not scores:
        return {
            "query": needle, "matched": False, "fork_at_chapter": None,
            "candidates": [], "anchor_excerpt": "", "participants": [],
        }
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    top = ranked[0][1]
    # "First meeting" beats "most mentions": a fork belongs where the reader
    # walks into the place, not where the book talks about it the most.
    strong = [chapter for chapter, score in ranked if score >= max(4, top * 0.6)]
    best_chapter = min(strong) if strong else ranked[0][0]
    memories = {
        int(m.group(1)): document
        for document in archive.list_documents(
            db, parent_work_id, kind="chapter_memory",
        )
        if (m := re.match(r"(?:batch|chapter):(\d+)", str(document.get("scope_key") or "")))
    }
    excerpt = ""
    memory = memories.get(best_chapter)
    if memory:
        text = str(memory.get("content_markdown") or "")
        position = text.find(needle)
        start = max(0, position - 120) if position >= 0 else 0
        excerpt = _clip(text[start: start + 320], 320)
    return {
        "query": needle,
        "matched": True,
        "fork_at_chapter": best_chapter,
        "candidates": [
            {"chapter": chapter, "score": score}
            for chapter, score in ranked[:limit]
        ],
        "anchor_excerpt": excerpt,
        "participants": participants.get(best_chapter, []),
    }


def commit_chapter(
    db: Any, work_id: str, *,
    my_chapter: int, title: str, prose: str,
    deltas: list[dict] | None = None,
    scenes: list[dict] | None = None,
    canon_ref_chapter: int | None = None,
    advance_fork_chapter: bool = False,
) -> dict:
    """Archive one finished chapter of an author work.

    Reference canons are read-only: writing a chapter into someone else's book
    would corrupt the shared library, so that path is refused outright.
    """
    from . import archive_extraction

    meta = archive.get_works_meta(db, work_id) or {}
    if meta.get("work_type") != archive.WORK_KIND_AUTHOR:
        raise ValueError(
            "该作品是拆书参考资料库（reference_canon），只读保护，禁止写入正文章节"
        )
    if not str(prose or "").strip():
        raise ValueError("prose 不能为空")
    output = {
        "deltas": list(deltas or []),
        "scenes": list(scenes or []),
        "new_aliases": [],
    }
    applied = archive_extraction.apply_unified_output(
        db, work_id, int(my_chapter), output,
        text=str(prose), prompt_name="writing-commit",
        prompt_version="1", model="author",
    )
    new_chapter = max(int(meta.get("current_chapter") or 1), int(my_chapter)) + 1
    fields: dict[str, Any] = {"current_chapter": new_chapter}
    if advance_fork_chapter and canon_ref_chapter:
        fields["fork_at_chapter"] = int(canon_ref_chapter)
    updated = archive.upsert_works_meta(db, work_id, **fields)
    return {
        "work_id": work_id,
        "my_chapter": int(my_chapter),
        "canon_ref_chapter": canon_ref_chapter,
        "title": title,
        "deltas_applied": applied.get("applied"),
        "failed_chapters": applied.get("failed_chapters") or [],
        "warnings": applied.get("warnings") or [],
        "scenes_written": len(output["scenes"]),
        "current_chapter": updated.get("current_chapter"),
        "fork_at_chapter": updated.get("fork_at_chapter"),
    }


def scene_pack(
    db: Any, work_id: str, *,
    at_chapter: int,
    participants: Iterable[str] | None = None,
    location: str = "",
) -> dict:
    """Minimal, high-density brief for one chapter's prose."""
    rows = _entries(db, work_id, at_chapter)
    buckets = _split(rows)
    names = [str(name).strip() for name in (participants or []) if str(name).strip()]
    cast = []
    for name in names:
        ability = _ability_lines(buckets.get("ability", []), name)
        asset = _asset_lines(buckets.get("asset", []), name)
        cast.append({
            "name": name,
            "voiceprint": _clip(_char_slot(rows, name).get("voiceprint"), 60),
            "identity": _clip(_char_slot(rows, name).get("identity"), 80),
            "realm_power": _clip(_char_slot(rows, name).get("realm_power"), 40),
            "status": _clip(_char_slot(rows, name).get("status"), 60),
            # A scene brief needs the tools in hand, not the whole spellbook.
            "ability": ability[:SCENE_ABILITY_LIMIT],
            "asset": asset[:SCENE_ASSET_LIMIT],
        })
    relations = [
        {
            "from": item.get("from") or item.get("from_name"),
            "to": item.get("to") or item.get("to_name"),
            "value": _clip(item.get("value") or item.get("summary"), 60),
        }
        for item in _relation_items(db, work_id, names)[:SCENE_RELATION_LIMIT]
    ]
    cognition = [
        {
            "holder": item.get("holder"),
            "topic": item.get("topic") or item.get("key")
            or _clip(item.get("content"), 12),
            "content": _clip(item.get("content"), 60),
        }
        for item in _cog_items(db, work_id, at_chapter, names)[:SCENE_COG_LIMIT]
    ]
    place = []
    for row in buckets.get("map", []):
        name = _name_of(row)
        if location and location not in name and location not in _value_of(row):
            continue
        place.append({
            "name": name,
            "rules": _clip(_value_of(row), 120),
        })
    pack = {
        "work": work_id,
        "at_chapter": at_chapter,
        "participants": names,
        "cast": cast,
        "relations": relations,
        "information_gaps": cognition,
        "location": {"name": location, "map_rules": place[:2]},
    }
    _squeeze_scene(pack, SCENE_PACK_BUDGET)
    return _fit(pack, SCENE_PACK_BUDGET, SCENE_PACK_MIN_CHARS)


def _squeeze_scene(pack: dict, budget: int) -> None:
    """Trim the least valuable rows until the scene brief fits its budget."""
    import json

    def size() -> int:
        return len(json.dumps(pack, ensure_ascii=False))

    while size() > budget:
        changed = False
        # Shortest-lived first: extra cognition, then relations, then each
        # character's spare abilities and items.
        for key in ("information_gaps", "relations"):
            if len(pack.get(key) or []) > 1:
                pack[key].pop()
                changed = True
                break
        if changed:
            continue
        for member in pack.get("cast") or []:
            for key in ("ability", "asset"):
                if len(member.get(key) or []) > 3:
                    member[key].pop()
                    changed = True
                    break
            if changed:
                break
        if not changed:
            break


def intent_catalog() -> list[dict]:
    """What the planning agent may ask for, for tool-calling schemas."""
    return [
        {"intent": "character_dossier", "targets": "人物名列表",
         "returns": "char 槽位 + ability（含子项）+ asset + rel + 最近出场"},
        {"intent": "conflict_fuel", "targets": "人物名列表",
         "returns": "敌对关系 + 认知误判 + 共同未决线程"},
        {"intent": "item_lineage", "targets": "技能/道具名列表",
         "returns": "详情 + 子项 + 实战记录 + 一度关联"},
        {"intent": "lore_check", "targets": "可选", "query_text": "关键词",
         "returns": "rule/map 条目 + 原文证据"},
    ]





