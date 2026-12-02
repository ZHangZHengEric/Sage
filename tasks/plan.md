# 工具搜索与直接展示

## 最终配置

已实现 Sage SDK、Sage 设置页、Agent SDK 与平台配置页；本地提交，未推送或部署。原默认仍为 llm，显式选择 `sage.tool-selection.search` 才启用搜索策略。

| 字段 | 所属 | 行为 |
| --- | --- | --- |
| max_direct_tools | 系统/Agent 工具选择策略 | 直接展示数量上限，默认 24，范围 0–10000 |
| tools、external_tools | Agent 配置投影 | 完整工具范围；保存到 Package 的 AgentDefinition.tools |
| direct_tools | AgentDefinition / 配置投影 | 直接展示子集，不能扩大工具范围 |
| tool_search | SDK 运行时 | 自动加入；无需在 Agent 工具范围里选择 |

数量为 0 时，直接展示名单必须为空。默认创建 Agent 的工具范围保持，平台将其中非定时任务工具默认放入直接展示；用户新增 MCP 工具也默认直接展示。用户取消直接展示后，后续无关编辑不会重新添加。移除工具范围会同步移除相应直接名单。展开入口不属于搜索策略的直接或检索工具。

SDK 的直接名单默认空；应用层负责上述创建默认值。SDK 不包含定时任务名称或平台业务判断。

## 页面

平台“工具与能力”仅包含技能、工具、知识库三部分。MCP、远端智能体和普通工具进入同一个工具选择器；来源与连接分类保留在选择器内部。搜索策略下，上方选择完整搜索范围，下方从该范围选择直接展示工具，包括已选的技能搜索、图片等工具。

系统插件页及 Agent 能力编排只配置数量，具体名单使用工具范围内的选择器，不手工输入名字。Sage Web 复用原统一工具选择器；Desktop 参数页改为数量。

## SDK 与保存边界

| 模块 | 职责 |
| --- | --- |
| AgentDefinition、ResolvedAgent | 保存直接子集；空默认不改变旧包/图的序列化 |
| SearchToolSelectionPolicy | 校验直接数量，按请求的直接名单和有效上下文生成 tools |
| AgentCompositionFactory、Step builder | 传递已编译直接名单，保留授权、调用模式及模型输入过滤 |
| Agent 平台适配 | 保留 request_segments、defer_loading；显式直接选择覆盖默认延迟提示 |
| Catalog Package | 名单的持久化来源；不新增数据库表或字段 |
| 配置保存 | 统一范围校验、数量校验、默认初始化和范围撤销 |
| HTTP 契约 | 请求与响应保留 direct_tools；省略时沿用默认或已有选择，显式空数组清空；工具目录保留 defer_loading |

一次 tool_search 后，下一模型请求携带完整 schema，无需 tool_expand_tools 或辅助筛选模型。命中工具随最终模型上下文中的本 Run 成功引用生效；窗口/摘要移出后停止注入，不永久累计。结果提交、checkpoint、审批与恢复沿用现有机制。原 llm/direct/recent/lexical 不采用新投影规则。

## 本地验证

- SDK 与配置收尾专项：Sage 103 passed，Agent 110 passed。
- 所有扩大验证中定位到的失败均已复验：Agent 105 passed，Sage 70 passed，覆盖记忆开关、外部工具子任务范围、重叠输入去重和 MCP 资源目录。
- 扩大验证原结果为 Sage 1298 passed / 1 failed、Agent 1396 passed / 5 failed；失败已修复或校准已有目录契约并专项通过，未将原结果改称全量全绿。
- Sage Web 198 项、平台前端 305 项通过；两端 Web 构建通过。
- 真实 Chrome + 模拟 API 验证数量保存/重载、完整统一范围、MCP 默认直接展示、候选范围、数量上限、手工取消保持、范围撤销、恢复默认及 320/768/1024/1440 屏宽；无页面/控制台错误。
- Desktop 缺 Flutter/Dart 工具链，未运行原生构建和交互验证。未运行 live 或真实模型质量评估。

## 搜索性能基准

复现脚本：[benchmark-tool-search.py](benchmark-tool-search.py)；原始结果：[tool-search-benchmark.json](tool-search-benchmark.json)。该基准使用空直接名单、合成工具目录，每个 schema 约 1.7 KB。

| 工具数 | 冷查询 ms | 热查询 p50 / p95 ms | 峰值 MiB |
| --- | --- | --- | --- |
| 100 | 5.582 | 0.473 / 0.556 | 0.346 |
| 1000 | 26.074 | 4.560 / 4.791 | 3.409 |
| 5000 | 133.332 | 26.123 / 28.553 | 17.021 |

热查询含目录签名校验。空直接名单的发现入口定义 486 字节；平台默认直接工具的定义需另计。此为本地索引基准，不包含 MCP 网络、真实模型 tokens 或端到端任务耗时。
