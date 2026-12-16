---
layout: default
title: 按需工具搜索
parent: 架构
nav_order: 23
lang: zh
ref: v2-detail-sagents-v2-tool-search
---

{% include lang_switcher.html %}

# 按需工具搜索

`sage.tool-selection.search` 是可选工具选择策略。主模型调用 `tool_search` 后，下一请求直接获得命中工具的完整参数，无需辅助筛选模型或 `tool_expand_tools`。默认仍为 `llm`。

## 数量与范围

| 字段 | 所属 | 契约 |
| --- | --- | --- |
| `max_direct_tools` | 搜索策略 config | 直接展示数量上限，默认 24，范围 0–10000 |
| `tools` | AgentDefinition | 完整授权工具范围，包括 MCP 等工具 |
| `direct_tools` | AgentDefinition | 首次及后续直接展示名单，必须是 tools 的子集，SDK 默认空 |
| `tool_search` | SDK 运行时 | 自动装配，不占直接展示配置名额 |

数量为 0 时，直接展示名单应为空。直接名单只影响模型可见性，不扩大授权；调用模式与模型能力过滤仍生效。显式选择直接展示可覆盖 Provider 的默认延迟加载提示。展开工具不属于新策略的直接或检索入口。

```python
from sagents.v2.package.manifest.agents import AgentDefinition
from sagents.v2.package.manifest.runtime import CapabilitySelection

selection = CapabilitySelection(
    plugin="sage.tool-selection.search",
    config={"max_direct_tools": 24},
)
agent = AgentDefinition(
    name="Assistant",
    instructions={"inline": "Use the available tools."},
    tools=("file_read", "file_write"),
    direct_tools=("file_read",),
)
```

将 `selection` 绑定到 `runtime.capabilities["tool.selection-policy"]`。系统与 Agent 的策略页面只配置数量。具体直接工具在 Agent 的工具范围下选择，MCP 与普通工具使用同一选择范围。应用层可初始化默认名单；平台新建 Agent 将默认工具中的非定时任务工具直接展示，新增 MCP 工具也默认直接展示，用户可取消。

## 搜索与上下文

| 参数 | 约束 |
| --- | --- |
| `query` | 非空，最多 1024 字符 |
| `limit` | 默认 8，范围 1–16 |

完整工具名精确命中时只返回该工具，即使它已经可见。关键词搜索优先返回当前模型请求中尚未展示的匹配工具，剩余名额由已展示的匹配工具补足。两组内均按 BM25 得分降序排列，同分按工具名升序排列。

结果正文返回工具名和简短说明，完整 schema 在下一请求的 tools 中传递。引用通过正常成功工具结果 metadata 持久化，并与实际调用及 Run 配对。

命中工具根据最终模型上下文中的本 Run 搜索结果重新投影；窗口或摘要移出后停止注入，不按 Run 永久累计。权限与定义始终按当前目录核对，恢复沿用原结果 Item 和 checkpoint。

## SDK 接入

标准 `AgentCompositionFactory.create_loop` 使用 Agent 的直接名单及原授权目录。底层 `create_engine`、`AgentLoopEngine` 可通过 `direct_tools` 传入直接名单；宿主负责提供已授权目录。

直接构造 Loop 的宿主可组合 `ToolDiscoveryProvider(policy, catalog_reader)`、`CompositeToolCatalog` 和 `CompositeToolExecutor`。自定义请求构造器需在上下文组装后调用 `select_for_context`，并将直接名单放入 `ToolSelectionRequest.direct_tools`。

索引每 Run 延迟构建、目录变化失效、结束释放。宿主仍持有完整工具目录；减少的是无关定义进入模型的开销。原 llm/direct/recent/lexical 的选择与展开行为保持。

## 其他选择策略的延迟加载

使用 `direct`、`recent`、`lexical` 或 `llm` 时，可通过 `@tool(defer_loading=True)` 或 `definition.with_deferred_loading()` 标记工具，并在当前 Run 提供 `tool_expand_tools`。模型起初只能看到工具名和简介，可调用 `tool_expand_tools` 获取完整参数定义。

直接调用时，参数合法的请求仍按原有授权和执行流程处理。若工具尚未展开且参数校验失败，运行时保留原始错误，并在当前 Run 的工具数量限制内为下一步展开参数定义，供模型修正。中断恢复会还原展开状态，已完成的调用不会重复执行。`search` 策略继续按搜索结果决定可见性。
