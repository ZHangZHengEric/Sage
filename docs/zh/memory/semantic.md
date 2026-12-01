---
layout: default
title: 可选结构化记忆
nav_exclude: true
lang: zh
ref: v2-memory-semantic
---

{% include lang_switcher.html %}

# 可选结构化记忆

Sage 新增可选的结构化记忆引擎。现有 SDK、Desktop、Server 的默认绑定、Claw 文件、旧记忆库和发布路径保持原行为。本实现尚未部署；不包含旧数据迁移；内置记忆存储使用本地 SQLite。

## 职责

| 模块 | 职责 |
| --- | --- |
| SessionStore | 原始会话、工具结果和发布事实，保持权威历史 |
| managed SQLite | 有效记忆、作用域版本、准入与操作回执、删除恢复记录、遗忘屏障、待发布操作、学习任务 |
| semantic 插件 | 显式记住、修正、遗忘、画像与发布后的学习 |
| source-feed | 宿主授权的来源枚举、读取与提交前权限复核 |

插件实现分别位于 `plugins/semantic/`、`plugins/managed_sqlite/`。协议、身份和注册由 memory 模块管理，插件不导入同领域的其他插件。SQLite 表属于新插件专用数据库，不扩展现有业务库，也不建立独立审计流水。

结构化记忆使用插件内的 `SemanticMemoryService` 和 `SemanticSessionAccess`，分别负责 Run 协调和删除屏障。既有 `MemoryService`、Session 访问类保持原实现。准入策略、搜索结果投影和学习模型请求归插件管理；框架仅保留显式选择及生命周期接线。引擎按 Agent 修订隔离，来源 feed 随修订装配；两者都不在 App 启动时提前创建。App 的删除访问仅在显式绑定引擎时启用同一插件屏障，复用原存储。

## 初始化

服务对话选中插件后，装配存储实例时自动创建目录和 `semantic-memory.sqlite3`，无需手工初始化或配置 `path`。数据库沿用宿主既有记忆根目录，与官方 `memory.sqlite3` 同目录；Server 为 `<data_root>/runtime/memory/`，SDK 为 `<state_root>/memory/`。

首次建库完成后原子发布文件，多进程同时创建时复用已完成的库；权限为 0600。已有库只校验结构和版本，缺结构时明确拒绝启用，不覆盖或自动升级。安装、导入、注册及未选中插件的运行不会创建新库。没有迁移或旧记忆导入，旧库和文件保持原样。

## 显式绑定

在目标应用或 Agent 的新运行时修订中配置 `runtime.capabilities`。例子中的路径、Session 和身份均由宿主提供：

```yaml
capabilities:
  execution.binding:
    plugin: sage.execution.binding.local-workspace
    config:
      workspace: /absolute/path/workspace
  memory.provider:
    plugin: sage.memory.managed-sqlite
  memory.engine:
    plugin: sage.memory.engine.semantic
  memory.source-feed:
    plugin: sage.memory.source-feed.sessions
    config:
      context:
        actor:
          principal_id: user-a
          principal_type: user
          tenant_id: tenant-a
      scopes:
        - tenant_id: tenant-a
          principal_id: user-a
          agent_id: agent-a
          workspace_id: workspace-a
      session_ids: [session-a]
  context.segment-provider:
    - plugin: sage.context.memory-profile
      name: memory-profile
  tool.provider:
    - plugin: sage.memory.tools.semantic
```

保留应用原本需要的其他绑定；这个片段不是完整部署配置。Agent 的 `tools` 还须显式授权 `search_memory` 和需要的结构化工具。新工具不会自动获得权限。

`sage.memory.tools.semantic` 复用标准工具并用结构化搜索替换旧 `search_memory`；启用时不再同时绑定 `sage.tool.official`。搜索格式、去重和 Run 缓存清理由新插件负责，官方工具实现保持原样。注册统一位于现有 `memory/registrations.py`。

新组合保留标准 `official` 绑定名、取消和 Run 清理能力。Server 的普通 Agent 仅在宿主显式选择新引擎时切换产品工具组合，并保留外部工具；Package 显式声明的工具不被覆盖。

| 绑定 | 约束 |
| --- | --- |
| memory.engine | 默认无绑定；要求 provider 支持 managed-mutations |
| memory.source-feed | 自动写开启时必须绑定；只能枚举宿主选定的根 Session 树 |
| memory-profile / semantic tools | 借用真实 Run 绑定的服务，要求 execution.binding |
| runtime.start_workers | false 时不启动新学习 worker，任务仍可持久化 |

Server 可使用 `com.sage.server.memory-source-feed`，配置 `owner_id`、`catalog_agent_id`、`scopes`。它复用现有工作区 Session 归属分页，复核有效记忆身份，不从全局业务数据库任意扫描会话。Server 默认配置不增加该绑定。当前 Server 宿主使用 `start_workers=False`，不会运行学习 worker；已入队任务保留，Server 后台学习尚未接入。

本轮接入范围为 SDK 可选插件和 Server 适配。Desktop 继续走现有默认流程，不增加新插件配置、文件加载切换或学习 worker 接线。工作区文件加载沿用各宿主原有流程。

若新引擎的 Run 仍携带旧 USER / MEMORY 文档正文，准入会拒绝。启用新引擎的宿主须提供不含旧文件记忆的上下文组合。

## 读写与发布

| 工具 | 输入 | 结果 |
| --- | --- | --- |
| remember_memory | content、kind | 稳定 ID 和提交回执 |
| get_memory | memory_id | 当前有效正文、revision、时间、来源 |
| revise_memory | memory_id、expected_revision、content | CAS 修正或明确冲突 |
| forget_memory | memory_id、expected_revision | 删除有效正文及索引，建立来源屏障 |
| search_memory | query、top_k | 分开的有效记忆摘要与历史证据 |

普通运行的显式操作立即提交；snapshot-isolated 操作暂存，返回 `pending_publication`。未发布或拒绝的 snapshot 不改变有效记忆。发布后整批提交；发生并发冲突时整批阻断，清除暂存正文，后续来源仍能投递。

准入按执行者和幂等键持久冻结意图及授权代次；自动 Session、显式 Session 和 FORK 重放不重新授权旧来源。同键修改请求或宿主冻结配置仍明确冲突。暂存发布在写事务中核对确切批次；并发新增的操作保留待重读，只有版本或代次已失效的暂存行被阻断。临时删除屏障不会清除待发布正文。

同一工具意图重放使用持久回执，不重复写入。重用幂等键但改变正文会报冲突。修正不能覆盖并发版本；遗忘同时清除 FTS 内容并推进版本和代次，使旧 worker 不能恢复正文。屏障按 Session + Run 的原始来源识别，工具调用、发布和算法版本变化不能绕过它。未来显式重新记住是新的授权操作。

Sage 既有范围解析保留；新 session 模式用 RunSnapshot 的 canonical Session ID 和 Session 创建时刻生成实例命名空间，不使用可能为空的原始 StartRun.session_id。各 Agent 的 recall / auto_write 开关在宿主准入时冻结：只读不暴露写工具，只写不返回读取结果，全关不召回或学习。子 Agent 使用自己的开关和作用域，私有子记忆不提升到根。

## 学习与恢复

发布通知只持久化来源任务并唤醒 worker，不等待模型。worker 使用冻结的 Agent 模型，通过既有 provider 和有界模型调用提炼并合并。输入包括用户表达、必要的助手上下文及实际工具结果；助手建议不能单独成为有效事实。模型可以返回空结果、忽略或未解决冲突。

首期使用 FTS/BM25 和有限的近期候选，不加入向量服务或强制逐步重排。默认每个 engine 一个 worker，模型调用限时；版本冲突会重新读取和计算。

任务、租约、递增 fencing token、完成状态与记忆变更在 SQLite 内原子提交。租约在数据库事务内检查。授权在模型调用后复核，不重复读取整份历史；失败不推进完成状态。来源丢失或授权撤销取消任务。进程关闭留下可恢复的任务，不删除数据。

source-feed 以有界分页轮询补扫，游标是一次扫描的分页位置，不冒充发布水位。晚发布 snapshot 在后续扫描中可发现。选定 Session 已删除时继续扫描其余来源；明确的授权拒绝仍拒绝枚举，已入队来源授权撤销则取消任务。普通与后台子 Run 都沿来源链核对祖先审核和工作区授权代次。

删除准备把 Session 实例、恢复命名空间和本次屏障原子写入独立库。canonical 删除在原有树锁内核对所有权、实例及已准备的后代集合；同 ID 重建或并发新增后代会拒绝旧删除。明确拒绝时逐项撤销本次屏障，某项失败不阻断其他回滚；提交结果不明时保留恢复记录和屏障。

启动与后台 worker 按页对账：旧实例已消失或被新实例替换时完成清理；明确标记回滚且原实例仍存在时撤销自身屏障；仍存在的 pending 实例不猜测回滚，可重试原删除。禁用后台 worker 时仅执行启动对账及删除入口对账。只读配置也可执行删除恢复，不调用学习模型。新插件条件删除的 SQL 回执异常会使相关缓存失效，后续读取重新核对持久状态。

| 上限 | 当前值 |
| --- | --- |
| 参考 feed 选定 Session 树 | 200 个 Session；超限报错，不能声称扫描完整 |
| worker 同时处理的作用域 | 100 |
| 单来源事件 | 默认 2,000，可显式配置至 10,000 |
| 提炼来源字节 | 默认 64,000，超限不截断后提交 |
| 合并候选 | 默认 50 |
| 一批模型决策 | 最多 20 |

不同冻结配置的来源使用不同任务版本。停用或更新时必须保留匹配的 worker，或先排空其任务；不能让旧 worker 领取未知新组合。

## 验证状态

核心存储、工具、发布、故障恢复、子作用域与默认关闭行为有隔离测试，SDK 与 Server 插件测试已在本地通过。真实模型效果评测、外部数据库验证和目标部署尚未执行。
