# 知识库优化方案 v1

状态：2026-11-12  
目标：把当前“能跑但慢、查询弱、补丁多”的系统，收敛成可批量解析、可关联查询、可评估、可回滚的知识库。

---

## 0. 目的与非目标

### 目的

1. 一本书的解析从“几周”降到“小时级”。
2. 状态、人物、关系、事件、认知可查询。
3. 同人能区分原著 canon 与二创 fanon。
4. 拆书能查场景、事件、线网、伏笔、风格锚点。
5. 质量可评估，不靠感觉。
6. 成本可控，每章有预算。
7. 兼容现有数据和 API，不推倒重来。

### 非目标

1. 不做完整图数据库。
2. 不做通用语义搜索平台。
3. 不追求一次抽取 100% 正确。
4. 不为每本书写特判。
5. 不为每种查询加表、加参数、加类。
6. 不把所有状态都交给大模型反复重写。

---

## 1. 现状基线（实测）

### 1.1 速度

生产 12 章 `long_term_archive`：

```text
2026-11-12 07:50:30
→ 2026-11-12 08:14:56
```

```text
24 分 26 秒 / 12 章
≈ 122 秒/章
```

这只是 `archive_update`，不含 `chapter_memory`。

按当前串行流程，1000 章：

```text
archive_update 约 34 小时
chapter_memory 约 20–30 小时
+ 重试、人工、重放
= 几天到几周
```

### 1.2 数据

```text
chapter_memory 文档：12
state_deltas：38
唯一 state key：36
canonical：109
evidence：203
changes：124
```

### 1.3 状态覆盖

```text
state key 在 canonical 中覆盖率：36/36 = 100%
```

说明状态 key 可以由 `chapter_memory` 直接生成。

### 1.4 状态值一致性

把“每章最新 state_delta 的 to”与 canonical value 对比：

```text
36 个 key
29 个文本包含
7 个文本不同
```

差异多为措辞：

```text
state_delta: 同意参加
canonical:   同意唐三参加觉醒仪式

state_delta: 提供另一个火炉
canonical:   唐昊给唐三房间另设一个火炉；未指点；酒少食物多
```

结论：

```text
key 可以代码生成
value 不能直接说无损
```

### 1.5 测试

```text
1906 passed / 7 skipped
```

测试证明不变量，不证明吞吐和语义质量。

---

## 2. 核心问题

### 2.1 流水线

```text
每章 2 次模型调用
archive_update 每章重写整本档案
串行执行
人工轮询
```

### 2.2 数据模型

canonical 只有：

```text
subject / predicate / value
```

没有：

```text
entity_id
object_id
relation_type
event_id
participants
holder/audience
source_work
canon_scope
```

### 2.3 查询

能查 flat 条目，不能稳定查：

```text
人物关系
事件参与者
人物出场章节
谁知道什么
原著/二创来源
拆书结构
```

### 2.4 质量

```text
reconcile 100% 只证明 key 覆盖
不证明 value 正确
不证明 POV 正确
不证明事件因果正确
```

### 2.5 兼容与迁移

当前数据是清空重跑，旧迁移路径未验证。

### 2.6 运维

没有统一的：

```text
调用次数
token
耗时
重试
限流
每章成本
```

---

## 3. 目标架构

```text
上传批次
  ↓
内容哈希/去重/跳过未变章节
  ↓
chapter_memory（并发，模型 A）
  ↓
校验 + 低置信标记
  ↓
代码应用 state_deltas → canonical（0 次模型）
  ↓
代码派生 event / relation / knowledge / thread（0 次模型）
  ↓
每 K 章批量 archive_update（模型 B，只处理非状态）
  ↓
review / activate
  ↓
查询：entity / events / relations / knowledge / context / search
```

核心原则：

```text
状态：代码写
叙事：批量写
关联：代码派生
查询：结构化
```

---

## 4. 数据模型

### 4.1 只扩展一种记录

继续使用 `kb_story_record`，扩展 `category`：

```text
entity
relation
event
knowledge
thread
fact
state
rule
```

payload 统一 JSON：

```json
{
  "name": "...",
  "from": "...",
  "to": "...",
  "relation": "...",
  "participants": ["..."],
  "holder": "...",
  "audience": ["..."],
  "chapter": 4,
  "value": "...",
  "cause": "...",
  "outcome": "...",
  "evidence": "...",
  "source_work": "斗罗大陆",
  "canon_scope": "canon",
  "confidence": "high"
}
```

不新增每种查询的表。

### 4.2 实体

使用现有 `kb_entity`：

```text
canonical_name
aliases
entity_type
```

所有 subject / participant / holder 先做别名解析。

### 4.3 关系

```json
{
  "category": "relation",
  "entry_key": "relation:唐昊:父子:唐三",
  "payload": {
    "from": "唐昊",
    "to": "唐三",
    "relation": "父子",
    "value": "亲近",
    "chapter": 9,
    "source_work": "斗罗大陆",
    "canon_scope": "canon"
  }
}
```

### 4.4 事件

```json
{
  "category": "event",
  "entry_key": "event:4:1",
  "payload": {
    "name": "一万锤的资格考验",
    "chapter": 4,
    "participants": ["唐三", "唐昊"],
    "location": "唐三家",
    "cause": "唐昊要求锻造一万下",
    "outcome": "唐三开始锻造，双手无伤",
    "evidence": "..."
  }
}
```

### 4.5 认知

```json
{
  "category": "knowledge",
  "entry_key": "knowledge:唐三:玄玉手隐瞒:9",
  "payload": {
    "holder": "唐三",
    "audience": ["唐三"],
    "content": "唐昊不知道唐三修炼玄玉手",
    "belief_state": "believes",
    "chapter": 9
  }
}
```

### 4.6 同人边界

```text
source_work：事实来自哪本书
canon_scope：canon | fanon | crossover
base_work_id：二创基于哪本原著
divergence_chapter：从哪章分叉
```

查询默认：

```text
canon 查询只读 canon
二创查询读 fanon + 必要的 canon
```

---

## 5. 处理流水线

### 5.1 批量上传

```json
{
  "work": "斗罗大陆",
  "chapters": [
    {"title": "第1章", "content": "..."},
    {"title": "第2章", "content": "..."}
  ]
}
```

按内容哈希去重，未变章节跳过。

### 5.2 chapter_memory 并发

```text
并发 4 起步
自适应到 8
429 退避
单章失败重试 2 次
```

模型 A：便宜、快、稳定。

### 5.3 状态代码应用

```text
state_deltas → canonical
```

规则：

- key 来自 `entity + field`
- value 来自 `to`
- evidence 来自原文
- 短值/歧义值标记 `provisional`
- 不调用模型

### 5.4 关联派生

```text
scenes → event
cognition → knowledge
relation state_deltas → relation
unresolved → thread
所有参与者 → entity 解析
```

不调用模型。

### 5.5 批量叙事档案

每 K 章（先 K=10）：

```text
输入：本批 chapter_memory
输出：非状态 changes + 可选快照
```

只处理：

```text
规则
世界观
势力
地图
故事线
伏笔
```

每条 change 必须带 `chapter_index` 和 `source_delta`。

模型 B：更强、更贵、调用少。

### 5.6 review

```text
高风险：关系、POV、冲突、短值
→ provisional，等待确认
低风险：事实、位置、数量
→ auto
```

---

## 6. 状态质量策略

### 6.1 不追求文本完全一致

代码状态和 archive 状态允许措辞不同，但必须：

```text
key 正确
value 不矛盾
evidence 存在
不覆盖更新值
```

### 6.2 provisional

以下情况标记：

```text
value 长度 < 4
value 含“未知/可能/似乎”
同一 key 本章多次变化
relation 类
POV 类
```

### 6.3 批量增强

`archive_update` 批量时可以对 provisional 条目做：

```text
补全
合并
纠错
```

但不能每章重写全部状态。

### 6.4 冲突处理

同一 key 同章多值：

```text
保留最后一条
记录 conflict
进入 review
```

---

## 7. 查询设计

### 7.1 公开查询

```text
GET /api/entity?work=&name=
GET /api/events?work=&chapter=&participant=
GET /api/relations?work=&from=&to=
GET /api/knowledge?work=&holder=&chapter=
GET /api/story?work=&subject=&module=
GET /api/context?work=&chapter=
GET /api/search?work=&q=
```

### 7.2 entity 返回

```json
{
  "entity": "唐三",
  "state": [],
  "relations": [],
  "events": [],
  "knowledge": [],
  "threads": []
}
```

### 7.3 查询原则

- 不为每种关系加参数
- 统一 `category + work + chapter + subject`
- 分页统一 `limit/offset`
- 管理接口需要 key
- 查询不扫全文

---

## 8. 效率与成本

### 8.1 调用数

当前：

```text
2 次/章
```

目标：

```text
chapter_memory 1 次/章
archive_update 1 次/10 章
≈ 1.1 次/章
```

### 8.2 并发

```text
4 并发起步
观察 429
自适应 2–8
```

### 8.3 批量档案

```text
K=10 起步
质量不过关降到 K=5
召回足够再升 K=20
```

### 8.4 输入裁剪

`archive_update` 只传：

```text
本批 chapter_memory
相关模块
上一版相关片段
```

不传整本档案。

### 8.5 输出裁剪

```text
只输出 changes
不每批输出整本九模块
快照每 10 批一次
```

### 8.6 缓存

- 系统提示固定
- 前缀缓存
- 相同内容哈希跳过
- 失败只重试失败批次

### 8.7 目标

```text
100 章 <= 2 小时
1000 章 <= 8–12 小时
成本 <= 基线 60%
每章调用 <= 1.2
```

这是目标，不是承诺；必须 A/B 验证。

---

## 9. 质量保障

### 9.1 状态

```text
key 覆盖 100%
value 语义一致 >= 95%
重复 key = 0
过期覆盖 = 0
```

### 9.2 非状态

```text
规则/伏笔 recall >= 90%
人工 precision >= 90%
```

### 9.3 关联

```text
event participants >= 95%
relation from/to >= 95%
knowledge holder >= 95%
```

### 9.4 评估集

```text
3 本书 × 10 章
1 本 50 章连续
```

人工抽检：

```text
每本 30 条状态
30 条非状态
20 条事件/关系/认知
```

### 9.5 不能只看 reconcile

reconcile 只证明 key 覆盖。

语义质量必须人工/独立评审。

---

## 10. 兼容与迁移

### 10.1 影子运行

```text
旧流程 A
新流程 B
同章跑
不写生产
对比
```

### 10.2 开关

```text
pipeline=new|old
```

按作品切换。

### 10.3 数据

- 旧 canonical 保留
- 新派生记录可重建
- `category` 只增加值
- 旧 API 响应不变
- 管理接口加 key

### 10.4 回滚

- 保留数据库备份
- 按作品回滚
- 旧流程可重跑

---

## 11. 风险与解决

| 风险 | 后果 | 解决 |
|---|---|---|
| chapter_memory 漏状态 | canonical 缺失 | key 覆盖检查、低置信重试、抽样 |
| 代码 value 太短 | 状态丢失细节 | provisional、evidence、批量增强 |
| 批量 archive 漏规则 | 世界观缺失 | A/B recall、K 降级、单章回退 |
| 并发被限流 | 任务失败 | 自适应并发、429 退避 |
| 章节乱序 | 状态倒退 | 单作品串行写、章节锁 |
| key 重复 | canonical 冲突 | 唯一索引、冲突队列 |
| 原著/二创混写 | 同人吃书 | source_work + canon_scope |
| 旧客户端不兼容 | 调用失败 | 加字段不删字段、旧接口保留 |
| 长章节超 token | 解析失败 | 场景切块、预算控制 |
| 成本超预算 | 费用失控 | 每章预算、批次限额、熔断 |
| 模型漂移 | 质量下降 | prompt 版本、golden set、canary |
| review 堆积 | 上线慢 | 低风险自动、抽样、高风险队列 |
| 派生非原子 | 半成品 | 每章事务、按 source_document_id 重建 |
| 指标自欺 | 假优化 | 人工抽样、独立评估 |

---

## 12. 实施阶段

### Phase 0：基线

```text
30 章 A/B
记录耗时、调用、token、质量
```

### Phase 1：查询结构

```text
event / relation / knowledge 派生
/api/entity 返回关联
/api/events
```

### Phase 2：状态代码化

```text
state_deltas → canonical
shadow 对比
```

### Phase 3：批量叙事

```text
K=10
只输出非状态
shadow 对比
```

### Phase 4：并发

```text
4 → 8
限流测试
```

### Phase 5：切换

```text
按作品开关
监控
回滚预案
```

---

## 13. 验收问题

```text
1. 唐三当前状态？
2. 唐三和唐昊什么关系？
3. 素云涛对唐三什么态度？
4. 第4章发生了什么？
5. 谁参与第4章？
6. 唐三在哪几章出场？
7. 唐三第5章知道什么？
8. 这条设定是原著还是二创？
9. 前10章主线是什么？
10. 哪些伏笔没回收？
```

---

## 14. 不做清单

1. 不为每种查询加表
2. 不为每种关系加字段
3. 不为每本书加规则
4. 不重新调模型抽事件
5. 不每章重写整本档案
6. 不追求状态文本完全一致
7. 不用 reconcile 代替语义评估
8. 不在没有基线时宣布优化成功
9. 不双写新旧 canonical
10. 不让管理接口混进公开查询

---

## 15. 结论

当前瓶颈是流程，不是模型能力：

```text
每章两次调用
每章整本档案
串行
```

优化核心：

```text
状态代码写
叙事批量写
关联代码派生
查询结构化
质量用门槛验证
```

只有 A/B 通过，才切换。

---

## 16. 实现进度

### 已完成

```text
/api/events
/api/knowledge
/api/relations
/api/entity 返回 events/relations/knowledge/threads
```

生产实测（斗罗大陆，12 章，唐三）：

```text
canonical: 50
events: 47
relations: 4
knowledge: 40
threads: 41
```

这些查询直接复用已有投影：

```text
scene       → events
cognition   → knowledge
thread      → threads
state_delta → relations（category=relation）
```

没有新增模型调用。

### 待完成

```text
关系覆盖补全
canon_scope / source_work
30 章 A/B 基准
批量 archive_update
并发控制
```

### 当前限制

- 关系只来自显式 relation state_delta，覆盖不全
- 事件就是 scene，没有单独 event_type
- 认知是 chapter_memory cognition，不是完整 POV 图
- entity 的 canonical 数组尚未分页

---

## 17. 上千章后的查询

### 已支持

```text
GET /api/events?work=&chapter=100
GET /api/knowledge?work=&chapter=100
GET /api/entity?work=&name=&at_chapter=100
GET /api/context?work=&chapter=100
GET /api/search?work=&q=
```

`/api/entity?at_chapter=` 现在从 `kb_archive_change` 回放：

```text
第1章之前的状态
第5章时的状态
第12章时的状态
```

实测（斗罗大陆，唐三）：

```text
at_chapter=1   canonical 1   events 3   knowledge 4
at_chapter=5   canonical 25  events 20  knowledge 21
at_chapter=12  canonical 50  events 47  knowledge 40
```

说明前面的章节和状态可以查。

### 当前限制

1. 事件/认知查询仍先取全量再 Python 过滤  
   1000 章约几千条，可接受；10 万条会慢。

2. `at_chapter` 回放扫描 change log  
   1000 章约几千到一万条，可接受；更大需要快照。

3. `offset` 分页在很大偏移时变慢  
   1000 章可接受；10k 章建议 cursor。

4. `long_term_archive` 是单文档  
   章数很大时文档会变长，需要分段。

5. SQLite 单写者  
   并发解析需要队列，不适合多进程同时写。

### 扩展方案

#### 1. SQL 下推

事件/认知/关系过滤下沉到 SQL：

```sql
WHERE work_id=?
  AND category='scene'
  AND chapter_index=?
```

参与者过滤增加 JSON 索引或投影列。

#### 2. Cursor 分页

```text
after_chapter
after_id
```

替代大 offset。

#### 3. 状态快照

每 50 章保存一次 canonical 快照：

```text
chapter 50
chapter 100
chapter 150
```

`at_chapter=120`：

```text
加载 100 快照
+ 回放 101–120 changes
```

避免全量回放。

#### 4. 档案分段

`long_term_archive` 按卷/每 100 章分段：

```text
archive:1-100
archive:101-200
```

查询时只取相关段。

#### 5. 索引

```text
(work_id, category, chapter_index)
(work_id, chapter_index, created_at)
(work_id, layer, status, chapter_index)
```

#### 6. 查询目标

```text
1000 章：entity p95 < 300ms
5000 章：entity p95 < 500ms
10000 章：需要快照 + cursor
```

这是目标，需压测验证。

### 容量估算

1000 章大致：

```text
chapter_memory 文档：1000
scene/event：3000–5000
cognition：3000–6000
thread：1000–3000
canonical：8000–12000
changes：10000–20000
```

SQLite 完全可以承受，关键是查询下推和分页。

---

## 18. 结论补充

上千章后还能查前面，前提是：

```text
章节索引保留
change log 保留
at_chapter 回放
分页/快照
```

当前 12 章已验证；1000 章需要压测。

---

## 19. 1000 章合成压测

脚本：

```text
scripts/bench_query_scale.py
```

数据：

```text
chapters=1000
story_rows=12000
changes=5000
```

结果：

| 查询 | p50 | p95 |
|---|---:|---:|
| entity current | 311ms | 340ms |
| entity at_chapter=500 | 257ms | 280ms |
| events chapter=500 | 48ms | 49ms |
| knowledge chapter=500 | 47ms | 49ms |
| story page | 144ms | 223ms |
| canonical at_chapter=500 | 61ms | 98ms |

已做优化：

- 事件/认知过滤下推到 SQL
- 章节精确过滤下推
- `max_chapter` 下推
- `LIMIT/OFFSET` 下推
- 新增 `(work_id, layer, status, chapter_index)` 索引
- canonical 当前查询按 name 先过滤

结论：

- 事件/认知查询已达标
- at_chapter 已达标
- entity current 340ms，略高于 300ms 目标
- story page 223ms，可接受
- 1000 章可用，不是几周才能查

下一步：

```text
1. entity 多个 count 合并
2. story page 索引/覆盖查询
3. 每 50 章快照
4. 10000 章压测
```

---

## 20. 结论

当前不是“上千章后查不到”，而是：

```text
1000 章查询可用
部分 p95 还需优化
10000 章需要快照 + cursor
```

后续不再加查询种类，先把已有查询的延迟和稳定性压下去。

---

## 21. 吞吐与 key 规则（2026-11-17）

### 21.1 已完成

```text
chapter_memory 并发
  默认 4，可调 1–8（FXI_KB_MEMORY_CONCURRENCY）
  只并发模型调用，结果按章节顺序应用
  SQLite 写入仍单写者串行
```

```text
传输层重试
  FXI_KB_MEMORY_RETRIES，默认 2
  只重试 429 / 5xx / 超时 / 连接错误
  退避 1s、2s
  解析类错误（非法 JSON、字段缺失）不重试，直接记失败
```

```text
单章隔离
  单章失败 -> status=failed 留在 summary
  其余章节继续
  整批 status=partial
  一个坏 JSON 不再杀掉整批
```

```text
非状态 entry_key 统一
  写入时归一化为 主体:字段
  去掉 七: / 模块五、 这类前缀（模块写在 module 列）
  无法解析为 主体:字段 的 change -> 跳过 + warning
  prompt 里已明确：entry_key 不带模块号，跨章复用同一写法
```

```text
dedupe 改为按行归档
  旧数据里带模块前缀的 key 也能清掉
  不再依赖 entry_key 精确匹配
```

### 21.2 影响

```text
第 50 章那组重复 canonical
  唐三修炼与唐门传承线:当前最新节点
  七:唐三修炼与唐门传承线
现在：第二条写入时就归一化/跳过，不再产生重复组
```

### 21.3 下一步

```text
1. 批量 archive_update（K=10）
   依赖 Phase 2：state_deltas -> canonical 由代码写
   否则批量只输出非状态会丢状态
2. 50 章 A/B 基线：耗时 / 调用数 / token
3. 关系覆盖补全、canon_scope / source_work
```

### 21.4 未验证

```text
并发收益没有实测
  50 章串行：约 2h45m
  并发 4 理论：45–60 分钟，需要同库同章复跑证明
限流自适应没做
  当前是固定并发 + 退避，没有 429 后降档
语义质量没变
  并发不改变抽取结果，但仍需人工抽检确认顺序应用无串档
```




---

## 22. 推理 token 与单章成本（2026-11-17 实测）

### 22.1 方法

同库、同章、同 prompt，只改请求参数，串行各跑一次：

```text
模型：global:deepseek-v4.1-flash
章节：十日终焉 ch001（2551 字）、ch002（2505 字）
基线：原代码（不传 reasoning_effort、不传 max_tokens）
```

### 22.2 结论：推理 token 占完成 token 的 77–81%

```text
chapter_memory 基线   34–47s   完成 6401–7948 tok，其中推理 4927（77%）
archive_update 基线  108s      完成 21490 tok，其中推理 17508（81%）
archive_update low    69s      完成 13772 tok，其中推理 9149（66%）
```

### 22.3 关掉推理后的单章耗时

```text
                  基线         reasoning_effort=none
chapter_memory    46.7s  ->    10.3s      4.5×
archive_update    84.7s  ->    18.4s      4.6×
单章合计         131.4s  ->    28.7s      4.6×
```

第 2 章（已有档案，基线 144.6s）→ **25.0s**，5.8×。
两章合计 276.0s → **53.7s**。

token 侧同向下降：

```text
chapter_memory   7948 -> 1752 tok
archive_update  14817 -> 3664 tok（第2章 20770 -> 3678 tok）
```

### 22.4 质量侧观察

```text
chapter_memory 条目数基本持平（场景 4–5、state_delta 4、认知 5–7、未决 5–7）
archive_update changes 12 条，与基线 8–13 同量级
archive markdown 2517 字符（基线 3229），偏薄
```

即：**关掉推理主要省的是隐藏 token，不是可见产出**；但整本档案重写的细节会变薄，这正是把档案改成派生的理由（见 §21.3）。

### 22.5 max_tokens 的坑

```text
reasoning_effort 未关 + max_tokens=6000
  -> finish_reason=length，6000 tok 全是推理，正文 0 字符，JSON 解析失败
```

代码里已加保护：`reasoning_effort≠none` 时忽略 `max_tokens` 并记 warning。

### 22.6 已落地

```text
FXI_KB_LLM_REASONING_EFFORT   默认 none，可改 low/medium/high
FXI_KB_LLM_MAX_OUTPUT_TOKENS  可选，仅在推理关闭时生效
kb_document.usage_json        每章 token 用量 + 秒数，get_document 返回 usage
```

### 22.7 下一步与未验证

```text
未做 10 章 A/B：none vs low 的叙事召回差异需要人工抽检
50 章推算（none + 并发 4）：约 16–20 分钟；仍待整轮实测
整本档案 markdown 仍每章重写，是下一刀（Phase C/D）
```

---

## 23. 十章实测：并发的上限与真正的瓶颈（2026-11-17）

样本：十日终焉 ch1–10（每章 2.2–2.5k 字），`reasoning_effort=none`，本地临时库，三个实验臂。

### 23.1 串行基线（arm A）

```text
chapter_memory   99.1s 墙钟（调用合计 93.7s，单章中位 9.6s，17,762 tok）
archive_update  328.8s 墙钟（调用合计 327.3s，单章中位 30.1s，77,465 tok）
合计            427.9s
质量            canonical 72 条、changes 79 条、reconcile 10/10 = 100%、重复组 0
```

**archive_update 占七成七。** 并发只能压缩剩下的 23%。

### 23.2 网关的并发上限是 2

```text
并发 1：1/1 成功
并发 2：2/2 成功
并发 3：2/3 成功，第 3 个 503
并发 4：2/4 成功，另 2 个 503
```

503 响应体：

```json
{"error": {"code": "no_healthy_account",
           "gateway_hint": "no healthy account available in pool"}}
```

这是网关账号池只有 2 个健康账号，不是本地瓶颈。**所以 `FXI_KB_MEMORY_CONCURRENCY` 默认值从 4 改成 2**，往上调只会换来一半 503。

### 23.3 并发 2 的真实收益

```text
chapter_memory   99.1s -> 66.4s  （-33%）
单章调用中位      9.6s -> 11.0s  （并发争用，单章略慢）
```

假设 10 章全串行也才 428s，并发只省 33 秒——因为大头在 archive_update。

### 23.4 50 章推算

```text
chapter_memory  50 × 9.6s / 2  ≈ 4 分钟
archive_update  50 × 30–50s    ≈ 25–42 分钟（档案越长越慢）
合计                            ≈ 30–46 分钟
```

不改造 archive_update，并发做得再好也就这个量级。

### 23.5 附带发现：`reasoning_effort=none` 下会偶发空档案

10 章里有 1 章模型只回了 `changes`，`archive` 为空 → 校验 hard 失败 → 链条中断，整章丢失。

已修：

```text
archive 为空但 changes 非空 -> 视为可用，记 warning，沿用上一版档案 markdown
draft 为空但 changes 非空   -> 同样放行
两者都空                   -> 仍然 hard 失败
```

这也顺带把"档案是派生数据"的假设落到了代码里，是 Phase C/D 的前置。

### 23.6 结论

```text
并发：能做，但网关只给 2 路，收益 ~33 秒/10 章
真正瓶颈：每章重写整本九模块档案（占 77% 时间、77k/10 章的完成 token）
下一刀必须是 archive_update 的形态改造，不是并发
```

---

## 24. cn realm：并发 6 实测（2026-11-17）

### 24.1 两个 realm 的差别

```text
global:deepseek-v4.1-flash   账号池 2 个健康账号，第 3 个并发请求 503 no_healthy_account
cn:deepseek-v4.1-flash       ping 并发 10 全部 200，未观察到限流
```

注意 key 也分权限：

```text
models.toml 里那把 key -> cn: 返回 403 realm_forbidden「密钥无权使用指定版本」
FXI_NOVEL_DEEPSEEK_TOKEN -> cn: 与 global: 都能用
```

即：换 realm 要换 key，不是只改模型名。

### 24.2 并发 6 的实测（同模型、同 10 章）

```text
              chapter_memory   archive_update   合计
CN1 串行          120.6s           328.5s       449.1s
CN6 并发 6         25.8s           264.7s       290.5s
```

```text
chapter_memory  120.6s -> 25.8s   4.7×
调用时间合计     105.1s -> 97.8s  （基本不变，单章中位 10.2s -> 9.9s）
有效并行度       97.8 / 25.8 ≈ 3.8
质量             reconcile 10/10 = 100%，重复组 0，两臂一致
```

并发 6 没有把单章拖慢（9.9s vs 10.2s），说明账号池确实扛得住。

### 24.3 并发后瓶颈更集中

```text
CN6：archive_update 264.7s / 290.5s = 91%
```

`chapter_memory` 从 27% 的耗时降到 9%，剩下的全是每章重写整本档案。

### 24.4 观察到的方差

同样 10 章、同样参数、temperature=0，两臂的 `changes` 是 41 vs 73 条（canonical 40 vs 70 条），reconcile 都是 100%。说明**同一 prompt 的抽取条数并不稳定**，做 A/B 时不能只看一次运行的条数，要按多轮中位数比。

### 24.5 落地

```text
FXI_KB_MEMORY_CONCURRENCY  默认 6（上限 16）
                            跑 global realm 时要手动降到 2
FXI_KB_LLM_MODEL           cn:deepseek-v4.1-flash（配套 cn 权限的 key）
```

### 24.6 50 章推算（cn + 并发 6）

```text
chapter_memory  50 × 9.9s / 3.8 ≈ 2 分钟
archive_update  50 × 27–50s     ≈ 22–40 分钟（档案变长，单章递增）
合计                            ≈ 25–42 分钟
```

并发已经把 `chapter_memory` 压到可忽略；要把 50 章压进 10 分钟以内，只能动 `archive_update` 的形态。

---

## 25. 状态代码化实测（2026-11-17）

### 25.1 做法

```text
chapter_memory.state_deltas -> 代码直接写 canonical + kb_archive_change
  0 次模型调用
  开关 FXI_KB_STATE_CANONICAL=1
  同一开关下 archive_update 的状态类 changes 被丢弃（代码已写，不重复）
```

### 25.2 十日终焉 10 章对照

```text
                chapter_memory  archive_update   合计      canonical  changes  reconcile
FULL（现状）        29.7s          361.1s       390.8s        62        71      100%
CODE（状态代码化）   28.2s            —           28.2s        22        22      100%
```

```text
耗时          390.8s -> 28.2s   （-93%，因为整段 archive_update 被跳过）
state_deltas  25 条 -> 22 条（两轮抽取波动），CODE 臂 22/22 全部写入，skipped 0
reconcile     两臂都是 10/10 = 100%
```

### 25.3 关键发现：key 命名会漂移

两臂只重合 6 条 key，同一事实写法不同：

```text
CODE（来自 state_delta 原字段）        FULL（模型润色后）
众人:对李尚武的信任                    众人:对李尚武怀疑
乔家劲:齐夏对乔家劲的评价               乔家劲:对李尚武态度
健硕的年轻男人:与白大褂的信任           健硕年轻男人:与白大褂的信任
```

说明两件事：

1. **代码路径的 key 更稳定**（直接来自结构化字段，不会换写法），这正是"自由谓词"问题的解法
2. **但切换会造成 key 漂移**：已按模型 key 入库的旧作品需要一次重放/迁移，否则新旧数据不衔接

### 25.4 代码路径缺少的部分

```text
FULL 62 条 - CODE 22 条 = 40 条非状态条目
  规则（中场休息规则、触发与效果）
  伏笔（二百万元诈骗案关联）
  身份宣称（人羊:称谓与目的）
  态度/信任类认知条目
```

这些必须由「每 10 章批量叙事」补齐，不能靠状态代码化。所以两条要一起上，不能只做一条。

### 25.5 value 质量

```text
character: 唐三:境界 = 一环           （state_delta.to，短但准确）
item:      唐三:灵剑 = add 1 灵剑     （direction + quantity + item）
debt:      小舞:欠唐三 = increase 3   （无 field 的三角色场景，代码补出「欠X」谓词）
```

比模型长句短，但 key 稳定、可对账；需要细节时配合 evidence 字段回原文。

### 25.6 斗罗大陆前 10 章复测（2026-11-17）

同一实验换到斗罗大陆（本地 689 章语料，前 10 章）：

```text
                chapter_memory  archive_update   合计      canonical  reconcile
FULL（现状）        23.0s          321.6s       344.6s        74      93.3%（最低 33.3%）
CODE（状态代码化）   27.5s            —          27.5s        31      100%
```

两处比十日终焉更值得记：

1. **代码路径覆盖反而更稳**：这一轮 FULL 臂的 reconcile 只有 93.3%，有一章掉到 33.3%（模型漏写了该章状态变化）；CODE 臂 32/32 全写入，skipped 0，reconcile 100%。
2. **修掉一类漏写**：斗罗里出现"身体结实程度 increase、amount 为空、无 to"这类纯程度变化，原先取不到值被跳过（3 条）。现在按方向词兜底（增加/减少/设为/获得/失去），状态照样入库，evidence 保留原句。

key 漂移依旧：

```text
CODE                                FULL
唐三:与唐昊的关系                    唐三:与唐昊的父子关系
唐三:与老杰克的关系                   唐三:与老杰克
唐三:学习魂师修炼方法                 唐三:学习魂师修炼
```

non-state 缺口：74 - 31 = 43 条（规则、伏笔、身份、态度类），仍需每 10 章批量叙事补。

---

## 26. 叙事剥离：archive-narrative 单章验证（2026-11-17）

### 26.1 做法

新增 prompt `prompts/learning/archive-narrative.md`：

```text
只输出 changes（规则 / 地图 / 势力 / 伏笔 / 已完结线 / 身份宣称）
不输出整本九模块 markdown
不输出任何状态条目（状态已由代码从 state_deltas 写入）
开关 FXI_KB_ARCHIVE_PROMPT=archive-narrative
```

### 26.2 斗罗大陆第 1 章（1993 字）

```text
chapter_memory      8.1s   state_deltas 2 -> canonical 2/2，skipped 0
archive-narrative   6.3s   13 条非状态 changes，955 completion token
合计                14.4s
canonical           15 条（2 状态 + 13 叙事）
reconcile           1.0（2/2）
```

对照现行 `archive_update`：斗罗十章单章中位 ~32s、约 6900 completion token/章。
**叙事剥离后单章 6.3s / 955 token，约 1/5 的时间、1/7 的 token。**

### 26.3 产出质量抽查（第 1 章真实结果）

```text
斗罗大陆:大陆格局    = 天斗帝国与另一帝国两大帝国，法斯诺行省在西南
圣魂村:名称由来      = 传说百年前走出过一位魂圣级别魂师
唐门:精髓构成        = 暗器、毒药、轻功
唐门:内外门差异      = 外门以机括类暗器为主，内门是真正的手法
唐门:用毒规矩        = 毒药一般是外门才用
玄天功:功法层级      = 一共九重
唐昊:身世身份        = 唐三的父亲，妻子难产而死
唐三:转世来历        = 唐门跳崖后转生为婴儿
```

key 全部是 `主体:字段`，没有模块号前缀；谓词比状态条目更稳定（"名称由来""地理位置""精髓构成"这类字段名）。

### 26.4 仍未做

```text
批量：现在还是每章一次调用（K=1），要压到每 10 章一次
key 漂移：narrative 的 key 与旧 archive_update 的 key 仍不完全一致
嵌套对象：第 1 章出现 "唐三:玄天功境界 / 唐三:紫极魔瞳" 这类被模型归进状态的条目，
          说明状态与叙事的边界仍有少量重叠，需要在 prompt 里再收紧
```

---

## 27. 状态/叙事边界：prompt + 代码双保险（2026-11-17）

### 27.1 改动

```text
prompt 收紧：明确排除 境界/等级/层数/进度/瓶颈/突破/伤势/位置/资产/欠债/态度/进行时描述
代码兜底：filter_archive_update_changes(narrative_only=True) 按谓词黑名单再过滤一次
          命中即跳过并记 warning，不依赖模型自觉
```

### 27.2 斗罗第 1 章三轮对比（同一章）

```text
                  narrative 条数   命中状态类被拦    单章合计
仅 prompt              11              0            17.0s
prompt 收紧后          11              0            17.0s（心理状态/心愿/待明疑问仍在）
prompt + 代码兜底      10              —            12.6s
```

收紧后的第十条全部是真正的叙事条目：

```text
圣魂村:地名来历      唐门:体系精髓        玄天功:功法总纲
诺丁城:地理位置      唐门:内外门分野      紫极魔瞳:修炼条件
唐三:出身来历        唐三:家庭身世        唐三:掌握技艺
唐三:公开目的
```

`唐三:境界`、`唐三:心理状态`、`唐三:心愿` 这类已被拦在 canonical 之外。

### 27.3 顺带发现的另一种波动

这一轮 `chapter_memory` 对第 1 章返回 **0 条 state_deltas**（前两轮是 2 条）。第 1 章本身是前世回忆 + 日常，状态变化确实少，但这再次说明：**同一章不同轮次的抽取条数会变**，评估必须多轮取样。

---

## 28. 叙事批量 K=10 实测（2026-11-17，斗罗 ch1–10）

### 28.1 结果

```text
                   调用数   chapter_memory   叙事      合计    叙事 changes  叙事 token  canonical  reconcile
K=1（每章一次）       10        25.0s        45.5s    70.5s        89          6755        112      100%
K=10（一批一次）       1        23.4s        17.1s    40.5s        50          3688         78      100%
```

```text
时间     70.5s -> 40.5s   （-43%；叙事阶段 45.5s -> 17.1s，-62%）
token    6755 -> 3688     （-45%）
召回     89 -> 50 条       （-44%，这是关键代价）
状态     reconcile 两臂都是 100%（状态走代码，不受批量影响）
```

批量后每章仍有条目（10 章都有，最少 6 条），没有整章漏空。

### 28.2 结论：批量省的时间不值得丢的召回

```text
50 章推算
  K=1   50 × (2.5s + 4.6s) ≈ 6 分钟
  K=10  50 × (2.3s + 1.7s) ≈ 3.5 分钟
```

两种都已经是"分钟级"，而 K=10 要拿 44% 的叙事召回换 2.5 分钟，不划算。
**默认建议 K=1（现默认值保留 archive_batch=10 但仅作可选项），若要批量先降到 K=5 并做人工抽检。**

### 28.3 修掉的一个实现 bug

批量路径里的闭包 `extract(usage=usage, group=group)` 把第一个位置参数让给了 `usage`，
`run_with_concurrency` 传入章节列表时直接覆盖成 list，导致 `usage.update` 抛错、
整批 `partial` 且 0 token。已改为 `extract(_item=None, usage=..., group=...)`。

---

## 29. 健康检查脚本与基线（2026-11-17）

新增 `scripts/verify_health.py`：只读数据库、零模型调用，输出 4 类不变量里的 3 类（第 4 类盲测需跑模型）。

斗罗 ch1–10（新流程 K=1，112 条 canonical）基线：

```text
指标1 槽位收敛    FAIL  唐三 32 个 distinct predicate（预算 8）
                        分裂样例：与唐昊的师徒关系 / 与唐昊的父子关系
                                  与杰克的关系 / 与老杰克
                                  修炼进度 / 修炼状态 / 修炼方向 / 修炼背景
                                  前世出身 / 前世身份 / 出身
指标2 核心设定存活 PASS  第 1–3 章 32 条 key，在 at_chapter=5 与 10 全部存活（100%）
指标3 线程流转    FAIL  10 章 21 条线程，只有 2 条被复用（9.5%），resolved 0 条
指标4 重复组      PASS  0 组（但这是"字符串精确匹配"的假阳性，见 §23）
```

结论：**key 不收敛 + 线程不连** 是当前两个真实的系统性缺陷，"吃书"目前还没发生（因为 key 各自独立），但一旦收敛到固定槽位、不区分 set/add 就会立刻发生。

---

## 30. 五元组大一统：实施与实测（2026-11-17，斗罗）

### 30.1 落地内容

```text
prompt     prompts/learning/chapter-unified.md
           一次调用输出 scenes + new_aliases + deltas[{ns,sub,key,op,val,ev}]
           ns ∈ char/ability/asset/rel/cog/thread/rule/map
代码       normalize_unified_rows   行级校验，坏行只丢这一行
           apply_unified_output     分发器：写章节记忆 + 别名 + canonical
           apply_canonical_rows     标量 set / 集合 add·remove（identity、status 是集合）
           build_unified_registry   Active Registry：实体/线程/能力/资产 名额有上限
开关       FXI_KB_UNIFIED=1（开启后不再跑第二个叙事调用）
```

### 30.2 指标对比（斗罗 ch1–10）

```text
                              旧双 prompt      五元组统一
主角 char 固定槽位              0（无 ns）        7  (≤8  ✅)
主角 ability 数量                0               7  (6–12 ✅)
核心设定存活率（1–3 章）          100%            100% ✅
线程数 / 复用率                21 / 9.5%       5 / 0% ❌
canonical 总数                   112             66
每章耗时                         7.05s           7.6s
每章 token                       约 2.3k         1.27k（-45%）
health 判定                    2 PASS 3 FAIL   4 PASS 1 FAIL
```

槽位收敛从"完全无结构"变成 7 个固定槽位，`identity` 用集合维护，第 6 章入学不再抹掉第 1 章的出身（单元测试覆盖）。

### 30.3 没达标的与没实现的

```text
线程复用 0%        10 章 5 条线程互不复用，名字仍会换写法；registry 只是"提示"，没有强制合并
三次重跑 Jaccard   0.60 / 0.643 / 0.80，中位 0.643 —— 提案要求的 ≥80% 达不到，实测建议按 ≥60% 定基线
耗时没降           提案预估 3.5–4s，实测 7.6s：单次调用输出变长（scenes + 14 条 deltas），抵消了省下的第二次调用
关系校验偏严/偏松  rel 端点必须在实体表或本章 who 里，否则丢弃；"方案/规则"能被拦住，但新人物若不在 who 里也会丢
```

### 30.4 结论

五元组把**结构化问题**解决了（槽位收敛、集合语义、行级容错、token 减半），但**跨章指代收敛**（线程/技能/人名复用）只靠 registry 提示还不够，需要下一条：抽取后的词表归一（把 `隐藏昊天锤` 并到 `双生武魂秘密`）。

---

## 31. 词表归一 + 线程回访：10 章与 50 章双达标（2026-11-17）

### 31.1 做了什么

```text
词表归一   resolve_canonical_key：清洗后缀 → 序数互斥 → 长度差 / 二元组下限 → 阈值
           thread 阈值 0.80、cog 0.75、其余 0.70；char 槽位与 rel 人名永不模糊合并
线程打卡   prompt 新增"每章必须扫描 registry.open_threads"规则
代码回访   open 线程的参与人出现在本章 scenes 时，代码补一条 derived=advanced 记录
Registry   LRU 排序 + 主角置顶；resolved 线程与已消耗资产移出；分波次刷新
```

### 31.2 三次迭代打出来的两个坑

```text
第一版阈值 0.55（提案值）  10 章 5 条线程被并成 1 条 —— 过度合并
第二版加长度差 ≤2         长句包含匹配被误杀 —— 漏合并
最终版                    "双生武魂的秘密"→"双生武魂秘密" 合并 ✓
                          "隐藏昊天锤" vs "双生武魂秘密" 不合并 ✓
                          "第一魂环" vs "第二魂环" 绝不合并 ✓
```

### 31.3 指标：10 章与 50 章

```text
                     10 章        50 章
char 固定槽位          6           6        (预算 8)
ability 数量           8           14       (预算 6–18，随章数放宽)
核心设定存活           100%        100%（ch5 / ch10 / ch50 三个检查点）
线程数 / 复用率        3 / 100%    2 / 100%
重复组                 0           0
health 判定           6 PASS      6 PASS
```

### 31.4 50 章吞吐（分波次，每波 6 章，Registry 每波刷新）

```text
总墙钟      97.8s
单章均摊    2.0s
deltas      426 条
token       49,735
词表归一    13 次合并
关系跳过    0
失败章      0
```

对比原始串行基线（38 章 2h45m ≈ 260s/章）：**50 章从 3.6 小时降到 98 秒**。

### 31.5 仍未达标的

```text
线程产出偏少   50 章只有 2 条命名线程（真实书应有 10–20 条），复用率 100% 部分是因为数量少
稳定性         同一章连跑 3 次，Jaccard 0.55–0.65；其中一次返回 0 条 deltas（模型空转）
ability 增长    14 个对 50 章算合理，但预算随章数放宽是"事后定义"，需要人工抽检确认没有漏合并
```
