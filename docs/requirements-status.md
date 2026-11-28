# 需求与问题状态

状态：2026-11-11  
关联：[架构契约](architecture-contract.md) / [补丁债务](patch-debt.md) / [四份规格覆盖](spec-coverage.md)

## 1. 当前作品

| 作品 | 记录 | 工件 | 说明 |
|---|---:|---|---|
| 斗罗大陆 | 427 canonical | 50 个 chapter_memory + 1 个 long_term_archive | 50 章 source_delta 对账 159/159 100%，read_layer=canonical |

查询必须带 `work`：

```text
/api/story?work=斗罗大陆
/api/story?work=斗罗大陆
```

不带 `work`：

```text
400 work is required when multiple works exist
```

---

## 2. 四份提示词需求

### 2.1 `提取细纲.txt` → `chapter_memory`

状态：**生成端可用，语义与结构化投影未完全到位。**

已实现：

- 章节边界
- 场景 + 因果段
- 认知/信息差结构
- Δ状态
- 未决线程
- 章节快照
- 工件版本、active/superseded
- 投影到 `kb_story_record`
- 投影重放
- FTS 检索
- 上下文组装
- 模糊兼容与 warning
- golden set 评估器

未实现：

| 需求 | 现状 | 影响 |
|---|---|---|
| 场景 11 要素逐项校验 | 只有段落长度 warning | 因果段可能缺项 |
| 3–7 场景硬约束 | 3–8 仅 warning | 过碎/过粗无法阻断 |
| 认知 POV 投影 | 只进 story_record | graph 无 holder/audience |
| 关系/目标结构化 | 只进 story_record | 未进 StoryRegisterEntry |
| 四本内部账本 | 无 | 事件/状态/认知/线程未分账 |
| 批次当前快照 | 无 | 下一批无法直接接续 |
| 对话/心理/战斗/面板编码规则 | 无 | 特殊内容被压成普通场景 |
| 跨章数值/顺序校验 | 无 | 冲突只能人工发现 |

验收标准：

- 场景因果段要素缺失可定位
- cognition 有 holder/audience
- relation/goal 进入结构化 register
- 连续 5 章无需人工修字段

### 2.2 `细纲转线网1/2.txt` → `storyline_network`

状态：**生成端可用，消费端已接入（2026-11-28）。**

已实现：

- 第一轮/第二轮
- 九节结构
- 八维出口
- 假设清单
- 批次工件版本
- 事件名展示，不强制章节号

未实现：

| 需求 | 现状 | 影响 |
|---|---|---|
| ~~线网进入 `/api/context`~~ | **已接入**：`include_kinds` 可显式点名；默认自动带当前批次 | — |
| ~~线网进入 `compile_archive`~~ | **已接入**：固定模块「当前线网」，`include_network=false` 可关 | — |
| 结构化 `kb_storyline*` | 只有文档 | 无法按线查询（保留：文档已可 FTS 检索） |
| 线与章节记忆交叉校验 | 无 | 线网可能与事实冲突 |
| ~~二轮证据差异报告~~ | **已保存**：`content.evidence_diff` 随工件入库 | — |
| 马甲/并行线/耦合/爽点轮换 | 依赖 prompt | 无结构校验 |

验收标准：

- 批次线网可被下一章 context 读取
- 线网节点能关联章节记忆
- 二轮修正能给出证据差异

### 2.3 `长期档案更新.txt` → `archive_update`

状态：**完整维护器：审阅草稿 + 模块级 diff + 动态状态不叠加（2026-11-28）。**

已实现：

- 原档案 + 新章 → 新版本
- 九模块
- active 唯一
- context 读取
- 回滚时按来源章节失效

未实现：

| 需求 | 现状 | 影响 |
|---|---|---|
| ~~更新判定草稿~~ | **已实现**：`content.review_draft` 三阶段草稿强制保留 | — |
| ~~模块级 diff~~ | **已实现**：`content.module_diffs[]`（module/field/op/info_type/before/after） | — |
| ~~`info_type=rule/dynamic/history`~~ | **已实现**：`dynamic` 禁止 `op=add`，写入即拒 | — |
| 单一事实源/跨栏去重 | 无 | 同一事实多模块重复 |
| POV 认知边界 | 无 | 作者/角色已知混用 |
| 时态/预设隔离 | 无 | 未发生信息可能提前写入 |
| 角色/线/地图自动流转 | 无 | 需要手工维护 |
| 模块四/五/六结构化面板 | 只有记录 | 关系网/角色面板不完整 |

验收标准：

- 每次更新有结构化 diff
- 动态状态以新换旧
- 跨模块无重复事实
- 连续 5 章档案可回滚

### 2.4 `chapter-memory.md` 运行时提示词

状态：**运行链路可用，v4 未重新基线。**

- v2 有 3 次稳定性数据
- v4 改为“不强制 cognition/unresolved”，允许空
- 模糊兼容已接入
- 还没有 v4 的 3 次重跑

---

## 3. 用户操作需求

| 需求 | 状态 | 说明 |
|---|---|---|
| 双模式作品（writing/learning） | 已有 | space 区分 |
| 实体别名 | 已有 | alias/identity |
| A/B/C 实体路径 | 部分 | 需要继续校验 |
| 章节快照/回滚 | 已有 | `rollback_after_chapter` |
| 生命周期过滤 + 1-hop recall | 已有 | snapshot/cognition |
| 账本/计时器 | 已有 | resource/item/debt/timer |
| 双轨来源 | 已有 | source/snapshot |
| 六种解析模式 | 已有 | state_update/deconstruct_extract/memory/chapter_memory/archive_update/storyline_network |
| 审计 | 已有 | structured + semantic hard rule |
| 写接口 + 单 API key | 已有 | X-API-Key |
| `kg` 只指向知识库 | 已有 | nginx 独立 |
| 两个作品分开查询 | 已修 | 多作品必须带 work |
| 一套读取源 | 已修 | `/api/story` archive-only |
| 避免重复记录 | 已修 | 去重 + 旧记录清理 |
| 分页完整 | 已修 | offset/next_offset |
| 避免无限补丁 | 部分 | 有 patch-debt 停止条件 |

---

## 4. 当前问题清单

### P0

1. ~~**`archive_update` 没有 diff/审阅**~~ ✅ **已关闭（2026-11-28）**
   - `POST /api/documents`（kind=archive_update）强制归一为三块：
     `review_draft` / `module_diffs` / `updated_archive_markdown`
   - `module_diffs[].info_type=dynamic` 只允许 replace/remove/retire，禁止叠加
   - 直写 `status=active` 也停在 `reviewed`；`/api/documents/review(accept)`
     才生成新的 active `long_term_archive` 并 supersede 旧版
   - 验收：`tests/test_external_artifacts.py`

2. ~~**线网未进入 context/compile**~~ ✅ **已关闭（2026-11-28）**
   - `GET /api/context` 默认带当前批次线网；`include_kinds` 可显式限定读源
   - 新增 `ref_work` + `ref_scope_key`：只读挂载另一部作品已审核的线网批次
   - `POST /api/compile_archive` 固定输出「当前线网」模块
   - 二轮修正的 `evidence_diff` 随工件保存，可审计

3. **核心分类未完全统一**
   - 现状：`active_storyline/map/faction` 等模块分类仍在
   - 影响：分类过滤语义不一致
   - 处理：加 `module` 字段，核心分类固定五种

### P1

4. **canonical 还没全局切为默认读取**
   - 现状：按作品 `read_layer` 切换，验证作品已 canonical
   - 原因：旧作品先重跑 archive_update

5. **神域没有章节记忆**
   - 只有 735 条回填 fact
   - 影响：context 没有上一章记忆

6. **斗罗只有 12 章；跨书已验证 6 本 × 2 章**
   - 进展：5 本两章 100%，十日终焉第1章 75%

7. **POV/时态/预设未校验**
   - 影响：认知越界、未来信息泄漏

8. **offset 分页不稳定**
   - 影响：写入期间翻页可能重复/漏
   - 处理：后续 cursor/keyset

9. **prompt v4 未基线**
   - 影响：不知道模糊兼容是否降低质量

10. ~~**章节记忆投影不是单事务**~~ ✅ **已关闭（2026-11-28）**
    - 投影改为单事务：先写新记录，落库成功后才清理旧投影
    - 任一行写入失败整笔回滚，上一版投影原样保留
    - 验收：`tests/test_external_artifacts.py::test_projection_write_is_atomic`

### P2

9. **真实章节 fixture 本地保留**
   - 影响：CI 只能跑合成用例

10. **warning 没有聚合看板**
    - 影响：问题不可见

11. **部署版本没有显式版本号**
    - 影响：生产/工作区漂移只能靠人工发现

---

## 5. 冲突与决策

| 决策 | 建议 | 状态 |
|---|---|---|
| 多作品是否必须带 work | 必须 | 已实施 |
| `/api/story` 是否只读档案 | 是 | 已实施 |
| 旧 graph 是否在线回退 | 否 | 已实施 |
| `archive_update` 是否人工 accept | 是 | 待确认 |
| 核心分类是否只保留五种 | 是 | 待确认 |
| 去重是否带章节号 | 是 | 已实施 |
| 真实章节是否进公开仓库 | 否 | 已实施 |

---

## 6. 完成定义

一个需求算完成，必须同时满足：

1. 有生成路径
2. 有结构校验
3. 有投影或明确“不投影”
4. 有读取路径
5. 有回滚/重放
6. 有测试或抽样证据
7. 有文档

只满足“模型能输出”不算完成。

---

## 7. 外部写作台（StoryForge）对接契约

写作台用完整版提示词在本地／外部强模型跑完，把工件直接回写知识库。
以下形态是**契约**，不再按书特判。

### 7.1 工件种类与 scope

| kind | scope_key | 说明 |
|---|---|---|
| `chapter_memory` | `chapter:<n>` | 章节记忆；`status=active` 时当场单事务投影 |
| `long_term_archive` | `main` | 长期档案（唯一 active） |
| `archive_update` | `main` | 待审草稿：三块结构，accept 后才晋升 |
| `storyline_network` | `batch:<start>-<end>` | 线网批次（含 `evidence_diff`） |
| `brainstorm_spec` | `global` | 线网转脑洞定稿 |
| `chapter_beats` | `batch:<start>-<end>` | 线网转新书细纲批次 |

不认识的 kind 仍然允许写入（保持旧调用方可用），但不享受上面的 scope 校验。

### 7.2 审阅

```http
POST /api/documents/review
{ "work": "...", "document_id": "...", "action": "accept", "note": "..." }
```

- 兼容旧写法 `{kind, scope_key, version}`
- `accept`：同 `(work, kind, scope_key)` 旧 active 自动 supersede（I4）
- `kind=chapter_memory`：触发单事务投影（先写新、再清理旧）
- `kind=archive_update`：生成新的 active `long_term_archive`
- `base_version` 不一致返回 409

### 7.3 读

- `GET /api/documents?work=&kind=&scope_key=`：不给 version/status 时**优先返回 active**
- `GET /api/context?work=&chapter=&include_kinds=&ref_work=&ref_scope_key=`
  - 同时点名 `canonical_archive` 与 `long_term_archive` 时只保留后者，另一个记入 `skipped_kinds`

### 7.4 回滚（契约 I8）

```http
POST /api/works/{id}/rollback
{ "work": "...", "from_chapter": 3 }
```

单事务完成：删 `chapter_index >= N` 的故事记录与快照 → supersede
`source_chapter >= N` 的章节记忆／长期档案／线网 → 把 `source_chapter < N`
的最近一版长期档案恢复为 active → 返回回执（含 `restored_archive`）。
没有来源章节的档案版本不会被复活（无法证明早于 N）。

