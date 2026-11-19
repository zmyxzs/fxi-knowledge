"""Archive layer: aliases, chapter snapshots, rollback, compile, draft audit."""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest

from fxi_novel.knowledge import archive, archive_extraction
from fxi_novel.storage.database import Database


def _db(tmp_path) -> Database:
    db = Database(tmp_path / "archive.sqlite3")
    db.initialize()
    archive.ensure_schema(db)
    return db


def test_alias_resolves_to_canonical_and_snapshot_follows_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(
        db, "w1", "马东", aliases=["马副馆主", "马教习"],
        entity_type="character", hard_rules={"personality_core": "笑面虎"},
    )
    archive.write_snapshot(db, "w1", "马东", 1, dynamic_state={"currency": 1000})
    archive.write_snapshot(db, "w1", "马东", 2, dynamic_state={"currency": 600})
    entity = archive.get_entity(db, "w1", "马副馆主")
    assert entity["canonical_name"] == "马东"
    assert entity["hard_rules"]["personality_core"] == "笑面虎"
    assert archive.get_snapshot(db, "w1", "马东", at_chapter=1)["dynamic_state"]["currency"] == 1000
    assert archive.get_snapshot(db, "w1", "马东", at_chapter=2)["dynamic_state"]["currency"] == 600
    db.close()


def test_rollback_removes_snapshots_at_or_after_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(db, "w1", "杨凌", 1, dynamic_state={"currency": 1000})
    archive.write_snapshot(db, "w1", "杨凌", 2, dynamic_state={"currency": 600})
    result = archive.rollback_after_chapter(db, "w1", 2)
    assert result["deleted_snapshots"] == 1
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=2)
    assert snapshot["chapter_index"] == 1
    assert snapshot["dynamic_state"]["currency"] == 1000
    db.close()


def test_compile_archive_contains_all_nine_modules(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", work_type="writing", genre="玄幻",
        world_summary="武道世界", protagonist_name="杨凌",
    )
    archive.upsert_entity(
        db, "w1", "杨凌", entity_type="character", role_tier="protagonist",
        hard_rules={"identity_and_appearance": "青云山弟子"},
    )
    archive.write_snapshot(db, "w1", "杨凌", 1, dynamic_state={"current_location": "山门"})
    archive.set_source_meta(
        db, "s1", "w1", chapter_index=1, content_raw="第1章 正文",
    )
    result = archive.compile_archive(db, "w1", 2, "杨凌走进山门")
    markdown = result["compiled_archive_markdown"]
    for index in ("模块一", "模块五", "模块九"):
        assert index in markdown
    assert result["previous_chapter_raw"] == "第1章 正文"
    db.close()


def test_draft_audit_flags_dead_character(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "赵昆")
    archive.write_snapshot(db, "w1", "赵昆", 2, lifecycle_status="dead")
    report = archive.audit_draft(db, "w1", "赵昆走进来，看着杨凌。", chapter_index=2)
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "DEAD_CHARACTER_ACTIVE"
    db.close()


def test_apply_deconstruct_output_writes_skeleton_and_anchor(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_deconstruct_output(db, "w1", 1, {
        "trope_skeleton": {
            "steps": ["【剧情1】[反派A]立威", "【剧情2】[主角]反击"],
            "conflict_tags": ["打脸"],
        },
        "style_anchor": {
            "scene_tags": ["武侠", "对峙"],
            "sanitized_text": "[反派A]背着手踱步。",
        },
    })
    assert result["trope_steps"] == 2
    skeleton = archive.list_story_records(db, "w1", category="trope_skeleton")
    anchor = archive.list_story_records(db, "w1", category="style_anchor")
    assert skeleton[0]["payload"]["conflict_tags"] == ["打脸"]
    assert anchor[0]["payload"]["sanitized_text"] == "[反派A]背着手踱步。"
    db.close()


def test_related_entities_follows_one_hop(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(db, "w1", "杨凌", 1, cognition={
        "relations": [{"target": "赵洵", "surface_relation": "师徒"}],
    })
    archive.upsert_entity(db, "w1", "赵洵")
    archive.write_snapshot(db, "w1", "赵洵", 1, dynamic_state={"current_location": "山门"})
    related = archive.related_entities(db, "w1", "杨凌")
    assert related[0]["name"] == "赵洵"
    assert related[0]["location"] == "山门"
    db.close()


def test_search_deconstruct_and_timers(tmp_path) -> None:
    db = _db(tmp_path)
    archive.add_story_record(db, "w1", "trope_skeleton", {"steps": ["【剧情1】[主角]反击"]})
    hits = archive.search_deconstruct(db, "w1", "剧情1")
    assert hits and hits[0]["category"] == "trope_skeleton"
    archive.add_story_record(db, "w1", "timer", {"name": "解毒", "chapters_remaining": 2})
    assert archive.tick_timers(db, "w1", 2)[0]["chapters_remaining"] == 1
    expired = archive.tick_timers(db, "w1", 3)[0]
    assert expired["expired"] is True
    db.close()


def test_draft_audit_flags_overspend(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", protagonist_name="杨凌")
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"inventory_ledger": {"currency": {"铜钱": 1000}}},
    )
    report = archive.audit_draft(db, "w1", "他花了1200铜钱买剑。", chapter_index=1)
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "LEDGER_ERROR"
    db.close()


def test_compile_formats_unrevealed_foreshadow(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", genre="玄幻")
    archive.add_story_record(db, "w1", "foreshadow", {
        "hidden_truth": "马东私吞银两",
        "surface_action": "马东训斥弟子",
        "protagonist_blind_spot": "主角不知情",
        "is_revealed": False,
    }, chapter_index=1)
    markdown = archive.compile_archive(db, "w1", 2, "杨凌")["compiled_archive_markdown"]
    assert "[反派表象行为：马东训斥弟子；主角认知盲区锁：主角不知情]" in markdown
    db.close()


def test_parse_audit_output_strips_fences() -> None:
    violations = archive_extraction.parse_audit_output(
        '```json\n{"violations": [{"type": "REDLINE_BREACH", "detail": "越线"}]}\n```'
    )
    assert violations == [{"type": "REDLINE_BREACH", "entity": None, "detail": "越线"}]


def test_purge_work_removes_archive_rows(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", genre="玄幻")
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(db, "w1", "杨凌", 1)
    archive.add_story_record(db, "w1", "foreshadow", {"x": 1})
    archive.set_source_meta(db, "s1", "w1", chapter_index=1)
    archive.purge_work(db, "w1")
    assert archive.get_entity(db, "w1", "杨凌") is None
    assert archive.list_story_records(db, "w1") == []
    assert archive.get_source_meta(db, "s1") == {}
    db.close()


def test_apply_output_merges_ledger_delta(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"inventory_ledger": {"currency": {"铜钱": 1000}, "items": []}},
    )
    result = archive_extraction.apply_output(db, "w1", 2, {
        "entities": [{
            "name": "杨凌",
            "ledger_delta": {"currency": {"铜钱": -400}, "items_added": ["灵米"]},
        }],
        "story_records": [{"category": "active_storyline", "payload": {"node": "采买"}}],
    })
    assert result["entities"][0]["name"] == "杨凌"
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=2)
    assert snapshot["dynamic_state"]["inventory_ledger"]["currency"]["铜钱"] == 600
    assert "灵米" in snapshot["dynamic_state"]["inventory_ledger"]["items"]
    assert archive.list_story_records(db, "w1", category="active_storyline")
    db.close()


def test_compile_archive_keeps_module_order(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", genre="玄幻", protagonist_name="杨凌")
    for category in ("power_and_laws", "map", "faction", "active_storyline", "foreshadow"):
        archive.add_story_record(db, "w1", category, {"k": category}, chapter_index=1)
    markdown = archive.compile_archive(db, "w1", 2, "杨凌")["compiled_archive_markdown"]
    headings = [line for line in markdown.splitlines() if line.startswith("### ")]
    assert headings == [
        "### 模块一：题材与元规则",
        "### 模块二：力量体系与金手指",
        "### 模块三：地图与区域规则",
        "### 模块四：出场人物简表",
        "### 模块五：主角高维面板",
        "### 模块六：派系与势力",
        "### 模块七：活跃故事线",
        "### 模块八：伏笔与认知盲区",
        "### 模块九：已完结故事线",
    ]
    db.close()


def test_lifecycle_inherited_when_omitted(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "赵昆")
    archive.write_snapshot(db, "w1", "赵昆", 1, lifecycle_status="dead")
    archive_extraction.apply_output(db, "w1", 2, {
        "entities": [{"name": "赵昆", "dynamic_state": {"current_location": "乱葬岗"}}],
    })
    assert archive.get_snapshot(db, "w1", "赵昆", at_chapter=2)["lifecycle_status"] == "dead"
    db.close()


def test_relations_merge_instead_of_replace(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(db, "w1", "杨凌", 1, cognition={
        "relations": [{"target": "赵洵"}],
    })
    archive_extraction.apply_output(db, "w1", 2, {
        "entities": [{
            "name": "杨凌",
            "cognition_and_relations": {"relations": [{"target": "马东"}]},
        }],
    })
    relations = archive.get_snapshot(db, "w1", "杨凌", at_chapter=2)["cognition"]["relations"]
    assert {row["target"] for row in relations} == {"赵洵", "马东"}
    db.close()


def test_timer_created_this_chapter_is_not_ticked(tmp_path) -> None:
    db = _db(tmp_path)
    archive_extraction.apply_output(db, "w1", 2, {
        "story_records": [{
            "category": "timer", "payload": {"name": "解毒", "chapters_remaining": 3},
        }],
    })
    assert archive.tick_timers(db, "w1", 2)[0]["chapters_remaining"] == 3
    assert archive.tick_timers(db, "w1", 3)[0]["chapters_remaining"] == 2
    db.close()


def test_reserve_source_meta_rejects_duplicate_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.reserve_source_meta(db, "s1", "w1", chapter_index=1)
    try:
        archive.reserve_source_meta(db, "s2", "w1", chapter_index=1)
    except ValueError:
        pass
    else:
        raise AssertionError("duplicate chapter_index must be rejected")
    assert archive.next_chapter_index(db, "w1") == 2
    db.close()


def test_work_profile_read_layer_roundtrip(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", read_layer="canonical")
    assert archive.get_work_profile(db, "w1")["read_layer"] == "canonical"
    with pytest.raises(ValueError, match="read_layer"):
        archive.set_work_profile(db, "w1", read_layer="bad")
    db.close()


def test_work_profile_glossary_roundtrip(tmp_path) -> None:
    db = _db(tmp_path)
    glossary = [
        {"term": "灵石", "synonyms": ["仙石", "灵玉"]},
        {"term": "境界", "synonyms": ["修为", "层次"]},
    ]
    archive.set_work_profile(db, "w1", glossary=glossary)
    assert archive.get_work_profile(db, "w1")["glossary"] == glossary
    db.close()


def test_work_profile_taxonomy_roundtrip(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1",
        resource_units=["灵石"],
        entity_types=["人物", "地点", "物品"],
        story_categories=["伏笔", "线索"],
    )
    profile = archive.get_work_profile(db, "w1")
    assert profile["entity_types"] == ["人物", "地点", "物品"]
    assert profile["story_categories"] == ["伏笔", "线索"]
    assert profile["resource_units"] == ["灵石"]
    db.close()


def test_memory_prompt_uses_work_taxonomy() -> None:
    messages = archive_extraction.build_memory_messages(
        "正文", 1,
        entity_types=["人物", "地点"],
        story_categories=["伏笔", "线索"],
    )
    prompt = messages[0]["content"]
    assert "人物|地点" in prompt
    assert "伏笔, 线索" in prompt


def test_apply_memory_output_filters_records_by_category(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_memory_output(
        db, "w1", 1,
        {"records": [
            {"category": "伏笔", "payload": {"x": 1}},
            {"category": "未知", "payload": {"x": 2}},
        ]},
        allowed_categories=["伏笔"],
    )
    assert result["records"] == 1
    assert archive.list_story_records(db, "w1", category="伏笔")
    assert not archive.list_story_records(db, "w1", category="未知")
    db.close()


def test_compile_uses_work_module_config(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", genre="玄幻",
        archive_modules=[
            {"title": "一、世界观", "kind": "meta"},
            {"title": "二、伏笔", "kind": "records", "category": "foreshadow"},
        ],
    )
    archive.add_story_record(db, "w1", "foreshadow", {
        "surface_action": "马东训斥弟子",
        "protagonist_blind_spot": "主角不知情",
        "is_revealed": False,
    }, chapter_index=1)
    markdown = archive.compile_archive(db, "w1", 2, "")["compiled_archive_markdown"]
    headings = [line for line in markdown.splitlines() if line.startswith("### ")]
    assert headings == ["### 一、世界观", "### 二、伏笔"]
    assert "反派表象行为：马东训斥弟子" in markdown
    db.close()


def test_work_profile_archive_modules_roundtrip(tmp_path) -> None:
    db = _db(tmp_path)
    modules = [{"title": "一、世界观", "kind": "meta"}]
    archive.set_work_profile(db, "w1", archive_modules=modules)
    assert archive.get_work_profile(db, "w1")["archive_modules"] == modules
    db.close()


def test_ledger_number_parses_chinese_and_digits() -> None:
    assert archive_extraction._ledger_number("600") == 600
    assert archive_extraction._ledger_number("六百铜钱") == 600
    assert archive_extraction._ledger_number("一千二百") == 1200
    assert archive_extraction._ledger_number("十五") == 15


def test_audit_uses_configured_resource_units(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石", "贡献点"],
    )
    profile = archive.get_work_profile(db, "w1")
    assert set(profile["resource_units"]) == {"灵石", "贡献点"}
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"resources": {"灵石": 2}},
    )
    report = archive.audit_draft(db, "w1", "他花了700灵石买剑。", chapter_index=1)
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "LEDGER_ERROR"
    assert "灵石" in report["violations"][0]["detail"]
    report = archive.audit_draft(db, "w1", "他花了九块灵石买丹。", chapter_index=1)
    assert report["passed"] is False
    assert "灵石" in report["violations"][0]["detail"]
    db.close()


def test_apply_memory_output_writes_memory_records(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_memory_output(db, "w1", 1, {
        "entities": [{"name": "杨凌", "type": "character", "aliases": ["凌子阳"]}],
        "facts": [{
            "entity": "杨凌", "field": "剩余铜钱", "value": "600",
            "evidence": "还剩六百铜钱",
        }],
        "state_changes": [{
            "entity": "杨凌", "kind": "resource", "field": "铜钱",
            "from": "1000", "to": "600", "evidence": "还剩六百铜钱",
        }],
        "scenes": [{
            "summary": "杨凌买灵米", "participants": ["杨凌"],
            "evidence": "他花掉四百铜钱买了灵米",
        }],
        "threads": [{
            "name": "入门", "transition": "new", "evidence": "赵洵收他为徒",
        }],
    })
    assert result["entities"] == ["杨凌"]
    entity = archive.get_entity(db, "w1", "凌子阳")
    assert entity["canonical_name"] == "杨凌"
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=1)
    assert snapshot["dynamic_state"]["铜钱"] == "600"
    assert snapshot["dynamic_state"]["inventory_ledger"]["currency"]["铜钱"] == 600
    assert archive.list_story_records(db, "w1", category="fact")
    assert archive.list_story_records(db, "w1", category="scene")
    assert archive.list_story_records(db, "w1", category="thread")
    db.close()


def test_structured_audit_checks_balance_and_evidence(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石"],
    )
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"resources": {"灵石": 10}},
    )
    text = "杨凌花了九块灵石买剑。"
    report = archive.audit_draft(
        db, "w1", text, chapter_index=1,
        changes=[{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "from": "10", "to": "1", "evidence": "花了九块灵石",
        }],
        skip_ledger_scan=True,
    )
    assert report["passed"] is True
    report = archive.audit_draft(
        db, "w1", text, chapter_index=1,
        changes=[{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "from": "10", "to": "-2", "evidence": "花了九块灵石",
        }],
        skip_ledger_scan=True,
    )
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "LEDGER_ERROR"
    report = archive.audit_draft(
        db, "w1", text, chapter_index=1,
        changes=[{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "from": "10", "to": "1", "evidence": "正文里没有这句",
        }],
        skip_ledger_scan=True,
    )
    assert any(item["type"] == "EVIDENCE_MISMATCH" for item in report["violations"])
    db.close()


def test_structured_audit_uses_direction_and_amount(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石"],
    )
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"resources": {"灵石": 10}},
    )
    report = archive.audit_draft(
        db, "w1", "杨凌耗费了十二块灵石买剑。", chapter_index=1,
        changes=[{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "direction": "decrease", "amount": 12,
            "evidence": "耗费了十二块灵石",
        }],
        skip_ledger_scan=True,
    )
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "LEDGER_ERROR"
    db.close()


def test_apply_memory_output_applies_resource_direction(tmp_path) -> None:
    db = _db(tmp_path)
    archive_extraction.apply_memory_output(db, "w1", 1, {
        "state_changes": [{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "direction": "set", "amount": 10, "evidence": "十块灵石",
        }],
    })
    archive_extraction.apply_memory_output(db, "w1", 2, {
        "state_changes": [{
            "entity": "杨凌", "kind": "resource", "field": "灵石",
            "direction": "decrease", "amount": 3, "evidence": "花了三块灵石",
        }],
    })
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=2)
    assert snapshot["dynamic_state"]["resources"]["灵石"] == 7
    assert snapshot["dynamic_state"]["inventory_ledger"]["currency"]["灵石"] == 7
    db.close()


def test_structured_audit_flags_missing_resource_change(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石"],
    )
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"resources": {"灵石": 10}},
    )
    report = archive.audit_draft(
        db, "w1", "杨凌耗费了十二块灵石买剑。", chapter_index=1,
        changes=[], skip_ledger_scan=True,
    )
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "NEEDS_REVIEW"
    db.close()


def test_structured_audit_requires_debt_change(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石"],
        allow_debt=True,
    )
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"resources": {"灵石": 10}},
    )
    change = {
        "entity": "杨凌", "kind": "resource", "field": "灵石",
        "direction": "decrease", "amount": 12,
        "evidence": "欠了两块灵石",
    }
    report = archive.audit_draft(
        db, "w1", "杨凌欠了两块灵石。", chapter_index=1,
        changes=[change], skip_ledger_scan=True,
    )
    assert report["passed"] is False
    debt = {
        "entity": "杨凌", "kind": "debt", "creditor": "赵洵",
        "direction": "increase", "amount": 2, "evidence": "欠了两块灵石",
    }
    report = archive.audit_draft(
        db, "w1", "杨凌欠了两块灵石。", chapter_index=1,
        changes=[change, debt], skip_ledger_scan=True,
    )
    assert report["passed"] is True
    db.close()


def test_structured_audit_uses_change_entity_ledger(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1", protagonist_name="杨凌", resource_units=["灵石"],
    )
    archive.upsert_entity(db, "w1", "杨凌")
    archive.upsert_entity(db, "w1", "赵洵")
    archive.write_snapshot(
        db, "w1", "杨凌", 1, dynamic_state={"resources": {"灵石": 10}},
    )
    archive.write_snapshot(
        db, "w1", "赵洵", 1, dynamic_state={"resources": {"灵石": 100}},
    )
    change = {
        "entity": "赵洵", "kind": "resource", "field": "灵石",
        "direction": "decrease", "amount": 50,
        "evidence": "赵洵花了五十块灵石",
    }
    report = archive.audit_draft(
        db, "w1", "赵洵花了五十块灵石。", chapter_index=1,
        changes=[change], skip_ledger_scan=True,
    )
    assert report["passed"] is True
    change["amount"] = 120
    report = archive.audit_draft(
        db, "w1", "赵洵花了五十块灵石。", chapter_index=1,
        changes=[change], skip_ledger_scan=True,
    )
    assert report["passed"] is False
    assert report["violations"][0]["entity"] == "赵洵"
    db.close()


def test_apply_memory_output_tracks_debts_and_items(tmp_path) -> None:
    db = _db(tmp_path)
    archive_extraction.apply_memory_output(db, "w1", 1, {
        "state_changes": [
            {"entity": "杨凌", "kind": "resource", "field": "灵石",
             "direction": "set", "amount": 10, "evidence": "十块灵石"},
            {"entity": "杨凌", "kind": "debt", "creditor": "赵洵",
             "direction": "increase", "amount": 5, "evidence": "欠赵洵五块灵石"},
            {"entity": "杨凌", "kind": "item", "item": "灵剑",
             "direction": "add", "quantity": 1, "evidence": "得到一柄灵剑"},
        ],
    })
    archive_extraction.apply_memory_output(db, "w1", 2, {
        "state_changes": [
            {"entity": "杨凌", "kind": "item", "item": "灵剑",
             "direction": "remove", "quantity": 1, "evidence": "灵剑碎了"},
        ],
    })
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=2)
    assert snapshot["dynamic_state"]["debts"]["赵洵"] == 5
    assert snapshot["dynamic_state"]["inventory"]["灵剑"] == 0
    db.close()


def test_structured_audit_flags_item_shortage(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", protagonist_name="杨凌")
    archive.upsert_entity(db, "w1", "杨凌")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"inventory": {"灵剑": 1}},
    )
    report = archive.audit_draft(
        db, "w1", "杨凌取出两柄灵剑。", chapter_index=1,
        changes=[{
            "entity": "杨凌", "kind": "item", "item": "灵剑",
            "direction": "remove", "quantity": 2,
            "evidence": "两柄灵剑",
        }],
        skip_ledger_scan=True,
    )
    assert report["passed"] is False
    assert report["violations"][0]["type"] == "ITEM_ERROR"
    db.close()


def test_compile_as_of_excludes_future_death_and_location(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1", protagonist_name="杨凌")
    archive.upsert_entity(db, "w1", "杨凌")
    archive.upsert_entity(db, "w1", "赵洵")
    archive.write_snapshot(
        db, "w1", "杨凌", 1,
        dynamic_state={"current_location": "山门"},
        cognition={"relations": [{"target": "赵洵", "surface_relation": "师徒"}]},
    )
    archive.write_snapshot(
        db, "w1", "赵洵", 5,
        lifecycle_status="dead",
        dynamic_state={"current_location": "战场"},
    )
    archive.set_source_meta(db, "s1", "w1", chapter_index=1, content_raw="第1章")
    early = archive.compile_archive(db, "w1", 1, "杨凌")["compiled_archive_markdown"]
    assert "赵洵" in early
    assert "山门" in early
    assert "战场" not in early
    late = archive.compile_archive(
        db, "w1", 5, "杨凌", allow_future=True,
    )["compiled_archive_markdown"]
    assert "赵洵" not in late
    db.close()


def test_compile_rejects_distant_future_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(db, "w1")
    archive.set_source_meta(db, "s1", "w1", chapter_index=1, content_raw="第1章")
    with pytest.raises(ValueError):
        archive.compile_archive(db, "w1", 99, "")
    result = archive.compile_archive(db, "w1", 99, "", allow_future=True)
    assert result["chapter_index"] == 99
    db.close()


def test_profile_defaults_are_shared() -> None:
    from fxi_novel.knowledge import profile_defaults

    assert archive.DEFAULT_ARCHIVE_MODULES is profile_defaults.DEFAULT_ARCHIVE_MODULES
    assert archive_extraction.DEFAULT_ENTITY_TYPES is profile_defaults.DEFAULT_ENTITY_TYPES
    assert (
        archive_extraction.DEFAULT_STORY_CATEGORIES
        is profile_defaults.DEFAULT_STORY_CATEGORIES
    )


CHAPTER_MEMORY_TEXT = (
    "杨凌走进山门。赵洵收他为徒。杨凌得到一柄灵剑。"
)


def _chapter_memory_output() -> dict:
    return {
        "chapter_index": 1,
        "scenes": [
            {
                "name": "入山",
                "causal_paragraph": (
                    "杨凌走进山门，想拜入青云山，却被守门弟子拦下盘问；"
                    "他说明来意并出示信物，守门弟子确认后放行，杨凌由此进入外门。"
                ),
                "participants": ["杨凌"],
                "evidence": "杨凌走进山门",
            },
            {
                "name": "拜师",
                "causal_paragraph": (
                    "赵洵见杨凌根骨尚可，决定收他为徒；杨凌跪下叩首，"
                    "从此获得青云山弟子身份，也承担起师门任务。"
                ),
                "participants": ["杨凌", "赵洵"],
                "evidence": "赵洵收他为徒",
            },
            {
                "name": "得剑",
                "causal_paragraph": (
                    "赵洵赐给杨凌一柄灵剑，杨凌接过灵剑后获得第一件正式法器，"
                    "但剑身有裂痕，后续需要修补。"
                ),
                "participants": ["杨凌", "赵洵"],
                "evidence": "杨凌得到一柄灵剑",
            },
        ],
        "cognition": [{
            "holder": "杨凌",
            "type": "judgment",
            "content": "赵洵收徒是真心看重自己",
            "audience": ["杨凌"],
            "evidence": "赵洵收他为徒",
        }],
        "state_deltas": [{
            "entity": "杨凌",
            "category": "item",
            "item": "灵剑",
            "direction": "add",
            "quantity": 1,
            "evidence": "杨凌得到一柄灵剑",
        }],
        "unresolved": [{
            "thread": "入门",
            "transition": "new",
            "next_condition": "完成外门任务",
            "evidence": "赵洵收他为徒",
        }],
        "snapshot": {},
    }


def _storyline_network_output() -> dict:
    sections = "\n".join(
        f"# {title}\n- 内容" for title in archive_extraction.STORYLINE_SECTIONS
    )
    exits = "\n".join(f"- {name}：内容" for name in archive_extraction.STORYLINE_EXITS)
    return {
        "network": sections + "\n# 七、功能出口快照\n" + exits,
        "assumptions": ["假设A：下一批验证"],
        "notes": "样本完整",
    }


def test_storyline_network_validation_and_versions(tmp_path) -> None:
    db = _db(tmp_path)
    first = archive_extraction.apply_storyline_network(
        db, "w1", _storyline_network_output(),
        scope_key="batch:1-3", source_chapters=[1, 2, 3],
    )
    assert first["valid"] is True
    assert first["document"]["status"] == "active"
    assert first["document"]["kind"] == "storyline_network"
    second = archive_extraction.apply_storyline_network(
        db, "w1", _storyline_network_output(),
        scope_key="batch:1-3", source_chapters=[1, 2, 3],
        round_number=2, base_scope_key="batch:1-3",
        previous_network=first["document"]["content"]["network"],
    )
    assert second["document"]["version"] == 2
    old = archive.get_document(
        db, "w1", "storyline_network", "batch:1-3", version=1,
    )
    assert old["status"] == "superseded"
    invalid = _storyline_network_output()
    invalid["network"] += "\n第3章出现"
    result = archive_extraction.apply_storyline_network(
        db, "w1", invalid, scope_key="batch:4-6", source_chapters=[4, 5, 6],
    )
    assert result["valid"] is False
    assert result["document"]["status"] == "draft"
    assert any("章节号" in issue for issue in result["issues"])
    db.close()


def _archive_update_output() -> dict:
    archive_text = "\n".join(
        f"# {title}\n- 内容" for title in archive_extraction.ARCHIVE_MODULE_TITLES
    )
    return {
        "draft": "## 第一阶段\n流转\n## 第二阶段\n增量\n## 第三阶段\n校验",
        "archive": archive_text,
    }


def test_archive_update_skips_malformed_changes(tmp_path) -> None:
    db = _db(tmp_path)
    output = _archive_update_output()
    output["changes"] = [
        {
            "entry_key": "伏笔:测试", "module": "八",
            "info_type": "history", "op": "upsert", "value": "未回收",
        },
        {"module": "五", "info_type": "dynamic", "op": "upsert", "value": "缺字段"},
    ]
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1],
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    assert result["changes_applied"]["skipped"] == 1
    assert any("已跳过" in warning for warning in result["warnings"])
    db.close()


def test_archive_update_skips_out_of_range_source_delta(tmp_path) -> None:
    db = _db(tmp_path)
    output = _archive_update_output()
    output["changes"] = [
        {"source_delta": 0, "module": "五", "info_type": "dynamic",
         "op": "upsert", "value": "越界"},
        {"entry_key": "伏笔:测试", "module": "八", "info_type": "history",
         "op": "upsert", "value": "未回收"},
    ]
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1],
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    assert result["changes_applied"]["skipped"] == 1
    assert any("越界" in warning for warning in result["warnings"])
    db.close()


def test_parse_archive_update_output_ignores_trailing_text() -> None:
    output = _archive_update_output()
    parsed = archive_extraction.parse_archive_update_output(
        json.dumps(output, ensure_ascii=False) + "\n额外说明"
    )
    assert parsed["draft"] == output["draft"]
    assert parsed["archive"] == output["archive"]


def test_archive_update_versions_and_validation(tmp_path) -> None:
    db = _db(tmp_path)
    first = archive_extraction.apply_archive_update(
        db, "w1", _archive_update_output(),
        source_chapters=[1], previous_archive="（无原档案）",
    )
    assert first["valid"] is True
    assert first["document"]["version"] == 1
    assert first["document"]["status"] == "active"
    second = archive_extraction.apply_archive_update(
        db, "w1", _archive_update_output(),
        source_chapters=[2], previous_archive=first["document"]["content"]["archive"],
    )
    assert second["document"]["version"] == 2
    old = archive.get_document(
        db, "w1", "long_term_archive", "main", version=1,
    )
    assert old["status"] == "superseded"
    invalid = _archive_update_output()
    invalid["archive"] = "# 一、题材与元规则\n- 只有一栏"
    result = archive_extraction.apply_archive_update(
        db, "w1", invalid, source_chapters=[3],
    )
    assert result["valid"] is True
    assert result["document"]["status"] == "active"
    assert any("缺少模块" in warning for warning in result["warnings"])
    db.close()


def test_canonical_entity_as_of_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_archive_changes(db, "w1", 1, [{
        "entry_key": "唐三:境界", "module": "五", "info_type": "dynamic",
        "subject": "唐三", "predicate": "境界", "value": "第一重",
    }])
    archive.apply_archive_changes(db, "w1", 2, [{
        "entry_key": "唐三:境界", "module": "五", "info_type": "dynamic",
        "subject": "唐三", "predicate": "境界", "value": "第二重",
    }])
    at_one = archive.canonical_entries_for_entity(
        db, "w1", "唐三", at_chapter=1,
    )
    at_two = archive.canonical_entries_for_entity(
        db, "w1", "唐三", at_chapter=2,
    )
    assert at_one[0]["payload"]["value"] == "第一重"
    assert at_two[0]["payload"]["value"] == "第二重"
    db.close()


def test_relation_records_include_canonical_predicates(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_archive_changes(db, "w1", 2, [{
        "entry_key": "唐昊:与唐三的父子亲近",
        "module": "五",
        "info_type": "dynamic",
        "subject": "唐昊",
        "predicate": "与唐三的父子亲近",
        "value": "亲近",
    }])
    relation = archive.list_relation_records(
        db, "w1", from_name="唐昊", to_name="唐三",
    )[0]
    assert relation["relation"] == "父子亲近"
    assert relation["value"] == "亲近"
    db.close()


def test_derived_query_records(tmp_path) -> None:
    db = _db(tmp_path)
    document = archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"scenes": [], "cognition": [], "unresolved": [], "state_deltas": []},
        markdown="memory", source_chapters=[1], status="active",
        projection_status="done",
    )
    source = {"source_document_id": document["id"]}
    archive.add_story_record(
        db, "w1", "scene",
        {"name": "一万锤", "participants": ["唐三", "唐昊"],
         "causal_paragraph": "唐昊要求唐三锻造", "evidence": "一万锤", **source},
        chapter_index=1,
    )
    archive.add_story_record(
        db, "w1", "cognition",
        {"holder": "唐三", "type": "judgment", "content": "唐昊不知道玄玉手",
         "audience": ["唐三"], "evidence": "不知道", **source},
        chapter_index=1,
    )
    archive.add_story_record(
        db, "w1", "state_delta",
        {"entity": "唐昊", "category": "relation", "field": "与唐三的父子亲近",
         "to": "亲近", "evidence": "拥抱", **source},
        chapter_index=1,
    )
    assert archive.list_scene_records(db, "w1", participant="唐三")[0]["name"] == "一万锤"
    assert archive.list_cognition_records(db, "w1", holder="唐三")[0]["content"] == "唐昊不知道玄玉手"
    relation = archive.list_relation_records(db, "w1", from_name="唐昊", to_name="唐三")[0]
    assert relation["relation"] == "父子亲近"
    assert relation["value"] == "亲近"
    db.close()


def test_apply_archive_changes_derives_subject_from_entry_key(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_archive_changes(db, "w1", 1, [{
        "entry_key": "伏笔:山羊头身份",
        "module": "八",
        "info_type": "history",
        "op": "upsert",
        "value": "未知",
    }])
    record = archive.list_story_records(db, "w1", layer="canonical")[0]
    assert record["payload"]["subject"] == "伏笔"
    assert record["payload"]["predicate"] == "山羊头身份"
    db.close()


def test_apply_archive_changes_uses_key_without_module(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_archive_changes(db, "w1", 1, [{
        "module": "五",
        "info_type": "dynamic",
        "subject": "唐三",
        "predicate": "境界",
        "value": "第一重",
    }])
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert records[0]["entry_key"] == "唐三:境界"
    db.close()


def test_dedupe_canonical_prefers_higher_priority_module(tmp_path) -> None:
    db = _db(tmp_path)
    # Legacy rows written before keys were normalized still carry the module
    # prefix, so the duplicate cleanup has to keep working on them.
    with db.transaction() as connection:
        for module in ("四", "五"):
            connection.execute(
                """
                INSERT INTO kb_story_record(
                    id, work_id, chapter_index, category, payload_json,
                    entry_key, layer, module, info_type, origin,
                    revision, status, created_at
                ) VALUES (?, 'w1', 1, 'fact', ?, ?, 'canonical', ?, 'dynamic',
                          'archive_update', 1, 'active', ?)
                """,
                (
                    uuid.uuid4().hex,
                    json.dumps(
                        {"subject": "唐三", "predicate": "位置", "value": "圣魂村"},
                        ensure_ascii=False,
                    ),
                    f"{module}:唐三:位置", module, archive._now(),
                ),
            )
    duplicates = archive.find_canonical_duplicates(db, "w1")
    assert len(duplicates) == 1
    result = archive.dedupe_canonical(db, "w1")
    assert result["archived"] == 1
    active = archive.list_story_records(
        db, "w1", layer="canonical", status="active",
    )
    assert len(active) == 1
    assert active[0]["module"] == "五"
    db.close()


def test_reconcile_exact_source_delta_key(tmp_path) -> None:
    db = _db(tmp_path)
    deltas = [{
        "entity": "唐三", "category": "goal",
        "field": "获取魂环试验玄天功", "to": "决定得到",
    }]
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"state_deltas": deltas}, status="active",
    )
    archive.apply_archive_changes(
        db, "w1", 1,
        [{"source_delta": 0, "module": "五", "info_type": "dynamic",
          "value": "决定得到"}],
        state_deltas=deltas,
    )
    result = archive.reconcile_chapter(db, "w1", 1)
    assert result["matched"] == 1
    assert result["exact_matched"] == 1
    assert archive.list_story_records(db, "w1", layer="canonical")[0]["entry_key"] == (
        "唐三:获取魂环试验玄天功"
    )
    db.close()


def test_reconcile_chapter_matches_canonical_changes(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"state_deltas": [{
            "entity": "杨凌", "category": "item",
            "item": "灵剑", "quantity": 1,
        }]},
        status="active",
    )
    archive.apply_archive_changes(db, "w1", 1, [{
        "entry_key": "五:杨凌:灵剑",
        "module": "五",
        "info_type": "dynamic",
        "subject": "杨凌",
        "predicate": "灵剑",
        "value": 1,
    }])
    result = archive.reconcile_chapter(db, "w1", 1)
    assert result["available"] is True
    assert result["total"] == 1
    assert result["matched"] == 1
    assert result["rate"] == 1.0
    db.close()


def test_reconcile_matches_relation_terms(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"state_deltas": [{
            "entity": "五哥", "category": "relation",
            "field": "五哥对杨凌的态度",
        }]},
        status="active",
    )
    archive.apply_archive_changes(db, "w1", 1, [{
        "entry_key": "四:五哥:杨凌:态度",
        "module": "四",
        "info_type": "history",
        "subject": "五哥",
        "predicate": "态度",
        "value": "敌意",
    }])
    result = archive.reconcile_chapter(db, "w1", 1)
    assert result["matched"] == 1
    db.close()


def test_reconcile_strips_goal_prefix(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"state_deltas": [{
            "entity": "唐昊", "category": "goal",
            "field": "让唐三参加觉醒仪式",
        }]},
        status="active",
    )
    archive.apply_archive_changes(db, "w1", 1, [{
        "entry_key": "五:唐昊:对唐三参加觉醒仪式的态度",
        "module": "五",
        "info_type": "dynamic",
        "subject": "唐昊",
        "predicate": "对唐三参加觉醒仪式的态度",
        "value": "同意",
    }])
    result = archive.reconcile_chapter(db, "w1", 1)
    assert result["matched"] == 1
    db.close()


def test_reconcile_chapter_reports_missing(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"state_deltas": [{
            "entity": "杨凌", "category": "item",
            "item": "灵剑", "quantity": 1,
        }]},
        status="active",
    )
    result = archive.reconcile_chapter(db, "w1", 1)
    assert result["matched"] == 0
    assert len(result["missing"]) == 1
    db.close()


def test_archive_update_applies_canonical_changes(tmp_path) -> None:
    db = _db(tmp_path)
    output = _archive_update_output()
    output["changes"] = [{
        "entry_key": "五:唐三:境界",
        "module": "五",
        "info_type": "dynamic",
        "op": "upsert",
        "subject": "唐三",
        "predicate": "境界",
        "value": "第一重",
        "evidence": "突破第一重",
    }]
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1], previous_archive="（无原档案）",
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert len(records) == 1
    assert records[0]["entry_key"] == "唐三:境界"
    assert records[0]["payload"]["value"] == "第一重"
    db.close()


def test_chapter_memory_validation_and_document(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(),
        text=CHAPTER_MEMORY_TEXT, model="test-model",
    )
    assert result["valid"] is True
    assert result["document"]["status"] == "active"
    assert result["document"]["kind"] == "chapter_memory"
    assert result["document"]["scope_key"] == "chapter:1"
    assert "认知与信息差" in result["document"]["content_markdown"]
    assert result["document"]["prompt_name"] == "chapter-memory"
    assert result["projection"]["scene"] == 3
    assert len(archive.list_story_records(db, "w1", category="scene")) == 3
    assert len(archive.list_story_records(db, "w1", category="cognition")) == 1
    assert len(archive.list_story_records(db, "w1", category="thread")) == 1
    snapshot = archive.get_snapshot(db, "w1", "杨凌", at_chapter=1)
    assert snapshot["dynamic_state"]["inventory"]["灵剑"] == 1
    archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(), text=CHAPTER_MEMORY_TEXT,
    )
    assert len(archive.list_story_records(db, "w1", category="scene")) == 3
    db.close()


def test_compile_renders_chapter_memory_module(tmp_path) -> None:
    db = _db(tmp_path)
    archive.set_work_profile(
        db, "w1",
        archive_modules=[{"title": "章节记忆", "kind": "chapter_memory"}],
    )
    archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(), text=CHAPTER_MEMORY_TEXT,
    )
    markdown = archive.compile_archive(db, "w1", 1, "")["compiled_archive_markdown"]
    assert "### 章节记忆" in markdown
    assert "山门盘问" not in markdown
    assert "入山" in markdown
    assert "判断·杨凌" in markdown
    db.close()


def test_chapter_memory_soft_accepts_partial_output(tmp_path) -> None:
    db = _db(tmp_path)
    output = _chapter_memory_output()
    output["scenes"] = output["scenes"][:1]
    output["scenes"][0]["evidence"] = "正文没有这句话"
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, output, text=CHAPTER_MEMORY_TEXT,
    )
    assert result["valid"] is True
    assert result["document"]["status"] == "active"
    assert any("scenes 数量" in warning for warning in result["warnings"])
    assert any("evidence" in warning for warning in result["warnings"])
    db.close()


def test_chapter_memory_normalizes_aliases(tmp_path) -> None:
    db = _db(tmp_path)
    output = {
        "场景": [{
            "title": "入山",
            "summary": "杨凌走进山门，被守门弟子拦下盘问，他出示信物后获准进入。",
            "参与人": ["杨凌"],
            "原文": "杨凌走进山门",
        }],
        "认知": [{
            "type": "判断",
            "人物": "杨凌",
            "受众": [],
            "原文": "赵洵收他为徒",
        }],
        "状态变化": [{
            "category": "道具",
            "entity": "杨凌",
            "item": "灵剑",
            "quantity": 1,
            "原文": "杨凌得到一柄灵剑",
        }],
        "未决": [{
            "thread": "灵剑裂痕",
            "transition": "新",
            "next_condition": "找到修补灵剑的方法",
            "原文": "杨凌得到一柄灵剑",
        }],
    }
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, output, text=CHAPTER_MEMORY_TEXT,
    )
    assert result["valid"] is True
    content = result["document"]["content"]
    assert content["cognition"][0]["type"] == "judgment"
    assert content["state_deltas"][0]["category"] == "item"
    assert content["unresolved"][0]["transition"] == "new"
    assert result["warnings"]
    db.close()


def test_chapter_memory_rejects_empty_scenes(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, {"scenes": []}, text=CHAPTER_MEMORY_TEXT,
    )
    assert result["valid"] is False
    assert result["document"]["status"] == "draft"
    assert "scenes 为空" in result["issues"]
    db.close()


def test_document_review_accept_reject_and_conflict(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"v": 1},
    )
    active = archive.review_document(
        db, "w1", "chapter_memory", "chapter:1", 1, "accept",
        base_version=0,
    )
    assert active["status"] == "active"
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"v": 2},
    )
    with pytest.raises(archive.DocumentConflictError):
        archive.review_document(
            db, "w1", "chapter_memory", "chapter:1", 2, "accept",
            base_version=0,
        )
    updated = archive.review_document(
        db, "w1", "chapter_memory", "chapter:1", 2, "accept",
        base_version=1,
    )
    assert updated["status"] == "active"
    assert archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", version=1,
    )["status"] == "superseded"
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"v": 3},
    )
    rejected = archive.review_document(
        db, "w1", "chapter_memory", "chapter:1", 3, "reject",
    )
    assert rejected["status"] == "rejected"
    db.close()


def test_rollback_supersedes_later_documents(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"v": 1}, status="active",
    )
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:3", {"v": 3}, status="active",
    )
    archive.save_document(
        db, "w1", "long_term_archive", "main", {"archive": "x"},
        status="active",
    )
    archive.save_document(
        db, "w1", "storyline_network", "batch:1-5", {"network": "y"},
        status="active",
    )
    result = archive.rollback_after_chapter(db, "w1", 2)
    assert result["superseded_documents"] >= 3
    assert archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", version=1,
    )["status"] == "active"
    assert archive.get_document(
        db, "w1", "chapter_memory", "chapter:3", version=1,
    )["status"] == "superseded"
    assert archive.get_document(
        db, "w1", "long_term_archive", "main", version=1,
    )["status"] == "superseded"
    db.close()


def test_projection_status_and_reproject(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(), text=CHAPTER_MEMORY_TEXT,
    )
    assert result["document"]["projection_status"] == "done"
    with db.transaction() as connection:
        connection.execute(
            "DELETE FROM kb_story_record WHERE work_id='w1' AND category='scene'"
        )
    assert archive.list_story_records(db, "w1", category="scene") == []
    reprojected = archive.reproject_document(
        db, "w1", "chapter_memory", "chapter:1", 1,
    )
    assert reprojected["projection"]["scene"] == 3
    assert len(archive.list_story_records(db, "w1", category="scene")) == 3
    assert reprojected["document"]["projection_status"] == "done"
    db.close()


def test_rollback_keeps_artifacts_before_edited_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "long_term_archive", "main", {"archive": "x"},
        status="active", source_chapters=[1],
    )
    archive.save_document(
        db, "w1", "storyline_network", "batch:1-1", {"network": "y"},
        status="active", source_chapters=[1],
    )
    archive.rollback_after_chapter(db, "w1", 2)
    assert archive.get_document(
        db, "w1", "long_term_archive", "main", version=1,
    )["status"] == "active"
    assert archive.get_document(
        db, "w1", "storyline_network", "batch:1-1", version=1,
    )["status"] == "active"
    db.close()


def test_document_fts_search_and_status_filter(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"text": "杨凌得到一柄灵剑"},
        markdown="杨凌得到一柄灵剑，剑身有裂痕。",
        status="active", source_chapters=[1],
    )
    archive.save_document(
        db, "w1", "long_term_archive", "main",
        {"text": "赵洵收杨凌为徒"},
        markdown="赵洵收杨凌为徒。",
        status="draft", source_chapters=[1],
    )
    hits = archive.search_documents(db, "w1", "灵剑")
    assert len(hits) == 1
    assert hits[0]["kind"] == "chapter_memory"
    assert archive.search_documents(db, "w1", "赵洵") == []
    drafts = archive.list_documents(db, "w1", status="draft")
    assert len(drafts) == 1
    assert drafts[0]["kind"] == "long_term_archive"
    archive.purge_work(db, "w1")
    assert archive.search_documents(db, "w1", "灵剑") == []
    db.close()


def test_drop_legacy_chapter_records_keeps_artifact_projection(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"scenes": []},
        status="active", projection_status="done",
    )
    archive.add_story_record(
        db, "w1", "scene", {"summary": "旧场景"}, chapter_index=1,
    )
    archive.add_story_record(
        db, "w1", "scene",
        {"name": "新场景", "causal_paragraph": "新因果", "source_document_id": "doc"},
        chapter_index=1,
    )
    archive.add_story_record(
        db, "w1", "fact", {"entity": "唐三", "field": "年龄", "value": "六岁"},
        chapter_index=1,
    )
    result = archive.drop_legacy_chapter_records(db, "w1")
    assert result["removed"] == 1
    scenes = archive.list_story_records(db, "w1", category="scene")
    assert len(scenes) == 1
    assert scenes[0]["payload"]["name"] == "新场景"
    assert len(archive.list_story_records(db, "w1", category="fact")) == 1
    db.close()


def test_drop_legacy_skips_failed_projection(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"scenes": []},
        status="active", projection_status="failed",
    )
    archive.add_story_record(
        db, "w1", "scene", {"summary": "旧场景"}, chapter_index=1,
    )
    result = archive.drop_legacy_chapter_records(db, "w1")
    assert result["removed"] == 0
    assert len(archive.list_story_records(db, "w1", category="scene")) == 1
    db.close()


def test_dedupe_prefers_artifact_projection(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "chapter_memory", "chapter:1", {"scenes": []},
        status="active", projection_status="done",
    )
    old = {"name": "场景", "causal_paragraph": "同一段"}
    new = {**old, "source_document_id": "doc"}
    with db.transaction() as connection:
        for record_id, payload in (("old", old), ("new", new)):
            connection.execute(
                """
                INSERT INTO kb_story_record(
                    id, work_id, chapter_index, category, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (record_id, "w1", 1, "scene",
                 json.dumps(payload, ensure_ascii=False), record_id),
            )
    result = archive.dedupe_story_records(db, "w1")
    assert result["removed"] == 1
    records = archive.list_story_records(db, "w1", category="scene")
    assert records[0]["payload"].get("source_document_id") == "doc"
    db.close()


def test_apply_archive_changes_upsert_archive_delete(tmp_path) -> None:
    db = _db(tmp_path)
    change = {
        "entry_key": "character:唐三:境界",
        "module": "五",
        "info_type": "dynamic",
        "op": "upsert",
        "subject": "唐三",
        "predicate": "境界",
        "value": "第一重",
        "evidence": "突破第一重",
    }
    first = archive.apply_archive_changes(db, "w1", 1, [change])
    assert first["applied"] == 1
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert len(records) == 1
    assert records[0]["payload"]["value"] == "第一重"

    archive.apply_archive_changes(
        db, "w1", 2, [{**change, "value": "第二重"}],
    )
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert len(records) == 1
    assert records[0]["payload"]["value"] == "第二重"

    archive.apply_archive_changes(
        db, "w1", 3, [{**change, "op": "archive"}],
    )
    with db.connection() as connection:
        row = connection.execute(
            "SELECT status, revision FROM kb_story_record WHERE layer='canonical'"
        ).fetchone()
    assert row["status"] == "archived"
    assert row["revision"] == 3

    archive.apply_archive_changes(
        db, "w1", 4, [{**change, "op": "delete"}],
    )
    assert archive.list_story_records(db, "w1", layer="canonical") == []
    changes = archive.list_archive_changes(db, "w1")
    assert [item["op"] for item in changes] == [
        "upsert", "upsert", "archive", "delete",
    ]
    assert changes[1]["before"]["value"] == "第一重"
    assert changes[1]["after"]["value"] == "第二重"
    db.close()


def test_apply_archive_changes_rejects_stale_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    change = {
        "entry_key": "character:唐三:境界", "module": "五",
        "info_type": "dynamic", "subject": "唐三",
        "predicate": "境界", "value": "第二重",
    }
    archive.apply_archive_changes(db, "w1", 2, [change])
    with pytest.raises(ValueError, match="stale change"):
        archive.apply_archive_changes(db, "w1", 1, [change])
    db.close()


def test_story_records_dedupe_same_payload(tmp_path) -> None:
    db = _db(tmp_path)
    payload = {"entity": "唐三", "field": "年龄", "value": "六岁"}
    first = archive.add_story_record(db, "w1", "fact", payload, chapter_index=1)
    second = archive.add_story_record(db, "w1", "fact", payload, chapter_index=1)
    assert second["deduped"] is True
    assert second["id"] == first["id"]
    assert len(archive.list_story_records(db, "w1", category="fact")) == 1
    archive.add_story_record(db, "w1", "fact", payload, chapter_index=2)
    assert len(archive.list_story_records(db, "w1", category="fact")) == 2
    db.close()


def test_document_versions_and_active_supersede(tmp_path) -> None:
    db = _db(tmp_path)
    first = archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"scenes": [{"name": "入门"}]},
        markdown="- 入门", source_chapters=[1],
    )
    assert first["version"] == 1
    second = archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"scenes": [{"name": "入门", "revised": True}]},
        status="active", source_chapters=[1],
    )
    third = archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        {"scenes": [{"name": "入门", "revised": 2}]},
        status="active", source_chapters=[1],
    )
    assert second["version"] == 2
    assert third["version"] == 3
    active = archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", status="active",
    )
    assert active["version"] == 3
    old = archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", version=1,
    )
    assert old["content"]["scenes"][0]["name"] == "入门"
    visible = archive.list_documents(db, "w1", kind="chapter_memory")
    assert [item["version"] for item in visible] == [3]
    all_versions = archive.list_documents(
        db, "w1", kind="chapter_memory", include_superseded=True,
    )
    assert len(all_versions) == 3
    archive.purge_work(db, "w1")
    assert archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", version=1,
    ) is None
    db.close()


def test_story_record_scope_indexes_exist(tmp_path) -> None:
    db = _db(tmp_path)
    with db.connection() as connection:
        indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(kb_story_record)")
        }
    assert "ix_kb_story_record_work_chapter" in indexes
    assert "ix_kb_story_record_scope" in indexes
    db.close()


def test_work_type_registry_and_custom_profile(tmp_path) -> None:
    db = _db(tmp_path)
    types = {row["work_type"] for row in archive.list_work_types(db)}
    assert {"writing", "deconstruct"} <= types
    archive.register_work_type(db, "fanfic", label="同人", description="同人创作")
    profile = archive.set_work_profile(db, "w1", work_type="fanfic")
    assert profile["work_type"] == "fanfic"
    with pytest.raises(ValueError):
        archive.set_work_profile(db, "w2", work_type="unknown")
    db.close()


def test_normalize_entry_key_strips_module_prefix() -> None:
    assert archive.normalize_entry_key("七:唐三:境界") == "唐三:境界"
    assert archive.normalize_entry_key("模块五、唐三：境界", "五") == "唐三:境界"
    assert archive.normalize_entry_key("唐三：境界") == "唐三:境界"
    assert archive.normalize_entry_key("唐三:修炼:当前节点") == "唐三:修炼:当前节点"
    assert archive.normalize_entry_key("唐三:境界", "五") == "唐三:境界"
    assert archive.split_entry_key("六:势力:武魂殿") == ("势力", "武魂殿")
    assert archive.split_entry_key("唐三修炼线") == ("唐三修炼线", "")


def test_apply_archive_changes_merges_module_prefixed_key(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_archive_changes(db, "w1", 1, [
        {"module": "七", "entry_key": "唐三:修炼线", "value": "第一重"},
    ])
    archive.apply_archive_changes(db, "w1", 2, [
        {"module": "七", "entry_key": "七:唐三:修炼线", "value": "第二重"},
    ])
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert len(records) == 1
    assert records[0]["entry_key"] == "唐三:修炼线"
    assert records[0]["payload"]["value"] == "第二重"
    assert archive.find_canonical_duplicates(db, "w1") == []
    db.close()


def test_apply_archive_changes_rejects_key_without_predicate(tmp_path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError):
        archive.apply_archive_changes(db, "w1", 1, [
            {"module": "七", "entry_key": "唐三修炼线", "value": "第一重"},
        ])
    db.close()


def test_filter_archive_update_changes_normalizes_entry_key() -> None:
    valid, warnings = archive_extraction.filter_archive_update_changes([
        {"module": "七", "entry_key": "七:故事线:主线", "value": "推进"},
        {"module": "七", "entry_key": "无字段条目", "value": "丢弃"},
        {"module": "五", "subject": "唐三", "predicate": "境界", "value": "一环"},
    ])
    assert [item["entry_key"] for item in valid] == ["故事线:主线", "唐三:境界"]
    assert any("模块前缀" in warning for warning in warnings)
    assert any("主体:字段" in warning for warning in warnings)


def test_run_with_concurrency_keeps_input_order() -> None:
    async def worker(item: int) -> int:
        await asyncio.sleep(0.01 * (3 - item))
        return item * 10

    results = asyncio.run(archive_extraction.run_with_concurrency(
        [1, 2, 3], worker, concurrency=3,
    ))
    assert [item["output"] for item in results] == [10, 20, 30]
    assert all(item["error"] is None for item in results)


def test_run_with_concurrency_caps_in_flight_work() -> None:
    state = {"active": 0, "peak": 0}

    async def worker(item: int) -> int:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.01)
        state["active"] -= 1
        return item

    results = asyncio.run(archive_extraction.run_with_concurrency(
        list(range(6)), worker, concurrency=2,
    ))
    assert len(results) == 6
    assert state["peak"] <= 2


def test_run_with_concurrency_retries_transient_failures() -> None:
    calls = {"count": 0}
    slept: list[float] = []

    async def worker(item: str) -> str:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectError("connection reset")
        return "ok"

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    results = asyncio.run(archive_extraction.run_with_concurrency(
        ["chapter"], worker, concurrency=1, retries=2,
        retry_backoff=0.5, sleep=fake_sleep,
    ))
    assert results[0]["error"] is None
    assert results[0]["output"] == "ok"
    assert results[0]["attempts"] == 2
    assert slept == [0.5]


def test_run_with_concurrency_isolates_failures() -> None:
    async def worker(item: str) -> str:
        if item == "bad":
            raise ValueError("模型返回非法 JSON")
        return item

    results = asyncio.run(archive_extraction.run_with_concurrency(
        ["ok1", "bad", "ok2"], worker, concurrency=2, retries=2,
    ))
    assert [item["output"] for item in results] == ["ok1", None, "ok2"]
    assert "ValueError" in results[1]["error"]
    assert results[1]["attempts"] == 1


class _StubResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _StubClient:
    """Stand-in for httpx.AsyncClient that records the request body."""

    last_request: dict = {}

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def post(self, url, *, headers=None, json=None):
        type(self).last_request = dict(json or {})
        content = _STUB_CONTENT["chapter_memory"]
        return _StubResponse({
            "choices": [{"message": {"content": content}}],
            "usage": {
                "prompt_tokens": 2500,
                "completion_tokens": 1800,
                "total_tokens": 4300,
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
        })


_STUB_CONTENT = {"chapter_memory": "{}"}


def test_llm_request_options_disables_reasoning_budget_conflict() -> None:
    assert archive_extraction.llm_request_options(
        reasoning_effort="none", max_tokens=6000,
    ) == {"reasoning_effort": "none", "max_tokens": 6000}
    # max_tokens is dropped while reasoning runs: it would be spent on hidden tokens.
    assert archive_extraction.llm_request_options(
        reasoning_effort="low", max_tokens=6000,
    ) == {"reasoning_effort": "low"}
    assert archive_extraction.llm_request_options() == {}
    with pytest.raises(ValueError):
        archive_extraction.llm_request_options(reasoning_effort="max")


def test_chapter_memory_request_sends_options_and_records_usage(
    tmp_path, monkeypatch,
) -> None:
    _STUB_CONTENT["chapter_memory"] = json.dumps(
        _chapter_memory_output(), ensure_ascii=False,
    )
    monkeypatch.setattr(
        archive_extraction.httpx, "AsyncClient", _StubClient,
    )
    usage: dict = {}
    output = asyncio.run(
        archive_extraction.extract_chapter_memory_with_openai(
            CHAPTER_MEMORY_TEXT, 1,
            base_url="http://llm.invalid", api_key="k", model="m",
            reasoning_effort="none", max_tokens=6000, usage=usage,
        ),
    )
    assert output["scenes"]
    sent = _StubClient.last_request
    assert sent["reasoning_effort"] == "none"
    assert sent["max_tokens"] == 6000
    assert usage == {
        "prompt_tokens": 2500, "completion_tokens": 1800,
        "total_tokens": 4300, "reasoning_tokens": 0,
    }


def test_documents_persist_usage(tmp_path) -> None:
    db = _db(tmp_path)
    usage = {"prompt_tokens": 10, "completion_tokens": 20, "seconds": 1.5}
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(),
        text=CHAPTER_MEMORY_TEXT, usage=usage,
    )
    assert result["document"]["usage"] == usage
    fetched = archive.get_document(
        db, "w1", "chapter_memory", "chapter:1", status="active",
    )
    assert fetched["usage"] == usage
    db.close()


def test_archive_update_accepts_changes_without_archive_markdown(tmp_path) -> None:
    db = _db(tmp_path)
    output = {
        "draft": "【更新判定草稿】第一阶段……第二阶段……第三阶段……",
        "changes": [{
            "entry_key": "唐三:境界", "module": "五", "info_type": "dynamic",
            "op": "upsert", "subject": "唐三", "predicate": "境界",
            "value": "第一重", "evidence": "突破第一重",
        }],
    }
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1],
        previous_archive="（无原档案）",
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    assert any("archive 为空" in warning for warning in result["warnings"])
    assert result["document"]["content_markdown"] == "（无原档案）"
    db.close()


def test_archive_update_rejects_output_without_draft_and_changes() -> None:
    with pytest.raises(ValueError):
        archive_extraction.parse_archive_update_output(
            '{"draft": "", "archive": "", "changes": []}'
        )


def test_apply_state_deltas_writes_canonical_without_model(tmp_path) -> None:
    db = _db(tmp_path)
    deltas = [
        {"entity": "唐三", "category": "character", "field": "境界",
         "direction": "set", "to": "一环", "evidence": "突破第一重"},
        {"entity": "唐三", "category": "item", "item": "灵剑",
         "direction": "add", "quantity": 1, "evidence": "得到灵剑"},
        {"entity": "小舞", "category": "debt", "creditor": "唐三",
         "direction": "increase", "amount": 3, "evidence": "欠三枚金币"},
        {"category": "character", "field": "无主体", "to": "x"},
    ]
    result = archive.apply_state_deltas(db, "w1", 1, deltas)
    assert result["changes"] == 3
    assert result["applied"] == 3
    assert result["skipped"] == 1
    records = archive.list_story_records(db, "w1", layer="canonical")
    keys = {record["entry_key"]: record for record in records}
    assert keys["唐三:境界"]["payload"]["value"] == "一环"
    assert keys["唐三:灵剑"]["payload"]["value"] == "add 1 灵剑"
    assert keys["小舞:欠唐三"]["payload"]["value"] == "increase 3"
    # Re-applying the same chapter is an upsert, not a duplicate row.
    archive.apply_state_deltas(db, "w1", 1, deltas)
    assert len(archive.list_story_records(db, "w1", layer="canonical")) == 3
    assert archive.find_canonical_duplicates(db, "w1") == []
    db.close()


def test_chapter_memory_can_write_state_straight_to_canonical(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(),
        text=CHAPTER_MEMORY_TEXT, state_to_canonical=True,
    )
    assert result["valid"] is True
    assert result["canonical_state"]["applied"] >= 1
    canonical = archive.list_story_records(db, "w1", layer="canonical")
    assert any(record["entry_key"] == "杨凌:灵剑" for record in canonical)
    db.close()


def test_archive_update_can_skip_state_changes(tmp_path) -> None:
    db = _db(tmp_path)
    archive_extraction.apply_chapter_memory_output(
        db, "w1", 1, _chapter_memory_output(), text=CHAPTER_MEMORY_TEXT,
    )
    output = _archive_update_output()
    output["changes"] = [
        {"source_delta": 0, "op": "upsert", "value": "已由代码写入"},
        {"entry_key": "杨凌:师门", "module": "六", "info_type": "history",
         "op": "upsert", "subject": "杨凌", "predicate": "师门",
         "value": "青云山", "evidence": "赵洵收他为徒"},
    ]
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1], previous_archive="（无原档案）",
        skip_state_changes=True,
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    assert any("状态 changes 已由代码写入" in warning for warning in result["warnings"])
    keys = {
        record["entry_key"]
        for record in archive.list_story_records(db, "w1", layer="canonical")
    }
    assert "杨凌:师门" in keys
    assert not any(key.startswith("杨凌:灵剑") for key in keys)
    db.close()



def test_state_delta_value_keeps_qualitative_changes() -> None:
    assert archive.state_delta_value({
        "entity": "唐三", "field": "身体结实程度", "direction": "increase",
    }) == "增加"
    assert archive.state_delta_value({
        "entity": "唐三", "field": "内力消耗", "direction": "decrease",
    }) == "减少"
    assert archive.state_delta_value({
        "entity": "唐三", "field": "境界", "to": "一环",
    }) == "一环"
    assert archive.state_delta_value({"entity": "唐三"}) is None


def test_apply_state_deltas_keeps_direction_only_deltas(tmp_path) -> None:
    db = _db(tmp_path)
    result = archive.apply_state_deltas(db, "w1", 3, [
        {"entity": "唐三", "category": "character", "field": "身体结实程度",
         "direction": "increase", "evidence": "他的身体变得结实了几分"},
    ])
    assert result["skipped"] == 0
    record = archive.list_story_records(db, "w1", layer="canonical")[0]
    assert record["entry_key"] == "唐三:身体结实程度"
    assert record["payload"]["value"] == "增加"
    assert record["payload"]["evidence"] == "他的身体变得结实了几分"
    db.close()


def test_archive_narrative_prompt_is_used_and_applied(tmp_path, monkeypatch) -> None:
    _STUB_CONTENT["chapter_memory"] = json.dumps({
        "changes": [{
            "module": "六", "info_type": "history", "op": "upsert",
            "subject": "唐门", "predicate": "用毒规矩",
            "value": "内门弟子很少用毒", "evidence": "内门嫡传弟子的暗器很少用毒",
        }],
    }, ensure_ascii=False)
    monkeypatch.setattr(archive_extraction.httpx, "AsyncClient", _StubClient)
    usage: dict = {}
    output = asyncio.run(
        archive_extraction.extract_archive_update_with_openai(
            "（无原档案）", [{"chapter_index": 1, "text": "正文"}],
            work_title="斗罗大陆", base_url="http://llm.invalid",
            api_key="k", model="m", reasoning_effort="none",
            usage=usage, prompt_name="archive-narrative",
        ),
    )
    system_prompt = _StubClient.last_request["messages"][0]["content"]
    assert "叙事整理器" in system_prompt
    assert output["changes"][0]["subject"] == "唐门"

    db = _db(tmp_path)
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1], previous_archive="（无原档案）",
        skip_state_changes=True,
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    records = archive.list_story_records(db, "w1", layer="canonical")
    assert records[0]["entry_key"] == "唐门:用毒规矩"
    db.close()


def test_narrative_mode_skips_state_like_changes(tmp_path) -> None:
    db = _db(tmp_path)
    output = {"changes": [
        {"module": "二", "info_type": "rule", "subject": "玄天功",
         "predicate": "功法总纲", "value": "共九重", "evidence": "玄天功一共九重"},
        {"module": "五", "info_type": "dynamic", "subject": "唐三",
         "predicate": "心理状态", "value": "平静", "evidence": "他平静了下来"},
        {"module": "五", "info_type": "dynamic", "subject": "唐三",
         "predicate": "境界", "value": "第一重", "evidence": "第一重"},
        {"entry_key": "唐三:当前目标", "module": "五", "info_type": "dynamic",
         "value": "再现唐门辉煌", "evidence": "再现唐门辉煌"},
    ]}
    result = archive_extraction.apply_archive_update(
        db, "w1", output, source_chapters=[1], previous_archive="（无原档案）",
        prompt_name="archive-narrative", skip_state_changes=True,
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 1
    assert result["changes_applied"]["skipped"] == 3
    keys = [
        record["entry_key"]
        for record in archive.list_story_records(db, "w1", layer="canonical")
    ]
    assert keys == ["玄天功:功法总纲"]
    assert any("属于状态条目" in warning for warning in result["warnings"])
    db.close()


def test_apply_archive_narrative_batch_groups_by_chapter(tmp_path) -> None:
    db = _db(tmp_path)
    output = {"changes": [
        {"chapter_index": 1, "module": "二", "info_type": "rule",
         "subject": "玄天功", "predicate": "功法总纲", "value": "共九重",
         "evidence": "玄天功一共九重"},
        {"chapter_index": 2, "module": "三", "info_type": "history",
         "subject": "圣魂村", "predicate": "地名来历", "value": "百年前出过魂圣",
         "evidence": "传说百年前"},
        {"chapter_index": 9, "module": "三", "info_type": "history",
         "subject": "越界", "predicate": "不在本批", "value": "x",
         "evidence": "x"},
    ]}
    result = archive_extraction.apply_archive_narrative_batch(
        db, "w1", output, source_chapters=[1, 2],
        previous_archive="（无原档案）",
    )
    assert result["valid"] is True
    assert result["changes_applied"]["applied"] == 2
    assert result["changes_applied"]["skipped"] == 1
    assert sorted(result["applied_by_chapter"]) == [1, 2]
    assert any("不在本批范围内" in warning for warning in result["warnings"])
    records = {
        record["entry_key"]: record["chapter_index"]
        for record in archive.list_story_records(db, "w1", layer="canonical")
    }
    assert records == {"玄天功:功法总纲": 1, "圣魂村:地名来历": 2}
    db.close()


UNIFIED_OUTPUT = {
    "scenes": [{
        "name": "拜师玉小刚", "who": ["唐三", "玉小刚"],
        "cause": "玉小刚道破双生武魂", "proc": "分析特征并折服唐三",
        "out": "唐三磕头拜师", "tag": "bonding", "ev": "磕了三个头",
    }],
    "new_aliases": [{"canonical": "玉小刚", "alias": "大师"}],
    "deltas": [
        {"ns": "char", "sub": "唐三", "key": "identity", "op": "add",
         "val": "唐门外门弟子", "ev": "唐门外门"},
        {"ns": "char", "sub": "唐三", "key": "identity", "op": "add",
         "val": "玉小刚亲传弟子", "ev": "亲传弟子"},
        {"ns": "char", "sub": "唐三", "key": "location", "op": "set",
         "val": "诺丁学院", "ev": "诺丁学院"},
        {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
         "val": "第一层圆满", "ev": "第一层圆满"},
        {"ns": "thread", "sub": "全局", "key": "双生武魂秘密", "op": "progressing",
         "val": "status:progressing;who:唐三,玉小刚;summary:玉小刚知情并保密"},
        {"ns": "rule", "sub": "世界", "key": "武魂理论", "op": "set",
         "val": "玉小刚提出的基础理论体系", "ev": "武魂十大核心竞争力"},
        {"ns": "rel", "sub": "唐三", "key": "陌生人", "op": "set",
         "val": "surface:师徒;attitude:敬重", "ev": "陌生人不该出现"},
        {"ns": "bad_ns", "sub": "x", "key": "y", "op": "set", "val": "z"},
    ],
}


def test_unified_apply_scalar_and_collection_slots(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "唐三")
    archive.upsert_entity(db, "w1", "玉小刚", aliases=[])
    first = archive_extraction.apply_unified_output(
        db, "w1", 1, UNIFIED_OUTPUT,
        text="唐三磕了三个头，玉小刚收他为徒。",
    )
    assert first["valid"] is True
    assert first["scenes"] == 1
    assert first["aliases"] == 1
    # rel to a non-entity is dropped, the bad ns row is dropped
    assert first["skipped_rel"] == 1
    assert any("不在实体表内" in warning for warning in first["warnings"])
    assert any("ns='bad_ns'" in warning for warning in first["warnings"])

    records = {
        record["entry_key"]: record
        for record in archive.list_story_records(db, "w1", layer="canonical")
    }
    identity = records["char:唐三:identity"]["payload"]
    assert identity["members"] == ["唐门外门弟子", "玉小刚亲传弟子"]
    assert records["char:唐三:location"]["payload"]["value"] == "诺丁学院"
    assert records["ability:唐三:玄天功"]["payload"]["value"] == "第一层圆满"
    assert records["thread:全局:双生武魂秘密"]["payload"]["status"] == "progressing"
    assert records["rule:世界:武魂理论"]["payload"]["ns"] == "rule"

    # A later chapter adding an identity must not erase the earlier ones.
    second = archive_extraction.apply_unified_output(
        db, "w1", 2,
        {"scenes": UNIFIED_OUTPUT["scenes"], "new_aliases": [], "deltas": [
            {"ns": "char", "sub": "唐三", "key": "identity", "op": "add",
             "val": "诺丁学院工读生", "ev": "工读生"},
            {"ns": "char", "sub": "唐三", "key": "identity", "op": "remove",
             "val": "唐门外门弟子", "ev": "不再是唐门弟子"},
            {"ns": "char", "sub": "唐三", "key": "location", "op": "set",
             "val": "史莱克学院", "ev": "史莱克学院"},
        ]},
        text="唐三成为工读生，前往史莱克学院。",
    )
    assert second["valid"] is True
    records = {
        record["entry_key"]: record
        for record in archive.list_story_records(db, "w1", layer="canonical")
    }
    identity = records["char:唐三:identity"]["payload"]
    # The pinned root survives a remove request; the stage identity joins it.
    assert identity["members"] == [
        "唐门外门弟子", "玉小刚亲传弟子", "诺丁学院工读生",
    ]
    assert records["char:唐三:location"]["payload"]["value"] == "史莱克学院"
    db.close()


def test_build_unified_registry_is_bounded(tmp_path) -> None:
    db = _db(tmp_path)
    for index in range(60):
        archive.upsert_entity(db, "w1", f"角色{index}", aliases=[f"别名{index}"])
    for index in range(30):
        archive.apply_canonical_rows(db, "w1", 1, [{
            "entry_key": f"ability:唐三:技能{index}",
            "subject": "唐三", "predicate": f"技能{index}",
            "payload": {"subject": "唐三", "predicate": f"技能{index}", "value": "x"},
            "_unified": {"ns": "ability", "op": "set", "val": "x"},
        }])
    registry = archive_extraction.build_unified_registry(
        db, "w1", protagonist="唐三", max_entities=10, max_abilities=5,
    )
    assert len(registry["entities"]) == 10
    assert len(registry["abilities"]["唐三"]) == 5
    assert registry["protagonist"] == "唐三"
    db.close()


def test_unified_row_validation_rejects_bad_rows() -> None:
    rows, warnings = archive_extraction.normalize_unified_rows({"deltas": [
        {"ns": "char", "sub": "唐三", "key": "identity", "op": "add", "val": "a"},
        {"ns": "char", "sub": "唐三", "key": "心情", "op": "set", "val": "好"},
        {"ns": "char", "sub": "", "key": "location", "op": "set", "val": "x"},
        {"ns": "thread", "sub": "全局", "key": "线索", "op": "resolved", "val": "status:resolved"},
        {"ns": "thread", "sub": "全局", "key": "线索2", "op": "set", "val": "x"},
    ]})
    assert len(rows) == 2
    assert len(warnings) == 3


def test_resolve_canonical_key_merges_drift_but_not_ordinals() -> None:
    existing = ["双生武魂秘密", "第一魂环", "玄天功"]
    # same thing, different phrasing
    key, merged = archive.resolve_canonical_key("thread", "隐藏昊天锤的双生武魂秘密", existing)
    assert merged is True and key == "双生武魂秘密"
    # ordinal words must never merge
    key, merged = archive.resolve_canonical_key("thread", "第二魂环", ["第一魂环"])
    assert merged is False and key == "第二魂环"
    # char slots and rel targets are never fuzzy-merged
    assert archive.resolve_canonical_key("char", "identiy", ["identity"])[1] is False
    assert archive.resolve_canonical_key("rel", "唐昊", ["唐三"])[1] is False
    # alias map wins outright
    key, merged = archive.resolve_canonical_key(
        "ability", "大师的武魂理论", ["武魂理论"], alias_map={"大师的武魂理论": "武魂理论"},
    )
    assert merged is True and key == "武魂理论"


def test_unified_reuses_thread_names_across_chapters(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "唐三")
    first = archive_extraction.apply_unified_output(db, "w1", 1, {
        "scenes": [{"name": "觉醒", "who": ["唐三"], "cause": "仪式",
                    "proc": "觉醒武魂", "out": "得知双生武魂", "ev": "觉醒"}],
        "new_aliases": [],
        "deltas": [{"ns": "thread", "sub": "全局", "key": "双生武魂秘密",
                    "op": "open", "val": "status:open;who:唐三;summary:两个武魂"}],
    }, text="唐三觉醒双生武魂。")
    assert first["valid"] is True
    second = archive_extraction.apply_unified_output(db, "w1", 2, {
        "scenes": [{"name": "隐瞒", "who": ["唐三"], "cause": "父亲叮嘱",
                    "proc": "决定隐瞒", "out": "对外只说一个武魂", "ev": "隐瞒"}],
        "new_aliases": [],
        "deltas": [{"ns": "thread", "sub": "全局", "key": "双生武魂的秘密",
                    "op": "open", "val": "status:progressing;who:唐三;summary:继续隐瞒"}],
    }, text="唐昊叮嘱唐三隐瞒双生武魂。")
    assert second["merged_keys"], "thread name should be aligned to the existing key"
    rows = archive.list_story_records(db, "w1", category="thread", layer="evidence")
    names = {row["payload"].get("thread") for row in rows}
    assert names == {"双生武魂秘密"}
    assert any(row["payload"].get("transition") == "progressing" for row in rows)
    db.close()


def test_registry_orders_by_recency_and_drops_resolved(tmp_path) -> None:
    db = _db(tmp_path)
    archive.apply_canonical_rows(db, "w1", 1, [{
        "entry_key": "thread:全局:旧线索", "subject": "全局", "predicate": "旧线索",
        "payload": {"subject": "全局", "predicate": "旧线索", "value": "x", "status": "resolved"},
        "_unified": {"ns": "thread", "op": "resolved", "val": "status:resolved"},
    }])
    archive.apply_canonical_rows(db, "w1", 5, [{
        "entry_key": "thread:全局:新线索", "subject": "全局", "predicate": "新线索",
        "payload": {"subject": "全局", "predicate": "新线索", "value": "y", "status": "progressing"},
        "_unified": {"ns": "thread", "op": "progressing", "val": "status:progressing"},
    }])
    registry = archive_extraction.build_unified_registry(db, "w1")
    assert registry["open_threads"] == ["新线索"]
    db.close()


def test_relation_query_sees_unified_ns_rel_rows(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "唐三")
    archive.upsert_entity(db, "w1", "玉小刚")
    archive_extraction.apply_unified_output(db, "w1", 20, {
        "scenes": [{"name": "拜师", "who": ["唐三", "玉小刚"], "cause": "c",
                    "proc": "p", "out": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "rel", "sub": "唐三", "key": "玉小刚", "op": "set",
                    "val": "surface:师徒;attitude:敬重信赖;since:第20章收徒"}],
    }, text="唐三拜玉小刚为师。")
    items = archive.list_relation_records(db, "w1")
    assert any(
        item["from"] == "唐三" and item["to"] == "玉小刚" and item["relation"] == "师徒"
        for item in items
    ), items
    db.close()


def test_member_split_keeps_parenthetical_groups() -> None:
    assert archive._split_members("七舍舍长（自任、兼老大）、一年级工读生") == [
        "七舍舍长（自任、兼老大）", "一年级工读生",
    ]
    assert archive._split_members("唐门外门弟子,唐昊之子") == ["唐门外门弟子", "唐昊之子"]



def test_repair_json_text_handles_fences_and_trailing_commas() -> None:
    raw = '```json\n{"scenes": [1, 2,], "deltas": [],}\n```'
    assert json.loads(archive_extraction.repair_json_text(raw)) == {
        "scenes": [1, 2], "deltas": [],
    }
    noisy = '好的，结果如下：{"scenes": [{"name": "x"}], "deltas": []} 以上。'
    assert archive_extraction.parse_unified_output(noisy)["scenes"] == [{"name": "x"}]


def test_parse_unified_output_raises_retryable_on_garbage() -> None:
    with pytest.raises(archive_extraction.ExtractionRetryable):
        archive_extraction.parse_unified_output("{\"scenes\": [")
    with pytest.raises(archive_extraction.ExtractionRetryable):
        archive_extraction.parse_unified_output("[1, 2, 3]")


def test_clean_cog_content_strips_repeated_prefixes() -> None:
    raw = "type:false_belief;content:认定唐三只是蓝银草废武魂"
    assert archive_extraction.clean_cog_content(raw) == "认定唐三只是蓝银草废武魂"
    raw2 = "type:known_secret;value:袖箭由铁母制成且唐昊不知情"
    assert archive_extraction.clean_cog_content(raw2) == "袖箭由铁母制成且唐昊不知情"


def test_asset_admission_rejects_everyday_goods() -> None:
    rows, warnings = archive_extraction.normalize_unified_rows({"deltas": [
        {"ns": "asset", "sub": "唐三", "key": "白萝卜", "op": "set", "val": "二十斤"},
        {"ns": "asset", "sub": "唐三", "key": "饮水皮囊", "op": "set", "val": "两个"},
        {"ns": "asset", "sub": "唐三", "key": "玄天宝录", "op": "set", "val": "典籍"},
    ]})
    keys = [row["key"] for row in rows]
    assert keys == ["玄天宝录"], keys
    assert any("日常杂物" in warning for warning in warnings)


def test_asset_doc_keys_merge_by_core_words() -> None:
    key, merged = archive.resolve_canonical_key(
        "asset", "魂力修炼研究手稿", ["魂力修炼研究笔记"],
    )
    assert merged is True, (key, merged)


def test_status_slot_is_scalar_and_identity_is_capped() -> None:
    rows, warnings = archive_extraction.normalize_unified_rows({"deltas": [
        {"ns": "char", "sub": "唐三", "key": "status", "op": "add", "val": "脱力"},
        {"ns": "char", "sub": "唐三", "key": "status", "op": "add",
         "val": "右腿被曼陀罗蛇咬穿，毒性未清"},
    ]})
    # 瞬时状态被拦下，持久伤病保留且强制标量语义
    assert len(rows) == 1, rows
    assert rows[0]["op"] == "set"
    assert "曼陀罗蛇" in rows[0]["val"]
    assert any("瞬时状态" in warning for warning in warnings)
    members, changes = archive.merge_identity_members(
        ["唐门弟子", "诺丁学院工读生"],
        ["工读生（明日入学）", "诺丁初级魂师学院工读生", "七舍舍长"],
    )
    # 三处校名写法统一为“诺丁学院”，并去重挂靠
    assert members[0] == "唐门弟子"
    assert any("诺丁学院" in item for item in members)
    assert not any("诺丁初级魂师学院" in item or "诺丁城初级魂师学院" in item
                   for item in members)
    assert len(members) <= archive.IDENTITY_MEMBER_CAP == 6
    assert changes


def test_overlay_truncates_canon_at_divergence(tmp_path) -> None:
    db = _db(tmp_path)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("canon", "原著", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive.upsert_entity(db, "canon", "唐三")
    archive_extraction.apply_unified_output(db, "canon", 10, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "status", "op": "set",
             "val": "右臂被铁锤砸伤未愈，十级魂力", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
             "val": "第一重", "ev": "e"},
        ],
    }, text="t")
    archive_extraction.apply_unified_output(db, "canon", 40, {
        "scenes": [{"name": "s2", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "status", "op": "set",
             "val": "右臂痊愈，四十级魂力", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "魂骨", "op": "set",
             "val": "外附魂骨", "ev": "e"},
        ],
    }, text="t")
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("fanon", "同人", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive.set_work_profile(db, "fanon", parent_work_id="canon",
                             divergence_chapter=20)
    archive_extraction.apply_unified_output(db, "fanon", 1, {
        "scenes": [{"name": "s3", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "char", "sub": "唐三", "key": "status", "op": "set",
                    "val": "右臂伤势痊愈，魂力被封印", "ev": "e"}],
    }, text="t")
    rows = archive.overlay_canonical_rows(db, "fanon")
    by_key = {row["entry_key"]: row["payload"] for row in rows}
    assert by_key["char:唐三:status"]["value"] == "右臂伤势痊愈，魂力被封印"
    assert by_key["ability:唐三:玄天功"]["value"] == "第一重"
    # A canon fact that only appears after the divergence chapter stays hidden.
    assert "ability:唐三:魂骨" not in by_key
    db.close()


def test_canon_horizon_reports_next_chapters(tmp_path) -> None:
    db = _db(tmp_path)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("canon", "原著", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive.upsert_entity(db, "canon", "唐三")
    for chapter in (10, 30):
        archive_extraction.apply_unified_output(db, "canon", chapter, {
            "scenes": [{"name": f"事件{chapter}", "who": ["唐三"], "cause": "c",
                        "narrative": "n", "outcome": "o", "ev": "e"}],
            "new_aliases": [],
            "deltas": [{"ns": "asset", "sub": "唐三", "key": f"宝{chapter}",
                        "op": "set", "val": "v", "ev": "e"}],
        }, text="t")
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("fanon2", "同人二", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive.set_work_profile(db, "fanon2", parent_work_id="canon",
                             divergence_chapter=20)
    horizon = archive.canon_horizon(db, "fanon2", window=15)
    assert horizon["window"] == {"from": 21, "to": 35}
    assert any(item["name"] == "事件30" for item in horizon["events"])
    assert any(item["name"] == "宝30" for item in horizon["opportunities"])
    db.close()


def test_entity_masker_replaces_people_and_skills(tmp_path) -> None:
    import importlib.util
    import pathlib

    server_path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "kb_server.py"
    spec = importlib.util.spec_from_file_location("kb_server_module", server_path)
    kb_server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kb_server)

    db = _db(tmp_path)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("canon", "原著", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive.upsert_entity(db, "canon", "唐三")
    archive_extraction.apply_unified_output(db, "canon", 1, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "status", "op": "set",
             "val": "安稳", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
             "val": "第一重", "ev": "e"},
        ],
    }, text="t")
    archive.set_work_profile(db, "canon", protagonist_name="唐三")
    masker = kb_server.EntityMasker(db, "canon")
    text = masker.mask("唐三运转玄天功，状态是安稳")
    assert "[主角]" in text and "玄天功" not in text
    assert text.startswith("[主角]运转[能力1]")
    # Slot names must never be treated as cast members.
    assert "status" not in masker.mapping
    db.close()








def test_knowledge_prefers_canonical_cog(tmp_path) -> None:
    db = _db(tmp_path)
    archive_extraction.apply_unified_output(db, "w1", 5, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "cog", "sub": "唐三", "key": "身世秘密", "op": "set",
                    "val": "type:known_secret;只有他自己知道", "ev": "e"}],
    }, text="t")
    items = archive.list_cognition_records(db, "w1")
    assert len(items) == 1, items
    assert items[0]["type"] == "known_secret"
    assert items[0]["content"] == "只有他自己知道"
    assert archive.count_cognition_records(db, "w1") == 1
    db.close()


def test_fanon_inherits_knowledge_and_marks_origin(tmp_path) -> None:
    db = _db(tmp_path)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("canon", "原著", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("fanon3", "同人三", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    archive_extraction.apply_unified_output(db, "canon", 5, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "cog", "sub": "唐三", "key": "双生武魂", "op": "set",
                    "val": "type:known_secret;只有父亲知情", "ev": "e"}],
    }, text="t")
    archive_extraction.apply_unified_output(db, "canon", 40, {
        "scenes": [{"name": "s2", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "cog", "sub": "唐三", "key": "未来剧情", "op": "set",
                    "val": "type:known_secret;不该出现在同人里", "ev": "e"}],
    }, text="t")
    archive.set_work_profile(db, "fanon3", parent_work_id="canon",
                             divergence_chapter=20)
    items = archive.list_cognition_records(db, "fanon3")
    contents = [item["content"] for item in items]
    assert "只有父亲知情" in contents
    assert "不该出现在同人里" not in contents
    assert all(item["origin"] in {"canon", "fanon"} for item in items)
    assert archive.count_cognition_records(db, "fanon3") == len(items)
    db.close()


def test_masker_covers_places_and_factions_from_text(tmp_path) -> None:
    import importlib.util
    import pathlib

    server_path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "kb_server.py"
    spec = importlib.util.spec_from_file_location("kb_server_module2", server_path)
    kb_server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kb_server)

    db = _db(tmp_path)
    archive_extraction.apply_unified_output(db, "w2", 1, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "location", "op": "set",
             "val": "圣魂村", "ev": "e"},
            {"ns": "char", "sub": "唐三", "key": "identity", "op": "set",
             "val": "唐门外门弟子", "ev": "e"},
        ],
    }, text="t")
    archive.set_work_profile(db, "w2", protagonist_name="唐三")
    masker = kb_server.EntityMasker(db, "w2")
    masked = masker.mask("唐三在圣魂村修炼唐门功法")
    assert "[主角]" in masked
    assert "圣魂村" not in masked and "唐门" not in masked
    assert any(code.startswith("[地点") for code in masker.mapping.values())
    assert any(code.startswith("[势力") for code in masker.mapping.values())
    db.close()


def _kb_server_module():
    import importlib.util
    import pathlib

    server_path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "kb_server.py"
    spec = importlib.util.spec_from_file_location("kb_server_writer", server_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_timeline_map_lists_chapters_and_matches_query(tmp_path) -> None:
    kb_server = _kb_server_module()
    server = kb_server.KnowledgeServer(tmp_path / "kb.sqlite3")
    server.create_work("原著")
    work = server.resolve_work("原著")
    for chapter in (1, 2):
        archive_extraction.apply_unified_output(server.db, work["id"], chapter, {
            "scenes": [{"name": f"事件{chapter}", "who": ["唐三"], "cause": "c",
                        "narrative": "n", "outcome": "o", "tag": "reveal", "ev": "e"}],
            "new_aliases": [],
            "deltas": [{"ns": "asset", "sub": "唐三", "key": f"机遇{chapter}",
                        "op": "set", "val": "v", "ev": "e"}],
        }, text="t")
    timeline = server.timeline_map("原著")
    assert timeline["chapter_count"] == 2
    assert timeline["chapters"][0]["events"] == ["事件1"]
    assert timeline["chapters"][1]["new_assets"] == ["机遇2"]
    hit = server.timeline_map("原著", q="机遇2")
    assert hit["matches"] == [2]
    miss = server.timeline_map("原著", q="不存在的东西")
    assert miss["matches"] == []
    server.db.close()


def test_fanfic_pack_returns_four_blocks(tmp_path) -> None:
    kb_server = _kb_server_module()
    server = kb_server.KnowledgeServer(tmp_path / "kb.sqlite3")
    server.create_work("原著")
    canon = server.resolve_work("原著")
    archive.set_work_profile(server.db, canon["id"], protagonist_name="唐三")
    archive_extraction.apply_unified_output(server.db, canon["id"], 3, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "voiceprint", "op": "set",
             "val": "瘦小沉稳", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
             "val": "第一重", "ev": "e"},
        ],
    }, text="t")
    server.create_work("同人")
    fanon = server.resolve_work("同人")
    archive.set_work_profile(
        server.db, fanon["id"], protagonist_name="唐三",
        parent_work_id=canon["id"], divergence_chapter=4,
    )
    archive_extraction.apply_unified_output(server.db, fanon["id"], 1, {
        "scenes": [{"name": "s2", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "ability", "sub": "唐三", "key": "外附魂骨",
                    "op": "set", "val": "祭坛所得", "ev": "e"}],
    }, text="t")
    pack = server.fanfic_pack("同人", chapter=2, window=5, focus_entities=["唐三"])
    assert set(pack) >= {
        "context_funnel", "focus_dossiers", "butterfly_effects",
        "canon_horizon", "markdown_prompt",
    }
    dossier = pack["focus_dossiers"][0]
    assert dossier["voiceprint"] == "瘦小沉稳"
    assert any(item["name"] == "外附魂骨" for item in dossier["abilities"])
    effects = pack["butterfly_effects"]
    assert [item["key"] for item in effects["added_abilities"]] == ["外附魂骨"]
    assert "外附魂骨" in pack["markdown_prompt"]
    server.db.close()


def test_fanfic_audit_flags_dead_cast_and_future_skills(tmp_path) -> None:
    kb_server = _kb_server_module()
    server = kb_server.KnowledgeServer(tmp_path / "kb.sqlite3")
    server.create_work("原著")
    canon = server.resolve_work("原著")
    archive.upsert_entity(server.db, canon["id"], "素云涛")
    with server.db.transaction() as connection:
        connection.execute(
            "INSERT INTO kb_entity_snapshot(work_id, canonical_name, chapter_index, "
            "lifecycle_status, created_at) VALUES (?, ?, ?, ?, ?)",
            (canon["id"], "素云涛", 3, "dead", "2026-01-01T00:00:00"),
        )
    archive_extraction.apply_unified_output(server.db, canon["id"], 5, {
        "scenes": [{"name": "s", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "ev": "e"}],
        "new_aliases": [],
        "deltas": [{"ns": "ability", "sub": "唐三", "key": "后期神技",
                    "op": "set", "val": "v", "ev": "e"}],
    }, text="t")
    server.create_work("同人")
    fanon = server.resolve_work("同人")
    archive.set_work_profile(
        server.db, fanon["id"], parent_work_id=canon["id"], divergence_chapter=1,
    )
    warnings = server._fanfic_audit(
        fanon["id"], 1, "素云涛出现在村口，唐三顺手使出后期神技。",
    )
    assert any("已死亡" in item for item in warnings), warnings
    assert any("尚未获得" in item for item in warnings), warnings
    server.db.close()


def test_identity_lru_keeps_roots_and_caps_stage_identities() -> None:
    members = ["唐门弟子转世", "唐昊之子"]
    stages = ["圣魂村村民", "诺丁学院工读生", "七舍舍长", "史莱克七怪",
              "天斗皇家学院客卿", "海神九考传承者", "武魂殿通缉犯", "封号斗罗"]
    for stage in stages:
        members, _ = archive.merge_identity_members(members, [stage])
    assert len(members) == archive.IDENTITY_MEMBER_CAP
    assert members[:2] == ["唐门弟子转世", "唐昊之子"]
    assert "海神九考传承者" in members
    members, changes = archive.merge_identity_members(
        members, ["每天十个铜魂币"],
    )
    assert all("铜魂币" not in item for item in members)
    assert any("杂活" in item for item in changes)




def test_event_records_keep_cause_narrative_outcome_distinct(tmp_path) -> None:
    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "唐三")
    archive_extraction.apply_unified_output(db, "w1", 1, {
        "scenes": [{
            "name": "山顶晨修",
            "who": ["唐三"],
            "cause": "唐三想突破玄天功第一重，天没亮就上山。",
            "proc": "他在山顶盘坐吐纳，盯着东方紫气。",
            "out": "瓶颈仍未破，他已卡了三个月。",
            "tag": "setback",
            "ev": "依旧无法冲破第一重的瓶颈",
        }],
        "new_aliases": [],
        "deltas": [],
    }, text="t")
    items = archive.list_scene_records(db, "w1", chapter_index=1)
    assert len(items) == 1
    scene = items[0]
    assert "天没亮就上山" in scene["cause"]
    assert "盘坐吐纳" in scene["narrative"]
    assert "卡了三个月" in scene["outcome"]
    assert scene["cause"] != scene["outcome"]
    assert scene["narrative"] != scene["outcome"]
    db.close()





def test_status_normalisation_and_sub_item_rules(tmp_path) -> None:
    # 战斗动作被剥离，健康陈述归一
    assert archive.normalize_status("战斗状态凌厉，未催内力即一脚踢昏凌风，体力与状态完好") == "状态完好"
    assert archive.normalize_status("已恢复正常") == "状态完好"
    # 持久伤病优先于健康词
    assert "咬穿" in archive.normalize_status("右腿被曼陀罗蛇咬穿，状态完好")
    # 枚举提取：通用中文触发词，不含书名专有逻辑
    names = archive.extract_sub_item_names("含甩手箭等入门手法，另有机括类袖箭直射")
    assert "甩手箭" in names
    # 父子聚合：父记录的 value 提到子记录 key 时折叠为 sub_items
    db = _db(tmp_path)
    archive_extraction.apply_unified_output(db, "w1", 1, {
        "scenes": [], "new_aliases": [],
        "deltas": [
            {"ns": "ability", "sub": "唐三", "key": "唐门基础功法", "op": "set",
             "val": "玄玉手与紫极魔瞳两种基础，皆需长期打磨", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "玄玉手", "op": "set",
             "val": "手掌坚韧且隔绝毒素，火候尚浅", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "紫极魔瞳", "op": "set",
             "val": "借紫气修炼眼力，可达入微", "ev": "e"},
        ],
    }, text="t")
    report = archive.fold_mentioned_children(db, "w1")
    assert report["folded"] == 2
    rows = {row["entry_key"]: row for row in archive.list_story_records(db, "w1", layer="canonical")}
    parent = rows["ability:唐三:唐门基础功法"]["payload"]
    assert set(parent["sub_items"]) == {"玄玉手", "紫极魔瞳"}
    assert rows["ability:唐三:玄玉手"]["status"] == "archived"
    assert archive.attach_related_keys(db, "w1") >= 0
    db.close()


def test_legacy_namespace_bridge_and_semantic_map(tmp_path) -> None:
    from fxi_novel.knowledge import semantic

    assert semantic.guess_namespace("state_delta", "identity") == "char"
    assert semantic.guess_namespace("relation", "师徒") == "rel"
    assert semantic.guess_namespace("fact", "玄天宝录") == "asset"
    assert semantic.guess_namespace("fact", "魂环年限规则") == "rule"
    db = _db(tmp_path)
    written = archive.put_semantic_map(db, "w1", [
        {"src_ns": "ability", "sub": "唐三", "src_key": "甩手箭",
         "op_type": "sub_item", "parent_key": "唐门暗器"},
        {"src_ns": "ability", "sub": "唐三", "src_key": "乌黑小锤",
         "op_type": "alias", "dst_key": "昊天锤"},
    ])
    assert written == 2
    table = archive.load_semantic_map(db, "w1")
    rows, _warnings = archive_extraction.normalize_unified_rows(
        {"deltas": [
            {"ns": "ability", "sub": "唐三", "key": "甩手箭", "op": "set",
             "val": "手腕寸劲甩出短箭", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "乌黑小锤", "op": "set",
             "val": "通体乌黑的圆柱小锤", "ev": "e"},
        ]},
        semantic_map=table,
    )
    keys = {(row["key"], row["sub_item"]) for row in rows}
    assert ("唐门暗器", "甩手箭") in keys
    assert ("昊天锤", "") in keys
    db.close()


def test_writing_plan_pack_and_scene_pack(tmp_path) -> None:
    from fxi_novel.knowledge import writing

    db = _db(tmp_path)
    for name in ("唐三", "小舞"):
        archive.upsert_entity(db, "w1", name)
    archive_extraction.apply_unified_output(db, "w1", 1, {
        "scenes": [{"name": "晨修", "who": ["唐三"], "cause": "c", "narrative": "n",
                    "outcome": "o", "tag": "progression", "ev": "e"}],
        "new_aliases": [],
        "deltas": [
            {"ns": "char", "sub": "唐三", "key": "identity", "op": "set",
             "val": "唐门外门弟子", "ev": "e"},
            {"ns": "char", "sub": "唐三", "key": "realm_power", "op": "set",
             "val": "一环魂师", "ev": "e"},
            {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
             "val": "内功心法，共九重", "ev": "e"},
            {"ns": "asset", "sub": "唐三", "key": "袖箭", "op": "set",
             "val": "机括弹射的短箭", "ev": "e"},
            {"ns": "thread", "sub": "全局", "key": "魂环获取", "op": "open",
             "val": "status:open;summary:需要第一魂环", "ev": "e"},
        ],
    }, text="t")
    plan = writing.plan_pack(db, "w1", at_chapter=5, focus_entities=["唐三"])
    assert plan["capability_boundary_lock"][0]["entity"] == "唐三"
    assert plan["active_threads"]
    assert plan["chars"] > 0
    scene = writing.scene_pack(db, "w1", at_chapter=5, participants=["唐三"])
    assert scene["cast"][0]["realm_power"] == "一环魂师"
    assert scene["cast"][0]["status"] == "状态完好"
    assert scene["chars"] > 0
    lineage = writing.query(
        db, "w1", at_chapter=5, intent="item_lineage", targets=["玄天功"],
    )
    assert lineage["lineage"][0]["entry_key"] == "ability:唐三:玄天功"
    unknown = writing.query(db, "w1", at_chapter=5, intent="nope")
    assert "error" in unknown
    db.close()


def test_writing_fanfic_horizon_locks_at_divergence(tmp_path) -> None:
    from fxi_novel.knowledge import writing

    db = _db(tmp_path)
    archive.upsert_entity(db, "w1", "唐三")
    archive_extraction.apply_unified_output(db, "w1", 3, {
        "scenes": [], "new_aliases": [],
        "deltas": [{"ns": "asset", "sub": "唐三", "key": "仙草", "op": "set",
                    "val": "十万年仙品", "ev": "e"}],
    }, text="t")
    archive_extraction.apply_unified_output(db, "w1", 9, {
        "scenes": [], "new_aliases": [],
        "deltas": [{"ns": "asset", "sub": "唐三", "key": "魂骨", "op": "set",
                    "val": "外附魂骨", "ev": "e"}],
    }, text="t")
    horizon = writing.fanfic_horizon(db, "w1", divergence_chapter=5, lookahead=10)
    names = [item["name"] for item in horizon["interceptable_opportunities"]]
    # 分叉点之前的仙草已属既有状态，之后的魂骨才是可截胡的未来机缘
    assert "魂骨" in names
    assert "仙草" not in names
    world = {item["slot"] for item in horizon["world_state_at_divergence"]["characters"]}
    assert world == set()
    db.close()


def test_works_meta_catalog_and_reference_protection(tmp_path) -> None:
    from fxi_novel.knowledge import writing

    db = _db(tmp_path)
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("canon", "原著", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
        connection.execute(
            "INSERT INTO knowledge_project(id, title, space, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("mine", "我的同人", "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    # 已有 canonical 内容的作品在回填时默认视为拆书母库
    archive_extraction.apply_unified_output(db, "canon", 1, {
        "scenes": [], "new_aliases": [],
        "deltas": [{"ns": "rule", "sub": "世界", "key": "魂环年限",
                    "val": "百年魂环最高千年", "ev": "e"}],
    }, text="t")
    archive.ensure_works_meta(db, default_kind=archive.WORK_KIND_REFERENCE)
    canon_meta = archive.get_works_meta(db, "canon")
    assert canon_meta["work_type"] == archive.WORK_KIND_REFERENCE
    mine = archive.upsert_works_meta(
        db, "mine", title="我的同人", work_type=archive.WORK_KIND_AUTHOR,
        mode="fanfic", parent_work_id="canon", fork_at_chapter=3,
        protagonist="林玄",
    )
    assert mine["fork_at_chapter"] == 3
    catalog = archive.list_works_meta(db)
    kinds = {item["work_id"]: item["work_type"] for item in catalog}
    assert kinds["canon"] == archive.WORK_KIND_REFERENCE
    assert kinds["mine"] == archive.WORK_KIND_AUTHOR
    # 向拆书母库写章节必须被拒绝
    with pytest.raises(ValueError):
        writing.commit_chapter(
            db, "canon", my_chapter=1, title="入侵", prose="正文",
        )
    db.close()


def test_layered_rows_prefer_author_overlay(tmp_path) -> None:
    db = _db(tmp_path)
    with db.transaction() as connection:
        for work_id, title in (("canon", "原著"), ("mine", "同人")):
            connection.execute(
                "INSERT INTO knowledge_project(id, title, space, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (work_id, title, "writing", "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
            )
    archive_extraction.apply_unified_output(db, "canon", 2, {
        "scenes": [], "new_aliases": [],
        "deltas": [{"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
                    "val": "原著：第一重瓶颈", "ev": "e"}],
    }, text="t")
    archive_extraction.apply_unified_output(db, "canon", 40, {
        "scenes": [], "new_aliases": [],
        "deltas": [{"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
                    "val": "原著第四十章：已到第五重，分叉之后不可见", "ev": "e"}],
    }, text="t")
    archive.upsert_works_meta(
        db, "canon", title="原著", work_type=archive.WORK_KIND_REFERENCE,
    )
    archive.upsert_works_meta(
        db, "mine", title="同人", work_type=archive.WORK_KIND_AUTHOR,
        mode="fanfic", parent_work_id="canon", fork_at_chapter=2,
    )
    archive_extraction.apply_unified_output(db, "mine", 1, {
        "scenes": [], "new_aliases": [],
        "deltas": [
            {"ns": "ability", "sub": "唐三", "key": "玄天功", "op": "set",
             "val": "同人：主角替唐三打通第一重", "ev": "e"},
            {"ns": "ability", "sub": "林玄", "key": "破妄洞悉之瞳", "op": "set",
             "val": "看破武魂本质", "ev": "e"},
        ],
    }, text="t")
    rows = {
        row["entry_key"]: row
        for row in archive.layered_canonical_rows(db, "mine", 3)
    }
    assert rows["ability:唐三:玄天功"]["payload"]["value"] == "同人：主角替唐三打通第一重"
    assert rows["ability:唐三:玄天功"]["layer_source"] == "author_overlay"
    assert "ability:林玄:破妄洞悉之瞳" in rows
    # 原著分叉之后的记录绝不出现
    assert "原著第四十章" not in json.dumps(rows["ability:唐三:玄天功"]["payload"], ensure_ascii=False)
    # 母库本身没有被同人改写：技能核心仍是原著文本，后章只进母库自己的实战记录
    canon_rows = {
        row["entry_key"]: row
        for row in archive.overlay_canonical_rows(db, "canon", 41)
    }
    canon_payload = canon_rows["ability:唐三:玄天功"]["payload"]
    assert canon_payload["value"] == "原著：第一重瓶颈"
    assert any(
        "原著第四十章" in str(item.get("val"))
        for item in (canon_payload.get("applications") or [])
    )
    assert "同人" not in json.dumps(canon_payload, ensure_ascii=False)
    db.close()




def test_semantic_map_merges_ops_per_key(tmp_path) -> None:
    db = _db(tmp_path)
    archive.put_semantic_map(db, "w1", [
        {"src_ns": "asset", "sub": "唐三", "src_key": "玄天宝录秘籍",
         "op_type": "related_keys", "related_keys": ["map:世界:唐门"]},
    ], source="rule:structural")
    archive.put_semantic_map(db, "w1", [
        {"src_ns": "asset", "sub": "唐三", "src_key": "玄天宝录秘籍",
         "op_type": "alias", "dst_key": "玄天宝录"},
    ], source="manual")
    table = archive.load_semantic_map(db, "w1")
    entry = table[("asset", "唐三", "玄天宝录秘籍")]
    # 关键点：同一 key 的多条操作必须合并，而不是互相覆盖
    assert entry["op_type"] == "alias"
    assert entry["dst_key"] == "玄天宝录"
    assert entry["related_keys"] == ["map:世界:唐门"]
    db.close()
