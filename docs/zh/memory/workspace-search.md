---
layout: default
title: Workspace 文件与会话历史检索
nav_exclude: true
lang: zh
ref: v2-memory-workspace-search
---

{% include lang_switcher.html %}

# Workspace 文件与会话历史检索

`sage.tool.workspace-memory` 是可选的 Run 级工具插件。它提供官方工具集合，并将其中的 `search_memory` 替换为 workspace 文本文件与会话历史联合检索。默认绑定不变；代码已在本地验证，尚未部署。

文件记忆与结构化记忆均由记忆模块管理实现与注册。文件记忆插件提供的扩展能力为 `tool.provider`；插件 ID、绑定方式及检索契约保持不变。

## 接入

在运行时的 `tool.provider` 中用本插件替换 `sage.tool.official`，保留需要的其他工具插件。两个官方工具集合不能同时绑定，否则会产生重复工具名。Agent 的 `tools` 仍需显式授权 `search_memory`；自动召回还需开启 Agent 的 `memory.recall`。

```yaml
capabilities:
  execution.binding:
    plugin: sage.execution.binding.local-workspace
    config:
      workspace: /absolute/path/workspace
  tool.provider:
    - plugin: sage.tool.workspace-memory
  session-memory.provider:
    plugin: sage.session-memory.sqlite-bm25
    config:
      root: /absolute/path/session-memory
```

这是 SDK 的运行时绑定片段。文件来自当前 Run 的执行绑定；本地、内存与 Cube 沙箱均实现所需的扫描接口。第三方沙箱需要实现 `SandboxFileScanner.scan_paths`，不支持时明确报错。Desktop 和 Server 的默认工具选择未切换，也未增加页面开关。

本插件不查询 `memory.provider` 中的长期记忆记录，也不提炼或写入记忆。纯文件记忆场景可绑定 `sage.memory.noop` 并关闭 `memory.auto_write`。会话历史检索独立使用 `session-memory.provider`；绑定 noop 时会话结果为空。

## 工具契约

| 输入 | 含义 |
| --- | --- |
| query | 查询文本，不能为空，最多 4,000 字符；支持中文、英文和文件名 |
| top_k | 默认 5，限制在 1–100；各组最多返回此数量，合并结果也受此限制 |
| session_id | 默认使用当前工具调用所属 Session；可检索范围由既有历史投影边界决定 |

| 输出 | 含义 |
| --- | --- |
| workspace_results | 按 BM25 排序的文件命中，每个文件返回最佳片段 |
| session_results | 已授权且未进入当前模型上下文的会话历史 |
| results | 两组按各自名次交替合并；不比较不同语料库的 BM25 分数 |
| workspace_scan | 当前已索引文件数及因大小、编码或二进制内容而跳过的文件数 |

文件命中包含 `memory_type=workspace`、`path`、`start_line`、`end_line`、`content`、`score` 和 `reason`。路径使用当前沙箱命名空间，行号从 1 开始且两端包含，可交给 `file_read` 继续读取。每个片段最多 40 行、2,000 字符；超长单行会分段，仍保留原行号。

## 范围、隔离与资源

搜索范围为当前 Run 的 workspace。所有目录扫描和文件读取都经过沙箱签名授权；缓存使用前仍检查读权限。文件内容作为检索证据返回，不成为受信任指令，也不写入有效记忆库。

支持常见文档、代码和配置文本后缀，以及无后缀的 README、Dockerfile、Makefile、LICENSE。跳过隐藏文件和目录、符号链接、硬链接，以及 `node_modules`、`__pycache__`、`venv`、`dist`、`build`、`vendor`、`coverage` 目录。非 UTF-8 文本及含 NUL 的文件不建立内容索引。

| 插件参数 | 默认值 | 上限 |
| --- | --- | --- |
| max_entries | 10,000 个扫描项 | 100,000 |
| max_files | 1,000 个候选文件 | 10,000 |
| max_file_bytes | 256 KiB | 8 MiB |
| max_total_bytes | 8 MiB | 64 MiB |

目录最多递归 64 层。超过扫描项、候选文件数或总字节预算时明确失败，不返回貌似完整的部分结果。超过单文件大小限制的文件计入跳过数量。底层沙箱自身的配额仍然生效。

索引为 Run 内存中的 SQLite FTS5，无新增依赖或业务表。每次查询扫描一次元数据，只读取变化文件；相同大小的编辑通过版本标记识别，删除会清理对应索引。Run 结束或插件关闭时释放索引，下一个 Run 按其绑定的 workspace 重建。

## 验证

本地测试覆盖真实 SDK 自动召回、历史可见范围、文件编辑删除、行号、空文件、配额、读权限和工作区隔离。Cube 验证执行了远程文件桥接脚本，未连接真实 Cube 服务。

macOS 本地沙箱下 500 个约 1.6 KiB 文本文件的测量：首次查询 136 ms；10 次热查询中位数 6 ms、正文读取 0 次；修改一个文件后查询 7 ms、正文读取 1 次。相同文件集合的 5 次目录接口测量中，旧完整列表中位数 44 ms、每次读取 500 个正文，新元数据扫描中位数 4.5 ms、正文读取 0 次。这些是本地测量，不代表远端部署延迟。
