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

`sage.tool-selection.search` 是可选工具选择策略。主模型需要更多能力时调用 `tool_search`，本地 BM25 检索命中后，下一次模型请求直接提供完整工具参数，无需 `tool_expand_tools` 或辅助筛选模型。

## 配置

```python
from sagents.v2.package.manifest.runtime import CapabilitySelection

selection = CapabilitySelection(
    plugin="sage.tool-selection.search",
    config={"direct_tools": ["turn_status", "load_skill"]},
)
# 将 selection 绑定到 runtime.capabilities["tool.selection-policy"]。
```

| 配置 | 行为 |
| --- | --- |
| `direct_tools` | 首次直接展示的已授权工具名，默认空列表；不扩大授权 |
| `tool_search` | SDK 自动装配并展示，无需加入业务工具名单 |

仅声明实际已注册、已授权的直接工具。显式 `defer_loading` 提示优先于直接展示配置，相关工具仍通过搜索加载。

## 搜索与可见性

| 参数 | 约束 |
| --- | --- |
| `query` | 非空查询，最多 1,024 字符 |
| `limit` | 默认 8，范围 1–16 |

结果正文返回名称和简短说明，完整 schema 在下一次请求的 `tools` 中传递。工具引用保存在正常成功结果的 metadata 中，并与真实调用和 Run 关联。

工具定义仅随最终模型上下文中的成功搜索结果生效；窗口裁剪或摘要替换后停止注入，需要时重新搜索。不存在 Run 内永久加载集合，也不修改展开 checkpoint。权限、调用模式和模型输入能力仍使用当前受限目录检查。

索引在第一次搜索时构建，目录变化使缓存失效，Run 结束释放。宿主仍保留 Provider 原工具目录；省下的是无关定义进入模型的开销，而非取消所有 schema 驻留。

## SDK 接入

标准 SDK `AgentCompositionFactory.create_loop` / `create_engine` 在显式选择新策略时自动组合发现 Provider。`create_loop` 使用现有 Run 授权目录；直接调用 `create_engine` 的宿主负责传入已授权目录。

直接构造 `AgentLoopEngine` 的宿主可使用 `ToolDiscoveryProvider(policy, catalog_reader)`，通过现有 `CompositeToolCatalog` 和 `CompositeToolExecutor` 组合。`catalog_reader(run_id)` 必须返回已授权且满足当前调用模式、模型能力的工具目录。自定义请求构造器需要在上下文组装完成后调用 `select_for_context`。

原 `llm`、`direct`、`recent`、`lexical` 默认选择及 `tool_expand_tools` 的参数、执行和恢复行为保持原样。新策略不提供旧展开入口，默认配置不切换。
