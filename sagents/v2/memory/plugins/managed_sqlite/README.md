# Managed SQLite 记忆存储

此 provider 为 [semantic 记忆插件](../semantic/README.md) 提供独立 SQLite 功能状态。它不自行提炼记忆，也不直接接受普通 provider 的 `remember / forget` 写入；写入必须经过引擎的 CAS 和授权来源约束。

## 功能状态

| 表 / 索引 | 用途 |
| --- | --- |
| `managed_schema` | 检查空库结构版本，当前仅版本 1 |
| `managed_admissions` | 执行者与幂等意图的冻结准入回执；重放沿用原授权代次 |
| `managed_deletions` | 已授权 Session 实例、恢复命名空间及 pending/rollback 状态；清理后删除 |
| `managed_scopes` | scope revision、遗忘代次与 workspace 授权代次 |
| `managed_records` | 有效条目正文、类型、revision、状态、时间与来源 |
| `managed_fts` 与触发器 | 正文和摘要的词法检索；随条目变更同步 |
| `managed_receipts` | 持久幂等回执，避免结果丢失后重复写入 |
| `managed_staged` | snapshot 待发布操作与初始版本；发布或阻断后清暂存正文 |
| `managed_barriers` | 遗忘来源屏障、Session 删除 attempt 与永久实例屏障 |
| `managed_tasks` | 来源任务、实际/根 scope、owner、lease、token、重试和完成状态 |

这些是记忆功能的运行状态，不是独立审计流水。记录修正采用稳定 ID 原位更新，不保存全部旧正文版本。

## 原子边界

| 操作 | 同一 SQLite 事务内的约束与更新 |
| --- | --- |
| 显式提交 | scope CAS、来源代次与 Session 屏障、记录 / FTS、回执 |
| snapshot 发布 | 确切暂存批次与版本匹配、整批变更、暂存状态和回执 |
| 学习提交 | scope CAS、owner / token / 租约、代次 / 屏障、记忆变更与任务 completed |
| 遗忘 | 删除正文 / FTS、推进代次、屏蔽旧来源并撤销旧 token |
| Session 删除准备 | 恢复记录、本 attempt 屏障及相关 token 撤销；保留正文以便明确失败时回滚 |
| Session 删除完成 | 永久实例屏障、session scope 正文清理、暂存清理、任务取消及恢复记录移除 |
| workspace 清空 | 推进根授权代次，清理目标记录 / 暂存并取消任务 |

数据库操作使用 `BEGIN IMMEDIATE`，每次操作建立独立连接，worker 不持有长期连接。模型推理在事务外执行。SessionStore 与记忆 SQLite 之间没有跨库事务；通过来源重复投递、库内幂等和有界补扫恢复。

默认检索只返回当前 scope 中 active 且未过期的记录。FTS / BM25 负责召回，不使用向量服务。完整架构和各流程图见 [semantic README](../semantic/README.md)。

## 初始化

服务对话选中插件后，存储实例自动创建缺失的目录和 `semantic-memory.sqlite3`。沿用宿主既有记忆根目录，与官方 `memory.sqlite3` 同目录，不另配 `path`：Server 为 `<data_root>/runtime/memory/`，SDK 为 `<state_root>/memory/`。

新库在同目录临时文件中完成建表，以 0600 权限原子发布；并发首次打开复用已完成的库。失败时移除本次临时文件，不留下半成品目标库。已有文件只检查结构和版本，拒绝覆盖或自动升级。SQL 内置于插件，无手工初始化、迁移或导入步骤。安装、导入、注册及未选中插件的运行不会创建新库。

```yaml
memory.provider:
  plugin: sage.memory.managed-sqlite
memory.engine:
  plugin: sage.memory.engine.semantic
```

这是能力选择片段，不是完整应用配置。开启自动写还需绑定授权 source-feed；启动学习 worker 还取决于宿主最终的 `runtime.start_workers` 配置。
