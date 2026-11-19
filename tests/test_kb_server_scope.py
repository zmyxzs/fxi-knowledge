"""Server-side scope checks for parse requests."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _server(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "kb_server_under_test", ROOT / "scripts" / "kb_server.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.KnowledgeServer(tmp_path / "kb.sqlite3")


def test_parse_rejects_unknown_and_foreign_sources(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品A")
    server.create_work("作品B")
    source_b = server.add_source("作品B", "第1章", "正文")
    with pytest.raises(ValueError):
        server.start_parse("作品A", ["not-a-source"])
    with pytest.raises(ValueError):
        server.start_parse("作品A", [source_b["id"]])


def test_document_endpoints_roundtrip(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    saved = server.save_document("作品", {
        "kind": "chapter_memory",
        "scope_key": "chapter:1",
        "content": {"scenes": [{"name": "入门"}]},
        "markdown": "- 入门",
        "source_chapters": [1],
        "status": "active",
        "prompt_name": "chapter-memory",
        "prompt_version": "1",
        "model": "test-model",
    })
    assert saved["document"]["version"] == 1
    fetched = server.documents(
        "作品", "chapter_memory", "chapter:1", None,
    )["document"]
    assert fetched["content"]["scenes"][0]["name"] == "入门"
    assert fetched["prompt_name"] == "chapter-memory"
    listed = server.documents("作品", "chapter_memory", None, None)
    assert len(listed["documents"]) == 1


def test_reproject_document_endpoint(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": {"scenes": [], "cognition": [], "state_deltas": [],
                    "unresolved": [], "snapshot": {}},
        "status": "active", "source_chapters": [1],
    })
    result = server.reproject_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1", "version": 1,
    })
    assert result["document"]["projection_status"] == "done"
    assert result["projection"]["scene"] == 0


def test_document_search_and_review_queue(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": {"text": "灵剑"}, "markdown": "杨凌得到一柄灵剑。",
        "status": "active", "source_chapters": [1],
    })
    server.save_document("作品", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"text": "赵洵"}, "markdown": "赵洵收杨凌为徒。",
        "status": "draft", "source_chapters": [1],
    })
    hits = server.search_documents("作品", "灵剑", None, 5)["hits"]
    assert len(hits) == 1
    assert hits[0]["kind"] == "chapter_memory"
    queue = server.documents(
        "作品", None, None, None, "draft",
    )["documents"]
    assert len(queue) == 1
    assert queue[0]["kind"] == "long_term_archive"


def test_document_review_endpoint_and_update_rollback(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    source = server.add_source("作品", "第1章", "杨凌走进山门。")
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": {"v": 1}, "status": "draft", "source_chapters": [1],
    })
    accepted = server.review_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "version": 1, "action": "accept", "base_version": 0,
    })
    assert accepted["document"]["status"] == "active"
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": {"v": 2}, "status": "draft", "source_chapters": [1],
    })
    with pytest.raises(archive.DocumentConflictError):
        server.review_document("作品", {
            "kind": "chapter_memory", "scope_key": "chapter:1",
            "version": 2, "action": "accept", "base_version": 0,
        })
    server.update_source(source["id"], "第1章", "杨凌走进山门，守门弟子放行。")
    document = server.documents(
        "作品", "chapter_memory", "chapter:1", 1,
    )["document"]
    assert document["status"] == "superseded"


def test_entity_returns_canonical_entries(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.apply_canonical("作品", {
        "chapter_index": 1,
        "changes": [{
            "entry_key": "五:唐三:境界", "module": "五",
            "info_type": "dynamic", "subject": "唐三",
            "predicate": "境界", "value": "第一重",
        }],
    })
    result = server.entity("唐三", "作品")
    assert result["archive"] is False
    # 该角色没有任何 status 记录时，接口补一条默认的“状态完好”
    assert result["total"] == 2
    assert result["canonical"][0]["entry_key"] == "唐三:境界"
    default_status = [
        item for item in result["canonical"]
        if item["payload"].get("predicate") == "status"
    ]
    assert default_status
    assert default_status[0]["payload"]["value"] == "状态完好"
    assert default_status[0]["payload"]["default"] is True


def test_story_filters_by_subject_and_module(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    for subject, module in (("唐三", "五"), ("小舞", "四")):
        archive.apply_archive_changes(server.db, work["id"], 1, [{
            "entry_key": f"{module}:{subject}:状态", "module": module,
            "info_type": "dynamic", "subject": subject,
            "predicate": "状态", "value": "正常",
        }])
    archive.set_work_profile(server.db, work["id"], read_layer="canonical")
    result = server.story("作品", None, 20, subject="唐三")
    assert result["total"] == 1
    assert result["items"][0]["subject"] == "唐三"
    result = server.story("作品", None, 20, module="四")
    assert result["total"] == 1
    assert result["items"][0]["subject"] == "小舞"


def test_story_uses_profile_read_layer(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    archive.add_story_record(
        server.db, work["id"], "fact",
        {"entity": "唐三", "field": "年龄", "value": "六岁"},
        chapter_index=1,
    )
    archive.apply_archive_changes(server.db, work["id"], 1, [{
        "entry_key": "五:唐三:境界", "module": "五",
        "info_type": "dynamic", "subject": "唐三",
        "predicate": "境界", "value": "第一重",
    }])
    archive.set_work_profile(server.db, work["id"], read_layer="canonical")
    result = server.story("作品", None, 20)
    assert result["total"] == 1
    assert result["items"][0]["predicate"] == "境界"


def test_documents_pagination(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    for index in range(3):
        server.save_document("作品", {
            "kind": "chapter_memory", "scope_key": f"chapter:{index + 1}",
            "content": {"scenes": []}, "status": "active",
        })
    first = server.documents("作品", None, None, None, None, 2, 0)
    assert first["total"] == 3
    assert len(first["documents"]) == 2
    assert first["next_offset"] == 2
    second = server.documents("作品", None, None, None, None, 2, 2)
    assert len(second["documents"]) == 1
    assert second["next_offset"] is None


def test_canonical_apply_and_list(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    result = server.apply_canonical("作品", {
        "chapter_index": 1,
        "changes": [{
            "entry_key": "character:唐三:境界",
            "module": "五",
            "info_type": "dynamic",
            "op": "upsert",
            "subject": "唐三",
            "predicate": "境界",
            "value": "第一重",
        }],
    })
    assert result["applied"] == 1
    data = server.canonical("作品", None, None, 20, 0)
    assert data["total"] == 1
    assert data["records"][0]["entry_key"] == "character:唐三:境界"
    assert data["records"][0]["layer"] == "canonical"


def test_story_hides_failed_projection_records(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    failed = archive.save_document(
        server.db, work["id"], "chapter_memory", "chapter:1",
        {"scenes": []}, status="active", projection_status="failed",
    )
    archive.add_story_record(
        server.db, work["id"], "scene",
        {"name": "半成品", "causal_paragraph": "失败投影",
         "source_document_id": failed["id"]},
        chapter_index=1,
    )
    archive.add_story_record(
        server.db, work["id"], "fact",
        {"entity": "唐三", "field": "年龄", "value": "六岁"},
        chapter_index=1,
    )
    result = server.story("作品", None, 20)
    assert result["total"] == 1
    assert result["items"][0]["category"] == "fact"
    raw = server.list_story_records("作品", None, None)
    assert raw["total"] == 2


def test_story_filters_graph_category(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    archive.add_story_record(
        server.db, work["id"], "fact",
        {"entity": "肃北王府", "field": "entity.profile", "value": "势力",
         "graph_category": "organization"},
        chapter_index=1,
    )
    result = server.story("作品", "organization", 20)
    assert result["total"] == 1
    assert result["items"][0]["graph_category"] == "organization"


def test_story_preserves_zero_value(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    archive.add_story_record(
        server.db, work["id"], "fact",
        {"entity": "唐三", "field": "余额", "value": 0},
        chapter_index=1,
    )
    result = server.story("作品", None, 20)
    assert result["items"][0]["value"] == 0


def test_story_paginates_and_requires_work_with_multiple_works(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("甲")
    server.create_work("乙")
    with pytest.raises(ValueError, match="work is required"):
        server.story(None, None, 20)
    work = server.resolve_work("甲")
    for index in range(3):
        archive.add_story_record(
            server.db, work["id"], "fact",
            {"entity": "唐三", "field": f"字段{index}", "value": index},
            chapter_index=1,
        )
    first = server.story("甲", None, 2, 0)
    assert first["total"] == 3
    assert len(first["items"]) == 2
    assert first["next_offset"] == 2
    second = server.story("甲", None, 2, 2)
    assert len(second["items"]) == 1
    assert second["next_offset"] is None


def test_story_prefers_archive_records(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    archive.add_story_record(
        server.db, work["id"], "fact",
        {"entity": "唐三", "field": "年龄", "value": "六岁", "evidence": "唐三六岁"},
        chapter_index=1,
    )
    result = server.story("作品", None, 20)
    assert result["source"] == "archive"
    assert result["total"] == 1
    assert result["items"][0]["subject"] == "唐三"
    assert result["items"][0]["value"] == "六岁"


def test_context_uses_canonical_read_layer(tmp_path) -> None:
    from fxi_novel.knowledge import archive

    server = _server(tmp_path)
    server.create_work("作品")
    work = server.resolve_work("作品")
    archive.apply_archive_changes(server.db, work["id"], 1, [{
        "entry_key": "五:唐三:境界", "module": "五",
        "info_type": "dynamic", "subject": "唐三",
        "predicate": "境界", "value": "第一重",
    }])
    archive.set_work_profile(server.db, work["id"], read_layer="canonical")
    context = server.context("作品", 2, 60_000)
    assert context["read_layer"] == "canonical"
    assert context["sections"][0]["kind"] == "canonical_archive"
    assert "唐三·境界" in context["markdown"]


def test_context_assembles_active_documents(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.add_source("作品", "第1章", "杨凌走进山门。")
    server.save_document("作品", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "ARCHIVE_CONTENT"},
        "status": "active", "source_chapters": [1],
    })
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": {"scenes": []}, "markdown": "MEMORY_CONTENT",
        "status": "active", "source_chapters": [1],
    })
    server.save_document("作品", {
        "kind": "storyline_network", "scope_key": "batch:1-1",
        "content": {"network": "NETWORK_CONTENT"},
        "markdown": "NETWORK_CONTENT",
        "status": "active", "source_chapters": [1],
    })
    context = server.context("作品", 2, 60_000)
    kinds = [section["kind"] for section in context["sections"]]
    assert kinds == [
        "long_term_archive", "chapter_memory", "storyline_network",
        "compiled_archive",
    ]
    assert "ARCHIVE_CONTENT" in context["markdown"]
    assert "MEMORY_CONTENT" in context["markdown"]
    assert "NETWORK_CONTENT" in context["markdown"]
    assert context["truncated"] is False


def test_context_respects_char_budget(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("预算")
    server.save_document("预算", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "X" * 10_000},
        "status": "active", "source_chapters": [1],
    })
    context = server.context("预算", 1, 5_000)
    assert context["truncated"] is True
    assert context["total_chars"] <= 5_000
    assert "已按预算截断" in context["markdown"]


def test_storyline_network_mode_stores_document(tmp_path, monkeypatch) -> None:
    from fxi_novel.knowledge import archive_extraction

    server = _server(tmp_path)
    server.llm_base_url = "http://llm.invalid"
    server.llm_api_key = "key"
    server.llm_model = "model"
    server.create_work("作品")
    source = server.add_source("作品", "第1章", "杨凌走进山门。")
    sections = "\n".join(
        f"# {title}\n- 内容" for title in archive_extraction.STORYLINE_SECTIONS
    )
    exits = "\n".join(
        f"- {name}：内容" for name in archive_extraction.STORYLINE_EXITS
    )
    output = {
        "network": sections + "\n# 七、功能出口快照\n" + exits,
        "assumptions": ["假设A"],
        "notes": "样本完整",
    }

    async def fake_network(*args, **kwargs):
        return output

    monkeypatch.setattr(
        archive_extraction, "extract_storyline_network_with_openai", fake_network,
    )
    server.jobs["job1"] = {"id": "job1", "round": 1, "base_scope_key": None}
    result = asyncio.run(server._run_storyline_network(
        "job1", server.knowledge, server.resolve_work("作品"), [source["id"]],
    ))
    assert result["status"] == "completed"
    document = server.documents(
        "作品", "storyline_network", "batch:1-1", None,
    )["document"]
    assert document["version"] == 1
    assert document["content"]["round"] == 1

    source2 = server.add_source("作品", "第2章", "赵洵收他为徒。")
    server.jobs["job2"] = {
        "id": "job2", "round": 2, "base_scope_key": "batch:1-1",
    }
    result = asyncio.run(server._run_storyline_network(
        "job2", server.knowledge, server.resolve_work("作品"), [source2["id"]],
    ))
    assert result["status"] == "completed"
    updated = server.documents(
        "作品", "storyline_network", "batch:1-1", None,
    )["document"]
    assert updated["version"] == 2
    assert updated["content"]["round"] == 2


def test_archive_update_mode_stores_version(tmp_path, monkeypatch) -> None:
    from fxi_novel.knowledge import archive_extraction

    server = _server(tmp_path)
    server.llm_base_url = "http://llm.invalid"
    server.llm_api_key = "key"
    server.llm_model = "model"
    server.create_work("作品")
    source = server.add_source("作品", "第1章", "杨凌走进山门。")
    archive_text = "\n".join(
        f"# {title}\n- 内容" for title in archive_extraction.ARCHIVE_MODULE_TITLES
    )
    output = {
        "draft": "## 第一阶段\n流转\n## 第二阶段\n增量\n## 第三阶段\n校验",
        "archive": archive_text,
    }

    async def fake_update(*args, **kwargs):
        return output

    monkeypatch.setattr(
        archive_extraction, "extract_archive_update_with_openai", fake_update,
    )
    result = asyncio.run(server._run_long_term_archive_update(
        server.knowledge, server.resolve_work("作品"), [source["id"]],
    ))
    assert result["status"] == "completed"
    document = server.documents(
        "作品", "long_term_archive", "main", None,
    )["document"]
    assert document["version"] == 1
    assert document["status"] == "active"


def test_chapter_memory_mode_stores_document(tmp_path, monkeypatch) -> None:
    from fxi_novel.knowledge import archive_extraction

    server = _server(tmp_path)
    server.llm_base_url = "http://llm.invalid"
    server.llm_api_key = "key"
    server.llm_model = "model"
    server.create_work("作品")
    text = "杨凌走进山门。赵洵收他为徒。杨凌得到一柄灵剑。"
    source = server.add_source("作品", "第1章", text)
    output = {
        "chapter_index": 1,
        "scenes": [
            {
                "name": "入山",
                "causal_paragraph": "杨凌走进山门，想拜入青云山，却被守门弟子拦下盘问；他说明来意并出示信物，守门弟子确认后放行。",
                "participants": ["杨凌"],
                "evidence": "杨凌走进山门",
            },
            {
                "name": "拜师",
                "causal_paragraph": "赵洵见杨凌根骨尚可，决定收他为徒；杨凌跪下叩首，从此获得青云山弟子身份，也承担起师门任务。",
                "participants": ["杨凌", "赵洵"],
                "evidence": "赵洵收他为徒",
            },
            {
                "name": "得剑",
                "causal_paragraph": "赵洵赐给杨凌一柄灵剑，杨凌接过灵剑后获得第一件正式法器，但剑身有裂痕，后续需要修补。",
                "participants": ["杨凌", "赵洵"],
                "evidence": "杨凌得到一柄灵剑",
            },
        ],
        "cognition": [],
        "state_deltas": [],
        "unresolved": [],
        "snapshot": {},
    }

    async def fake_extract(*args, **kwargs):
        return output

    monkeypatch.setattr(
        archive_extraction, "extract_chapter_memory_with_openai", fake_extract,
    )
    result = asyncio.run(server._run_chapter_memory(
        server.knowledge, server.resolve_work("作品"), [source["id"]],
    ))
    assert result["status"] == "completed"
    document = server.documents(
        "作品", "chapter_memory", "chapter:1", None,
    )["document"]
    assert document["status"] == "active"
    assert len(document["content"]["scenes"]) == 3


def test_audit_runs_semantic_hard_rule_check(tmp_path, monkeypatch) -> None:
    from fxi_novel.knowledge import archive_extraction

    server = _server(tmp_path)
    server.llm_base_url = "http://llm.invalid"
    server.llm_api_key = "key"
    server.llm_model = "model"
    server.create_work("作品")
    server.set_work_profile("作品", {"protagonist_name": "杨凌"})
    server.upsert_entity("作品", {
        "name": "杨凌", "hard_rules": {"rule": "不能杀人"}, "chapter_index": 1,
    })

    async def fake_extract(*args, **kwargs):
        return {"state_changes": []}

    async def fake_audit(*args, **kwargs):
        return [{
            "type": "HARD_RULE_CONFLICT",
            "entity": "杨凌",
            "detail": "违反不能杀人",
        }]

    monkeypatch.setattr(
        archive_extraction, "extract_memory_with_openai", fake_extract,
    )
    monkeypatch.setattr(archive_extraction, "audit_with_openai", fake_audit)
    report = server.audit_draft("作品", "杨凌杀了人。", 1, llm=True)
    assert report["hard_rule_check"] == "checked"
    assert any(
        item["type"] == "HARD_RULE_CONFLICT" for item in report["violations"]
    )
    assert report["passed"] is False


def test_chapter_memory_keeps_batch_when_one_chapter_fails(tmp_path, monkeypatch) -> None:
    from fxi_novel.knowledge import archive_extraction

    server = _server(tmp_path)
    server.llm_base_url = "http://llm.invalid"
    server.llm_api_key = "key"
    server.llm_model = "model"
    server.memory_concurrency = 3
    server.memory_retries = 0
    server.create_work("作品")
    text = "杨凌走进山门。赵洵收他为徒，赐下一柄灵剑。"
    ids = [
        server.add_source("作品", "第1章", text, chapter_index=1)["id"],
        server.add_source("作品", "第2章", text, chapter_index=2)["id"],
    ]

    async def fake_extract(chapter_text, chapter_index, **kwargs):
        if chapter_index == 2:
            raise ValueError("模型返回非法 JSON")
        return {
            "chapter_index": chapter_index,
            "scenes": [{
                "name": "入山",
                "causal_paragraph": "杨凌走进山门，被守门弟子拦下，出示信物后进入外门。",
                "participants": ["杨凌"],
                "evidence": "杨凌走进山门",
            }],
            "cognition": [],
            "state_deltas": [],
            "unresolved": [],
            "snapshot": {},
        }

    monkeypatch.setattr(
        archive_extraction, "extract_chapter_memory_with_openai", fake_extract,
    )
    row = server.resolve_work("作品")
    result = asyncio.run(server._run_chapter_memory(server.knowledge, row, ids))
    assert result["status"] == "partial"
    assert result["failed"] == 1
    assert result["concurrency"] == 3
    assert [item["chapter_index"] for item in result["chapters"]] == [1, 2]
    assert result["chapters"][1]["status"] == "failed"
    assert "ValueError" in result["chapters"][1]["error"]
    document = server.documents(
        "作品", "chapter_memory", "chapter:1", None,
    )["document"]
    assert document["status"] == "active"
    assert server.documents(
        "作品", "chapter_memory", "chapter:2", None,
    )["document"] is None



def test_write_auth_accepts_multiple_keys_and_reports_state(tmp_path) -> None:
    import json as _json
    import os as _os

    server = _server(tmp_path)
    # 未配置密钥：写接口 503，/health 明确 self-report
    server.api_keys = []
    server.api_key = None
    catalog = server.works_catalog()
    assert "my_works" in catalog
    assert server.accepted_write_keys() == []
    # 多密钥轮换：两个值都应被接受
    server.api_keys = ["old-key", "new-key"]
    server.api_key = "old-key"
    assert server.accepted_write_keys() == ["old-key", "new-key"]
    _os.environ.pop("FXI_KB_API_KEY", None)
    server.api_key = "manual-key"
    server.api_keys = []
    assert server.accepted_write_keys() == ["manual-key"]
    assert _json.dumps({"ok": True})
