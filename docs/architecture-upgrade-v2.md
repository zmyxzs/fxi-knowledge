# fxi-knowledge 深度诊断与 V2.0 升级架构方案

状态：2026-11-17 提案（外部评审产出，未实施）
来源：对话中的架构评审稿，原样保存在此作为重构参考
配套核对：附录 A 由本仓库维护，用代码位置与实测数据逐条核对该提案；附录 B 给出建议落地顺序

核心目标：解决"解析慢（38 章 2 小时 45 分）、上下文膨胀（50 章 2.4 万字）、关系与能力漏抽、同人一书多用未落地、拆书与写书脱节"五大核心痛点。

---

## 一、架构诊断：哪些是过度设计？哪些无实际作用？哪些硬编码有问题？

### 1. 过度设计（Over-engineering，严重拖慢效率）

**【头号过度设计】每章串行调大模型跑 archive_update，让大模型去当"状态搬运工"**

- 病根：`chapter_memory` 里已经用大模型抽出了 `state_deltas`、`scenes`、`cognition`、`unresolved`。结果到了 `archive_update`，又把整份长期档案 + `chapter_memory` 喂给大模型，让大模型输出 `{"source_delta": 0, "op": "upsert", "value": "..."}`，再由代码去查 `chapter_memory.state_deltas[0]` 生成 `entry_key`。
- 为什么这是最大败笔：既然 `chapter_memory` 已经抽出了状态变化，为什么还要每章再花 3~4 分钟、消耗几万 Token 调一次大模型，只为了让它给你指一下 `source_delta: 0` 的下标？这就是导致 38 章跑 2 小时 45 分钟的罪魁祸首。
- 正解：单章的 `state_deltas`、`relations`、`cognition`、`threads` 100% 应该由 Python 代码直接从 `chapter_memory` 派生写入 canonical 和 `kb_archive_change`（0 次 LLM 调用，耗时 <50ms）。大模型跑 `archive_update` 只需要每 10 章（或一个剧情篇结束）跑 1 次，专门做"宏观故事线结线归档（模块七→模块九）、伏笔回收判定、势力格局总结"。

**【次要过度设计】kb_document 的 5 态审批流（draft/reviewed/active/rejected/superseded）**

- 病根：在自动化连载或拆书流水线里，没有人会去逐章人工点击 draft → reviewed → active。真正有用的是 `kb_archive_change` 的 `at_chapter` 时间轴回滚，而不是文档级的多重审批状态机。

### 2. 无实际作用 / 鸡肋设计（建议直接砍掉或冻结）

- **多套历史兼容解析模式（state_update / memory / deconstruct_extract）**
  `chapter_memory` 已经完整覆盖了记忆与状态增量，保留这三套旧模式只会增加维护负担和测试噪音，建议直接废弃。
- **基于自由谓词（free-text predicate）的精确去重 dedupe_canonical**
  文档中显示 `duplicate groups: 0`，但这其实是假象。因为代码按 `subject + predicate + info_type` 精确分组，而大模型在第 5 章生成 `唐三:玄天功.境界`，第 12 章生成 `唐三:玄天功层数`，第 18 章生成 `唐三:内功修为`。在字符串层面它们完全不重复（所以 duplicate=0），但在语义上它们重复了 3 次。这也是为什么才 50 章就有 427 条 canonical、上下文膨胀到 2.4 万字的重要原因。

### 3. 硬编码与大模型职责边界错位

| 模块 | 当前做法（存在缺陷的硬编码/自由输出） | 暴露出的问题 | 正确的边界划分（LLM + 代码协同） |
| --- | --- | --- | --- |
| **人物属性谓词 `predicate`** | 让 LLM 自由发明中文谓词（如 `心理状态`、`玄天功.境界`），代码不做枚举约束 | 语义重复无法去重；没有独立 `ability` 层，查"唐三会什么技能"只能全文关键词硬搜 | **代码硬编码固定槽位 Schema**，LLM 只能往固定槽位填值 |
| **人物关系提取 `relations`** | 代码硬编码匹配 `state_delta.category=relation` 和谓词里的 `对X...` / `与X...` | **50 章只抽出 24 条关系**，大量隐含在场景博弈和认知里的态度变化全部漏掉 | **LLM 在 `chapter_memory` 阶段直接输出结构化关系边 `{from, to, surface, attitude}`**，代码只负责别名对齐和入库 |
| **未决线程过滤 `threads`** | 代码硬编码按"文本提及（字符串包含）"过滤某人相关的线程 | 极粗、极不准（例如线程叫 `[双生武魂秘密]`，文本没出现"唐三"二字就会漏检） | **LLM 提取线程时必须输出 `participants: []` 和 `status` 枚举**，代码按实体和状态精确查询 |
| **事件因果 `events`** | 代码把 `chapter_memory.scenes` 的同一段话同时塞进 `cause` 和 `outcome` | `cause` 和 `outcome` 字段完全冗余，浪费一倍存储和返回体积 | 让 LLM 在 `scenes` JSON 中直接拆成 `{name, trigger, narrative, outcome, shuangdian_type}` |

---

## 二、核心数据模型重构：用"固定槽位"取代"自由谓词"

为了彻底解决"没有独立 ability 层""上下文 24k 偏大""语义重复无法去重"这三个问题，不要再让大模型自由发明 predicate。任何一部网文的 `kb_story_record (layer='canonical')` 都应该强制收敛为以下 7 大标准命名空间：

```text
# 1. 角色核心面板（每个角色最多只有这 8 个固定单值 key，不会无限膨胀）
char:{name}:identity       # 身份/职位/所属势力
char:{name}:realm_power    # 当前境界与真实战力评估
char:{name}:location       # 当前所在位置
char:{name}:status         # 身体与精神状态 (alive / injured / dead / sealed)
char:{name}:disguise       # 当前伪装身份/马甲（含穿帮风险）
char:{name}:motivation     # 核心动机 / 当前最高执念
char:{name}:voiceprint     # 【静态锚点】外貌特征 + 说话风格/口癖/标志性动作（写正文必调）
char:{name}:stage_tier     # 【代码自动计算】core(模块五活跃) / minor(模块四退场折叠)

# 2. 独立能力层（精确查询某人在第 X 章会什么技能、有什么限制）
ability:{char_name}:{skill_name}
# payload: {"level": "第二层", "type": "功法/魂技/金手指", "effect": "...", "limit_cost": "..."}

# 3. 独立资产与道具层
asset:{char_name}:{item_name}
# payload: {"quantity": "7瓶", "grade": "...", "effect": "...", "status": "active/consumed/lost"}

# 4. 独立关系网层（强制双向或单向指向）
rel:{from_char}:{to_char}
# payload: {"surface": "师徒", "real_attitude": "视如己出/倾囊相授", "anchor_event": "诺丁学院拜师"}

# 5. 角色认知边界层（严格区分"已知秘密"与"误判盲区"）
cog:{char_name}:{topic_key}
# payload: {"type": "known_secret / blind_spot / false_belief", "content": "...", "source_chapter": 12}

# 6. 未决线程与伏笔层（带生命周期状态机）
thread:{thread_name}
# payload: {"status": "open/progressing/blocked/resolved", "summary": "...", "participants": ["唐三", "唐昊"]}

# 7. 世界规则与地图层
rule:{rule_name}   # 世界底层铁律 / 等级序列
map:{map_name}     # 区域规则 / 探索进度 / open_or_closed
```

预期效果：

1. **语义去重彻底解决**：唐三的境界永远只更新 `char:唐三:realm_power`，玄天功永远只更新 `ability:唐三:玄天功`。50 章的 canonical 条目会从散乱的 427 条收敛到 120 条以内。
2. **能力与底牌一键可查**：新增 `GET /api/abilities?work=&name=唐三&at_chapter=25`，直接捞出 `ability:唐三:*` 和 `asset:唐三:*`。

---

## 三、"一书解析、多部同人复用（Canon / Fanon Overlay）"

不要用"复制一份原著数据库给同人修改"的办法，而是在现有 `kb_story_record` 和 `kb_archive_change` 上实现"Git 分支式写时复制（Copy-on-Write Overlay）"。

### 1. 表结构微调

`kb_work_profile` 增加 3 个字段：

```sql
parent_work_id TEXT NULL,              -- 原著 work_id（原创书为 NULL）
divergence_chapter INT NULL,           -- 同人分叉章节号
protagonist_knows_canon BOOLEAN DEFAULT 1  -- 主角是否熟知原著后续剧情（穿越者先知开关）
```

### 2. 同人查询的三层叠加法则（Overlay Query Engine）

原著《斗罗大陆》解析 1~200 章，同人《斗罗：从史莱克开始截胡》（`work_id = fanfic_01`，`parent_work_id = 斗罗大陆`，`divergence_chapter = 25`）写到第 10 章时，`/api/entity`、`/api/relations`、`/api/context?work=fanfic_01&chapter=10` 在内存里做毫秒级两步合并：

1. **拉取原著分叉点快照**：查询 `work_id = 斗罗大陆` 且 `at_chapter = 25` 的所有 canonical 状态、关系、能力、未决线程，生成 `State_Dict`。原著第 26~200 章发生的事，对同人世界的土著角色"尚未发生"，不会污染其认知。
2. **覆盖同人增量**：再查 `fanfic_01` 第 1~10 章的 `kb_archive_change`，按 `entry_key` 覆盖 `State_Dict`（`op = delete/archive` 时直接覆盖为死亡/退场）。

### 3. 同人专属接口 `/api/canon_horizon`（穿越者先知剧透库）

```text
GET /api/canon_horizon?work=fanfic_01&lookahead_chapters=20
```

查 `parent_work_id` 在分叉点往后 20 章的关键机缘/冲突事件与即将登场的人物/宝物，作为主角独享的先知信息差喂给细纲生成器。

效果：解析一次原著，可同时开 10 本不同分叉点的同人，原著数据零拷贝、零污染。

---

## 四、真实写作全场景

### 场景 1：原著/对标书入库解析（目标降本提速 80%）

1. 并发跑 `chapter_memory`（5~10 并发），要求 LLM 直接按固定槽位输出 `scenes`、`cognition`、`state_deltas`、`relations_delta`、`threads_delta`
2. 代码零延迟派生入库（0 次 LLM）：直接写 `kb_story_record` 与 `kb_archive_change`
3. 每 10 章触发一次 `storyline_network` + `batch_archive_consolidate`（每 10 章 2 次 LLM）

预期：50 章从 100 次串行 LLM（约 3.5 小时）降为 50 次并发 + 10 次批次 LLM（约 10~15 分钟），成本下降 60% 以上。

### 场景 2：写前取上下文（`/api/context` 从 24k 压到 6k 字符）

三级热度漏斗裁剪（Hot-Warm-Cold Funnel）：

1. **Hot（全量展开，约 3,000 字）**：主角完整档案（面板 + active ability/asset + 当前认知盲区）；最近 10 章活跃角色（在 ch41~50 的 events 中出场，或绑定在当前 open/progressing thread 上）的面板与对主角关系；`status != resolved` 的活跃故事线与未决线程
2. **Warm（单行折叠，约 1,500 字）**：超过 10 章未出场但未死亡的重要配角，只输出一行（姓名 | 关系 | 最后出现章节）；当前地图规则，折叠已离开的旧地图
3. **Cold（默认不进 Context）**：已 resolved 的旧线程、死亡超过 5 章的龙套、已消耗道具。若本章章纲提到老名字，代码通过 `kb_entity` 识别并临时提权到 Hot

### 场景 3：拆书仿写细纲（新增 `/api/deconstruct`）

```text
GET /api/deconstruct?work=对标书&from_chapter=11&to_chapter=20&mask_entities=true
```

返回：该批次的 storyline_network（多线纠缠、爽点轮换、八维功能出口）；每章 scenes 节拍骨架（场景数、情绪波形、章末钩子类型）；`mask_entities=true` 时用 `kb_entity` 做实体脱敏（唐三→[主角]、蓝银草→[基础能力X]），从根源杜绝"中译中换皮抄袭"。

### 场景 4：正文扩写与写后审计

- **写中**：`GET /api/scene_pack?work=&chapter=51&participants=唐三,戴沐白,赵无极`，只返回这些人的 voiceprint + ability/asset + 彼此 rel/cog（约 1500 字）
- **写后** `/api/audit`：① 死人复活/状态倒退检测（本章出场人物在 at_chapter=50 是否已 dead/sealed）；② 未习得技能/超额消耗检测；③ 认知越界检测（配角说出其在 cog 中属于 blind_spot 的秘密）

---

## 五、模型选型与改造路线图

### 1. 各环节选型建议

- `chapter_memory`（占调用量 80%）：不需要最贵的推理模型，便宜快速 + 结构化输出即可
- `storyline_network` / 线网转脑洞 / 线网转新书细纲：吃逻辑推理，必须用顶配推理模型

### 2. 代码改造四步走

1. **第一步（改 Schema 与 Prompt，1~2 天）**：把自由谓词锁死为 `char/ability/asset/rel/cog/thread/rule` 七大固定前缀；`scenes` 拆开 `trigger/narrative/outcome`；`threads` 带上 `status` 和 `participants`
2. **第二步（砍掉逐章 archive_update LLM 调用，1 天）**：单章 `state_deltas` 改由代码直接投影进 canonical 与 `kb_archive_change`；LLM 版 `archive_update` 改为每 10 章一次
3. **第三步（上线 /api/context 热度漏斗与同人叠加层，2 天）**：10 章活跃窗口折叠；`parent_work_id + divergence_chapter` 叠加查询与 `/api/canon_horizon`
4. **第四步（补齐 /api/deconstruct 实体脱敏，1 天）**：用 `kb_entity` 做人名/技能名脱敏，输出纯波形与线网

---

## 附录 A：本仓库核对（2026-11-17）

### A.1 提案正确、且有代码或实测证据的部分

| 提案判断 | 核对结果 | 证据 |
| --- | --- | --- |
| 逐章 `archive_update` 是最大瓶颈 | **成立** | 十章实测：`archive_update` 264.7s / 总 290.5s = **91%**（cn realm，并发 6）；串行臂 328.5s / 449.1s = 73% |
| 让模型"指 source_delta 下标"是浪费 | **成立** | `archive_update` 单章中位 26.8–34.4s、七万级 completion token，产物主要是模型重写整本九模块档案（该 markdown 在 `read_layer=canonical` 下不参与读取） |
| `events` 把同一段话同时当 cause/outcome | **成立** | `archive.py` `list_scene_records`：`"cause": payload.get("causal_paragraph")`、`"outcome": payload.get("causal_paragraph")` |
| `threads` 按字符串包含过滤 | **成立** | `archive.py` `list_thread_records`：`text = json.dumps(payload)`，`if entity not in text: continue` |
| 关系靠硬编码正则从谓词里抠对象 | **成立** | `archive.py` `_relation_target`：`re.match(r"^(?:与|对)(.+?)(?:的|发展|态度|关系|支持|亲近|看法|信任|敌意|$)")` |
| 关系覆盖低 | **成立** | 十日终焉 10 章：relation 类 `state_delta` 仅 8（CN1）/6（CN6），派生 relations 8/9 条；且 9 条里对象是"规则/方案/众人"、谓词退化成"关系""立"的占一半 |
| `duplicate groups: 0` 掩盖语义重复 | **成立（机制层面）** | 去重键是 `(subject, predicate, info_type)` 字符串精确匹配；谓词由模型自由生成，字符串不同即不算重复 |
| 5 态审批流在自动化流水线里无人使用 | **成立** | `_DOCUMENT_STATUSES` 五态仍在，但批量流水线只写 `active`；`review_document` 无自动调用方 |

### A.2 需要修正或补充前提的部分

| 提案说法 | 核对结果 |
| --- | --- |
| "38 章 2 小时 45 分" | 实测口径：38 章 ≈ 260s/章（含 `chapter_memory` + `archive_update`）。关推理 + 并发后单章已降到 ~29s，十章 290.5s |
| "50 章降到 10~15 分钟" | 只做"并发 + 关推理 + 每十章批量叙事"可达，**前提是先砍掉逐章整本档案重写**；仅并发时实测推算为 25–42 分钟 |
| "并发 5~10" | **取决于 realm**：`cn:deepseek-v4.1-flash` 并发 10 全过；`global:deepseek-v4.1-flash` 从第 3 个请求起 `503 no_healthy_account`。且换 realm 要换 key（`403 realm_forbidden`） |
| "用 Pydantic response_format 强约束 JSON" | **网关不支持强约束**：`response_format={"type":"json_object"}` 与 `{"type":"json_schema",...}` 都返回 200，但实测都不按 schema 输出（一次给出 `角色/出处/技能`，一次正文里还混入非法 `|` 字符）。约束只能靠 prompt + 代码校验 |
| "直接废弃 state_update / memory / deconstruct_extract" | 三者仍在 `/api/parse` 的 mode 白名单里，`deconstruct_extract` 仍被拆书流程使用；**应先标 deprecated + 告警，再下线**，否则是破坏性变更 |
| "文档级时间轴回滚" | 已存在：`rollback_after_chapter` + `kb_archive_change`，`at_chapter` 回放也已实现（千章压测 entity at_chapter p95 280ms） |
| 七大命名空间 key | 与当前 `主体:字段` 规则冲突，需要迁移器；`ux_kb_story_record_canonical` 是 `(work_id, entry_key)` 唯一索引，改前缀要整表重建并同步 `_canonical_entries_from_changes` 的回放逻辑 |

### A.3 提案漏掉、但实测暴露的问题

1. **抽取条数方差大**：同模型、同参数、temperature=0，十日终焉同样 10 章两轮，canonical 40 条 vs 70 条，`changes` 41 vs 73，reconcile 都是 100%。→ 语义质量必须多轮取中位数，不能单轮下结论。
2. **推理 token 默认占完成 token 的 77–81%**：已改成 `reasoning_effort=none`（单章 131.4s → 28.7s），这是比并发更大的一刀。
3. **`archive` markdown 偶发为空**：10 章出现 1 次，原本会让整条链中断；已加 fallback（沿用上一版 markdown）。
4. **成本不可观测**：已把每次调用的 token 与秒数写入 `kb_document.usage_json`。
5. **缺独立语义评估集**：`reconcile` 只证明 key 覆盖，不证明 value 正确；提案也没给评估方案。

### A.4 建议落地顺序（与提案四步走的差异）

```text
已完成（无需再做）
  并发 chapter_memory（默认 6，cn realm）
  关闭推理 token
  每章 token / 耗时落库
  canonical key 归一化 + 缺档案 fallback

建议顺序
  P0  状态代码化：state_deltas → canonical（0 次 LLM）        ← 提案第二步，先做
  P0  每 10 章批量叙事：只输出非状态 changes，不重写整本档案    ← 提案第一步 + 第二步合体
  P1  七命名空间 + 关系结构化（from/to/surface/attitude）
      + 实体校验 + 谓词受控词表 + 关系对账
  P1  /api/context 热度漏斗（前置：threads 要带 participants）
  P2  同人 Overlay（parent_work_id / divergence_chapter / canon_horizon）
  P2  /api/deconstruct 实体脱敏
  P3  废弃旧解析模式（先 deprecated 告警）
```

关键前置依赖：**七命名空间与关系结构化必须同时改 prompt 与校验**，否则只是把自由谓词从"中文短语"换成"中文短语加前缀"，语义重复问题仍在。
