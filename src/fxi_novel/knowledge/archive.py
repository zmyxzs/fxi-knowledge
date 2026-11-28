"""Archive layer for the knowledge service: work profiles, entities, snapshots.

This module adds the chapter-indexed entity archive required by the writing
pipeline without changing the existing knowledge-graph tables. It is created
lazily on first use (``CREATE TABLE IF NOT EXISTS``).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .profile_defaults import (
    DEFAULT_ALLOW_DEBT,
    DEFAULT_ARCHIVE_MODULES,
    DEFAULT_ENTITY_TYPES,
    DEFAULT_STORY_CATEGORIES,
    DEFAULT_WORK_TYPE,
)

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_work_profile (
    work_id TEXT PRIMARY KEY,
    work_type TEXT NOT NULL DEFAULT 'writing',
    genre TEXT,
    world_summary TEXT,
    protagonist_name TEXT,
    resource_units_json TEXT NOT NULL DEFAULT '[]',
    entity_types_json TEXT NOT NULL DEFAULT '["character","location","item","organization","concept"]',
    story_categories_json TEXT NOT NULL DEFAULT '["power_and_laws","map","faction","active_storyline","foreshadow","completed_storylines","trope_skeleton","style_anchor","timer","redline"]',
    archive_modules_json TEXT NOT NULL DEFAULT '[]',
    glossary_json TEXT NOT NULL DEFAULT '[]',
    allow_debt INTEGER NOT NULL DEFAULT 0,
    read_layer TEXT NOT NULL DEFAULT 'evidence'
);
CREATE TABLE IF NOT EXISTS kb_work_type (
    work_type TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
-- Reference canons (someone else's book, read-only) and the author's own
-- serial work (writable, layered on top of a reference canon).
CREATE TABLE IF NOT EXISTS kb_works_meta (
    work_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    work_type TEXT NOT NULL DEFAULT 'author_work',
    mode TEXT NOT NULL DEFAULT 'original',
    parent_work_id TEXT,
    fork_at_chapter INTEGER NOT NULL DEFAULT 0,
    current_chapter INTEGER NOT NULL DEFAULT 1,
    protagonist TEXT,
    settings_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_source_meta (
    source_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    chapter_index INTEGER,
    outline_raw TEXT,
    content_raw TEXT,
    content_polished TEXT
);
CREATE TABLE IF NOT EXISTS kb_entity (
    work_id TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    entity_type TEXT,
    role_tier TEXT,
    hard_rules_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (work_id, canonical_name)
);
CREATE TABLE IF NOT EXISTS kb_entity_snapshot (
    work_id TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    chapter_index INTEGER NOT NULL,
    lifecycle_status TEXT NOT NULL DEFAULT 'active',
    dynamic_state_json TEXT NOT NULL DEFAULT '{}',
    cognition_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_id, canonical_name, chapter_index)
);
CREATE TABLE IF NOT EXISTS kb_story_record (
    id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    chapter_index INTEGER,
    category TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    entry_key TEXT,
    layer TEXT NOT NULL DEFAULT 'evidence',
    module TEXT,
    info_type TEXT,
    origin TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_kb_story_record_work_chapter
ON kb_story_record(work_id, chapter_index);
CREATE INDEX IF NOT EXISTS ix_kb_story_record_scope
ON kb_story_record(work_id, category, chapter_index);
CREATE INDEX IF NOT EXISTS ix_kb_story_record_layer
ON kb_story_record(work_id, layer, status, chapter_index);
CREATE TABLE IF NOT EXISTS kb_archive_change (
    id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    chapter_index INTEGER,
    entry_key TEXT NOT NULL,
    op TEXT NOT NULL,
    module TEXT,
    info_type TEXT,
    before_json TEXT,
    after_json TEXT,
    evidence TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_kb_archive_change_work_chapter
ON kb_archive_change(work_id, chapter_index);
CREATE TABLE IF NOT EXISTS kb_semantic_map (
    work_id TEXT NOT NULL,
    src_ns TEXT NOT NULL,
    sub TEXT NOT NULL,
    src_key TEXT NOT NULL,
    op_type TEXT NOT NULL,
    dst_ns TEXT,
    dst_key TEXT,
    parent_key TEXT,
    related_keys_json TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'llm',
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_id, src_ns, sub, src_key, op_type)
);
CREATE TABLE IF NOT EXISTS kb_document (
    id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    content_json TEXT NOT NULL,
    content_markdown TEXT,
    source_chapters_json TEXT NOT NULL DEFAULT '[]',
    prompt_name TEXT,
    prompt_version TEXT,
    model TEXT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    projection_status TEXT NOT NULL DEFAULT 'not_applicable',
    projection_error TEXT,
    warnings_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(work_id, kind, scope_key, version)
);
CREATE INDEX IF NOT EXISTS ix_kb_document_scope
ON kb_document(work_id, kind, scope_key, version);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_document_fts USING fts5(
    document_id UNINDEXED,
    work_id UNINDEXED,
    kind UNINDEXED,
    scope_key UNINDEXED,
    chunk_index UNINDEXED,
    text,
    tokens
);
"""


def ensure_schema(db: Any) -> None:
    with db.transaction() as connection:
        connection.executescript(_SCHEMA)
        for work_type, label, description in (
            ("writing", "连载创作", "章节连载、状态快照与防吃书"),
            ("deconstruct", "拆书", "提取去名化骨架与文风锚点"),
        ):
            connection.execute(
                """
                INSERT OR IGNORE INTO kb_work_type(work_type, label, description, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (work_type, label, description, _now()),
            )
    with db.transaction() as connection:
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(kb_work_profile)")
        }
        if "resource_units_json" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN resource_units_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "entity_types_json" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN entity_types_json TEXT NOT NULL "
                "DEFAULT '[\"character\",\"location\",\"item\",\"organization\",\"concept\"]'"
            )
        if "story_categories_json" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN story_categories_json TEXT NOT NULL "
                "DEFAULT '[\"power_and_laws\",\"map\",\"faction\",\"active_storyline\","
                "\"foreshadow\",\"completed_storylines\",\"trope_skeleton\","
                "\"style_anchor\",\"timer\",\"redline\"]'"
            )
        if "archive_modules_json" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN archive_modules_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "glossary_json" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN glossary_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "allow_debt" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN allow_debt INTEGER NOT NULL DEFAULT 0"
            )
        if "read_layer" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN read_layer TEXT NOT NULL DEFAULT 'evidence'"
            )
        if "parent_work_id" not in columns:
            # Fan-fiction overlay: canon facts are inherited, not copied.
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN parent_work_id TEXT"
            )
        if "divergence_chapter" not in columns:
            connection.execute(
                "ALTER TABLE kb_work_profile ADD COLUMN divergence_chapter INTEGER"
            )
        story_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(kb_story_record)")
        }
        for name, ddl in (
            ("entry_key", "TEXT"),
            ("layer", "TEXT NOT NULL DEFAULT 'evidence'"),
            ("module", "TEXT"),
            ("info_type", "TEXT"),
            ("origin", "TEXT"),
            ("revision", "INTEGER NOT NULL DEFAULT 1"),
            ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ):
            if name not in story_columns:
                connection.execute(f"ALTER TABLE kb_story_record ADD COLUMN {name} {ddl}")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_kb_story_record_canonical "
            "ON kb_story_record(work_id, entry_key) "
            "WHERE layer='canonical' AND entry_key IS NOT NULL"
        )
        document_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(kb_document)")
        }
        if "projection_status" not in document_columns:
            connection.execute(
                "ALTER TABLE kb_document ADD COLUMN projection_status TEXT NOT NULL "
                "DEFAULT 'not_applicable'"
            )
        if "projection_error" not in document_columns:
            connection.execute(
                "ALTER TABLE kb_document ADD COLUMN projection_error TEXT"
            )
        if "warnings_json" not in document_columns:
            connection.execute(
                "ALTER TABLE kb_document ADD COLUMN warnings_json TEXT"
            )
        if "usage_json" not in document_columns:
            connection.execute(
                "ALTER TABLE kb_document ADD COLUMN usage_json TEXT"
            )
        if "review_note" not in document_columns:
            connection.execute(
                "ALTER TABLE kb_document ADD COLUMN review_note TEXT"
            )
        works_meta_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(kb_works_meta)")
        }
        if "inspiration_work" not in works_meta_columns:
            connection.execute(
                "ALTER TABLE kb_works_meta ADD COLUMN inspiration_work TEXT"
            )
    try:
        with db.transaction() as connection:
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_kb_source_meta_work_chapter
                ON kb_source_meta(work_id, chapter_index)
                WHERE chapter_index IS NOT NULL
                """
            )
    except sqlite3.IntegrityError:
        logger.warning(
            "kb_source_meta has duplicate (work_id, chapter_index); unique index skipped"
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_work_types(db: Any) -> list[dict]:
    with db.connection() as connection:
        rows = connection.execute(
            "SELECT work_type, label, description, created_at FROM kb_work_type ORDER BY work_type"
        ).fetchall()
    return [dict(row) for row in rows]


def get_work_type(db: Any, work_type: str) -> dict | None:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT work_type, label, description, created_at FROM kb_work_type WHERE work_type = ?",
            (work_type,),
        ).fetchone()
    return dict(row) if row is not None else None


def register_work_type(
    db: Any, work_type: str, *, label: str = "", description: str = "",
) -> dict:
    value = work_type.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", value):
        raise ValueError("work_type must match [a-z][a-z0-9_-]{1,31}")
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_work_type(work_type, label, description, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(work_type) DO UPDATE SET
                label=excluded.label, description=excluded.description
            """,
            (value, label.strip(), description.strip(), _now()),
        )
    return get_work_type(db, value) or {}


def _clean_glossary(values: list[dict] | None) -> list[dict]:
    cleaned: list[dict] = []
    for item in values or []:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        if not term:
            continue
        synonyms = [
            str(synonym).strip()
            for synonym in item.get("synonyms") or []
            if str(synonym).strip()
        ]
        cleaned.append({
            "term": term,
            "synonyms": list(dict.fromkeys(synonyms)),
        })
    return cleaned


def _clean_modules(values: list[dict] | None) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    for item in values or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        kind = str(item.get("kind") or "").strip()
        if not title or kind not in {
            "meta", "records", "characters", "protagonist", "chapter_memory",
        }:
            continue
        row = {"title": title, "kind": kind}
        category = str(item.get("category") or "").strip()
        if category:
            row["category"] = category
        cleaned.append(row)
    return cleaned


def set_work_profile(
    db: Any,
    work_id: str,
    *,
    work_type: str | None = None,
    genre: str | None = None,
    world_summary: str | None = None,
    protagonist_name: str | None = None,
    resource_units: list[str] | None = None,
    entity_types: list[str] | None = None,
    story_categories: list[str] | None = None,
    archive_modules: list[dict] | None = None,
    glossary: list[dict] | None = None,
    allow_debt: bool | None = None,
    read_layer: str | None = None,
    parent_work_id: str | None = None,
    divergence_chapter: int | None = None,
    space_role: str | None = None,
    inspiration_work: str | None = None,
    current_chapter: int | None = None,
) -> dict:
    existing = get_work_profile(db, work_id)
    if work_type is None:
        work_type = existing.get("work_type") or DEFAULT_WORK_TYPE
    if get_work_type(db, work_type) is None:
        raise ValueError(
            f"unknown work_type: {work_type}; register it via /api/work_types first"
        )
    if genre is None:
        genre = existing.get("genre")
    if world_summary is None:
        world_summary = existing.get("world_summary")
    if protagonist_name is None:
        protagonist_name = existing.get("protagonist_name")
    if resource_units is None:
        resource_units = existing.get("resource_units") or []
    if entity_types is None:
        entity_types = existing.get("entity_types") or []
    if story_categories is None:
        story_categories = existing.get("story_categories") or []
    if archive_modules is None:
        archive_modules = existing.get("archive_modules") or [
            dict(module) for module in DEFAULT_ARCHIVE_MODULES
        ]
    if glossary is None:
        glossary = existing.get("glossary") or []
    if allow_debt is None:
        allow_debt = bool(existing.get("allow_debt"))
    if read_layer is None:
        read_layer = str(existing.get("read_layer") or "evidence")
    if read_layer not in {"evidence", "canonical"}:
        raise ValueError("read_layer must be evidence or canonical")
    if parent_work_id is None:
        parent_work_id = existing.get("parent_work_id")
    if divergence_chapter is None:
        divergence_chapter = existing.get("divergence_chapter")
    if divergence_chapter is not None:
        divergence_chapter = int(divergence_chapter)
    if current_chapter is not None:
        current_chapter = int(current_chapter)
        if current_chapter < 1:
            raise ValueError("current_chapter must be at least 1")

    def clean(values: list[str]) -> list[str]:
        return list(dict.fromkeys(
            str(value).strip() for value in values if str(value).strip()
        ))

    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_work_profile(
                work_id, work_type, genre, world_summary, protagonist_name,
                resource_units_json, entity_types_json, story_categories_json,
                archive_modules_json, glossary_json, allow_debt, read_layer,
                parent_work_id, divergence_chapter
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(work_id) DO UPDATE SET
                work_type=excluded.work_type, genre=excluded.genre,
                world_summary=excluded.world_summary,
                protagonist_name=excluded.protagonist_name,
                resource_units_json=excluded.resource_units_json,
                entity_types_json=excluded.entity_types_json,
                story_categories_json=excluded.story_categories_json,
                archive_modules_json=excluded.archive_modules_json,
                glossary_json=excluded.glossary_json,
                allow_debt=excluded.allow_debt,
                read_layer=excluded.read_layer,
                parent_work_id=excluded.parent_work_id,
                divergence_chapter=excluded.divergence_chapter
            """,
            (
                work_id, work_type, genre, world_summary, protagonist_name,
                json.dumps(clean(resource_units), ensure_ascii=False),
                json.dumps(clean(entity_types), ensure_ascii=False),
                json.dumps(clean(story_categories), ensure_ascii=False),
                json.dumps(_clean_modules(archive_modules), ensure_ascii=False),
                json.dumps(_clean_glossary(glossary), ensure_ascii=False),
                1 if allow_debt else 0, read_layer,
                parent_work_id or None, divergence_chapter,
            ),
        )
    if space_role is not None or inspiration_work is not None or current_chapter is not None:
        meta_fields: dict[str, Any] = {}
        if space_role is not None:
            meta_fields["work_type"] = work_type_from_space_role(space_role)
        if inspiration_work is not None:
            meta_fields["inspiration_work"] = inspiration_work
        if current_chapter is not None:
            meta_fields["current_chapter"] = current_chapter
        upsert_works_meta(db, work_id, **meta_fields)
    return get_work_profile(db, work_id)


WORK_KIND_REFERENCE = "reference_canon"
WORK_KIND_AUTHOR = "author_work"
WORK_MODES = {"fanfic", "original"}
WORK_KINDS = {WORK_KIND_REFERENCE, WORK_KIND_AUTHOR}

# 对外（写作台）用的空间角色词表，与既有 work_type 一一对应，不新增真源。
SPACE_ROLE_REFERENCE = "reference_study"
SPACE_ROLE_AUTHOR = "author_work"
SPACE_ROLES = {SPACE_ROLE_REFERENCE, SPACE_ROLE_AUTHOR}
_SPACE_ROLE_TO_WORK_TYPE = {
    SPACE_ROLE_REFERENCE: WORK_KIND_REFERENCE,
    WORK_KIND_REFERENCE: WORK_KIND_REFERENCE,
    SPACE_ROLE_AUTHOR: WORK_KIND_AUTHOR,
    WORK_KIND_AUTHOR: WORK_KIND_AUTHOR,
}
_WORK_TYPE_TO_SPACE_ROLE = {
    WORK_KIND_REFERENCE: SPACE_ROLE_REFERENCE,
    WORK_KIND_AUTHOR: SPACE_ROLE_AUTHOR,
}


def work_type_from_space_role(space_role: str) -> str:
    role = str(space_role or "").strip()
    if role not in _SPACE_ROLE_TO_WORK_TYPE:
        raise ValueError(
            f"space_role must be one of {sorted(SPACE_ROLES)}, got '{role}'"
        )
    return _SPACE_ROLE_TO_WORK_TYPE[role]


def space_role_from_work_type(work_type: str | None) -> str:
    return _WORK_TYPE_TO_SPACE_ROLE.get(
        str(work_type or "").strip(), SPACE_ROLE_AUTHOR,
    )


WORKS_META_FIELDS = (
    "title", "work_type", "mode", "parent_work_id", "fork_at_chapter",
    "current_chapter", "protagonist", "settings", "inspiration_work",
)


def get_works_meta(db: Any, work_id: str) -> dict | None:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_works_meta WHERE work_id=?", (work_id,),
        ).fetchone()
    if row is None:
        return None
    meta = dict(row)
    meta["settings"] = json.loads(meta.pop("settings_json", "[]") or "[]")
    return meta


def upsert_works_meta(db: Any, work_id: str, **fields: Any) -> dict:
    """Create or patch one work's classification row."""
    current = get_works_meta(db, work_id) or {}
    work_type = str(fields.get("work_type") or current.get("work_type")
                    or WORK_KIND_AUTHOR)
    if work_type not in WORK_KINDS:
        raise ValueError(f"work_type must be one of {sorted(WORK_KINDS)}")
    mode = str(fields.get("mode") or current.get("mode") or "original")
    if mode not in WORK_MODES:
        raise ValueError(f"mode must be one of {sorted(WORK_MODES)}")
    parent = fields.get("parent_work_id", current.get("parent_work_id"))
    fork = int(fields.get("fork_at_chapter", current.get("fork_at_chapter") or 0) or 0)
    chapter = int(
        fields.get("current_chapter", current.get("current_chapter") or 1) or 1
    )
    settings = fields.get("settings", current.get("settings") or [])
    inspiration = fields.get("inspiration_work", current.get("inspiration_work"))
    if inspiration is not None:
        inspiration = str(inspiration).strip() or None
    now = _now()
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_works_meta(
                work_id, title, work_type, mode, parent_work_id,
                fork_at_chapter, current_chapter, protagonist,
                settings_json, created_at, updated_at, inspiration_work
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(work_id) DO UPDATE SET
                title=excluded.title, work_type=excluded.work_type,
                mode=excluded.mode, parent_work_id=excluded.parent_work_id,
                fork_at_chapter=excluded.fork_at_chapter,
                current_chapter=excluded.current_chapter,
                protagonist=excluded.protagonist,
                settings_json=excluded.settings_json,
                updated_at=excluded.updated_at,
                inspiration_work=excluded.inspiration_work
            """,
            (
                work_id,
                str(fields.get("title") or current.get("title") or ""),
                work_type, mode, parent or None, fork, chapter,
                fields.get("protagonist", current.get("protagonist")) or None,
                json.dumps(list(settings), ensure_ascii=False), now, now,
                inspiration,
            ),
        )
    return get_works_meta(db, work_id) or {}


def list_works_meta(db: Any) -> list[dict]:
    with db.connection() as connection:
        rows = connection.execute(
            "SELECT * FROM kb_works_meta ORDER BY work_type, title",
        ).fetchall()
    items = []
    for row in rows:
        meta = dict(row)
        meta["settings"] = json.loads(meta.pop("settings_json", "[]") or "[]")
        items.append(meta)
    return items


def ensure_works_meta(db: Any, *, default_kind: str = WORK_KIND_REFERENCE) -> int:
    """Backfill a meta row for every project that has none yet."""
    with db.connection() as connection:
        rows = connection.execute(
            """
            SELECT p.id, p.title FROM knowledge_project p
            LEFT JOIN kb_works_meta m ON m.work_id = p.id
            WHERE m.work_id IS NULL
            """
        ).fetchall()
    created = 0
    for row in rows:
        has_content = False
        with db.connection() as connection:
            count = connection.execute(
                """
                SELECT COUNT(*) AS n FROM kb_story_record
                WHERE work_id=? AND layer='canonical'
                """,
                (row["id"],),
            ).fetchone()
            has_content = int(count["n"] or 0) > 0
        upsert_works_meta(
            db, row["id"], title=row["title"],
            work_type=default_kind if has_content else WORK_KIND_AUTHOR,
            mode="original",
        )
        created += 1
    return created


def work_canonical_count(db: Any, work_id: str) -> int:
    with db.connection() as connection:
        row = connection.execute(
            """
            SELECT COUNT(*) AS n FROM kb_story_record
            WHERE work_id=? AND layer='canonical' AND status='active'
            """,
            (work_id,),
        ).fetchone()
    return int(row["n"] or 0)


def layered_canonical_rows(
    db: Any, work_id: str, at_chapter: int | None = None,
) -> list[dict]:
    """Reference canon cut at the fork, with this work's own rows on top.

    The two layers are merged by ``entry_key``: the author's row wins, so a
    butterfly effect rewrites the parent's state without ever writing to the
    parent's table.
    """
    meta = get_works_meta(db, work_id)
    parent_key = str((meta or {}).get("parent_work_id") or "").strip()
    if not meta or meta.get("work_type") != WORK_KIND_AUTHOR or not parent_key:
        if meta and meta.get("work_type") == WORK_KIND_REFERENCE:
            return _canonical_entries_from_changes(
                db, work_id, at_chapter if at_chapter is not None else 10**9,
            )
        return overlay_canonical_rows(db, work_id, at_chapter)
    parent = None
    with db.connection() as connection:
        row = connection.execute(
            "SELECT id FROM knowledge_project WHERE id=? OR title=?",
            (parent_key, parent_key),
        ).fetchone()
    if row is not None:
        parent = str(row["id"])
    fork = int(meta.get("fork_at_chapter") or 0)
    base: list[dict] = []
    if parent:
        base = _canonical_entries_from_changes(db, parent, fork)
        if not base:
            base = list_story_records(
                db, parent, layer="canonical", at_chapter=fork, status="active",
            )
    merged: dict[str, dict] = {row["entry_key"]: dict(row) for row in base}
    chapter_cap = at_chapter if at_chapter is not None else 10**9
    own = _canonical_entries_from_changes(db, work_id, chapter_cap)
    if not own:
        own = list_story_records(
            db, work_id, layer="canonical", at_chapter=chapter_cap, status="active",
        )
    for row in own:
        entry_key = str(row["entry_key"])
        if not entry_key.startswith(("char:", "ability:", "asset:", "rel:",
                                     "cog:", "thread:", "rule:", "map:")):
            continue
        merged[entry_key] = dict(row)
        merged[entry_key]["layer_source"] = "author_overlay"
    for entry_key, row in merged.items():
        row.setdefault("layer_source", "reference_canon")
    return list(merged.values())


def get_work_profile(db: Any, work_id: str) -> dict:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_work_profile WHERE work_id = ?", (work_id,),
        ).fetchone()
    meta = get_works_meta(db, work_id) or {}
    space_role = space_role_from_work_type(meta.get("work_type"))
    extra = {
        "space_role": space_role,
        "inspiration_work": meta.get("inspiration_work") or None,
        "current_chapter": (
            int(meta["current_chapter"])
            if meta.get("current_chapter") is not None else None
        ),
    }
    if row is None:
        return {
            "work_id": work_id, "work_type": DEFAULT_WORK_TYPE, "genre": None,
            "world_summary": None, "protagonist_name": None, "resource_units": [],
            "entity_types": list(DEFAULT_ENTITY_TYPES),
            "story_categories": list(DEFAULT_STORY_CATEGORIES),
            "archive_modules": [dict(module) for module in DEFAULT_ARCHIVE_MODULES],
            "glossary": [],
            "allow_debt": DEFAULT_ALLOW_DEBT,
            "read_layer": "evidence",
            **extra,
        }
    profile = dict(row)
    profile["resource_units"] = json.loads(profile.pop("resource_units_json", "[]") or "[]")
    profile["entity_types"] = json.loads(profile.pop("entity_types_json", "[]") or "[]")
    profile["story_categories"] = json.loads(
        profile.pop("story_categories_json", "[]") or "[]"
    )
    profile["archive_modules"] = (
        json.loads(profile.pop("archive_modules_json", "[]") or "[]")
        or [dict(module) for module in DEFAULT_ARCHIVE_MODULES]
    )
    profile["glossary"] = json.loads(profile.pop("glossary_json", "[]") or "[]")
    profile["allow_debt"] = bool(profile.pop("allow_debt", 0))
    profile["read_layer"] = str(profile.get("read_layer") or "evidence")
    profile.update(extra)
    return profile


def set_source_meta(
    db: Any,
    source_id: str,
    work_id: str,
    *,
    chapter_index: int | None = None,
    outline_raw: str | None = None,
    content_raw: str | None = None,
    content_polished: str | None = None,
) -> dict:
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_source_meta(
                source_id, work_id, chapter_index, outline_raw, content_raw, content_polished
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                work_id=excluded.work_id, chapter_index=excluded.chapter_index,
                outline_raw=excluded.outline_raw, content_raw=excluded.content_raw,
                content_polished=excluded.content_polished
            """,
            (source_id, work_id, chapter_index, outline_raw, content_raw, content_polished),
        )
    return get_source_meta(db, source_id)


def get_source_meta(db: Any, source_id: str) -> dict:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_source_meta WHERE source_id = ?", (source_id,),
        ).fetchone()
    return dict(row) if row is not None else {}


def work_overlay(db: Any, work_id: str) -> dict | None:
    """Return the canon base this work forks from, if any."""
    profile = get_work_profile(db, work_id)
    parent = str(profile.get("parent_work_id") or "").strip()
    if not parent:
        return None
    divergence = int(profile.get("divergence_chapter") or 0)
    with db.connection() as connection:
        row = connection.execute(
            "SELECT id, title FROM knowledge_project WHERE id=? OR title=?",
            (parent, parent),
        ).fetchone()
    if row is None:
        return None
    return {
        "parent_id": row["id"], "parent_title": row["title"],
        "divergence_chapter": divergence,
    }


def _merge_collection_payload(base: dict, fanon: dict) -> dict:
    """Fanon collection slots add on top of the canon base and may remove too."""
    members = list(base.get("members") or [])
    for member in fanon.get("members") or []:
        if member not in members:
            members.append(member)
    removed = fanon.get("removed_members") or []
    members = [member for member in members if member not in removed]
    merged = {**base, **fanon}
    merged["members"] = members
    merged["value"] = "、".join(members) if members else fanon.get("value") or ""
    return merged


def overlay_canonical_rows(
    db: Any, work_id: str, at_chapter: int | None = None,
    *, status: str = "active",
) -> list[dict]:
    """Canon base cut at the divergence chapter, with the fanon rows on top.

    The parent's later chapters must stay invisible: a transmigrator living in
    chapter one of the derivative cannot know canon chapter 40. Rows are merged
    by entry_key, so the fanon shadows a canon fact without copying the table.
    """
    if at_chapter is None:
        fanon_rows = list_story_records(
            db, work_id, layer="canonical", status=status,
        )
    else:
        # Replay instead of filtering on chapter_index: a canonical row carries
        # the chapter that last touched it, so "chapter_index <= N" would drop
        # every fact updated later — including the protagonist's whole panel.
        fanon_rows = _canonical_entries_from_changes(db, work_id, at_chapter)
        if not fanon_rows:
            fanon_rows = list_story_records(
                db, work_id, layer="canonical", at_chapter=at_chapter,
                status=status,
            )
    overlay = work_overlay(db, work_id)
    if overlay is None:
        return fanon_rows
    # Replay the canon change log to get the state *as of* the divergence
    # chapter. Rows updated after it are excluded on purpose: a fanon native
    # must not see canon facts from chapters that have not happened yet.
    base_rows = _canonical_entries_from_changes(
        db, overlay["parent_id"], overlay["divergence_chapter"],
    )
    if not base_rows:
        base_rows = list_story_records(
            db, overlay["parent_id"], layer="canonical",
            at_chapter=overlay["divergence_chapter"], status=status,
        )
    merged: dict[str, dict] = {row["entry_key"]: dict(row) for row in base_rows}
    fanon_keys: set[str] = set()
    for row in fanon_rows:
        entry_key = row["entry_key"]
        fanon_keys.add(entry_key)
        base = merged.get(entry_key)
        if base is None:
            merged[entry_key] = dict(row)
            continue
        payload = row.get("payload") or {}
        if payload.get("members") is not None:
            payload = _merge_collection_payload(base.get("payload") or {}, payload)
        else:
            payload = {**(base.get("payload") or {}), **payload}
        merged[entry_key] = {
            **row, "payload": payload,
            "overlay": {"base_chapter": base.get("chapter_index"),
                        "base_work": overlay["parent_title"]},
        }
    for entry_key, row in merged.items():
        row.setdefault("overlay", None)
        row["overlay_source"] = "fanon" if entry_key in fanon_keys else "canon"
        merged[entry_key] = row
    return list(merged.values())


def overlay_scene_records(
    db: Any, work_id: str, *, max_chapter: int | None = None,
    participant: str | None = None, limit: int = 20,
) -> list[dict]:
    """Parent scenes up to the divergence chapter, then the work's own scenes."""
    items = _scene_rows(
        db, work_id, max_chapter=max_chapter, participant=participant,
        limit=10000,
    )
    overlay = work_overlay(db, work_id)
    if overlay is None:
        return items[:limit]
    base = _scene_rows(
        db, overlay["parent_id"], max_chapter=overlay["divergence_chapter"],
        participant=participant, limit=10000,
    )
    for item in base:
        item["origin"] = "canon"
    for item in items:
        item["origin"] = "fanon"
    seen = {(item.get("chapter"), item.get("name")) for item in base}
    combined = base + [
        item for item in items
        if (item.get("chapter"), item.get("name")) not in seen
    ]
    if max_chapter is not None:
        combined = [
            item for item in combined
            if int(item.get("chapter") or 0) <= max_chapter
        ]
    combined.sort(key=lambda item: int(item.get("chapter") or 0))
    return combined[:limit]


def canon_horizon(
    db: Any, work_id: str, *, window: int = 15,
) -> dict:
    """What canon does next: spoilers a transmigrator could exploit."""
    overlay = work_overlay(db, work_id)
    if overlay is None:
        return {"overlay": None, "window": None, "events": [], "threads": []}
    start = overlay["divergence_chapter"] + 1
    end = overlay["divergence_chapter"] + max(1, int(window))
    parent_id = overlay["parent_id"]
    events = list_scene_records(
        db, parent_id, min_chapter=start, max_chapter=end, limit=1000,
    )
    base_rows = list_story_records(
        db, parent_id, layer="canonical", status="active",
    )
    threads = []
    for row in base_rows:
        payload = row.get("payload") or {}
        if str(payload.get("ns") or "") != "thread":
            continue
        chapter = int(row.get("chapter_index") or 0)
        if start <= chapter <= end:
            threads.append({
                "thread": payload.get("predicate"),
                "status": payload.get("status"),
                "summary": payload.get("summary") or payload.get("value"),
                "chapter": chapter,
            })
    debutants: dict[str, dict] = {}
    opportunities: list[dict] = []
    for row in base_rows:
        payload = row.get("payload") or {}
        ns = str(payload.get("ns") or "")
        chapter = int(row.get("chapter_index") or 0)
        if not (start <= chapter <= end):
            continue
        subject = str(payload.get("subject") or "")
        if ns in {"ability", "asset"}:
            opportunities.append({
                "kind": ns, "owner": subject, "name": payload.get("predicate"),
                "value": payload.get("value"), "chapter": chapter,
            })
        elif ns in {"char", "rel"}:
            debutants.setdefault(subject, {
                "name": subject, "chapter": chapter,
                "detail": f"{payload.get('predicate')}：{payload.get('value')}",
            })
    fanon_known = {
        str((row.get("payload") or {}).get("subject") or "")
        for row in list_story_records(db, work_id, layer="canonical")
    }
    return {
        "overlay": overlay,
        "window": {"from": start, "to": end},
        "events": events,
        "threads": threads,
        "new_characters": [
            item for name, item in sorted(debutants.items())
            if name not in fanon_known
        ],
        "opportunities": opportunities,
    }


def next_chapter_index(db: Any, work_id: str) -> int:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT MAX(chapter_index) FROM kb_source_meta WHERE work_id = ?",
            (work_id,),
        ).fetchone()
    return int(row[0] or 0) + 1


def reserve_source_meta(
    db: Any,
    source_id: str,
    work_id: str,
    *,
    chapter_index: int | None = None,
    outline_raw: str | None = None,
    content_raw: str | None = None,
    content_polished: str | None = None,
) -> int:
    """Allocate a chapter index and insert the source meta in one transaction."""
    with db.transaction() as connection:
        if chapter_index is None:
            row = connection.execute(
                "SELECT COALESCE(MAX(chapter_index), 0) + 1 FROM kb_source_meta WHERE work_id = ?",
                (work_id,),
            ).fetchone()
            chapter_index = int(row[0])
        try:
            connection.execute(
                """
                INSERT INTO kb_source_meta(
                    source_id, work_id, chapter_index, outline_raw, content_raw, content_polished
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id, work_id, int(chapter_index),
                    outline_raw, content_raw, content_polished,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                f"chapter_index {chapter_index} already exists for this work"
            ) from exc
    return int(chapter_index)


def resolve_entity(db: Any, work_id: str, name: str) -> dict | None:
    """Resolve a canonical name or any alias to one entity row."""
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_entity WHERE work_id = ? AND canonical_name = ?",
            (work_id, name),
        ).fetchone()
        if row is None:
            row = connection.execute(
                """
                SELECT entity.* FROM kb_entity AS entity, json_each(entity.aliases_json) AS alias
                WHERE entity.work_id = ? AND alias.value = ?
                LIMIT 1
                """,
                (work_id, name),
            ).fetchone()
    return dict(row) if row is not None else None


def upsert_entity(
    db: Any,
    work_id: str,
    canonical_name: str,
    *,
    aliases: list[str] | None = None,
    entity_type: str | None = None,
    role_tier: str | None = None,
    hard_rules: dict | None = None,
    overwrite_hard_rules: bool = False,
) -> dict:
    existing = resolve_entity(db, work_id, canonical_name)
    if existing is not None:
        merged_aliases = sorted(set(json.loads(existing["aliases_json"])) | set(aliases or []))
        hard = existing["hard_rules_json"]
        if overwrite_hard_rules and hard_rules is not None:
            hard = json.dumps(hard_rules, ensure_ascii=False)
        with db.transaction() as connection:
            connection.execute(
                """
                UPDATE kb_entity SET aliases_json=?, entity_type=COALESCE(?, entity_type),
                       role_tier=COALESCE(?, role_tier), hard_rules_json=?
                WHERE work_id=? AND canonical_name=?
                """,
                (
                    json.dumps(merged_aliases, ensure_ascii=False), entity_type,
                    role_tier, hard, work_id, existing["canonical_name"],
                ),
            )
        return get_entity(db, work_id, existing["canonical_name"]) or {}
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_entity(work_id, canonical_name, aliases_json, entity_type, role_tier, hard_rules_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                work_id, canonical_name, json.dumps(sorted(set(aliases or [])), ensure_ascii=False),
                entity_type, role_tier, json.dumps(hard_rules or {}, ensure_ascii=False),
            ),
        )
    return get_entity(db, work_id, canonical_name) or {}


def get_entity(db: Any, work_id: str, name: str) -> dict | None:
    row = resolve_entity(db, work_id, name)
    if row is None:
        return None
    row["aliases"] = json.loads(row.pop("aliases_json") or "[]")
    row["hard_rules"] = json.loads(row.pop("hard_rules_json") or "{}")
    return row


def write_snapshot(
    db: Any,
    work_id: str,
    canonical_name: str,
    chapter_index: int,
    *,
    lifecycle_status: str = "active",
    dynamic_state: dict | None = None,
    cognition: dict | None = None,
) -> dict:
    if lifecycle_status not in {"active", "dead", "destroyed", "exited"}:
        raise ValueError("invalid lifecycle_status")
    previous = (
        get_snapshot(db, work_id, canonical_name, at_chapter=chapter_index - 1)
        if chapter_index > 0 else None
    )
    merged_dynamic = dict((previous or {}).get("dynamic_state") or {})
    merged_dynamic.update(dynamic_state or {})
    merged_cognition = dict((previous or {}).get("cognition") or {})
    merged_cognition.update(cognition or {})
    with db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO kb_entity_snapshot(
                work_id, canonical_name, chapter_index, lifecycle_status,
                dynamic_state_json, cognition_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(work_id, canonical_name, chapter_index) DO UPDATE SET
                lifecycle_status=excluded.lifecycle_status,
                dynamic_state_json=excluded.dynamic_state_json,
                cognition_json=excluded.cognition_json
            """,
            (
                work_id, canonical_name, chapter_index, lifecycle_status,
                json.dumps(merged_dynamic, ensure_ascii=False),
                json.dumps(merged_cognition, ensure_ascii=False), _now(),
            ),
        )
    return get_snapshot(db, work_id, canonical_name, at_chapter=chapter_index) or {}


def get_snapshot(
    db: Any, work_id: str, name: str, *, at_chapter: int | None = None,
) -> dict | None:
    entity = resolve_entity(db, work_id, name)
    if entity is None:
        return None
    canonical = entity["canonical_name"]
    query = "SELECT * FROM kb_entity_snapshot WHERE work_id=? AND canonical_name=?"
    params: list[Any] = [work_id, canonical]
    if at_chapter is not None:
        query += " AND chapter_index<=?"
        params.append(at_chapter)
    query += " ORDER BY chapter_index DESC LIMIT 1"
    with db.connection() as connection:
        row = connection.execute(query, params).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["dynamic_state"] = json.loads(result.pop("dynamic_state_json") or "{}")
    result["cognition"] = json.loads(result.pop("cognition_json") or "{}")
    return result


def get_document_by_id(db: Any, work_id: str, document_id: str) -> dict | None:
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_document WHERE work_id=? AND id=?",
            (work_id, str(document_id)),
        ).fetchone()
    if row is None:
        return None
    return _document_row(row)


def materialize_archive_update(
    db: Any, work_id: str, document: dict,
) -> dict | None:
    """Turn an accepted ``archive_update`` into the work's active archive.

    The update artifact itself stays a reviewable proposal; accepting it writes
    the merged markdown as a new ``long_term_archive`` version, which supersedes
    the previous one (I4: one active archive per work).
    """
    content = document.get("content") or {}
    if not isinstance(content, dict):
        return None
    markdown = str(content.get("updated_archive_markdown") or "").strip()
    if not markdown:
        return None
    return save_document(
        db, work_id, "long_term_archive", "main",
        {
            "archive": markdown,
            "module_diffs": content.get("module_diffs") or [],
            "source_archive_update": document["id"],
        },
        markdown=markdown,
        source_chapters=list(document.get("source_chapters") or []),
        status="active",
        prompt_name=document.get("prompt_name"),
        prompt_version=document.get("prompt_version"),
        model=document.get("model"),
        schema_version=max(2, int(document.get("schema_version") or 1)),
    )


def review_document(
    db: Any, work_id: str, kind: str | None = None,
    scope_key: str | None = None, version: int | None = None,
    action: str = "", *, base_version: int | None = None,
    document_id: str | None = None, note: str | None = None,
) -> dict:
    if action not in {"accept", "reject"}:
        raise ValueError("action must be accept or reject")
    if document_id:
        document = get_document_by_id(db, work_id, document_id)
    else:
        if not kind or not scope_key or version is None:
            raise ValueError(
                "document_id is required (or kind + scope_key + version)"
            )
        document = get_document(
            db, work_id, kind, scope_key, version=int(version),
        )
    if document is None:
        raise ValueError("document not found")
    kind = str(document["kind"])
    scope_key = str(document["scope_key"])
    version = int(document["version"])
    if document["status"] in {"superseded", "rejected"}:
        raise ValueError(f"document is {document['status']}")
    if action == "reject":
        with db.transaction() as connection:
            connection.execute(
                "UPDATE kb_document SET status='rejected', review_note=? WHERE id=?",
                (note, document["id"]),
            )
        return get_document_by_id(db, work_id, document["id"]) or {}
    active = get_document(db, work_id, kind, scope_key, status="active")
    current_version = active["version"] if active else 0
    if base_version is not None and int(base_version) != int(current_version):
        raise DocumentConflictError(
            f"active version changed: expected base {base_version}, got {current_version}"
        )
    with db.transaction() as connection:
        connection.execute(
            """
            UPDATE kb_document SET status='superseded'
            WHERE work_id=? AND kind=? AND scope_key=?
              AND status='active' AND version!=?
            """,
            (work_id, kind, scope_key, int(version)),
        )
        connection.execute(
            "UPDATE kb_document SET status='active', review_note=? WHERE id=?",
            (note, document["id"]),
        )
    reviewed = get_document_by_id(db, work_id, document["id"]) or {}
    # Accepting a chapter memory or an archive update is the moment the artifact
    # becomes readable: project/materialize here, not inside the writer's call.
    if kind == "chapter_memory":
        projected = project_document(db, work_id, reviewed)
        reviewed["projection"] = projected.get("projection")
        reviewed["projection_error"] = projected.get("projection_error")
    elif kind == "archive_update":
        materialized = materialize_archive_update(db, work_id, reviewed)
        if materialized:
            reviewed["materialized_document"] = materialized
    return reviewed


def rollback_after_chapter(db: Any, work_id: str, chapter_index: int) -> dict:
    """Delete snapshots/story records and invalidate artifacts at or after a chapter.

    I8: the whole rollback runs in one transaction — either every piece (story
    records, snapshots, chapter memory, archive, network) moves back together,
    or nothing does. After the invalidation step the newest archive that still
    predates ``chapter_index`` is restored as the active one, so reading the work
    never lands on a version that already contains the rewritten chapter.
    """
    chapter_index = int(chapter_index)
    with db.transaction() as connection:
        superseded = connection.execute(
            """
            UPDATE kb_document SET status='superseded'
            WHERE work_id=? AND status IN ('draft','reviewed','active')
              AND (
                (kind='chapter_memory'
                 AND scope_key LIKE 'chapter:%'
                 AND CAST(substr(scope_key, 9) AS INTEGER) >= ?)
                OR (kind IN ('long_term_archive','archive_update')
                    AND scope_key='main'
                    AND (
                      json_array_length(source_chapters_json) = 0
                      OR EXISTS (
                        SELECT 1 FROM json_each(source_chapters_json)
                        WHERE CAST(value AS INTEGER) >= ?
                      )
                    ))
                OR (kind IN ('storyline_network','chapter_beats')
                    AND scope_key LIKE 'batch:%-%'
                    AND CAST(substr(scope_key, instr(scope_key, '-') + 1) AS INTEGER) >= ?)
              )
            """,
            (work_id, chapter_index, chapter_index, chapter_index),
        ).rowcount
        snapshots = connection.execute(
            "DELETE FROM kb_entity_snapshot WHERE work_id=? AND chapter_index>=?",
            (work_id, chapter_index),
        ).rowcount
        records = connection.execute(
            "DELETE FROM kb_story_record WHERE work_id=? AND chapter_index>=?",
            (work_id, chapter_index),
        ).rowcount

        restored = None
        candidates = connection.execute(
            """
            SELECT id, version, source_chapters_json FROM kb_document
            WHERE work_id=? AND kind='long_term_archive' AND scope_key='main'
            ORDER BY version DESC
            """,
            (work_id,),
        ).fetchall()
        for candidate in candidates:
            chapters = json.loads(candidate["source_chapters_json"] or "[]")
            # 没有来源章节的版本无法证明「早于 N」，一律不复活：
            # 宁可让 context 回落到 canonical，也不能把可疑版本重新设成 active。
            if not chapters:
                continue
            if any(int(value) >= chapter_index for value in chapters):
                continue
            connection.execute(
                """
                UPDATE kb_document SET status='superseded'
                WHERE work_id=? AND kind='long_term_archive' AND scope_key='main'
                  AND status='active' AND id!=?
                """,
                (work_id, candidate["id"]),
            )
            connection.execute(
                "UPDATE kb_document SET status='active' WHERE id=?",
                (candidate["id"],),
            )
            restored = {
                "id": candidate["id"],
                "version": int(candidate["version"]),
                "source_chapters": chapters,
            }
            break

    return {
        "work_id": work_id,
        "from_chapter": chapter_index,
        "deleted_snapshots": snapshots,
        "deleted_story_records": records,
        "superseded_documents": superseded,
        "restored_archive": restored,
    }


def list_entities(
    db: Any, work_id: str, *, include_inactive: bool = False,
    at_chapter: int | None = None,
) -> list[dict]:
    chapter_filter = ""
    params: list[Any] = []
    if at_chapter is not None:
        chapter_filter = "AND latest.chapter_index <= ?"
        params.append(int(at_chapter))
    params.append(work_id)
    with db.connection() as connection:
        rows = connection.execute(
            f"""
            SELECT e.*, s.chapter_index, s.lifecycle_status
            FROM kb_entity AS e
            LEFT JOIN kb_entity_snapshot AS s
              ON s.work_id=e.work_id AND s.canonical_name=e.canonical_name
             AND s.chapter_index = (
                 SELECT MAX(latest.chapter_index) FROM kb_entity_snapshot AS latest
                 WHERE latest.work_id=e.work_id AND latest.canonical_name=e.canonical_name
                 {chapter_filter}
             )
            WHERE e.work_id=?
            """,
            params,
        ).fetchall()
    entities = []
    for row in rows:
        item = dict(row)
        item["aliases"] = json.loads(item.pop("aliases_json") or "[]")
        item["hard_rules"] = json.loads(item.pop("hard_rules_json") or "{}")
        if not include_inactive and item.get("lifecycle_status") in {"dead", "destroyed"}:
            continue
        entities.append(item)
    return entities


_STORY_DEDUPE_FIELDS = {
    "fact": ("entity", "field", "value"),
    "scene": ("name", "causal_paragraph"),
    "cognition": ("holder", "type", "content"),
    "thread": ("thread", "transition", "next_condition"),
    "state_delta": ("category", "entity", "field", "to"),
}


def _story_record_key(
    category: str, payload: dict, chapter_index: int | None,
) -> str:
    fields = _STORY_DEDUPE_FIELDS.get(category)
    core = (
        {key: payload.get(key) for key in fields}
        if fields else payload
    )
    return json.dumps(
        [chapter_index, category, core],
        ensure_ascii=False, sort_keys=True, default=str,
    )


def add_story_record(
    db: Any, work_id: str, category: str, payload: dict,
    *, chapter_index: int | None = None,
    entry_key: str | None = None,
    layer: str = "evidence",
    module: str | None = None,
    info_type: str | None = None,
    origin: str | None = None,
    status: str = "active",
) -> dict:
    record_id = uuid.uuid4().hex
    key = _story_record_key(category, payload, chapter_index)
    with db.transaction() as connection:
        rows = connection.execute(
            """
            SELECT id, payload_json, chapter_index FROM kb_story_record
            WHERE work_id=? AND category=? AND layer=?
            """,
            (work_id, category, layer),
        ).fetchall()
        for row in rows:
            if _story_record_key(
                category, json.loads(row["payload_json"] or "{}"),
                row["chapter_index"],
            ) == key:
                return {
                    "id": row["id"], "category": category,
                    "chapter_index": row["chapter_index"],
                    "deduped": True, "layer": layer,
                }
        connection.execute(
            """
            INSERT INTO kb_story_record(
                id, work_id, chapter_index, category, payload_json,
                entry_key, layer, module, info_type, origin, revision, status,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id, work_id, chapter_index, category,
                json.dumps(payload, ensure_ascii=False),
                entry_key, layer, module, info_type, origin, 1, status, _now(),
            ),
        )
    return {
        "id": record_id, "category": category,
        "chapter_index": chapter_index, "entry_key": entry_key, "layer": layer,
    }


def write_chapter_records(
    db: Any, work_id: str, chapter_index: int,
    rows: list[tuple[str, dict]], document_id: str,
    *, replace_existing: bool = True,
) -> dict:
    """Write one chapter's projected records in a single transaction.

    Order matters (P1#10): the new rows are written first, and only after they
    are all in place are stale rows from earlier documents removed. A failure
    anywhere rolls the whole unit back, so the chapter keeps its previous
    projection instead of ending up half-written.
    """
    projected_categories = ("scene", "cognition", "thread", "state_delta")
    counts = {category: 0 for category in projected_categories}
    with db.transaction() as connection:
        existing: dict[str, Any] = {}
        for row in connection.execute(
            """
            SELECT id, category, chapter_index, payload_json
            FROM kb_story_record
            WHERE work_id=? AND layer='evidence' AND category IN (?, ?, ?, ?)
            """,
            (work_id, *projected_categories),
        ):
            existing[_story_record_key(
                row["category"],
                json.loads(row["payload_json"] or "{}"),
                row["chapter_index"],
            )] = row["id"]
        for category, payload in rows:
            key = _story_record_key(category, payload, chapter_index)
            payload_json = json.dumps(payload, ensure_ascii=False)
            record_id = existing.get(key)
            if record_id is not None:
                connection.execute(
                    """
                    UPDATE kb_story_record
                    SET payload_json=?, chapter_index=?, status='active'
                    WHERE id=?
                    """,
                    (payload_json, chapter_index, record_id),
                )
            else:
                record_id = uuid.uuid4().hex
                connection.execute(
                    """
                    INSERT INTO kb_story_record(
                        id, work_id, chapter_index, category, payload_json,
                        entry_key, layer, module, info_type, origin, revision,
                        status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'evidence', NULL, NULL, NULL, 1,
                              'active', ?)
                    """,
                    (
                        record_id, work_id, chapter_index, category,
                        payload_json, None, _now(),
                    ),
                )
                existing[key] = record_id
            counts[category] = counts.get(category, 0) + 1
        if replace_existing:
            connection.execute(
                f"""
                DELETE FROM kb_story_record
                WHERE work_id=? AND chapter_index=?
                  AND category IN ({", ".join("?" for _ in projected_categories)})
                  AND json_extract(payload_json, '$.source_document_id') IS NOT NULL
                  AND json_extract(payload_json, '$.source_document_id') != ?
                """,
                (work_id, chapter_index, *projected_categories, document_id),
            )
    return counts


def drop_legacy_chapter_records(db: Any, work_id: str) -> dict:
    """Drop pre-artifact chapter records once an active chapter_memory exists."""
    removed = 0
    with db.transaction() as connection:
        scopes = connection.execute(
            """
            SELECT scope_key FROM kb_document
            WHERE work_id=? AND kind='chapter_memory' AND status='active'
              AND projection_status='done'
            """,
            (work_id,),
        ).fetchall()
        for row in scopes:
            match = re.match(r"chapter:(\d+)$", str(row["scope_key"] or ""))
            if not match:
                continue
            removed += connection.execute(
                """
                DELETE FROM kb_story_record
                WHERE work_id=? AND chapter_index=?
                  AND layer='evidence'
                  AND category IN ('scene','cognition','thread','state_delta')
                  AND json_extract(payload_json, '$.source_document_id') IS NULL
                """,
                (work_id, int(match.group(1))),
            ).rowcount
    return {"removed": removed}


def dedupe_story_records(db: Any, work_id: str) -> dict:
    removed = 0
    with db.transaction() as connection:
        rows = connection.execute(
            """
            SELECT id, category, chapter_index, payload_json
            FROM kb_story_record WHERE work_id=? AND layer='evidence'
            ORDER BY
                (json_extract(payload_json, '$.source_document_id') IS NULL),
                chapter_index IS NULL, chapter_index, created_at, id
            """,
            (work_id,),
        ).fetchall()
        seen: set[str] = set()
        duplicates: list[str] = []
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
            key = _story_record_key(
                row["category"], payload, row["chapter_index"],
            )
            if key in seen:
                duplicates.append(row["id"])
            else:
                seen.add(key)
        for record_id in duplicates:
            connection.execute(
                "DELETE FROM kb_story_record WHERE id=?", (record_id,),
            )
        removed = len(duplicates)
    return {"removed": removed, "kept": len(rows) - removed}


def canonical_entry_key(subject: str, predicate: str) -> str:
    return f"{str(subject).strip()}:{str(predicate).strip()}"


MODULE_NUMBER_TOKENS = frozenset(
    {
        "1", "2", "3", "4", "5", "6", "7", "8", "9", "10",
        "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
    }
)


MODULE_PREFIX_PATTERN = re.compile(
    r"^(?:模[块组]\s*)?(?:[0-9]+|[一二三四五六七八九十]+)\s*[、,，.。:：]\s*"
)


def module_token(module: str) -> str:
    """Return the bare module marker, e.g. "模块五" or "五、" -> "五"."""
    text = str(module or "").strip()
    for prefix in ("模块", "module", "Module", "MODULE"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    return text.strip("、.。:： ")


def normalize_entry_key(entry_key: str, module: str = "") -> str:
    """Force ``主体:字段`` and drop module prefixes models like to add.

    Canonical keys are the join of subject and predicate only; the module is
    stored in its own column. Models still emit keys such as ``七:故事线`` or
    ``模块五、唐三:境界``, which used to create a second row for an item that
    already existed. The module marker is recognized from the change's own
    ``module`` field or from a leading module number.
    """
    text = str(entry_key or "").strip().replace("：", ":")
    text = MODULE_PREFIX_PATTERN.sub("", text)
    parts = [part.strip() for part in text.split(":")]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    tokens = set(MODULE_NUMBER_TOKENS)
    token = module_token(module)
    if token:
        tokens.add(token)
    while len(parts) >= 2 and parts[0] in tokens:
        parts.pop(0)
    if len(parts) > 2:
        parts = [parts[0], ":".join(parts[1:])]
    return ":".join(parts)


def split_entry_key(entry_key: str, module: str = "") -> tuple[str, str]:
    key = normalize_entry_key(entry_key, module)
    if ":" not in key:
        return key, ""
    subject, predicate = key.split(":", 1)
    return subject, predicate


STATE_DIRECTION_LABELS = {
    "increase": "增加",
    "decrease": "减少",
    "set": "设为",
    "add": "获得",
    "remove": "失去",
}


def state_delta_value(delta: dict) -> str | None:
    """Readable canonical value for one chapter_memory state delta.

    ``to`` wins when present; ledger deltas (item/amount) have no target value,
    so they are rendered as a direction + quantity + name instead of being
    dropped. Purely qualitative changes ("身体结实了几分") carry neither, and
    fall back to the direction label so the state is still recorded with its
    evidence instead of disappearing.
    """
    target = delta.get("to")
    if target not in (None, ""):
        return str(target)
    item = str(delta.get("item") or "").strip()
    direction = str(delta.get("direction") or "").strip()
    if item:
        quantity = delta.get("quantity")
        return " ".join(
            str(part) for part in (direction, quantity, item)
            if part not in (None, "")
        )
    amount = delta.get("amount")
    if amount is not None:
        field = str(delta.get("field") or "").strip()
        return " ".join(
            str(part) for part in (direction, amount, field)
            if part not in (None, "")
        )
    if direction:
        return STATE_DIRECTION_LABELS.get(direction.lower(), direction)
    return None


def apply_state_deltas(
    db: Any, work_id: str, chapter_index: int, state_deltas: list | None,
    *, origin: str = "chapter_memory",
) -> dict:
    """Write chapter_memory state deltas into canonical without any model call."""
    changes: list[dict] = []
    skipped = 0
    for delta in state_deltas or []:
        if not isinstance(delta, dict):
            skipped += 1
            continue
        subject = str(delta.get("entity") or delta.get("subject") or "").strip()
        creditor = str(delta.get("creditor") or "").strip()
        predicate = str(
            delta.get("field") or delta.get("item")
            or (f"欠{creditor}" if creditor else "")
            or delta.get("target") or ""
        ).strip()
        value = state_delta_value(delta)
        if not (subject and predicate) or value is None:
            skipped += 1
            continue
        changes.append({
            # The key is built here rather than from source_delta so ledger and
            # debt deltas (which have no ``field``) get a meaningful predicate.
            "entry_key": canonical_entry_key(subject, predicate),
            "subject": subject,
            "predicate": predicate,
            "category": "fact",
            "info_type": "dynamic",
            "op": "upsert",
            "value": value,
            "evidence": delta.get("evidence"),
            "payload": {
                "subject": subject,
                "predicate": predicate,
                "value": value,
                "evidence": delta.get("evidence"),
                "delta_category": delta.get("category"),
            },
        })
    applied = {"applied": 0, "archived": 0, "deleted": 0}
    if changes:
        applied = apply_archive_changes(
            db, work_id, chapter_index, changes, origin=origin,
        )
    return {**applied, "skipped": skipped, "changes": len(changes)}


def apply_archive_changes(
    db: Any, work_id: str, chapter_index: int, changes: list[dict],
    *, origin: str = "archive_update",
    state_deltas: list[dict] | None = None,
) -> dict:
    """Apply canonical diff entries and keep an audit log."""
    applied = 0
    archived = 0
    deleted = 0
    with db.transaction() as connection:
        for change in changes:
            if not isinstance(change, dict):
                raise ValueError("change must be an object")
            module = str(change.get("module") or "").strip()
            subject = str(change.get("subject") or "").strip()
            predicate = str(change.get("predicate") or "").strip()
            entry_key = str(change.get("entry_key") or "").strip()
            source_delta = change.get("source_delta")
            if source_delta is not None and state_deltas is not None:
                try:
                    delta = state_deltas[int(source_delta)]
                except (ValueError, IndexError, TypeError) as exc:
                    raise ValueError(f"invalid source_delta: {source_delta}") from exc
                if not isinstance(delta, dict):
                    raise ValueError(f"source_delta {source_delta} is not an object")
                subject = str(delta.get("entity") or delta.get("subject") or "").strip()
                predicate = str(
                    delta.get("field") or delta.get("item")
                    or delta.get("creditor") or delta.get("target") or ""
                ).strip()
                if not (subject and predicate):
                    raise ValueError(f"source_delta {source_delta} has no entity/field")
                entry_key = canonical_entry_key(subject, predicate)
            if not entry_key:
                if not (module and subject and predicate):
                    raise ValueError("entry_key or module/subject/predicate is required")
                entry_key = canonical_entry_key(subject, predicate)
            entry_key = normalize_entry_key(entry_key, module)
            if not subject and not predicate and ":" in entry_key:
                subject, predicate = entry_key.split(":", 1)
            if not predicate:
                raise ValueError(f"entry_key must be 主体:字段, got {entry_key!r}")
            op = str(change.get("op") or "upsert")
            if op not in {"upsert", "archive", "delete"}:
                raise ValueError(f"unsupported op: {op}")
            info_type = str(change.get("info_type") or "history")
            payload = change.get("payload")
            if not isinstance(payload, dict):
                payload = {
                    key: change[key]
                    for key in ("subject", "predicate", "value", "evidence", "status")
                    if key in change
                }
            payload.setdefault("subject", subject)
            payload.setdefault("predicate", predicate)
            if source_delta is not None and state_deltas is not None:
                delta = state_deltas[int(source_delta)]
                payload.setdefault("value", delta.get("to"))
                payload.setdefault("evidence", delta.get("evidence"))
            evidence = str(change.get("evidence") or payload.get("evidence") or "")
            row = connection.execute(
                """
                SELECT * FROM kb_story_record
                WHERE work_id=? AND layer='canonical' AND entry_key=?
                """,
                (work_id, entry_key),
            ).fetchone()
            before = json.loads(row["payload_json"]) if row else None
            if row and row["chapter_index"] is not None and chapter_index < row["chapter_index"]:
                raise ValueError(
                    f"stale change for {entry_key}: {chapter_index} < {row['chapter_index']}"
                )
            after = None
            if op == "delete":
                if row is not None:
                    connection.execute("DELETE FROM kb_story_record WHERE id=?", (row["id"],))
                deleted += int(row is not None)
            elif op == "archive":
                if row is not None:
                    archived_payload = {**(before or {}), "status": "archived"}
                    connection.execute(
                        """
                        UPDATE kb_story_record
                        SET payload_json=?, chapter_index=?, revision=revision+1,
                            status='archived', origin=?
                        WHERE id=?
                        """,
                        (
                            json.dumps(archived_payload, ensure_ascii=False),
                            chapter_index, origin, row["id"],
                        ),
                    )
                    after = archived_payload
                    archived += 1
            else:
                category = str(
                    change.get("category") or (row["category"] if row else "fact")
                )
                if row is None:
                    connection.execute(
                        """
                        INSERT INTO kb_story_record(
                            id, work_id, chapter_index, category, payload_json,
                            entry_key, layer, module, info_type, origin,
                            revision, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'canonical', ?, ?, ?, 1, 'active', ?)
                        """,
                        (
                            uuid.uuid4().hex, work_id, chapter_index, category,
                            json.dumps(payload, ensure_ascii=False), entry_key,
                            module or None, info_type, origin, _now(),
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE kb_story_record
                        SET payload_json=?, chapter_index=?, category=?, module=?,
                            info_type=?, origin=?, revision=revision+1, status='active'
                        WHERE id=?
                        """,
                        (
                            json.dumps(payload, ensure_ascii=False), chapter_index,
                            category, module or None, info_type, origin, row["id"],
                        ),
                    )
                after = payload
                applied += 1
            connection.execute(
                """
                INSERT INTO kb_archive_change(
                    id, work_id, chapter_index, entry_key, op, module,
                    info_type, before_json, after_json, evidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex, work_id, chapter_index, entry_key, op,
                    module or None,
                    # Mark replayed writes so a second replay does not replay
                    # its own output on top of the original parse.
                    f"{info_type}|replay" if origin == "replay" else info_type,
                    json.dumps(before, ensure_ascii=False) if before is not None else None,
                    json.dumps(after, ensure_ascii=False) if after is not None else None,
                    evidence, _now(),
                ),
            )
    return {"applied": applied, "archived": archived, "deleted": deleted}


KEY_MATCH_SUFFIXES = (
    "的秘密", "秘密", "危机", "之行", "事件", "计划", "问题", "约定",
    "悬念", "线", "功法", "魂技", "技能", "手法", "武魂", "之术",
    "理论", "规则", "书籍", "手稿", "笔记", "宝录", "秘籍", "总纲",
    "图谱", "药典",
)
KEY_MATCH_ORDINALS = set("一二三四五六七八九十百千万1234567890前后左右上下初高顶")
# Namespaces whose keys are free-form phrases and therefore drift across
# chapters. char is a closed slot list and rel keys are character names, so
# neither is ever merged by string similarity.
KEY_MATCH_NS = {"ability", "asset", "thread", "cog", "rule", "map"}
# Threads drift in wording but are few and long-lived, so they are compared
# strictly: a loose threshold collapsed ten chapters of distinct threads into
# one during the first measurement.
KEY_MATCH_THRESHOLDS = {"thread": 0.80, "cog": 0.75}
KEY_MATCH_BIGRAM_FLOOR = 0.60
KEY_MATCH_MAX_LENGTH_DELTA = 2


def _clean_for_match(value: str) -> str:
    text = re.sub(r"[《》【】\[\]()（）\s·:：]", "", str(value or ""))
    for suffix in KEY_MATCH_SUFFIXES:
        if text.endswith(suffix) and len(text) - len(suffix) >= 2:
            return text[: -len(suffix)]
    return text


def _has_ordinal_conflict(left: str, right: str) -> bool:
    left_ordinals = {char for char in left if char in KEY_MATCH_ORDINALS}
    right_ordinals = {char for char in right if char in KEY_MATCH_ORDINALS}
    return bool(left_ordinals or right_ordinals) and left_ordinals != right_ordinals


def _bigram_dice(left: str, right: str) -> float:
    if len(left) < 2 or len(right) < 2:
        return 0.0
    left_bigrams = {left[index: index + 2] for index in range(len(left) - 1)}
    right_bigrams = {right[index: index + 2] for index in range(len(right) - 1)}
    return 2 * len(left_bigrams & right_bigrams) / (
        len(left_bigrams) + len(right_bigrams)
    )


def _dice_similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if len(left) >= 2 and len(right) >= 2 and (left in right or right in left):
        return 0.85
    left_chars, right_chars = set(left), set(right)
    char_dice = 2 * len(left_chars & right_chars) / (len(left_chars) + len(right_chars))
    if len(left) < 2 or len(right) < 2:
        return char_dice
    return 0.4 * char_dice + 0.6 * _bigram_dice(left, right)


def resolve_canonical_key(
    ns: str, raw_key: str, existing_keys: list[str],
    *, alias_map: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """Align a freshly extracted key with the name already stored.

    Returns ``(key, merged)``. Three guards keep the merge from eating the book:
    ordinal words must agree ("第一魂环" never merges with "第二魂环"), only
    free-form namespaces are compared by string similarity at all, and two names
    whose lengths differ a lot or whose bigrams barely overlap are never merged
    even if their characters do.
    """
    raw_key = str(raw_key or "").strip()
    alias_map = alias_map or {}
    if raw_key in alias_map:
        return alias_map[raw_key], True
    if not raw_key or raw_key in existing_keys:
        return raw_key, False
    if ns not in KEY_MATCH_NS:
        return raw_key, False
    threshold = KEY_MATCH_THRESHOLDS.get(ns, 0.70)
    clean_new = _clean_for_match(raw_key)
    best_key, best_score = raw_key, 0.0
    for candidate in existing_keys:
        clean_candidate = _clean_for_match(candidate)
        if _has_ordinal_conflict(clean_new, clean_candidate):
            continue
        # A clean containment ("双生武魂" inside a longer phrasing) is strong
        # evidence on its own; otherwise the shapes must be comparable.
        contained = (
            (len(clean_new) >= 3 and clean_new in clean_candidate)
            or (len(clean_candidate) >= 3 and clean_candidate in clean_new)
        )
        if not contained:
            if abs(len(clean_new) - len(clean_candidate)) > KEY_MATCH_MAX_LENGTH_DELTA:
                continue
            if _bigram_dice(clean_new, clean_candidate) < KEY_MATCH_BIGRAM_FLOOR:
                continue
        score = _dice_similarity(clean_new, clean_candidate)
        if score > best_score:
            best_key, best_score = candidate, score
    if best_score >= threshold:
        return best_key, True
    return raw_key, False


def list_canonical_keys(db: Any, work_id: str) -> dict[str, list[str]]:
    """Existing canonical keys grouped by namespace, for lexicon matching."""
    grouped: dict[str, list[str]] = {}
    for record in list_story_records(
        db, work_id, layer="canonical", status="active",
    ):
        parts = str(record["entry_key"] or "").split(":", 2)
        if len(parts) == 3:
            grouped.setdefault(parts[0], []).append(parts[2])
    return grouped


def entity_alias_map(db: Any, work_id: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for entity in list_entities(db, work_id):
        canonical = str(entity.get("canonical_name") or "").strip()
        if not canonical:
            continue
        for alias in entity.get("aliases") or []:
            alias = str(alias).strip()
            if alias and alias != canonical:
                mapping[alias] = canonical
    return mapping


# Only identity accumulates; every other char slot is a scalar snapshot.
COLLECTION_SLOT_KEYS = {"identity"}
IDENTITY_MEMBER_CAP = 6
IDENTITY_ROOT_SLOTS = 2
IDENTITY_CORE_NOUNS = (
    "唐门", "外门", "内门", "工读生", "舍长", "弟子", "村民", "魂师",
    "学生", "学徒", "学员", "传人", "少主", "长老", "铁匠", "村长",
)
TRANSIENT_MEMBER_HINTS = ("明日", "即将", "暂时", "当前", "自任", "兼", "临时")
# Chores and wages are not identities; keeping them filled the slot with noise
# such as "负责打扫操场南边花园" or "每天十个铜魂币".
IDENTITY_NOISE_HINTS = (
    "铜魂币", "金币", "银币", "工钱", "薪水", "月钱", "每日", "每天",
    "打扫", "负责", "杂役", "打杂", "看门", "跑腿", "做饭", "洗衣",
)
# Same school, three spellings: collapse before comparison.
IDENTITY_CANONICAL_REWRITES = (
    ("诺丁城初级魂师学院", "诺丁学院"),
    ("诺丁初级魂师学院", "诺丁学院"),
    ("史莱克皇家学院", "史莱克学院"),
)
# A status that lasts one chapter is scenery, not state. It must never be
# stored, otherwise the slot fills with "脱力" / "疲惫" over hundreds of chapters.
TRANSIENT_STATUS_WORDS = {
    "脱力", "疲惫", "酸麻", "双臂酸麻", "气喘", "饥饿", "长高", "震惊",
    "愤怒", "疑惑", "清醒", "内力消耗", "魂力消耗", "虚弱", "喘气",
    "惊喜", "惊讶", "紧张", "兴奋", "发呆", "沉默", "尴尬",
}
# Markers that make a status worth keeping (injury, ailment, binding).
PERSISTENT_STATUS_MARKERS = (
    "伤", "毒", "残", "断", "疤", "病", "盲", "瘫", "封印", "诅咒",
    "魂骨", "失去", "废", "昏迷", "失明", "断臂", "咬", "血", "痛",
)


def _rewrite_identity_name(value: str) -> str:
    text = str(value or "").strip()
    for source, target in IDENTITY_CANONICAL_REWRITES:
        text = text.replace(source, target)
    return text


def _is_transient_status(value: str) -> bool:
    """True for a one-chapter body/mood blip that must not enter the archive."""
    text = str(value or "").strip()
    if not text:
        return True
    if text in TRANSIENT_STATUS_WORDS:
        return True
    if any(marker in text for marker in PERSISTENT_STATUS_MARKERS):
        return False
    # Short labels with no persistence marker ("脱力", "疲惫") are transient.
    return len(text) <= 4


# "体力与状态完好" / "已恢复正常" / "身体无碍" all mean the same thing.
STATUS_HEALTHY_HINTS = ("完好", "恢复", "无碍", "无恙", "如常", "无伤")
STATUS_HEALTHY = "状态完好"
# Battle choreography inside a status string is a scene beat, not a state.
STATUS_ACTION_VERBS = ("踢", "击", "斩", "杀", "轰", "喷", "扔", "砸", "抽", "打飞")


def normalize_status(value: str) -> str:
    """Collapse health statements to 状态完好 and strip single-fight actions.

    "战斗状态凌厉，未催内力即一脚踢昏凌风，体力与状态完好" becomes 状态完好: the
    choreography clause is dropped and the health statement is generic. Injury
    or poison markers win over the healthy hints, so "右腿被咬穿，状态完好" keeps
    the wound.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    has_wound = any(marker in text for marker in PERSISTENT_STATUS_MARKERS)
    if not has_wound and any(hint in text for hint in STATUS_HEALTHY_HINTS):
        return STATUS_HEALTHY
    clauses = [
        clause.strip()
        for clause in re.split(r"[，,；;]", text)
        if clause.strip()
    ]
    kept = [
        clause for clause in clauses
        if not any(verb in clause for verb in STATUS_ACTION_VERBS)
    ]
    kept_text = "，".join(kept).strip()
    return kept_text or STATUS_HEALTHY


def _is_noise_identity(value: str) -> bool:
    return any(hint in value for hint in IDENTITY_NOISE_HINTS)


def _strip_transient_member(value: str) -> str:
    """Drop parenthetical time/manner modifiers so members can be compared."""
    def replace(match: re.Match) -> str:
        inner = match.group(1)
        if any(hint in inner for hint in TRANSIENT_MEMBER_HINTS):
            return ""
        return match.group(0)

    text = re.sub(r"[（(]([^（）()]*)[）)]", replace, str(value or ""))
    return text.strip()


def _strip_trailing_parenthetical(value: str) -> str:
    """Drop trailing "（明日入学）"-style modifiers before comparing names."""
    text = str(value or "").strip()
    while True:
        stripped = re.sub(r"[（(][^（）()]*[）)]\s*$", "", text).strip()
        if stripped == text or not stripped:
            return text
        text = stripped


# "含甩手箭等入门手法" / "包括袖箭、机括" — generic Chinese enumeration markers.
ENUMERATION_TRIGGERS = ("含", "包括", "另有", "分为")
ENUMERATION_TAIL = ("等", "之类", "等等", "入门手法", "手法", "招式", "技能")
SUB_ITEM_MAX_ITEMS = 4
SUB_ITEM_MIN_LEN = 2
SUB_ITEM_MAX_LEN = 8


def extract_sub_item_names(value: str) -> list[str]:
    """Harvest child names from an enumeration inside a parent's description.

    Purely structural: it keys off Chinese enumeration markers, so it works for
    any book. Tokens that are too long to be a name are dropped.
    """
    text = str(value or "")
    names: list[str] = []
    for trigger in ENUMERATION_TRIGGERS:
        for match in re.finditer(re.escape(trigger) + r"([^，。；;：:]{2,40})", text):
            chunk = match.group(1)
            # Only a real list counts: a separator or 等 has to be present,
            # otherwise "含之可穿毒阵" would be harvested as a child name.
            has_list = bool(re.search(r"[、和与]", chunk)) or "等" in chunk
            if not has_list and trigger not in ("另有", "包括"):
                continue
            for token in re.split(r"[、，,和与／/]", chunk):
                token = token.strip()
                for tail in ENUMERATION_TAIL:
                    token = token.split(tail)[0].strip()
                if not token or token[0] in "之的可适能以为如其则":
                    continue
                if any(verb in token for verb in ("可", "需", "能", "为", "是", "使", "令")):
                    continue
                if SUB_ITEM_MIN_LEN <= len(token) <= SUB_ITEM_MAX_LEN and token not in names:
                    names.append(token)
    return names[:SUB_ITEM_MAX_ITEMS]


def _same_identity_member(left: str, right: str) -> bool:
    """True when two identity members describe the same standing.

    A single shared noun is not enough: "唐门外门弟子" and "玉小刚亲传弟子"
    both end in 弟子 but are different identities. Substring containment, a
    Dice score of 0.60 or two shared core nouns mean the same standing.
    """
    clean_left = _rewrite_identity_name(_strip_trailing_parenthetical(left))
    clean_right = _rewrite_identity_name(_strip_trailing_parenthetical(right))
    if not clean_left or not clean_right:
        return False
    if clean_left == clean_right:
        return True
    if clean_left in clean_right or clean_right in clean_left:
        return True
    if _dice_similarity(clean_left, clean_right) >= 0.60:
        return True
    shared = [noun for noun in IDENTITY_CORE_NOUNS
              if noun in clean_left and noun in clean_right]
    return len(shared) >= 2


def merge_identity_members(
    members: list[str], incoming: list[str], *, op: str = "add",
) -> tuple[list[str], list[str]]:
    """Union identity members with root protection and LRU eviction.

    The first two members are the character's roots (唐门弟子转世, 唐昊之子) and
    are never dropped; later stage identities rotate out oldest-first so a
    five-hundred-chapter protagonist does not keep "诺丁学院工读生" forever.
    """
    current = [
        _rewrite_identity_name(_strip_trailing_parenthetical(item))
        for item in members
    ]
    changes: list[str] = []
    for raw in incoming:
        candidate = _rewrite_identity_name(_strip_trailing_parenthetical(raw))
        if not candidate:
            continue
        if _is_noise_identity(candidate):
            changes.append(f"!{candidate}(杂活/薪资不入身份)")
            continue
        match_index = next(
            (index for index, existing in enumerate(current)
             if _same_identity_member(existing, candidate)),
            None,
        )
        if op == "remove":
            if match_index is not None and match_index >= IDENTITY_ROOT_SLOTS:
                current.pop(match_index)
                changes.append(f"-{candidate}")
            elif match_index is not None:
                changes.append(f"={candidate}(根骨身份不可移除)")
            continue
        if match_index is None:
            current.append(candidate)
            changes.append(f"+{candidate}")
        else:
            existing = current[match_index]
            # Keep the longer spelling: it carries the real institution name.
            if len(candidate) > len(existing):
                current[match_index] = candidate
                changes.append(f"~{existing}->{candidate}")
    dropped_count = len(current) - IDENTITY_MEMBER_CAP
    if dropped_count > 0:
        # Keep the pinned roots, evict the oldest stage identities after them.
        roots = current[:IDENTITY_ROOT_SLOTS]
        stages = current[IDENTITY_ROOT_SLOTS:]
        dropped = stages[:dropped_count]
        current = roots + stages[dropped_count:]
        changes.extend(f"-{item}(LRU 淘汰)" for item in dropped)
    return current, changes


def _split_members(value: str) -> list[str]:
    """Split a member list without breaking parenthetical groups.

    "七舍舍长（自任、兼老大）" must stay one member; splitting on every comma
    produced "七舍舍长（自任" plus "兼老大）" in the first fifty-chapter run.
    """
    parts: list[str] = []
    buffer: list[str] = []
    depth = 0
    for char in str(value or ""):
        if char in "（(":
            depth += 1
        elif char in "）)":
            depth = max(0, depth - 1)
        if char in "、,，;" and depth == 0:
            parts.append("".join(buffer).strip())
            buffer = []
            continue
        buffer.append(char)
    parts.append("".join(buffer).strip())
    return [part for part in parts if part]


def put_semantic_map(
    db: Any, work_id: str, entries: list[dict], *, source: str = "llm",
) -> int:
    """Persist per-book semantic alignment results for replay-time lookup."""
    written = 0
    with db.transaction() as connection:
        for entry in entries:
            src_ns = str(entry.get("src_ns") or "").strip()
            src_key = str(entry.get("src_key") or "").strip()
            op_type = str(entry.get("op_type") or "").strip()
            if not (src_ns and src_key and op_type):
                continue
            connection.execute(
                """
                INSERT INTO kb_semantic_map(
                    work_id, src_ns, sub, src_key, op_type, dst_ns, dst_key,
                    parent_key, related_keys_json, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(work_id, src_ns, sub, src_key, op_type) DO UPDATE SET
                    dst_ns=excluded.dst_ns, dst_key=excluded.dst_key,
                    parent_key=excluded.parent_key,
                    related_keys_json=excluded.related_keys_json,
                    source=excluded.source
                """,
                (
                    work_id, src_ns, str(entry.get("sub") or "*"), src_key, op_type,
                    str(entry.get("dst_ns") or "") or None,
                    str(entry.get("dst_key") or "") or None,
                    str(entry.get("parent_key") or "") or None,
                    json.dumps(list(entry.get("related_keys") or []), ensure_ascii=False),
                    source, _now(),
                ),
            )
            written += 1
    return written


def load_semantic_map(db: Any, work_id: str) -> dict[tuple[str, str, str], dict]:
    """Load the alignment table keyed by (ns, sub, key); "*" acts as a wildcard.

    One key can carry several operations (a manual alias *and* a structural
    related_keys row). They must merge, not overwrite: the transforming op wins
    and every related key is unioned, otherwise whichever row happened to load
    last would silently disable the other.
    """
    table: dict[tuple[str, str, str], dict] = {}
    transforms = {"alias", "sub_item", "re_route"}
    with db.connection() as connection:
        rows = connection.execute(
            "SELECT * FROM kb_semantic_map WHERE work_id=?", (work_id,),
        ).fetchall()
    for row in rows:
        slot = (row["src_ns"], row["sub"], row["src_key"])
        entry = table.setdefault(slot, {
            "op_type": "",
            "dst_ns": None,
            "dst_key": None,
            "parent_key": None,
            "related_keys": [],
        })
        op = str(row["op_type"] or "")
        if op in transforms and not entry["op_type"]:
            entry.update({
                "op_type": op,
                "dst_ns": row["dst_ns"],
                "dst_key": row["dst_key"],
                "parent_key": row["parent_key"],
            })
        elif op == "related_keys" and not entry["op_type"]:
            entry["op_type"] = "related_keys"
        related = json.loads(row["related_keys_json"] or "[]")
        if related:
            entry["related_keys"] = sorted(
                set(entry["related_keys"]) | set(related)
            )
    return table


def lookup_semantic(
    table: dict[tuple[str, str, str], dict], ns: str, sub: str, key: str,
) -> dict | None:
    return (
        table.get((ns, sub, key))
        or table.get((ns, "*", key))
        or table.get((ns, sub, "*"))
        or None
    )


def attach_related_keys(db: Any, work_id: str, *, limit: int = 6) -> int:
    """Link rows that share a subject or that name each other in their text.

    Book-agnostic: a thread's ``who`` points at those characters, and a row
    whose text names another row's key gets a link. Nothing here is hard-coded
    per novel.
    """
    rows = [
        row for row in list_story_records(db, work_id, layer="canonical")
        if row.get("status") == "active"
    ]
    # A name can belong to several subjects, so keep every candidate and pick
    # by subject match first: 唐三's 玄玉手 must not link to 吉祥's 玄玉手.
    index: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        parts = str(row["entry_key"]).split(":", 2)
        if len(parts) == 3:
            index.setdefault(parts[2], []).append((parts[1], row["entry_key"]))

    def pick(name: str, subject: str, prefixes: tuple[str, ...]) -> str | None:
        candidates = [
            (sub, key) for sub, key in index.get(name, [])
            if key.startswith(prefixes)
        ]
        for sub, key in candidates:
            if sub == subject:
                return key
        return None

    linked = 0
    for row in rows:
        ns = str(row.get("module") or "")
        if ns not in {"asset", "ability", "cog", "thread", "rel"}:
            continue
        payload = row.get("payload") or {}
        parts = str(row["entry_key"]).split(":", 2)
        subject = parts[1] if len(parts) == 3 else ""
        related: set[str] = set(payload.get("related_keys") or [])
        if ns == "thread":
            who = str(payload.get("who") or "")
            for name in re.split(r"[、，,和与／/]", who):
                name = name.strip()
                if not name:
                    continue
                for sub, key in index.get(name, []):
                    if key.startswith("char:"):
                        related.add(key)
        text = str(payload.get("value") or "")
        for name in index:
            if len(name) < 2 or name == subject or name not in text:
                continue
            key = pick(name, subject, ("ability:", "asset:"))
            if key:
                related.add(key)
        related.discard(row["entry_key"])
        related_list = sorted(related)[:limit]
        if not related_list:
            continue
        if related_list == list(payload.get("related_keys") or []):
            continue
        new_payload = dict(payload)
        new_payload["related_keys"] = related_list
        with db.transaction() as connection:
            connection.execute(
                "UPDATE kb_story_record SET payload_json=? WHERE id=?",
                (json.dumps(new_payload, ensure_ascii=False), row["id"]),
            )
        linked += 1
    return linked


def _has_explicit_marker(name: str) -> bool:
    """True when a name is explicitly marked as an entity, not a description."""
    text = str(name or "").strip()
    if re.search(r"第[零一二三四五六七八九十百千\d]+(魂技|魂环|技能|考|关|式)", text):
        return True
    return bool(re.search(r"[【《](.+?)[》】]", text))


def fold_mentioned_children(
    db: Any, work_id: str, *, namespaces: tuple[str, ...] = ("ability", "asset"),
) -> dict:
    """Mount skills/items that a parent's own text enumerates as ``sub_items``.

    Book-agnostic: if row A's value names two or more other keys of the same
    subject ("玄玉手、紫极魔瞳、控鹤擒龙…五种基础"), those rows become children of A
    and are archived, so the top level converges without losing their detail.
    """
    rows = [
        row for row in list_story_records(db, work_id, layer="canonical")
        if row.get("status") == "active" and str(row.get("module") or "") in namespaces
    ]
    all_keys = {
        parts[2]
        for parts in (
            str(item["entry_key"]).split(":", 2)
            for item in list_story_records(db, work_id, layer="canonical")
        )
        if len(parts) == 3
    }
    by_subject: dict[tuple[str, str], list] = {}
    for row in rows:
        parts = str(row["entry_key"]).split(":", 2)
        if len(parts) != 3:
            continue
        by_subject.setdefault((parts[0], parts[1]), []).append((parts[2], row))
    folded = 0
    merged_parents = 0
    for (_ns, subject), items in by_subject.items():
        keys = {key for key, _row in items}
        for key, row in items:
            payload = row.get("payload") or {}
            text = str(payload.get("value") or "")
            mentioned = [
                other for other in keys
                if other != key and len(other) >= 2 and other in text
            ]
            if len(mentioned) < 2:
                # No sibling key is named; only mount a child that is either a
                # real key elsewhere in the library or carries an explicit
                # marker (第X魂技 / 【】/《》). Plain descriptive nouns from a
                # sentence must never become sub_items.
                named = [
                    name for name in extract_sub_item_names(text)
                    if name != key and name not in keys
                    and (name in all_keys or _has_explicit_marker(name))
                ]
                existing_subs = payload.get("sub_items") or {}
                fresh = [name for name in named if name not in existing_subs]
                if fresh:
                    sub_items = dict(existing_subs)
                    for name in fresh:
                        sub_items[name] = {"val": text, "chapter": row.get("chapter_index")}
                    core = str(payload.get("core_value") or text)
                    detail = "；".join(
                        f"【{name}】{item.get('val')}"
                        for name, item in sub_items.items()
                    )
                    new_payload = dict(payload)
                    new_payload["core_value"] = core
                    new_payload["sub_items"] = sub_items
                    new_payload["value"] = f"{core}（子项：{detail}）"
                    with db.transaction() as connection:
                        connection.execute(
                            "UPDATE kb_story_record SET payload_json=? WHERE id=?",
                            (json.dumps(new_payload, ensure_ascii=False), row["id"]),
                        )
                    merged_parents += 1
                continue
            sub_items = dict(payload.get("sub_items") or {})
            archived = []
            for other in mentioned:
                child = next(item for name, item in items if name == other)
                if child.get("status") != "active":
                    continue
                child_payload = child.get("payload") or {}
                sub_items[other] = {
                    "val": str(child_payload.get("core_value") or child_payload.get("value") or ""),
                    "chapter": child.get("chapter_index"),
                    "folded_from": child["entry_key"],
                }
                archived.append(child)
            if not archived:
                continue
            core = str(payload.get("core_value") or text)
            detail = "；".join(
                f"【{name}】{item.get('val')}"
                for name, item in sub_items.items()
            )
            new_payload = dict(payload)
            new_payload["core_value"] = core
            new_payload["sub_items"] = sub_items
            new_payload["value"] = f"{core}（子项：{detail}）"
            new_payload["folded_keys"] = sorted(
                {*(payload.get("folded_keys") or []),
                 *(child["entry_key"] for child in archived)}
            )
            with db.transaction() as connection:
                connection.execute(
                    "UPDATE kb_story_record SET payload_json=? WHERE id=?",
                    (json.dumps(new_payload, ensure_ascii=False), row["id"]),
                )
                for child in archived:
                    connection.execute(
                        "UPDATE kb_story_record SET status='archived' WHERE id=?",
                        (child["id"],),
                    )
                    connection.execute(
                        """
                        INSERT INTO kb_archive_change(
                            id, work_id, chapter_index, entry_key, op, module,
                            info_type, before_json, after_json, evidence, created_at
                        ) VALUES (?, ?, ?, ?, 'archive', ?, ?, ?, NULL, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex, work_id, child.get("chapter_index"),
                            child["entry_key"], child.get("module"),
                            child.get("info_type"),
                            json.dumps(child.get("payload") or {}, ensure_ascii=False),
                            f"folded into {row['entry_key']}", _now(),
                        ),
                    )
            folded += len(archived)
            merged_parents += 1
    return {"parents": merged_parents, "folded": folded}


def merge_detail_payload(
    before: dict, incoming: dict, *,
    chapter_index: int, sub_item: str | None = None,
    sub_items_found: list[str] | None = None,
) -> dict:
    """Aggregate detail instead of overwriting a parent skill or item.

    Three shapes are supported:

    * ``sub_items_found`` — the alignment pass declared that this chapter's text
      mentions concrete techniques of the parent ("甩手箭", "地字一百零八招").
      Each becomes a child entry, keyed by its own name.
    * ``sub_item`` — the row itself *is* a child technique being mounted.
    * neither — the row is one chapter's use of the parent ("本章弹出三颗小石子").
      It is recorded in ``applications`` / ``last_application`` so the mechanism
      and the history are never lost.
    """
    core = str(
        before.get("core_value") or before.get("value") or incoming.get("value") or ""
    )
    sub_items = dict(before.get("sub_items") or {})
    payload = {**before, **incoming}
    payload["core_value"] = core
    value = str(incoming.get("value") or "").strip()
    for name in sub_items_found or []:
        if not name:
            continue
        sub_items[str(name)] = {"val": value, "chapter": chapter_index}
    if sub_item and value:
        sub_items[sub_item] = {"val": value, "chapter": chapter_index}
    elif value and value != core and not sub_items_found:
        payload["last_application"] = {"val": value, "chapter": chapter_index}
        history = list(before.get("applications") or [])
        history.append({"chapter": chapter_index, "val": value})
        payload["applications"] = history[-8:]
    if sub_items:
        payload["sub_items"] = sub_items
        detail = "；".join(
            f"【{name}】{item.get('val')}"
            for name, item in sub_items.items()
        )
        payload["value"] = f"{core}（子项：{detail}）"
    else:
        payload["value"] = core
    return payload


def apply_canonical_rows(
    db: Any, work_id: str, chapter_index: int, rows: list[dict],
    *, origin: str = "chapter_unified", allow_stale: bool = False,
) -> dict:
    """Write unified five-tuple rows, honouring scalar vs collection slots.

    ``identity`` accumulates members (deduplicated, capped), while every other
    char slot is a scalar snapshot: an expired "脱力" from chapter 12 must not
    sit next to a fresh state in chapter 50. The namespace is also written to
    the ``module`` column so SQL can filter without parsing JSON.
    """
    applied = 0
    archived = 0
    deleted = 0
    merged = 0
    stale_skipped = 0
    with db.transaction() as connection:
        for row in rows:
            entry_key = str(row.get("entry_key") or "").strip()
            if not entry_key:
                raise ValueError("entry_key is required")
            unified = row.get("_unified") or {}
            ns = str(unified.get("ns") or "")
            op = str(unified.get("op") or "set")
            payload = dict(row.get("payload") or {})
            existing = connection.execute(
                """
                SELECT * FROM kb_story_record
                WHERE work_id=? AND layer='canonical' AND entry_key=?
                """,
                (work_id, entry_key),
            ).fetchone()
            before = json.loads(existing["payload_json"]) if existing else None
            if (
                existing and existing["chapter_index"] is not None
                and chapter_index < existing["chapter_index"]
            ):
                if allow_stale:
                    # Backfilling an older chapter must not roll newer state
                    # back; keep the newer value and record the skip.
                    stale_skipped += 1
                    continue
                raise ValueError(
                    f"stale change for {entry_key}: {chapter_index} < "
                    f"{existing['chapter_index']}"
                )
            collection = (
                ns == "char"
                and str(unified.get("key") or "") in COLLECTION_SLOT_KEYS
                and op in {"add", "remove", "set"}
            )
            if collection:
                members = list((before or {}).get("members") or [])
                if op == "set":
                    # A "set" on a collection means "this is the whole new set":
                    # split it, so one long value never becomes a single member.
                    members = []
                incoming = _split_members(str(unified.get("val") or ""))
                members, member_changes = merge_identity_members(
                    members, incoming, op="remove" if op == "remove" else "add",
                )
                for change in member_changes:
                    payload.setdefault("member_log", []).append(change)
                # Overlay books must know what the fanon deleted from canon.
                removed = list((before or {}).get("removed_members") or [])
                if op == "remove":
                    removed = sorted(set(removed) | set(incoming))
                elif op == "add":
                    removed = [item for item in removed if item not in incoming]
                if removed:
                    payload["removed_members"] = removed
                if not members:
                    if existing is not None:
                        connection.execute(
                            "DELETE FROM kb_story_record WHERE id=?", (existing["id"],),
                        )
                        deleted += 1
                    continue
                payload["members"] = members
                payload["value"] = "、".join(members)
                merged += 1
            elif ns == "char" and str(unified.get("key") or "") == "status":
                payload["value"] = normalize_status(str(unified.get("val") or ""))
            elif ns in {"ability", "asset"} and existing is not None:
                # Never let a single-chapter application overwrite the core
                # mechanism: sub-techniques accumulate, applications are logged.
                payload = merge_detail_payload(
                    before or {}, payload,
                    chapter_index=chapter_index,
                    sub_item=str(unified.get("sub_item") or "") or None,
                    sub_items_found=list(unified.get("sub_items_found") or []),
                )
                merged += 1
            related = unified.get("related_keys") or []
            if related:
                current = list((before or {}).get("related_keys") or [])
                payload["related_keys"] = sorted(
                    {str(item) for item in [*current, *related] if str(item).strip()}
                )
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO kb_story_record(
                        id, work_id, chapter_index, category, payload_json,
                        entry_key, layer, module, info_type, origin,
                        revision, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'canonical', ?, ?, ?, 1, 'active', ?)
                    """,
                    (
                        uuid.uuid4().hex, work_id, chapter_index,
                        str(row.get("category") or "fact"),
                        json.dumps(payload, ensure_ascii=False), entry_key,
                        ns or row.get("module"),
                        str(row.get("info_type") or "dynamic"),
                        origin, _now(),
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE kb_story_record
                    SET payload_json=?, chapter_index=?, category=?, module=?,
                        info_type=?, origin=?, revision=revision+1, status='active'
                    WHERE id=?
                    """,
                    (
                        json.dumps(payload, ensure_ascii=False), chapter_index,
                        str(row.get("category") or existing["category"]),
                        ns or row.get("module") or existing["module"],
                        str(row.get("info_type") or existing["info_type"] or "dynamic"),
                        origin, existing["id"],
                    ),
                )
            connection.execute(
                """
                INSERT INTO kb_archive_change(
                    id, work_id, chapter_index, entry_key, op, module,
                    info_type, before_json, after_json, evidence, created_at
                ) VALUES (?, ?, ?, ?, 'upsert', ?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex, work_id, chapter_index, entry_key,
                    row.get("module"), str(row.get("info_type") or "dynamic"),
                    json.dumps(before, ensure_ascii=False) if before is not None else None,
                    json.dumps(payload, ensure_ascii=False),
                    str(row.get("evidence") or ""), _now(),
                ),
            )
            applied += 1
    return {
        "applied": applied, "archived": archived,
        "deleted": deleted, "merged": merged,
        "stale_skipped": stale_skipped,
    }


def list_archive_changes(
    db: Any, work_id: str, *, chapter_index: int | None = None,
) -> list[dict]:
    query = "SELECT * FROM kb_archive_change WHERE work_id=?"
    params: list[Any] = [work_id]
    if chapter_index is not None:
        query += " AND chapter_index=?"
        params.append(chapter_index)
    query += " ORDER BY created_at, id"
    with db.connection() as connection:
        rows = connection.execute(query, params).fetchall()
    return [
        {
            "id": row["id"],
            "chapter_index": row["chapter_index"],
            "entry_key": row["entry_key"],
            "op": row["op"],
            "module": row["module"],
            "info_type": row["info_type"],
            "before": json.loads(row["before_json"]) if row["before_json"] else None,
            "after": json.loads(row["after_json"]) if row["after_json"] else None,
            "evidence": row["evidence"],
        }
        for row in rows
    ]


_REPLAY_CACHE: dict[tuple, list[dict]] = {}
_REPLAY_CACHE_LIMIT = 8


def _remap_entry_key(table: dict, entry_key: str) -> str:
    """Apply alias / sub_item alignment to a raw change-log key."""
    parts = str(entry_key or "").split(":", 2)
    if len(parts) != 3 or not table:
        return entry_key
    ns, subject, name = parts
    mapped = lookup_semantic(table, ns, subject, name)
    if not mapped:
        return entry_key
    op_type = str(mapped.get("op_type") or "")
    if op_type == "alias" and mapped.get("dst_key"):
        return f"{ns}:{subject}:{mapped['dst_key']}"
    if op_type == "sub_item" and mapped.get("parent_key"):
        return f"{ns}:{subject}:{mapped['parent_key']}"
    if op_type == "re_route" and mapped.get("dst_key"):
        dst_ns = str(mapped.get("dst_ns") or ns)
        return f"{dst_ns}:{subject}:{mapped['dst_key']}"
    return entry_key


def _canonical_entries_from_changes(
    db: Any, work_id: str, at_chapter: int,
) -> list[dict]:
    """Replay the change log up to ``at_chapter``, memoised per state version.

    A whole-book replay touches ten thousand rows, which is far too slow to
    repeat on every request; the cache key includes the row count and max rowid
    of the covered window, so any new write invalidates it automatically.
    """
    with db.connection() as connection:
        stamp = connection.execute(
            """
            SELECT COUNT(*) AS n, COALESCE(MAX(rowid), 0) AS m
            FROM kb_archive_change WHERE work_id=? AND chapter_index<=?
            """,
            (work_id, at_chapter),
        ).fetchone()
        # Scope the cache to the database file: tests and servers reuse work
        # ids like "w1" across different files, and a global key would collide.
        cache_scope = str(getattr(db, "path", "") or f"mem:{id(db)}")
        cache_key = (
            cache_scope, work_id, at_chapter, int(stamp["n"]), int(stamp["m"]),
        )
        if cache_key in _REPLAY_CACHE:
            return [dict(record) for record in _REPLAY_CACHE[cache_key]]
        rows = connection.execute(
            """
            SELECT * FROM kb_archive_change
            WHERE work_id=? AND chapter_index<=?
            ORDER BY chapter_index, created_at, rowid
            """,
            (work_id, at_chapter),
        ).fetchall()
    state: dict[str, dict] = {}
    # The change log stores the key the parser wrote. Alias and sub_item
    # alignment happens later, so the time machine has to apply the same
    # remapping while replaying, or the merged-away spellings come back to life.
    semantic_table = load_semantic_map(db, work_id)
    for row in rows:
        key = str(row["entry_key"] or "")
        if not key:
            continue
        key = _remap_entry_key(semantic_table, key)
        op = str(row["op"] or "upsert")
        if op in {"archive", "delete"}:
            state.pop(key, None)
            continue
        payload = json.loads(row["after_json"] or "{}")
        if not payload.get("subject") and ":" in key:
            payload["subject"], payload["predicate"] = key.split(":", 1)
        state[key] = {
            "id": row["id"],
            "category": "fact",
            "chapter_index": row["chapter_index"],
            "payload": payload,
            "entry_key": key,
            "layer": "canonical",
            "module": row["module"],
            "info_type": row["info_type"],
            "origin": "archive_update",
            "revision": 1,
            "status": "active",
        }
    result = list(state.values())
    # Enrichment written straight to the row (sub_items, related_keys, folded
    # children, application history) is not part of the change log. Overlay it
    # so the time machine sees the same detail the live table does.
    enrich_keys = ("sub_items", "related_keys", "core_value", "last_application",
                   "applications", "folded_keys")
    by_key = {record["entry_key"]: record for record in result}
    with db.connection() as connection:
        extras = connection.execute(
            """
            SELECT entry_key, payload_json FROM kb_story_record
            WHERE work_id=? AND layer='canonical' AND status='active'
            """,
            (work_id,),
        ).fetchall()
    for extra in extras:
        record = by_key.get(str(extra["entry_key"]))
        if record is None:
            continue
        stored = json.loads(extra["payload_json"] or "{}")
        for field in enrich_keys:
            value = stored.get(field)
            if not value:
                continue
            if field == "applications":
                # A time machine must not show applications from later chapters.
                value = [
                    item for item in value
                    if int(item.get("chapter") or 0) <= at_chapter
                ] or None
            elif field in {"sub_items"}:
                value = {
                    name: detail for name, detail in value.items()
                    if int(detail.get("chapter") or 0) <= at_chapter
                } or None
            elif field in {"last_application"}:
                if int((value or {}).get("chapter") or 0) > at_chapter:
                    value = None
            if value:
                record["payload"][field] = value
    if len(_REPLAY_CACHE) >= _REPLAY_CACHE_LIMIT:
        _REPLAY_CACHE.pop(next(iter(_REPLAY_CACHE)))
    _REPLAY_CACHE[cache_key] = [dict(record) for record in result]
    return result


def canonical_entries_for_entity(
    db: Any, work_id: str, name: str, *, at_chapter: int | None = None,
) -> list[dict]:
    entity = get_entity(db, work_id, name)
    names = {name}
    if entity:
        names.add(str(entity.get("canonical_name") or name))
        names.update(str(alias) for alias in entity.get("aliases") or [])
    # Single-character aliases ("王", "哥", "儿") match half the cast as a
    # substring; only the exact queried name survives at that length.
    names = {item for item in names if item and (len(item) >= 2 or item == name)}
    # An alias that is also its own registered character ("海神", "修罗神") must
    # stay separate, or those deities' sheets merge into the protagonist's.
    for other in list_entities(db, work_id):
        other_name = str(other.get("canonical_name") or "")
        if other_name and other_name != name:
            names.discard(other_name)
    if work_overlay(db, work_id) is not None:
        # Fanon books read the inherited canon panel plus their own overlays.
        merged = overlay_canonical_rows(db, work_id, at_chapter)
        entries: list[dict] = []
        for row in merged:
            payload = row.get("payload") or {}
            subject = str(payload.get("subject") or "")
            key = str(row.get("entry_key") or "")
            if subject in names or any(
                f":{candidate}:" in key or key.endswith(f":{candidate}")
                for candidate in names if candidate
            ):
                entries.append({
                    "id": row.get("id"),
                    "entry_key": key,
                    "category": row.get("category"),
                    "module": row.get("module") or payload.get("ns"),
                    "chapter_index": row.get("chapter_index"),
                    "revision": row.get("revision"),
                    "info_type": row.get("info_type"),
                    "layer": row.get("layer"),
                    "origin": row.get("origin"),
                    "payload": payload,
                    "overlay": row.get("overlay"),
                })
        return sorted(
            entries, key=lambda item: (int(item["chapter_index"] or 0), item["entry_key"]),
        )
    if at_chapter is not None:
        records = _canonical_entries_from_changes(db, work_id, at_chapter)
    else:
        clauses = []
        params: list[Any] = [work_id]
        for candidate in names:
            if not candidate:
                continue
            clauses.append("(entry_key LIKE ? OR json_extract(payload_json, '$.subject') LIKE ?)")
            params.extend([f"%{candidate}%", f"%{candidate}%"])
        if not clauses:
            return []
        with db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM kb_story_record WHERE work_id=? "
                "AND layer='canonical' AND status='active' AND ("
                + " OR ".join(clauses) + ")",
                params,
            ).fetchall()
        records = [
            {
                "id": row["id"], "category": row["category"],
                "chapter_index": row["chapter_index"],
                "payload": (
                    json.loads(row["payload_json"])
                    if json.loads(row["payload_json"]).get("subject")
                    else {
                        **json.loads(row["payload_json"]),
                        "subject": str(row["entry_key"] or "").split(":", 1)[0],
                        "predicate": (
                            str(row["entry_key"] or "").split(":", 1)[1]
                            if ":" in str(row["entry_key"] or "") else ""
                        ),
                    }
                ),
                "entry_key": row["entry_key"], "layer": row["layer"],
                "module": row["module"], "info_type": row["info_type"],
                "origin": row["origin"], "revision": row["revision"],
                "status": row["status"],
            }
            for row in rows
        ]
    matched = []
    for record in records:
        payload = record.get("payload") or {}
        ns = str(payload.get("ns") or "")
        entry_key = str(record.get("entry_key") or "")
        parts = entry_key.split(":")
        subject = str(payload.get("subject") or payload.get("entity") or "")
        subject_key = parts[1] if len(parts) > 2 else ""
        # Compare name fields exactly: substring matching pulled strangers in
        # ("王圣" matched the alias "王" and polluted the dossier).
        if subject in names or subject_key in names:
            matched.append(record)
            continue
        if ns == "rel" and str(payload.get("predicate") or "") in names:
            matched.append(record)
            continue
        if ns == "rel" and len(parts) > 2 and parts[2] in names:
            matched.append(record)
    return matched


_CANONICAL_MODULE_PRIORITY = {
    "五": 5, "四": 4, "八": 3, "七": 2, "二": 2,
    "三": 1, "六": 1, "九": 1,
    # Namespace priority for cross-slot conflicts: the same item is sometimes
    # filed as both ability and asset (or map and rule). Relations and character
    # facts are the most specific, generic lore the least.
    "rel": 9, "char": 9, "cog": 7, "thread": 6, "ability": 5, "asset": 4,
    "rule": 3, "map": 3,
}


def find_canonical_duplicates(db: Any, work_id: str) -> list[dict]:
    records = list_story_records(
        db, work_id, layer="canonical", status="active",
    )
    groups: dict[tuple, list[dict]] = {}
    for record in records:
        payload = record["payload"]
        key = (
            str(payload.get("subject") or payload.get("entity") or ""),
            str(payload.get("predicate") or payload.get("field") or ""),
            str(record.get("info_type") or ""),
        )
        if not key[0] or not key[1]:
            continue
        groups.setdefault(key, []).append(record)
    return [
        {"subject": key[0], "predicate": key[1], "info_type": key[2], "records": items}
        for key, items in groups.items() if len(items) > 1
    ]


def dedupe_canonical(db: Any, work_id: str) -> dict:
    archived = 0
    for group in find_canonical_duplicates(db, work_id):
        records = group["records"]
        winner = max(
            records,
            key=lambda record: (
                int(record.get("chapter_index") or 0),
                _CANONICAL_MODULE_PRIORITY.get(str(record.get("module") or ""), 0),
                int(record.get("revision") or 0),
            ),
        )
        for record in records:
            if record["id"] == winner["id"]:
                continue
            chapter = max(
                int(winner.get("chapter_index") or 0),
                int(record.get("chapter_index") or 0),
            )
            # Archive the row that was actually matched, not a key lookup:
            # legacy rows still carry the module prefix in their entry_key.
            archived_payload = {**record["payload"], "status": "archived"}
            with db.transaction() as connection:
                connection.execute(
                    """
                    UPDATE kb_story_record
                    SET payload_json=?, chapter_index=?, revision=revision+1,
                        status='archived'
                    WHERE id=?
                    """,
                    (
                        json.dumps(archived_payload, ensure_ascii=False),
                        chapter, record["id"],
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO kb_archive_change(
                        id, work_id, chapter_index, entry_key, op, module,
                        info_type, before_json, after_json, evidence, created_at
                    ) VALUES (?, ?, ?, ?, 'archive', ?, ?, ?, ?, '', ?)
                    """,
                    (
                        uuid.uuid4().hex, work_id, chapter,
                        str(record.get("entry_key") or ""),
                        record.get("module"), record.get("info_type"),
                        json.dumps(record["payload"], ensure_ascii=False),
                        json.dumps(archived_payload, ensure_ascii=False),
                        _now(),
                    ),
                )
            archived += 1
    return {"archived": archived}


def reconcile_chapter(
    db: Any, work_id: str, chapter_index: int,
) -> dict:
    """Compare chapter_memory state deltas with canonical changes."""
    document = get_document(
        db, work_id, "chapter_memory", f"chapter:{chapter_index}",
        status="active",
    )
    if document is None:
        return {
            "available": False, "chapter_index": chapter_index,
            "total": 0, "matched": 0, "missing": [], "rate": 0.0,
        }
    content = document.get("content") or {}
    deltas = content.get("state_deltas") if isinstance(content, dict) else []
    deltas = deltas if isinstance(deltas, list) else []
    changes = list_archive_changes(
        db, work_id, chapter_index=chapter_index,
    )
    def normalize(value: Any) -> str:
        return "".join(str(value or "").lower().split())

    missing = []
    matched = 0
    exact_matched = 0
    for delta in deltas:
        if not isinstance(delta, dict):
            continue
        raw_entity = str(delta.get("entity") or delta.get("subject") or "")
        raw_predicate = str(
            delta.get("field") or delta.get("item")
            or delta.get("creditor") or delta.get("target") or ""
        )
        exact_key = canonical_entry_key(raw_entity, raw_predicate)
        exact_hit = next(
            (change for change in changes
             if change.get("entry_key") == exact_key),
            None,
        )
        if exact_hit is not None:
            matched += 1
            exact_matched += 1
            continue
        entity = normalize(delta.get("entity"))
        tokens: list[str] = []
        for key in ("item", "field", "creditor", "target", "relation", "goal"):
            value = normalize(delta.get(key))
            value = re.sub(r"[（(].*?[）)]", "", value)
            value = re.sub(
                r"^(让|使|令|叫|要求|安排|决定|同意|拒绝|阻止|希望|打算)",
                "", value,
            )
            if not value:
                continue
            tokens.extend(
                part for part in re.split(r"[对与的和及、，,。:：/]", value)
                if len(part) >= 2
            )
        tokens = list(dict.fromkeys(tokens))
        hit = None
        for change in changes:
            haystack = normalize(
                f"{change.get('entry_key', '')} "
                f"{json.dumps(change.get('after'), ensure_ascii=False)}"
            )
            if entity and entity not in haystack:
                continue
            if tokens and not any(token in haystack for token in tokens):
                continue
            hit = change
            break
        if hit is None:
            missing.append(delta)
        else:
            matched += 1
    total = len([delta for delta in deltas if isinstance(delta, dict)])
    return {
        "available": True,
        "chapter_index": chapter_index,
        "total": total,
        "matched": matched,
        "exact_matched": exact_matched,
        "missing": missing,
        "rate": round(matched / total, 3) if total else 1.0,
    }


def purge_work(db: Any, work_id: str) -> dict:
    """Remove archive rows when a work is deleted."""
    deleted = {}
    with db.transaction() as connection:
        deleted["kb_document_fts"] = connection.execute(
            "DELETE FROM kb_document_fts WHERE work_id=?", (work_id,),
        ).rowcount
        for table in (
            "kb_archive_change", "kb_document", "kb_entity_snapshot", "kb_entity",
            "kb_story_record", "kb_source_meta", "kb_work_profile",
        ):
            deleted[table] = connection.execute(
                f"DELETE FROM {table} WHERE work_id = ?", (work_id,),
            ).rowcount
    return deleted


def related_entities(
    db: Any, work_id: str, name: str, *, limit: int = 10,
    at_chapter: int | None = None,
) -> list[dict]:
    """One-hop strong relations from the entity's cognition snapshot as of a chapter."""
    entity = resolve_entity(db, work_id, name)
    if entity is None:
        return []
    snapshot = get_snapshot(
        db, work_id, entity["canonical_name"], at_chapter=at_chapter,
    )
    relations = (snapshot or {}).get("cognition", {}).get("relations") or []
    results = []
    for relation in relations:
        if not isinstance(relation, dict):
            continue
        target_name = str(relation.get("target") or "").strip()
        if not target_name:
            continue
        target = resolve_entity(db, work_id, target_name)
        if target is None:
            continue
        target_snapshot = get_snapshot(
            db, work_id, target["canonical_name"], at_chapter=at_chapter,
        )
        status = (target_snapshot or {}).get("lifecycle_status", "active")
        if status in {"dead", "destroyed"}:
            continue
        state = (target_snapshot or {}).get("dynamic_state", {})
        results.append({
            "name": target["canonical_name"],
            "surface_relation": relation.get("surface_relation"),
            "true_attitude": relation.get("true_attitude"),
            "location": state.get("current_location"),
            "lifecycle_status": status,
        })
        if len(results) >= limit:
            break
    return results


def search_deconstruct(db: Any, work_id: str, query: str, *, limit: int = 5) -> list[dict]:
    """Search deconstruct records by literal text in trope skeleton / style anchor."""
    hits = []
    for record in list_story_records(db, work_id):
        if record["category"] not in {"trope_skeleton", "style_anchor"}:
            continue
        if query in json.dumps(record["payload"], ensure_ascii=False):
            hits.append(record)
        if len(hits) >= limit:
            break
    return hits


def tick_timers(db: Any, work_id: str, chapter_index: int) -> list[dict]:
    """Decrement chapter-based timers and report expired ones."""
    updated = []
    with db.transaction() as connection:
        rows = connection.execute(
            "SELECT * FROM kb_story_record WHERE work_id=? AND category='timer'",
            (work_id,),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"] or "{}")
            created = int(payload.get("created_chapter", 0) or 0)
            if created >= chapter_index:
                updated.append({
                    "name": payload.get("name"),
                    "chapters_remaining": payload.get("chapters_remaining"),
                    "expired": False,
                    "skipped": "created this chapter",
                })
                continue
            remaining = int(payload.get("chapters_remaining", 0)) - 1
            payload["chapters_remaining"] = remaining
            connection.execute(
                "UPDATE kb_story_record SET payload_json=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), row["id"]),
            )
            updated.append({
                "name": payload.get("name"),
                "chapters_remaining": remaining,
                "expired": remaining <= 0,
            })
    return updated


def _derived_rows(
    db: Any, work_id: str, category: str, *,
    chapter_index: int | None = None, max_chapter: int | None = None,
    min_chapter: int | None = None,
    json_path: str | None = None, json_value: str | None = None,
    participant: str | None = None, limit: int | None = None,
    offset: int = 0, count: bool = False,
) -> Any:
    query = (
        "SELECT COUNT(*) AS n FROM kb_story_record "
        if count else "SELECT * FROM kb_story_record "
    )
    query += (
        "WHERE work_id=? AND category=? AND layer='evidence' "
        "AND status='active' "
        "AND (json_extract(payload_json, '$.source_document_id') IS NULL "
        "OR EXISTS (SELECT 1 FROM kb_document AS d "
        "WHERE d.id=json_extract(kb_story_record.payload_json, "
        "'$.source_document_id') AND d.status='active' "
        "AND d.projection_status='done'))"
    )
    params: list[Any] = [work_id, category]
    if chapter_index is not None:
        query += " AND chapter_index=?"
        params.append(chapter_index)
    if max_chapter is not None:
        query += " AND chapter_index<=?"
        params.append(max_chapter)
    if min_chapter is not None:
        query += " AND chapter_index>=?"
        params.append(min_chapter)
    if json_path is not None and json_value is not None:
        query += " AND json_extract(payload_json, ?)=?"
        params.extend([json_path, json_value])
    if participant:
        query += (
            " AND EXISTS (SELECT 1 FROM json_each("
            "kb_story_record.payload_json, '$.participants') AS p "
            "WHERE p.value=?)"
        )
        params.append(participant)
    if count:
        with db.connection() as connection:
            return int(connection.execute(query, params).fetchone()["n"])
    query += " ORDER BY chapter_index, created_at"
    if limit is not None:
        query += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    with db.connection() as connection:
        return connection.execute(query, params).fetchall()


def list_scene_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, min_chapter: int | None = None,
    participant: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[dict]:
    if (
        work_overlay(db, work_id) is not None
        and chapter_index is None and min_chapter is None and offset == 0
    ):
        return overlay_scene_records(
            db, work_id, max_chapter=max_chapter, participant=participant,
            limit=limit,
        )
    return _scene_rows(
        db, work_id, chapter_index=chapter_index,
        max_chapter=max_chapter, min_chapter=min_chapter,
        participant=participant, limit=limit, offset=offset,
    )


def _scene_rows(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, min_chapter: int | None = None,
    participant: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[dict]:
    rows = _derived_rows(
        db, work_id, "scene", chapter_index=chapter_index,
        max_chapter=max_chapter, min_chapter=min_chapter,
        participant=participant, limit=limit, offset=offset,
    )
    items = []
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        items.append({
            "name": payload.get("name"),
            "chapter": row["chapter_index"],
            "participants": payload.get("participants") or [],
            "cause": payload.get("trigger") or payload.get("cause"),
            "narrative": payload.get("narrative") or payload.get("proc"),
            "outcome": payload.get("outcome"),
            "tag": payload.get("tag"),
            "evidence": payload.get("evidence"),
            "source_document_id": payload.get("source_document_id"),
        })
    return items


def count_scene_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, participant: str | None = None,
) -> int:
    if work_overlay(db, work_id) is not None:
        return len(overlay_scene_records(
            db, work_id, max_chapter=max_chapter, participant=participant,
            limit=10000,
        ))
    return _derived_rows(
        db, work_id, "scene", chapter_index=chapter_index,
        max_chapter=max_chapter, participant=participant, count=True,
    )


def _canonical_cog_items(
    db: Any, work_id: str, *, max_chapter: int | None, holder: str | None,
) -> list[dict]:
    """Cognition read from canonical ns=cog rows (overlay-aware).

    Reading canonical first keeps /api/knowledge consistent with /api/entity:
    a derivative book inherits the canon information gaps up to its fork point
    instead of reporting knowledge=0.
    """
    items: list[dict] = []
    for row in overlay_canonical_rows(db, work_id, max_chapter):
        payload = row.get("payload") or {}
        if str(payload.get("ns") or "") != "cog":
            continue
        subject = str(payload.get("subject") or "")
        if holder and subject != holder:
            continue
        raw_value = str(payload.get("value") or "")
        fields = _parse_delimited_value(raw_value)
        content = raw_value
        for prefix in ("type:", "content:", "value:"):
            while content.lower().startswith(prefix):
                content = content[len(prefix):].strip()
                if ";" in content and content.split(";", 1)[0].strip() in {
                    "judgment", "known_secret", "false_belief", "blind_spot",
                }:
                    content = content.split(";", 1)[1].strip()
        items.append({
            "holder": subject,
            "type": str(payload.get("type") or fields.get("type") or "judgment"),
            "content": content,
            "audience": [subject] if subject else [],
            "chapter": row.get("chapter_index"),
            "evidence": payload.get("evidence"),
            "source_document_id": None,
            "origin": "fanon" if row.get("overlay_source") == "fanon" else "canon",
        })
    items.sort(key=lambda item: int(item.get("chapter") or 0))
    return items


def list_cognition_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, holder: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[dict]:
    canonical_items = _canonical_cog_items(
        db, work_id, max_chapter=max_chapter, holder=holder,
    )
    if canonical_items:
        return canonical_items[offset: offset + limit]
    rows = _derived_rows(
        db, work_id, "cognition", chapter_index=chapter_index,
        max_chapter=max_chapter, json_path="$.holder",
        json_value=holder, limit=limit, offset=offset,
    )
    items = []
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        items.append({
            "holder": payload.get("holder"),
            "type": payload.get("type"),
            "content": payload.get("content"),
            "audience": payload.get("audience") or [],
            "chapter": row["chapter_index"],
            "evidence": payload.get("evidence"),
            "source_document_id": payload.get("source_document_id"),
        })
    return items


def count_cognition_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, holder: str | None = None,
) -> int:
    # Same source as list_cognition_records, so the count never disagrees with
    # the list it describes (canonical first, evidence as the fallback).
    canonical_items = _canonical_cog_items(
        db, work_id, max_chapter=max_chapter, holder=holder,
    )
    if canonical_items:
        return len(canonical_items)
    return _derived_rows(
        db, work_id, "cognition", chapter_index=chapter_index,
        max_chapter=max_chapter, json_path="$.holder",
        json_value=holder, count=True,
    )


def _thread_row_items(
    db: Any, work_id: str, *, chapter_index: int | None,
    max_chapter: int | None, origin: str | None = None,
) -> list[dict]:
    rows = _derived_rows(
        db, work_id, "thread", chapter_index=chapter_index,
        max_chapter=max_chapter, limit=10000,
    )
    items = []
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        items.append({
            "thread": payload.get("thread"),
            "transition": payload.get("transition"),
            "next_condition": payload.get("next_condition"),
            "chapter": row["chapter_index"],
            "evidence": payload.get("evidence"),
            "source_document_id": payload.get("source_document_id"),
            "origin": origin,
        })
    return items


def list_thread_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, entity: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[dict]:
    items = _thread_row_items(
        db, work_id, chapter_index=chapter_index, max_chapter=max_chapter,
        origin="fanon",
    )
    overlay = work_overlay(db, work_id)
    if overlay is not None:
        # Inherited canon threads up to the fork stay visible to the derivative.
        inherited = _thread_row_items(
            db, overlay["parent_id"], chapter_index=None,
            max_chapter=overlay["divergence_chapter"], origin="canon",
        )
        seen = {(item["thread"], item["chapter"], item["transition"]) for item in items}
        items = [
            item for item in inherited
            if (item["thread"], item["chapter"], item["transition"]) not in seen
        ] + items
    if entity:
        filtered = []
        for item in items:
            text = json.dumps(item, ensure_ascii=False, default=str)
            if entity in text:
                filtered.append(item)
        items = filtered
    items.sort(key=lambda item: int(item.get("chapter") or 0))
    return items[offset:offset + limit]


def count_thread_records(
    db: Any, work_id: str, *, chapter_index: int | None = None,
    max_chapter: int | None = None, entity: str | None = None,
) -> int:
    if work_overlay(db, work_id) is not None or entity is not None:
        return len(list_thread_records(
            db, work_id, chapter_index=chapter_index,
            max_chapter=max_chapter, entity=entity, limit=100000,
        ))
    if entity is None:
        return _derived_rows(
            db, work_id, "thread", chapter_index=chapter_index,
            max_chapter=max_chapter, count=True,
        )
    return len(list_thread_records(
        db, work_id, chapter_index=chapter_index,
        max_chapter=max_chapter, entity=entity, limit=100000,
    ))


def _relation_target(entity: str, field: str) -> str:
    match = re.match(r"^(?:与|对)(.+?)(?:的|发展|态度|关系|支持|亲近|看法|信任|敌意|$)", field)
    return match.group(1).strip() if match else ""


def _parse_delimited_value(value: str) -> dict[str, str]:
    """Parse the flat ``k:v;k:v`` value convention used by unified rows."""
    fields: dict[str, str] = {}
    for part in str(value or "").split(";"):
        if ":" not in part:
            continue
        name, _, content = part.partition(":")
        fields[name.strip().lower()] = content.strip()
    return fields


def list_relation_records(
    db: Any, work_id: str, *, from_name: str | None = None,
    to_name: str | None = None, limit: int = 100, offset: int = 0,
) -> list[dict]:
    rows = _derived_rows(
        db, work_id, "state_delta", json_path="$.category",
        json_value="relation", limit=10000,
    )
    items: list[dict] = []
    seen: set[tuple] = set()

    def add_item(
        source: str, target: str, relation: str,
        value: Any, chapter: Any, evidence: Any,
    ) -> None:
        if not source or not target or source == target:
            return
        if from_name and source != from_name:
            return
        if to_name and target != to_name:
            return
        key = (source, target, relation, chapter)
        if key in seen:
            return
        seen.add(key)
        items.append({
            "from": source, "to": target, "relation": relation,
            "value": value, "chapter": chapter, "evidence": evidence,
        })

    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        source = str(payload.get("entity") or "").strip()
        field = str(payload.get("field") or "").strip()
        target = _relation_target(source, field)
        if target:
            relation = field.replace(target, "", 1).strip("与对的 ")
            add_item(
                source, target, relation or field,
                payload.get("to") or payload.get("value"),
                row["chapter_index"], payload.get("evidence"),
            )

    # Unified extraction stores relations as ns=rel canonical rows
    # (entry_key rel:{from}:{to}, value "surface:师徒;attitude:敬重"). They must
    # be visible here or every new-book relation query silently returns nothing.
    known_entities = {
        entity["canonical_name"] for entity in list_entities(db, work_id)
    }
    overlay = work_overlay(db, work_id)
    if overlay is not None:
        known_entities |= {
            entity["canonical_name"]
            for entity in list_entities(db, overlay["parent_id"])
        }
    canonical_rel = 0
    for record in overlay_canonical_rows(db, work_id):
        payload = record["payload"]
        if str(payload.get("ns") or "") != "rel":
            continue
        canonical_rel += 1
        fields = _parse_delimited_value(str(payload.get("value") or ""))
        add_item(
            str(payload.get("subject") or "").strip(),
            str(payload.get("predicate") or "").strip(),
            fields.get("surface") or "关系",
            payload.get("value"), record.get("chapter_index"),
            payload.get("evidence"),
        )

    # Once validated ns=rel rows exist, the legacy regex path only adds noise
    # ("唐三 -> 魂师职业 / 兴趣"), so it is skipped for those works.
    if known_entities:
        validated = [
            item for item in items
            if item["from"] in known_entities and item["to"] in known_entities
        ]
        items = validated

    if canonical_rel:
        return items[offset:offset + limit]

    for record in list_story_records(
        db, work_id, layer="canonical", status="active",
    ):
        payload = record["payload"]
        source = str(payload.get("subject") or "").strip()
        field = str(payload.get("predicate") or "").strip()
        target = _relation_target(source, field)
        if not target or target == source:
            continue
        relation = field.replace(target, "", 1).strip("与对的 ")
        add_item(
            source, target, relation or field,
            payload.get("value"), record.get("chapter_index"),
            payload.get("evidence"),
        )
    return items[offset:offset + limit]


def list_story_records(
    db: Any, work_id: str, *, category: str | None = None,
    at_chapter: int | None = None, only_projected: bool = False,
    layer: str | None = None, status: str | None = None,
) -> list[dict]:
    query = "SELECT * FROM kb_story_record WHERE work_id=?"
    params: list[Any] = [work_id]
    if layer:
        query += " AND layer=?"
        params.append(layer)
    if status:
        query += " AND status=?"
        params.append(status)
    if category:
        query += " AND category=?"
        params.append(category)
    if at_chapter is not None:
        query += " AND (chapter_index IS NULL OR chapter_index<=?)"
        params.append(at_chapter)
    if only_projected:
        query += """
            AND (
                json_extract(payload_json, '$.source_document_id') IS NULL
                OR EXISTS (
                    SELECT 1 FROM kb_document AS d
                    WHERE d.id = json_extract(payload_json, '$.source_document_id')
                      AND d.status='active'
                      AND d.projection_status='done'
                )
            )
        """
    query += " ORDER BY chapter_index, created_at"
    with db.connection() as connection:
        rows = connection.execute(query, params).fetchall()
    return [
        {
            "id": row["id"], "category": row["category"],
            "chapter_index": row["chapter_index"],
            "payload": json.loads(row["payload_json"]),
            "entry_key": row["entry_key"],
            "layer": row["layer"],
            "module": row["module"],
            "info_type": row["info_type"],
            "origin": row["origin"],
            "revision": row["revision"],
            "status": row["status"],
        }
        for row in rows
    ]


_DOCUMENT_STATUSES = {"draft", "reviewed", "active", "rejected", "superseded"}

# 外部写作台直接写回的工件种类。前四种是既有链路，后两种供 StoryForge
# 把「线网转脑洞定稿」和「线网转新书细纲批次」的产出直接入库。
DOCUMENT_KINDS = {
    "chapter_memory",
    "storyline_network",
    "long_term_archive",
    "archive_update",
    "brainstorm_spec",
    "chapter_beats",
}

_CHAPTER_SCOPE = re.compile(r"^chapter:(\d+)$")
_BATCH_SCOPE = re.compile(r"^batch:(\d+)-(\d+)$")

# 需要固定形态的 scope_key；其余种类保持宽松，避免挡住既有调用方。
_SCOPE_RULES = {
    "chapter_memory": ("chapter", _CHAPTER_SCOPE),
    "long_term_archive": ("main", None),
    "archive_update": ("main", None),
    "brainstorm_spec": ("global", None),
    "storyline_network": ("batch", _BATCH_SCOPE),
    "chapter_beats": ("batch", _BATCH_SCOPE),
}

_ARCHIVE_UPDATE_OPS = {"add", "replace", "remove", "retire"}
_ARCHIVE_UPDATE_INFO_TYPES = {"rule", "dynamic", "history"}
# 动态状态（位置/伤势/情绪/当前持有/短期计划）只能以新换旧，禁止叠加。
_STACKING_FORBIDDEN_INFO_TYPES = {"dynamic"}


class DocumentConflictError(Exception):
    """Raised when a document review is based on a stale active version."""


def normalize_document_scope(kind: str, scope_key: str) -> str:
    """Normalize/validate ``scope_key`` for the kinds the contract fixes.

    Unknown kinds stay as-is: the store is deliberately tolerant so existing
    writers do not break when they invent a new artifact type, but the six
    contracted kinds must use the agreed scope shape.
    """
    kind = str(kind or "").strip()
    scope = str(scope_key or "").strip()
    rule = _SCOPE_RULES.get(kind)
    if rule is None:
        return scope
    fixed, pattern = rule
    if pattern is None:
        if scope and scope != fixed:
            raise ValueError(
                f"scope_key for {kind} must be '{fixed}', got '{scope}'"
            )
        return fixed
    if not scope:
        raise ValueError(f"scope_key is required for {kind}")
    match = pattern.match(scope)
    if not match:
        shape = "chapter:<n>" if fixed == "chapter" else "batch:<start>-<end>"
        raise ValueError(f"scope_key for {kind} must look like {shape}, got '{scope}'")
    if fixed == "batch":
        start, end = int(match.group(1)), int(match.group(2))
        if start < 1 or end < start:
            raise ValueError(
                f"scope_key for {kind} has an invalid range: {scope}"
            )
        return f"batch:{start}-{end}"
    return f"chapter:{int(match.group(1))}"


def _coerce_diffs(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("module_diffs must be a list")
    return [item for item in raw if isinstance(item, dict)]


def normalize_archive_update_content(content: Any) -> dict:
    """Guarantee the three reviewable blocks of a ``archive_update`` artifact.

    Accepts both the legacy ``{draft, archive}`` shape and the structured shape
    ``{review_draft, module_diffs, updated_archive_markdown}`` so external writers
    can upgrade gradually, while the stored artifact always carries all three.
    """
    if not isinstance(content, dict):
        raise ValueError("archive_update content must be an object")
    normalized = dict(content)

    review_draft = str(
        normalized.get("review_draft")
        or normalized.get("draft")
        or ""
    ).strip()
    updated_markdown = str(
        normalized.get("updated_archive_markdown")
        or normalized.get("archive")
        or ""
    ).strip()

    raw_diffs = _coerce_diffs(normalized.get("module_diffs"))
    if not raw_diffs and isinstance(normalized.get("changes"), list):
        # Legacy ``changes`` entries are the closest thing to a module diff.
        raw_diffs = [
            item for item in normalized["changes"] if isinstance(item, dict)
        ]
    diffs: list[dict] = []
    for index, item in enumerate(raw_diffs):
        module = str(item.get("module") or "").strip()
        if not module:
            raise ValueError(f"module_diffs[{index}] is missing module")
        info_type = str(item.get("info_type") or "rule").strip().lower()
        if info_type not in _ARCHIVE_UPDATE_INFO_TYPES:
            raise ValueError(
                f"module_diffs[{index}].info_type must be one of "
                f"{sorted(_ARCHIVE_UPDATE_INFO_TYPES)}"
            )
        op = str(item.get("op") or "replace").strip().lower()
        if op == "upsert":
            op = "replace"
        if op not in _ARCHIVE_UPDATE_OPS:
            raise ValueError(
                f"module_diffs[{index}].op must be one of "
                f"{sorted(_ARCHIVE_UPDATE_OPS)}"
            )
        if info_type in _STACKING_FORBIDDEN_INFO_TYPES and op in {"add"}:
            # Dynamic state is "current truth", not history: adding it would
            # stack yesterday's location/injury/mood on top of today's.
            raise ValueError(
                f"module_diffs[{index}]: info_type=dynamic must replace the "
                f"previous state (op=replace/remove/retire), got op={op}"
            )
        diffs.append({
            **item,
            "module": module,
            "field": str(item.get("field") or ""),
            "op": op,
            "info_type": info_type,
            "before": item.get("before"),
            "after": item.get("after"),
        })

    if not review_draft and not updated_markdown:
        raise ValueError(
            "archive_update needs review_draft or updated_archive_markdown"
        )
    normalized["review_draft"] = review_draft
    normalized["module_diffs"] = diffs
    normalized["updated_archive_markdown"] = updated_markdown
    return normalized


def save_document(
    db: Any, work_id: str, kind: str, scope_key: str, content: Any,
    *, markdown: str | None = None,
    source_chapters: list[int] | None = None,
    status: str = "draft",
    prompt_name: str | None = None,
    prompt_version: str | None = None,
    model: str | None = None,
    schema_version: int = 1,
    projection_status: str = "not_applicable",
    projection_error: str | None = None,
    warnings: list[str] | None = None,
    usage: dict | None = None,
    review_note: str | None = None,
    auto_project: bool = False,
) -> dict:
    """Store a versioned document artifact (chapter memory, archive, line network)."""
    kind = kind.strip()
    scope_key = normalize_document_scope(kind, scope_key)
    if not kind or not scope_key:
        raise ValueError("kind and scope_key are required")
    if status not in _DOCUMENT_STATUSES:
        raise ValueError(f"status must be one of {sorted(_DOCUMENT_STATUSES)}")
    if kind not in DOCUMENT_KINDS:
        # 不拦未知种类（旧调用方仍可用），但留痕，方便以后收敛。
        warnings = list(warnings or [])
        warnings.append(f"unknown artifact kind: {kind}")
    if kind == "archive_update":
        content = normalize_archive_update_content(content)
        # An archive update is a proposal: it only becomes the work's single
        # active long_term_archive after a human review accepts it.
        if status == "active":
            status = "reviewed"
        markdown = markdown or str(content.get("updated_archive_markdown") or "")
    document_id = uuid.uuid4().hex
    with db.transaction() as connection:
        row = connection.execute(
            """
            SELECT COALESCE(MAX(version), 0) + 1 FROM kb_document
            WHERE work_id=? AND kind=? AND scope_key=?
            """,
            (work_id, kind, scope_key),
        ).fetchone()
        version = int(row[0])
        if status == "active":
            connection.execute(
                """
                UPDATE kb_document SET status='superseded'
                WHERE work_id=? AND kind=? AND scope_key=? AND status!='superseded'
                """,
                (work_id, kind, scope_key),
            )
        connection.execute(
            """
            INSERT INTO kb_document(
                id, work_id, kind, scope_key, version, status,
                content_json, content_markdown, source_chapters_json,
                prompt_name, prompt_version, model, schema_version,
                projection_status, projection_error, warnings_json,
                usage_json, created_at, review_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document_id, work_id, kind, scope_key, version, status,
                json.dumps(content, ensure_ascii=False), markdown,
                json.dumps(source_chapters or [], ensure_ascii=False),
                prompt_name, prompt_version, model, int(schema_version),
                projection_status, projection_error,
                json.dumps(warnings or [], ensure_ascii=False),
                json.dumps(usage, ensure_ascii=False) if usage else None, _now(),
                review_note,
            ),
        )
        _index_document(
            connection, document_id, work_id, kind, scope_key,
            markdown or json.dumps(content, ensure_ascii=False),
        )
    document = get_document(
        db, work_id, kind, scope_key, version=version,
    )
    if auto_project and status == "active" and kind == "chapter_memory":
        return project_document(
            db, work_id, document, markdown=markdown,
        )["document"]
    return document


def get_document(
    db: Any, work_id: str, kind: str, scope_key: str,
    *, version: int | None = None, status: str | None = None,
) -> dict | None:
    query = """
        SELECT * FROM kb_document
        WHERE work_id=? AND kind=? AND scope_key=?
    """
    params: list[Any] = [work_id, kind, scope_key]
    if version is not None:
        query += " AND version=?"
        params.append(int(version))
    elif status is not None:
        query += " AND status=?"
        params.append(status)
    query += " ORDER BY version DESC LIMIT 1"
    with db.connection() as connection:
        row = connection.execute(query, params).fetchone()
    if row is None:
        return None
    return _document_row(row)


def list_documents(
    db: Any, work_id: str, *, kind: str | None = None,
    status: str | None = None, include_superseded: bool = False,
) -> list[dict]:
    query = "SELECT * FROM kb_document WHERE work_id=?"
    params: list[Any] = [work_id]
    if kind:
        query += " AND kind=?"
        params.append(kind)
    if status:
        query += " AND status=?"
        params.append(status)
    elif not include_superseded:
        query += " AND status!='superseded'"
    query += " ORDER BY kind, scope_key, version DESC"
    with db.connection() as connection:
        rows = connection.execute(query, params).fetchall()
    return [_document_row(row) for row in rows]


def set_document_projection(
    db: Any, document_id: str, status: str, error: str | None = None,
) -> dict:
    if status not in {"not_applicable", "pending", "done", "failed"}:
        raise ValueError("invalid projection status")
    with db.transaction() as connection:
        connection.execute(
            "UPDATE kb_document SET projection_status=?, projection_error=? WHERE id=?",
            (status, error, document_id),
        )
    with db.connection() as connection:
        row = connection.execute(
            "SELECT * FROM kb_document WHERE id=?", (document_id,),
        ).fetchone()
    if row is None:
        raise ValueError("document not found")
    return _document_row(row)


def project_document(
    db: Any, work_id: str, document: dict, *, markdown: str | None = None,
) -> dict:
    """Project one active ``chapter_memory`` artifact into ``kb_story_record``.

    The projection itself runs in a single transaction (new rows first, stale
    rows removed only after the new ones are in place), so a mid-way failure
    leaves the previous projection intact instead of a half-written chapter.
    """
    from .archive_extraction import _project_chapter_memory

    if not document:
        raise ValueError("document not found")
    kind = str(document.get("kind") or "")
    if kind != "chapter_memory":
        return {"document": document, "projection_error": None, "skipped": True}
    if document.get("status") != "active":
        return {"document": document, "projection_error": None, "skipped": True}
    match = _CHAPTER_SCOPE.match(str(document.get("scope_key") or ""))
    if not match:
        raise ValueError("invalid chapter_memory scope_key")
    chapter_index = int(match.group(1))
    content = document.get("content")
    if not isinstance(content, (dict, list)):
        raise ValueError("document content is not an object")
    output = content if isinstance(content, dict) else {
        "scenes": content, "cognition": [], "unresolved": [], "state_deltas": [],
    }
    try:
        projection = _project_chapter_memory(
            db, work_id, chapter_index, output, document["id"],
        )
    except Exception as exc:  # noqa: BLE001 - keep the artifact, expose on it
        error = f"{type(exc).__name__}: {exc}"
        return {
            "document": set_document_projection(
                db, document["id"], "failed", error,
            ),
            "projection_error": error,
        }
    return {
        "document": set_document_projection(db, document["id"], "done"),
        "projection": projection,
        "projection_error": None,
    }


def reproject_document(
    db: Any, work_id: str, kind: str, scope_key: str, version: int,
) -> dict:
    document = get_document(
        db, work_id, kind, scope_key, version=int(version),
    )
    if document is None:
        raise ValueError("document not found")
    if kind != "chapter_memory":
        raise ValueError("only chapter_memory can be reprojected")
    if document["status"] != "active":
        raise ValueError("only active documents can be reprojected")
    result = project_document(db, work_id, document)
    payload = {"document": result["document"]}
    if result.get("projection_error"):
        payload["projection_error"] = result["projection_error"]
    else:
        payload["projection"] = result.get("projection")
    return payload


def search_documents(
    db: Any, work_id: str, query: str, *, kind: str | None = None,
    limit: int = 10,
) -> list[dict]:
    from .tokenizer import fts_query

    expression = fts_query(query)
    if not expression:
        return []
    sql = """
        SELECT d.id, d.kind, d.scope_key, d.version, d.status,
               d.source_chapters_json, f.text AS snippet,
               bm25(kb_document_fts) AS score
        FROM kb_document_fts AS f
        JOIN kb_document AS d ON d.id = f.document_id
        WHERE f.tokens MATCH ? AND d.work_id=? AND d.status='active'
    """
    params: list[Any] = [expression, work_id]
    if kind:
        sql += " AND d.kind=?"
        params.append(kind)
    sql += " ORDER BY score LIMIT ?"
    params.append(max(1, min(100, int(limit))) * 5)
    with db.connection() as connection:
        rows = connection.execute(sql, params).fetchall()
    hits: dict[str, dict] = {}
    for row in rows:
        document_id = row["id"]
        if document_id in hits:
            continue
        hits[document_id] = {
            "document_id": document_id,
            "kind": row["kind"],
            "scope_key": row["scope_key"],
            "version": row["version"],
            "status": row["status"],
            "source_chapters": json.loads(
                row["source_chapters_json"] or "[]"
            ),
            "snippet": row["snippet"],
            "score": row["score"],
        }
        if len(hits) >= limit:
            break
    return list(hits.values())


def _index_document(
    connection: Any, document_id: str, work_id: str, kind: str,
    scope_key: str, text: str,
) -> None:
    from .tokenizer import fts_document

    if not text.strip():
        return
    size = 1_000
    overlap = 100
    offset = 0
    chunk_index = 0
    while offset < len(text):
        chunk = text[offset: offset + size]
        connection.execute(
            """
            INSERT INTO kb_document_fts(
                document_id, work_id, kind, scope_key, chunk_index, text, tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document_id, work_id, kind, scope_key, chunk_index,
                chunk, fts_document(chunk),
            ),
        )
        chunk_index += 1
        if offset + size >= len(text):
            break
        offset += size - overlap


def _document_row(row: Any) -> dict:
    item = dict(row)
    item["content"] = json.loads(item.pop("content_json") or "null")
    item["source_chapters"] = json.loads(
        item.pop("source_chapters_json", "[]") or "[]"
    )
    item["warnings"] = json.loads(item.pop("warnings_json", "[]") or "[]")
    item["usage"] = json.loads(item.pop("usage_json", "null") or "null")
    return item


def _storyline_network_markdown(
    db: Any, work_id: str, chapter_index: int,
) -> str:
    """Markdown of the active storyline batch that covers ``chapter_index``.

    The network is an artifact, not a story record: compile-time consumers read
    it through this helper so there is exactly one place that decides which
    batch is "current".
    """
    best: tuple[int, str] = (-1, "")
    for document in list_documents(db, work_id, kind="storyline_network"):
        if document.get("status") != "active":
            continue
        match = _BATCH_SCOPE.match(str(document.get("scope_key") or ""))
        if not match:
            continue
        end = int(match.group(2))
        if end > best[0]:
            best = (end, str(document.get("content_markdown") or ""))
    return best[1].strip()


def compile_archive(
    db: Any, work_id: str, chapter_index: int, outline: str = "",
    *, allow_future: bool = False, include_network: bool = False,
) -> dict:
    if chapter_index < 1:
        raise ValueError("chapter_index must be at least 1")
    with db.connection() as connection:
        row = connection.execute(
            "SELECT MAX(chapter_index) FROM kb_source_meta WHERE work_id = ?",
            (work_id,),
        ).fetchone()
    latest_chapter = row[0] if row is not None else None
    if (
        latest_chapter is not None
        and chapter_index > int(latest_chapter) + 1
        and not allow_future
    ):
        raise ValueError(
            f"chapter_index {chapter_index} is beyond the next chapter after "
            f"{latest_chapter}; pass allow_future=true to compile ahead"
        )
    profile = get_work_profile(db, work_id)
    entities = list_entities(db, work_id, at_chapter=chapter_index)
    active = {entity["canonical_name"]: entity for entity in entities}
    matched = [
        entity for entity in entities
        if entity["canonical_name"] in outline
        or any(alias in outline for alias in entity.get("aliases", []))
    ]
    protagonist = profile.get("protagonist_name")
    protagonist_entity = active.get(protagonist) if protagonist else None
    if protagonist:
        matched_names = {entity["canonical_name"] for entity in matched}
        for related in related_entities(
            db, work_id, protagonist, limit=10, at_chapter=chapter_index,
        ):
            if related["name"] in matched_names:
                continue
            entity = active.get(related["name"])
            if entity is not None:
                matched.append(entity)
                matched_names.add(related["name"])

    modules = profile.get("archive_modules") or [
        dict(module) for module in DEFAULT_ARCHIVE_MODULES
    ]
    sections: list[str] = []
    rendered_network = False
    for module in modules:
        if not isinstance(module, dict):
            continue
        title = str(module.get("title") or "").strip() or "未命名模块"
        kind = str(module.get("kind") or "records").strip()
        category = str(module.get("category") or "").strip()
        sections.append(f"### {title}")
        if kind == "meta":
            sections.append(f"- 类型：{profile.get('genre') or '未设置'}")
            sections.append(f"- 世界背景：{profile.get('world_summary') or '未设置'}")
        elif kind == "characters":
            for entity in matched[:20]:
                snapshot = get_snapshot(
                    db, work_id, entity["canonical_name"], at_chapter=chapter_index,
                )
                state = snapshot["dynamic_state"] if snapshot else {}
                sections.append(
                    f"- {entity['canonical_name']}（{entity.get('entity_type') or 'unknown'}，"
                    f"{snapshot['lifecycle_status'] if snapshot else 'active'}）"
                    f"位置：{state.get('current_location') or '未知'}"
                )
            if not matched:
                sections.append("- （本章未匹配到人物）")
        elif kind == "protagonist":
            if protagonist_entity:
                snapshot = get_snapshot(
                    db, work_id, protagonist_entity["canonical_name"],
                    at_chapter=chapter_index,
                )
                sections.append(
                    f"- 硬设定：{json.dumps(protagonist_entity['hard_rules'], ensure_ascii=False)}"
                )
                sections.append(
                    f"- 当前状态：{json.dumps(snapshot['dynamic_state'] if snapshot else {}, ensure_ascii=False)}"
                )
            else:
                sections.append("- （未设置主角）")
        elif kind == "records":
            records = list_story_records(
                db, work_id, category=category or None, at_chapter=chapter_index,
            )
            if category == "foreshadow":
                unrevealed = [
                    record for record in records
                    if not record["payload"].get("is_revealed")
                ]
                if unrevealed:
                    for record in unrevealed:
                        payload = record["payload"]
                        surface = (
                            payload.get("surface_action") or payload.get("surface")
                            or "反派按表象行动"
                        )
                        blind = (
                            payload.get("protagonist_blind_spot")
                            or "主角当前不知情，严禁写主角起疑"
                        )
                        sections.append(
                            f"- [反派表象行为：{surface}；主角认知盲区锁：{blind}]"
                        )
                else:
                    sections.append("- （暂无未揭穿伏笔）")
            elif records:
                for record in records:
                    sections.append(
                        f"- {json.dumps(record['payload'], ensure_ascii=False)}"
                    )
            else:
                sections.append("- （暂无记录）")
            if category == "active_storyline":
                for timer in list_story_records(
                    db, work_id, category="timer", at_chapter=chapter_index,
                ):
                    sections.append(
                        f"- 倒计时：{timer['payload'].get('name')} "
                        f"剩余 {timer['payload'].get('chapters_remaining')} 章"
                    )
        elif kind == "chapter_memory":
            records = []
            for record_category in ("scene", "cognition", "thread", "state_delta"):
                records.extend(list_story_records(
                    db, work_id, category=record_category,
                    at_chapter=chapter_index,
                ))
            if not records:
                sections.append("- （暂无章节记忆）")
            for record in records:
                payload = record["payload"]
                if record["category"] == "scene":
                    sections.append(
                        f"- [{payload.get('name') or '场景'}] "
                        f"{payload.get('causal_paragraph') or ''}"
                    )
                elif record["category"] == "cognition":
                    label = {
                        "judgment": "判断",
                        "rumor": "传闻",
                        "lie": "谎言",
                        "update": "认知更新",
                        "info_gap": "信息差",
                        "unknown": "未知",
                    }.get(str(payload.get("type") or ""), payload.get("type"))
                    sections.append(
                        f"- {label}·{payload.get('holder')}："
                        f"{payload.get('content') or ''}"
                    )
                elif record["category"] == "thread":
                    sections.append(
                        f"- [{payload.get('thread')}·{payload.get('transition')}] "
                        f"{payload.get('next_condition') or ''}"
                    )
                else:
                    sections.append(
                        f"- {payload.get('category')}·{payload.get('entity')}："
                        f"{payload.get('field') or ''} {payload.get('to') or ''}"
                    )
        elif kind == "storyline_network":
            network_text = _storyline_network_markdown(db, work_id, chapter_index)
            if network_text:
                sections.append(network_text)
                rendered_network = True
            else:
                sections.append("- （暂无生效线网批次）")
        else:
            sections.append("- （未知模块类型）")

    if include_network and not rendered_network:
        network_text = _storyline_network_markdown(db, work_id, chapter_index)
        if network_text:
            sections.append("### 当前线网")
            sections.append(network_text)

    previous = ""
    with db.connection() as connection:
        row = connection.execute(
            """
            SELECT content_raw FROM kb_source_meta
            WHERE work_id=? AND chapter_index=?
            """,
            (work_id, chapter_index - 1),
        ).fetchone()
        if row is not None and row["content_raw"]:
            previous = row["content_raw"]
    return {
        "work": work_id,
        "genre": profile.get("genre"),
        "chapter_index": chapter_index,
        "previous_chapter_raw": previous,
        "compiled_archive_markdown": "\n".join(sections),
        "matched_style_anchors": [
            record["payload"].get("sanitized_text", "")
            for record in list_story_records(
                db, work_id, category="style_anchor", at_chapter=chapter_index,
            )
            if record["payload"].get("sanitized_text")
        ][:5],
    }


def _parse_amount(value: str) -> int | None:
    text = value.strip().replace(",", "")
    match = re.match(r"^(-?\d+(?:\.\d+)?)", text)
    if match:
        return int(float(match.group(1)))
    chinese = re.sub(r"[^零一二三四五六七八九十百千万两]", "", text)
    if not chinese:
        return None
    digits = {
        "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    }
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    total = section = number = 0
    for char in chinese:
        if char in digits:
            number = digits[char]
        elif char in units:
            unit = units[char]
            if unit == 10000:
                total += (section + number) * unit
                section = number = 0
            else:
                section += (number or 1) * unit
                number = 0
    return total + section + number


def _audit_structured_changes(
    db: Any, work_id: str, text: str, changes: list[dict], *,
    chapter_index: int | None, profile: dict, protagonist: str | None,
) -> list[dict]:
    violations: list[dict] = []
    state_cache: dict[str, dict] = {}

    def canonical(name: str) -> str:
        entity = resolve_entity(db, work_id, name)
        return entity["canonical_name"] if entity is not None else name

    def state_for(name: str) -> dict:
        key = canonical(name)
        if key not in state_cache:
            snapshot = get_snapshot(db, work_id, key, at_chapter=chapter_index)
            dynamic = (snapshot or {}).get("dynamic_state", {})
            ledger = dynamic.get("inventory_ledger", {})
            state_cache[key] = {
                "balances": {
                    **ledger.get("currency", {}),
                    **dynamic.get("resources", {}),
                },
                "inventory": {
                    str(item): value
                    for item, value in (dynamic.get("inventory") or {}).items()
                },
            }
        return state_cache[key]

    debt_entities = {
        canonical(str(change.get("entity") or ""))
        for change in changes
        if isinstance(change, dict) and str(change.get("kind") or "") == "debt"
    }
    resource_changes = 0
    all_balances: dict[str, Any] = {}
    for change in changes:
        if not isinstance(change, dict):
            continue
        entity_name = str(change.get("entity") or "").strip()
        entity_key = canonical(entity_name)
        state = state_for(entity_name)
        balances = state["balances"]
        inventory = state["inventory"]
        all_balances.update(balances)
        evidence = str(change.get("evidence") or "").strip()
        if evidence and evidence not in text:
            violations.append({
                "type": "EVIDENCE_MISMATCH",
                "entity": entity_key,
                "detail": f"证据未在正文中逐字出现：{evidence[:40]}",
            })
        kind = str(change.get("kind") or "").strip()
        if kind == "debt":
            resource_changes += 1
            continue
        if kind == "item":
            item = str(change.get("item") or change.get("field") or "").strip()
            quantity = _parse_amount(str(
                change.get("quantity") or change.get("amount") or "1"
            ))
            direction = str(change.get("direction") or "").strip()
            current = inventory.get(item, 0)
            if (
                item and direction == "remove" and quantity is not None
                and quantity > (current if isinstance(current, int) else 0)
            ):
                violations.append({
                    "type": "ITEM_ERROR",
                    "entity": entity_key,
                    "detail": f"{item} 移除 {quantity}，当前持有 {current}",
                })
            continue
        if kind != "resource":
            continue
        resource_changes += 1
        field = str(change.get("field") or "").strip()
        balance = balances.get(field)
        if not field or not isinstance(balance, int):
            continue
        amount = _parse_amount(str(change.get("amount") or ""))
        direction = str(change.get("direction") or "").strip()
        has_debt = (
            entity_key in debt_entities
            or bool(change.get("debt"))
            or bool(change.get("allow_debt"))
        )
        if amount is not None and direction == "decrease":
            if amount > balance and not has_debt:
                violations.append({
                    "type": "LEDGER_ERROR",
                    "entity": entity_key,
                    "detail": f"{field} 支出 {amount}，当前账面 {balance}",
                })
            continue
        if amount is not None and direction == "increase":
            continue
        if amount is not None and direction == "set":
            if amount < 0 and not has_debt:
                violations.append({
                    "type": "LEDGER_ERROR",
                    "entity": entity_key,
                    "detail": f"{field} 结算为负数：{amount}",
                })
            continue
        start = _parse_amount(str(change.get("from") or ""))
        end = _parse_amount(str(change.get("to") or ""))
        if start is not None and start != balance:
            violations.append({
                "type": "LEDGER_ERROR",
                "entity": entity_key,
                "detail": f"{field} 起始 {start}，当前账面 {balance}",
            })
        elif end is not None and end < 0 and not has_debt:
            violations.append({
                "type": "LEDGER_ERROR",
                "entity": entity_key,
                "detail": f"{field} 结算为负数：{end}",
            })
    units = [
        str(unit) for unit in (profile.get("resource_units") or [])
        if str(unit).strip()
    ] or sorted(all_balances)
    if resource_changes == 0 and units:
        mentioned = [unit for unit in units if unit in text]
        if mentioned:
            violations.append({
                "type": "NEEDS_REVIEW",
                "entity": protagonist,
                "detail": f"正文提到 {', '.join(mentioned)}，但未抽出资源变化",
            })
    return violations


def audit_draft(
    db: Any, work_id: str, text: str, *, chapter_index: int | None = None,
    changes: list[dict] | None = None,
    skip_ledger_scan: bool = False,
) -> dict:
    violations: list[dict] = []
    entities = list_entities(
        db, work_id, include_inactive=True, at_chapter=chapter_index,
    )
    for entity in entities:
        snapshot = get_snapshot(db, work_id, entity["canonical_name"], at_chapter=chapter_index)
        status = snapshot["lifecycle_status"] if snapshot else entity.get("lifecycle_status")
        names = [entity["canonical_name"], *entity.get("aliases", [])]
        if status in {"dead", "destroyed"} and any(name in text for name in names):
            violations.append({
                "type": "DEAD_CHARACTER_ACTIVE",
                "entity": entity["canonical_name"],
                "detail": f"{entity['canonical_name']} 当前状态为 {status}，正文仍出现该名字",
            })
    profile = get_work_profile(db, work_id)
    protagonist = profile.get("protagonist_name")
    if changes is not None:
        violations.extend(_audit_structured_changes(
            db, work_id, text, changes,
            chapter_index=chapter_index, profile=profile, protagonist=protagonist,
        ))
    if not skip_ledger_scan and protagonist:
        snapshot = get_snapshot(db, work_id, protagonist, at_chapter=chapter_index)
        dynamic = (snapshot or {}).get("dynamic_state", {})
        ledger = dynamic.get("inventory_ledger", {})
        balances = {
            str(name): value
            for name, value in {
                **ledger.get("currency", {}),
                **dynamic.get("resources", {}),
            }.items()
        }
        units = [
            str(unit) for unit in (profile.get("resource_units") or [])
            if str(unit).strip()
        ] or sorted(balances)
        if units:
            unit_pattern = "|".join(re.escape(unit) for unit in units)
            matches = re.findall(
                rf"(?:花了|花费|花掉|支付|消耗|用掉|花去)"
                rf"([零一二三四五六七八九十百千万两0-9]+)"
                rf"[^\s，。；、0-9]{{0,2}}?({unit_pattern})",
                text,
            )
            spend_by_unit: dict[str, int] = {}
            for amount_text, unit in matches:
                amount = _parse_amount(amount_text)
                if amount is not None:
                    spend_by_unit[unit] = spend_by_unit.get(unit, 0) + amount
            for unit, spend in spend_by_unit.items():
                balance = balances.get(unit)
                if isinstance(balance, int) and spend > balance:
                    violations.append({
                        "type": "LEDGER_ERROR",
                        "entity": protagonist,
                        "detail": f"{unit} 支出 {spend}，当前账面 {balance}",
                    })
    return {"passed": not violations, "violations": violations}





















