---
layout: default
title: Server HTTP API
nav_order: 2
lang: zh
ref: v2-api-HTTP_API_REFERENCE
parent: API
---

{% include lang_switcher.html %}

# Server HTTP API

本页面向 **`app/v2/server`**，不是旧版服务端。请求结构、响应模型和状态码以运行服务的 `/docs` 或 `/openapi.json` 为准。

## 身份认证

`POST /api/auth/login` 接收 JSON `username`、`password`，返回 `data.access_token` 并设置 `sage_server_v2` cookie。受保护路由由服务端依赖层解析认证身份，管理员路由要求管理员权限。

## A2A 与 API Key

`/api/keys` 管理绑定 Agent 的机器凭据，请妥善保管返回的密钥。入站 `/a2a/v1` 和 Agent Card 路由要求安装 `a2a` extra（已包含在 `server` 中），使用 Bearer API Key，而非用户 JWT。Card 和任务读取要求 `a2a:read`，发送与取消要求 `a2a:invoke`。同一来源服务多个用户，因此 Card 也需要鉴权。出站 peer 通过 `/api/a2a-agents` 管理，出站调用不要求安装入站 SDK extra。

## 对话与回放

`POST /api/agent` 接收 AG-UI `RunAgentInput`，返回 `text/event-stream`。新对话通过 `forwardedProps.agentId` 选择 Agent，首次 Run 会固定该 thread 的 Agent。重连已接受的 Run 时发送 `Last-Event-ID`。回放读取权威 Session 事件，不使用 Redis 保存另一份事件流。

`session_id` 是统一的会话身份：传入时原样使用，省略时由 Sage 生成。`threadId` 是兼容别名，两者同时传入时必须一致。SSE 生命周期帧和结果响应返回最终使用的 `session_id`，后续请求复用该值。归属绑定 tenant、Agent 和 Session；全局 ID 已被其他归属占用时拒绝请求。旧哈希会话通过兼容映射访问，并返回原持久化 ID。

```json
{
  "session_id": "example-thread",
  "threadId": "example-thread",
  "runId": "example-run",
  "state": {},
  "messages": [{"id": "message-1", "role": "user", "content": "Hello"}],
  "tools": [],
  "context": [],
  "forwardedProps": {"agentId": "your-agent-id"}
}
```

按实际情况替换 ID。新的逻辑请求使用新的 Run ID，重连不应创建另一个逻辑任务。

智能体列表页使用 `GET /api/agents/summary` 获取当前用户的摘要；管理员使用 `GET /api/admin/agents` 一次获取全部用户的摘要和归属。摘要包含 `id`、`name`、`description`、`model_id`、`model_name`、`tool_count`、`skill_count`，管理员结果另外包含 `user_id`、`username`。完整配置仍通过智能体详情接口读取。

## 外部运行与工作区

外部接口使用绑定目标的 `Authorization: Bearer <API Key>`，并要求 `SAGE-TENANT-ID` 请求头。读取要求 `a2a:read`，写入与执行要求 `a2a:invoke`，交互回复要求 `a2a:approve`。服务端核对密钥绑定、目标归属与权限；租户、会话或运行 ID 本身不是凭据。

外部运行复用旧哈希会话时，AG-UI 生命周期事件和指定运行的结果会在 `threadId` 中返回请求使用的 ID。`session_id` 字段保留持久化的会话 ID。

`PUT /api/agents/{agent_id}/workspace/files` 导入 `{directory, files}`，文件内容使用 base64；只创建缺失文件，相同内容可重复导入，冲突返回 409。上限为 256 个文件、单文件 4 MiB、总计 16 MiB。删除通过同一路径的 DELETE 操作，受工作区空闲状态与路径检查约束。

`PUT /api/agents/{agent_id}/workspace/file?path=projects/site/uploads/clip.mp4` 导入单个非空原始二进制请求体，最大 64 MiB。相同内容可幂等重试；已有内容不同时返回 409，路径无效或请求体为空时返回 422，超限返回 413。路径相对于租户和 Agent 的工作区，不跟随符号链接。

`GET /api/agents/{agent_id}/workspace/file?path=IDENTITY.md` 使用绑定该 Agent 且具有 `a2a:read` 权限的 Bearer API Key，按调用方后端传入的 `SAGE-TENANT-ID` 读取 Claw 工作区中的单个普通文件。成功时直接返回原文件字节，Markdown 的类型为 `text/plain; charset=utf-8`，缓存策略为 `private, no-store`。凭证缺失或无效返回 401，Agent 或权限不匹配返回 403，文件不存在返回 404，目录、越界路径或符号链接返回 422。

Agent API Key 可选择所绑定 Agent 的任一租户工作区。调用方后端须保管密钥，根据已认证且获授权的用户身份生成 `SAGE-TENANT-ID`，并丢弃客户端传入的同名请求头。重复的租户请求头返回 422。

`GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}/files?exclude=uploads` 可选排除 Run 工作区归档根下的一个条目；更深层的同名条目仍保留。下载和版本查询共用 `SAGE_SERVER_RUN_EXPORT_MAX_BYTES`，取正整数字节数，默认 134217728（128 MiB）。按排除后普通文件的原始字节总和计量，ZIP 压缩率不影响限额。最多 512 个条目，包含根目录和子目录。

超限返回 HTTP 413，响应中 `code` 为 413，`error_detail` 为 `run.export_too_large`（原始字节超限）或 `run.export_too_many_entries`（条目超限）。`data.max_bytes` 和 `data.max_entries` 给出当前上限。

`GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}/files/version?exclude=uploads` 沿用文件下载的Agent Key与租户鉴权，返回 `{code:0,data:{version,files,bytes}}`。`version` 为64位小写SHA-256：按相对路径排序，依次写入路径UTF-8、NUL及文件原始字节的32字节SHA-256摘要，再计算总摘要；时间戳不作为内容身份，空目录不影响版本。单个顶层exclude、符号链接处理、原始字节和条目限制沿用下载规则。worker只哈希，不创建ZIP；Cube在绑定卷内部计算，仅返回元数据。哈希前后均按持久化受理序号核对准确的最新Run，不以墙上时间判断先后；旧Run返回409、并发写入503、超额413、文件缺失404、存储不支持501，不回退下载ZIP。客户端须用相同算法验证下载快照，版本不一致时拒绝缓存派生结果。

`POST /api/agents/{agent_id}/runs?workspace_path=...` 接收 AG-UI 请求，并可用 `runtimeContext` 为本次运行提供上下文，不改写共享配置。运行读取、回复、取消和文件下载都以准确的 `thread_id`、`run_id` 定位，并核对归属；交互回复还需匹配交互 ID 和预期修订号。

`GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}/recover` 使用具有 `a2a:read` 权限的 Agent Key 和原租户订阅已有 Run。`text/event-stream` 响应先补发最近最多 100 条工具事件，再发送当前 Run 状态并持续推送新事件。每条 JSON 数据包含 `agentId`、`threadId`、`runId` 和 `state`，工具事件另含 `toolCallId` 和 `toolName`。重连时将本接口最后收到的 SSE `id` 放入 `Last-Event-ID` 请求头即可续传。续传跳过已被恢复的历史暂停。Run 进入 `completed`、`failed`、`cancelled` 或 `suspended`（等待恢复）时，流发送对应状态后关闭。订阅只读取已记录的事件。

文件下载读取运行绑定的工作目录快照，适用上述导出限制。旧运行目录已被同会话的新运行替代时返回 409，打包期间文件变化可能返回 503。调用方应核对产物与运行身份；Sage 不解释下游业务清单或执行客户项目构建。

`GET /api/agents/{agent_id}/sessions/{session_id}/missing-history-images` 返回已授权 Session 中旧版 WishSeen 用户图片缺失的媒体 ID，结果去重，扫描截止首次读取的会话序号上限。仅识别数字租户及 `wishseen_w_<32 位小写十六进制>` 会话。Run 的 `workspace_path=projects/w_<id>` 匹配时，从 `user-uploads/feedback` 中读取已有文件，仅在最终模型请求里替换对应签名图片 URL；缺失文件替换为文本提示。不下载签名 URL、不跟随符号链接，也不改写规范历史或摘要检查点。

## 按 Agent 配置 Claw 与工作区权限

以下配置片段可合并到 Agent 创建、更新请求或 Package 的 `manifest.agents.<id>` 中。更新时请保留原有名称、指令、模型等字段。

```json
{
  "sandbox": {
    "claw_mode": false,
    "read_dirs": ["attachments", "deliveries"],
    "write_dirs": ["deliveries"]
  },
  "memory": {"auto_write": true, "recall": true, "scope": "agent"},
  "tools": ["file_read", "file_write", "search_memory"]
}
```

- `claw_mode` 默认为 `true`，沿用服务器的初始化器。设为 `false` 后，新 Run 跳过初始化和身份文档注入，保留已有文件。调用方仍可通过 `runtimeContext` 传入人设。历史对话和已写入的长期记忆不会被清除。
- 两个目录列表分别限制官方工具的读取和写入，按租户与 Agent 工作区根目录下的相对目录匹配，包含子目录。禁止绝对路径、空路径和点路径段。创建时未配置或显式传 `null` 表示该方向沿用宿主权限，`[]` 表示全部拒绝。更新 Agent 时省略的 sandbox 字段保持原值。追加已有文件需要读写权限。
- 搜索范围由 `search_memory` 插件独立决定。工作区搜索插件仍可召回目录列表以外的文档片段，包括历史身份文件。关闭 Claw 不影响搜索，也不禁止显式文件操作。配置任一目录列表时禁用 Shell 进程。
- 目录限制不改变宿主管理 API 和第三方工具的授权。请仅为访客配置受信任的工具。示例中的附件可由后端上传到 `attachments/`，交付文件写到 `deliveries/`，若传入 `workspace_path`，白名单路径仍从工作区根目录算起。

## 按 Run 选择执行配置

使用所有者的登录凭证调用 `GET /api/agents/{agent_id}`，读取 `data.run_profiles` 和 `data.run_profile_versions`。从 `GET /api/keys` 找到绑定该 Agent 的 `key_id`，替换示例中的 `akey_EXAMPLE`。空名单表示不授权任何 Key。密钥明文只用于外部请求的 Authorization 头。

`PUT /api/agents/{agent_id}/run-profiles` 整体替换配置，不改 Agent 的其他字段。首次配置可提交以下请求体。

```json
{
  "expected_versions": {},
  "run_profiles": {
    "standard": {"mode": "simple", "background_delegation": false, "allowed_key_ids": ["akey_EXAMPLE"]},
    "async": {"mode": "fibre", "background_delegation": true, "allowed_key_ids": ["akey_EXAMPLE"]}
  }
}
```

更新时将当前完整的 `run_profile_versions` 作为 `expected_versions` 传入，防止覆盖他人修改。省略该字段时以本次提交为准。版本是配置内容的 SHA-256 摘要，包含授权名单和启用状态。设 `enabled: false` 禁用，删除对应条目下线。Agent 创建和完整更新也支持 `run_profiles`，省略时保留已有配置。

最多 64 个配置，名称区分大小写，以英文字母开头，后续可含英文字母、数字、下划线和短横线，总长 1–64。仅支持 ReAct 循环入口。执行项限 `mode`（`simple` 或 `fibre`）和 `background_delegation`（默认关闭，仅 Fibre 可开启）。其余能力沿用原 Package 和权限上限。

调用方服务端选择顶层 `agentProfile`，不得信任客户端直接传入的配置名。未授权升级或状态未知时显式使用 `standard`。省略字段沿用 Agent 默认配置。切换时保留同一 Agent、租户和 threadId，每次新请求生成新 runId。

```bash
curl -N "$SAGE_URL/api/agents/$AGENT_ID/runs" \
  -H "Authorization: Bearer $SAGE_KEY" -H "SAGE-TENANT-ID: $TENANT_ID" \
  -H "Content-Type: application/json" \
  -d '{"threadId":"existing-thread","runId":"new-run","agentProfile":"async","messages":[{"id":"msg-1","role":"user","content":"分析两份报表，完成后告诉我。"}]}'
curl "$SAGE_URL/api/agents/$AGENT_ID/runs/existing-thread/new-run" \
  -H "Authorization: Bearer $SAGE_KEY" -H "SAGE-TENANT-ID: $TENANT_ID"
```

查询结果的 `data.effectiveProfile` 包含 `name`、`version`、`mode` 和 `background_delegation`。默认配置的前两项为 null，旧版未记录配置的 Run 可能返回 null。使用原 Key、同一请求和 runId 重连会复用原执行，配置变更只影响新请求。原会话的历史、记忆、文件与订阅连续，后台汇报通过下节的消息流接收。

| HTTP | error_detail | 处理方法 |
|---|---|---|
| 404 | agent_profile_not_found | 核对配置名和 Agent |
| 403 | agent_profile_forbidden | 检查 Key 授权，重试使用原 Key |
| 409 | agent_profile_disabled | 配置已禁用 |
| 409 | agent_profile_conflict | 同一 runId 显式切换了配置 |
| 409 | agent_profile_version_conflict | 重新读取配置版本后编辑 |
| 422 | agent_profile_incompatible | 检查入口、模式及后台开关 |
| 422 | agent_profile_invalid | 移除执行覆盖和嵌套选择字段，只在顶层传名称 |

## 让新消息打断当前 Run

向 `POST /api/agents/{agent_id}/runs` 发送新消息时，可在顶层传布尔值 `interruptExisting`（也接受 `interrupt_existing`，二选一）。默认关闭。Python SDK 可调用 `await agent.start_run(command, context, interrupt_existing=True)`。无需先查询当前 Run ID。

```json
{"threadId":"existing-thread","runId":"question-2","interruptExisting":true,"messages":[{"id":"msg-2","role":"user","content":"17 加 26，只回复数字。"}]}
```

同一串行会话内，Sage 校验请求和幂等键后，一次提交旧 Run 的取消和新 Run 的接纳。没有活跃 Run 时正常创建。每条新消息使用新 `runId`，重连使用原请求和原 `runId`，不会打断后续对话。已发出的外部操作可能仍然生效，打断不能撤销它们。

如果打断了 Fibre 汇报，已完成的子任务结果仍待交付。会话空闲后主 Agent 按原授权重新汇报，不重新执行子任务。继续订阅同一个 `messages/stream`，通过 `origin_run_id` 关联原请求，通过 `event_id` 去重。显式取消汇报或停止子任务不会触发这种补发。

## 跨 Run 订阅会话消息

使用具有 `a2a:read` 权限的 Agent API Key、唯一的 `SAGE-TENANT-ID` 和现有会话的 `threadId`。原 Run 的 SSE 仍按原协议结束。下面的订阅在 Run 暂停和结束后保持连接，接收同一会话的后续主 Agent 回复。Fibre 会等串行会话可写后创建汇报 Run。等待审批期间订阅不会自动批准或恢复任务。

```bash
curl -N "$SAGE_URL/api/agents/$AGENT_ID/sessions/$SESSION_ID/messages/stream?after_sequence=0" \
  -H "Authorization: Bearer $SAGE_KEY" -H "SAGE-TENANT-ID: $TENANT_ID"
```

```text
id: 72
data: {"type":"message.completed","event_id":"evt_72","session_id":"work","session_sequence":72,"run_id":"r_report","native_run_id":"r_report","origin_run_id":"request_1","background_delivery":true,"message_id":"item_42","role":"assistant","content":[{"type":"text","text":"44 / 47","mime_type":"text/plain"}],"created_at":"2026-12-25T10:42:13+00:00"}
```

- `GET /api/agents/{agent_id}/sessions/{session_id}/messages/stream` 默认从连接建立时的会话末尾开始。第一次接入可用 `after_sequence=0` 补齐历史，避免先前已完成的汇报丢失。指定 `follow=false` 只回放到连接时的快照。
- `GET /api/agents/{agent_id}/sessions/{session_id}/messages?after_sequence=0&limit=64` 返回 `data.messages`、`next_sequence`、`last_sequence`、`has_more`、`waiting`。每页最多扫描 200 个事件，隐藏事件也占用序号。空页仍需按 `has_more` 翻页。若 `waiting=true`，汇报尚未确认可发布，稍后从 `next_sequence` 重试或切换到 SSE。
- `GET /api/agents/{agent_id}/sessions/messages/stream?session_id=a&session_id=b&after_sequence=0&after_sequence=0` 在一个连接订阅同一 Agent 和租户的 1 到 32 个不同会话。位置参数可全部省略，或每个会话给一个。各会话内有序，跨会话无全局顺序。重连保持会话列表和顺序，原样传回批量游标。任一会话无权读取时整批拒绝。

只消费 `message.completed`。正文支持公开的 text、image、audio、file、resource_ref 块，附件保留 URI 引用。子任务、工具、思考、诊断和未提交输出均不发布。普通回复的 `run_id` 优先使用调用方的 Run ID。后台汇报使用新的原生 ID，并在可用时用 `origin_run_id` 标明原请求。按 `event_id` 做持久化去重，按 `message_id` 与现有 AG-UI 的 `messageId` 合并。

空闲时每 15 秒发送心跳注释。`stream.ready` 和 `stream.cursor` 只更新位置。按顺序处理并持久化成功后保存 SSE 的 `id`，重连时放入 `Last-Event-ID`，优先于 URL 的起点。单会话游标是已处理的会话序号，补拉从下一条开始。连接中断时退避重连，允许重复投递。`stream.error` 不带游标，鉴权失败应先修复权限。消息恢复依赖原会话日志仍可用。

## 指导与 Skills 同步

`PUT /api/agents/{agent_id}/guidance` 的 ZIP 上传模式使用 multipart `prompt` 与 `files`，接受 1–32 个完整 Skill ZIP，逐项校验并返回结果。该上传分支不要求用户身份，因此只能暴露给受信任的调用方；不要将它与受 Bearer Key 保护的外部 Run 接口混淆。

`sync_bound=true` 用于同步既有绑定，要求已登录的配置所有者，不能同时传入 prompt 或 ZIP。同步保留模型、工具与执行策略；配置与资源实际生效方式以对应 HTTP schema 和宿主实现为准。

[机器凭据校验](../../../app/v2/server/identity/external.py) · [运行与工作区路由](../../../app/v2/server/routers/conversations.py) · [同步路由](../../../app/v2/server/routers/agents.py)

## 路由清单

以下清单对应当前注册的路由源码。Jaeger 路由按宿主配置启用，入站 A2A 路由取决于 SDK extra。完整 schema 请使用 OpenAPI，此清单不替代客户端 SDK。

| Method | Path | Router |
| --- | --- | --- |
| `GET` | `/.well-known/agent-card.json` | `a2a` |
| `POST` | `/a2a/v1` | `a2a` |
| `GET` | `/a2a/v1/card` | `a2a` |
| `GET` | `/api/a2a-agents` | `a2a_agents` |
| `POST` | `/api/a2a-agents` | `a2a_agents` |
| `DELETE` | `/api/a2a-agents/{name}` | `a2a_agents` |
| `PUT` | `/api/a2a-agents/{name}` | `a2a_agents` |
| `POST` | `/api/a2a-agents/{name}/refresh` | `a2a_agents` |
| `GET` | `/api/admin/a2a-agents` | `admin` |
| `GET` | `/api/admin/agents` | `admin` |
| `GET` | `/api/admin/mcp` | `admin` |
| `GET` | `/api/admin/models` | `admin` |
| `GET` | `/api/admin/runtime/concurrency` | `admin` |
| `PUT` | `/api/admin/runtime/concurrency` | `admin` |
| `GET` | `/api/admin/skills` | `admin` |
| `GET` | `/api/admin/threads` | `admin` |
| `GET` | `/api/admin/threads/{thread_id}` | `admin` |
| `GET` | `/api/admin/threads/{thread_id}/events` | `admin` |
| `GET` | `/api/admin/users` | `admin` |
| `GET` | `/api/agents` | `agents` |
| `POST` | `/api/agents` | `agents` |
| `GET` | `/api/agents/editor-resources` | `agents` |
| `GET` | `/api/agents/summary` | `agents` |
| `DELETE` | `/api/agents/{agent_id}` | `agents` |
| `GET` | `/api/agents/{agent_id}` | `agents` |
| `PUT` | `/api/agents/{agent_id}` | `agents` |
| `PUT` | `/api/agents/{agent_id}/guidance` | `agents` |
| `PUT` | `/api/agents/{agent_id}/run-profiles` | `agents` |
| `GET` | `/api/agents/{agent_id}/skills` | `agents` |
| `PUT` | `/api/agents/{agent_id}/skills` | `agents` |
| `PUT` | `/api/agents/{agent_id}/skills/{skill_id}/version` | `agents` |
| `GET` | `/api/plugins` | `agents` |
| `GET` | `/api/plugins/server` | `agents` |
| `PUT` | `/api/plugins/server` | `agents` |
| `GET` | `/api/tools` | `agents` |
| `GET` | `/api/tools/options` | `agents` |
| `GET` | `/api/keys` | `api_keys` |
| `POST` | `/api/keys` | `api_keys` |
| `DELETE` | `/api/keys/{key_id}` | `api_keys` |
| `GET` | `/api/auth/execution-policy` | `auth` |
| `PUT` | `/api/auth/execution-policy` | `auth` |
| `POST` | `/api/auth/login` | `auth` |
| `POST` | `/api/auth/logout` | `auth` |
| `POST` | `/api/auth/register` | `auth` |
| `GET` | `/api/auth/session` | `auth` |
| `POST` | `/api/agent` | `conversations` |
| `POST` | `/api/agent-package` | `conversations` |
| `POST` | `/api/agents/{agent_id}/runs` | `conversations` |
| `GET` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}` | `conversations` |
| `POST` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/cancel` | `conversations` |
| `GET` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/files` | `conversations` |
| `GET` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/files/version` | `conversations` |
| `GET` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/metrics` | `conversations` |
| `GET` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/recover` | `conversations` |
| `POST` | `/api/agents/{agent_id}/runs/{thread_id}/{run_id}/reply` | `conversations` |
| `GET` | `/api/agents/{agent_id}/sessions/messages/stream` | `conversations` |
| `GET` | `/api/agents/{agent_id}/sessions/{session_id}/messages` | `conversations` |
| `GET` | `/api/agents/{agent_id}/sessions/{session_id}/messages/stream` | `conversations` |
| `DELETE` | `/api/agents/{agent_id}/sessions/{session_id}` | `conversations` |
| `GET` | `/api/agents/{agent_id}/sessions/{session_id}/missing-history-images` | `conversations` |
| `DELETE` | `/api/agents/{agent_id}/tenant-data` | `conversations` |
| `GET` | `/api/agents/{agent_id}/workspace/file` | `conversations` |
| `PUT` | `/api/agents/{agent_id}/workspace/file` | `conversations` |
| `DELETE` | `/api/agents/{agent_id}/workspace/files` | `conversations` |
| `GET` | `/api/agents/{agent_id}/workspace/files` | `conversations` |
| `PUT` | `/api/agents/{agent_id}/workspace/files` | `conversations` |
| `POST` | `/api/agents/{agent_id}/workspace/files/stat` | `conversations` |
| `GET` | `/api/agents/{agent_id}/workspace/user-preferences` | `conversations` |
| `PUT` | `/api/agents/{agent_id}/workspace/user-preferences` | `conversations` |
| `GET` | `/api/approvals` | `conversations` |
| `POST` | `/api/approvals/{run_id}/decisions` | `conversations` |
| `GET` | `/api/tasks` | `conversations` |
| `GET` | `/api/tasks/{task_id}` | `conversations` |
| `GET` | `/api/tasks/{task_id}/artifacts/{artifact_id}` | `conversations` |
| `GET` | `/api/tasks/{task_id}/events` | `conversations` |
| `POST` | `/api/tasks/{task_id}/instructions` | `conversations` |
| `POST` | `/api/tasks/{task_id}/reply` | `conversations` |
| `POST` | `/api/tasks/{task_id}/stop` | `conversations` |
| `GET` | `/api/threads` | `conversations` |
| `DELETE` | `/api/threads/{thread_id}` | `conversations` |
| `GET` | `/api/threads/{thread_id}` | `conversations` |
| `POST` | `/api/threads/{thread_id}/cancel` | `conversations` |
| `GET` | `/api/threads/{thread_id}/download` | `conversations` |
| `GET` | `/api/threads/{thread_id}/events` | `conversations` |
| `GET` | `/api/threads/{thread_id}/package` | `conversations` |
| `GET` | `/api/threads/{thread_id}/result` | `conversations` |
| `POST` | `/api/threads/{thread_id}/resume` | `conversations` |
| `GET` | `/api/threads/{thread_id}/runs/{run_id}/timing` | `conversations` |
| `POST` | `/api/threads/{thread_id}/steer` | `conversations` |
| `GET` | `/api/workspace/download` | `files` |
| `DELETE` | `/api/workspace/files` | `files` |
| `GET` | `/api/workspace/files` | `files` |
| `GET` | `/active` | `health` |
| `GET` | `/health` | `health` |
| `GET` | `/api/im/connections` | `im` |
| `POST` | `/api/im/connections` | `im` |
| `DELETE` | `/api/im/connections/{cid}` | `im` |
| `GET` | `/api/im/connections/{cid}` | `im` |
| `PATCH` | `/api/im/connections/{cid}` | `im` |
| `GET` | `/api/im/connections/{cid}/deliveries` | `im` |
| `POST` | `/api/im/connections/{cid}/pairings` | `im` |
| `GET` | `/api/im/connections/{cid}/status` | `im` |
| `POST` | `/api/im/connections/{cid}/test` | `im` |
| `DELETE` | `/api/im/deliveries/{delivery_id}` | `im` |
| `POST` | `/api/im/deliveries/{delivery_id}/retries` | `im` |
| `GET` | `/api/im/plugins` | `im` |
| `GET` | `/api/mcp` | `mcp` |
| `POST` | `/api/mcp` | `mcp` |
| `DELETE` | `/api/mcp/{name}` | `mcp` |
| `PUT` | `/api/mcp/{name}` | `mcp` |
| `POST` | `/api/mcp/{name}/refresh` | `mcp` |
| `GET` | `/api/models` | `models` |
| `POST` | `/api/models` | `models` |
| `POST` | `/api/models/probe` | `models` |
| `DELETE` | `/api/models/{model_id}` | `models` |
| `GET` | `/api/models/{model_id}` | `models` |
| `GET` | `/api/observability/console` | `observability` |
| `GET` | `/api/observability/jaeger` | `observability` |
| `GET` | `/api/observability/jaeger/auth` | `observability` |
| `GET` | `/api/observability/jaeger/login` | `observability` |
| `GET/POST/PUT/PATCH/DELETE/OPTIONS/HEAD` | `/api/observability/jaeger/{full_path:path}` | `observability` |
| `GET` | `/api/observability/performance` | `observability` |
| `GET` | `/api/observability/services` | `observability` |
| `GET` | `/api/observability/trace-spans` | `observability` |
| `GET` | `/api/observability/trace-spans/{span_id}` | `observability` |
| `GET` | `/api/observability/traces/summary` | `observability` |
| `GET` | `/api/observability/traces/{trace_id}/spans` | `observability` |
| `GET` | `/api/agent-packages` | `packages` |
| `POST` | `/api/agent-packages` | `packages` |
| `GET` | `/api/agent-packages/capacity` | `packages` |
| `GET` | `/api/agent-packages/resources` | `packages` |
| `GET` | `/api/agent-packages/runs` | `packages` |
| `POST` | `/api/agent-packages/runs` | `packages` |
| `GET` | `/api/agent-packages/runs/{operation}` | `packages` |
| `POST` | `/api/agent-packages/runs/{operation}/control` | `packages` |
| `GET` | `/api/agent-packages/runs/{operation}/events` | `packages` |
| `GET` | `/api/agent-packages/schema` | `packages` |
| `GET` | `/api/agent-packages/template` | `packages` |
| `POST` | `/api/agent-packages/validate` | `packages` |
| `GET` | `/api/agent-packages/{ref}` | `packages` |
| `POST` | `/api/agent-packages/{ref}/activate` | `packages` |
| `POST` | `/api/agent-packages/{ref}/fork` | `packages` |
| `GET` | `/api/agents/{agent_id}/rsi/runs` | `rsi` |
| `POST` | `/api/agents/{agent_id}/rsi/runs` | `rsi` |
| `GET` | `/api/agents/{agent_id}/rsi/runs/{run_id}` | `rsi` |
| `POST` | `/api/agents/{agent_id}/rsi/runs/{run_id}/cancel` | `rsi` |
| `POST` | `/api/agents/{agent_id}/rsi/runs/{run_id}/resume` | `rsi` |
| `GET` | `/api/agents/{agent_id}/rsi/runs/{run_id}/versions/{version_id}` | `rsi` |
| `POST` | `/api/agents/{agent_id}/rsi/runs/{run_id}/versions/{version_id}/apply` | `rsi` |
| `POST` | `/api/skill-import-previews` | `skills` |
| `POST` | `/api/skill-imports` | `skills` |
| `GET` | `/api/skills` | `skills` |
| `POST` | `/api/skills` | `skills` |
| `POST` | `/api/skills/upload` | `skills` |
| `DELETE` | `/api/skills/{skill_id}` | `skills` |
| `GET` | `/api/skills/{skill_id}` | `skills` |
| `PUT` | `/api/skills/{skill_id}` | `skills` |
| `GET` | `/api/skills/{skill_id}/diff` | `skills` |
| `GET` | `/api/skills/{skill_id}/files` | `skills` |
| `GET` | `/api/skills/{skill_id}/files/{path:path}` | `skills` |
| `POST` | `/api/skills/{skill_id}/rollback` | `skills` |
| `GET` | `/api/skills/{skill_id}/versions` | `skills` |
| `GET` | `/api/skills/{skill_id}/versions/{version_id}` | `skills` |
| `PUT` | `/api/workspace/skills/{name}` | `skills` |

宿主基础设施还提供 `GET /livez`、`GET /readyz` 和 `GET /metrics`，这些不展示在 OpenAPI 中。就绪检查会探测宿主数据库和应用状态。

`/livez` 只确认进程可响应。`/readyz` 在调度器不可用或数据库检查失败时返回 503。
查看响应中的 `scheduler.state`，`retrying` 表示正在重试，`failed` 表示领取遇到需要人工处理的错误。
`claim_reason`、`claim_attempt` 和 `retry_delay_seconds` 说明当前领取故障和退避时间。退避从 0.1 秒开始，每次翻倍，上限 5 秒。
`renew_retrying` 和 `recovery_retrying` 分别标识租约续期和后台核对异常。
Redis 领取异常后会在重试时写入一个 10 秒过期的探测键。恢复后检查 `scheduler.claim.recovered` 日志、`scheduler_claim_recoveries` 指标和就绪状态。
`/metrics` 的 `scheduler_state` 使用 `state` 标签，指标名称带服务命名空间前缀。
若外部工具已开始执行但结果未知，请核对外部结果后再恢复挂起的 Run，避免重复调用。

成功与失败的 JSON 都包含 `request_id`，服务端同时返回 `X-Request-ID`。流式响应使用 AG-UI 事件格式。

[路由源码](https://github.com/ZHangZHengEric/Sage/blob/main/app/v2/server/routers/) · [服务端启动](../applications/WEB.md)

### 工具目录详情

`GET /api/tools` 每项除了 `name`、`category`、`source`、`default` 和 `approval_key`，还返回 `description`、`input_schema`、`side_effect_level`、`requires_approval`。这些字段直接来自当前可发现的 `ToolDefinition`，用于只读目录和详情；读取目录不会执行工具。`default` 表示新智能体初始工具集，批准声明也不替代智能体当前的授权和执行策略。
