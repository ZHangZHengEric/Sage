# 工作区记忆搜索

本插件保留官方工具包，只给 `search_memory` 增加当前工作区的文本文件搜索。

长期记忆和 Session 历史直接复用 `MemoryTools.search_memory`。原 `status`、`query`、`long_term_results`、`session_results` 保持原值；文件结果另放 `workspace_results`。没有匹配文件时，原有 `results` 完全不变。有文件时，按原记忆结果与文件结果交替合并，保留各自相对顺序并遵守原 Top-K 上限，不比较不同语料的分数。

插件不接管记忆写入、提炼或存储。原 provider、SQLite 文件、作用域、读写开关和 Session 授权边界均沿用宿主现有配置，已有数据无需迁移。Sage Server 和 Agent Server 的内置工具默认选择本插件；系统插件页可切换为 `sage.tool.official`，Agent 可单独覆盖或恢复系统默认。系统选择保存后重启生效，Agent 选择用于其后续新 Run；显式选择不会被默认值强制替换。其他宿主仍由各自配置决定。

## 文档索引

首次绑定到获准读取和列举的工作区时，插件在后台按版本建库。Run 建立后，主动搜索和非空搜索词触发的自动召回共用 SQLite FTS5。查询打开只读连接，按 BM25 取每份文档的最佳片段，复核调用方权限后关闭连接。没有常驻文档模型。首次建库期间可返回已提交的命中，长期记忆和历史查询照常执行。

Server 把索引和注册信息存放在 `runtime/workspace-memory`，按沙箱租户、实际工作区和索引预算隔离。禁止将索引目录暴露给 Agent。文件接口和导入完成后按路径通知，本地 Shell 和外部同步用原生通知。变更合并后只读取版本不同的正文，目录移动只检查相关子树。Server 共享调度器在重启和低频核对时补漏，空闲时只保留路由和状态。SDK 独立运行可用 `SAGE_WORKSPACE_INDEX_ROOT` 指向宿主私有持久目录，内存沙箱随 Run 清理。

更多配置和验证方法见 [工作区检索](../../../../../docs/zh/memory/workspace-search.md)。
