# Sage 工具搜索插件与 Agent 同步

## 状态与范围

已完成 Sage sagents 插件、Agent SDK 增量同步，以及 Sage Web、Desktop 和平台前端的配置选项。改动仅在显式启用 `sage.tool-selection.search` 时改变工具选择流程，原默认仍为 `llm`。本次未推送、未部署、未修改线上配置。

本次实现通用工具发现能力。Backend 定时任务 CRUD、数字员工创建默认装配和定时任务业务实现不在本次范围内。

## 运行契约

| 项目 | 行为 |
| --- | --- |
| 插件能力 | `tool.selection-policy`，可选 feature `tool.search` |
| 选择模型 | 不调用辅助筛选模型；主模型按需调用搜索入口 |
| 首次请求 | `tool_search` 和显式配置的已授权直接工具 |
| 搜索结果 | 正文返回工具名与简短说明；下一请求 tools 直接携带完整 schema |
| 参数 | query 非空且最多 1024 字符；limit 默认 8，范围 1–16 |
| 可见性 | 根据最终模型上下文中的本 Run 配对成功搜索引用，每次请求重新投影 |
| 结果移出 | 窗口裁剪或摘要替换后停止注入；需要时重新搜索 |
| 原展开入口 | search 不展示、检索或接受直接配置 `tool_expand_tools` |
| 授权 | 当前有效目录求交，不授予新权限 |
| 默认 | 原 llm、direct、recent、lexical 选择及展开恢复保持 |

搜索命中不成为永久 Direct 工具，也不写入 expanded_tool_names。引用使用已有成功工具结果 metadata 和真实 owner_run_id 持久化，恢复沿用 canonical Item 与既有 checkpoint，不增加业务表或加载状态。

## 模块边界

| 模块 | 实现职责 |
| --- | --- |
| SearchToolSelectionPolicy | 独立配置、直接工具与有效上下文投影、Run 缓存生命周期 |
| 本地索引 | 名称、说明、参数描述的 BM25 检索；稳定排序、空命中、目录签名失效 |
| ToolDiscoveryProvider | 普通工具执行协议适配；只负责发现，不另开 MCP 连接或执行业务工具 |
| AgentCompositionFactory | 搜索插件启用时组合 discovery catalog 与 executor |
| Step 构造器 | prepare_messages 后调用可选 select_for_context；搜索模式跳过不需要的提前窗口扫描 |
| Agent 特有适配 | 新可见工具的 request_segments 随最终工具集合加入或移除，并检测投影循环 |

未修改 assembler 的装配接口。create_loop 复用已有 InvocationGrantToolCatalog；底层直接调用 create_engine 的宿主负责传入已授权目录。发现目录继续复用调用模式与模型输入能力过滤。

索引每 Run 隔离，首次搜索延迟构建，目录内容变化使缓存失效，结束时释放。宿主原工具目录仍驻留，节省的是无关工具定义进入模型的开销。

## 配置页面

| 页面 | 可配置项 |
| --- | --- |
| Sage Web 系统插件与 Agent 能力编排 | 按需搜索工具、direct_tools 字符串数组 |
| Sage Desktop 插件配置 | 新选项、中英名称与说明、JSON 字符串数组 |
| 平台系统设置 → 插件管理 | 工具选择策略、新选项、直接展示工具数组 |
| 平台智能体 → 高级设置 → 能力编排 | 单 Agent 覆盖、保存与恢复系统默认 |

系统设置保存后遵循原重启生效规则；Agent 配置用于后续 Run。现有配置 API 与插件目录自动提供新选项，无需新接口。显式 defer_loading 提示优先于直接工具配置。

## 验证结果

| 验证 | 结果 |
| --- | --- |
| Sage 搜索、原选择、Step、上下文、配置专项 | 70 passed |
| Agent 同类专项及 request_segments | 72 passed |
| Sage Web | 198 测试通过，构建通过 |
| 平台前端 | 测试与类型检查/构建通过 |
| 平台浏览器（模拟 API） | 系统选择、数组编辑、保存/重载、Agent 覆盖与恢复默认通过；无 console/pageerror |
| 对抗验证 | 禁用最终上下文投影后，可见性测试失败，恢复正常实现后通过 |

脚本模型覆盖授权过滤、完整参数直接调用、结果移出、跨 Run 与配对校验、撤销授权、索引失效、旧 llm、新 engine 审批恢复且不再次搜索、资源释放和同名冲突。Agent 另覆盖工具说明随可见性出现一次及移除。

全量离线测试不是全部通过：Agent 为 6573 passed、1 failed、222 skipped、27 deselected，唯一 MCP 进程清理失败单独复验通过。Sage 为 5284 passed、37 failed、229 skipped、27 deselected；6 项非评测失败已在修改前基线复现，31 项 Tau 评测失败受本地依赖缺失及后续导入失败影响，补 toml 后仍缺 addict，未宣称完整评测通过。全量结果在最终去除重复扫描前取得；最后改动以以上专项复验。

Desktop 本地没有 Flutter/Dart，未运行原生构建与交互测试；其配置透传已通过 Python 测试。未运行 live 测试或真实模型召回质量评估。

## 本地性能

复现脚本：[benchmark-tool-search.py](benchmark-tool-search.py)；原始测量：[tool-search-benchmark.json](tool-search-benchmark.json)。在配置好 SDK 测试依赖的 Python 环境中运行 `python tasks/benchmark-tool-search.py "$PWD"`。

合成工具目录中每个 schema 约 1.7 KB；热查询包含目录签名校验。

| 工具数 | 冷查询 ms | 热查询 p50 / p95 ms | 峰值 MiB | 全量定义字节 |
| --- | --- | --- | --- | --- |
| 100 | 5.582 | 0.473 / 0.556 | 0.346 | 177807 |
| 1000 | 26.074 | 4.560 / 4.791 | 3.409 | 1778007 |
| 5000 | 133.332 | 26.123 / 28.553 | 17.021 | 8890007 |

首次仅发现入口定义 486 字节，延迟工具定义数 0，辅助选择模型调用数 0。此为本地索引与定义体积测量，不代表 MCP 网络延迟、真实 LLM tokens 或任务端到端耗时。
