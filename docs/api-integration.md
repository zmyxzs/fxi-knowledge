# fxi-knowledge 对外 API 接入规范

> 面向上层项目：同人写作助手 / 原创写作助手 / 剧情检索工具
> 版本：V2（2026-11-18）· 母库：《斗罗大陆1》1052 章

---

## 1. 概览

fxi-knowledge 把整本小说解析成「可查询的状态库」：章节 → 场景事件 → 五元组事实（`char / ability / asset / rel / cog / thread / rule / map`）→ canonical 档案。上层写作项目通过 HTTP 读取这些档案，并在写完后回写章节、自动入库与审计。

```text
   原著 TXT ──► 切章(≤3500字) ──► chapter-unified 单次抽取 ──► canonical 母库(1052章)
                                                                    │
   同人写作助手 ──► /api/timeline_map 选分叉点                        │
                ──► /api/fanfic_pack 取写作上下文 ───────────────────┘(overlay 只读原著 ≤ 分叉章)
                ──► POST /api/fanfic_commit 写后入库 + 吃素审计
```

### 1.1 Base URL

```text
http://127.0.0.1:8766          # 默认本地端口；--port 可改
```

生产母库路径：`data/kb/fxi_kb_prod.sqlite3`（117.7 MB，只读备份在 `data/kb/backups/`）。

启动：

```bash
export FXI_KB_API_KEY="your-secret"          # 写接口鉴权，必须设置
python scripts/kb_server.py --database data/kb/fxi_kb_prod.sqlite3 --port 8766
```

### 1.2 鉴权

| 类型 | 说明 |
|---|---|
| 读接口 | 无需鉴权（`/health`、`/api/entity`、`/api/context`、`/api/timeline_map` …） |
| 写接口 | 需要 `X-API-Key: <FXI_KB_API_KEY>`；缺失返回 `503`，错误返回 `401` |

```bash
curl -H "X-API-Key: your-secret" -X POST http://127.0.0.1:8766/api/works -d '{"title":"新作品"}'
```

### 1.3 通用约定

- 请求体：`application/json`（UTF-8）。GET 参数需 URL 编码（中文作品名、人物名）。
- 时间/章节：`chapter_index` 是**入库序号**（1 起，严格连续），与原著章号不一定相同；原著章号见返回的 `novel_chapter` 或在标题中。
- 同人作品通过 profile 绑定 `parent_work_id` + `divergence_chapter` 后，所有读接口自动叠加原著（严格截断在分叉章），同人自己的写入覆盖其上。
- 错误响应统一为 `{"error": "<message>"}`，HTTP 400/401/404/503。

---

## 2. 作品与同人分叉配置

### 2.1 创建作品 `POST /api/works` 🔒

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | string | ✅ | 作品名，全局唯一；同人作品建议 `原著名_xx分叉` |
| `description` | string | ✖ | 备注 |

```bash
curl -X POST http://127.0.0.1:8766/api/works \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"title":"斗罗同人_小舞不死线","description":"从原著第 500 章分叉"}'
```

```json
{ "id": "9f1c...", "title": "斗罗同人_小舞不死线", "space": "writing", "status": "active" }
```

### 2.2 绑定分叉点 `POST /api/work_profile` 🔒

| 字段 | 类型 | 说明 |
|---|---|---|
| `work` | string | 作品名（同人作品） |
| `parent_work_id` | string | 父作品**标题或 id**（如 `"斗罗大陆"`） |
| `divergence_chapter` | int | 分叉章：原著该章**之后**的剧情对同人不可见 |
| `protagonist_name` | string | 主角标准名（如 `"唐三"`），用于漏斗 Hot 层与脱敏 `[主角]` |
| `read_layer` | string | `canonical`（默认自动）或 `evidence` |

```bash
curl -X POST http://127.0.0.1:8766/api/work_profile \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"work":"斗罗同人_小舞不死线","parent_work_id":"斗罗大陆",
       "divergence_chapter":500,"protagonist_name":"唐三"}'
```

响应（节选）：

```json
{
  "work_id": "9f1c...",
  "parent_work_id": "384cb956cf104e8486edf1b33bc3d4e8",
  "divergence_chapter": 500,
  "protagonist_name": "唐三",
  "read_layer": "canonical"
}
```

> **语义**：读接口看到的是「原著 ≤ 500 章的状态 + 同人自己的写入」，原著 501 章之后**完全不可见**（防剧透泄漏）。

---

## 3. `GET /api/timeline_map` — 原著时间轴与分叉点导航

按章节顺序返回每章标题、核心事件、新登场人物、新获能力/资产；带 `q` 时直接给出命中章号，用来一键确定 `divergence_chapter`。

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `work` | string | — | 作品名 |
| `from_chapter` | int | 1 | 起始章 |
| `to_chapter` | int | 末章 | 结束章 |
| `q` | string | — | 关键词：事件名/人物/机缘/地点，如 `冰火两仪眼` |

```bash
curl "http://127.0.0.1:8766/api/timeline_map?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&from_chapter=231&to_chapter=233"
curl "http://127.0.0.1:8766/api/timeline_map?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&q=%E5%86%B0%E7%81%AB%E4%B8%A4%E4%BB%AA%E7%9C%BC"
```

响应：

```json
{
  "work": "斗罗大陆",
  "from_chapter": 231, "to_chapter": 233,
  "chapter_count": 3,
  "chapters": [
    {
      "chapter_index": 232,
      "novel_chapter": 231,
      "title": "第0231章 冰火两仪眼（中）",
      "events": ["冰火两仪眼现身", "五成把握之争", "独孤博离去与禁泉之诫", "药园勘察与雪蚕之喜"],
      "new_characters": ["唐三", "独孤博"],
      "new_abilities": [],
      "new_assets": [],
      "threads": [{"thread": "独孤博剧毒之困", "status": "progressing"}]
    }
  ],
  "query": "冰火两仪眼",
  "matches": [231, 232, 233, 234, 239, 243, 244, 246, 248, 297, 307, 308, 380, 476, 478, 836, 838, 848, 958],
  "match_chapters": [231, 232, 233]
}
```

> 无 `q` 时不含 `query` / `matches`；`novel_chapter` 仅当标题含「第N章」时出现。

---

## 4. `GET /api/fanfic_pack` — 写前一站式上下文包

一次拿到「当前状态 + 重点人物档案 + 蝴蝶效应账本 + 原著先知窗口」，并额外拼好一份可直接塞进 LLM 的 `markdown_prompt`。

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `work` | string | — | **同人作品名** |
| `chapter` | int | 1 | 即将写的同人章号 |
| `window` | int | 10 | 先知窗口：原著 `divergence+1 … divergence+window` |
| `focus_entities` | string | — | 逗号分隔的拟出场人物，如 `唐三,小舞` |

```bash
curl "http://127.0.0.1:8766/api/fanfic_pack?work=%E6%96%97%E7%BD%97%E5%90%8C%E4%BA%BA_ch25%E5%88%86%E5%8F%89&chapter=2&window=10&focus_entities=%E5%94%90%E4%B8%89,%E5%B0%8F%E8%88%9E"
```

响应结构：

```json
{
  "work": "斗罗同人_ch25分叉",
  "chapter": 2,
  "context_funnel": {
    "total_chars": 4269,
    "sections": [{"name": "hot", "label": "热度层：主角与近 12 章活跃角色", "chars": 3385}],
    "markdown": "## 分热度档案\n## 热度层…",
    "hot_people": ["唐三", "唐昊", "小舞", "玉小刚", "王圣", "老杰克"]
  },
  "focus_dossiers": [
    {
      "name": "唐三",
      "voiceprint": "瘦小沉稳，神情淡然，说话简短客气",
      "char": {"identity": "唐门弟子（前世外门天才，转生此世）…", "status": "…", "realm_power": "…", "location": "…"},
      "abilities": [{"name": "外附魂骨", "value": "祭坛所得的远古外附魂骨，可主动外放增幅体魄"}],
      "assets": [{"name": "玄天宝录", "value": "记载唐门六种武功的典籍"}],
      "relations": [{"from": "唐三", "to": "玉小刚", "relation": "决裂师徒", "value": "surface:决裂师徒;attitude:公开质疑、拒绝受制;since:同人第1章", "chapter": 1}],
      "cognition": [{"topic": "玄天功停滞", "content": "唐三隐约觉得玄天功无法突破与武魂有关"}]
    }
  ],
  "butterfly_effects": {
    "summary": "覆盖状态 1 条、新增能力 1 项、新增资产 0 项、改变关系 1 条、新开线程 1 条",
    "overridden_state": [{"entry_key": "char:唐三:location", "subject": "唐三", "key": "location", "value": "诺丁学院后山祭坛", "chapter": 1, "base": {"base_chapter": 25, "base_work": "斗罗大陆"}}],
    "added_abilities": [{"entry_key": "ability:唐三:外附魂骨", "key": "外附魂骨", "value": "…"}],
    "added_assets": [],
    "changed_relations": [{"entry_key": "rel:唐三:玉小刚", "value": "surface:决裂师徒;…"}],
    "new_threads": [{"entry_key": "thread:全局:外附魂骨的秘密", "status": "open"}]
  },
  "canon_horizon": {
    "overlay": {"parent_id": "384cb956…", "parent_title": "斗罗大陆", "divergence_chapter": 25},
    "window": {"from": 26, "to": 35},
    "events": [{"name": "食堂受辱与退让", "chapter": 26, "cause": "…", "narrative": "…", "outcome": "…"}],
    "threads": [],
    "new_characters": [{"name": "小舞", "chapter": 26, "detail": "voiceprint：身材与唐三相仿的小萝莉"}],
    "opportunities": [{"kind": "asset", "owner": "玉小刚", "name": "武魂殿第三等手令", "value": "…", "chapter": 35}]
  },
  "markdown_prompt": "# 同人写作上下文：斗罗同人_ch25分叉 第 2 章\n\n## 分热度档案…"
}
```

> `butterfly_effects` 是**硬约束**：这些事实已偏离原著，写作提示里必须遵守，不得写回原著老路。

---

## 5. `POST /api/fanfic_commit` — 写后一键入库 + 吃书审计 🔒

上传刚写好的同人章节 → 跑 `chapter-unified` 解析 → 写入同人 canonical（overlay）→ 自动审计。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `work` | string | ✅ | 同人作品名 |
| `chapter_index` | int | ✅ | 同人章号（与 pack 的 `chapter` 对应） |
| `title` | string | ✖ | 章节标题，缺省 `第N章` |
| `content` | string | ✅ | 章节正文（建议 ≤ 3500 字，超过请自行切分） |

```bash
curl -X POST http://127.0.0.1:8766/api/fanfic_commit \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"work":"斗罗同人_ch25分叉","chapter_index":2,
       "title":"第2章 魂骨反噬与大师的最后通牒",
       "content":"唐三在后山石台上盘坐，外附魂骨刚一外放，后背便传来针刺般的剧痛……"}'
```

响应：

```json
{
  "status": "completed",
  "work": "斗罗同人_ch25分叉",
  "chapter_index": 2,
  "source_id": "a7df9acf5ef55cecbb0455f4a5b3276f",
  "applied_deltas": {"applied": 7, "archived": 0, "deleted": 0, "merged": 0, "stale_skipped": 0},
  "deltas": 7,
  "scenes": 2,
  "failed_chapters": [],
  "audit_warnings": ["吃书风险：素云涛 已死亡，本章却再次出场", "吃书风险：本章动用了尚未获得的技能「海神的黄昏」"]
}
```

| 字段 | 说明 |
|---|---|
| `status` | `completed` / `partial` / `failed` |
| `applied_deltas` | 五元组写入统计；`stale_skipped` 为回填旧章时被保护的过期行 |
| `failed_chapters` | 解析失败章（可原样重试，接口幂等） |
| `audit_warnings` | 吃书审计：①已死亡角色再次出场 ②动用了尚未获得的技能 |

> 该调用**同步阻塞**（内含一次 LLM 解析，约 7–10 秒/章）。批量写入请串行，客户端超时建议 ≥ 240s。

---

## 6. `GET /api/deconstruct` — 拆书脱敏导出节拍骨架

导出指定章区间的「节拍骨架」（起因/过程/结果/标签 + 线程 + 五元组类别分布），可选把专有名词替换成结构化代号，用于仿写训练与线网→新书细纲。

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `work` | string | — | 作品名 |
| `from_chapter` | int | 1 | 起始章 |
| `to_chapter` | int | =from | 结束章 |
| `mask_entities` | `0`/`1` | `1` | 是否脱敏 |
| `include_network` | `0`/`1` | `0` | 是否附带线网（`storyline_network`） |

```bash
# 轻量骨架（默认，毫秒级）
curl "http://127.0.0.1:8766/api/deconstruct?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&from_chapter=1&to_chapter=5&mask_entities=1"

# 附带线网（首次约 2–4 分钟；已有缓存则秒回）
curl "http://127.0.0.1:8766/api/deconstruct?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&from_chapter=1&to_chapter=10&include_network=1&mask_entities=1"
```

#### `include_network=1` 的语义

1. 读 **V2 `chapter-unified` 章节记忆**（场景/认知/未决线索）构造线网输入，不依赖原始正文。
2. 首轮生成后，用**后续 3 章**的事件与线程状态做**二轮纠偏**（`round=2`），产出不含章节号、只用事件名锚定。
3. 生成结果写入 `kb_document(kind=storyline_network, scope_key=batch:{from}-{to})`；同区间再次请求直接读缓存（`cached=true`）。
4. `mask_entities=1` 时线网正文与骨架同样执行代号脱敏，共享同一份 `mask_legend`。

响应追加字段：

```json
{
  "storyline_network": {
    "available": true,
    "scope_key": "batch:1-10",
    "cached": false,
    "round": 2,
    "chars": 13574,
    "issues": [],
    "network": "一、拆解定位\n- 风格基调：…\n- 主驱动力：[人物A]携[势力1]记忆与武学根底…",
    "mask_legend": {"唐三": "[主角]", "唐门": "[势力1]", "…": "…"}
  }
}
```

`include_network=0` 时该字段为 `null`。线网正文同样受 `/api/context` 的预算约束：只有当某批次线网覆盖到当前章附近（落后 ≤ 40 章）时才注入上下文，且最多 3000 字。

响应：

```json
{
  "work": "斗罗大陆",
  "from_chapter": 1, "to_chapter": 5, "mask_entities": true,
  "chapters": [
    {
      "chapter": 1,
      "beats": [
        {
          "name": "[地点2]山顶晨修",
          "tag": "setback",
          "cause": "[主角]为修炼[能力12]与[能力6]，天蒙蒙亮便登上村旁百米小山包。",
          "narrative": "他在山顶盘坐调息，盯着东方鱼肚白中隐现的紫气……",
          "outcome": "[能力12]仍卡在第一重瓶颈，已持续三个月……",
          "participants": ["[主角]"]
        }
      ],
      "threads": [{"thread": "魂环获取之谜", "status": "open", "summary": "…"}],
      "delta_categories": {"char": 1, "rule": 1}
    }
  ],
  "mask_legend": {
    "唐三": "[主角]", "唐昊": "[人物A]", "小舞": "[人物G]",
    "唐门": "[势力3]", "圣魂村": "[地点2]",
    "玄天功": "[能力12]", "玄天宝录": "[道具5]"
  }
}
```

代号规则：`[主角]` 主角 · `[人物A]…` 其他人物 · `[能力N]` 技能/魂技 · `[道具N]` 物品 · `[地点N]` 地点 · `[势力N]` 门派/学院/帝国。

---

## 7. 查询类接口

### 7.1 `GET /api/entity` — 实体档案

| 参数 | 类型 | 说明 |
|---|---|---|
| `work` | string | 作品名 |
| `name` | string | 标准人名（别名会自动解析） |
| `at_chapter` | int | 取该章时点的状态（变更日志回放，不返回更晚的更新） |
| `limit` | int | 事件/关系/认知/线程各列表条数，默认 20 |

```bash
curl "http://127.0.0.1:8766/api/entity?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&name=%E5%94%90%E4%B8%89&at_chapter=500"
```

```json
{
  "work": "斗罗大陆", "canonical_name": "唐三", "aliases": ["三哥", "小三", "海神"],
  "canonical": [
    {"entry_key": "char:唐三:identity", "chapter_index": 497,
     "payload": {"subject": "唐三", "predicate": "identity",
                 "value": "唐门内门弟子（掌门追封）、…、昊天宗认祖归宗弟子",
                 "members": ["唐门内门弟子（掌门追封）", "…"], "ns": "char"}}
  ],
  "events": [{"name": "…", "chapter": 231, "cause": "…", "narrative": "…", "outcome": "…", "origin": "canon"}],
  "relations": [{"from": "唐三", "to": "玉小刚", "relation": "师徒", "value": "surface:师徒;attitude:敬重", "chapter": 20}],
  "knowledge": [{"holder": "唐三", "type": "false_belief", "content": "…", "chapter": 10, "origin": "canon"}],
  "threads": [{"thread": "魂环获取之谜", "transition": "resolved", "chapter": 45, "origin": "canon"}],
  "counts": {"canonical": 361, "events": 1604, "relations": 42, "knowledge": 173, "threads": 418}
}
```

> 同人作品调用时，`events` / `threads` / `knowledge` / `relations` 自动包含原著 ≤ 分叉章的部分，并用 `origin: canon | fanon` 标注来源。

### 7.2 `GET /api/relations` — 关系列表

| 参数 | 类型 | 说明 |
|---|---|---|
| `work` | string | 作品名 |
| `from_name` / `to_name` | string | 按起点/终点过滤 |
| `limit` | int | 默认 100 |

```bash
curl "http://127.0.0.1:8766/api/relations?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&from_name=%E5%94%90%E4%B8%89&limit=5"
```

```json
{
  "work": "斗罗大陆", "total": 243,
  "items": [
    {"from": "唐大先生", "to": "唐三", "relation": "掌门与弟子",
     "value": "surface:掌门与弟子;attitude:痛惜、认可为二百年最出色的天才;since:第1章鬼见愁对峙",
     "chapter": 1, "evidence": ""}
  ]
}
```

### 7.3 `GET /api/knowledge` — 认知/信息差

| 参数 | 类型 | 说明 |
|---|---|---|
| `work` | string | 作品名 |
| `holder` | string | 认知持有者 |
| `max_chapter` | int | 截至该章 |
| `limit` | int | 默认 100 |

```bash
curl "http://127.0.0.1:8766/api/knowledge?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&holder=%E5%94%90%E4%B8%89&max_chapter=500&limit=3"
```

```json
{
  "work": "斗罗大陆", "total": 359,
  "items": [
    {"holder": "唐三", "type": "false_belief", "content": "猜测魂环是玄天功突破瓶颈的关键，尚未证实",
     "audience": ["唐三"], "chapter": 10, "evidence": "虽然他也不敢肯定自己的猜测是否正确",
     "source_document_id": null, "origin": "canon"}
  ]
}
```

`type` 取值：`judgment`（判断）· `known_secret`（信息差：只有他知道）· `false_belief`（错误认知）。

### 7.4 `GET /api/search` — 原文词法检索

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `q` | string | — | 关键词 |
| `work` | string | 全部 | 限定作品 |
| `top_k` | int | 10 | 返回条数 |

```bash
curl "http://127.0.0.1:8766/api/search?q=%E5%86%B0%E7%81%AB%E4%B8%A4%E4%BB%AA%E7%9C%BC&work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&top_k=3"
```

```json
{
  "work": "斗罗大陆", "mode": "lexical",
  "hits": [
    {"score": 0.0164, "chapter_index": 231, "source": "第0231章 冰火两仪眼（中）",
     "cards": [], "text": "钟灵天下之秀，天地灵气所聚集之所……"}
  ],
  "inactive_entities": []
}
```

### 7.5 其它常用读接口

| 接口 | 参数 | 用途 |
|---|---|---|
| `GET /api/context` | `work` `chapter` `max_chars` `funnel(0/1)` | 写下一章用的分级档案（Hot/Warm/Cold），总量封顶 8000 字 |
| `GET /api/canon_horizon` | `work` `window` | 先知窗口：分叉后 N 章的原著事件/机缘/新人物 |
| `GET /api/events` | `work` `chapter` | 某章场景事件 |
| `GET /api/story` | `work` `category` | 任意结构化故事记录 |
| `GET /api/canonical` 🔒 | `work` `module` `subject` | canonical 原始行 |
| `GET /api/archive_changes` 🔒 | `work` `chapter_index` | 变更日志（回放依据） |
| `GET /health` | — | 存活与作品列表 |

```bash
curl "http://127.0.0.1:8766/api/context?work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&chapter=1052"
```

```json
{
  "work": "斗罗大陆", "chapter_index": 1052, "read_layer": "canonical",
  "budget_chars": 60000, "total_chars": 7821, "truncated": false,
  "sections": [
    {"name": "canonical_funnel", "label": "分热度档案", "chars": 6836},
    {"name": "chapter_memory", "label": "上一章章节记忆", "chars": 985}
  ],
  "funnel": {"hot_people": ["唐三", "小舞", "…"], "warm_people": ["…"],
             "dropped": {"resolved_threads": 3, "consumed_assets": 0}}
}
```

---

## 8. 典型接入流程

```text
① 建同人作品      POST /api/works                {title}
② 定分叉点        GET  /api/timeline_map?q=小舞献祭     → matches=[...]
                  POST /api/work_profile          {parent_work_id, divergence_chapter}
③ 写前取包        GET  /api/fanfic_pack           {work, chapter, focus_entities}
                  → 把 markdown_prompt 直接喂给写作模型
④ 写完入库        POST /api/fanfic_commit         {work, chapter_index, title, content}
                  → 看 audit_warnings 决定是否改写
⑤ 循环 ③④ 直到写完；需要复刻原著桥段时用 GET /api/deconstruct 取脱敏骨架
```

### 8.1 幂等与重建

- `fanfic_commit` 对同一 `chapter_index` 重复调用会**覆盖**该章解析结果（不是追加），可安全重试。
- 批量解析脚本 `scripts/kb_ingest_book.py` 支持断点续跑：已存在 active `chapter_memory` 的章号自动跳过。

```bash
FXI_KB_UNIFIED=1 FXI_KB_MEMORY_CONCURRENCY=6 \
python scripts/kb_ingest_book.py --database data/kb/fxi_kb_prod.sqlite3 \
  --work 斗罗大陆 --parse --wave 6 --concurrency 6 --max-chapters 50
```

### 8.2 性能参考（母库 1052 章、2800 canonical 行、6628 证据行）

实测（同机、SQLite 单文件、`fxi_kb_prod.sqlite3`）：

| 调用 | 首调（冷） | 复调（热，命中进程内缓存） |
|---|---|---|
| `/api/entity?at_chapter=500` | ~1.9 s | **~210 ms** |
| `/api/entity?at_chapter=1052` | ~2.0 s | **~210 ms** |
| `/api/context?chapter=500` | ~0.7 s | **~80 ms** |
| `/api/context?chapter=1052` | ~1.1 s | **~70 ms** |
| 变更日志回放（内部） | ~0.5 s | ~50 ms |
| `/api/timeline_map?q=` | ~1 s | ~1 s（不走缓存） |

> 读接口带**状态指纹缓存**：以 `kb_archive_change` 的行数/最大 rowid + `kb_document` 版本号作为 key，任何写入都会自动失效，不需要手动清理。
> 冷启动成本主要在变更日志回放（重建某章时点的 canonical 快照）。若上层需要稳定 <200 ms，可先预热：启动后对常用章号各调一次 `/api/context`。
> `/api/entity` 冷调还聚合 9 类数据（场景/关系/认知/线程的全量计数）；只画画廊面板时用 `/api/context` + `/api/knowledge` 更轻。

---

## 9. 字段与枚举速查

| 命名空间 | 含义 | 典型 `predicate`/`key` |
|---|---|---|
| `char` | 人物固定槽位 | `identity`（集合，≤8，前 2 为根骨，LRU 淘汰）、`status` / `location` / `realm_power` / `motivation` / `voiceprint` / `disguise`（标量） |
| `ability` | 技能/魂技/功法 | 玄天功、紫极魔瞳、八蛛矛 |
| `asset` | 法宝/暗器/典籍/天材地宝 | 玄天宝录、二十四桥明月夜 |
| `rel` | 人物关系 | value 形如 `surface:师徒;attitude:敬重;since:第20章` |
| `cog` | 认知与信息差 | `type`: `known_secret` / `false_belief` / `judgment` |
| `thread` | 线索（全书长线 + 阶段主线） | `status`: `open` / `progressing` / `blocked` / `resolved` |
| `rule` | 世界规则/修炼铁律 | 魂环须本人击杀且一时辰内吸收 |
| `map` | 地图/地点 | 猎魂森林、冰火两仪眼 |

`entry_key` 规范：`{ns}:{subject}:{predicate}`，例如 `char:唐三:identity`、`rel:唐三:玉小刚`、`thread:全局:双生武魂秘密`。

---

## 10. 限制与已知边界

1. **章节序号 ≠ 原著章号**：超长章（>4500 字）已切分为 2000–3500 字，故 687 章 → 1052 个 `chapter_index`。请用 `novel_chapter` 或标题中的「第N章」对齐原著。
2. **同人 canonical 只读继承**：原著数据不在同人库里复制，每次读都要回放父库变更日志（已加进程内缓存）。
3. **脱敏是规则级**：靠后缀词表 + 实体表识别专名，正文里临时出现的未登记专名可能漏替换。
4. **`fanfic_commit` 同步阻塞**：单章 7–10 秒；并发上限由 `FXI_KB_MAX_CONCURRENCY`（默认 8）控制，超出返回 503。
5. **吃书审计是启发式**：只覆盖「已死角色出场」「未获得技能」，不含时间线矛盾、设定冲突等深度检查。

---

维护：`docs/api-integration.md` · 母库 `data/kb/fxi_kb_prod.sqlite3` · 备份 `data/kb/backups/`（只读）


---

## 11. 写作与剧情规划工作流（`/api/writing/*`）

四个接口服务于「立项 → 10 章规划 → 同人截胡 → 单章扩写」。全部**只读**、`chapter_index <= at_chapter` 硬锁，不返回任何未来信息；POST 接口不需要写密钥。

```bash
# ① 10 章规划上下文包（4,000–6,500 字）
curl -X POST http://127.0.0.1:8766/api/writing/plan_pack -H 'Content-Type: application/json' -d '{
  "work": "斗罗大陆", "at_chapter": 50, "plan_window": 10,
  "focus_entities": ["唐三", "小舞", "玉小刚"],
  "benchmark_work": null, "benchmark_range": null
}'

# ② 按需查询路由（agent tool-calling）
curl -X POST http://127.0.0.1:8766/api/writing/query -H 'Content-Type: application/json' -d '{
  "work": "斗罗大陆", "at_chapter": 50, "intent": "item_lineage",
  "targets": ["玄天功", "昊天锤"], "expand_related": true
}'

# ③ 同人分叉状态机 + 先知截胡雷达
curl "http://127.0.0.1:8766/api/writing/fanfic_horizon?canon_work=%E6%96%97%E7%BD%97%E5%A4%A7%E9%99%86&divergence_chapter=230&lookahead=30"

# ④ 单章扩写表演包（1,500–2,500 字）
curl -X POST http://127.0.0.1:8766/api/writing/scene_pack -H 'Content-Type: application/json' -d '{
  "work": "斗罗大陆", "at_chapter": 48,
  "participants": ["唐三", "小舞", "王圣"], "location": "诺丁学院"
}'
```

| 接口 | 主要返回块 | 用途 |
|---|---|---|
| `plan_pack` | `capability_boundary_lock` / `active_threads` / `information_gaps` / `linked_rules_and_maps` / `benchmark_rhythm` | 细纲生成前的一票否决边界检查与悬念燃料 |
| `query` | 按 `intent` 返回 `dossiers` / `hostile_relations` / `lineage` / `lore` | 规划 Agent 动态调取，`accepts expand_related` 可一键展开一度关联 |
| `fanfic_horizon` | `world_state_at_divergence` / `interceptable_opportunities` / `upcoming_canon_events` | 同人分叉零拷贝复用母库，输出「可截胡机缘 + 剧情风暴时间表」 |
| `scene_pack` | `cast`（voiceprint/identity/realm_power/status/ability/asset）/ `relations` / `information_gaps` / `location` | 单章正文扩写的高浓度表演包 |

`GET /api/writing/intents` 返回 4 类 intent 的说明，可直接转成 tool schema。


---

## 12. 作品隔离与双层继承（作者连载 vs 拆书母库）

### 12.1 作品分类（`kb_works_meta`）

| 字段 | 说明 |
|---|---|
| `work_id` | 主键 |
| `work_type` | `reference_canon`（其他作者原著/拆书资料，**只读保护**）/ `author_work`（作者自己的连载作品，可写） |
| `mode` | `fanfic` / `original` |
| `parent_work_id` | 同人绑定的母库 |
| `fork_at_chapter` | 同人起点锚定的原著章号 |
| `current_chapter` | 作者当前连载章号 |
| `protagonist` | 本作主角 |
| `settings_json` | 私设（初始 deltas）原文 |

首次访问 `GET /api/works/catalog` 会自动为所有存量作品回填元数据：有 canonical 内容的默认视为 `reference_canon`，空作品默认 `author_work`。

### 12.2 作品目录与建号绑定

```bash
# 书架分组
curl http://127.0.0.1:8766/api/works/catalog
# → {"my_works":[…], "reference_works":[…], "total":2}

# 建号 + 自然语言起点自动定位
curl -X POST http://127.0.0.1:8766/api/works/create_or_bind \
  -H 'X-API-Key: <key>' -H 'Content-Type: application/json' -d '{
    "title": "斗罗同人：从诺丁学院开始", "mode": "fanfic",
    "parent_work": "斗罗大陆", "start_anchor_query": "诺丁学院",
    "protagonist": "林玄",
    "initial_deltas": [
      {"ns":"char","sub":"林玄","key":"identity","op":"set","val":"诺丁学院七舍工读生","ev":"私设"},
      {"ns":"ability","sub":"林玄","key":"破妄洞悉之瞳","op":"set","val":"可看破武魂本质与技能破绽","ev":"金手指"}
    ]}'
```

`start_anchor_query` 的定位打分：场景名含锚点 +5、场景正文含锚点 +2、章节记忆出现次数 +min(n,5)，然后在得分 ≥ max(4, 0.6×最高分) 的章节里取**最早**的一章（"初次抵达"优先于"被提及最多"）。实测「诺丁学院」→ **ch18**（候选 ch18=9 / ch19=8 / ch56=7 / ch16=4 / ch20=4），并返回 `anchor_excerpt` 与 `participants=["唐三","老杰克"]`。

### 12.3 双层叠加继承（母库 ≤ fork + 本书 ≤ current）

`plan_pack` / `query` / `scene_pack` / `fanfic_horizon` 对 `author_work` 一律走 `archive.layered_canonical_rows()`：

1. 底层：`parent_work_id` 在 `chapter <= fork_at_chapter` 的 canonical 记录；
2. 上层：本作 `chapter <= at_chapter` 的 canonical，按 `entry_key` 覆盖（返回体带 `layer_source: author_overlay`）；
3. 原创主角/金手指（如 `ability:林玄:破妄洞悉之瞳`）直接并入；
4. 母库写入路径完全封闭——`layered_canonical_rows` 只读，母库 canonical 条数不变。

### 12.4 章节完稿归档

```bash
curl -X POST http://127.0.0.1:8766/api/writing/commit_chapter \
  -H 'X-API-Key: <key>' -H 'Content-Type: application/json' -d '{
    "work": "斗罗同人：从诺丁学院开始", "my_chapter": 1,
    "canon_ref_chapter": 19, "advance_fork_chapter": true,
    "title": "第1章 七舍初见", "prose": "林玄背着断刃古剑走进七舍…",
    "deltas": [{"ns":"asset","sub":"林玄","key":"唐门武学","op":"set","val":"提前学到的唐门入门武学","ev":"正文"}],
    "scenes": [{"name":"七舍初见","who":["林玄","唐三"],"cause":"…","narrative":"…","outcome":"…","tag":"reveal","ev":"正文"}]
  }'
```

- 目标为 `reference_canon` → **HTTP 400**：`该作品是拆书参考资料库（reference_canon），只读保护，禁止写入正文章节`
- 成功时：`deltas` 走与拆书相同的规范化管线（含 `sub_items`/`related_keys`/changelog），`current_chapter` +1，`advance_fork_chapter=true` 时同步推进 `fork_at_chapter`。

### 12.5 先知截胡雷达的截胡过滤

传入 `fanfic_work` 后，母库未来机缘中**已被本书获取或原创**的同名 `asset/ability` 会被移出 `interceptable_opportunities`，并列入 `already_intercepted`。实测：作者提前拿到「唐门武学」后，清单 12 → 11，`already_intercepted: ["唐门武学"]`。


---

## 13. 增强件：线网批次与语义映射表

### 13.1 线网批次（`storyline_network`）

按批次生成、写入 `kb_document(kind=storyline_network, scope_key=batch:A-B)`，命中即缓存：

```bash
python scripts/build_storyline_batches.py \
  --database data/kb/fxi_kb_prod.sqlite3 --work 斗罗大陆 \
  --from-chapter 1 --to-chapter 60 --batch-size 10 \
  --report .tmpbench/storyline_report.json
```

母库现状（《斗罗大陆》）：**batch 1-10 / 11-20 / 21-30 / 31-40 / 41-50 / 51-60 共 6 份**，合计 67,785 字，全部 `round=2`、`issues=[]`，耗时 1,062 秒（约 3 分钟/批）。`/api/context` 只在某批次落后 ≤40 章且总量≤3,000 字时注入，因此 ch1–100 区间的上下文里会带"当前线网"节。

### 13.2 语义映射表（`kb_semantic_map`）

```bash
# 结构层（0 token）：同义/父子/跨槽位关联的确定性推断
python scripts/replay_canonical.py --database … --work 斗罗大陆   # 重放时自动读表
```

- 表结构：`(work_id, src_ns, sub, src_key, op_type)` 唯一，`op_type ∈ alias / sub_item / re_route / related_keys`
- 结构层规则：
  - `related_keys`：A 的正文提到另一实体的 key（跨 ns）→ 单向挂接
  - `sub_item`：**仅当提及出现在枚举句式**（`含X等…` / `包括X` / `另有X`，且必须有顿号或「等」）才挂子项，普通叙述提及不挂——否则会出现「观音泪 → 玄天功」这类把核心功法错挂成子招的问题
  - `alias`：同角色同 ns 下名字 Dice ≥0.75 且描述互相包含，保留更长的写法（自映射自动丢弃）
  - `re_route`：旧格式无命名空间时按谓词词根桥接
- 母库现状：**345 条 related_keys 映射**；canonical 中 477 行带 `related_keys`、17 行带 `sub_items`
- `run_alignment(force=True)` 会先清空该作品的旧映射再重建，避免历史脏映射（如错挂的 `sub_item`）永久滞留

### 13.3 关于 LLM 语义层（未交付）

该网关的四个模型（`cn:glm-5.3` / `cn:deepseek-v4.1-flash` / `cn:space-bunny` / `cn:deepseek-v4-pro`）在四种输出协议（JSON、管道行、编号整数对、Y/N 字母串）下均返回散文或复述输入，`kb_semantic_map` 的 LLM 层命中为 0。代码路径保留（`align_by_subject`），换到守约的模型即可启用。


### 13.4 母库线网覆盖现状（《斗罗大陆》）

```text
批次: 36 份（batch:1-10 … batch:351-360），章节覆盖 ch1–360
合计 431,215 字，单批 8,108–16,090 字
全部 status=active、round=2、issues=[]，校验零告警，无章节号残留
```

生成脚本：`scripts/build_storyline_batches.py --from-chapter 1 --to-chapter 200 --batch-size 10`（约 50 分钟 / 14 批，含缓存命中）。

**校验修复**：模型偶尔会写 `## 拆解定位`（漏掉序号）或 `# 三 分线说明书`，导致九节校验全部报"缺少章节"并被存成 draft。`renumber_storyline_sections()` 会在校验前按固定节序补回 `一、二、…`，不再浪费一次生成（实测两批重跑后 issues 归零）。

`/api/context` 实测（线网注入上限 3,000 字、总预算 8,000 字仍守住）：

```text
ch55 : total=7829  分热度档案=3931 | 上一章章节记忆=890  | 当前线网=3008
ch120: total=7829  分热度档案=3876 | 上一章章节记忆=945  | 当前线网=3008
ch200: total=7829  分热度档案=4131 | 上一章章节记忆=690  | 当前线网=3008
ch260: total=7829  分热度档案=4231 | 上一章章节记忆=590  | 当前线网=3008
ch360: total=7829  分热度档案=4146 | 上一章章节记忆=675  | 当前线网=3008
ch420: total=7821  分热度档案=6897 | 上一章章节记忆=924  （线网落后 60 章，不注入）
```



**二轮纠偏的重试**：草稿过长（>10k 字）叠加证据章时，模型可能回一段坏 JSON。现在二轮失败会先用**截断到 6,000 字的草稿重试一次**（`STORYLINE_ROUND2_BASE_CHARS`），仍失败才降级为首轮结果并记 `issues`。本轮 batch:361-370 与 batch:391-400 就是这样从 round=1 补成 round=2 的。







### 13.5 语义映射：手工归并层（替代不可用的 LLM 层）

LLM 语义层在该网关无法交付（四种输出协议 × 四个模型全部返回散文或复述输入），因此改为**人工判断 + 落表**：

- 候选来源：`(ns, sub)` 分组内两两名名 Dice ≥ 0.45，产出 627 对（`.tmpbench/alias_candidates.json`）
- 判断范围：Dice ≥ 0.65 的 73 对逐对人工判断，**只合并真同义 / 同一事件的不同叫法**
- 结论：**26 条 alias 映射**写入 `kb_semantic_map`（`source='manual'`），另 47 对判定为"同前缀不同实体"而保留（如 `昊天真身` vs `昊天锤`、`天斗大斗魂场` vs `瀚海大斗魂场`、`封号斗罗取封号` vs `封号斗罗战力`）

合并样例：

```text
修罗神之力 → 修罗神力        邪魔左腿骨 → 邪魔虎鲸左腿骨
唐三闯杀戮之都 → 唐三进入杀戮之都历练    深海魔鲸 → 深海魔鲸王
双生武魂 → 双生武魂秘密        母亲身世 → 母亲身份
魂骨取出 → 魂骨取出规则        天斗城斗魂场 → 天斗大斗魂场
玄天宝录秘籍 → 玄天宝录
```

重放后：canonical 2,793 → **2,766**（-27），八命名空间无 NULL，`related_keys` 与 `applications` 全部保留。

**两个随之修掉的真实 bug**：

1. `load_semantic_map` 原以 `(ns, sub, key)` 为键，同一 key 的 `alias` 与 `related_keys` 两行会**互相覆盖**（后读到的赢）。现在按 key 合并：转换型操作优先，`related_keys` 取并集。
2. 时间机器（`_canonical_entries_from_changes`）从变更日志重放时用的是**解析时的原始 key**，导致已被 alias 合并掉的旧写法在 `entity` / 写作接口里"复活"。新增 `_remap_entry_key()` 在回放时套用同一张表，使历史查询与当前表口径一致。

---

## 14. 鉴权排错（401 / 503 到底是谁的问题）

服务端把「有没有配置密钥」与「密钥对不对」分成两种响应，一眼可辨：

| 现象 | 含义 | 处理 |
|---|---|---|
| `503` + `write API disabled: FXI_KB_API_KEY is not set on the server` | **服务端**没配密钥，写接口整体关闭（读接口不受影响） | 在服务端设置 `FXI_KB_API_KEY` 并重启 |
| `401` + `invalid api key` + `received_key` | **服务端有密钥**，但请求头没带或值不匹配 | 客户端 `export FXI_KB_API_KEY=<与服务端相同的值>`，或 `-H "X-API-Key: ..."` |

`GET /health` 现在会自我报告（无需密钥即可查看）：

```bash
curl -s https://kg.zmteams.site/health | jq .auth
# {"write_enabled": true, "accepted_keys": 1}
```

`write_enabled=false` 就是 503 的根因；为 `true` 而你仍拿到 401，就是密钥不匹配。

### 密钥轮换（不停机）

`FXI_KB_API_KEY` 支持逗号分隔多值，先把新值加上，等客户端全部切过去再删旧值：

```bash
export FXI_KB_API_KEY="old-secret,new-secret"   # 两个都接受
# 客户端逐个换成 new-secret 后
export FXI_KB_API_KEY="new-secret"
```

### 启动日志

```text
serving data/kb/fxi_kb_prod.sqlite3 on http://127.0.0.1:8766
write API enabled (1 key(s))
note: LLM env is incomplete (FXI_KB_LLM_BASE_URL / _API_KEY / _MODEL); parsing and storyline generation will be unavailable.
```

密钥没配时会打印：

```text
WARNING: FXI_KB_API_KEY is not set — every write endpoint will answer 503 and any key will be rejected. Reads stay available.
```
