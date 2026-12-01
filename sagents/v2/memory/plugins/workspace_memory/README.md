# 工作区记忆搜索

本插件保留官方工具包，只给 `search_memory` 增加当前工作区的文本文件搜索。

长期记忆和 Session 历史直接复用 `MemoryTools.search_memory`。原 `status`、`query`、`long_term_results`、`session_results` 保持原值；文件结果另放 `workspace_results`。没有匹配文件时，原有 `results` 完全不变。有文件时，按原记忆结果与文件结果交替合并，保留各自相对顺序并遵守原 Top-K 上限，不比较不同语料的分数。

插件不接管记忆写入、提炼或存储。原 provider、SQLite 文件、作用域、读写开关和 Session 授权边界均沿用宿主现有配置，已有数据无需迁移。Sage Server 和 Agent Server 的内置工具默认选择本插件；系统插件页可切换为 `sage.tool.official`，Agent 可单独覆盖或恢复系统默认。系统选择保存后重启生效，Agent 选择用于其后续新 Run；显式选择不会被默认值强制替换。其他宿主仍由各自配置决定。

工作区索引仅在调用搜索时创建，属于当前 Run，按文件版本增量刷新。只搜索沙箱允许读取的文本文件，受文件数量、大小和扫描预算限制；隐藏文件、链接、二进制与依赖目录不纳入。Run 结束时释放索引。
