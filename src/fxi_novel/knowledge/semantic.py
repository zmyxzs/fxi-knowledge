"""Per-book semantic alignment: generic rules first, one batched LLM pass second.

Nothing here knows about any particular novel. The deterministic layer only uses
structural signals (category, predicate roots, naming suffixes); anything fuzzy
is sent to a batched LLM call and cached in ``kb_semantic_map`` so a replay never
pays for the same judgement twice.

Two consumers:

* ``semantic_align`` builds the map for a work (used before a replay).
* ``archive.lookup_semantic`` is consulted by ``normalize_unified_rows`` while
  replaying, so aliases, parent mounting and cross references apply to every
  chapter.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx

from . import archive

# Predicate roots that identify a namespace without any book knowledge.
CHAR_PREDICATES = {
    "identity", "身份", "status", "状态", "location", "位置", "realm_power",
    "境界", "等级", "motivation", "动机", "voiceprint", "外貌", "disguise",
    "伪装", "tier",
}
ABILITY_SUFFIXES = ("功法", "魂技", "技能", "手法", "之术", "锤法", "身法", "步法", "瞳术")
ASSET_SUFFIXES = ("宝录", "秘籍", "笔记", "手稿", "总纲", "图谱", "袖箭", "暗器")
THREAD_HINTS = ("之谜", "秘密", "计划", "约定", "约战", "考核", "任务", "目标", "危机")
RULE_HINTS = ("规则", "铁律", "体系", "制度", "之道", "格局", "年限", "理论", "定律")
MAP_SUFFIXES = ("村", "城", "镇", "森林", "山脉", "学院", "行省", "大陆", "帝国", "殿")
# The only operations the alignment pass may emit.
SEMANTIC_OP_TYPES = {"alias", "sub_item", "re_route", "related_keys"}


def guess_namespace(category: str, predicate: str, value: str = "") -> str | None:
    """Deterministic bridge for legacy rows: category + predicate roots → ns."""
    category = str(category or "").strip().lower()
    predicate = str(predicate or "").strip()
    value = str(value or "").strip()
    if predicate in CHAR_PREDICATES:
        return "char"
    if category in {"relation", "rel"}:
        return "rel"
    if category in {"thread", "storyline"}:
        return "thread"
    if category in {"cognition", "cog"}:
        return "cog"
    if category in {"map", "location"}:
        return "map"
    if any(predicate.endswith(suffix) for suffix in ABILITY_SUFFIXES):
        return "ability"
    if any(predicate.endswith(suffix) for suffix in ASSET_SUFFIXES):
        return "asset"
    if any(hint in predicate for hint in THREAD_HINTS):
        return "thread"
    if any(hint in predicate for hint in RULE_HINTS):
        return "rule"
    if any(predicate.endswith(suffix) for suffix in MAP_SUFFIXES):
        return "map"
    if "关系" in predicate or "与" == predicate[:1]:
        return "rel"
    if category in {"fact", "state_delta"} and value:
        # A bare fact with no structural signal stays a fact; the LLM pass
        # decides whether it is an ability, an asset or lore.
        return None
    return None


def collect_candidates(db: Any, work_id: str, *, limit_val: int = 80) -> list[dict]:
    """Unique (ns, sub, key) triples with a sample value, for the LLM pass."""
    seen: dict[tuple[str, str, str], dict] = {}
    with db.connection() as connection:
        rows = connection.execute(
            """
            SELECT category, entry_key, payload_json FROM kb_story_record
            WHERE work_id=? AND layer='canonical' AND status='active'
            """,
            (work_id,),
        ).fetchall()
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        ns = str(payload.get("ns") or "")
        entry_key = str(row["entry_key"] or "")
        parts = entry_key.split(":", 2)
        if not ns and len(parts) == 3:
            ns = guess_namespace(row["category"], parts[2], payload.get("value")) or ""
        if not ns:
            ns = guess_namespace(row["category"], payload.get("predicate")) or "unknown"
        subject = str(payload.get("subject") or (parts[1] if len(parts) > 2 else ""))
        key = str(payload.get("predicate") or (parts[2] if len(parts) > 2 else ""))
        if not key:
            continue
        members = payload.get("members")
        sample = "、".join(members) if isinstance(members, list) else str(payload.get("value") or "")
        slot = (ns, subject, key)
        if slot in seen:
            # Different chapters describe the same skill differently; keep the
            # variants so the alignment pass can split sub-techniques out.
            variants = seen[slot]["value_variants"]
            if sample and sample not in variants and len(variants) < 5:
                variants.append(sample[:limit_val])
            continue
        seen[slot] = {
            "src_ns": ns, "sub": subject, "src_key": key,
            "sample_val": sample[:limit_val],
            "value_variants": [sample[:limit_val]] if sample else [],
        }
    return sorted(seen.values(), key=lambda item: (item["src_ns"], item["src_key"]))


ALIGN_SYSTEM_PROMPT = """你是知识库的语义归并器。输入是一本书里抽取出的 (ns, sub, key, 示例值) 清单。
你的任务：找出**同一本书内**的重复、父子从属与跨命名空间关联，只输出 JSON。

输出格式：
{"entries": [
  {"src_ns": "ability", "sub": "唐三", "src_key": "甩手箭",
   "op_type": "sub_item", "parent_key": "唐门暗器"},
  {"src_ns": "ability", "sub": "唐三", "src_key": "乌黑小锤",
   "op_type": "alias", "dst_key": "昊天锤"},
  {"src_ns": "cog", "sub": "玉小刚", "src_key": "唐三双生武魂",
   "op_type": "related_keys", "related_keys": ["ability:唐三:昊天锤"]},
  {"src_ns": "unknown", "sub": "唐三", "src_key": "唐门武学",
   "op_type": "re_route", "dst_ns": "ability", "dst_key": "唐门武学"}
]}

规则：
1. 只有确认是**同一实体换了个说法**才用 alias（如“乌黑小锤”就是“昊天锤”）。
2. 子技能/具体手法挂到主技能用 sub_item，parent_key 必须来自清单里的 key。
3. 跨命名空间错了才用 re_route（dst_ns 取 char/ability/asset/rel/cog/thread/rule/map）。
4. 明确互相关联（技能↔道具、认知↔技能、线程↔技能）用 related_keys，
   值必须是 `ns:sub:key` 形式的 canonical key。
5. 拿不准就不要输出该条。宁缺毋滥。
6. 只输出 JSON，不要解释。

不要复述输入清单。清单里 ability / asset 条目带有 value_variants：同一技能在不同章节的不同描述。
若这些描述里其实是**同一主技能下的具体手法/子技能**（例如“甩手箭”“暗器百解”“唐门暗器机括术”
都属于“唐门暗器”；“钳羊马”“分筋错骨”都属于“控鹤擒龙”），请为每个子技能单独输出一条 sub_item：
src_ns 写主技能的 ns，sub 写主技能的 sub，src_key 写**子技能名**（必须能在 value_variants 文本中找到），
parent_key 写主技能 key。这样顶层技能收敛到少数几条，子技能一条都不丢。"""


def _parse_entries(content: str) -> list[dict]:
    """Pull the ``entries`` array out of a model reply that may add prose."""
    text = str(content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(text[start: end + 1])
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, list):
        candidates = [item for item in parsed if isinstance(item, dict)]
    elif isinstance(parsed, dict) and isinstance(parsed.get("entries"), list):
        candidates = [item for item in parsed["entries"] if isinstance(item, dict)]
    else:
        return []
    cleaned: list[dict] = []
    for item in candidates:
        # The model sometimes echoes the input list back; only real mapping
        # operations carry op_type, so any echo is dropped here.
        if str(item.get("op_type") or "") not in SEMANTIC_OP_TYPES:
            continue
        if not str(item.get("src_key") or "").strip():
            continue
        cleaned.append(item)
    return cleaned


ALIGN_LINE_PROMPT = """你是知识库的语义归并器。输入是一本书里的条目清单，每行格式：
ns|sub|key|示例值

请找出**同一本书内**的重复、父子从属与跨命名空间关联，每行输出一条映射：
op|ns|sub|src_key|target

op 只能取：
- alias        同义改名，target = 新的 key
- sub_item     子技能挂到主技能，target = 主技能的 key
- re_route     命名空间纠偏，target = `新ns:新key`
- related_keys 部分关联，target = 逗号分隔的 `ns:sub:key` 列表

规则：
1. 只有确认是同一实体换了个说法才用 alias。
2. 子技能/具体手法挂到主技能用 sub_item；target 必须是清单里出现过的 key。
3. 只有命名空间明显错了才用 re_route。
4. 明确互相牵涉（技能↔道具、认知↔技能、线程↔技能）用 related_keys。
5. 不要复述输入，不要表头，不要解释，不要编号；没有可输出的就只输出 NONE。
6. 宁缺毋滥，拿不准的不输出。"""


def _format_candidates(chunk: list[dict]) -> str:
    lines = []
    for item in chunk:
        lines.append(
            "|".join([
                str(item["src_ns"]), str(item["sub"]), str(item["src_key"]),
                str(item.get("sample_val") or "")[:40],
            ])
        )
    return "\n".join(lines)


def _parse_lines(content: str) -> list[dict]:
    """Parse ``op|ns|sub|src_key|target`` lines into semantic map entries."""
    entries: list[dict] = []
    for raw in str(content or "").splitlines():
        line = raw.strip().strip("`").strip()
        if not line or line.upper() == "NONE":
            continue
        if "|" not in line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 5:
            continue
        op, ns, sub, src_key, target = parts[0], parts[1], parts[2], parts[3], "|".join(parts[4:])
        if op not in SEMANTIC_OP_TYPES or not src_key or not target:
            continue
        entry = {"src_ns": ns, "sub": sub or "*", "src_key": src_key, "op_type": op}
        if op == "alias":
            entry["dst_key"] = target
        elif op == "sub_item":
            entry["parent_key"] = target
        elif op == "re_route":
            dst_ns, _, dst_key = target.partition(":")
            entry["dst_ns"] = dst_ns.strip()
            entry["dst_key"] = dst_key.strip() or src_key
        else:
            entry["related_keys"] = [
                item.strip() for item in target.split(",") if item.strip()
            ]
        entries.append(entry)
    return entries


def align_with_llm(
    candidates: list[dict], *,
    base_url: str, api_key: str, model: str,
    work_title: str = "", batch_size: int = 0, timeout: float = 300.0,
) -> dict:
    """One batched call per chunk; returns entries plus token accounting."""
    entries: list[dict] = []
    calls = 0
    parse_failures = 0
    failures = 0
    last_error = ""
    prompt_tokens = 0
    completion_tokens = 0
    if batch_size <= 0:
        batch_size = int(os.environ.get("FXI_KB_ALIGN_BATCH") or 150)
    for offset in range(0, len(candidates), batch_size):
        chunk = candidates[offset: offset + batch_size]
        # The gateway ignores response_format, and a JSON input invites the
        # model to echo it verbatim; pipe-delimited lines avoid both problems.
        user_content = (
            f"书名：{work_title}\nns|sub|key|示例值\n"
            + _format_candidates(chunk)
            + "\n\n按 `op|ns|sub|src_key|target` 每行输出，不要表头、不要解释。"
        )
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": ALIGN_LINE_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0,
            "reasoning_effort": "none",
        }
        try:
            response = httpx.post(
                base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=body, timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # A slow or flaky batch must never abort the whole alignment run.
            failures += 1
            calls += 1
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        calls += 1
        usage = data.get("usage") or {}
        prompt_tokens += int(usage.get("prompt_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)
        content = str(data["choices"][0]["message"]["content"] or "")
        batch_entries = _parse_lines(content)
        if not batch_entries:
            parse_failures += 1
        entries.extend(batch_entries)
    return {
        "entries": entries,
        "calls": calls,
        "parse_failures": parse_failures,
        "failures": failures,
        "last_error": last_error,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


SUBJECT_ALIGN_PROMPT = """你在为知识库做同义/父子归并。输入是**同一角色**的一组编号条目：
[1] 技能名：一句话说明
[2] 技能名：一句话说明
...

只输出极简 JSON 数组，元素形如：
{"from_id": 3, "to_id": 4, "op": "alias"}
{"from_id": 5, "to_id": 2, "op": "sub_item"}
{"from_id": 1, "to_id": 6, "op": "related"}

op 含义：
- alias：from 与 to 是同一个东西的不同叫法（保留 to）
- sub_item：from 是 to 的子技能/具体手法/分项（to 是主条目）
- related：两者明确互相牵涉但不是同一物（技能↔道具等）

铁律：
1. **只输出数字下标，绝不输出任何中文字符、不解释、不复述输入。**
2. 没有可归并的就输出 []。
3. 拿不准的不输出。"""


def _subject_key(item: dict) -> tuple[str, str]:
    return (str(item["src_ns"]), str(item["sub"]))


def align_by_subject(
    candidates: list[dict], *,
    base_url: str, api_key: str, model: str,
    batch_size: int = 20, timeout: float = 300.0, max_calls: int = 40,
) -> dict:
    """Align numbered candidates within one character, so the model never
    has to type Chinese: it only returns integer indices.

    This exists because free-form alignment made the model echo its input,
    which produced zero usable mappings across 66k tokens.
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    for item in candidates:
        grouped.setdefault(_subject_key(item), []).append(item)

    entries: list[dict] = []
    calls = 0
    failures = 0
    parse_failures = 0
    skipped_groups = 0
    prompt_tokens = 0
    completion_tokens = 0
    for (_ns, _subject), items in grouped.items():
        if len(items) < 2:
            continue
        if calls >= max_calls:
            skipped_groups += 1
            continue
        for offset in range(0, len(items), batch_size):
            if calls >= max_calls:
                skipped_groups += 1
                break
            chunk = items[offset: offset + batch_size]
            if len(chunk) < 2:
                continue
            numbered = "\n".join(
                f"[{index}] {item['src_key']}：{str(item.get('sample_val') or '')[:40]}"
                for index, item in enumerate(chunk, start=1)
            )
            body = {
                "model": model,
                "messages": [
                    {"role": "system", "content": SUBJECT_ALIGN_PROMPT},
                    {"role": "user", "content": numbered},
                ],
                "temperature": 0,
                "reasoning_effort": "none",
            }
            try:
                response = httpx.post(
                    base_url.rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=body, timeout=timeout,
                )
                response.raise_for_status()
                data = response.json()
            except (httpx.HTTPError, ValueError):
                failures += 1
                calls += 1
                continue
            calls += 1
            usage = data.get("usage") or {}
            prompt_tokens += int(usage.get("prompt_tokens") or 0)
            completion_tokens += int(usage.get("completion_tokens") or 0)
            content = str(data["choices"][0]["message"]["content"] or "")
            pairs = _parse_index_pairs(content)
            if not pairs:
                parse_failures += 1
            for pair in pairs:
                source_index = int(pair.get("from_id") or 0)
                target_index = int(pair.get("to_id") or 0)
                op = str(pair.get("op") or "")
                if op not in {"alias", "sub_item", "related"}:
                    continue
                if not (1 <= source_index <= len(chunk) and 1 <= target_index <= len(chunk)):
                    continue
                if source_index == target_index:
                    continue
                source, target = chunk[source_index - 1], chunk[target_index - 1]
                entry = {
                    "src_ns": source["src_ns"], "sub": source["sub"],
                    "src_key": source["src_key"],
                }
                if op == "alias":
                    entry.update({"op_type": "alias", "dst_key": target["src_key"]})
                elif op == "sub_item":
                    entry.update({
                        "op_type": "sub_item", "parent_key": target["src_key"],
                    })
                else:
                    entry.update({
                        "op_type": "related_keys",
                        "related_keys": [
                            f"{target['src_ns']}:{target['sub']}:{target['src_key']}"
                        ],
                    })
                entries.append(entry)
    return {
        "entries": entries,
        "calls": calls,
        "failures": failures,
        "parse_failures": parse_failures,
        "skipped_groups": skipped_groups,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def _parse_index_pairs(content: str) -> list[dict]:
    """Parse the integer-only reply; anything with prose is rejected."""
    text = str(content or "").strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(text[start: end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    pairs: list[dict] = []
    for item in parsed:
        if isinstance(item, dict) and "from_id" in item and "to_id" in item:
            pairs.append(item)
    return pairs


def structural_alignment(candidates: list[dict]) -> list[dict]:
    """Deterministic alias/sub_item/related detection, no model involved.

    A capability the model refuses to fill must not leave the table empty: two
    keys of the same subject where one names the other become sub_item pairs,
    and cross-namespace mentions become related_keys links.
    """
    by_subject: dict[tuple[str, str], list[dict]] = {}
    for item in candidates:
        by_subject.setdefault((item["src_ns"], item["sub"]), []).append(item)
    name_index: dict[str, tuple[str, str, str]] = {}
    for item in candidates:
        name_index.setdefault(
            item["src_key"], (item["src_ns"], item["sub"], item["src_key"]),
        )
    entries: list[dict] = []
    for (ns, _subject_name), items in by_subject.items():
        _subject = _subject_name
        if ns not in {"ability", "asset"}:
            # Only skills and items have parent/child structure; a rule or a
            # place must never be absorbed into another row.
            continue
        keys = {item["src_key"] for item in items}
        values = {item["src_key"]: str(item.get("sample_val") or "") for item in items}
        ordered = sorted(keys)
        for left_index, left in enumerate(ordered):
            for right in ordered[left_index + 1:]:
                if len(left) < 2 or len(right) < 2:
                    continue
                # Two spellings of one thing: near-identical names whose
                # descriptions also overlap. Keep the longer name.
                similarity = archive._dice_similarity(left, right)
                shared = (
                    left in values.get(right, "")
                    or right in values.get(left, "")
                )
                if similarity >= 0.75 and shared:
                    target = right if len(right) >= len(left) else left
                    if target == left:
                        continue  # same spelling: nothing to merge
                    entries.append({
                        "src_ns": ns, "sub": _subject,
                        "src_key": left, "op_type": "alias", "dst_key": target,
                    })
        for item in items:
            text = str(item.get("sample_val") or "")
            enumerated = set(archive.extract_sub_item_names(text))
            # Only an enumeration ("含甩手箭等入门手法") makes a child; a plain
            # prose mention ("运功需玄天功") must not nest a sibling skill.
            mentioned = [
                other for other in keys
                if other != item["src_key"] and len(other) >= 2
                and other in text and other in enumerated
            ]
            for other in mentioned:
                entries.append({
                    "src_ns": item["src_ns"], "sub": item["sub"],
                    "src_key": other, "op_type": "sub_item",
                    "parent_key": item["src_key"],
                })
            # Cross-namespace mentions: skill ↔ item ↔ cognition.
            for name, (ns2, sub2, key2) in name_index.items():
                if len(name) < 2 or name == item["src_key"] or name not in text:
                    continue
                if ns2 == item["src_ns"] and sub2 == item["sub"]:
                    continue
                entries.append({
                    "src_ns": item["src_ns"], "sub": item["sub"],
                    "src_key": item["src_key"], "op_type": "related_keys",
                    "related_keys": [f"{ns2}:{sub2}:{key2}"],
                })
    return entries


def deterministic_entries(candidates: list[dict]) -> list[dict]:
    """Level-1 rules: legacy namespace bridging and obvious re-routes."""
    entries: list[dict] = []
    for item in candidates:
        ns = str(item["src_ns"])
        key = str(item["src_key"])
        if ns == "unknown":
            guess = guess_namespace("", key, item.get("sample_val", ""))
            if guess:
                entries.append({
                    "src_ns": ns, "sub": item["sub"], "src_key": key,
                    "op_type": "re_route", "dst_ns": guess, "dst_key": key,
                })
            continue
        # A "cog" whose subject is a person talking about another person is a
        # relation, not a cognition; purely structural, no book knowledge.
        if ns == "cog" and _looks_like_person_key(key, candidates):
            entries.append({
                "src_ns": ns, "sub": item["sub"], "src_key": key,
                "op_type": "re_route", "dst_ns": "rel", "dst_key": key,
            })
    return entries


def _looks_like_person_key(key: str, candidates: list[dict]) -> bool:
    names = {str(item["sub"]) for item in candidates if item["src_ns"] == "char"}
    return key in names


def run_alignment(
    db: Any, work_id: str, *,
    base_url: str | None = None, api_key: str | None = None,
    model: str | None = None, force: bool = False,
) -> dict:
    """Build (or reuse) the semantic map for one work."""
    existing = archive.load_semantic_map(db, work_id)
    candidates = collect_candidates(db, work_id)
    if existing and not force:
        return {
            "cached": True,
            "entries": len(existing),
            "candidates": len(candidates),
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
    if force:
        # A forced rebuild must not keep old rows: a stale sub_item would go on
        # nesting a skill under the wrong parent forever.
        with db.transaction() as connection:
            connection.execute(
                "DELETE FROM kb_semantic_map WHERE work_id=?", (work_id,),
            )
    written = archive.put_semantic_map(
        db, work_id, deterministic_entries(candidates), source="rule",
    )
    written += archive.put_semantic_map(
        db, work_id, structural_alignment(candidates), source="rule:structural",
    )
    report = {
        "cached": False, "candidates": len(candidates),
        "rule_entries": written, "calls": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "entries": written,
    }
    if not (base_url and api_key and model):
        return report
    # Only the ambiguous namespaces need the model; char slots and map rows are
    # fully covered by the structural rules, so they are not sent.
    alignable = [
        item for item in candidates
        if item["src_ns"] in {"ability", "asset", "cog", "thread", "rule", "unknown"}
    ]
    report["alignable"] = len(alignable)
    # Numbered, per-character batches: the model only returns integer indices,
    # which finally survives instead of echoing the Chinese input.
    aligned = align_by_subject(
        alignable, base_url=base_url, api_key=api_key, model=model,
        max_calls=int(os.environ.get("FXI_KB_ALIGN_MAX_CALLS") or 40),
    )
    written += archive.put_semantic_map(db, work_id, aligned["entries"], source="llm")
    report.update({
        "calls": aligned["calls"],
        "prompt_tokens": aligned["prompt_tokens"],
        "completion_tokens": aligned["completion_tokens"],
        "entries": written,
        "llm_entries": len(aligned["entries"]),
        "parse_failures": aligned.get("parse_failures", 0),
        "failures": aligned.get("failures", 0),
        "skipped_groups": aligned.get("skipped_groups", 0),
    })
    return report















