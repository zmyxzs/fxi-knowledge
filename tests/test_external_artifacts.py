"""P0 external-workbench integration: artifacts, review, context, profile, rollback."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from fxi_novel.knowledge import archive
from fxi_novel.storage.database import Database

ROOT = Path(__file__).resolve().parents[1]


def _db(tmp_path) -> Database:
    db = Database(tmp_path / "kb.sqlite3")
    db.initialize()
    archive.ensure_schema(db)
    return db


def _server(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "kb_server_external_artifacts", ROOT / "scripts" / "kb_server.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module.KnowledgeServer(tmp_path / "kb.sqlite3")


def _chapter_memory(scenes: list[dict] | None = None) -> dict:
    return {
        "scenes": scenes or [{"name": "石碑", "causal_paragraph": "他按下石碑。"}],
        "cognition": [],
        "unresolved": [],
        "state_deltas": [],
    }


# --------------------------------------------------------------------------- #
# 一、工件直入：kind / scope / I4 / review 请求体
# --------------------------------------------------------------------------- #
def test_brainstorm_spec_and_chapter_beats_accept_contracted_scopes(tmp_path) -> None:
    db = _db(tmp_path)
    spec = archive.save_document(
        db, "w1", "brainstorm_spec", "global",
        {"title": "脑洞定稿", "hook": "血脉即秩序"},
        markdown="# 脑洞定稿", status="active", source_chapters=[1, 10],
    )
    assert spec["kind"] == "brainstorm_spec"
    assert spec["scope_key"] == "global"
    assert spec["status"] == "active"

    beats = archive.save_document(
        db, "w1", "chapter_beats", "batch:1-10",
        {"batch": "1-10", "beats": ["第1章 开篇"]},
        markdown="# 细纲 1-10", status="active",
    )
    assert beats["scope_key"] == "batch:1-10"
    db.close()


def test_contracted_kinds_reject_wrong_scope_shape(tmp_path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError):
        archive.save_document(
            db, "w1", "brainstorm_spec", "batch:1-10", {"title": "x"},
        )
    with pytest.raises(ValueError):
        archive.save_document(
            db, "w1", "chapter_beats", "global", {"beats": []},
        )
    with pytest.raises(ValueError):
        archive.save_document(
            db, "w1", "chapter_beats", "batch:10-1", {"beats": []},
        )
    with pytest.raises(ValueError):
        archive.save_document(
            db, "w1", "long_term_archive", "other", {"archive": "x"},
        )
    db.close()


def test_active_save_supersedes_previous_active(tmp_path) -> None:
    db = _db(tmp_path)
    archive.save_document(
        db, "w1", "brainstorm_spec", "global", {"n": 1}, status="active",
    )
    archive.save_document(
        db, "w1", "brainstorm_spec", "global", {"n": 2}, status="draft",
    )
    latest = archive.save_document(
        db, "w1", "brainstorm_spec", "global", {"n": 3}, status="active",
    )
    documents = archive.list_documents(db, "w1", kind="brainstorm_spec")
    actives = [item for item in documents if item["status"] == "active"]
    assert [item["version"] for item in actives] == [latest["version"]]
    assert archive.get_document(
        db, "w1", "brainstorm_spec", "global", version=1,
    )["status"] == "superseded"
    assert archive.get_document(
        db, "w1", "brainstorm_spec", "global", version=2,
    )["status"] == "superseded"
    db.close()


def test_review_by_document_id_carries_note(tmp_path) -> None:
    db = _db(tmp_path)
    saved = archive.save_document(
        db, "w1", "brainstorm_spec", "global", {"n": 1}, status="draft",
    )
    reviewed = archive.review_document(
        db, "w1", action="accept", document_id=saved["id"], note="按线网定稿通过",
    )
    assert reviewed["status"] == "active"
    assert reviewed["review_note"] == "按线网定稿通过"
    db.close()


def test_server_review_accepts_document_id_body(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    saved = server.save_document("作品", {
        "kind": "chapter_beats", "scope_key": "batch:1-10",
        "content": {"beats": ["第1章"]}, "status": "draft",
    })
    document_id = saved["document"]["id"]
    reviewed = server.review_document("作品", {
        "document_id": document_id, "action": "accept", "note": "细纲通过",
    })
    assert reviewed["document"]["status"] == "active"
    assert reviewed["document"]["review_note"] == "细纲通过"


# --------------------------------------------------------------------------- #
# 二、chapter_memory 直写：单事务投影
# --------------------------------------------------------------------------- #
def test_active_chapter_memory_projects_immediately(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.save_document("作品", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": _chapter_memory(), "status": "active",
        "source_chapters": [1],
    })
    records = server.list_story_records("作品", "scene", None)
    assert records["total"] == 1
    document = server.documents(
        "作品", "chapter_memory", "chapter:1", None,
    )["document"]
    assert document["projection_status"] == "done"


def test_projection_write_is_atomic(tmp_path) -> None:
    db = _db(tmp_path)
    first = archive.save_document(
        db, "w1", "chapter_memory", "chapter:1",
        _chapter_memory([{"name": "旧场景", "causal_paragraph": "旧"}]),
        status="active", source_chapters=[1],
    )
    archive.project_document(db, "w1", first)

    # 第二行无法 JSON 序列化：整笔写入必须回滚，旧投影原样保留
    with pytest.raises(TypeError):
        archive.write_chapter_records(
            db, "w1", 1,
            [
                ("scene", {"name": "新场景", "causal_paragraph": "新",
                           "source_document_id": "doc-new"}),
                ("scene", {"name": "坏场景", "bad": {1, 2},
                           "source_document_id": "doc-new"}),
            ],
            "doc-new",
        )

    rows = archive.list_story_records(db, "w1", category="scene")
    payloads = [row["payload"] for row in rows]
    assert any(item.get("name") == "旧场景" for item in payloads)
    assert not any(item.get("name") == "新场景" for item in payloads)
    db.close()


def test_review_accept_projects_chapter_memory(tmp_path) -> None:
    db = _db(tmp_path)
    saved = archive.save_document(
        db, "w1", "chapter_memory", "chapter:2",
        _chapter_memory([{"name": "待审场景", "causal_paragraph": "待审"}]),
        status="draft", source_chapters=[2],
    )
    assert archive.list_story_records(db, "w1", category="scene") == []
    reviewed = archive.review_document(
        db, "w1", "chapter_memory", "chapter:2", saved["version"], "accept",
    )
    assert reviewed["status"] == "active"
    assert reviewed["projection"]["scene"] == 1
    db.close()


# --------------------------------------------------------------------------- #
# 三、archive_update：三块结构 + 动态状态不叠加 + accept 后晋升
# --------------------------------------------------------------------------- #
def _archive_update(module_diffs=None) -> dict:
    return {
        "review_draft": "## 阶段一\n流转\n## 阶段二\n增量\n## 阶段三\n校验",
        "module_diffs": module_diffs if module_diffs is not None else [
            {
                "module": "模块四", "field": "顾长歌.位置",
                "op": "replace", "info_type": "dynamic",
                "before": "铁匠铺", "after": "矿洞口",
            },
            {
                "module": "模块三", "field": "境界",
                "op": "replace", "info_type": "rule",
                "before": "淬体二重", "after": "淬体三重",
            },
        ],
        "updated_archive_markdown": "# 模块一 世界观\n- 凡人世界",
    }


def test_archive_update_legacy_shape_is_normalized(tmp_path) -> None:
    db = _db(tmp_path)
    saved = archive.save_document(
        db, "w1", "archive_update", "main",
        {"draft": "三阶段草稿", "archive": "# 模块一 世界观\n- 合并后"},
        status="draft", source_chapters=[3],
    )
    content = saved["content"]
    assert content["review_draft"] == "三阶段草稿"
    assert content["updated_archive_markdown"].startswith("# 模块一")
    assert content["module_diffs"] == []
    db.close()


def test_archive_update_dynamic_add_is_rejected(tmp_path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError):
        archive.save_document(
            db, "w1", "archive_update", "main",
            _archive_update([{
                "module": "模块四", "field": "伤势",
                "op": "add", "info_type": "dynamic", "after": "左臂骨裂",
            }]),
            status="draft", source_chapters=[3],
        )
    db.close()


def test_archive_update_stays_proposal_until_accepted(tmp_path) -> None:
    db = _db(tmp_path)
    proposal = archive.save_document(
        db, "w1", "archive_update", "main", _archive_update(),
        status="active", source_chapters=[3],
    )
    # 直写 active 也只能停在 reviewed：只有人工 accept 才晋升为 active 档案
    assert proposal["status"] == "reviewed"
    assert archive.get_document(
        db, "w1", "long_term_archive", "main", status="active",
    ) is None

    reviewed = archive.review_document(
        db, "w1", action="accept", document_id=proposal["id"], note="同意合并",
    )
    assert reviewed["status"] == "active"
    materialized = reviewed["materialized_document"]
    assert materialized["kind"] == "long_term_archive"
    assert materialized["status"] == "active"
    assert materialized["source_chapters"] == [3]
    assert materialized["content"]["module_diffs"][1]["info_type"] == "rule"
    db.close()


def test_second_archive_update_accept_supersedes_first(tmp_path) -> None:
    db = _db(tmp_path)
    first = archive.save_document(
        db, "w1", "archive_update", "main", _archive_update(),
        status="draft", source_chapters=[3],
    )
    archive.review_document(db, "w1", action="accept", document_id=first["id"])
    second = archive.save_document(
        db, "w1", "archive_update", "main",
        {**_archive_update(), "updated_archive_markdown": "# 模块一 世界观\n- 第二版"},
        status="draft", source_chapters=[4],
    )
    archive.review_document(db, "w1", action="accept", document_id=second["id"])
    actives = [
        item for item in archive.list_documents(db, "w1", kind="long_term_archive")
        if item["status"] == "active"
    ]
    assert len(actives) == 1
    assert actives[0]["source_chapters"] == [4]
    db.close()


# --------------------------------------------------------------------------- #
# 四、context：include_kinds / 单源互斥 / 跨作品只读参考
# --------------------------------------------------------------------------- #
def _seed_context_work(server) -> None:
    server.create_work("参考书")
    server.create_work("连载书")
    server.save_document("参考书", {
        "kind": "storyline_network", "scope_key": "batch:1-5",
        "content": {"network": "…"}, "markdown": "## 线网\n- 主线：夺碑",
        "status": "active", "source_chapters": [1, 5],
    })
    server.save_document("连载书", {
        "kind": "chapter_memory", "scope_key": "chapter:1",
        "content": _chapter_memory([{"name": "上一章场景", "causal_paragraph": "x"}]),
        "status": "active", "source_chapters": [1],
    })
    server.save_document("连载书", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "# 长期档案\n- 顾长歌在青石镇"},
        "markdown": "# 长期档案\n- 顾长歌在青石镇",
        "status": "active", "source_chapters": [1],
    })
    server.save_document("连载书", {
        "kind": "storyline_network", "scope_key": "batch:1-5",
        "content": {"network": "…"}, "markdown": "## 线网\n- 主线：验骨",
        "status": "active", "source_chapters": [1, 5],
    })


def test_context_include_kinds_limits_sources(tmp_path) -> None:
    server = _server(tmp_path)
    _seed_context_work(server)
    only_memory = server.context(
        "连载书", 2, include_kinds="chapter_memory",
    )
    kinds = [section["kind"] for section in only_memory["sections"]]
    assert kinds == ["chapter_memory"]
    assert only_memory["include_kinds"] == ["chapter_memory"]

    # 线网只在「批次已经写完、进入下一章」时才算当前批次
    default = server.context("连载书", 6)
    default_kinds = {section["kind"] for section in default["sections"]}
    assert "long_term_archive" in default_kinds
    assert "storyline_network" in default_kinds


def test_context_prefers_versioned_archive_over_canonical(tmp_path) -> None:
    server = _server(tmp_path)
    _seed_context_work(server)
    both = server.context(
        "连载书", 2, include_kinds="canonical_archive,long_term_archive",
    )
    kinds = [section["kind"] for section in both["sections"]]
    assert "long_term_archive" in kinds
    assert "canonical_archive" not in kinds
    assert "canonical_archive" in both["skipped_kinds"]


def test_context_mounts_reference_network_read_only(tmp_path) -> None:
    server = _server(tmp_path)
    _seed_context_work(server)
    mounted = server.context(
        "连载书", 2, include_kinds="long_term_archive",
        ref_work="参考书", ref_scope_key="batch:1-5",
    )
    ref_sections = [
        section for section in mounted["sections"]
        if section["kind"] == "ref_storyline_network"
    ]
    assert len(ref_sections) == 1
    assert "夺碑" in ref_sections[0]["content"]
    assert mounted["ref"]["work"] == "参考书"

    with pytest.raises(ValueError):
        server.context(
            "连载书", 2, ref_work="参考书", ref_scope_key="batch:9-12",
        )
    with pytest.raises(ValueError):
        server.context("连载书", 2, ref_work="连载书", ref_scope_key="batch:1-5")


def test_storyline_evidence_diff_roundtrip(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    server.save_document("作品", {
        "kind": "storyline_network", "scope_key": "batch:1-10",
        "content": {
            "network": "…",
            "round": 2,
            "evidence_diff": [
                {"line": "第3条", "was": "主角独自进洞", "now": "与阿禾同去",
                 "evidence_chapter": 8},
            ],
        },
        "markdown": "## 线网",
        "status": "active", "source_chapters": [1, 10],
    })
    document = server.documents(
        "作品", "storyline_network", "batch:1-10", None,
    )["document"]
    diff = document["content"]["evidence_diff"]
    assert diff[0]["evidence_chapter"] == 8
    assert diff[0]["now"] == "与阿禾同去"


# --------------------------------------------------------------------------- #
# 五、work_profile 元数据
# --------------------------------------------------------------------------- #
def test_work_profile_space_role_and_inspiration(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("连载书")
    server.create_work("爆款参考")
    profile = server.set_work_profile("连载书", {
        "space_role": "reference_study",
        "inspiration_work": "爆款参考",
        "current_chapter": 42,
    })
    assert profile["space_role"] == "reference_study"
    assert profile["inspiration_work"] == "爆款参考"
    assert profile["current_chapter"] == 42

    read_back = server.work_profile("连载书")
    assert read_back["space_role"] == "reference_study"
    assert read_back["current_chapter"] == 42

    switched = server.set_work_profile("连载书", {"space_role": "author_work"})
    assert switched["space_role"] == "author_work"
    assert switched["current_chapter"] == 42

    with pytest.raises(ValueError):
        server.set_work_profile("连载书", {"space_role": "garbage"})
    with pytest.raises(ValueError):
        server.set_work_profile("连载书", {"inspiration_work": "不存在的书"})
    with pytest.raises(ValueError):
        server.set_work_profile("连载书", {"current_chapter": 0})


# --------------------------------------------------------------------------- #
# 六、I8 单章回滚
# --------------------------------------------------------------------------- #
def test_rollback_restores_prior_archive_and_drops_later_records(tmp_path) -> None:
    server = _server(tmp_path)
    server.create_work("作品")
    for chapter in (1, 2, 3):
        server.save_document("作品", {
            "kind": "chapter_memory", "scope_key": f"chapter:{chapter}",
            "content": _chapter_memory([
                {"name": f"场景{chapter}", "causal_paragraph": f"第{chapter}章"},
            ]),
            "status": "active", "source_chapters": [chapter],
        })
    server.save_document("作品", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "# 到第2章"},
        "markdown": "# 到第2章", "status": "active", "source_chapters": [1, 2],
    })
    server.save_document("作品", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "# 到第3章"},
        "markdown": "# 到第3章", "status": "active", "source_chapters": [3],
    })

    receipt = server.rollback_work("作品", 3)
    assert receipt["ok"] is True
    assert receipt["from_chapter"] == 3
    assert receipt["deleted_story_records"] >= 1
    assert receipt["restored_archive"]["source_chapters"] == [1, 2]

    active_archive = server.documents(
        "作品", "long_term_archive", "main", None, status="active",
    )["document"]
    assert active_archive["status"] == "active"
    assert active_archive["content"]["archive"] == "# 到第2章"

    remaining = server.list_story_records("作品", None, None)
    assert all(row["chapter_index"] < 3 for row in remaining["records"])
    assert server.documents(
        "作品", "chapter_memory", "chapter:3", None,
    )["document"]["status"] == "superseded"

    with pytest.raises(ValueError):
        server.rollback_work("作品", 0)

def test_written_artifacts_are_readable_immediately(tmp_path) -> None:
    """验收：写作台写入后，GET /api/documents 与 /api/context 立刻读到最新 active。"""
    server = _server(tmp_path)
    server.create_work("连载书")
    server.save_document("连载书", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "# 第一版\n- 顾长歌在铁匠铺"},
        "markdown": "# 第一版\n- 顾长歌在铁匠铺",
        "status": "active", "source_chapters": [1],
    })
    server.save_document("连载书", {
        "kind": "long_term_archive", "scope_key": "main",
        "content": {"archive": "# 第二版\n- 顾长歌已到矿洞口"},
        "markdown": "# 第二版\n- 顾长歌已到矿洞口",
        "status": "active", "source_chapters": [2],
    })
    server.save_document("连载书", {
        "kind": "storyline_network", "scope_key": "batch:1-10",
        "content": {"network": "…"}, "markdown": "## 线网\n- 主线：验骨",
        "status": "active", "source_chapters": [1, 10],
    })

    archive_doc = server.documents("连载书", "long_term_archive", "main", None)["document"]
    assert archive_doc["status"] == "active"
    assert archive_doc["version"] == 2
    assert "矿洞口" in archive_doc["content"]["archive"]

    context = server.context("连载书", 11)
    sections = {section["kind"]: section["content"] for section in context["sections"]}
    assert "矿洞口" in sections["long_term_archive"]
    assert "第一版" not in sections["long_term_archive"]
    assert "验骨" in sections["storyline_network"]
    actives = [
        item for item in server.documents(
            "连载书", "long_term_archive", None, None,
        )["documents"]
        if item["status"] == "active"
    ]
    assert len(actives) == 1
