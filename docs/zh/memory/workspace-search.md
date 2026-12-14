---
layout: default
title: Workspace 文件与会话历史检索
nav_exclude: true
lang: zh
ref: v2-memory-workspace-search
---

{% include lang_switcher.html %}

# Workspace 文件与会话历史检索

`sage.tool.workspace-memory` 在官方工具集合中扩展 `search_memory`，同时检索长期记忆、当前模型上下文省略的授权会话历史和当前工作区文档。Server 内置工具默认使用该插件，Agent 可以覆盖系统选择。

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

## 调用与返回

`search_memory(query, top_k=5, session_id=None)` 沿用原有参数，`top_k` 限制为 1–100。自动召回生成非空搜索词后调用同一工具，空词跳过。长期记忆与历史保留原 `long_term_results`、`session_results` 及相对排名。`workspace_results` 按 BM25 排序，每个文件保留最佳片段。`results` 交替合并原结果与文档结果，最多返回 `top_k` 条。

文件命中含 `memory_type=workspace`、`path`、`start_line`、`end_line`、`content`、`score` 和 `reason`。行号从 1 开始，包含两端。每段最多 40 行、2,000 字符，可用 `file_read` 继续读取。文件内容仅作证据。

`workspace_scan` 给出已提交的 `indexed_files`、`skipped_files` 和 `status`。建库中为 `building`，完成为 `ready`，超预算为 `over_quota`，存储不可用为 `unavailable`。首次建库期间可搜索已发布的文档，其他记忆来源独立工作。

## 存储与更新

- Run 建立后使用沙箱授权接入索引。查询按需打开只读 SQLite FTS5 连接，完成即关闭。每次检查 LIST、READ 和命中路径的读权限，本地还校验当前文件版本。查询不遍历目录、不读取正文。第三方沙箱需实现 `SandboxIndexAccess`。
- Server 在 `runtime/workspace-memory` 按沙箱租户、实际工作区和索引预算分库。目录含原文片段，须位于 Agent 不可访问的宿主存储。独立 SDK 默认使用宿主临时目录下的私有缓存，建议通过 `SAGE_WORKSPACE_INDEX_ROOT` 指定持久私有目录。内存沙箱随 Run 清理。
- 首次启用、重启和低频核对在后台按版本刷新。文件写入、删除和批量导入发送路径通知，本地原生监听补充 Shell 和外部同步。连续通知按路径合并。旧任务只能发布到对应版本的待办记录。Server 空闲时无常驻索引连接或单工作区任务。本地每 5 分钟核对，Cube 每小时核对，维护批次使用临时只读挂载。
- 默认上限为 100,000 个扫描项、10,000 个候选文件、每文件 256 KiB、合计 64 MiB，对应 `max_entries`、`max_files`、`max_file_bytes`、`max_total_bytes`。单文件可配置至 8 MiB，仍受沙箱上限约束。只索引支持的 UTF-8 文本，跳过隐藏路径、链接、二进制和过大文件。依赖、缓存和构建目录在进入前剪枝。

## 验证

运行 `.venv/bin/python -m scripts.v2.benchmark_workspace_memory` 测量剪枝、建库、暖查询和写入可见延迟。启用 Run 观测后，`framework_phases.memory_recall_query_wall` 记录搜索词生成耗时，`workspace_memory_search_wall` 记录文档索引查询和授权耗时。真实模型网络延迟需从实际部署的 Run 读取。

### 2026-12-13 本地验收

在 macOS 上使用合成数据，按 WithYI 迁移盘点中每个工作区的平均文件数、逻辑总字节数和依赖占比构造基准组。文档为中英文笔记、项目、健康及记忆文本，附件用稀疏文件模拟。放大组用 `--scale 5` 复现。每组执行 200 次 Top-5 查询和 20 次独立写入。

| 指标 | 基准组 | 5 倍组 |
| --- | ---: | ---: |
| 总文件数 / 文档数 | 2,145 / 1,000 | 10,725 / 5,000 |
| 文档正文 | 6.86 MB | 34.58 MB |
| 后台元数据扫描 P50，剪枝前 → 后 | 30.50 → 14.36 ms | 136.69 → 65.16 ms |
| 首次后台建库 | 1.04 s | 5.36 s |
| 暖索引含授权 P50 / P95 | 5.88 / 8.43 ms | 17.10 / 31.51 ms |
| 暖索引最大值 | 10.02 ms | 108.95 ms |
| 写入完成至可见 P95 / 最大值 | 93.19 / 93.87 ms | 93.33 / 93.72 ms |
| 直接生成搜索词 P95 | 0.0016 ms | 0.0021 ms |

两个规模的查询均未增加目录扫描或文档正文读取。写入后每 10 ms 轮询一次，20 次写入各组均只读取 20 份正文，未触发目录扫描。计时从写入接口成功返回开始，不包含上传传输及沙箱写入配额检查。

本地 Server 测试 `tests/app/v2/server/test_workspace_document_recall.py` 在 Run 间批量导入 129 份文档，从会话事件中按工具调用 ID 配对 `search_memory` 及返回值。以下两次自动召回均命中 `projects/book/plan.md` 第 1–2 行，另一租户命中为空。两次均未新增目录扫描或正文读取。

| Run | 生成搜索词 | 索引查询含授权 |
| --- | ---: | ---: |
| `run_20261213T150939975710Z_2bb34f01a872410cb048463e38eed308` | 19.16 ms | 2.72 ms |
| `run_20261213T150940334114Z_786aa80744b941e69da65fe1019dcc2d` | 41.48 ms | 4.57 ms |

Server 使用真实的 LLM 搜索词生成流程和脚本模型响应，测量包括框架和本地记录开销。未调用线上模型。Cube 测试在隔离目录执行文件桥接脚本，未连接远端服务。
