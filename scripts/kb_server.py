"""Minimal HTTP service for a knowledge database (read + key-protected writes).

Usage:
  FXI_KB_API_KEY=... python scripts/kb_server.py --database data/verify.sqlite3 --port 8766
"""

from __future__ import annotations

import argparse
import asyncio
import httpx
import contextlib
import hmac
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fxi_novel.knowledge import archive, archive_extraction, writing
from fxi_novel.knowledge.consistency_audit import audit_work
from fxi_novel.knowledge.consistency_review import adjudicate_entries_openai
from fxi_novel.knowledge.tokenizer import (
    register_entity_terms,
    reset_query_synonyms,
    set_query_synonyms,
)
from fxi_novel.knowledge.event_reconciliation_service import EventVectorReconciliationService
from fxi_novel.knowledge.graph_parser import KnowledgeGraphParseService
from fxi_novel.knowledge.parse_stage_audit import KnowledgeParseStageAuditRunner
from fxi_novel.knowledge.repository import KnowledgeRepository
from fxi_novel.knowledge.service import KnowledgeService
from fxi_novel.models.gateway import GatewayConfig, ModelGateway, ModelRoute
from fxi_novel.project_paths import project_root
from fxi_novel.storage.database import Database

logger = logging.getLogger(__name__)

INDEX_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>知识库</title>
<style>
 body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:860px;margin:40px auto;padding:0 16px;color:#1f2933}
 input{width:70%;padding:10px;font-size:16px;border:1px solid #cbd2d9;border-radius:6px}
 button{padding:10px 18px;font-size:16px;border:0;border-radius:6px;background:#2563eb;color:#fff;cursor:pointer}
 .hit{border-bottom:1px solid #e4e7eb;padding:14px 0}
 .meta{color:#616e7c;font-size:13px}
 .card{display:inline-block;background:#eef2ff;color:#3730a3;border-radius:4px;padding:2px 6px;margin:2px 4px 2px 0;font-size:12px}
 .text{white-space:pre-wrap;margin-top:6px}
</style></head><body>
<h2>知识库</h2>
<form id="f"><input id="q" placeholder="输入问题或关键词，例如：杨凌 等级"><button>搜索</button></form>
<p class="meta" id="status"></p><div id="out"></div>
<script>
const f=document.getElementById('f'),q=document.getElementById('q'),out=document.getElementById('out'),st=document.getElementById('status');
f.onsubmit=async e=>{e.preventDefault();out.innerHTML='';st.textContent='搜索中…';
 const r=await fetch('/api/search?q='+encodeURIComponent(q.value));const d=await r.json();
 st.textContent=d.hits.length+' 条结果';
 for(const h of d.hits){const div=document.createElement('div');div.className='hit';
  const cards=(h.cards||[]).map(c=>'<span class="card">'+c+'</span>').join('');
  div.innerHTML='<div class="meta">'+(h.source||'')+' · '+h.score.toFixed(4)+'</div>'+cards+'<div class="text"></div>';
  div.querySelector('.text').textContent=h.text;out.appendChild(div);}};
</script></body></html>"""


SWAGGER_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>知识库 API · Swagger</title>
<link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head><body>
<div id="swagger-ui"></div>
<script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script>
window.ui = SwaggerUIBundle({
  url: "/api/openapi.json",
  dom_id: "#swagger-ui",
  deepLinking: true,
  presets: [SwaggerUIBundle.presets.apis],
});
</script>
</body></html>"""


DOCS_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>知识库 API</title>
<style>
 body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:900px;margin:40px auto;padding:0 16px;color:#1f2933;line-height:1.6}
 code{background:#f1f3f5;padding:1px 4px;border-radius:3px}
 table{border-collapse:collapse;width:100%}
 th,td{border-bottom:1px solid #e4e7eb;padding:8px;text-align:left;font-size:14px}
 .m{font-family:ui-monospace,Consolas,monospace;font-weight:600}
 .auth{color:#b45309}
 pre{background:#f8f9fa;padding:12px;border-radius:6px;overflow:auto}
</style></head><body>
<h2>知识库 API</h2>
<p>读接口公开；写接口需要 <code>X-API-Key</code>。OpenAPI: <a href="/api/openapi.json">/api/openapi.json</a> · <a href="/api/openapi.yaml">/api/openapi.yaml</a> · <a href="/swagger">Swagger UI</a></p>
<table>
<tr><th>方法</th><th>路径</th><th>说明</th></tr>
<tr><td class="m">GET</td><td>/health</td><td>健康检查与作品列表</td></tr>
<tr><td class="m">GET</td><td>/api/works</td><td>作品列表</td></tr>
<tr><td class="m auth">POST</td><td>/api/works</td><td class="auth">创建作品</td></tr>
<tr><td class="m auth">PUT</td><td>/api/works/{id}</td><td class="auth">修改作品</td></tr>
<tr><td class="m auth">DELETE</td><td>/api/works/{id}</td><td class="auth">删除作品</td></tr>
<tr><td class="m">GET</td><td>/api/sources?work=</td><td>章节列表</td></tr>
<tr><td class="m auth">POST</td><td>/api/sources</td><td class="auth">上传章节</td></tr>
<tr><td class="m auth">PUT</td><td>/api/sources/{id}</td><td class="auth">编辑章节</td></tr>
<tr><td class="m auth">DELETE</td><td>/api/sources/{id}</td><td class="auth">删除章节</td></tr>
<tr><td class="m">GET</td><td>/api/search?q=&amp;work=&amp;top_k=</td><td>词法检索 + 卡片</td></tr>
<tr><td class="m">GET</td><td>/api/story?work=&amp;category=</td><td>结构化故事记录</td></tr>
<tr><td class="m">GET</td><td>/api/entity?name=&amp;work=</td><td>实体 dossier</td></tr>
<tr><td class="m">GET</td><td>/api/audit?work=&amp;llm=</td><td>设定一致性检查</td></tr>
<tr><td class="m auth">POST</td><td>/api/parse</td><td class="auth">异步解析</td></tr>
<tr><td class="m">GET</td><td>/api/parse/{job_id}</td><td>解析进度与结果</td></tr>
</table>
<h3>示例</h3>
<pre>curl https://kg.zmteams.site/api/search?q=杨凌&amp;work=神域囚徒

curl -X POST https://kg.zmteams.site/api/works \\
  -H "X-API-Key: $FXI_KB_API_KEY" -H "Content-Type: application/json" \\
  -d '{"title":"新作品"}'

curl -X POST https://kg.zmteams.site/api/parse \\
  -H "X-API-Key: $FXI_KB_API_KEY" -H "Content-Type: application/json" \\
  -d '{"work":"新作品"}'</pre>
</body></html>"""


OPENAPI_SPEC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "fxi knowledge base", "version": "1.0"},
    "servers": [{"url": "https://kg.zmteams.site"}],
    "components": {
        "securitySchemes": {
            "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
        },
    },
    "paths": {
        "/health": {"get": {"summary": "Health and works"}},
        "/api/works": {
            "get": {"summary": "List works"},
            "post": {"summary": "Create work", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/works/{id}": {
            "put": {"summary": "Update work", "security": [{"ApiKeyAuth": []}]},
            "delete": {"summary": "Delete work", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/works/{id}/rollback": {
            "post": {
                "summary": "I8 single-chapter rollback",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["from_chapter"],
                        "properties": {
                            "work": {"type": "string"},
                            "from_chapter": {"type": "integer", "minimum": 1},
                        },
                    }}},
                },
            },
        },
        "/api/sources": {
            "get": {"summary": "List sources"},
            "post": {"summary": "Upload source", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/sources/{id}": {
            "put": {"summary": "Edit source", "security": [{"ApiKeyAuth": []}]},
            "delete": {"summary": "Delete source", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/search": {"get": {"summary": "Lexical search with cards"}},
        "/api/story": {"get": {"summary": "Structured story records"}},
        "/api/canonical": {"get": {"summary": "Canonical archive entries"}},
        "/api/canonical/apply": {
            "post": {"summary": "Apply canonical archive changes", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/canonical/duplicates": {"get": {"summary": "Find duplicate canonical entries"}},
        "/api/canonical/dedupe": {
            "post": {"summary": "Archive lower-priority canonical duplicates", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/reconcile": {"get": {"summary": "Reconcile evidence with canonical changes"}},
        "/api/archive_changes": {"get": {"summary": "Canonical change log"}},
        "/api/entity": {"get": {"summary": "Entity dossier"}},
        "/api/work_types": {
            "get": {"summary": "Registered work types"},
            "post": {"summary": "Register work type", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/work_profile": {
            "get": {"summary": "Work profile"},
            "post": {"summary": "Update work profile", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/story_record": {
            "get": {"summary": "Archive story records"},
            "post": {"summary": "Add archive story record", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/compile_archive": {
            "post": {"summary": "Compile archive modules", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/documents": {
            "get": {"summary": "List or read document artifacts"},
            "post": {"summary": "Save document artifact", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/documents/review": {
            "post": {
                "summary": "Accept or reject artifact",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["work", "action"],
                        "properties": {
                            "work": {"type": "string"},
                            "document_id": {"type": "string"},
                            "kind": {"type": "string"},
                            "scope_key": {"type": "string"},
                            "version": {"type": "integer"},
                            "action": {"type": "string", "enum": ["accept", "reject"]},
                            "note": {"type": "string"},
                            "base_version": {"type": "integer"},
                        },
                        "anyOf": [
                            {"required": ["document_id"]},
                            {"required": ["kind", "scope_key", "version"]},
                        ],
                    }}},
                },
            },
        },
        "/api/documents/reproject": {
            "post": {"summary": "Replay chapter-memory projection", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/documents/search": {"get": {"summary": "Search active document artifacts"}},
        "/api/context": {"get": {"summary": "Assemble next-chapter context"}},
        "/api/audit": {
            "get": {"summary": "Consistency audit"},
            "post": {"summary": "Draft audit", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/parse": {
            "post": {"summary": "Start async parse", "security": [{"ApiKeyAuth": []}]},
        },
        "/api/parse/{job_id}": {"get": {"summary": "Parse job status and progress"}},
        "/docs": {"get": {"summary": "API documentation"}},
        "/api/openapi.json": {"get": {"summary": "OpenAPI document"}},
    },
}


def _document_text(document: dict) -> str:
    """Best readable text for an artifact.

    External writers often post structured ``content`` without a rendered
    markdown; without this fallback such artifacts would silently contribute
    nothing to /api/context.
    """
    text = str(document.get("content_markdown") or "").strip()
    if text:
        return text
    content = document.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, dict):
        return ""
    if content.get("scenes"):
        try:
            from fxi_novel.knowledge.archive_extraction import render_chapter_memory
            rendered = str(render_chapter_memory(content) or "").strip()
            if rendered:
                return rendered
        except Exception:  # noqa: BLE001 - fall back to raw JSON below
            pass
    return json.dumps(content, ensure_ascii=False)


def _chapter_from_title(title) -> int | None:
    match = re.search(r"第0*(\d+)章", str(title or ""))
    return int(match.group(1)) if match else None


def _first_present(mapping: dict, keys: tuple[str, ...]):
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return value
    return ""


def _canonical_markdown(records: list[dict]) -> str:
    groups: dict[str, list[str]] = {}
    for record in records:
        payload = record.get("payload") or {}
        module = str(record.get("module") or "未分模块")
        subject = str(payload.get("subject") or payload.get("entity") or "")
        predicate = str(payload.get("predicate") or payload.get("field") or "")
        value = payload.get("value", payload.get("to", ""))
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        line = f"- {subject}·{predicate}：{value}"
        groups.setdefault(module, []).append(line)
    lines = []
    for module in sorted(groups):
        lines.append(f"### 模块 {module}")
        lines.extend(groups[module])
    return "\n".join(lines)


CONTEXT_FUNNEL_MAX_CHARS = 7_000
CONTEXT_RECENT_WINDOW = 12
CONTEXT_RESOLVED_GRACE = 3
CONTEXT_HOT_COG_LIMIT = 6
CONTEXT_RULE_LIMIT = 25
CONTEXT_PANEL_VERBOSE_LIMIT = 12
CONTEXT_TOTAL_BUDGET = 8_000
# The storyline prompt forbids chapter numbers; this strips any leak defensively.
CONTEXT_NETWORK_MAX_STALE = 40
CONTEXT_NETWORK_CHAR_CAP = 3_000
# Second round: if the full draft plus evidence breaks the JSON reply, retry
# with the draft trimmed to this many characters before giving up.
STORYLINE_ROUND2_BASE_CHARS = 6_000
STORYLINE_CHAPTER_LEAK = re.compile(r"第[零一二三四五六七八九十百千\d]+[章节回]|ch\s*\d+|[（(]\s*\d+\s*[)）]")
CONTEXT_WARM_CHAR_BUDGET = 1_500


def _split_names(value: Any) -> list[str]:
    parts: list[str] = []
    for chunk in str(value or "").replace("，", ",").replace("、", ",").split(","):
        chunk = chunk.strip()
        if chunk:
            parts.append(chunk)
    return parts


PLACE_SUFFIXES = (
    "村", "城", "镇", "森林", "山脉", "行省", "大陆", "草原", "沙漠",
    "峡谷", "岛", "峰", "谷", "关", "省", "州", "府", "县", "庄园",
    "平原", "沼泽", "冰原", "遗迹", "祭坛", "后山", "山",
)
ORG_SUFFIXES = (
    "门", "殿", "宗", "帮", "会", "阁", "学院", "书院", "军团", "公会",
    "教会", "盟", "家族", "堂", "派", "府", "塔", "楼",
)
PLACE_PATTERN = re.compile(
    r"[\u4e00-\u9fa5]{1,6}(?:" + "|".join(ORG_SUFFIXES + PLACE_SUFFIXES) + r")"
)
# Generic words the suffix scan would otherwise promote into the legend.
MASK_STOPWORDS = frozenset({
    "食堂", "大门", "大殿", "学院", "村口", "山顶", "后山", "山", "城", "村",
    "镇", "府", "关", "房间", "院子", "大门外", "小山村", "房间内", "山包",
    "前门", "后门", "门口", "公门", "会", "门",
})
# Fragments that start like a real name but are descriptions, not proper nouns.
MASK_NAME_PREFIX_SKIP = (
    "前世", "本章", "当前", "自身", "自己", "外门", "内门", "这个", "某个",
    "整个", "全", "半", "两", "三", "四", "五", "六", "七", "八", "九", "十",
)


class EntityMasker:
    """Replace proper nouns with stable structural codes for de-identified beats.

    Order matters: longer names are replaced first so "唐三" never eats a part of
    "唐三藏", and the protagonist is always [主角]. Place and organization names
    are harvested from map rows, from ``char:*:location`` values and from the
    entity table, because canon often mentions "圣魂村" or "唐门" only inside a
    location string rather than as a dedicated map key.
    """

    def __init__(self, db: Any, work_id: str) -> None:
        profile = archive.get_work_profile(db, work_id)
        self.protagonist = str(profile.get("protagonist_name") or "").strip()
        self.mapping: dict[str, str] = {}
        people: list[str] = []
        abilities: list[str] = []
        assets: list[str] = []
        places: list[str] = []
        orgs: list[str] = []
        for row in archive.overlay_canonical_rows(db, work_id):
            payload = row.get("payload") or {}
            ns = str(payload.get("ns") or "")
            subject = str(payload.get("subject") or "").strip()
            key = str(payload.get("predicate") or "").strip()
            value = str(payload.get("value") or "").strip()
            if ns == "char":
                # Only the subject is a person: slot names like identity or
                # voiceprint must never enter the cast list.
                if subject and subject not in people:
                    people.append(subject)
                if key == "location":
                    for name, slot in _harvest_place_names(value):
                        bucket = places if slot == "place" else orgs
                        if name not in bucket:
                            bucket.append(name)
                elif key == "identity":
                    for name, slot in _harvest_place_names(value, org_only=True):
                        bucket = places if slot == "place" else orgs
                        if name not in bucket:
                            bucket.append(name)
            elif ns == "rel":
                for name in (subject, key):
                    if name and name not in people:
                        people.append(name)
            elif ns == "ability" and key:
                abilities.append(key)
            elif ns == "asset" and key:
                assets.append(key)
            elif ns == "map" and key:
                for name, slot in _harvest_place_names(key):
                    bucket = places if slot == "place" else orgs
                    if name not in bucket and name not in people:
                        bucket.append(name)
        for entity in archive.list_entities(db, work_id):
            name = str(entity.get("canonical_name") or "").strip()
            if not name or name in people:
                continue
            for candidate, slot in _harvest_place_names(name):
                bucket = places if slot == "place" else orgs
                if candidate not in bucket:
                    bucket.append(candidate)
        parent = archive.work_overlay(db, work_id)
        if parent is not None:
            for entity in archive.list_entities(db, parent["parent_id"]):
                name = str(entity.get("canonical_name") or "").strip()
                if not name or name in people:
                    continue
                for candidate, slot in _harvest_place_names(name):
                    bucket = places if slot == "place" else orgs
                    if candidate not in bucket:
                        bucket.append(candidate)
        if not self.protagonist and people:
            self.protagonist = people[0]
        if self.protagonist:
            people = [self.protagonist] + [n for n in people if n != self.protagonist]
        for index, name in enumerate(n for n in people if n):
            code = "[主角]" if name == self.protagonist else f"[人物{_letter(index)}]"
            self.mapping.setdefault(name, code)
        for index, name in enumerate(dict.fromkeys(abilities), start=1):
            self.mapping.setdefault(name, f"[能力{index}]")
        for index, name in enumerate(dict.fromkeys(assets), start=1):
            self.mapping.setdefault(name, f"[道具{index}]")
        places = [
            name for name in _drop_contained_names(list(dict.fromkeys(places)))
            if name not in people
        ]
        orgs = [
            name for name in _drop_contained_names(list(dict.fromkeys(orgs)))
            if name not in people and name not in places
        ]
        for index, name in enumerate(places, start=1):
            self.mapping.setdefault(name, f"[地点{index}]")
        for index, name in enumerate(orgs, start=1):
            self.mapping.setdefault(name, f"[势力{index}]")
        self._pattern = (
            re.compile("|".join(
                re.escape(name)
                for name in sorted(self.mapping, key=len, reverse=True)
            ))
            if self.mapping else None
        )

    def mask(self, text: str) -> str:
        if not self._pattern or not text:
            return text
        return self._pattern.sub(
            lambda match: self.mapping.get(match.group(0), match.group(0)), text,
        )

    def legend(self) -> dict[str, str]:
        return dict(sorted(self.mapping.items(), key=lambda item: item[1]))


def _harvest_place_names(text: str, *, org_only: bool = False) -> list[tuple[str, str]]:
    """Pull place/organization names out of free text or a map/location value.

    "圣魂村" and "唐门" usually live inside a location or identity string rather
    than in a dedicated map key, so the masker reads them out by suffix.
    ``org_only`` is used for identity strings, where only faction names like
    唐门 or 武魂殿 make sense and stray place fragments must not leak in.
    """
    results: list[tuple[str, str]] = []
    cleaned = str(text or "").strip()
    if not cleaned:
        return results
    candidates: list[str] = []
    for match in PLACE_PATTERN.finditer(cleaned):
        chunk = match.group(0)
        variants = [chunk]
        # "唐门外门" only matches as a whole, but the faction is "唐门", so add
        # every shorter prefix that also ends on a known suffix.
        for index in range(2, len(chunk)):
            prefix = chunk[:index]
            if any(prefix.endswith(suffix) for suffix in ORG_SUFFIXES + PLACE_SUFFIXES):
                variants.append(prefix)
        for name in variants:
            # "圣魂村村" happens when the text continues with a suffix character.
            while len(name) > 3 and name[-1] == name[-2]:
                name = name[:-1]
            if len(name) < 2 or name in MASK_STOPWORDS:
                continue
            if any(name.startswith(prefix) for prefix in MASK_NAME_PREFIX_SKIP):
                continue
            is_org = any(name.endswith(suffix) for suffix in ORG_SUFFIXES)
            if org_only and (not is_org or len(name) > 4):
                continue
            if name not in candidates:
                candidates.append(name)
    # A longer capture that merely contains a shorter real name is noise.
    for name in candidates:
        if any(
            other != name and other in name and len(other) >= 2
            for other in candidates
        ):
            continue
        slot = "org" if any(name.endswith(suffix) for suffix in ORG_SUFFIXES) else "place"
        results.append((name, slot))
    return results


def _drop_contained_names(names: list[str]) -> list[str]:
    """Keep the shortest form when one candidate is a substring of another."""
    kept: list[str] = []
    for name in names:
        if any(other != name and other in name for other in names):
            continue
        if name not in kept:
            kept.append(name)
    return kept


def _letter(index: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA; keeps codes short for long casts."""
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


class ContextFunnel:
    """Hot / Warm / Cold trim so context stays bounded as the book grows.

    Hot: protagonist plus every character seen in the last twelve chapters or
    named by an open thread, with the full panel. Warm: everyone else folded to
    one line, plus the shared rule list. Cold: resolved threads (only the last
    few) and consumed assets are dropped entirely.
    """

    def __init__(self, db: Any, work_id: str, chapter_index: int, *,
                 protagonist: str | None, max_chars: int) -> None:
        self.db = db
        self.work_id = work_id
        self.chapter_index = chapter_index
        self.protagonist = protagonist
        self.max_chars = max_chars
        rows = archive.overlay_canonical_rows(db, work_id, chapter_index)
        self.by_ns: dict[str, list[dict]] = {}
        for record in rows:
            payload = record.get("payload") or {}
            ns = str(payload.get("ns") or "fact")
            self.by_ns.setdefault(ns, []).append(record)

    def _subjects(self, ns: str) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for record in self.by_ns.get(ns, []):
            subject = str((record.get("payload") or {}).get("subject") or "")
            if subject:
                grouped.setdefault(subject, []).append(record)
        return grouped

    def active_people(self) -> set[str]:
        names: set[str] = set()
        cutoff = self.chapter_index - CONTEXT_RECENT_WINDOW
        try:
            scenes = archive.list_scene_records(
                self.db, self.work_id, max_chapter=self.chapter_index, limit=10000,
            )
        except Exception:  # noqa: BLE001 - funnel must never break the request
            scenes = []
        for scene in scenes:
            if int(scene.get("chapter") or 0) >= cutoff:
                names.update(scene.get("participants") or [])
        for record in self.open_threads():
            names.update(_split_names((record.get("payload") or {}).get("who")))
        return names

    def open_threads(self) -> list[dict]:
        return [
            record for record in self.by_ns.get("thread", [])
            if str((record.get("payload") or {}).get("status") or "").lower()
            in {"open", "progressing", "blocked"}
        ]

    def resolved_threads(self) -> list[dict]:
        return [
            record for record in self.by_ns.get("thread", [])
            if str((record.get("payload") or {}).get("status") or "").lower()
            == "resolved"
        ]

    def render(self) -> dict:
        chars = self._subjects("char")
        abilities = self._subjects("ability")
        assets = self._subjects("asset")
        rels = self.by_ns.get("rel", [])
        cogs = self.by_ns.get("cog", [])
        active = self.active_people()
        hot = {name for name in chars if name in active}
        if self.protagonist and self.protagonist in chars:
            hot.add(self.protagonist)
        warm = sorted(set(chars) - hot)
        # Keep the hot cast on hand: the rule block ranks by relevance to it.
        self._hot_names = set(hot)

        sections: list[dict] = []
        hot_lines: list[str] = []
        for name in sorted(hot, key=lambda item: (item != self.protagonist, item)):
            hot_lines.extend(self._character_block(
                name, chars[name], abilities.get(name, []),
                assets.get(name, []), rels, cogs,
            ))
        hot_lines.extend(self._thread_lines(self.open_threads(), "活跃线索"))
        hot_lines.extend(self._map_lines())
        sections.append({
            "name": "hot", "label": "热度层：主角与近 12 章活跃角色",
            "text": "\n".join(hot_lines), "chars": len("\n".join(hot_lines)),
        })

        warm_lines = [
            f"- {name}｜{self._one_line_identity(chars[name])}"
            for name in warm
        ]
        warm_lines.extend(self._rule_lines())
        warm_text = "\n".join(warm_lines)
        sections.append({
            "name": "warm", "label": "折叠层：久未出场角色与通用规则",
            "text": warm_text, "chars": len(warm_text),
        })

        recent_resolved = [
            record for record in self.resolved_threads()
            if int(record.get("chapter_index") or 0)
            >= self.chapter_index - CONTEXT_RESOLVED_GRACE
        ]
        cold_lines = [self._thread_line(record) + "（已结线）" for record in recent_resolved]
        cold_text = "\n".join(cold_lines)
        sections.append({
            "name": "cold", "label": "近 3 章刚结线的结论",
            "text": cold_text, "chars": len(cold_text),
        })

        budget = self.max_chars
        kept: list[str] = []
        used = 0
        truncated = False
        for section in sections:
            block = f"## {section['label']}\n{section['text']}"
            if used + len(block) <= budget:
                kept.append(block)
                used += len(block)
                continue
            remain = budget - used
            if remain > 200:
                kept.append(f"## {section['label']}\n{section['text'][: remain - 20]}")
                used = budget
            truncated = True
            break
        return {
            "markdown": "\n\n".join(kept),
            "chars": used,
            "truncated": truncated,
            "sections": [
                {key: section[key] for key in ("name", "label", "chars")}
                for section in sections
            ],
            "hot_people": sorted(hot),
            "warm_people": warm,
            "dropped": {
                "resolved_threads": len(self.resolved_threads()) - len(recent_resolved),
                "consumed_assets": self._consumed_assets(),
            },
        }

    def _fold_panel(
        self, rows: list[dict], label: str,
    ) -> str:
        """Sort a growing panel by recency and keep long tails name-only.

        A late-book protagonist carries 25+ skills; showing every description
        would blow up the Hot layer, so only the twelve most recent stay verbose.
        """
        ordered = sorted(
            rows,
            key=lambda record: (
                int(record.get("chapter_index") or 0),
                str((record.get("payload") or {}).get("predicate") or ""),
            ),
            reverse=True,
        )
        parts: list[str] = []
        for index, record in enumerate(ordered):
            payload = record.get("payload") or {}
            name = str(payload.get("predicate") or "")
            value = str(payload.get("value") or "")
            if index < CONTEXT_PANEL_VERBOSE_LIMIT:
                parts.append(f"{name}={value}")
            else:
                parts.append(name)
        if len(ordered) > CONTEXT_PANEL_VERBOSE_LIMIT:
            parts.append(f"（其余 {len(ordered) - CONTEXT_PANEL_VERBOSE_LIMIT} 项仅列名）")
        return f"- {label}：" + "；".join(parts)

    def _character_block(
        self, name: str, char_rows: list[dict], ability_rows: list[dict],
        asset_rows: list[dict], rels: list[dict], cogs: list[dict],
    ) -> list[str]:
        lines = [f"### {name}"]
        for record in char_rows:
            payload = record.get("payload") or {}
            slot = str(payload.get("predicate") or "")
            value = str(payload.get("value") or "")
            if value:
                lines.append(f"- {slot}：{value}")
        if ability_rows:
            lines.append(self._fold_panel(ability_rows, "能力"))
        if asset_rows:
            lines.append(self._fold_panel(asset_rows, "资产"))
        for record in rels:
            payload = record.get("payload") or {}
            if str(payload.get("subject") or "") != name:
                continue
            lines.append(f"- 关系→{payload.get('predicate')}：{payload.get('value')}")
        subject_cogs = [
            record for record in cogs
            if str((record.get("payload") or {}).get("subject") or "") == name
        ]
        subject_cogs.sort(
            key=lambda record: int(record.get("chapter_index") or 0), reverse=True,
        )
        for record in subject_cogs[:CONTEXT_HOT_COG_LIMIT]:
            payload = record.get("payload") or {}
            lines.append(f"- 认知·{payload.get('predicate')}：{payload.get('value')}")
        return lines

    def _one_line_identity(self, char_rows: list[dict]) -> str:
        parts: list[str] = []
        for record in char_rows:
            payload = record.get("payload") or {}
            if str(payload.get("predicate") or "") in {"identity", "realm_power"}:
                parts.append(str(payload.get("value") or ""))
        last_chapter = max(
            (int(record.get("chapter_index") or 0) for record in char_rows), default=0,
        )
        summary = "｜".join(part for part in parts if part) or "无面板"
        return f"{summary}（最后出场 ch{last_chapter}）"

    def _thread_lines(self, records: list[dict], label: str) -> list[str]:
        if not records:
            return []
        return [f"- {label}：" + self._thread_line(record) for record in records]

    def _thread_line(self, record: dict) -> str:
        payload = record.get("payload") or {}
        return (
            f"{payload.get('predicate')}（{payload.get('status')}）"
            f"：{str(payload.get('value') or '')[:120]}"
        )

    def _map_lines(self) -> list[str]:
        rows = sorted(
            self.by_ns.get("map", []),
            key=lambda record: int(record.get("chapter_index") or 0),
            reverse=True,
        )
        return [
            f"- 地图·{str((record.get('payload') or {}).get('predicate') or '')}"
            f"：{str((record.get('payload') or {}).get('value') or '')[:120]}"
            for record in rows[:3]
        ]

    def _rule_lines(self) -> list[str]:
        """Rules folded to one line each, capped and relevance-ordered.

        Fifty chapters already carry sixty rules; five hundred would drown the
        prompt, so only rules mentioning a hot entity or the current map survive,
        then the most recent ones, and the whole block is capped by characters.
        """
        rows = sorted(
            self.by_ns.get("rule", []),
            key=lambda record: int(record.get("chapter_index") or 0),
            reverse=True,
        )
        keywords = set(self._hot_names) | set(self._map_keywords())
        scored: list[tuple[int, int, dict]] = []
        for record in rows:
            payload = record.get("payload") or {}
            text = f"{payload.get('predicate') or ''}{payload.get('value') or ''}"
            relevance = 1 if any(word in text for word in keywords if word) else 0
            scored.append((relevance, int(record.get("chapter_index") or 0), record))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        lines: list[str] = []
        used = 0
        for _, _, record in scored[:CONTEXT_RULE_LIMIT]:
            payload = record.get("payload") or {}
            line = (
                f"- 规则·{payload.get('predicate') or ''}"
                f"：{str(payload.get('value') or '')[:80]}"
            )
            if used + len(line) > CONTEXT_WARM_CHAR_BUDGET:
                break
            used += len(line)
            lines.append(line)
        return lines

    def _map_keywords(self) -> set[str]:
        words: set[str] = set()
        for record in self.by_ns.get("map", []):
            payload = record.get("payload") or {}
            words.add(str(payload.get("predicate") or ""))
        return {word for word in words if word}

    def _consumed_assets(self) -> int:
        count = 0
        for record in self.by_ns.get("asset", []):
            payload = record.get("payload") or {}
            value = str(payload.get("value") or "")
            if any(word in value for word in ("用尽", "耗尽", "已消耗", "全部用掉")):
                count += 1
        return count


class KnowledgeServer:
    def __init__(self, database: Path, *, space: str = "writing", branch: str = "main") -> None:
        self.database = database
        self.space = space
        self.branch = branch
        # Comma-separated keys are accepted, so a key can be rotated by adding
        # the new value first and dropping the old one after the clients move.
        raw_keys = os.environ.get("FXI_KB_API_KEY") or ""
        self.api_keys = [item.strip() for item in raw_keys.split(",") if item.strip()]
        self.api_key = self.api_keys[0] if self.api_keys else None
        self.llm_base_url = os.environ.get("FXI_KB_LLM_BASE_URL") or None
        self.llm_api_key = os.environ.get("FXI_KB_LLM_API_KEY") or None
        self.llm_model = os.environ.get("FXI_KB_LLM_MODEL") or None
        self.jobs_path = database.parent / "parse_jobs.json"
        self._jobs_lock = threading.RLock()
        self.parse_concurrency = max(
            1, min(4, int(os.environ.get("FXI_KB_PARSE_CONCURRENCY", "1")))
        )
        # Chapter memory is one independent model call per chapter, so it can
        # run concurrently while the SQLite writes stay sequential. The cn
        # realm serves 6+ concurrent requests without throttling (measured at
        # 10); the global realm answers 503 no_healthy_account from the third
        # request, so drop this to 2 when running against it.
        self.memory_concurrency = max(
            1, min(16, int(os.environ.get("FXI_KB_MEMORY_CONCURRENCY", "6")))
        )
        self.memory_retries = max(
            0, min(5, int(os.environ.get("FXI_KB_MEMORY_RETRIES", "2")))
        )
        # Reasoning tokens are billed as completion tokens and dominate wall
        # time: "none" is ~3x faster on chapter_memory and ~10x on
        # archive_update. Raise it when a run trades time for deeper recall.
        self.llm_reasoning_effort = (
            os.environ.get("FXI_KB_LLM_REASONING_EFFORT") or "none"
        ).strip().lower()
        raw_max_tokens = os.environ.get("FXI_KB_LLM_MAX_OUTPUT_TOKENS")
        self.llm_max_tokens = (
            int(raw_max_tokens) if raw_max_tokens not in (None, "") else None
        )
        # State changes already exist as structured data in chapter_memory, so
        # they can be written into canonical by code instead of asking a model
        # to point at their index. Off by default until a run has been compared.
        self.state_to_canonical = (
            os.environ.get("FXI_KB_STATE_CANONICAL") or "0"
        ).strip() not in {"0", "", "false", "False"}
        # archive-narrative asks only for non-state entries and no full archive
        # rewrite, which is the cheap shape once state is written by code.
        self.archive_prompt = (
            os.environ.get("FXI_KB_ARCHIVE_PROMPT") or "archive-update"
        ).strip()
        # Narrative mode can cover several chapters in one call: it only emits
        # non-state entries, so chapters no longer depend on each other.
        self.archive_batch = max(
            1, min(20, int(os.environ.get("FXI_KB_ARCHIVE_BATCH", "10")))
        )
        # Unifies chapter_memory and the narrative pass into a single call:
        # scenes, aliases and five-tuple deltas come back together.
        self.unified_extraction = (
            os.environ.get("FXI_KB_UNIFIED") or "0"
        ).strip() not in {"0", "", "false", "False"}
        self.protagonist = (os.environ.get("FXI_KB_PROTAGONIST") or "").strip()
        self.jobs: dict[str, dict] = self._load_jobs()
        self.db = Database(database)
        self.db.initialize()
        archive.ensure_schema(self.db)
        self._read_cache: dict[tuple, dict] = {}
        self.knowledge = KnowledgeService(
            KnowledgeRepository(self.db, embedding_indexing_enabled=False)
        )

    def _load_jobs(self) -> dict[str, dict]:
        try:
            data = json.loads(self.jobs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        jobs: dict[str, dict] = {}
        if isinstance(data, dict):
            data = list(data.values())
        for job in data if isinstance(data, list) else []:
            if not isinstance(job, dict) or not isinstance(job.get("id"), str):
                continue
            if job.get("status") in {"queued", "running"}:
                job["status"] = "interrupted"
                job["error"] = "server restarted before the job finished"
            jobs[job["id"]] = job
        return jobs

    def _save_jobs(self) -> None:
        with self._jobs_lock:
            payload = list(self.jobs.values())[-100:]
            temp = self.jobs_path.with_suffix(".json.tmp")
            temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, self.jobs_path)

    def _update_job(self, job_id: str, **fields) -> None:
        with self._jobs_lock:
            if job_id not in self.jobs:
                return
            self.jobs[job_id].update(fields)
        self._save_jobs()

    def accepted_write_keys(self) -> list[str]:
        """Keys a write request may present (env list plus any manual override)."""
        keys = list(self.api_keys or [])
        if self.api_key and self.api_key not in keys:
            keys.append(self.api_key)
        return keys

    def works(self) -> list[dict]:
        return [
            {"id": row["id"], "title": row["title"]}
            for row in self.knowledge.list_projects(space=self.space)
        ]

    def works_catalog(self) -> dict:
        """Two shelves: the author's own serial work vs reference canons."""
        archive.ensure_works_meta(self.db)
        my_works, reference_works = [], []
        for meta in archive.list_works_meta(self.db):
            settings = list(meta.get("settings") or [])
            item = {
                "work_id": meta["work_id"],
                "title": meta.get("title") or "",
                "work_type": meta.get("work_type"),
                "mode": meta.get("mode"),
                "parent_work_id": meta.get("parent_work_id"),
                "fork_at_chapter": meta.get("fork_at_chapter"),
                "current_chapter": meta.get("current_chapter"),
                "protagonist": meta.get("protagonist"),
                "settings": settings,
                "settings_count": len(settings),
                "canonical_count": archive.work_canonical_count(
                    self.db, meta["work_id"],
                ),
            }
            if meta.get("work_type") == archive.WORK_KIND_AUTHOR:
                my_works.append(item)
            else:
                reference_works.append(item)
        return {
            "my_works": my_works,
            "reference_works": reference_works,
            "total": len(my_works) + len(reference_works),
        }

    def create_or_bind(self, body: dict) -> dict:
        """Create an author work, optionally welding it to a reference canon."""
        title = str(body.get("title") or "").strip()
        if not title:
            raise ValueError("title is required")
        mode = str(body.get("mode") or "original").strip().lower()
        parent_query = str(body.get("parent_work") or "").strip()
        anchor_query = str(body.get("start_anchor_query") or "").strip()
        protagonist = str(body.get("protagonist") or "").strip() or None

        existing = next(
            (row for row in self.works() if row["title"] == title), None,
        )
        if existing is None:
            existing = self.create_work(title, str(body.get("description") or ""))
            created = True
        else:
            created = False

        anchor = None
        parent_id = None
        fork_chapter = int(body.get("fork_at_chapter") or 0)
        if parent_query:
            parent_row = self.resolve_work(parent_query)
            parent_id = parent_row["id"]
            archive.upsert_works_meta(
                self.db, parent_id, title=parent_row["title"],
                work_type=archive.WORK_KIND_REFERENCE, mode="original",
            )
            if anchor_query:
                anchor = writing.locate_anchor(self.db, parent_id, anchor_query)
                if anchor.get("fork_at_chapter"):
                    fork_chapter = int(anchor["fork_at_chapter"])

        meta = archive.upsert_works_meta(
            self.db, existing["id"], title=title,
            work_type=archive.WORK_KIND_AUTHOR,
            mode="fanfic" if (parent_id or mode == "fanfic") else "original",
            parent_work_id=parent_id, fork_at_chapter=fork_chapter,
            current_chapter=int(body.get("current_chapter") or 1),
            protagonist=protagonist,
        )
        if parent_id:
            # Keep the legacy profile in sync so every other endpoint
            # (context, fanfic_pack, deconstruct) inherits the same fork.
            archive.set_work_profile(
                self.db, existing["id"], parent_work_id=parent_id,
                divergence_chapter=fork_chapter,
            )
        deltas = body.get("initial_deltas") or []
        applied = None
        if isinstance(deltas, list) and deltas:
            payload = {"deltas": deltas, "scenes": [], "new_aliases": []}
            applied = archive_extraction.apply_unified_output(
                self.db, existing["id"], 1, payload,
                text=str(body.get("description") or ""),
                prompt_name="works-create-or-bind", prompt_version="1",
                model="author",
            )
            settings = list(meta.get("settings") or [])
            settings.extend(deltas)
            meta = archive.upsert_works_meta(
                self.db, existing["id"], settings=settings,
            )
        return {
            "work_id": existing["id"],
            "title": title,
            "created": created,
            "works_meta": meta,
            "parent_work_id": parent_id,
            "fork_at_chapter": meta.get("fork_at_chapter"),
            "anchor": anchor,
            "initial_deltas_applied": (applied or {}).get("applied", 0),
        }

    def writing_commit_chapter(
        self, work: str | None, *, my_chapter: int, title: str, prose: str,
        deltas: list[dict] | None = None, scenes: list[dict] | None = None,
        canon_ref_chapter: int | None = None,
        advance_fork_chapter: bool = False,
    ) -> dict:
        row = self.resolve_work(work)
        result = writing.commit_chapter(
            self.db, row["id"], my_chapter=my_chapter, title=title, prose=prose,
            deltas=deltas, scenes=scenes, canon_ref_chapter=canon_ref_chapter,
            advance_fork_chapter=advance_fork_chapter,
        )
        return {**result, "work": row["title"]}

    def work_types(self) -> dict:
        return {"work_types": archive.list_work_types(self.db)}

    def register_work_type(self, body: dict) -> dict:
        return archive.register_work_type(
            self.db,
            str(body.get("work_type") or ""),
            label=str(body.get("label") or ""),
            description=str(body.get("description") or ""),
        )

    def work_exists(self, title: str | None) -> bool:
        """Non-raising lookup: does this work title/id exist in this space?"""
        wanted = str(title or "").strip()
        if not wanted:
            return False
        return any(
            row["title"] == wanted or row["id"] == wanted
            for row in self.works()
        )

    def resolve_work(self, title: str | None) -> dict:
        works = self.works()
        if not works:
            raise ValueError("no work in database")
        if not title:
            if len(works) == 1:
                return works[0]
            raise ValueError("work is required when multiple works exist")
        for row in works:
            if row["title"] == title or row["id"] == title:
                return row
        raise ValueError(f"work not found: {title}")

    def source_ids(self, work_id: str) -> list[str]:
        return [
            row["id"]
            for row in self.knowledge.list_sources(space=self.space, work_id=work_id)
        ]

    def search(
        self, query: str, work: str | None, top_k: int, *,
        include_inactive: bool = False, scope: str = "writing",
    ) -> dict:
        row = self.resolve_work(work)
        if scope == "deconstruct":
            hits = archive.search_deconstruct(self.db, row["id"], query, limit=top_k)
            return {
                "work": row["title"], "scope": "deconstruct",
                "hits": [
                    {
                        "category": hit["category"],
                        "chapter_index": hit["chapter_index"],
                        "payload": hit["payload"],
                        "score": 1.0,
                    }
                    for hit in hits
                ],
            }
        archived = archive.list_entities(self.db, row["id"], include_inactive=True)
        inactive = {
            entity["canonical_name"]: entity.get("lifecycle_status")
            for entity in archived
            if entity.get("lifecycle_status") in {"dead", "destroyed"}
        }
        inactive_names = {
            name
            for entity in archived
            if entity.get("lifecycle_status") in {"dead", "destroyed"}
            for name in [entity["canonical_name"], *entity.get("aliases", [])]
        }
        if not include_inactive and query.strip() in inactive_names:
            return {
                "work": row["title"], "hits": [],
                "note": "该实体已死亡/损毁；传 include_inactive=1 可查看历史",
            }
        profile = archive.get_work_profile(self.db, row["id"])
        glossary = [
            entry for entry in (profile.get("glossary") or [])
            if isinstance(entry, dict) and str(entry.get("term") or "").strip()
        ]
        if glossary:
            register_entity_terms([str(entry["term"]) for entry in glossary])
        synonym_map = {
            str(entry["term"]): [str(item) for item in entry.get("synonyms") or []]
            for entry in glossary
        }
        token = set_query_synonyms(synonym_map) if synonym_map else None
        try:
            results, _, meta = asyncio.run(self.knowledge.search_planned(
                [query], space=self.space, work_id=row["id"], top_k=top_k,
                source_ids=self.source_ids(row["id"]), coverage_mode="focused",
                coverage_source_limit=top_k, retrieval_purpose="work_fact",
                branch=self.branch,
            ))
        finally:
            if token is not None:
                reset_query_synonyms(token)
        hits = []
        for item in results:
            text = str(getattr(item, "text", ""))
            if not include_inactive and any(
                name in text and name not in query for name in inactive_names
            ):
                continue
            cards = [
                " · ".join(part for part in (
                    getattr(card, "title", None), getattr(card, "predicate", None),
                    getattr(card, "value", None),
                ) if part)
                for card in (getattr(item, "knowledge_cards", None) or [])
            ]
            cards = [
                f"{card} [已死亡]" if card.split(" · ")[0] in inactive else card
                for card in cards
            ]
            hits.append({
                "score": float(getattr(item, "score", 0.0)),
                "text": str(getattr(item, "text", "")),
                "source": getattr(getattr(item, "source", None), "title", None),
                "chapter_index": _chapter_from_title(
                    getattr(getattr(item, "source", None), "title", None)
                ),
                "cards": cards[:5],
            })
        return {
            "work": row["title"], "mode": meta.get("retrieval_mode"),
            "hits": hits, "inactive_entities": sorted(inactive),
        }

    def story(
        self, work: str | None, category: str | None, page_size: int,
        offset: int = 0, layer: str | None = None,
        *, subject: str | None = None, module: str | None = None,
        info_type: str | None = None, chapter: int | None = None,
        entry_key: str | None = None,
    ) -> dict:
        row = self.resolve_work(work)
        if layer is None:
            layer = str(
                archive.get_work_profile(self.db, row["id"]).get("read_layer")
                or "evidence"
            )
        records = archive.list_story_records(
            self.db, row["id"], category=category,
            only_projected=True, layer=None if layer == "all" else layer,
            status="active",
        )
        if category and not records:
            records = [
                record for record in archive.list_story_records(
                    self.db, row["id"], only_projected=True,
                    layer=None if layer == "all" else layer,
                    status="active",
                )
                if record["payload"].get("graph_category") == category
            ]
        if subject:
            needle = subject.lower()
            records = [
                record for record in records
                if needle in " ".join([
                    str(record.get("entry_key") or ""),
                    str(record["payload"].get("subject") or ""),
                    str(record["payload"].get("entity") or ""),
                    str(record["payload"].get("holder") or ""),
                ]).lower()
            ]
        if module:
            records = [record for record in records if record["module"] == module]
        if info_type:
            records = [
                record for record in records
                if record["info_type"] == info_type
            ]
        if chapter is not None:
            records = [
                record for record in records
                if record["chapter_index"] == int(chapter)
            ]
        if entry_key:
            records = [
                record for record in records
                if record.get("entry_key") == entry_key
            ]
        offset = max(0, int(offset))
        page = records[offset: offset + max(1, int(page_size))]
        items = []
        for record in page:
            payload = record["payload"]
            items.append({
                "category": record["category"],
                "graph_category": payload.get("graph_category"),
                "chapter_index": record["chapter_index"],
                "entry_key": record.get("entry_key"),
                "layer": record.get("layer"),
                "module": record.get("module"),
                "info_type": record.get("info_type"),
                "revision": record.get("revision"),
                "status": record.get("status"),
                "subject": _first_present(
                    payload, ("entity", "holder", "thread", "name", "subject"),
                ),
                "predicate": _first_present(
                    payload, ("field", "kind", "predicate"),
                ) or record["category"],
                "value": _first_present(
                    payload,
                    (
                        "value", "to", "content", "causal_paragraph",
                        "next_condition", "amount", "quantity",
                    ),
                ),
                "quote": payload.get("evidence"),
            })
        next_offset = offset + len(items)
        return {
            "work": row["title"],
            "source": "archive",
            "total": len(records),
            "offset": offset,
            "next_offset": next_offset if next_offset < len(records) else None,
            "items": items,
        }

    def canonical(
        self, work: str | None, module: str | None, info_type: str | None,
        limit: int = 100, offset: int = 0,
        *, subject: str | None = None, entry_key: str | None = None,
    ) -> dict:
        row = self.resolve_work(work)
        records = archive.list_story_records(
            self.db, row["id"], layer="canonical", status="active",
        )
        if module:
            records = [record for record in records if record["module"] == module]
        if info_type:
            records = [
                record for record in records
                if record["info_type"] == info_type
            ]
        if subject:
            needle = subject.lower()
            records = [
                record for record in records
                if needle in " ".join([
                    str(record.get("entry_key") or ""),
                    str(record["payload"].get("subject") or ""),
                    str(record["payload"].get("entity") or ""),
                ]).lower()
            ]
        if entry_key:
            records = [
                record for record in records
                if record.get("entry_key") == entry_key
            ]
        offset = max(0, int(offset))
        page = records[offset: offset + max(1, int(limit))]
        next_offset = offset + len(page)
        return {
            "work": row["title"],
            "total": len(records),
            "offset": offset,
            "next_offset": next_offset if next_offset < len(records) else None,
            "records": page,
        }

    def canonical_duplicates(self, work: str | None) -> dict:
        row = self.resolve_work(work)
        return {
            "work": row["title"],
            "duplicates": archive.find_canonical_duplicates(self.db, row["id"]),
        }

    def dedupe_canonical(self, work: str | None) -> dict:
        row = self.resolve_work(work)
        return {
            "work": row["title"],
            **archive.dedupe_canonical(self.db, row["id"]),
        }

    def apply_canonical(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        chapter_index = body.get("chapter_index")
        if chapter_index is None:
            raise ValueError("chapter_index is required")
        changes = body.get("changes")
        if not isinstance(changes, list):
            raise ValueError("changes must be a list")
        result = archive.apply_archive_changes(
            self.db, row["id"], int(chapter_index), changes,
        )
        return {
            "work": row["title"], "chapter_index": int(chapter_index), **result,
        }

    def reconcile(self, work: str | None, chapter_index: int) -> dict:
        row = self.resolve_work(work)
        return {
            "work": row["title"],
            **archive.reconcile_chapter(self.db, row["id"], int(chapter_index)),
        }

    def archive_changes(
        self, work: str | None, chapter_index: int | None,
        *, module: str | None = None, entry_key: str | None = None,
    ) -> dict:
        row = self.resolve_work(work)
        changes = archive.list_archive_changes(
            self.db, row["id"], chapter_index=chapter_index,
        )
        if module:
            changes = [change for change in changes if change["module"] == module]
        if entry_key:
            changes = [
                change for change in changes
                if change["entry_key"] == entry_key
            ]
        return {"work": row["title"], "changes": changes}

    def events(
        self, work: str | None, chapter: int | None, participant: str | None,
        *, limit: int = 50, offset: int = 0,
    ) -> dict:
        row = self.resolve_work(work)
        events_total = archive.count_scene_records(
            self.db, row["id"], chapter_index=chapter, participant=participant,
        )
        items = archive.list_scene_records(
            self.db, row["id"], chapter_index=chapter, participant=participant,
            limit=limit, offset=offset,
        )
        return {
            "work": row["title"], "total": events_total, "items": items,
        }

    def knowledge_records(
        self, work: str | None, holder: str | None, chapter: int | None,
        *, limit: int = 50, offset: int = 0,
    ) -> dict:
        row = self.resolve_work(work)
        total = archive.count_cognition_records(
            self.db, row["id"], chapter_index=chapter, holder=holder,
        )
        items = archive.list_cognition_records(
            self.db, row["id"], chapter_index=chapter, holder=holder,
            limit=limit, offset=offset,
        )
        return {
            "work": row["title"], "total": total, "items": items,
        }

    def relations(
        self, work: str | None, from_name: str | None, to_name: str | None,
        *, limit: int = 50, offset: int = 0,
    ) -> dict:
        row = self.resolve_work(work)
        all_items = archive.list_relation_records(
            self.db, row["id"], from_name=from_name, to_name=to_name,
            limit=10000,
        )
        return {
            "work": row["title"], "total": len(all_items),
            "items": all_items[offset:offset + limit],
        }

    def relations_between(self, work: str | None, left: str, right: str) -> dict:
        row = self.resolve_work(work)
        items = []
        for source, target, direction in (
            (left, right, f"{left}->{right}"),
            (right, left, f"{right}->{left}"),
        ):
            for item in archive.list_relation_records(
                self.db, row["id"], from_name=source, to_name=target,
            ):
                items.append({**item, "direction": direction})
        unique = {
            (
                item["from"], item["to"], item["relation"],
                item["chapter"], item["direction"],
            ): item
            for item in items
        }
        result = list(unique.values())
        return {
            "work": row["title"], "between": [left, right],
            "total": len(result), "items": result,
        }

    def _state_stamp(self, work_id: str) -> tuple:
        """Cheap fingerprint of a work's state, used to invalidate read caches."""
        with self.db.connection() as connection:
            change = connection.execute(
                """
                SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM kb_archive_change
                WHERE work_id=?
                """,
                (work_id,),
            ).fetchone()
            document = connection.execute(
                """
                SELECT COUNT(*), COALESCE(MAX(version), 0) FROM kb_document
                WHERE work_id=? AND status='active'
                """,
                (work_id,),
            ).fetchone()
        return (int(change[0]), int(change[1]), int(document[0]), int(document[1]))

    def _cached_read(self, key: tuple, build) -> dict:
        """Memoise an expensive read until the work's state stamp changes."""
        cached = self._read_cache.get(key)
        if cached is not None:
            return cached
        value = build()
        if len(self._read_cache) >= 64:
            self._read_cache.pop(next(iter(self._read_cache)))
        self._read_cache[key] = value
        return value

    def entity(
        self, name: str, work: str | None, at_chapter: int | None = None,
        *, limit: int = 20,
    ) -> dict:
        row = self.resolve_work(work)
        key = (
            "entity", row["id"], name, at_chapter, limit,
            self._state_stamp(row["id"]),
        )
        return self._cached_read(
            key,
            lambda: self._entity_uncached(row, name, at_chapter, limit=limit),
        )

    def _entity_uncached(
        self, row: dict, name: str, at_chapter: int | None, *, limit: int,
    ) -> dict:
        canonical = archive.canonical_entries_for_entity(
            self.db, row["id"], name, at_chapter=at_chapter,
        )
        if not any(
            str((entry.get("payload") or {}).get("ns") or "") == "char"
            and str((entry.get("payload") or {}).get("predicate") or "") == "status"
            for entry in canonical
        ):
            # A character with no recorded status is, by default, unharmed.
            canonical = [
                *canonical,
                {
                    "entry_key": f"char:{name}:status",
                    "payload": {
                        "ns": "char", "subject": name, "predicate": "status",
                        "value": archive.STATUS_HEALTHY, "default": True,
                    },
                    "chapter_index": at_chapter,
                },
            ]
        events_total = archive.count_scene_records(
            self.db, row["id"], max_chapter=at_chapter, participant=name,
        )
        events = archive.list_scene_records(
            self.db, row["id"], max_chapter=at_chapter, participant=name,
            limit=limit,
        )
        relation_items = (
            archive.list_relation_records(
                self.db, row["id"], from_name=name, limit=10000,
            )
            + archive.list_relation_records(
                self.db, row["id"], to_name=name, limit=10000,
            )
        )
        relations_all = list({
            (item["from"], item["to"], item["relation"], item["chapter"]): item
            for item in relation_items
        }.values())
        knowledge_total = archive.count_cognition_records(
            self.db, row["id"], max_chapter=at_chapter, holder=name,
        )
        knowledge = archive.list_cognition_records(
            self.db, row["id"], max_chapter=at_chapter, holder=name,
            limit=limit,
        )
        threads_total = archive.count_thread_records(
            self.db, row["id"], max_chapter=at_chapter, entity=name,
        )
        threads = archive.list_thread_records(
            self.db, row["id"], max_chapter=at_chapter, entity=name,
            limit=limit,
        )
        if at_chapter is not None:
            relations_all = [
                item for item in relations_all
                if item.get("chapter") is not None and item["chapter"] <= at_chapter
            ]
        counts = {
            "canonical": len(canonical),
            "events": events_total,
            "relations": len(relations_all),
            "knowledge": knowledge_total,
            "threads": threads_total,
        }
        relations = relations_all[:limit]
        archived = archive.get_entity(self.db, row["id"], name)
        if archived is not None:
            snapshot = archive.get_snapshot(
                self.db, row["id"], name, at_chapter=at_chapter,
            )
            return {
                "work": row["title"], "archive": True, **archived,
                "snapshot": snapshot,
                "canonical": canonical,
                "related": archive.related_entities(
                    self.db, row["id"], name, at_chapter=at_chapter,
                ),
                "events": events,
                "relations": relations,
                "knowledge": knowledge,
                "threads": threads,
                "counts": counts,
            }
        if canonical:
            return {
                "work": row["title"], "archive": False, "entity": name,
                "canonical": canonical, "total": len(canonical),
                "snapshot": None, "related": [],
                "events": events,
                "relations": relations,
                "knowledge": knowledge,
                "threads": threads,
                "counts": counts,
            }
        dossier = self.knowledge.query_entity_dossier(
            space=self.space, work_id=row["id"], entity=name, branch=self.branch,
        )
        return {
            "work": row["title"],
            "entity": name,
            "groups": len(dossier["identity_groups"]),
            "total": dossier["total"],
            "counts": dossier["counts"],
            "relations": dossier["relations"][:50],
            "events": dossier["events"][:50],
        }

    def work_profile(self, work: str | None) -> dict:
        row = self.resolve_work(work)
        return {"work": row["title"], **archive.get_work_profile(self.db, row["id"])}

    def set_work_profile(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        lists: dict[str, list[str] | None] = {}
        for key in ("resource_units", "entity_types", "story_categories"):
            values = body.get(key)
            if values is not None and (
                not isinstance(values, list)
                or any(not isinstance(item, str) for item in values)
            ):
                raise ValueError(f"{key} must be a list of strings")
            lists[key] = [str(item) for item in values] if values else None
        modules = body.get("archive_modules")
        if modules is not None and (
            not isinstance(modules, list)
            or any(not isinstance(module, dict) for module in modules)
        ):
            raise ValueError("archive_modules must be a list of objects")
        glossary = body.get("glossary")
        if glossary is not None and (
            not isinstance(glossary, list)
            or any(not isinstance(entry, dict) for entry in glossary)
        ):
            raise ValueError("glossary must be a list of objects")
        allow_debt = body.get("allow_debt")
        if allow_debt is not None and not isinstance(allow_debt, bool):
            raise ValueError("allow_debt must be a boolean")
        read_layer = body.get("read_layer")
        if read_layer is not None and read_layer not in {"evidence", "canonical"}:
            raise ValueError("read_layer must be evidence or canonical")
        # 拆书参考绑定与创作模式元数据（轻量，不参与核心查询路径）
        space_role = body.get("space_role")
        if space_role is not None:
            space_role = str(space_role).strip()
            if space_role not in archive.SPACE_ROLES:
                raise ValueError(
                    f"space_role must be one of {sorted(archive.SPACE_ROLES)}"
                )
        inspiration_work = body.get("inspiration_work")
        if inspiration_work is not None:
            inspiration_work = str(inspiration_work).strip() or None
            if inspiration_work and not self.work_exists(inspiration_work):
                raise ValueError(
                    f"inspiration_work not found: {inspiration_work}"
                )
        current_chapter = body.get("current_chapter")
        if current_chapter is not None:
            if isinstance(current_chapter, bool) or not isinstance(current_chapter, int):
                raise ValueError("current_chapter must be an integer")
            if current_chapter < 1:
                raise ValueError("current_chapter must be at least 1")
        return {
            "work": row["title"],
            **archive.set_work_profile(
                self.db, row["id"],
                work_type=body.get("work_type"),
                genre=body.get("genre"),
                world_summary=body.get("world_summary"),
                protagonist_name=body.get("protagonist_name"),
                resource_units=lists["resource_units"],
                entity_types=lists["entity_types"],
                story_categories=lists["story_categories"],
                archive_modules=modules,
                glossary=glossary,
                allow_debt=allow_debt,
                read_layer=read_layer,
                space_role=space_role,
                inspiration_work=inspiration_work,
                current_chapter=current_chapter,
            ),
        }

    def upsert_entity(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        name = str(body.get("name") or "").strip()
        if not name:
            raise ValueError("name is required")
        entity = archive.upsert_entity(
            self.db, row["id"], name,
            aliases=[str(item) for item in body.get("aliases") or []],
            entity_type=body.get("entity_type"),
            role_tier=body.get("role_tier"),
            hard_rules=body.get("hard_rules"),
            overwrite_hard_rules=bool(body.get("overwrite_hard_rules")),
        )
        snapshot = None
        if body.get("chapter_index") is not None:
            snapshot = archive.write_snapshot(
                self.db, row["id"], entity["canonical_name"],
                int(body["chapter_index"]),
                lifecycle_status=str(body.get("lifecycle_status") or "active"),
                dynamic_state=body.get("dynamic_state"),
                cognition=body.get("cognition_and_relations"),
            )
        return {"work": row["title"], **entity, "snapshot": snapshot}

    def compile_archive(
        self, work: str | None, chapter: int, outline: str,
        *, allow_future: bool = False, include_network: bool = True,
    ) -> dict:
        row = self.resolve_work(work)
        result = archive.compile_archive(
            self.db, row["id"], chapter, outline,
            allow_future=allow_future, include_network=include_network,
        )
        result["work"] = row["title"]
        return result

    def audit_draft(
        self, work: str | None, text: str, chapter: int | None, *,
        llm: bool = False,
    ) -> dict:
        row = self.resolve_work(work)
        if not llm:
            report = archive.audit_draft(self.db, row["id"], text, chapter_index=chapter)
            report["method"] = "regex"
            return report
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            raise ValueError("LLM audit is not configured")
        profile = archive.get_work_profile(self.db, row["id"])
        try:
            output = asyncio.run(archive_extraction.extract_memory_with_openai(
                text, chapter or 0,
                base_url=self.llm_base_url,
                api_key=self.llm_api_key,
                model=self.llm_model,
                entity_types=profile.get("entity_types"),
                story_categories=profile.get("story_categories"),
            ))
        except Exception as exc:  # noqa: BLE001 - degrade to deterministic scan
            report = archive.audit_draft(self.db, row["id"], text, chapter_index=chapter)
            report["method"] = "regex_fallback"
            report["fallback_reason"] = f"{type(exc).__name__}: {exc}"
            return report
        changes = output.get("state_changes") or []
        report = archive.audit_draft(
            self.db, row["id"], text, chapter_index=chapter,
            changes=changes, skip_ledger_scan=True,
        )
        report["method"] = "structured"
        report["extracted_changes"] = len(changes)
        entities = []
        for entity in archive.list_entities(
            self.db, row["id"], include_inactive=True, at_chapter=chapter,
        ):
            snapshot = archive.get_snapshot(
                self.db, row["id"], entity["canonical_name"], at_chapter=chapter,
            )
            entities.append({
                **entity,
                "dynamic_state": snapshot["dynamic_state"] if snapshot else {},
                "lifecycle_status": (
                    snapshot["lifecycle_status"] if snapshot
                    else entity.get("lifecycle_status")
                ),
            })
        redlines = [
            str(record["payload"].get("text") or record["payload"].get("rule") or "")
            for record in archive.list_story_records(
                self.db, row["id"], category="redline",
            )
            if record["payload"].get("text") or record["payload"].get("rule")
        ]
        has_hard_rules = any(entity.get("hard_rules") for entity in entities)
        if has_hard_rules or redlines:
            try:
                semantic = asyncio.run(archive_extraction.audit_with_openai(
                    text, entities, redlines, chapter or 0,
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                ))
            except Exception as exc:  # noqa: BLE001 - keep structured result
                report["hard_rule_check"] = "failed"
                report["hard_rule_error"] = f"{type(exc).__name__}: {exc}"
            else:
                seen = {
                    (item["type"], item["detail"])
                    for item in report["violations"]
                }
                for violation in semantic:
                    key = (violation["type"], violation["detail"])
                    if key not in seen:
                        report["violations"].append(violation)
                        seen.add(key)
                report["hard_rule_check"] = "checked"
                report["passed"] = not report["violations"]
        else:
            report["hard_rule_check"] = "skipped_no_rules"
        return report

    def add_story_record(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        category = str(body.get("category") or "").strip()
        if not category:
            raise ValueError("category is required")
        chapter = body.get("chapter_index")
        return archive.add_story_record(
            self.db, row["id"], category, body.get("payload") or {},
            chapter_index=int(chapter) if chapter is not None else None,
        )

    def list_story_records(
        self, work: str | None, category: str | None, at_chapter: int | None,
        limit: int = 500, offset: int = 0,
    ) -> dict:
        row = self.resolve_work(work)
        records = archive.list_story_records(
            self.db, row["id"], category=category, at_chapter=at_chapter,
        )
        offset = max(0, int(offset))
        page = records[offset: offset + max(1, int(limit))]
        next_offset = offset + len(page)
        return {
            "work": row["title"],
            "total": len(records),
            "offset": offset,
            "next_offset": next_offset if next_offset < len(records) else None,
            "records": page,
        }

    def documents(
        self, work: str | None, kind: str | None, scope_key: str | None,
        version: int | None, status: str | None = None,
        limit: int = 100, offset: int = 0,
    ) -> dict:
        row = self.resolve_work(work)
        if scope_key:
            if version is not None:
                document = archive.get_document(
                    self.db, row["id"], str(kind or ""), str(scope_key),
                    version=version,
                )
            elif status:
                document = archive.get_document(
                    self.db, row["id"], str(kind or ""), str(scope_key),
                    status=status,
                )
            else:
                # 不指定版本时优先给 active：写作台回写后 GET 到的应当就是
                # 那份唯一生效版本，而不是一条已作废的历史版本。
                document = archive.get_document(
                    self.db, row["id"], str(kind or ""), str(scope_key),
                    status="active",
                ) or archive.get_document(
                    self.db, row["id"], str(kind or ""), str(scope_key),
                )
            return {"work": row["title"], "document": document}
        documents = archive.list_documents(
            self.db, row["id"], kind=kind, status=status,
        )
        offset = max(0, int(offset))
        page = documents[offset: offset + max(1, int(limit))]
        next_offset = offset + len(page)
        return {
            "work": row["title"],
            "total": len(documents),
            "offset": offset,
            "next_offset": next_offset if next_offset < len(documents) else None,
            "documents": page,
        }

    def search_documents(
        self, work: str | None, query: str, kind: str | None, limit: int,
    ) -> dict:
        row = self.resolve_work(work)
        return {
            "work": row["title"],
            "query": query,
            "hits": archive.search_documents(
                self.db, row["id"], query, kind=kind, limit=limit,
            ),
        }

    def save_document(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        kind = str(body.get("kind") or "").strip()
        scope_key = str(body.get("scope_key") or "").strip()
        if not kind or not scope_key:
            raise ValueError("kind and scope_key are required")
        content = body.get("content")
        if content is None:
            raise ValueError("content is required")
        source_chapters = body.get("source_chapters") or []
        if not isinstance(source_chapters, list) or any(
            not isinstance(item, int) for item in source_chapters
        ):
            raise ValueError("source_chapters must be a list of integers")
        status = str(body.get("status") or "draft")
        document = archive.save_document(
            self.db, row["id"], kind, scope_key, content,
            markdown=body.get("markdown"),
            source_chapters=source_chapters,
            status=status,
            prompt_name=body.get("prompt_name"),
            prompt_version=body.get("prompt_version"),
            model=body.get("model"),
            schema_version=int(body.get("schema_version") or 1),
            # 外部写作台直接回写 active 工件时，投影必须当场完成，
            # 否则 /api/context 读到的还是上一版。
            auto_project=True,
        )
        return {"work": row["title"], "document": document}

    def review_document(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        document_id = str(body.get("document_id") or "").strip() or None
        version = body.get("version")
        if document_id is None and version is None:
            raise ValueError("document_id is required (or kind/scope_key/version)")
        base_version = body.get("base_version")
        document = archive.review_document(
            self.db, row["id"],
            str(body.get("kind") or "") or None,
            str(body.get("scope_key") or "") or None,
            int(version) if version is not None else None,
            str(body.get("action") or ""),
            base_version=int(base_version) if base_version is not None else None,
            document_id=document_id,
            note=(str(body["note"]) if body.get("note") is not None else None),
        )
        return {"work": row["title"], "document": document}

    def rollback_work(
        self, work: str | None, from_chapter: int,
    ) -> dict:
        """I8: roll the work back to just before ``from_chapter``."""
        row = self.resolve_work(work)
        chapter = int(from_chapter)
        if chapter < 1:
            raise ValueError("from_chapter must be at least 1")
        receipt = archive.rollback_after_chapter(self.db, row["id"], chapter)
        receipt["work"] = row["title"]
        receipt["ok"] = True
        return receipt

    def reproject_document(self, work: str | None, body: dict) -> dict:
        row = self.resolve_work(work)
        version = body.get("version")
        if version is None:
            raise ValueError("version is required")
        result = archive.reproject_document(
            self.db, row["id"],
            str(body.get("kind") or ""),
            str(body.get("scope_key") or ""),
            int(version),
        )
        return {"work": row["title"], **result}

    @staticmethod
    def _normalize_kinds(include_kinds) -> set[str] | None:
        if include_kinds is None:
            return None
        if isinstance(include_kinds, str):
            items = [part.strip() for part in include_kinds.split(",")]
        else:
            items = [str(part).strip() for part in include_kinds]
        kinds = {item for item in items if item}
        return kinds or None

    def context(
        self, work: str | None, chapter: int | None, max_chars: int = 60_000,
        *, funnel: bool = True, include_kinds=None,
        ref_work: str | None = None, ref_scope_key: str | None = None,
    ) -> dict:
        row = self.resolve_work(work)
        chapter_index = (
            int(chapter) if chapter is not None
            else archive.next_chapter_index(self.db, row["id"])
        )
        max_chars = max(5_000, min(200_000, int(max_chars or 60_000)))
        wanted = self._normalize_kinds(include_kinds)
        ref_row = None
        if ref_work or ref_scope_key:
            if not (ref_work and ref_scope_key):
                raise ValueError("ref_work and ref_scope_key must be given together")
            if not self.work_exists(ref_work):
                raise ValueError(f"ref_work not found: {ref_work}")
            ref_row = self.resolve_work(ref_work)
            if ref_row["id"] == row["id"]:
                raise ValueError("ref_work must differ from work")
        cache_key = (
            "context", row["id"], chapter_index, funnel, max_chars,
            tuple(sorted(wanted)) if wanted else None,
            ref_row["id"] if ref_row else None, ref_scope_key,
            self._state_stamp(row["id"]),
        )
        if cache_key in self._read_cache:
            return self._read_cache[cache_key]
        profile = archive.get_work_profile(self.db, row["id"])
        read_layer = str(profile.get("read_layer") or "evidence")
        # A work that actually holds canonical rows gets the canonical (funnel)
        # path without anyone flipping the profile by hand.
        if read_layer != "canonical" and self._has_canonical(row["id"]):
            read_layer = "canonical"
        candidates: list[tuple[str, str, dict | None, str]] = []
        funnel_report: dict | None = None
        skipped_kinds: list[str] = []
        if wanted is None:
            want_canonical = want_archive_doc = True
        else:
            want_canonical = "canonical_archive" in wanted
            want_archive_doc = "long_term_archive" in wanted
            if want_canonical and want_archive_doc:
                # 同一份事实同时拼旧 canonical 和 versioned 工件会重复膨胀且互相冲突，
                # 显式要求两者时只保留可版本化的长期档案。
                want_canonical = False
                skipped_kinds.append("canonical_archive")

        if read_layer == "canonical" and want_canonical:
            if funnel:
                funnel_report = ContextFunnel(
                    self.db, row["id"], chapter_index,
                    protagonist=(
                        str(profile.get("protagonist_name") or "")
                        or self.protagonist or None
                    ),
                    max_chars=min(CONTEXT_FUNNEL_MAX_CHARS, max_chars),
                ).render()
                # Legacy archives have no namespace on their rows, so the funnel
                # would render empty headers; fall back to the flat dump there.
                if not funnel_report["hot_people"]:
                    funnel_report = None
                elif funnel_report["markdown"].strip():
                    candidates.append((
                        "canonical_funnel", "分热度档案",
                        None, funnel_report["markdown"],
                    ))
            if not funnel_report:
                canonical = archive.list_story_records(
                    self.db, row["id"], layer="canonical",
                    at_chapter=chapter_index, status="active",
                )
                canonical_text = _canonical_markdown(canonical)
                if canonical_text:
                    candidates.append((
                        "canonical_archive", "当前档案", None, canonical_text,
                    ))
        elif want_archive_doc:
            long_doc = archive.get_document(
                self.db, row["id"], "long_term_archive", "main", status="active",
            )
            if long_doc:
                content = long_doc.get("content") or {}
                text = (
                    str(content.get("archive") or "")
                    if isinstance(content, dict) else str(content)
                )
                candidates.append(("long_term_archive", "长期档案", long_doc, text))

        chapter_doc = None
        if wanted is None or "chapter_memory" in wanted:
            for index in range(chapter_index - 1, 0, -1):
                candidate = archive.get_document(
                    self.db, row["id"], "chapter_memory", f"chapter:{index}",
                    status="active",
                )
                if candidate:
                    chapter_doc = candidate
                    break
        if chapter_doc:
            candidates.append((
                "chapter_memory", "上一章章节记忆", chapter_doc,
                _document_text(chapter_doc),
            ))

        if funnel_report is not None:
            # Trimmed once more after every section is known (see below).
            pass

        storyline_doc = None
        storyline_end = -1
        want_storyline = wanted is None or "storyline_network" in wanted
        for document in (archive.list_documents(
            self.db, row["id"], kind="storyline_network",
        ) if want_storyline else []):
            if document.get("status") != "active":
                continue
            match = re.match(r"batch:(\d+)-(\d+)$", str(document.get("scope_key") or ""))
            if match and int(match.group(2)) < chapter_index:
                # A network that stops hundreds of chapters back describes a
                # different era of the book; including it would both mislead the
                # writer and blow the prompt budget.
                if chapter_index - int(match.group(2)) > CONTEXT_NETWORK_MAX_STALE:
                    continue
                end = int(match.group(2))
                if end > storyline_end:
                    storyline_end = end
                    storyline_doc = document
        if storyline_doc:
            network_text = _document_text(storyline_doc)
            candidates.append((
                "storyline_network", "当前线网", storyline_doc,
                network_text[: CONTEXT_NETWORK_CHAR_CAP],
            ))

        ref_section = None
        if ref_row is not None:
            ref_doc = archive.get_document(
                self.db, ref_row["id"], "storyline_network", str(ref_scope_key),
                status="active",
            )
            if ref_doc is None:
                raise ValueError(
                    f"ref_scope_key not found or not active: {ref_scope_key}"
                )
            ref_text = _document_text(ref_doc)
            if ref_text:
                ref_section = {
                    "work": ref_row["title"],
                    "scope_key": ref_doc.get("scope_key"),
                    "version": ref_doc.get("version"),
                }
                candidates.append((
                    "ref_storyline_network",
                    f"参考线网（只读 · {ref_row['title']} · {ref_doc.get('scope_key')}）",
                    None,
                    ref_text[: CONTEXT_NETWORK_CHAR_CAP],
                ))

        want_compiled = wanted is None or "compiled_archive" in wanted
        try:
            compiled = (
                archive.compile_archive(
                    self.db, row["id"], chapter_index, "", allow_future=True,
                    # 线网在这里已经是独立小节，编译档案里不再重复一份。
                    include_network=False,
                )["compiled_archive_markdown"]
                if (read_layer != "canonical" and want_archive_doc
                    and want_compiled) else ""
            )
        except ValueError:
            compiled = ""
        if compiled:
            candidates.append(("compiled_archive", "编译档案", None, compiled))

        if funnel_report is not None:
            # The funnel is only one block of the prompt; the previous chapter
            # summary, the storyline network and the compiled archive ride on
            # top, so trim the funnel until the *assembled total* fits.
            other_chars = sum(
                len(text) for name, _, _, text in candidates
                if name != "canonical_funnel"
            )
            allowed = max(2_500, CONTEXT_TOTAL_BUDGET - other_chars - 200)
            if funnel_report["chars"] > allowed:
                funnel_report = ContextFunnel(
                    self.db, row["id"], chapter_index,
                    protagonist=(
                        str(profile.get("protagonist_name") or "")
                        or self.protagonist or None
                    ),
                    max_chars=allowed,
                ).render()
                for position, (name, _, _, _) in enumerate(candidates):
                    if name == "canonical_funnel":
                        candidates[position] = (
                            "canonical_funnel", "分热度档案",
                            None, funnel_report["markdown"],
                        )
                        break

        sections = []
        remaining = max_chars
        truncated = False
        for kind, label, document, content in candidates:
            if not content:
                continue
            block = f"## {label}\n{content}"
            if remaining <= 0:
                truncated = True
                continue
            if len(block) > remaining:
                marker = "\n…（已按预算截断）"
                if remaining > len(marker):
                    block = block[: remaining - len(marker)] + marker
                else:
                    block = block[:remaining]
                truncated = True
            sections.append({
                "kind": kind,
                "label": label,
                "scope_key": document.get("scope_key") if document else None,
                "version": document.get("version") if document else None,
                "content": block,
                "chars": len(block),
            })
            remaining -= len(block)
        result = {
            "work": row["title"],
            "chapter_index": chapter_index,
            "read_layer": read_layer,
            "budget_chars": max_chars,
            "total_chars": sum(section["chars"] for section in sections),
            "truncated": truncated,
            "sections": sections,
            "markdown": "\n\n".join(section["content"] for section in sections),
            "funnel": funnel_report,
            "include_kinds": sorted(wanted) if wanted else None,
            "skipped_kinds": skipped_kinds,
            "ref": ref_section,
        }
        if len(self._read_cache) >= 64:
            self._read_cache.pop(next(iter(self._read_cache)))
        self._read_cache[cache_key] = result
        return result

    def canon_horizon(self, work: str | None, *, window: int = 15) -> dict:
        """Canon facts just past the divergence: the transmigrator's cheat sheet."""
        row = self.resolve_work(work)
        report = archive.canon_horizon(self.db, row["id"], window=window)
        report["work"] = row["title"]
        return report

    def _chapter_memory_digest(self, work_id: str, chapter_index: int) -> str:
        """Turn one V2 chapter memory document into storyline-ready text.

        The legacy storyline prompt expects chapter prose; V2 only has the
        extracted memory, so the digest restates scenes, cognition and open
        threads in plain narrative order.
        """
        document = archive.get_document(
            self.db, work_id, "chapter_memory", f"chapter:{chapter_index}",
            status="active",
        )
        if not document:
            return ""
        content = document.get("content") or {}
        if not isinstance(content, dict):
            return ""
        lines: list[str] = []
        for scene in content.get("scenes") or []:
            parts = [
                f"事件：{scene.get('name') or ''}",
                f"起因：{scene.get('trigger') or scene.get('cause') or ''}",
                f"过程：{scene.get('narrative') or ''}",
                f"结果：{scene.get('outcome') or ''}",
            ]
            if scene.get("tag"):
                parts.append(f"功能：{scene['tag']}")
            lines.append("；".join(part for part in parts if part.split("：", 1)[-1]))
        for thread in content.get("unresolved") or []:
            lines.append(
                f"线索：{thread.get('thread') or ''}"
                f"（{thread.get('transition') or ''}）"
                f"{thread.get('next_condition') or ''}"
            )
        for cognition in content.get("cognition") or []:
            lines.append(
                f"认知：{cognition.get('holder') or ''}"
                f"{cognition.get('content') or ''}"
            )
        return "\n".join(line for line in lines if line.strip())

    def storyline_network_for_range(
        self, work: str | None, from_chapter: int, to_chapter: int,
        *, mask: bool = False, lookahead: int = 3,
    ) -> dict:
        """Read the cached storyline network for a batch, generating it on demand.

        Round one builds the network from chapter memories in range; round two
        feeds the following chapters' events and thread states back in as
        evidence, which is how the network gets corrected against what the book
        later confirms. The produced text never contains chapter numbers.
        """
        row = self.resolve_work(work)
        work_id = row["id"]
        scope_key = f"batch:{from_chapter}-{to_chapter}"
        document = archive.get_document(
            self.db, work_id, "storyline_network", scope_key,
        )
        cached = document is not None
        issues: list[str] = []
        round_number = 1
        if not cached:
            chapters = []
            for index in range(from_chapter, to_chapter + 1):
                digest = self._chapter_memory_digest(work_id, index)
                if digest:
                    chapters.append({"chapter_index": index, "text": digest})
            if not chapters:
                return {
                    "available": False,
                    "reason": "该区间没有已解析的章节记忆，无法生成线网",
                    "scope_key": scope_key,
                }
            if not (self.llm_base_url and self.llm_api_key and self.llm_model):
                return {
                    "available": False,
                    "reason": "LLM 未配置，无法按需生成线网",
                    "scope_key": scope_key,
                }
            output = asyncio.run(
                archive_extraction.extract_storyline_network_with_openai(
                    chapters,
                    work_title=row["title"],
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                )
            )
            evidence = []
            for index in range(to_chapter + 1, to_chapter + 1 + lookahead):
                digest = self._chapter_memory_digest(work_id, index)
                if digest:
                    evidence.append({"chapter_index": index, "text": digest})
            if evidence:
                base_text = str(output.get("network") or "")
                # A long draft plus evidence can overrun the response budget and
                # come back as broken JSON; retry once with a shorter base
                # before falling back to the uncorrected round-one result.
                for attempt, limit in enumerate((0, STORYLINE_ROUND2_BASE_CHARS), 1):
                    try:
                        output_round2 = asyncio.run(
                            archive_extraction.extract_storyline_network_with_openai(
                                [],
                                base_network=(
                                    base_text if not limit else base_text[:limit]
                                ),
                                evidence_chapters=evidence,
                                work_title=row["title"],
                                base_url=self.llm_base_url,
                                api_key=self.llm_api_key,
                                model=self.llm_model,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001 - retry then keep round one
                        if attempt == 1:
                            continue
                        issues.append(
                            f"二轮纠偏失败，保留首轮结果：{type(exc).__name__}"
                        )
                        break
                    output = output_round2
                    round_number = 2
                    break
            applied = archive_extraction.apply_storyline_network(
                self.db, work_id, output,
                scope_key=scope_key,
                source_chapters=[item["chapter_index"] for item in chapters],
                round_number=round_number,
                model=self.llm_model,
            )
            issues.extend(applied.get("issues") or [])
            document = applied.get("document") or archive.get_document(
                self.db, work_id, "storyline_network", scope_key,
            )
        network = ""
        if document:
            network = str(
                (document.get("content") or {}).get("network")
                or document.get("content_markdown") or ""
            )
            round_number = int(
                (document.get("content") or {}).get("round") or round_number
            )
        # Defensive: the prompt forbids chapter numbers, but strip any leak.
        network = STORYLINE_CHAPTER_LEAK.sub("", network)
        legend: dict[str, str] = {}
        if mask and network:
            masker = EntityMasker(self.db, work_id)
            network = masker.mask(network)
            legend = masker.legend()
        return {
            "available": bool(network.strip()),
            "scope_key": scope_key,
            "cached": cached,
            "round": round_number,
            "chars": len(network),
            "issues": issues,
            "network": network,
            "mask_legend": legend,
        }

    def deconstruct(
        self, work: str | None, *, from_chapter: int, to_chapter: int,
        mask_entities: bool = True, include_network: bool = False,
    ) -> dict:
        """Strip the book down to beat skeletons, optionally de-identified."""
        row = self.resolve_work(work)
        work_id = row["id"]
        scenes = archive.list_scene_records(
            self.db, work_id, max_chapter=to_chapter, limit=10000,
        )
        masquerade = EntityMasker(self.db, work_id) if mask_entities else None
        chapters: dict[int, dict] = {}
        for scene in scenes:
            chapter = int(scene.get("chapter") or 0)
            if chapter < from_chapter or chapter > to_chapter:
                continue
            entry = chapters.setdefault(chapter, {
                "chapter": chapter, "beats": [], "threads": [],
            })
            entry["beats"].append(self._beat(scene, masquerade))
        for record in archive.overlay_canonical_rows(self.db, work_id):
            payload = record.get("payload") or {}
            chapter = int(record.get("chapter_index") or 0)
            if chapter < from_chapter or chapter > to_chapter:
                continue
            ns = str(payload.get("ns") or "")
            entry = chapters.setdefault(chapter, {
                "chapter": chapter, "beats": [], "threads": [],
            })
            if ns == "thread":
                entry["threads"].append({
                    "thread": masquerade.mask(str(payload.get("predicate") or ""))
                    if masquerade else payload.get("predicate"),
                    "status": payload.get("status"),
                    "summary": masquerade.mask(str(payload.get("summary") or ""))
                    if masquerade else payload.get("summary"),
                })
            entry.setdefault("delta_categories", {})
            entry["delta_categories"][ns] = entry["delta_categories"].get(ns, 0) + 1
        ordered = [chapters[key] for key in sorted(chapters)]
        return {
            "work": row["title"],
            "from_chapter": from_chapter,
            "to_chapter": to_chapter,
            "mask_entities": mask_entities,
            "chapters": ordered,
            "mask_legend": masquerade.legend() if masquerade else {},
            "storyline_network": (
                self.storyline_network_for_range(
                    row["title"], from_chapter, to_chapter,
                    mask=mask_entities,
                )
                if include_network else None
            ),
        }

    def _beat(self, scene: dict, masquerade: "EntityMasker | None") -> dict:
        def clean(value: Any) -> str:
            text = str(value or "")
            return masquerade.mask(text) if masquerade else text

        return {
            "name": clean(scene.get("name")),
            "tag": scene.get("tag"),
            "cause": clean(scene.get("cause")),
            "narrative": clean(scene.get("narrative")),
            "outcome": clean(scene.get("outcome")),
            "participants": [
                masquerade.mask(name) if masquerade else name
                for name in scene.get("participants") or []
            ],
        }

    def timeline_map(
        self, work: str | None, *, from_chapter: int | None = None,
        to_chapter: int | None = None, q: str | None = None,
    ) -> dict:
        """Chapter-by-chapter spine so a writer can pick a divergence point."""
        row = self.resolve_work(work)
        work_id = row["id"]
        rows = archive.overlay_canonical_rows(self.db, work_id)
        chapters: dict[int, dict] = {}

        def entry(index: int) -> dict:
            return chapters.setdefault(index, {
                "chapter_index": index, "title": None, "events": [],
                "new_characters": [], "new_abilities": [], "new_assets": [],
                "threads": [],
            })

        with self.db.connection() as connection:
            sources = connection.execute(
                """
                SELECT m.chapter_index AS chapter_index, s.title AS title
                FROM kb_source_meta AS m
                JOIN source AS s ON s.id = m.source_id
                WHERE m.work_id=? AND m.chapter_index IS NOT NULL
                ORDER BY m.chapter_index
                """,
                (work_id,),
            ).fetchall()
        for source in sources:
            index = int(source["chapter_index"] or 0)
            if index:
                entry(index)["title"] = str(source["title"] or "")
        for record in rows:
            payload = record.get("payload") or {}
            ns = str(payload.get("ns") or "")
            chapter = int(record.get("chapter_index") or 0)
            if not chapter:
                continue
            item = entry(chapter)
            subject = str(payload.get("subject") or "")
            name = str(payload.get("predicate") or "")
            if ns == "char":
                if subject and subject not in item["new_characters"]:
                    item["new_characters"].append(subject)
            elif ns == "ability" and name:
                item["new_abilities"].append(name)
            elif ns == "asset" and name:
                item["new_assets"].append(name)
            elif ns == "thread":
                item["threads"].append({
                    "thread": name, "status": payload.get("status"),
                })
        for scene in archive.list_scene_records(self.db, work_id, limit=100000):
            chapter = int(scene.get("chapter") or 0)
            if not chapter:
                continue
            item = entry(chapter)
            if scene.get("name"):
                item["events"].append(scene["name"])
            for person in scene.get("participants") or []:
                if person not in item["new_characters"]:
                    item["new_characters"].append(person)
        ordered = [chapters[key] for key in sorted(chapters)]
        if from_chapter is not None:
            ordered = [item for item in ordered if item["chapter_index"] >= from_chapter]
        if to_chapter is not None:
            ordered = [item for item in ordered if item["chapter_index"] <= to_chapter]
        report = {
            "work": row["title"],
            "from_chapter": from_chapter,
            "to_chapter": to_chapter,
            "chapters": ordered,
            "chapter_count": len(ordered),
        }
        if q:
            needle = str(q).strip()
            hits = [
                item["chapter_index"] for item in ordered
                if needle and needle in json.dumps(item, ensure_ascii=False)
            ]
            report["query"] = needle
            report["matches"] = hits
            report["match_chapters"] = hits
        return report

    def writing_plan_pack(
        self, work: str | None, *, at_chapter: int, plan_window: int = 10,
        focus_entities: list[str] | None = None,
        benchmark_work: str | None = None,
        benchmark_range: list[int] | None = None,
    ) -> dict:
        row = self.resolve_work(work)
        benchmark_id = None
        if benchmark_work:
            try:
                benchmark_id = self.resolve_work(benchmark_work)["id"]
            except ValueError:
                benchmark_id = None
        pack = writing.plan_pack(
            self.db, row["id"], at_chapter=at_chapter,
            plan_window=plan_window, focus_entities=focus_entities,
            benchmark_work_id=benchmark_id, benchmark_range=benchmark_range,
        )
        return {**pack, "work": row["title"], "work_id": row["id"]}

    def writing_query(
        self, work: str | None, *, at_chapter: int, intent: str,
        targets: list[str] | None = None, query_text: str = "",
        expand_related: bool = True,
    ) -> dict:
        row = self.resolve_work(work)
        result = writing.query(
            self.db, row["id"], at_chapter=at_chapter, intent=intent,
            targets=targets, query_text=query_text,
            expand_related=expand_related,
        )
        return {**result, "work": row["title"], "work_id": row["id"]}

    def writing_fanfic_horizon(
        self, canon_work: str | None, *, divergence_chapter: int,
        lookahead: int = 25, fanfic_work: str | None = None,
    ) -> dict:
        canon = self.resolve_work(canon_work)
        fanfic_id = None
        if fanfic_work:
            try:
                fanfic_id = self.resolve_work(fanfic_work)["id"]
            except ValueError:
                fanfic_id = None
        report = writing.fanfic_horizon(
            self.db, canon["id"], divergence_chapter=divergence_chapter,
            lookahead=lookahead, fanfic_work_id=fanfic_id,
        )
        return {**report, "canon_work": canon["title"], "canon_work_id": canon["id"]}

    def writing_scene_pack(
        self, work: str | None, *, at_chapter: int,
        participants: list[str] | None = None, location: str = "",
    ) -> dict:
        row = self.resolve_work(work)
        pack = writing.scene_pack(
            self.db, row["id"], at_chapter=at_chapter,
            participants=participants, location=location,
        )
        return {**pack, "work": row["title"], "work_id": row["id"]}

    def fanfic_pack(
        self, work: str | None, *, chapter: int, window: int = 10,
        focus_entities: list[str] | None = None,
    ) -> dict:
        """One JSON the writing assistant can drop straight into its prompt."""
        row = self.resolve_work(work)
        work_id = row["id"]
        focus = [name.strip() for name in (focus_entities or []) if name.strip()]
        context = self.context(row["title"], chapter, 8_000, funnel=True)
        pack = {
            "work": row["title"],
            "chapter": chapter,
            "context_funnel": {
                "total_chars": context["total_chars"],
                "sections": context["sections"],
                "markdown": context["markdown"],
                "hot_people": (context.get("funnel") or {}).get("hot_people") or [],
            },
            "focus_dossiers": [
                self._focus_dossier(work_id, name, chapter) for name in focus
            ],
            "butterfly_effects": self._butterfly_effects(work_id),
            "canon_horizon": archive.canon_horizon(self.db, work_id, window=window),
        }
        pack["markdown_prompt"] = self._fanfic_markdown(pack)
        return pack

    def _focus_dossier(self, work_id: str, name: str, chapter: int) -> dict:
        dossier = {
            "name": name, "voiceprint": None, "char": {}, "abilities": [],
            "assets": [], "relations": [], "cognition": [],
        }
        for record in archive.canonical_entries_for_entity(
            self.db, work_id, name, at_chapter=chapter,
        ):
            payload = record.get("payload") or {}
            ns = str(payload.get("ns") or "")
            key = str(payload.get("predicate") or "")
            value = payload.get("value")
            if ns == "char":
                dossier["char"][key] = value
                if key == "voiceprint":
                    dossier["voiceprint"] = value
            elif ns == "ability":
                dossier["abilities"].append({"name": key, "value": value})
            elif ns == "asset":
                dossier["assets"].append({"name": key, "value": value})
            elif ns == "cog":
                dossier["cognition"].append({"topic": key, "content": value})
        dossier["relations"] = archive.list_relation_records(
            self.db, work_id, from_name=name, limit=100,
        )
        return dossier

    def _butterfly_effects(self, work_id: str) -> dict:
        """Everything this fanon changed: the writer must not fall back to canon."""
        overridden, abilities, assets = [], [], []
        relations, threads = [], []
        for record in archive.overlay_canonical_rows(self.db, work_id):
            payload = record.get("payload") or {}
            if record.get("overlay_source") != "fanon":
                continue
            ns = str(payload.get("ns") or "")
            entry = {
                "entry_key": record.get("entry_key"),
                "subject": payload.get("subject"),
                "key": payload.get("predicate"),
                "value": payload.get("value"),
                "chapter": record.get("chapter_index"),
                "base": record.get("overlay"),
            }
            if ns == "rel":
                relations.append(entry)
            elif ns == "thread":
                threads.append({**entry, "status": payload.get("status")})
            elif ns == "ability":
                abilities.append(entry)
            elif ns == "asset":
                assets.append(entry)
            else:
                overridden.append(entry)
        return {
            "overridden_state": overridden,
            "added_abilities": abilities,
            "added_assets": assets,
            "changed_relations": relations,
            "new_threads": threads,
            "summary": (
                f"覆盖状态 {len(overridden)} 条、新增能力 {len(abilities)} 项、"
                f"新增资产 {len(assets)} 项、改变关系 {len(relations)} 条、"
                f"新开线程 {len(threads)} 条"
            ),
        }

    def _fanfic_markdown(self, pack: dict) -> str:
        lines = [
            f"# 同人写作上下文：{pack['work']} 第 {pack['chapter']} 章",
            "",
            pack["context_funnel"]["markdown"],
            "",
            "## 本章重点人物档案",
        ]
        for dossier in pack["focus_dossiers"]:
            lines.append(f"### {dossier['name']}")
            if dossier["voiceprint"]:
                lines.append(f"- 外貌口癖：{dossier['voiceprint']}")
            for slot, value in dossier["char"].items():
                if slot != "voiceprint" and value:
                    lines.append(f"- {slot}：{value}")
            if dossier["abilities"]:
                lines.append("- 能力：" + "；".join(
                    f"{item['name']}={item['value']}" for item in dossier["abilities"]
                ))
            if dossier["assets"]:
                lines.append("- 资产：" + "；".join(
                    f"{item['name']}={item['value']}" for item in dossier["assets"]
                ))
            for relation in dossier["relations"]:
                lines.append(
                    f"- 关系→{relation['to']}：{relation['relation']}"
                    f"｜{relation['value']}"
                )
            for cognition in dossier["cognition"]:
                lines.append(f"- 认知·{cognition['topic']}：{cognition['content']}")
        effects = pack["butterfly_effects"]
        lines.extend([
            "", "## 蝴蝶效应账本（已偏离原著，禁止写回老路）",
            f"- {effects['summary']}",
        ])
        for item in effects["overridden_state"]:
            lines.append(f"- 状态覆盖：{item['subject']}·{item['key']}={item['value']}")
        for item in effects["added_abilities"]:
            lines.append(f"- 新增能力：{item['subject']}·{item['key']}={item['value']}")
        for item in effects["changed_relations"]:
            lines.append(f"- 关系改变：{item['subject']}→{item['key']}｜{item['value']}")
        for item in effects["new_threads"]:
            lines.append(f"- 新线程：{item['key']}（{item['status']}）")
        horizon = pack["canon_horizon"]
        window = horizon.get("window")
        if window:
            lines.extend([
                "", f"## 原著先知窗口（第 {window['from']}–{window['to']} 章）",
            ])
            for event in horizon.get("events") or []:
                lines.append(
                    f"- ch{event['chapter']} {event['name']}：{event.get('outcome') or ''}"
                )
            for item in horizon.get("opportunities") or []:
                lines.append(
                    f"- 可截胡机缘 ch{item['chapter']} {item['owner']}·{item['name']}："
                    f"{item['value']}"
                )
        return "\n".join(lines)

    def fanfic_commit(
        self, work: str | None, *, chapter_index: int, title: str, content: str,
    ) -> dict:
        """Upload a fanon chapter, parse it, overlay it and audit the result."""
        row = self.resolve_work(work)
        work_id = row["id"]
        source = self.add_source(
            row["title"], title or f"第{chapter_index}章", content,
            chapter_index=chapter_index,
        )
        result = asyncio.run(self._run_chapter_memory(
            self.knowledge, row, [source["id"]],
        ))
        chapters = result.get("chapters") or []
        first = chapters[0] if chapters else {}
        return {
            "status": "completed" if result.get("status") == "completed"
            else (result.get("status") or "failed"),
            "work": row["title"],
            "chapter_index": chapter_index,
            "source_id": source["id"],
            "applied_deltas": first.get("applied") or {},
            "deltas": first.get("deltas"),
            "scenes": first.get("scenes"),
            "failed_chapters": result.get("failed_chapters") or [],
            "audit_warnings": self._fanfic_audit(work_id, chapter_index, content),
        }

    def _fanfic_audit(
        self, work_id: str, chapter_index: int, content: str,
    ) -> list[str]:
        """Cheap continuity check: dead cast back on stage, skills not yet owned."""
        warnings: list[str] = []
        overlay = archive.work_overlay(self.db, work_id)
        source_work = overlay["parent_id"] if overlay else work_id
        for entity in archive.list_entities(
            self.db, source_work, include_inactive=True,
        ):
            name = str(entity.get("canonical_name") or "")
            if not name or name not in content:
                continue
            if str(entity.get("lifecycle_status") or "").lower() in {
                "dead", "deceased", "destroyed",
            }:
                warnings.append(f"吃书风险：{name} 已死亡，本章却再次出场")
        available = {
            str((record.get("payload") or {}).get("predicate") or "")
            for record in archive.overlay_canonical_rows(
                self.db, work_id, chapter_index,
            )
            if str((record.get("payload") or {}).get("ns") or "") == "ability"
        }
        # The whole canon skill list is needed: the point is to catch a skill the
        # protagonist only learns later in the parent book.
        every_ability = {
            str((record.get("payload") or {}).get("predicate") or "")
            for record in archive.list_story_records(
                self.db, source_work, layer="canonical", status="active",
            )
            if str((record.get("payload") or {}).get("ns") or "") == "ability"
        }
        for name in sorted(every_ability - available):
            if name and name in content:
                warnings.append(f"吃书风险：本章动用了尚未获得的技能「{name}」")
        return warnings

    def audit(self, work: str | None, *, llm: bool = False) -> dict:
        row = self.resolve_work(work)
        report = audit_work(self.db, row["id"])
        report["work"] = row["title"]
        if llm:
            if not (self.llm_base_url and self.llm_api_key and self.llm_model):
                raise ValueError("LLM adjudication is not configured")
            report["needs_review"] = asyncio.run(adjudicate_entries_openai(
                report["needs_review"],
                base_url=self.llm_base_url,
                api_key=self.llm_api_key,
                model=self.llm_model,
            ))
        return report

    def list_sources(self, work: str | None) -> dict:
        row = self.resolve_work(work)
        sources = self.knowledge.list_sources(space=self.space, work_id=row["id"])
        items = []
        for source in sources:
            meta = archive.get_source_meta(self.db, source["id"])
            items.append({
                "id": source["id"],
                "title": source["title"],
                "chapter_index": meta.get("chapter_index"),
                "has_raw": bool(meta.get("content_raw")),
                "has_polished": bool(meta.get("content_polished")),
                "outline_raw": meta.get("outline_raw"),
            })
        return {"work": row["title"], "sources": items}

    def create_work(self, title: str, description: str = "") -> dict:
        if not title.strip():
            raise ValueError("title is required")
        project = self.knowledge.create_project(
            space=self.space, title=title.strip(), description=description,
        )
        return {"id": project["id"], "title": project["title"]}

    def update_work(self, project_id: str, title: str, description: str) -> dict:
        project = self.knowledge.update_project(
            project_id, space=self.space, title=title.strip(), description=description,
        )
        if project is None:
            raise ValueError("work not found")
        return {"id": project["id"], "title": project["title"]}

    def delete_work(self, project_id: str) -> dict:
        if not self.knowledge.delete_project(project_id, space=self.space):
            raise ValueError("work not found")
        archive.purge_work(self.db, project_id)
        return {"deleted": project_id}

    def add_source(
        self,
        work: str | None,
        title: str,
        content: str,
        *,
        chapter_index: int | None = None,
        outline_raw: str | None = None,
        content_raw: str | None = None,
        content_polished: str | None = None,
    ) -> dict:
        if not title.strip() or not content.strip():
            raise ValueError("title and content are required")
        row = self.resolve_work(work)
        result = self.knowledge.add_text_source(
            title=title.strip(), content=content, space=self.space, work_id=row["id"],
        )
        try:
            chapter = archive.reserve_source_meta(
                self.db, result.source_id, row["id"],
                chapter_index=chapter_index,
                outline_raw=outline_raw,
                content_raw=content_raw or content,
                content_polished=content_polished or content,
            )
        except ValueError:
            self.knowledge.delete_source(result.source_id)
            raise
        return {
            "id": result.source_id,
            "title": title.strip(),
            "chunks": len(result.chunk_ids),
            "work": row["title"],
            "chapter_index": int(chapter),
        }

    def update_source(
        self,
        source_id: str,
        title: str,
        content: str,
        expected_edit_revision: int | None = None,
    ) -> dict:
        current = self.knowledge.repository.get_source(
            source_id, content_offset=0, content_limit=1, include_evidence=False,
        )
        if current is None:
            raise ValueError("source not found")
        meta = archive.get_source_meta(self.db, source_id)
        result = self.knowledge.update_text_source(
            source_id, title=title.strip() or str(current.get("title") or ""),
            source_uri=current.get("source_uri"), content=content,
            expected_edit_revision=expected_edit_revision,
        )
        if meta:
            archive.set_source_meta(
                self.db, source_id, str(meta["work_id"]),
                chapter_index=meta.get("chapter_index"),
                outline_raw=meta.get("outline_raw"),
                content_raw=content, content_polished=content,
            )
        rollback = {"deleted_snapshots": 0, "deleted_story_records": 0}
        if meta and meta.get("chapter_index") is not None:
            rollback = archive.rollback_after_chapter(
                self.db, str(meta["work_id"]), int(meta["chapter_index"]),
            )
        return {"id": result.source_id, "chunks": len(result.chunk_ids), **rollback}

    def delete_source(self, source_id: str) -> dict:
        meta = archive.get_source_meta(self.db, source_id)
        if not self.knowledge.delete_source(source_id):
            raise ValueError("source not found")
        rollback = {"deleted_snapshots": 0, "deleted_story_records": 0}
        if meta.get("chapter_index") is not None:
            rollback = archive.rollback_after_chapter(
                self.db, str(meta["work_id"]), int(meta["chapter_index"]),
            )
        with self.db.transaction() as connection:
            connection.execute(
                "DELETE FROM kb_source_meta WHERE source_id = ?", (source_id,),
            )
        return {"deleted": source_id, **rollback}

    def _llm_route(self) -> ModelRoute:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            raise ValueError("LLM is not configured")
        return ModelRoute(
            enabled=True,
            base_url=self.llm_base_url,
            model=self.llm_model,
            token_env="FXI_KB_LLM_API_KEY",
            timeout_seconds=300,
            reasoning_effort="none",
            max_output_tokens=16000,
            merge_system_prompt=True,
        )

    def _narrative_reader(self, work_id: str):
        path = Path(__file__).resolve().parents[1] / "examples" / "writing_order_reader.py"
        spec = importlib.util.spec_from_file_location("writing_order_reader", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.SourceOrderManifest(work_id=work_id, branch_id=self.branch)

    def start_parse(
        self, work: str | None, source_ids: list[str] | None,
        *, mode: str = "chapter_memory", force: bool = False,
        round_number: int = 1, base_scope_key: str | None = None,
    ) -> dict:
        if mode not in {
            "state_update", "deconstruct_extract", "memory", "chapter_memory",
            "archive_update", "storyline_network",
        }:
            raise ValueError(
                "mode must be state_update, deconstruct_extract, memory, "
                "chapter_memory, archive_update or storyline_network"
            )
        row = self.resolve_work(work)
        ids = list(source_ids) if source_ids else [
            source["id"]
            for source in self.knowledge.list_sources(
                space=self.space, work_id=row["id"],
            )
        ]
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ValueError("no sources to parse")
        allowed = {
            source["id"] for source in self.knowledge.list_sources(
                space=self.space, work_id=row["id"],
            )
        }
        unknown = [source_id for source_id in ids if source_id not in allowed]
        if unknown:
            raise ValueError(
                "source_ids are not in this work: " + ", ".join(unknown[:5])
            )
        self._llm_route()
        job_id = uuid.uuid4().hex
        self.jobs[job_id] = {
            "id": job_id, "status": "queued", "work": row["title"],
            "sources": ids, "batch_id": None, "error": None, "summary": None,
            "progress": None, "mode": mode, "archive": None,
            "force": force, "round": int(round_number),
            "base_scope_key": base_scope_key,
        }
        self._save_jobs()
        threading.Thread(
            target=self._parse_thread, args=(job_id, row, ids), daemon=True,
        ).start()
        return self.jobs[job_id]

    def get_job(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            raise ValueError("job not found")
        return job

    def _parse_thread(self, job_id: str, row: dict, ids: list[str]) -> None:
        try:
            asyncio.run(self._parse_async(job_id, row, ids))
        except Exception as exc:  # noqa: BLE001 - surface to the job status
            logger.exception("parse job %s failed", job_id)
            self._update_job(
                job_id, status="failed", error=f"{type(exc).__name__}: {exc}",
            )

    async def _parse_async(self, job_id: str, row: dict, ids: list[str]) -> None:
        db = Database(self.database)
        db.initialize()
        knowledge = KnowledgeService(
            KnowledgeRepository(db, embedding_indexing_enabled=False)
        )
        knowledge.set_writing_narrative_order_reader(self._narrative_reader(row["id"]))
        mode = self.jobs.get(job_id, {}).get("mode") or "state_update"
        if mode == "storyline_network":
            self._update_job(job_id, status="running")
            result = await self._run_storyline_network(
                job_id, knowledge, row, ids,
            )
            status = "completed" if result.get("status") == "completed" else "failed"
            self._update_job(
                job_id, status=status, archive=result,
                summary={"storyline_network": result}, error=result.get("error"),
            )
            db.close()
            return
        if mode == "archive_update":
            self._update_job(job_id, status="running")
            result = await self._run_long_term_archive_update(knowledge, row, ids)
            status = "completed" if result.get("status") == "completed" else "failed"
            self._update_job(
                job_id, status=status, archive=result,
                summary={"archive_update": result}, error=result.get("error"),
            )
            db.close()
            return
        if mode == "chapter_memory":
            self._update_job(job_id, status="running")
            result = await self._run_chapter_memory(knowledge, row, ids)
            status = "completed" if result.get("status") == "completed" else "failed"
            self._update_job(
                job_id, status=status, archive=result,
                summary={"chapter_memory": result}, error=result.get("error"),
            )
            db.close()
            return
        if mode == "memory":
            self._update_job(job_id, status="running")
            result = await self._run_memory_update(knowledge, row, ids)
            status = "completed" if result.get("status") == "completed" else "failed"
            self._update_job(
                job_id, status=status, archive=result,
                summary={"memory": result}, error=result.get("error"),
            )
            db.close()
            return
        route = self._llm_route()
        gateway = ModelGateway(GatewayConfig(chat=route, embedding=route))
        prompts = project_root() / "prompts" / "learning"
        audit = KnowledgeParseStageAuditRunner(knowledge, gateway)
        event = EventVectorReconciliationService(
            knowledge, gateway, prompts / "knowledge-event-reconciliation.md",
            stage_audit_runner=audit,
        )
        parser = KnowledgeGraphParseService(
            knowledge, gateway,
            prompts / "knowledge-graph-parse.md",
            prompts / "knowledge-graph-coverage-audit.md",
            prompts / "knowledge-graph-identity-reconcile.md",
            prompts / "knowledge-graph-semantic-review.md",
            event_reconciliation=event, stage_audit_runner=audit,
        )
        batch = parser.enqueue_parse_batch(
            space=self.space, work_id=row["id"], folder_id=None,
            source_ids=ids, branch_id=self.branch,
            max_concurrency=self.parse_concurrency,
            force_reparse=bool(self.jobs.get(job_id, {}).get("force")),
        )
        self._update_job(job_id, status="running", batch_id=batch["batch_id"])
        watcher = asyncio.create_task(
            self._watch_progress(job_id, knowledge, batch["batch_id"])
        )
        try:
            await parser.run_parse_batch(batch["batch_id"])
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        final = knowledge.get_knowledge_parse_batch(batch["batch_id"])
        status = final.get("status") or "failed"
        diagnostic = (
            self._batch_diagnostic(batch["batch_id"]) if status != "completed" else None
        )
        self._update_job(
            job_id,
            status="completed" if status == "completed" else status,
            summary=final.get("stage_summary"),
            error=diagnostic,
        )
        mode = self.jobs.get(job_id, {}).get("mode") or "state_update"
        if status == "completed":
            self._update_job(job_id, archive={"status": "running", "mode": mode})
            archive_result = await self._run_archive_update(job_id, knowledge, row, ids, mode)
            self._update_job(job_id, archive=archive_result)
        else:
            self._update_job(job_id, archive={
                "status": "skipped",
                "mode": mode,
                "reason": diagnostic or status,
            })
        await gateway.aclose()
        db.close()

    def _batch_diagnostic(self, batch_id: str) -> str | None:
        with self.db.connection() as connection:
            row = connection.execute(
                """
                SELECT diagnostic FROM knowledge_parse_batch_item
                WHERE batch_id = ? AND diagnostic IS NOT NULL AND diagnostic != ''
                ORDER BY ordinal LIMIT 1
                """,
                (batch_id,),
            ).fetchone()
        return str(row[0]) if row is not None else None

    async def _run_storyline_network(
        self, job_id: str, knowledge: Any, row: dict, ids: list[str],
    ) -> dict:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            return {
                "status": "skipped", "mode": "storyline_network",
                "reason": "LLM is not configured",
            }
        job = self.jobs.get(job_id, {})
        round_number = int(job.get("round") or 1)
        base_scope_key = job.get("base_scope_key")
        chapters = []
        try:
            for source_id in ids:
                meta = archive.get_source_meta(self.db, source_id)
                text = str(meta.get("content_raw") or "")
                if not text:
                    current = knowledge.repository.get_source(
                        source_id, content_offset=0, content_limit=50_000,
                        include_evidence=False,
                    )
                    text = str((current or {}).get("content") or "")
                if not text:
                    continue
                chapter_index = (
                    int(meta["chapter_index"])
                    if meta.get("chapter_index") is not None
                    else archive.next_chapter_index(self.db, row["id"])
                )
                chapters.append({"chapter_index": chapter_index, "text": text})
            if not chapters:
                return {
                    "status": "failed", "mode": "storyline_network",
                    "error": "no chapter text",
                }
            if round_number == 2:
                if not base_scope_key:
                    return {
                        "status": "failed", "mode": "storyline_network",
                        "error": "base_scope_key is required for round 2",
                    }
                base = archive.get_document(
                    self.db, row["id"], "storyline_network", base_scope_key,
                    status="active",
                )
                if base is None or not isinstance(base.get("content"), dict):
                    return {
                        "status": "failed", "mode": "storyline_network",
                        "error": f"base storyline network not found: {base_scope_key}",
                    }
                base_network = str(base["content"].get("network") or "")
                output = await archive_extraction.extract_storyline_network_with_openai(
                    [],
                    base_network=base_network,
                    evidence_chapters=chapters,
                    work_title=row["title"],
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                )
                scope_key = base_scope_key
                source_chapters = list(base.get("source_chapters") or [])
                previous_network = base_network
            else:
                output = await archive_extraction.extract_storyline_network_with_openai(
                    chapters,
                    work_title=row["title"],
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                )
                indices = [chapter["chapter_index"] for chapter in chapters]
                scope_key = f"batch:{min(indices)}-{max(indices)}"
                source_chapters = indices
                previous_network = ""
            result = archive_extraction.apply_storyline_network(
                self.db, row["id"], output,
                scope_key=scope_key,
                source_chapters=source_chapters,
                round_number=round_number,
                base_scope_key=base_scope_key,
                previous_network=previous_network,
                model=self.llm_model,
            )
            return {
                "status": "completed", "mode": "storyline_network",
                "scope_key": scope_key, **result,
            }
        except Exception as exc:  # noqa: BLE001 - surface on the job
            return {
                "status": "failed", "mode": "storyline_network",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def _run_long_term_archive_update(
        self, knowledge: Any, row: dict, ids: list[str],
    ) -> dict:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            return {
                "status": "skipped", "mode": "archive_update",
                "reason": "LLM is not configured",
            }
        if self.unified_extraction:
            return {
                "status": "skipped", "mode": "archive_update",
                "reason": "unified extraction already produced narrative entries",
            }
        try:
            chapters = self._chapter_inputs(knowledge, row, ids, with_memory=True)
            if not chapters:
                return {
                    "status": "failed", "mode": "archive_update",
                    "error": "no chapter text",
                }
            previous = archive.get_document(
                self.db, row["id"], "long_term_archive", "main", status="active",
            )
            previous_archive = ""
            if previous and isinstance(previous.get("content"), dict):
                previous_archive = str(previous["content"].get("archive") or "")
            if not previous_archive:
                base_chapter = min(
                    chapter["chapter_index"] for chapter in chapters
                ) - 1
                if base_chapter >= 1:
                    previous_archive = archive.compile_archive(
                        self.db, row["id"], base_chapter, "",
                        allow_future=True,
                    )["compiled_archive_markdown"]
                else:
                    previous_archive = "（无原长期档案，这是首次建档）"
            if self.archive_prompt != "archive-update" and self.archive_batch > 1:
                return await self._run_archive_narrative_batches(
                    row, chapters, previous_archive,
                )
            results = []
            for chapter in chapters:
                usage: dict = {}
                started = time.perf_counter()

                async def extract(chapter: dict = chapter, usage: dict = usage) -> dict:
                    return await archive_extraction.extract_archive_update_with_openai(
                        previous_archive, [chapter],
                        work_title=row["title"],
                        base_url=self.llm_base_url,
                        api_key=self.llm_api_key,
                        model=self.llm_model,
                        reasoning_effort=self.llm_reasoning_effort,
                        max_tokens=self.llm_max_tokens,
                        usage=usage,
                        prompt_name=self.archive_prompt,
                    )

                extraction = (await archive_extraction.run_with_concurrency(
                    [chapter], extract, concurrency=1,
                    retries=self.memory_retries,
                ))[0]
                usage["seconds"] = round(time.perf_counter() - started, 2)
                if extraction["error"]:
                    results.append({
                        "chapter_index": chapter["chapter_index"],
                        "valid": False, "issues": [extraction["error"]],
                        "usage": usage,
                    })
                    break
                output = extraction["output"]
                result = archive_extraction.apply_archive_update(
                    self.db, row["id"], output,
                    source_chapters=[chapter["chapter_index"]],
                    previous_archive=previous_archive,
                    model=self.llm_model,
                    usage=usage,
                    skip_state_changes=(
                        self.state_to_canonical
                        or self.archive_prompt != "archive-update"
                    ),
                )
                results.append({
                    "chapter_index": chapter["chapter_index"], **result,
                    "usage": usage,
                })
                if not result.get("valid"):
                    break
                previous_archive = (
                    str((output.get("archive") if isinstance(output, dict) else "") or "")
                    or previous_archive
                )
            status = (
                "completed"
                if len(results) == len(chapters)
                and all(item.get("valid") for item in results)
                else "partial"
            )
            return {
                "status": status, "mode": "archive_update",
                "chapters": results,
                **results[-1],
            }
        except Exception as exc:  # noqa: BLE001 - surface on the job
            return {
                "status": "failed", "mode": "archive_update",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def _run_archive_narrative_batches(
        self, row: dict, chapters: list[dict], previous_archive: str,
    ) -> dict:
        """One narrative call per K chapters; state is already in canonical."""
        size = self.archive_batch
        groups = [
            chapters[index: index + size]
            for index in range(0, len(chapters), size)
        ]
        results = []
        for group in groups:
            chapter_indexes = [chapter["chapter_index"] for chapter in group]
            usage: dict = {}
            started = time.perf_counter()

            async def extract(_item: Any = None, usage: dict = usage, group: list = group) -> dict:
                return await archive_extraction.extract_archive_update_with_openai(
                    previous_archive, group,
                    work_title=row["title"],
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                    reasoning_effort=self.llm_reasoning_effort,
                    max_tokens=self.llm_max_tokens,
                    usage=usage,
                    prompt_name=self.archive_prompt,
                )

            extraction = (await archive_extraction.run_with_concurrency(
                [group], extract, concurrency=1, retries=self.memory_retries,
            ))[0]
            usage["seconds"] = round(time.perf_counter() - started, 2)
            if extraction["error"]:
                results.append({
                    "chapters": chapter_indexes, "valid": False,
                    "issues": [extraction["error"]], "usage": usage,
                })
                break
            result = archive_extraction.apply_archive_narrative_batch(
                self.db, row["id"], extraction["output"],
                source_chapters=chapter_indexes,
                previous_archive=previous_archive,
                prompt_name=self.archive_prompt,
                model=self.llm_model,
                usage=usage,
            )
            results.append({"chapters": chapter_indexes, **result, "usage": usage})
            if not result.get("valid"):
                break
            previous_archive = str(
                (extraction["output"].get("archive")
                 if isinstance(extraction["output"], dict) else "") or ""
            ) or previous_archive
        status = (
            "completed"
            if len(results) == len(groups) and all(item.get("valid") for item in results)
            else "partial"
        )
        return {
            "status": status, "mode": "archive_update",
            "batches": results, "batch_size": size,
            "chapters_done": sum(
                len(item.get("applied_by_chapter") or {}) for item in results
                if item.get("valid")
            ),
            **results[-1],
        }

    def _has_canonical(self, work_id: str) -> bool:
        with self.db.connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM kb_story_record
                WHERE work_id=? AND layer='canonical' AND status='active'
                LIMIT 1
                """,
                (work_id,),
            ).fetchone()
        return row is not None

    def _is_backfill(self, work_id: str, chapter_index: int) -> bool:
        """True when this chapter is older than what canonical already holds."""
        with self.db.connection() as connection:
            row = connection.execute(
                """
                SELECT MAX(chapter_index) FROM kb_story_record
                WHERE work_id=? AND layer='canonical'
                """,
                (work_id,),
            ).fetchone()
        latest = int(row[0]) if row and row[0] is not None else 0
        return chapter_index < latest

    def _chapter_inputs(
        self, knowledge: Any, row: dict, ids: list[str], *,
        with_memory: bool = False,
    ) -> list[dict]:
        """Load chapter text (and optionally chapter memory) in source order."""
        chapters: list[dict] = []
        for source_id in ids:
            meta = archive.get_source_meta(self.db, source_id)
            text = str(meta.get("content_raw") or "")
            if not text:
                current = knowledge.repository.get_source(
                    source_id, content_offset=0, content_limit=50_000,
                    include_evidence=False,
                )
                text = str((current or {}).get("content") or "")
            if not text:
                continue
            chapter_index = (
                int(meta["chapter_index"])
                if meta.get("chapter_index") is not None
                else archive.next_chapter_index(self.db, row["id"])
            )
            chapter = {"chapter_index": chapter_index, "text": text}
            if with_memory:
                memory = archive.get_document(
                    self.db, row["id"], "chapter_memory",
                    f"chapter:{chapter_index}", status="active",
                )
                chapter["chapter_memory"] = memory.get("content") if memory else None
            chapters.append(chapter)
        return chapters

    async def _run_chapter_memory(
        self, knowledge: Any, row: dict, ids: list[str],
    ) -> dict:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            return {
                "status": "skipped", "mode": "chapter_memory",
                "reason": "LLM is not configured",
            }
        try:
            chapters = self._chapter_inputs(knowledge, row, ids)
            if not chapters:
                return {
                    "status": "failed", "mode": "chapter_memory",
                    "error": "no chapter text",
                }

            async def extract(chapter: dict) -> dict:
                usage: dict = {}
                started = time.perf_counter()
                try:
                    if self.unified_extraction:
                        registry = archive_extraction.build_unified_registry(
                            self.db, row["id"], protagonist=self.protagonist or None,
                        )
                        attempts = max(1, self.memory_retries + 1)
                        last_error = "unknown"
                        for attempt in range(attempts):
                            try:
                                output = await archive_extraction.extract_unified_with_openai(
                                    chapter["text"], chapter["chapter_index"],
                                    base_url=self.llm_base_url,
                                    api_key=self.llm_api_key,
                                    model=self.llm_model,
                                    registry=registry,
                                    reasoning_effort=self.llm_reasoning_effort,
                                    max_tokens=self.llm_max_tokens,
                                    usage=usage,
                                    # A clean run is deterministic; a retry after
                                    # unusable output perturbs sampling a little.
                                    temperature=0.0 if attempt == 0 else 0.2,
                                )
                                if not (output.get("scenes") or []):
                                    raise archive_extraction.ExtractionRetryable(
                                        "模型返回 0 个场景（空转）"
                                    )
                                return {
                                    "output": output, "usage": usage,
                                    "kind": "unified", "attempts": attempt + 1,
                                }
                            except (
                                archive_extraction.ExtractionRetryable,
                                httpx.HTTPError,
                            ) as exc:
                                last_error = f"{type(exc).__name__}: {exc}"
                                if attempt + 1 >= attempts:
                                    break
                                await asyncio.sleep(1.0 * (attempt + 1))
                        raise RuntimeError(
                            f"chapter {chapter['chapter_index']} extraction failed "
                            f"after {attempts} attempts: {last_error}"
                        )
                    output = await archive_extraction.extract_chapter_memory_with_openai(
                        chapter["text"], chapter["chapter_index"],
                        base_url=self.llm_base_url,
                        api_key=self.llm_api_key,
                        model=self.llm_model,
                        reasoning_effort=self.llm_reasoning_effort,
                        max_tokens=self.llm_max_tokens,
                        usage=usage,
                    )
                finally:
                    usage["seconds"] = round(time.perf_counter() - started, 2)
                return {"output": output, "usage": usage}

            results: list[dict] = []

            def apply_extractions(batch: list[dict]) -> None:
                # Waves finish out of order; apply in chapter order so a later
                # chapter never loses to an earlier one still in flight.
                for extraction in sorted(
                    batch, key=lambda item: int(item["item"]["chapter_index"]),
                ):
                    chapter = extraction["item"]
                    chapter_index = chapter["chapter_index"]
                    if extraction["error"]:
                        results.append({
                            "chapter_index": chapter_index, "valid": False,
                            "status": "failed", "error": extraction["error"],
                        })
                        continue
                    payload = extraction["output"]
                    try:
                        if payload.get("kind") == "unified":
                            applied = archive_extraction.apply_unified_output(
                                self.db, row["id"], chapter_index,
                                payload["output"],
                                text=chapter["text"],
                                prompt_version="1",
                                model=self.llm_model,
                                usage=payload["usage"],
                                allow_stale=self._is_backfill(
                                    row["id"], chapter_index,
                                ),
                            )
                        else:
                            applied = archive_extraction.apply_chapter_memory_output(
                                self.db, row["id"], chapter_index, payload["output"],
                                text=chapter["text"],
                                prompt_name="chapter-memory",
                                prompt_version="4",
                                model=self.llm_model,
                                usage=payload["usage"],
                                state_to_canonical=self.state_to_canonical,
                            )
                    except Exception as exc:  # noqa: BLE001 - keep the batch alive
                        results.append({
                            "chapter_index": chapter_index, "valid": False,
                            "status": "failed",
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                        continue
                    results.append({
                        **applied,
                        "status": "completed" if applied.get("valid") else "invalid",
                        "attempts": extraction["attempts"],
                        "usage": payload["usage"],
                    })

            if self.unified_extraction and self.memory_concurrency > 1:
                # Waves: apply each wave before extracting the next one so the
                # registry a chapter sees includes what the previous wave wrote.
                for start in range(0, len(chapters), self.memory_concurrency):
                    wave = chapters[start: start + self.memory_concurrency]
                    batch = await archive_extraction.run_with_concurrency(
                        wave, extract,
                        concurrency=self.memory_concurrency,
                        retries=self.memory_retries,
                    )
                    apply_extractions(batch)
            else:
                batch = await archive_extraction.run_with_concurrency(
                    chapters, extract,
                    concurrency=self.memory_concurrency,
                    retries=self.memory_retries,
                )
                apply_extractions(batch)
            failed = [item for item in results if item["status"] == "failed"]
            if failed and len(failed) == len(results):
                status = "failed"
            elif failed:
                status = "partial"
            else:
                status = "completed"
            return {
                "status": status, "mode": "chapter_memory",
                "chapters": results, "failed": len(failed),
                # Explicit list so a lost chapter is never silent: rerun it with
                # POST /api/parse?mode=chapter_memory and this chapter's source_id.
                "failed_chapters": [
                    {
                        "chapter_index": item["chapter_index"],
                        "error": item.get("error"),
                    }
                    for item in failed
                ],
                "concurrency": self.memory_concurrency,
            }
        except Exception as exc:  # noqa: BLE001 - surface on the job
            return {
                "status": "failed", "mode": "chapter_memory",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def _run_memory_update(
        self, knowledge: Any, row: dict, ids: list[str],
    ) -> dict:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            return {"status": "skipped", "mode": "memory", "reason": "LLM is not configured"}
        profile = archive.get_work_profile(self.db, row["id"])
        chapters = []
        try:
            for source_id in ids:
                meta = archive.get_source_meta(self.db, source_id)
                text = str(meta.get("content_raw") or "")
                if not text:
                    current = knowledge.repository.get_source(
                        source_id, content_offset=0, content_limit=50_000,
                        include_evidence=False,
                    )
                    text = str((current or {}).get("content") or "")
                if not text:
                    continue
                chapter_index = (
                    int(meta["chapter_index"])
                    if meta.get("chapter_index") is not None
                    else archive.next_chapter_index(self.db, row["id"])
                )
                output = await archive_extraction.extract_memory_with_openai(
                    text, chapter_index,
                    base_url=self.llm_base_url,
                    api_key=self.llm_api_key,
                    model=self.llm_model,
                    entity_types=profile.get("entity_types"),
                    story_categories=profile.get("story_categories"),
                )
                chapters.append(archive_extraction.apply_memory_output(
                    self.db, row["id"], chapter_index, output,
                    allowed_categories=profile.get("story_categories"),
                ))
            return {"status": "completed", "mode": "memory", "chapters": chapters}
        except Exception as exc:  # noqa: BLE001 - surface on the job
            return {
                "status": "failed", "mode": "memory",
                "error": f"{type(exc).__name__}: {exc}",
            }

    async def _run_archive_update(
        self, job_id: str, knowledge: Any, row: dict, ids: list[str], mode: str,
    ) -> dict:
        if not (self.llm_base_url and self.llm_api_key and self.llm_model):
            return {"status": "skipped", "reason": "LLM is not configured"}
        chapters = []
        try:
            for source_id in ids:
                meta = archive.get_source_meta(self.db, source_id)
                chapter = meta.get("chapter_index")
                text = str(meta.get("content_raw") or "")
                if not text:
                    current = knowledge.repository.get_source(
                        source_id, content_offset=0, content_limit=50_000,
                        include_evidence=False,
                    )
                    text = str((current or {}).get("content") or "")
                if not text:
                    continue
                chapter_index = (
                    int(chapter) if chapter is not None
                    else archive.next_chapter_index(self.db, row["id"])
                )
                if mode == "deconstruct_extract":
                    output = await archive_extraction.extract_deconstruct_with_openai(
                        text, chapter_index,
                        base_url=self.llm_base_url,
                        api_key=self.llm_api_key,
                        model=self.llm_model,
                    )
                    chapters.append(archive_extraction.apply_deconstruct_output(
                        self.db, row["id"], chapter_index, output,
                    ))
                else:
                    entities = archive.list_entities(self.db, row["id"])
                    output = await archive_extraction.extract_with_openai(
                        text, entities, chapter_index,
                        base_url=self.llm_base_url,
                        api_key=self.llm_api_key,
                        model=self.llm_model,
                    )
                    summary = archive_extraction.apply_output(
                        self.db, row["id"], chapter_index, output,
                    )
                    archive.add_story_record(
                        self.db, row["id"], "active_storyline",
                        {
                            "chapter_index": chapter_index,
                            "latest_node_snapshot": text[-150:],
                        },
                        chapter_index=chapter_index,
                    )
                    summary["timers"] = archive.tick_timers(
                        self.db, row["id"], chapter_index,
                    )
                    chapters.append(summary)
            return {"status": "completed", "mode": mode, "chapters": chapters}
        except Exception as exc:  # noqa: BLE001 - report archive failure on the job
            return {"status": "failed", "mode": mode, "error": f"{type(exc).__name__}: {exc}"}

    async def _watch_progress(self, job_id: str, knowledge: Any, batch_id: str) -> None:
        while True:
            try:
                final = knowledge.get_knowledge_parse_batch(batch_id)
            except Exception:  # noqa: BLE001 - progress is best-effort
                return
            if not isinstance(final, dict):
                return
            stages = final.get("stage_summary") or {}
            sources = [
                {
                    "source_id": source.get("source_id"),
                    "extraction": source.get("extraction_status"),
                    "stages": {
                        name: (value or {}).get("status")
                        for name, value in (source.get("stages") or {}).items()
                    },
                }
                for source in (final.get("sources") or [])[:20]
            ]
            self._update_job(job_id, progress={
                "status": final.get("status"),
                "stages": stages,
                "sources": sources,
            })
            if final.get("status") in {"completed", "partial", "failed"}:
                return
            await asyncio.sleep(3)


def handler_for(server: KnowledgeServer):
    class Handler(BaseHTTPRequestHandler):
        server_version = "fxi-kb/1.0"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not self.server.acquire_slot():
                self._json({"error": "server busy"}, 503)
                return
            try:
                self._do_get()
            finally:
                self.server.release_slot()

        def _do_get(self) -> None:
            parsed = urlparse(self.path)
            params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            try:
                if parsed.path in ("/", "/index.html"):
                    body = INDEX_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/docs":
                    body = DOCS_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/openapi.json":
                    self._json(OPENAPI_SPEC)
                    return
                if parsed.path == "/swagger":
                    body = SWAGGER_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/openapi.yaml":
                    spec_path = Path(__file__).resolve().parents[1] / "docs" / "openapi.yaml"
                    if not spec_path.is_file():
                        self._json({"error": "openapi.yaml not found"}, 404)
                        return
                    body = spec_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/yaml; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/health":
                    self._json({
                        "status": "ok",
                        "works": server.works(),
                        # Visible without a key on purpose: "why does every
                        # write return 401/503" is the single most common
                        # deployment question, and it answers itself here.
                        "auth": {
                            "write_enabled": bool(server.accepted_write_keys()),
                            "accepted_keys": len(server.accepted_write_keys()),
                        },
                        "llm": {
                            "configured": bool(
                                server.llm_base_url
                                and server.llm_api_key
                                and server.llm_model
                            ),
                        },
                    })
                    return
                if parsed.path == "/api/works":
                    self._json({"works": server.works()})
                    return
                if parsed.path == "/api/works/catalog":
                    self._json(server.works_catalog())
                    return
                if parsed.path == "/api/work_types":
                    self._json(server.work_types())
                    return
                if parsed.path == "/api/search":
                    query = (params.get("q") or "").strip()
                    if not query:
                        self._json({"error": "missing q"}, 400)
                        return
                    top_k = min(20, max(1, int(params.get("top_k", "5"))))
                    include_inactive = (params.get("include_inactive") or "").lower() in {"1", "true", "yes"}
                    scope = (params.get("scope") or "writing").lower()
                    self._json(server.search(
                        query, params.get("work"), top_k,
                        include_inactive=include_inactive, scope=scope,
                    ))
                    return
                if parsed.path == "/api/canonical":
                    if not self._require_write():
                        return
                    limit = min(500, max(1, int(params.get("limit", "100"))))
                    offset = max(0, int(params.get("offset", "0")))
                    self._json(server.canonical(
                        params.get("work"), params.get("module"),
                        params.get("info_type"), limit, offset,
                        subject=params.get("subject"),
                        entry_key=params.get("entry_key"),
                    ))
                    return
                if parsed.path == "/api/canonical/duplicates":
                    if not self._require_write():
                        return
                    self._json(server.canonical_duplicates(params.get("work")))
                    return
                if parsed.path == "/api/reconcile":
                    if not self._require_write():
                        return
                    chapter = params.get("chapter")
                    if chapter is None:
                        raise ValueError("chapter is required")
                    self._json(server.reconcile(
                        params.get("work"), int(chapter),
                    ))
                    return
                if parsed.path == "/api/archive_changes":
                    if not self._require_write():
                        return
                    chapter = params.get("chapter")
                    self._json(server.archive_changes(
                        params.get("work"),
                        int(chapter) if chapter is not None else None,
                        module=params.get("module"),
                        entry_key=params.get("entry_key"),
                    ))
                    return
                if parsed.path == "/api/story":
                    page_size = min(100, max(1, int(params.get("page_size", "20"))))
                    offset = max(0, int(params.get("offset", "0")))
                    self._json(server.story(
                        params.get("work"), None, page_size, offset, None,
                        subject=params.get("subject"),
                        module=params.get("module"),
                    ))
                    return
                if parsed.path == "/api/entity":
                    name = (params.get("name") or "").strip()
                    if not name:
                        self._json({"error": "missing name"}, 400)
                        return
                    at_chapter = params.get("at_chapter")
                    self._json(server.entity(
                        name, params.get("work"),
                        int(at_chapter) if at_chapter is not None else None,
                        limit=min(100, max(1, int(params.get("limit", "20")))),
                    ))
                    return
                if parsed.path == "/api/events":
                    chapter = params.get("chapter")
                    self._json(server.events(
                        params.get("work"),
                        int(chapter) if chapter is not None else None,
                        (params.get("participant") or "").strip() or None,
                        limit=min(200, max(1, int(params.get("limit", "50")))),
                        offset=max(0, int(params.get("offset", "0"))),
                    ))
                    return
                if parsed.path == "/api/knowledge":
                    chapter = params.get("chapter")
                    self._json(server.knowledge_records(
                        params.get("work"),
                        (params.get("holder") or "").strip() or None,
                        int(chapter) if chapter is not None else None,
                        limit=min(200, max(1, int(params.get("limit", "50")))),
                        offset=max(0, int(params.get("offset", "0"))),
                    ))
                    return
                if parsed.path == "/api/relations":
                    between = (params.get("between") or "").strip()
                    if between:
                        parts = [part.strip() for part in between.split(",", 1)]
                        if len(parts) != 2 or not all(parts):
                            raise ValueError("between must be 'A,B'")
                        self._json(server.relations_between(
                            params.get("work"), parts[0], parts[1],
                        ))
                        return
                    self._json(server.relations(
                        params.get("work"),
                        (params.get("from") or "").strip() or None,
                        (params.get("to") or "").strip() or None,
                        limit=min(200, max(1, int(params.get("limit", "50")))),
                        offset=max(0, int(params.get("offset", "0"))),
                    ))
                    return
                if parsed.path == "/api/work_profile":
                    self._json(server.work_profile(params.get("work")))
                    return
                if parsed.path == "/api/story_record":
                    if not self._require_write():
                        return
                    category = (params.get("category") or "").strip() or None
                    at_chapter = params.get("at_chapter")
                    limit = min(1000, max(1, int(params.get("limit", "500"))))
                    offset = max(0, int(params.get("offset", "0")))
                    self._json(server.list_story_records(
                        params.get("work"), category,
                        int(at_chapter) if at_chapter is not None else None,
                        limit, offset,
                    ))
                    return
                if parsed.path == "/api/documents":
                    version = params.get("version")
                    limit = min(500, max(1, int(params.get("limit", "100"))))
                    offset = max(0, int(params.get("offset", "0")))
                    self._json(server.documents(
                        params.get("work"), params.get("kind"),
                        params.get("scope_key"),
                        int(version) if version else None,
                        params.get("status"), limit, offset,
                    ))
                    return
                if parsed.path == "/api/documents/search":
                    query = (params.get("q") or "").strip()
                    if not query:
                        raise ValueError("q is required")
                    limit = int(params.get("limit") or 10)
                    self._json(server.search_documents(
                        params.get("work"), query, params.get("kind"), limit,
                    ))
                    return
                if parsed.path == "/api/timeline_map":
                    start = params.get("from_chapter")
                    end = params.get("to_chapter")
                    self._json(server.timeline_map(
                        params.get("work"),
                        from_chapter=int(start) if start else None,
                        to_chapter=int(end) if end else None,
                        q=params.get("q"),
                    ))
                    return
                if parsed.path == "/api/fanfic_pack":
                    chapter = params.get("chapter")
                    window = params.get("window")
                    focus = params.get("focus_entities") or ""
                    self._json(server.fanfic_pack(
                        params.get("work"),
                        chapter=int(chapter) if chapter else 1,
                        window=int(window) if window else 10,
                        focus_entities=[
                            name for name in focus.split(",") if name.strip()
                        ],
                    ))
                    return
                if parsed.path == "/api/writing/intents":
                    self._json({"intents": writing.intent_catalog()})
                    return
                if parsed.path == "/api/writing/fanfic_horizon":
                    lookahead = params.get("lookahead")
                    divergence = params.get("divergence_chapter")
                    if divergence is None:
                        self._json({"error": "divergence_chapter 必填"}, 400)
                        return
                    self._json(server.writing_fanfic_horizon(
                        params.get("canon_work") or params.get("work"),
                        divergence_chapter=int(divergence),
                        lookahead=int(lookahead) if lookahead else 25,
                        fanfic_work=params.get("fanfic_work"),
                    ))
                    return
                if parsed.path == "/api/canon_horizon":
                    window = params.get("window")
                    self._json(server.canon_horizon(
                        params.get("work"),
                        window=int(window) if window else 15,
                    ))
                    return
                if parsed.path == "/api/deconstruct":
                    start = params.get("from_chapter")
                    end = params.get("to_chapter")
                    mask = (params.get("mask_entities") or "1").strip() not in {"0", "false", "False"}
                    network = (params.get("include_network") or "0").strip() not in {"0", "false", "False"}
                    self._json(server.deconstruct(
                        params.get("work"),
                        from_chapter=int(start) if start else 1,
                        to_chapter=int(end) if end else int(start or 1),
                        mask_entities=mask,
                        include_network=network,
                    ))
                    return
                if parsed.path == "/api/context":
                    chapter = params.get("chapter")
                    max_chars = params.get("max_chars")
                    funnel = (params.get("funnel") or "1").strip() not in {"0", "false", "False"}
                    self._json(server.context(
                        params.get("work"),
                        int(chapter) if chapter else None,
                        int(max_chars) if max_chars else 60_000,
                        funnel=funnel,
                        include_kinds=params.get("include_kinds"),
                        ref_work=params.get("ref_work"),
                        ref_scope_key=params.get("ref_scope_key"),
                    ))
                    return
                if parsed.path == "/api/sources":
                    self._json(server.list_sources(params.get("work")))
                    return
                if parsed.path == "/api/audit":
                    llm = (params.get("llm") or "").lower() in {"1", "true", "yes"}
                    self._json(server.audit(params.get("work"), llm=llm))
                    return
                if parsed.path.startswith("/api/parse/"):
                    self._json(server.get_job(parsed.path.rsplit("/", 1)[-1]))
                    return
                self._json({"error": "not found"}, 404)
            except archive.DocumentConflictError as exc:
                self._json({"error": str(exc)}, 409)
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001 - surface the error to the caller
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def _require_write(self) -> bool:
            if not server.accepted_write_keys():
                self._json(
                    {
                        "error": "write API disabled: FXI_KB_API_KEY is not set on "
                                 "the server (set it and restart)",
                        "hint": "export FXI_KB_API_KEY=<secret> && restart kb_server",
                    }, 503,
                )
                return False
            provided = self.headers.get("X-API-Key") or ""
            if not any(
                hmac.compare_digest(provided, key)
                for key in server.accepted_write_keys()
            ):
                self._json(
                    {
                        "error": "invalid api key",
                        "hint": "send the same value as the server's "
                                "FXI_KB_API_KEY in the X-API-Key header",
                        "received_key": bool(provided),
                    }, 401,
                )
                return False
            return True

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 4_000_000:
                raise ValueError("request body must be 1 byte to 4 MB of JSON")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("request body must be a JSON object")
            return data

        def _handle_write(self, method: str) -> None:
            if not self.server.acquire_slot():
                self._json({"error": "server busy"}, 503)
                return
            try:
                self._handle_write_inner(method)
            finally:
                self.server.release_slot()

        def _handle_write_inner(self, method: str) -> None:
            if not self._require_write():
                return
            parsed = urlparse(self.path)
            parts = [part for part in parsed.path.split("/") if part]
            try:
                body = self._body() if method in {"POST", "PUT"} else {}
                if method == "POST" and parts == ["api", "fanfic_commit"]:
                    chapter = body.get("chapter_index")
                    self._json(server.fanfic_commit(
                        body.get("work"),
                        chapter_index=int(chapter) if chapter is not None else 1,
                        title=str(body.get("title") or ""),
                        content=str(body.get("content") or ""),
                    ))
                    return
                if method == "POST" and parts == ["api", "works"]:
                    self._json(server.create_work(
                        str(body.get("title") or ""),
                        str(body.get("description") or ""),
                    ), 201)
                    return
                if method == "POST" and parts == ["api", "works", "create_or_bind"]:
                    self._json(server.create_or_bind(body), 201)
                    return
                if method == "POST" and parts == ["api", "writing", "commit_chapter"]:
                    chapter = body.get("my_chapter")
                    ref = body.get("canon_ref_chapter")
                    self._json(server.writing_commit_chapter(
                        body.get("work"),
                        my_chapter=int(chapter) if chapter is not None else 1,
                        title=str(body.get("title") or ""),
                        prose=str(body.get("prose") or ""),
                        deltas=body.get("deltas") or [],
                        scenes=body.get("scenes") or [],
                        canon_ref_chapter=int(ref) if ref is not None else None,
                        advance_fork_chapter=bool(body.get("advance_fork_chapter")),
                    ))
                    return
                if method == "POST" and parts == ["api", "work_types"]:
                    self._json(server.register_work_type(body), 201)
                    return
                if method == "POST" and parts == ["api", "sources"]:
                    chapter = body.get("chapter_index")
                    self._json(server.add_source(
                        body.get("work"), str(body.get("title") or ""),
                        str(body.get("content") or ""),
                        chapter_index=int(chapter) if chapter is not None else None,
                        outline_raw=body.get("outline_raw"),
                        content_raw=body.get("content_raw"),
                        content_polished=body.get("content_polished"),
                    ), 201)
                    return
                if method == "POST" and parts == ["api", "work_profile"]:
                    self._json(server.set_work_profile(body.get("work"), body))
                    return
                if method == "POST" and parts == ["api", "entity"]:
                    self._json(server.upsert_entity(body.get("work"), body))
                    return
                if method == "POST" and parts == ["api", "story_record"]:
                    self._json(server.add_story_record(body.get("work"), body), 201)
                    return
                if method == "POST" and parts == ["api", "canonical", "apply"]:
                    self._json(server.apply_canonical(body.get("work"), body))
                    return
                if method == "POST" and parts == ["api", "canonical", "dedupe"]:
                    self._json(server.dedupe_canonical(body.get("work")))
                    return
                if method == "POST" and parts == ["api", "documents"]:
                    self._json(server.save_document(body.get("work"), body), 201)
                    return
                if method == "POST" and parts == ["api", "documents", "review"]:
                    self._json(server.review_document(body.get("work"), body))
                    return
                if method == "POST" and parts == ["api", "documents", "reproject"]:
                    self._json(server.reproject_document(body.get("work"), body))
                    return
                if method == "POST" and parts == ["api", "compile_archive"]:
                    chapter = body.get("chapter_index")
                    if chapter is None:
                        raise ValueError("chapter_index is required")
                    include_network = body.get("include_network")
                    self._json(server.compile_archive(
                        body.get("work"), int(chapter), str(body.get("outline") or ""),
                        allow_future=bool(body.get("allow_future")),
                        include_network=(
                            True if include_network is None
                            else bool(include_network)
                        ),
                    ))
                    return
                if method == "POST" and parts == ["api", "audit"]:
                    text = str(body.get("text") or "")
                    if not text.strip():
                        raise ValueError("text is required")
                    chapter = body.get("chapter_index")
                    self._json(server.audit_draft(
                        body.get("work"), text,
                        int(chapter) if chapter is not None else None,
                        llm=bool(body.get("llm")),
                    ))
                    return
                if method == "POST" and parts == ["api", "parse"]:
                    ids = body.get("source_ids")
                    if ids is not None and (
                        not isinstance(ids, list)
                        or any(not isinstance(item, str) for item in ids)
                    ):
                        raise ValueError("source_ids must be a list of strings")
                    self._json(server.start_parse(
                        body.get("work"), [str(item) for item in ids] if ids else None,
                        mode=str(body.get("mode") or "chapter_memory"),
                        force=bool(body.get("force")),
                        round_number=int(body.get("round") or 1),
                        base_scope_key=(
                            str(body.get("base_scope_key") or "") or None
                        ),
                    ), 202)
                    return
                if (
                    method == "POST" and len(parts) == 4
                    and parts[:2] == ["api", "works"] and parts[3] == "rollback"
                ):
                    from_chapter = body.get("from_chapter", body.get("chapter_index"))
                    if from_chapter is None:
                        raise ValueError("from_chapter is required")
                    self._json(server.rollback_work(parts[2], int(from_chapter)))
                    return
                if len(parts) == 3 and parts[:2] == ["api", "works"]:
                    project_id = parts[2]
                    if method == "PUT":
                        self._json(server.update_work(
                            project_id, str(body.get("title") or ""),
                            str(body.get("description") or ""),
                        ))
                        return
                    if method == "DELETE":
                        self._json(server.delete_work(project_id))
                        return
                if len(parts) == 3 and parts[:2] == ["api", "sources"]:
                    source_id = parts[2]
                    if method == "PUT":
                        revision = body.get("expected_edit_revision")
                        self._json(server.update_source(
                            source_id, str(body.get("title") or ""),
                            str(body.get("content") or ""),
                            int(revision) if revision is not None else None,
                        ))
                        return
                    if method == "DELETE":
                        self._json(server.delete_source(source_id))
                        return
                self._json({"error": "not found"}, 404)
            except archive.DocumentConflictError as exc:
                self._json({"error": str(exc)}, 409)
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001 - surface the error to the caller
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def _handle_writing(self, path: str) -> None:
            try:
                body = self._body()
                if path == "/api/writing/plan_pack":
                    chapter = body.get("at_chapter")
                    window = body.get("plan_window")
                    bench = body.get("benchmark_range")
                    self._json(server.writing_plan_pack(
                        body.get("work"),
                        at_chapter=int(chapter) if chapter is not None else 1,
                        plan_window=int(window) if window else 10,
                        focus_entities=[
                            str(name) for name in (body.get("focus_entities") or [])
                        ],
                        benchmark_work=body.get("benchmark_work"),
                        benchmark_range=(
                            [int(bench[0]), int(bench[1])]
                            if isinstance(bench, list) and len(bench) == 2 else None
                        ),
                    ))
                    return
                if path == "/api/writing/query":
                    chapter = body.get("at_chapter")
                    self._json(server.writing_query(
                        body.get("work"),
                        at_chapter=int(chapter) if chapter is not None else 1,
                        intent=str(body.get("intent") or ""),
                        targets=[str(name) for name in (body.get("targets") or [])],
                        query_text=str(body.get("query_text") or ""),
                        expand_related=bool(body.get("expand_related", True)),
                    ))
                    return
                chapter = body.get("at_chapter")
                self._json(server.writing_scene_pack(
                    body.get("work"),
                    at_chapter=int(chapter) if chapter is not None else 1,
                    participants=[
                        str(name) for name in (body.get("participants") or [])
                    ],
                    location=str(body.get("location") or ""),
                ))
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001 - report, never crash
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_POST(self) -> None:
            # Writing-workflow POSTs are read-only, so they are dispatched
            # before the authenticated write path and need no API key.
            parsed = urlparse(self.path)
            if parsed.path in {
                "/api/writing/plan_pack", "/api/writing/query",
                "/api/writing/scene_pack",
            }:
                self._handle_writing(parsed.path)
                return
            self._handle_write("POST")

        def do_PUT(self) -> None:
            self._handle_write("PUT")

        def do_DELETE(self) -> None:
            self._handle_write("DELETE")

    return Handler


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded server with a hard cap on concurrently handled requests.

    FXI_KB_MAX_CONCURRENCY defaults to 8. Handlers acquire a slot before
    doing work and return 503 when the cap is reached, so long LLM audits do
    not spawn unbounded work on a small VM.
    """

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        limit = max(1, min(
            64, int(os.environ.get("FXI_KB_MAX_CONCURRENCY", "8")),
        ))
        self._request_slots = threading.BoundedSemaphore(limit)

    def acquire_slot(self) -> bool:
        return self._request_slots.acquire(blocking=False)

    def release_slot(self) -> None:
        self._request_slots.release()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    server = KnowledgeServer(args.database)
    httpd = BoundedThreadingHTTPServer((args.host, args.port), handler_for(server))
    print(f"serving {args.database} on http://{args.host}:{args.port}", flush=True)
    if server.accepted_write_keys():
        print(
            f"write API enabled ({len(server.accepted_write_keys())} key(s))",
            flush=True,
        )
    else:
        print(
            "WARNING: FXI_KB_API_KEY is not set — every write endpoint will "
            "answer 503 and any key will be rejected. Reads stay available.",
            flush=True,
        )
    if not (server.llm_base_url and server.llm_api_key and server.llm_model):
        print(
            "note: LLM env is incomplete (FXI_KB_LLM_BASE_URL / _API_KEY / "
            "_MODEL); parsing and storyline generation will be unavailable.",
            flush=True,
        )
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




















