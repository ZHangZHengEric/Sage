# Sage Server

可选启用单 Server 的 [Cube 外置工作区与执行](../../../docs/zh/architecture/sagents-v2-cube-workspace.md)；默认仍使用本地沙箱。

[code reading guide](../../../docs/en/architecture/code-reading-guide.md) · [中文阅读指南](../../../docs/zh/architecture/code-reading-guide.md)


多用户 AG-UI 服务。后端代码在 `app/v2/server/`，前端在 `web/`。

```text
routers/        对外 HTTP 路由、鉴权依赖、请求响应模型
config/         服务配置与运行 manifest
identity/       用户和 API Key、认证与仓储
catalog/        Agent、模型、MCP 和 A2A 目录
skills/         Skill 目录、文件与运行时加载
conversations/  会话、Run、AG-UI 与 A2A 协议
packages/       托管 Agent 包、版本和运行管理
runtime/        执行编排、模型池及外部工具集成
admin/          管理服务
database/       数据库连接、共享 Base 和建表注册
storage/        工作区路径
observability/  请求上下文、日志和指标
bootstrap.py    进程资源和服务装配
main.py         应用启动入口
web/            前端
```

业务代码按能力放入对应目录，记录、规则、服务和仓储就近组织；共享的数据库连接和运行时能力分别放在 `database/`、`runtime/`。对外接口统一放在 `routers/`，配置放在 `config/`。HTTP 接口注入所属业务服务，由服务访问仓储；简单列表从服务读取目录，不暴露仓储给路由。AG-UI 与 A2A 协议实现在 `conversations/agui/`、`conversations/a2a/`，共用 `conversations/admission.py` 受理 Run。Agent 独立保存在 `agents` 表，以服务端生成的 `agent_<UUID>` 为全局主键，`owner_user_id` 限定归属。`catalogs.default_agent_id` 保存默认 Agent 引用；模型、MCP、A2A peer 仍按目录分列保存。Agent 新建接口不接受 `id`，修改使用路径中的 ID，外部调用按 Agent 主键查找归属。

会话列表 `GET /api/threads` 与管理员列表返回 `{items, next_cursor}`，支持游标、搜索与 Agent 筛选，Web 按页加载；历史深链接通过单条元数据接口解析身份。接口参数与返回结构见 [Server HTTP API](../../../docs/zh/api/HTTP_API_REFERENCE.md)。

生产启动选择 MySQL（`SAGE_SERVER_MYSQL_URL`）或 PostgreSQL（`SAGE_SERVER_POSTGRES_URL`），只设置其中一个。Python 安装 PostgreSQL 支持使用 `pip install '.[server,postgres]'`，v2 镜像已包含驱动。PostgreSQL 覆盖宿主用户、catalog、会话列表索引和 SDK 会话存储；未配置 Redis 时选择 `sage.session.postgres`，配置 Redis 时选择 `sage.session.redis-postgres`，支持与 Redis/MySQL 相同的归档、跨实例订阅和分布式执行。AG-UI 回放读取 Sage Session 的 canonical RuntimeEvent；模型流式 delta 是进程内预览，断线重连通过预览序号续接，进程重启后以持久事件恢复。

单进程并发可用 `SAGE_SERVER_MAX_CONCURRENT_RUNS`（默认 8）、`SAGE_SERVER_MAX_CONCURRENT_RUNS_PER_USER`（默认 2）和 `SAGE_SERVER_MAX_PENDING_RUNS`（默认 1024）配置。参数必须为正数，分别约束总执行、每用户执行及等待队列，见[单机并发说明](../../../docs/zh/architecture/sagents-v2-single-host-concurrency.md)。

Run 装配使用独立的 runtime/models 快照，不再修改进程 App 的默认配置；相同 revision 合并构建，不同配置可并行构建。租户工作区在 Run 受理时冻结到标准 execution snapshot；工作区删除、导入与受理按 `(tenant_id, agent_id)` 互斥。空闲 Agent revision 可释放资源，已有句柄和暂停 Run 通过原始归档恢复，不切换到最新版本。

MySQL 冷加载只解析、安装目标 Session，保留其他运行中的内存对象。已建立 owner 的历史分页直接查询既有事件表，在同一只读事务内核对身份、序号 head 与页面；最新启动命令也只返回一个 Run 的配置。旧 owner 缺失的数据沿用完整身份推导。SQL 和 Redis 后端的 Session 内存缓存默认以每进程 256 个会话、估算 1 GiB 和空闲 300 秒为回收阈值，在操作结束和空闲计时器触发时回收；插件配置 `max_cached_sessions`、`max_cached_bytes`、`cache_idle_seconds` 可调整。活动 Run、操作、订阅及未释放的 compute 受保护，必要时可超过缓存目标；这些值不是进程内存硬限制。回收只释放内存，保留业务、附件和派生数据。Redis 模式从权威热状态读取历史，不读取可能滞后的 MySQL 归档。

MySQL 和 PostgreSQL 的独立 SessionStore 使用单 worker（`multi_process_writes: False`），订阅者留在进程内，Scheduler 与 JobRuntime 是内存实现。Session CAS 拒绝过期提交；数据库持久化本身不提供横向扩容。Redis/MySQL 和 Redis/PostgreSQL 的分布式执行需显式配置对应调度器。manifest 的 `required_guarantees` 在装配阶段校验 SessionStore 的事务性、持久性与 actor 授权能力。

```bash
# 后端依赖（仓库根目录，Python 3.12+ 环境）
python -m pip install -e '.[server]'

python -m app.v2.server --data-root /tmp/sage-server-v2
```

Docker 部署可使用仓库中的 `deploy/compose_v2.sh`，仅启动 v2 后端和 Web，连接外部 MySQL 或 PostgreSQL；配置与命令见 [部署指南](../../../deploy/README.md)。

Web 开发时可单独启动：在 `app/v2/server/web` 执行 `npm install && npm run dev`，Vite 将 API 请求代理到后端 `8090` 端口。执行 `npm run build` 后再启动后端，后端会托管 `web/dist`，可直接访问 `http://localhost:8090` 或 `/studio`。也可使用独立静态文件服务部署，并代理 API 请求到后端。

启动按当前 ORM 元数据创建缺失表，不执行历史表结构升级或 Agent 数据回填。Agent 配置统一通过 `agents.package_ref` 读取标准包。Skill 描述列使用 `LONGTEXT`，列表描述不截断，加载内容受 Skill 文件大小限制。

环境变量模板统一维护在根目录 [`.env.example`](../../../.env.example)。源码启动前执行 `cp .env.example app/v2/server/.env` 并填写配置，进程环境变量优先。启动必须设置自己的 `SAGE_SERVER_JWT_SECRET`（至少 32 字节，模板占位值会被拒绝）。初次启动还需设置 `SAGE_SERVER_ADMIN_PASSWORD`；已有管理员时可省略，不再提供默认密码。Cookie 默认仅用于 HTTPS；本地使用 `http://127.0.0.1:8090` 时，显式设置 `SAGE_SERVER_COOKIE_SECURE=false`。OpenAPI 在 `/docs`。

身份模块的职责、SSO 扩展边界与启动迁移见 [`identity/README.md`](identity/README.md)。网页使用 HttpOnly Cookie，写请求携带 `X-CSRF-Token`；登录响应继续提供 Bearer JWT 供 API 客户端使用。退出登录会撤销对应服务端会话。升级前签发的 JWT 需要重新登录，原 API Key 不受影响。

成功/失败 JSON 都带 `request_id`，并回写 `X-Request-ID`。可传入该请求头以透传。

## 数据

| 数据 | 生产 | 测试 |
|---|---|---|
| 用户 / catalog / 会话列表索引 | MySQL / PostgreSQL `users` / `catalogs` / `threads` | Memory mock |
| Sage Session | `sage.session.mysql` / `sage.session.postgres`（无表前缀） | filesystem（`data_root/runtime/sessions`） |
| AG-UI 回放 | Sage Session `run_events` | Sage Session `run_events` |
| 长期记忆 / 会话检索索引 | 本地 SQLite FTS5 | SQLite 集成测试 |
| 工作区 | `{data_root}/tenants/{user_id}/{agent_id}/workspace/` | 同左 |
| Skill catalog | MySQL / PostgreSQL `skills` / `skill_versions` / `agent_skill_selections`；artifact 相对路径 `{data_root}/skills/...` | Memory mock + 同左磁盘 |
| Agent / MCP / A2A peer | `agents.package_ref` 引用 `managed_agent_records` 中的标准包；`catalogs` 保存模型、MCP 和 A2A peer | 同左 |
| A2A API Key | MySQL / PostgreSQL `api_keys`（只存哈希） | Memory mock |

MySQL SessionStore 默认最多 16 个连接，同时最多 15 个读取，为写入保留容量；最多排队 64 个连接请求，获取连接最长等待 10 秒。插件参数 `max_connections`（至少 2）、`max_pending_connections` 和 `connection_acquire_timeout_seconds` 可调整这些资源预算，Redis/MySQL 的归档连接同样生效。队列已满或获取超时返回可重试的 `session_store.mysql_busy`，不对已获取连接的业务事务设置执行超时；取消请求会等待连接清理完成后再释放容量。

A2A 任务列表与审批列表通过 `AuthorizedSessionAccess.read_session_views()` 批量读取现有 Session 状态，每批最多 200 个 Session / Run ID，并逐会话验证持久化 owner。审批读取只投影 Run、启动命令、挂起和交互；A2A 列表按所选 Run 批量读取规范事件，保留详情接口相同的 Task 内容，不安装完整执行聚合，也不新增业务表。MySQL 的投影和事件共享一致性快照；Redis 以未归档状态和删除标记为准，冷数据才读取 MySQL 归档。

启动恢复按 operation 游标直接查询未归档且已接受的包任务，恢复过程中新增终态不会使后续任务被分页跳过。Redis 快照分片、增量、归档附件与归档 revision 使用有界批量读取，归档写入和最终 revision 校验仍按会话执行。

对话：首次 run 把 `agent_id` 钉在会话上（之后忽略下拉/`forwardedProps`）；读 catalog Agent → Official 文件/沙箱工具 + MCP + A2A peer + skill 组成 Composite，通过 Package Builder 的统一 `build(package, runtime=...)` 装配，并借用进程 Application 的共享服务；循环走统一 `create_loop(...)`。进程 Application 只 build 一次。

`/health` 返回就绪状态与 `trace_enabled`；配置 `SAGE_SERVER_JAEGER_URL` 时管理页显示 Jaeger 入口。Server V2 与 sagents/v2 运行时直接通过 `StructuredLogger` 调用统一日志接口；Uvicorn 和第三方标准日志经适配器转换成 `sage.log/v1` 记录。所有记录由同一 LogSink 写入 stdout；默认不写文件，显式配置非空的 `SAGE_SERVER_LOG_DIRECTORY` 才额外写入轮转文件。`SAGE_SERVER_LOG_LEVEL` 控制最低级别，`SAGE_SERVER_LOG_FORMAT` 控制两处输出的 `json` 或 `text` 格式。stdout 也可由容器日志驱动或 Alloy/Loki 持久化，不写审计业务表。

DEBUG 模式下，HTTP/OpenAI/MCP/A2A 客户端仅保留 WARNING 及以上日志，MySQL/Redis 客户端仅保留 INFO 及以上日志。状态提交、入口准备、Agent 准备和会话归档的成功 DEBUG 计时仅在耗时达到 100ms 时输出；失败、异常和缺少耗时的记录继续保留。该过滤同时用于 stdout、轮转文件和现有诊断日志，模型/工具/Run 生命周期及首段正文计时完整保留，不改变对话执行与会话持久化。

模型客户端池使用 `SAGE_SERVER_MAX_MODEL_CLIENTS`（默认 64）限制容量。同一用户的相同配置跨 Run 复用连接，凭据变化使用新客户端；池满且所有客户端占用时返回可重试的限流错误。详见[模型池与增量持久化](../../../docs/zh/architecture/sagents-v2-model-pool-and-persistence.md)。

## 长期记忆与会话检索索引

Server V2 使用本地 SQLite，沿用 `runtime/memory/memory.sqlite3` 和 `runtime/session-memory/session-memory.sqlite3`。长期记忆按原作用域隔离，模型仍生成默认检索词。会话检索在排序和取 Top-K 前应用请求的历史记录范围。两类记忆沿用原分词、FTS5 BM25 和归一化分数，记录与索引在同一事务增量更新。会话列表和原始 RuntimeEvent 继续使用现有数据库。

`sage.tool.workspace-memory` 复用原长期记忆与 Session 历史查询，只追加工作区文件结果。原记忆文件、作用域和写入流程不变，无需迁移已有 SQLite 数据。Server 内置工具默认选择本插件；系统插件页可切换为 `sage.tool.official`，Agent 可单独覆盖或恢复系统默认。系统选择保存后重启生效，Agent 选择用于后续新 Run，显式选择不会被默认值强制替换。业务、MCP 与 A2A 工具沿用原授权和组合提供者。

## Server RSI

Server 通过同一 `AgentPackageOptimizer` 优化普通 Agent 的 `instructions` 和包内 `skills`。HTTP 断开不停止实验；候选不会自动应用。入口为 `/api/agents/{agent_id}/rsi/runs`，使用现有登录认证与用户归属校验。

Web 从「智能体」卡片的 RSI 按钮，或已保存配置页的「RSI 优化」进入 `/agents/{agent_id}/rsi`。页面提供实验配置、自动出题或 JSON 题集导入、历史分页、状态轮询、停止和恢复；完成后可查看基线/保留版本的训练与验证得分、每轮及逐题结果、提示词和技能差异，下载完整结果并手动应用已评测版本。未保存的配置须先保存；其他用户的 Agent 不提供操作入口。应用保留原始包引用，配置变化时提示新建实验，不覆盖新配置。

```text
POST /api/agents/{agent_id}/rsi/runs
GET  /api/agents/{agent_id}/rsi/runs?limit=50&offset=0
GET  /api/agents/{agent_id}/rsi/runs/{run_id}
POST /api/agents/{agent_id}/rsi/runs/{run_id}/cancel
POST /api/agents/{agent_id}/rsi/runs/{run_id}/resume
GET  /api/agents/{agent_id}/rsi/runs/{run_id}/versions/{version_id}
POST /api/agents/{agent_id}/rsi/runs/{run_id}/versions/{version_id}/apply
```

启动请求示例：

```json
{
  "request_id": "arithmetic-rsi-1",
  "goal": "提高算术回答的正确率",
  "optimization_scope": ["instructions", "skills"],
  "rounds": 3,
  "initial_training_case_count": 1,
  "training_cases_per_round": 0,
  "suite": {
    "cases": [
      {"id": "train-1", "input": "6 × 7 等于多少？", "rubric": "结果为 42", "split": "training"},
      {"id": "dev-1", "input": "40 + 2 等于多少？", "rubric": "结果为 42", "split": "validation"}
    ]
  }
}
```

相同 Agent 的同一 `request_id` 和请求内容返回原实验；内容不同返回 409。省略 `suite` 时由引擎生成训练题与固定验证题；导入时以 `suite` 中的验证题数量为准。`model_id` 可选择本人模型供内部角色使用，目标 Agent 保留自己的模型绑定。查询返回状态、冻结配置、基线引用和阶段；完成后还返回 `result`、`candidate_ref`、`versions` 及是否改善/达标。实验完成不代表达标，人工可以检查完整评测后选取已评测版本。

应用时提交 `{"expected_package_ref":"启动时的 base_package_ref"}`，事务内核对 Agent 当前引用，再更新包和移除失效 Skill 绑定；版本已变更返回 409，需要基于新配置另建实验。新增/修改的 Skill 随 Agent 包保存并由后续普通对话加载，不发布或覆盖公共 Skill。

实验状态和请求幂等记录保存在现有 `managed_agent_records`，候选复用不可变包库存。运行检查点和结果位于 `{data_root}/runtime/rsi/{run_id}/`；备份/迁移须同时保留数据库与该目录，不新增审计表。每次调用使用独立 Session 和本地工作区，借用 Server 的模型池、模型额度和运行/用户额度。单实验所有内部调用另受 `max_concurrency` 限制。

首版支持单个 Simple loop Agent、UTF-8 Skill 资源和本地官方工具；不运行依赖团队、源码插件、MCP/A2A 或自定义工具，也不授予进程执行或真实外部写操作。执行使用确定性继续策略、直接工具选择和隔离的空工作区；没有复制生产工作区、长期记忆或外部环境。需要这些环境的任务应先提供独立测试环境再扩展宿主绑定，实验分数不能代替生产集成验证。

停止和正常关闭会保留检查点。恢复维持实验 ID，校验原引擎、模型/凭据绑定及冻结配置，复用已完成执行和评分；只读内部角色及可丢弃的本地目标允许重启未完成调用。异常退出后运行租约最多 60 秒到期，才能由恢复操作重新认领；跨宿主恢复还必须挂载同一实验目录。首版提供手动恢复，不因重启自动重放实验。

## Server 插件配置

观测统一通过 `observability.provider` 配置日志、模型诊断及调用链；旧的三个独立能力键不再接受。日志级别、Trace 采样及诊断内容模式分别设置，保存后重启生效。

管理员可在 `/plugins` 点击“配置 Server”，选择实现并编辑 Schema 参数；普通用户只能查看插件目录。`PUT /api/plugins/server` 接收版本号 `revision` 和局部变更 `changes`，将某项设为 `null` 恢复部署默认。保存会校验插件能力、可用依赖、参数和宿主保留项；过期版本返回 409，不覆盖其他管理员的修改。

配置以原子替换写入 `{data_root}/config/plugins.json`，启动时加载快照。页面分别显示当前实现和待重启配置；保存不会改变运行中的对话，也不会使后续 Run 与进程共享服务使用不同版本。重启 Server 后才统一生效。Docker 的 `/app/data` 持久化挂载会保留这些配置。

页面可编辑上下文摘要、Token 估算、上下文压缩、完成判定、工具选择、工具结果压缩、Skill 加载、记忆检索词生成，以及长期记忆、会话记忆、摘要存储、链路追踪、工作区初始化和包注册表。模型接口、工具与 Skill 目录、日志和诊断、Session 数据库、沙箱、共享调度及其他注入服务由部署或相应专用页面管理，不能保存一份会被宿主忽略的插件选择。

普通智能体可以覆盖前八项。优先级为：智能体显式配置 → Server 已生效配置 → 插件默认值。同一实现合并参数；不同实现替换整项选择。智能体选择“跟随默认”不会写入覆盖。Server 保存后尚未重启的配置不会成为智能体默认值。Studio 独立 Package 使用 `ServerPackagePolicy` 的额外授权，不扩大普通智能体的权限。

普通智能体设置的「运行模式」支持 Simple、Fibre、Team。Fibre 和 Team 可以选择当前用户已有的智能体作为成员；Fibre 还可在运行中创建临时专家。成员不能重复、包含自身或形成循环依赖。成员保留各自的模型、工具、技能和执行权限上限。

`POST /api/agents` 和 `PUT /api/agents/{agent_id}` 接收 `agent_mode`（`simple` / `fibre` / `team`）及 `available_sub_agent_ids`（成员 ID 列表）；详情和列表返回相同字段。新建默认为 Simple、无成员；更新省略这两个字段时保留原配置，传空成员列表则清空。配置直接保存在现有 Package 的 `mode`、`subagents` 和依赖包中。新运行读取成员的最新配置，并通过既有 Run 配置快照冻结整个团队，排队及恢复不会重新读取成员业务配置；实时权限收紧仍然有效。


## 完整 Agent 包平台与 Studio

`/studio` 提供完整包定义编辑、普通 Agent 导入、不可变版本、复制/切换版本、运行、事件、任务历史、反馈、人工审批和同 Session 续接。对应 HTTP 入口为 `/api/agent-packages`。普通 Agent 可选择 `agent_package_*` 工具，通过同一管理服务创建并调用其他 Agent。

ServerHost 必须注入 Database；生产库存使用 MySQL / PostgreSQL `managed_agent_records`，测试使用 SQLite Database，不再使用独立的包库存文件。managed Session 使用独立数据库表前缀，验证用临时文件存储。普通对话与包任务共享运行/用户额度、模型额度和 JobRuntime。可通过 `SAGE_SERVER_MAX_MANAGED_APPLICATIONS`（默认 32）和 `SAGE_SERVER_MAX_MANAGED_BUILDS`（默认 4）控制实例与装配容量。

包模型使用 `provider=server`，`model` 指向本人模型 ID 或 `default`，不携带凭据和地址。源码插件默认关闭，只有宿主注册与明确授权后才能加载，且属于可信宿主代码。能力、API、部署成本和验证边界见 [Server V2 Agent 平台](../../../docs/zh/architecture/SERVER_V2_AGENT_PLATFORM.md)。

### 统一 Agent package 配置

页面及 `POST/PUT /api/agents` 保存标准 `AgentPackageBundle` 到现有 `managed_agent_records` 不可变版本库存，`agents.package_ref` 引用当前内容哈希。读取、组装 manifest、Run 受理均以该引用的 package 为准；引用缺失或哈希不符会拒绝操作。`GET /api/agents/{id}` 返回 `package`、`package_ref` 和从 package 投影的 `sandbox`。

编辑产生新的内容版本，旧版本仍可读；不改变 Agent ID、已有 Session、API Key、默认 Agent 或 workspace 路径。Skill 绑定索引和 package 的 Skill 声明在同一数据库事务内更新。Run 受理冻结 package 和 Skill 版本；排队或审批后不会切换到之后编辑的包。网络权限在受理时取包声明、Server 上限与运行时授权的交集。

现有 `POST /api/agents/{id}/runs`、AG-UI 和 A2A 入口均沿用上述来源，无需业务方换接口。每次 Run 只解析配置、复用宿主服务，不重新创建一个托管 Application；目录中的 package 批量读取，避免逐 Agent 查询。

编辑时省略 `sandbox` 字段会保留现有网络配置。API 配置示例：

```json
{"name": "Agent", "sandbox": {"network": "public_only"}}
```

### 包沙箱网络

在 `sage.yaml`（Studio JSON 对应 `manifest`）中按 Agent 声明：

```yaml
agents:
  assistant:
    name: Assistant
    instructions:
      inline: Be helpful.
    sandbox:
      network: public_only
```

权限从低到高为 `none`、`public_only`、`unrestricted`。Agent 默认 `none`。通过 `SAGE_SERVER_SANDBOX_NETWORK_MODE` 或 `ServerSettings.sandbox_network_mode` 设置全局上限，默认 `unrestricted`。子任务只能收紧父 Run 的授权，恢复沿用受理快照。切换 Run Profile 不会更改网络声明。原有 Run 请求无需增加字段。

`GET /api/agents/{agent_id}/runs/{threadId}/{runId}` 返回新 Run 的 `sandboxNetwork`。例如：

```json
{"sandboxNetwork":{"requested":"public_only","serverCeiling":"unrestricted","effective":"public_only"}}
```

- `none` 禁止联网。此项与 `unrestricted` 的直接出站行为保持兼容，后者允许访问私网。
- `public_only` 使用沙箱专属 HTTP 代理，支持 HTTP 80 和 HTTPS 443。代理在每次建立连接时解析并检查地址，然后连接已检查的数字 IP。HTTPS 使用 CONNECT 并核对 TLS SNI。Linux 使用 Bubblewrap 独立网络命名空间与 seccomp，macOS 使用 Seatbelt。直接 TCP、UDP、外部 DNS、SSH 等不可用。使用支持 HTTP_PROXY 和 HTTPS_PROXY 的客户端，Git 请使用 HTTPS。单连接默认限制为 30 秒、上行 1 MiB、下行 10 MiB。
- 代理拒绝时返回 HTTP 403 和 `sandbox.network_access_denied`，诊断日志提供拒绝原因。绕开代理的直接套接字由操作系统拒绝，客户端可能只显示系统错误。隔离启动探测失败或使用不支持该模式的 Cube Volume 时，返回 `sandbox.network_isolation_unavailable`。
- 部署时将宿主机公网映射、使用公网地址的内部服务和自定义 NAT64 前缀加入 `SAGE_SANDBOX_DENY_CIDRS`，用逗号分隔。该列表在运行时额外拒绝目标，不能取消私网拦截。宿主路由和防火墙也须禁止把获准公网目的地重新映射到内网。策略检查本机实际出站地址，无法约束第三方公网服务收到请求后发起的独立连接。宿主模型、MCP、A2A 和可信插件的网络需另外管理。

在与生产同配置的临时容器运行 `PYTHONPATH=/app python deploy/public_only_acceptance.py` 可验证沙箱进程、子进程、公开下载、pip、npm 和 GitHub API。请勿挂载生产数据或传入业务凭证。

## A2A

外部 Agent 通过 JSON-RPC 入口 `/a2a/v1` 调用本机 Agent，Agent Card 在 `/a2a/v1/card` 与 `/.well-known/agent-card.json`。两个 card 路径都要鉴权：一个 Sage 宿主服务多租户，匿名 card 只能描述某个任意租户的 Agent。

鉴权用 API Key（`Authorization: Bearer sage_a2a.<key_id>.<secret>`），在 `/api/keys` 签发、查询和吊销，明文只在创建时返回一次，库里只存哈希。key_id 放在 token 里，校验是一次主键查询。Run 的 actor 是 key 的 owner（凭据本身记在 `delegated_by`），所以 A2A 起的会话在 Web UI 里照样能看到；但权限只取凭据上的 scope（`a2a:invoke` / `a2a:read`），不继承账号的控制台权限，且 `agent_id` 绑定在凭据里而非请求里，所以一把 key 到不了租户的其他 Agent。Scope 在 HTTP 层按 JSON-RPC 方法名校验后才进入 dispatcher。

已实现 `SendMessage`、`SendStreamingMessage`、`GetTask`、`SubscribeToTask`、`ListTasks`、`CancelTask`；push notification 返回 `UnsupportedOperation`。A2A Task 不单独存储，每次读取都从 Sage Run 的 canonical 事件日志重建，因此与 Web UI 看到的是同一份事实。

Run 一律交给后台任务驱动，不跑在请求自己的任务上：Run 是事实，响应只是它的一个视图，客户端中途断开或立刻回来取 Task，都不应该中断已经开始的工作。`SendMessage` 默认等到 Run 结束才返回终态 Task，`returnImmediately` 则返回受理那一刻的 Task，两者只差在把调用方挂多久。

流式遵循 A2A 的“先整体后增量”：第一帧是完整 Task，后续是 `statusUpdate` / `artifactUpdate` / `message` 增量，所以晚接入的客户端也不用自己拼状态。`SubscribeToTask` 把接入前的历史折进开场 Task 而不重放，已经终态的 Run 就只给一帧最终 Task。调用方自己写的 user message 不会作为增量回吐（它仍在 Task history 里）。A2A 1.0 的 `TaskStatusUpdateEvent` 没有 `final` 字段，流的结束由终态 `status.state` 加 SSE 断流表示。流式方法要求请求带 `A2A-Version: 1.0` 头，这是 SDK 的版本校验，非流式方法不强制。

### 用户执行授权

执行策略属于用户账号，控制台「执行设置」页、网页对话和该用户全部 API 密钥共用。API Key 只承担身份、Agent 绑定和接口 scope，不携带执行策略。使用账号 JWT 调用 `GET /api/auth/execution-policy` 读取，`PUT /api/auth/execution-policy` 更新：

```json
{
  "shell": "sandboxed",
  "on_approval_required": "suspend",
  "approval_timeout_seconds": 86400
}
```

用户的 `shell` 默认为 `sandboxed`，允许官方 Shell、文件修改工具在该用户工作区内执行；`ask` 要求命令和文件修改先审批；`deny` 禁止 Shell，其他工具仍按各自策略审核。Shell 网络取自 Agent package 的 `sandbox.network`（默认禁网），`sandboxed` 允许工作区内代码执行及文件删除，MCP/A2A 等外部工具仍保留原审批要求。机器调用不能管理 Agent 包。`on_approval_required=deny` 将所有需要审批的操作直接拒绝，适合无人值守。

生效策略取服务上限、Agent 上限、用户设置和请求限制的交集。服务上限由 `SAGE_SERVER_EXECUTION_SHELL_MODE`（默认 `sandboxed`）及 `SAGE_SERVER_APPROVAL_TIMEOUT_SECONDS`（默认 86400，允许 60–604800 秒）指定。Agent 的 `execution_policy` 是上限，默认允许用户自行选择；新用户默认允许工作区内自动执行。A2A 消息的 `metadata["sage.executionPolicy"]` 可提供相同结构收紧本次请求，不能扩大授权。

受理时冻结实际策略与哈希，恢复和每次工具决策都会重新检查用户当前策略、原密钥是否撤销、Agent 是否存在及当前上限。后续放宽权限不会扩大已受理任务的权限。机器回复审批必须额外持有 `a2a:approve`；只调用或读取的密钥不能批准操作，默认签发不包含审批权限。执行设置接口只接受用户登录凭据，API Key 不能修改账号策略。托管包运行继续使用自身 manifest 的工具策略。

用户可在对应会话中处理审批，或使用账号 JWT 调用 `GET /api/approvals?limit=50&offset=0`。分页按会话扫描，可能出现空页，应继续使用 `next_offset`。将条目的 `expected` 原样回传到 `POST /api/approvals/{run_id}/decisions`，body 为 `{"decision":"approve_once","expected":{...}}`，也支持 `deny`、`cancel`。过期或版本已改变返回 409；接口受理决定后由后台继续执行。

挂起后保留持久化 Run、事件和审批记录；执行任务退出、释放调度槽并销毁本轮沙箱及其中进程，工作区文件保留。恢复时重建执行资源，因此旧后台 Shell 作业不会跨审批挂起继续存活。宿主共享服务仍常驻。一个宿主维护任务每分钟清理过期审批，答复入口也检查有效期；不为每条审批创建等待任务。

普通错误在有限自动重试耗尽后明确失败，不因 `retryable` 或 `safe_to_resume` 自动转成挂起。Web 或外部 Run 入口在同一串行 Session 收到新的用户请求时，会先取消当前挂起 Run、关闭旧交互，再创建新 Run；审批回复仍使用独立的决定接口，新消息不会自动批准旧操作。

### 审批消息与续跑

Sage 的"挂起 Run + 待答 Interaction"对应 A2A 的 `input-required` Task，回答就是一条带 `taskId` 的普通 Message。Task 的 `metadata` 会带上 `sage.interactionId`、`sage.interactionType`、`sage.allowedDecisions` 和 `sage.payload`：A2A 只说"需要输入"，不说需要哪种输入，不把决策词表交出去的话，客户端只能从给人看的散文里猜。

决策从 `message.metadata` 的 `sage.decision` 取，`sage.payload`（Struct）补充结构化字段，正文文本落进 `payload["text"]`。只有自由问答（`allowed_decisions` 含 `submit`）和只剩一个选项的问题才会在没有 `sage.decision` 时自行推断；审批类问题必须显式给出决策，答不上来一律 `InvalidParams`（-32602）而不是猜。"yes, go ahead" 和 "no, don't" 在英文里一样自然，把散文读成同意，写下去的副作用是撤不回的。

给一个并非在等输入的 Task 回消息同样是 -32602：A2A 没有"状态变了"这个错误码，而 -32002 的意思是"不能取消"，用在这里会让客户端放弃，正确的动作其实是重新读一次 Task。续接一个已经结束的会话不是给旧 Task 发消息，而是同一个 `contextId` 下开一个新 Task。

续跑的等待与流式都从"受理那一刻的 run sequence"往后看，不从头看：Run 的日志里已经躺着那条让它停下来的 `run.suspended`，从头读会立刻撞上它，把刚刚被回答掉的暂停当成"跑完了"回给调用方。

Web 侧对应 `POST /api/threads/{thread_id}/resume`（body 给 `runId` / `decision` / `payload`），同样以 AG-UI SSE 流回续跑过程。等待中的 Run 由 thread 自己认定而不由客户端指名，否则一个过期的页面可以回答两个 Run 之前的问题。

对话页从 `sage.interaction.requested` 这一条 CUSTOM 事件渲染审批卡片：问的是什么、允许哪几个决策，都由服务端给，客户端不自己编一套词汇。这条事件也落在 thread 事件里，所以关掉标签页再打开，等待中的问题还在，不用指望当时那条流。含 `submit` 的问题是自由问答，回答落进 `payload.text`。回答前会先把记录回退到本轮 Run 开始处——续跑的流是从 Run 的第一条事件重放的，不回退就会把已经在屏幕上的内容再叠一遍。用户自己那条消息排在 `RUN_STARTED` 之前，所以回退不会把它一起抹掉。

`CancelTask` 用调用方读到的 revision 做 compare-and-set，已经结束的 Run 报 `TaskNotCancelable`（-32002）而不是 `TaskNotFound`（-32001）——它存在，只是不能取消了。`ListTasks` 先按 owner 和凭证绑定的 Agent 在 ThreadIndex 中分页，再批量读取候选 Session 的轻量 Run 元数据；仅返回页内的 Task 读取完整事件并按原 reducer 重建，保留历史长度、状态与 context 筛选。顺序仍为 thread 最近更新优先、同 thread 内 Run 创建时间升序。不透明的 v2 page token 保存线程排序锚点及最后返回的 Run 排序键，前排新线程不会使数字 offset 移位而重复已有 Task。采用与原生列表相同的弱一致 keyset 语义：遍历期间其他线程更新可能改变其位置，需要刷新首页获取当前结果；不提供事务快照，也不以扫描限额静默截断筛选结果。

鉴权失败不出现在 JSON-RPC 错误表里：A2A 没有对应错误码，所以 scope 在 HTTP 层结算（403），跨租户读不到的 Task 报 `TaskNotFound`。流式请求若在第一个事件之前就被拒（例如订阅别人的 Task），SDK 返回的是普通 JSON-RPC 错误响应而非 SSE——此时还没有流可以放错误帧。

`a2a-sdk` 会引入 protobuf，因此放在可选 extra 里（`'.[server]'` 已包含，单独装是 `'.[a2a]'`）；没装时 A2A 路由不注册，启动日志会说明，其余接口不受影响。Agent Card 中的 URL 取 `SAGE_SERVER_PUBLIC_URL`，未配置则回落到请求的 base URL。

### 调用别的 Agent（出站）

`/api/a2a-agents` 维护租户可委派的远端 Agent：`url` 填对方的 base URL 而不是 JSON-RPC 端点，因为端点写在对方的 Agent Card 里，钉在记录上会在对方搬家的那一刻失效。`api_key` 明文只进不出（列表只回 `has_api_key`），`POST /{name}/refresh` 重新读一次 card。

card 上的每个 skill 变成一个工具 `a2a_<peer>_<skill>`，描述里始终写明对方是谁：问错组织不是重试能撤销的。工具是写级别且需要审批，所以第一次委派会挂起 Run 等人点头，Web 侧用 `POST /api/threads/{thread_id}/resume` 回答。返回值里带 `contextId`，下一次调用把它作为 `context_id` 传回去就续在同一个会话上；对方停下来要补充信息（`input-required`）时，答案里会直接说明该怎么继续。

card 声明的端点只在与配置的 host 相同时才采信，重定向也不跟：这条请求带着租户的凭据，一张能把它引到别的 host 的 card 就等于一个取凭据的入口。

出站不依赖 `a2a-sdk`，直接用 httpx 说 JSON-RPC，所以没装 extra 的部署照样能调别人，只是自己不能被调。

### 委派跳数

委派链没有自然终点，每个 Agent 只看得见眼前这一条请求。预算作为 `message.metadata` 的 `sage.callDepth` 随请求走，上限 4 跳，两端各管一半：出站方向，已经到上限的 Run 干脆不组合 A2A 工具（模型不会看到一个用了要挨骂的能力）；入站方向，超预算的请求直接 `InvalidParams` 拒掉，这一条管的是改写了深度的对端。深度在受理时冻结进 composition，所以续跑一个挂起的 Run 不会把预算清零。

Server API 用 `external_tools` 配置外部工具，页面与内置 `tools` 分开展示；持久化到标准 Agent Package 时合并进已有的 `tools` 名单，不扩展 SAgents schema。Server 按每个 Run 的 Agent 名单和工具授权过滤 MCP/A2A provider 后传入内核。页面在「智能体 → 编辑 → 可用工具 → 外部工具」勾选 MCP/A2A 工具；未选中任何外部工具时禁止调用，新增工具不会自动获得授权。原先依赖整个外部目录自动授权的 Agent，升级后需重新勾选并保存。工具审批设置仍独立生效。

## 模型观测

支持独立选择 `sage.observability.otlp`、`sage.observability.langfuse` 或 `sage.observability.phoenix`，共用运行、工具、模型输入输出、token 与首 token 观测。配置见 [V2 观测说明](../../../docs/zh/architecture/sagents-v2-observability.md) 和根目录 [`.env.example`](../../../.env.example)。这些导出插件需要安装 `.[otel]`；配置公开访问地址后，管理页显示对应平台入口。


### 内网业务调用 V2 chat

原 `POST /api/agent` 同时支持 Sage 登录态和内网业务头部身份。内网调用同时提供 `SAGE-AGENT-ID`、`SAGE-TENANT-ID`，必须提供 `Authorization: Bearer <该 Agent 的 API Key>`；`SAGE-TENANT-ID` 是外部业务用户唯一标识，无需在 Sage 注册。`SAGE-AGENT-ID` 全局唯一，由该 Agent 所属 Sage 账号提供模型、提示词、工具和技能配置。Server 校验 API Key、绑定的 Agent、所有者和权限，外部用户身份由通过鉴权的业务后端负责从登录态提取，不接受客户端任意冒用。

请求继续使用 AG-UI：`session_id` 是唯一会话身份，传入时原样使用；省略时由 Sage 生成。`threadId` 是兼容别名，两者同时传入必须完全一致，否则在启动 Run 前返回 422。空字符串、首尾空格及无效 ID 会被拒绝，不会静默规范化。`runId` 是本次请求唯一 ID，`messages` 中传用户文字和文件 URL。编辑复用响应中的 `session_id`，使用新的 `runId`；相同 `runId` 重试不会重复生成。SSE 的 `RUN_STARTED` / `RUN_FINISHED` 和结果接口同时返回 `session_id`、兼容字段 `threadId`，二者都指向实际持久化会话。

SSE 的 `TEXT_MESSAGE_CONTENT` 和 `REASONING_MESSAGE_CONTENT` 默认按 `messageId` 追加 `delta`。当补发完整内容的帧带有 `replace: true` 时，客户端用 `delta` 替换该消息的已接收文本。

页面、`POST /api/agent`、`POST /api/agents/{agent_id}/runs` 共享以上契约。A2A 的 `contextId` 同样原样作为 session ID，缺省生成后通过 Task.contextId 返回。工具参数及模型上下文中的 `session_id` 由实际 Run 统一绑定，调用方和模型不能指定其他会话。`runtimeContext.session_id` 如有传入必须匹配请求会话。请求头中的 SAGE-AGENT-ID 优先于 forwardedProps.agentId。

当前 SessionStore 的 session ID 是全局主键，因此同一个 ID 不能被另一个 tenant 或 Agent 复用。`session_bindings` 以数据库唯一约束持久化 owner、tenant、Agent 归属；冲突启动返回 409，越权读取返回 404，不再通过改写 ID 实现隔离。绑定不会随会话删除转让给其他归属。启动只创建缺失表，不自动修改已有表的列或索引；新建 `threads.thread_id` 为 VARCHAR(192)，既有库需要显式迁移并核对该列。

已有 MySQL 库发布前还应检查下列索引，仅显式创建缺失项，并对工作区候选分页和 Session 后代查询执行 `EXPLAIN`。Server 的 SessionStore 显式使用空表前缀，表名为 `sessions`；独立 SDK 或覆盖前缀的部署应使用实际物理表名。本次修复复用既有业务表，不增加审计存储，也不在启动时执行这些 DDL：

```sql
SHOW INDEX FROM threads;
SHOW INDEX FROM session_bindings;
SHOW INDEX FROM sessions;
-- 仅在相应索引缺失时执行：
CREATE INDEX ix_threads_user_agent_thread_id ON threads (user_id, agent_id, thread_id);
CREATE INDEX ix_session_bindings_workspace_session ON session_bindings (tenant_id, agent_id, session_id);
CREATE INDEX sessions_parent_id ON sessions (parent_session_id);
```

回滚只删除本次实际新增且确认无其他依赖的索引；保留原有查询索引，不自动清理或改写历史业务数据。

旧 `external_<hash>` 会话采用原位兼容，升级前应备份业务数据库、SessionStore 和 tenants 工作空间：携带原 tenant、Agent 和业务 ID 请求时，只探测已有旧哈希记录，不创建新的哈希会话；命中后返回旧的实际 `session_id`，后续应复用这个返回值。历史 Run、检查点、问卷、审批、事件及 `.sage/todos/<旧ID>.json` 都留在原位，workspace 仍使用原 `server_v2.workspace_user_id`。这是兼容读取和继续执行方案，不重写活动会话或 Todo 文件。若历史数据缺少 workspace 身份元数据，使用原 tenant/Agent/业务 ID 可验证已有旧哈希并建立可信绑定；恢复和工作空间浏览从该绑定补全身份，不修改旧命令。仅知道哈希时无法反推出 tenant，必须先核对原始身份，禁止猜测或把文件移到别的租户目录。旧 runId 重试复用持久化启动命令，输入、workspace 或运行上下文不同则明确拒绝，避免升级后幂等摘要改变。

```json
{"threadId":"work-123","runId":"request-456","messages":[{"id":"request-456","role":"user","content":"用户文字与素材 URL"}],"state":{},"tools":[],"context":[],"forwardedProps":{}}
```

后端可消费 SSE 而不向 App 展示；读取端断开不终止后台生成。`GET /api/threads/{threadId}/result?runId={runId}` 使用相同请求头查询本次结果；省略 `runId` 返回会话最新运行。返回 data 包含 `threadId`、`runId`、`state`、`text`、`error`；仅 completed 返回完整助手结果，运行中 text 为空。Sage 原生运行主键不对外返回。结果由现有持久化 SessionStore 重建，服务重启后仍可查询已落盘状态与结果，不增加额外结果表。未完成任务是否可继续执行取决于运行时持久化状态；不把重启视为成功完成。

标准登录用户也可使用该结果接口查询自己的 threadId。反向代理须透传原样的 `SAGE-AGENT-ID` / `SAGE-TENANT-ID` 请求头（使用中划线头名，无需开启下划线请求头透传）。

工作空间统一按用户与 Agent 隔离：同一用户的同一 Agent 跨 Session 共享，不同 Agent 不共享。外部 API 的用户身份取 `SAGE-TENANT-ID`，配置所有者只用于授权和配置读取，不作为外部用户的工作空间身份。用户/Agent ID 中的路径分隔符使用可逆 URL 编码，普通 ID 保持原样，不使用 SHA 目录。

长期记忆由 sagents 按可信用户身份与 Agent workspace 隔离，并保留宿主租户边界。外部调用的用户取 `SAGE-TENANT-ID`，不取共享 Agent 的配置所有者；同一用户与 Agent 的不同 Session、作品子目录共享该工作空间的长期记忆。身份在 Run 接受时由宿主传入并持久化，恢复执行、自动写入和 `search_memory` 使用同一隔离键，调用方的 metadata 不能覆盖它。BM25 插件持久化到 Server 数据目录；Agent Package 需启用记忆行为及 `search_memory` 工具。历史无 workspace 身份的记忆保留原文件，不自动迁入新范围，以免误分其他用户的数据。


工作空间查询须提供 `thread_id` 或 `agent_id`；有 Session 时由后端从持久化身份解析目录。旧用户共享目录和旧 SHA 目录不自动合并或复制；历史外部 Session 缺少原始用户标识时需要明确迁移映射，不能从 SHA 反推用户。


### 外部 workspace 与会话清理

内网业务接口使用 `SAGE-TENANT-ID`，Agent 取 URL 中的 `agent_id`，必须同时提供 `Authorization: Bearer <Agent API Key>`。所有运行、结果、回复、取消、文件和删除接口统一鉴权；读取（包括 POST 批量 stat）使用 `a2a:read`，调用和删除使用 `a2a:invoke`，回复交互使用 `a2a:approve`。Key 只能访问其绑定的 Agent，撤销后请求立即拒绝。业务后端必须从已验证的登录态提取用户 ID；Key 不应交给最终用户或前端。

- `GET /api/agents/{agent_id}/workspace/files?path=projects/site&depth=2`：列出目录内的文件和子目录。省略 `path` 或传 `.` 表示根目录；`depth` 默认 1（直接子项），允许 0–12。返回 `data: {"files":[{"path":"projects/site/index.html","type":"file","size":42}],"truncated_by_depth":false}`。路径均相对于 workspace 根目录，目录的 `size` 为 `null`。只有深度边界外还有可见条目时，`truncated_by_depth` 才为 true。未创建的根目录返回空列表，指定子目录不存在时返回 404。
- `POST /api/agents/{agent_id}/workspace/files/stat`：请求体为 `{"paths":["projects/site/index.html","missing.txt"]}`，一次 1–128 个相对路径。返回 `data.files`，按输入顺序逐项给出 `path`、`exists`、`type`、`size`、`sha256`。文件 SHA-256 为 64 位小写十六进制；目录的大小和摘要均为 `null`，缺失项的类型、大小和摘要均为 `null`。列表和 stat 都不暴露隐藏路径、符号链接、硬链接或特殊文件。列表扫描超过 2000 个条目，或一次 stat 需哈希超过 1 GiB 时返回 413。
- `DELETE /api/agents/{agent_id}/tenant-data`：清理当前租户在此 Agent 下的完整 workspace（含隐藏文件）、会话树和 thread 索引，以及长期记忆和会话检索索引。保留用于防止其他租户认领同一会话 ID 的归属记录。全部完成才返回 `data: {"deleted":true}`；重复调用仍成功。有未结束 Run 时返回 409 `workspace_busy`；清理中断或存储故障时返回 503 `tenant_data_cleanup_incomplete`。部分数据可能已删除，可用相同请求重试。历史数据如果没有可验证的租户归属，不会猜测归属并删除。

- `PUT /api/agents/{agent_id}/workspace/files` 接收相对目录 `directory` 和以相对文件名为键、Base64 内容为值的 `files`。默认仅创建，已有相同内容可重试。使用本地存储时可设置 `overwrite: true` 批量替换同一父目录的普通文件，或传 `validate_paths` 预检。调用方决定目录结构和文件组合。覆盖时完整路径最多 12 层，单文件最大 4 MiB（MP3、OGG 最大 12 MiB），总计最大 16 MiB。
- `PUT /api/agents/{agent_id}/workspace/file?path=projects/example/user-uploads/clip.mp4`：将请求体中的原始二进制写入当前租户和 Agent 的 workspace。每个请求单文件，最大 64 MiB；相同文件可幂等重试，路径已存在且内容不同时返回 409。
- `GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}/files?exclude=user-uploads`：下载当前 Run 的工作区归档，可选排除归档根下一个指定条目。
- `DELETE /api/agents/{agent_id}/workspace/files?path=assets/site&recursive=true`：删除该租户、该 Agent workspace 内的相对文件或目录。`recursive` 默认 false，仅能删除文件、链接或空目录；true 可递归删除目录。不绑定业务实体或目录前缀。
- 成功返回 `data: {"path":"assets/site","deleted":true}`；目标不存在返回 200，`deleted:false`，不创建工作空间。禁止空路径、绝对路径、路径穿越和隐藏管理目录。路径祖先不能是符号链接；目标链接及子目录中的链接只删除链接本身，保留链接指向的数据。
- 错误通过 `error_detail` 区分：422 `invalid_workspace_path`；403 `workspace_permission_denied`；409 `workspace_busy` 或 `workspace_not_empty`；500 `workspace_storage_failure`。递归失败可能已删除部分内容，修复原因后可用相同请求重试；接口不会回滚已删除的文件。
- 同租户、同 Agent 有未结束 Run（包括排队、等待输入和恢复中的 Run），或本地执行尚未退出时返回 409。Run 的 working directory 不是文件访问隔离边界，因此保护整个 Agent workspace，即使待删除路径与 Run 的工作目录不同。先取消任务并等待执行退出，再重试清理。
- `DELETE /api/agents/{agent_id}/sessions/{session_id}`：独立清理该身份下的会话树和 thread 索引，重复调用成功，保留会话身份绑定及 workspace 文件；错误身份返回 404。有未结束任务时拒绝清理。是否与目录删除组合、调用顺序由业务后端决定。

删除与 Run 创建、文件导入在当前 server 进程内互斥；请求取消时会等待文件线程退出后释放互斥。运行冲突保护适用于现有单进程 server v2，不提供多 worker、多实例或外部进程直接写 workspace 时的分布式文件租约。

#### 机器接口 curl 示例

在业务后端设置 `SAGE_READ_KEY` 和 `SAGE_INVOKE_KEY`。如果同一把 Agent Key 同时具有读和调用权限，两处可以使用同一个值。示例假设 `projects/site/hello.txt` 的内容是三个字节 `abc`。

```sh
SAGE_BASE='https://sage.example.com'
SAGE_AGENT_ID='your-agent-id'
SAGE_TENANT_ID='tenant-a'
agent_url="${SAGE_BASE}/api/agents/${SAGE_AGENT_ID}"

curl -sS -i --get "${agent_url}/workspace/files" \
  -H "Authorization: Bearer ${SAGE_READ_KEY}" \
  -H "SAGE-TENANT-ID: ${SAGE_TENANT_ID}" \
  --data-urlencode 'path=projects/site' --data-urlencode 'depth=1'
```

HTTP 200

```json
{"code":0,"message":"success","data":{"files":[{"path":"projects/site/hello.txt","type":"file","size":3}],"truncated_by_depth":false},"request_id":"a8fa12bc34de"}
```

```sh
curl -sS -i "${agent_url}/workspace/files/stat" \
  -H "Authorization: Bearer ${SAGE_READ_KEY}" \
  -H "SAGE-TENANT-ID: ${SAGE_TENANT_ID}" \
  -H 'Content-Type: application/json' \
  --data '{"paths":["projects/site/hello.txt","projects/site","projects/site/missing.txt"]}'
```

HTTP 200

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "files": [
      {"path":"projects/site/hello.txt","exists":true,"type":"file","size":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"},
      {"path":"projects/site","exists":true,"type":"directory","size":null,"sha256":null},
      {"path":"projects/site/missing.txt","exists":false,"type":null,"size":null,"sha256":null}
    ]
  },
  "request_id": "b8fa12bc34de"
}
```

```sh
curl -sS -i -X DELETE "${agent_url}/tenant-data" \
  -H "Authorization: Bearer ${SAGE_INVOKE_KEY}" \
  -H "SAGE-TENANT-ID: ${SAGE_TENANT_ID}"
```

HTTP 200（清理完成，重复删除也返回此结构）

```json
{"code":0,"message":"success","data":{"deleted":true},"request_id":"c8fa12bc34de"}
```

HTTP 409

```json
{"code":409,"message":"workspace is used by an unfinished task","data":null,"error_detail":"workspace_busy","request_id":"d8fa12bc34de"}
```

HTTP 503

```json
{"code":503,"message":"tenant data cleanup incomplete; retry the request","data":null,"error_detail":"tenant_data_cleanup_incomplete","request_id":"e8fa12bc34de"}
```

业务端以 HTTP 状态和 `error_detail` 分支，仅在 HTTP 200 且 `data.deleted` 为 true 时标记完成。清理期间，暂停为同一租户和 Agent 提交新 Run 或写入 workspace，并将重复清理合并为同一任务。

- **409 `workspace_busy`** 表示有未结束 Run 或执行仍在退出。等待自然完成，或者业务允许时对已知 Run 调用 `POST /api/agents/{agent_id}/runs/{thread_id}/{run_id}/cancel`。用同一租户头及 `a2a:read` 查询 `GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}`。Run 到达终态后，重发原 DELETE。如果仍收到 409，延迟后再试，让执行和完成回调有时间退出。
- **503 `tenant_data_cleanup_incomplete`** 表示清理尚未确认完成，部分数据可能已经删除。用相同的 Agent ID 和租户 ID 重发完整 DELETE。当前接口没有 `Retry-After`，业务端可采用带随机抖动的指数退避，例如 2 秒起步、上限 60 秒。请求超时或连接断开时，继续按结果未知处理并重试原请求。达到业务重试预算后保留待清理状态，并记录 `request_id` 供排查。
- **401、403、422** 需要修正凭据、权限或请求参数，再发起请求。

## 技能版本管理

技能详情的「版本」页展示修订历史、历史 `SKILL.md`、与当前版本的完整文件包差异，并可将历史文件包恢复为新修订。旧版本和原文件保留；回滚必须携带当前 `expected_version_id`，并发更新返回 409。大文本差异会截断，二进制文件只标记变更。

- `GET /api/skills/{skill_id}/versions?limit=50&before_revision=3`：按修订号倒序分页，最多 100 条，继续分页时传入上一页最后的修订号。
- `GET /api/skills/{skill_id}/versions/{version_id}`：读取该技能某一历史版本的元信息和正文。
- `GET /api/skills/{skill_id}/diff?from_version=...&to_version=...`：比较两个版本的新增、删除、文本和二进制文件。
- `POST /api/skills/{skill_id}/rollback`：提交 `{ "version_id": "历史版本", "expected_version_id": "当前版本" }`，发布新的当前修订。
- `PUT /api/agents/{agent_id}/skills/{skill_id}/version`：已绑定的技能提交 `{ "version_id": "指定版本" }` 固定版本，或 `{ "version_id": null }` 跟随最新版。普通保存 Agent 不会清除已有固定策略；解绑再绑定默认跟随最新版。

版本历史、比较和恢复沿用技能所有权权限；管理员可查看跨用户历史，管理员代看页面保持只读。普通用户无法读取或绑定其他用户的版本。固定版本的 Agent 不接受 ZIP 同步覆盖，需先改为跟随最新版，或使用「Agent 技能同步」同步选定的固定版本。

新任务受理时记录技能版本和绑定策略。跟随最新版保留默认 auto-sync 行为：显式加载时可更新到当前版本；固定版本始终读取选中的制品，同名包内技能不会覆盖显式固定的目录版本。变更绑定策略仅影响新任务，已有任务保留原策略。发布和回滚不会立即重写工作区；下次加载或「Agent 技能同步」才同步对应版本。共享工作区仍遵守活跃读者保护，不允许并行任务互相覆盖不同版本。

Server 启动时增量添加 `skill_versions.description` 和 `agent_skill_selections.source_version_id` 两个可空字段，保留已有数据；旧绑定默认跟随最新版，旧历史描述从原制品恢复。回退应用代码时可保留新增字段，无需删表或删除历史。SDK SQLite Skill 仓库继续使用独立实现。

## 在线技能导入

技能页的“导入技能”支持本地 ZIP、在线 ZIP 和 `npx skills add` 命令。远程导入先解析并展示技能列表，用户选择后导入；同名且内容不同的技能需要明确选择“更新已有技能”。导入不自动修改智能体绑定。

- `POST /api/skill-import-previews`：登录用户提交 `{ "kind": "zip_url", "value": "https://example.com/skills.zip" }`，或 `{ "kind": "skills_cli", "value": "npx skills add vercel-labs/agent-skills --skill web-design-guidelines" }`。返回 `revision` 和 `candidates`；候选包含 `path`、`package_sha256`、`expected_version_id` 及 `new` / `unchanged` / `conflict` 状态。
- `POST /api/skill-imports`：保留相同的 `kind`、`value`、`revision`，增加 `items` 数组。每项提交候选的 `path`、`package_sha256`、`expected_version_id` 和显式更新开关 `overwrite`。来源内容或目标版本变化时要求重新预览；各项结果沿用 ZIP 上传的 `success_count`、`failed_count`、`results` 和 `skills`。
- 在线 ZIP 接受公开 HTTPS 443 地址，最大压缩体积 32 MiB、展开 64 MiB、2000 个条目，一次最多 32 个技能；重定向逐次校验，DNS 解析和连接固定到公开地址。使用 fake IP 的本机代理需要为服务端配置正常 DNS，私网和保留地址不会放行。
- Skills CLI 当前支持公开 GitHub 仓库简写、仓库或 tree 目录地址，支持 `--skill` / `-s`、`--list` / `-l` 和 `--yes` / `-y`。`--global`、指定其他 Agent 和 Shell 表达式不接受。服务器需 Node.js 22.20 以上、npx，并能访问 GitHub 与 npm registry；调用固定 `skills@1.7.2`，在隔离的临时目录中进行项目级复制安装，不执行技能脚本或 npm 安装脚本，不继承服务端凭据。

导入记录和内容仍使用已有的 Skill 版本及制品目录，不新增数据库表。npm 缓存位于 `{data_root}/runtime/skill-import-npm-cache`。运行时由 SDK 将技能包物化到工作区，已有文件内容不同时拒绝覆盖；支持范围见[技能远程导入](../../../docs/zh/architecture/skill-import.md)。

智能体配置页「可用技能」中的「Agent 技能同步」调用 `PUT /api/agents/{agent_id}/guidance`，以表单字段 `sync_bound=true` 同步已保存绑定的最新技能包。此模式仅允许 Agent 所有者调用，不提交或修改提示词，不发布新技能版本；旧工作区文件按现有同步逻辑备份后完整替换，各技能独立返回成功或失败结果。未创建的工作区由首次运行按需生成。原有 `prompt` + ZIP 上传模式继续使用同一接口。

## 标准运行控制边界

审批、问答、取消、已有暂停任务的继续和重启恢复均进入 Sage 标准 App/Runtime。产品后台任务只观察 SDK 执行并处理完成回调，不实现 Agent loop。当前 Server 未开放独立手动暂停或 Session 候选提交发布的 HTTP 接口；Goal/Plan 提交使用官方工具。各入口及验证边界见[标准控制接口核对](../../../docs/zh/architecture/sagents-v2-host-controls.md)。

### 工作区路径约定

Linux Server 的标准 `execution.binding` 显式使用 `workspace_alias: /workspace`，文件工具、Shell 和前端检查器共用沙箱内路径 `/workspace`；真实数据仍保留在 `tenants/<租户>/<Agent>/workspace`。Desktop 和 SDK 默认使用真实路径。执行环境发布 `SAGE_WORKSPACE_ROOT`，检查器以此定位 `.sage-tests`，不要求 Agent 建软链接或修复环境。

Web 工作目录树、单文件和目录 ZIP 下载按已授权的租户及 Agent 解析；API 接受相对路径与 `/workspace/...`，返回树节点使用相对路径，拒绝 `..`、其他绝对路径和软链接。Shell 默认启用 `pipefail`，检查命令经 `tail` 或 `tee` 输出时仍保留失败退出码。映射模式随 Run 配置冻结，旧真实路径 Run 恢复时不会静默切换模式；需新建 Run，工作区文件无需迁移。检查器用法见 [前端测试环境](../../../deploy/images/frontend-test/README.md)。

### 运行性能

管理员从 Web「系统设置 → 运行性能」（`/performance`）查看全局或单个 Agent 的最近 1/6/24 小时、7 天、指定日期或自定义范围。`GET /api/observability/performance` 同样仅向管理员开放；接受带时区的 `start`、`end`（最多 31 天）、`agent_id`、`bucket=hour|day` 和 `timezone_name`，默认上海时区。指标按请求开始时间归入时间桶，不按完成时间漂移。

启用 Phoenix 后，同一性能页内增加 Token、模型成本、错误请求、请求错误率和调用链工作台，不再单列外部 Phoenix 跳转。调用列表支持类型、状态及 `session_id` 精确筛选，点击 Session ID 可快速筛选；该筛选同步作用于 Phoenix 区域的汇总指标。Session ID 使用 Phoenix 的会话分组标识 `session.id`（由 trace 的 `session.sessionId` 返回），fork 的子会话仍遵循现有 root Session 分组。点击调用记录可在页内查看瀑布图及输入、输出、原始记录、事件、属性。列表分页加载轻量元数据，完整内容只在选择具体 span 时读取，原始内容按 Phoenix 中保存的数据展示。

这些查询均经 server 的管理员鉴权：`GET /api/observability/traces/summary`、`GET /api/observability/trace-spans`、`GET /api/observability/traces/{trace_id}/spans`、`GET /api/observability/trace-spans/{span_id}`。前两者接受统一时间范围和 `agent_id`、`session_id`；列表额外接受 `kind`、`status`、`cursor`。server 使用配置好的项目与凭据访问 Phoenix 的只读 GraphQL / REST API，不接受浏览器指定上游地址或查询语句，也不把上游凭据交给浏览器；不新增业务持久化。原有 console 链接在 Phoenix 模式下指向本地 `/performance`。

未启用外部 Trace 时，默认由 `com.sage.server.observability-sql` 将计时与诊断证据写入 Server 配置的 MySQL 或 PostgreSQL。Langfuse 和通用 OTLP 暂不提供诊断查询，下载接口返回 409，性能入口不显示；不会回退本地采集。Phoenix 或 Jaeger 模式下，轻量计时记录合并到每次执行段的原生 `agent.run` span 属性和事件（暂停后恢复属于新的执行段），关联到真实 Agent 调用链；过程计时放在事件和汇总属性中，执行段结束后可查询，性能页按 Run 合并各段并排除人工等待。页面按需查询外部 API，复用下述统计口径。Phoenix 默认使用 OTLP endpoint 去掉 `/v1/traces` 后的地址查询项目 spans；Jaeger 使用 Query v3 HTTP API，默认地址为 `SAGE_SERVER_JAEGER_PUBLIC_URL`。可用 `SAGE_SERVER_TRACE_QUERY_URL` 单独指定 server 可达的查询地址，用 `SAGE_SERVER_TRACE_QUERY_HEADERS_ENV` 指定查询凭据所在的环境变量名（默认 `OTEL_EXPORTER_OTLP_TRACES_HEADERS`，格式同 OTLP headers）。远程查询失败返回 503，不回退写入或混入旧本地历史。旧数据不自动迁移；部署本变更之前的 trace 不具有完整计时记录，统计受采样、导出失败和后端保留期影响。

“下载诊断包”使用观测层的异步 `export_evidence(session_id, run_ids)` 能力，服务端仅鉴权、核对 Run 的 Agent/tenant 归属并临时打包，不再调用业务存储的全量导出。ZIP 格式为 `sage.session-diagnostic-bundle/v3`，保留 `manifest.json`、`models.json`、`requests/index.json`、`logs.json`、`tools.json`、`failures.json`，外部查询还包含 `traces.json`。请求索引按时间排序，`model_index` 是记录在 `models.json` 中从零开始的位置。v2 下载包仍可按每个索引项的 `path` 读取独立请求文件。移除 `state.json`、`session.json`、`runs/`、`events/`；不复制业务快照。工具结果和失败由观测 span/日志生成，缺失的历史结果不从业务事件反查，manifest 明确记录可用性。外部查询只包含该 Session 和权威 Run 白名单内的 trace。完整原始模型流是否可用由当前采集模式决定，不会从本地旧库补齐。 若未采集专用原始诊断，下载仍从普通模型 span 导出已保存的规范化输入/输出，标记 `evidence_source=trace_projection`、`request_format=normalized_trace` 和截断情况，不冒充 provider 原始请求或流。清单 `evidence_availability` 区分可用、部分可用、未采集及未观察到失败；空日志和原始流不会从计时记录伪造。MySQL 的会话、事件和恢复数据不受影响。

服务器 Phoenix 默认使用 `raw`，其他 trace 后端默认 `redacted`；显式 `SAGE_SERVER_TRACE_CONTENT_MODE` 或已保存插件配置可覆盖。raw 内容直接保存在原生 `agent.run`、`model.request`、`tool.call` 节点中，不再生成 `sage.diagnostic.chunk` 或 `sage.diagnostic.record`，不再逐条采集日志和 provider 流事件，也不创建独立的未采样导出器。模型输入输出在模型详情中读取，诊断 ZIP 从普通模型和工具 span 投影内容，日志和原始模型流标记为未采集。历史分块仍可用于诊断下载，但不显示在调用链列表中。OTLP 活动、排队和导出中的 span 沿用 32 MiB 字节预算，超限和出口故障可能导致内容不完整；诊断 ZIP 的脱敏策略独立于 Phoenix 中保存的原始内容。

Phoenix 性能查询按 SDK 入口时间和 Agent 在上游筛选，仅投影计时字段，每批查询至多 100 个 Run 的全部执行段。查询默认总预算 25 秒、128 个请求、64 MiB，单响应最多 32 MiB；超时和查询失败返回 503。相同统计请求合并，结果缓存 5 秒，最多 32 项/8 MiB；关闭服务时取消并等待未结束查询。完整调用内容仍按详情请求读取，不混入性能统计查询。

统计单位是一次用户请求的 Run，合并内部步骤；恢复执行仍属于原请求。起点在每次 AG-UI/A2A 运行入口、进入受理准备和 Agent 加载之前，沿调用链传入 SAgents；终点在 SDK 执行等待返回后、产品回调之前。每次发生的 Agent 加载、配置更新、受理、调度、工作区与上下文初始化以及 SDK 收尾均计入；进程启动时的一次性初始化、HTTP 请求传输和浏览器渲染不在这个范围内。暂停至用户答复之间的等待单列，恢复时的重复加载重新计时。

- **端到端首 token**：上述起点至主 Agent 首次产出推理或正文 token 的有效执行时间。摘要、记忆检索等内部辅助模型输出不充当用户首 token。只有工具调用参数、没有推理或正文的输出不会伪造一个首 token 时间。
- **首段正文**：起点至主 Agent 第一段正文；与首 token 分开，避免把用户看不到的推理当成正文响应。
- **模型首 token**：第一次主模型请求自身的 TTFT，供区分请求前准备和提供方等待。
- **框架耗时**：有效执行总时间减去全部 LLM 与工具执行区间的并集。摘要压缩、记忆检索、续跑判断的 LLM 均计入模型时间。并行区间只扣一次；框架时间是观察到的剩余墙钟时间，包含数据库、调度、上下文、序列化等等待，不代表 CPU 使用时间。

趋势提供 P50、P95 和框架占比。占比按完整样本的总框架时间除以总有效时间计算，不平均每个请求的百分比。未完成、失败、取消的请求不进入完成请求分位数；缺少模型结束或恢复边界等记录时，框架耗时显示缺失，绝不填零。历史记录缺少最外层初始化边界时标记「初始化未记录」，不与新口径混合比较。列表最多展示最近 200 条，汇总最多 10000 个请求或 100000 条轻量时间记录；达到上限时明确标记，应缩小时间范围。

诊断写入同时维护仅含身份、时间戳和分类的轻量计时表。页面查询只读这些表。诊断内容通过有界队列异步写入，失败与丢失数在页面提示。

### 从 SQLite 迁移自配置和诊断

Agent 自配置与默认诊断复用 Server 配置的 MySQL 或 PostgreSQL。旧部署升级时，停止使用旧库的 Server 实例，用目标 Server 的数据库环境执行导入。只传入需要导入的文件。导入保留 Run 修订和操作回执，重复执行会校验已有记录，遇到冲突会回滚该文件的导入。

```sh
python -m app.v2.server.database.import_sqlite \
  --self-configuration /app/data/runtime/self-configuration.sqlite3 \
  --diagnostics /app/data/runtime/diagnostics/evidence.sqlite3
```

如果旧诊断库需要补齐计时字段，先在旧库上执行 `python -m sagents.v2.runtime.observability.plugins.sqlite.performance --backfill /app/data/runtime/diagnostics/evidence.sqlite3`。已有显式观测插件选择的部署可在「配置 Server」里恢复观测默认值，重启后使用配置的 SQL 数据库。MySQL 部署应为最多 32 MiB 的单条诊断证据和协议开销预留足够的 `max_allowed_packet`。

## AstrBot 多平台接入

[AstrBot Sage Bridge](../../../integrations/astrbot_plugin_sage/README.md) 是安装在 AstrBot 服务端的独立插件，通过 Server 现有 A2A 接口调用 Agent。支持按机器人绑定用户/Agent 专用凭据、发送人白名单、持久会话、文本/图片及任务查询/取消。平台配置与连接由 AstrBot 管理，Sage 保留执行授权和任务事实；无需 Desktop。安装、配置与首版边界见插件说明。

## 飞书 IM 接入

飞书通过官方 Python SDK 长连接接入，仅填写 App ID / App Secret，不配置企业租户 ID、公网事件回调或飞书环境变量，支持本人配对、文本私聊、`/new`、`/stop`、现有 Sage 审批链接和持久收发恢复。平台适配器由现有 ExtensionHost 加载，执行复用 RunAdmission、RunService 与 SessionStore。用户通过一级菜单「IM管理」（`/im`）或 `/api/im/connections` 自助配置本人连接，只绑定自己的 Agent；凭据使用服务端自动生成并持久化的独立主密钥加密保存。内置 `im_notify` 支持模型准备最终通知正文，Run 完成后投递；网页可选择本人已配对连接，外部定时调度可通过 Run API 指定 `notification_connection_id`。部署与联调见 [IM 接入说明](im/README.md)。


### External Run operating metrics

`GET /api/agents/{agent_id}/runs/{thread_id}/{run_id}/metrics` uses the existing Agent API key and tenant scope. It returns `acceptedAt`, `completedAt`, `activeMilliseconds` and the canonical `usage` counters (`reported`, `input_tokens`, `output_tokens`, `cached_input_tokens`). It never returns provider payloads or message content. Cached input is a subset of input. Terminal Run timings sum started/resumed-to-suspended/terminal segments, excluding queue and suspended waits; missing or oversized event histories remain null. Nonterminal usage and timings remain null. Queries are exact-run scoped and safe to replay for downstream idempotent snapshots.


### PostgreSQL 存储

`sage.session.postgres` 复用标准 Session 状态机与增量 journal：Session CAS、追加事件、启动幂等、检查点/暂停/审批恢复、steering、附件与备份、派生缓存和会话树删除均使用 PostgreSQL 事务。启动自动创建七张会话表和读取索引；并发建表使用事务 advisory lock。冷读取使用一致性快照，历史与 metadata 分页直接投影 JSONB，不安装执行聚合。缓存与连接预算参数与 MySQL 一致，连接不足返回 `session_store.postgres_busy`。关闭、取消与异常会先清理事务，再归还连接。

CI 使用 PostgreSQL 16 做实库验证。SDK DSN 在插件声明的 `dsn` 中显式设置，支持 `postgresql://`、`postgres://` 和 `postgresql+psycopg://`；SSL、连接超时等参数保留。Server 使用空表前缀；SDK 默认前缀为 `sagent`，managed 应用使用隔离前缀。不要将此插件指向历史 PostgreSQL 版本的表并假设自动兼容；旧格式需先做备份和迁移验证。

```bash
SAGE_V2_TEST_POSTGRES_DSN=postgresql://postgres:password@localhost/sage_test \
python -m pytest tests/sagents/v2/test_postgres_session_store.py tests/sagents/v2/test_sql_session_store_contract.py tests/app/v2/server/test_postgres_configuration.py
```

驱动与事务实现依据 [psycopg 连接池文档](https://www.psycopg.org/psycopg3/docs/advanced/pool.html)、[事务文档](https://www.psycopg.org/psycopg3/docs/basic/transactions.html)及 [PostgreSQL 锁文档](https://www.postgresql.org/docs/current/explicit-locking.html)。


### PostgreSQL 与 MySQL 的业务对齐

| 业务能力 | MySQL | PostgreSQL |
| --- | --- | --- |
| 独立 SQL 会话、事件、启动幂等、Session CAS | `sage.session.mysql` | `sage.session.postgres` |
| Redis 热状态与增量 SQL 归档 | `sage.session.redis-mysql` | `sage.session.redis-postgres` |
| 多实例写入、跨实例事件/预览订阅、租约失效隔离 | Redis/MySQL | Redis/PostgreSQL |
| 检查点、暂停/审批恢复、steering、执行资源记录 | 支持 | 支持 |
| snapshot proposal 发布/拒绝、fork、附件、树备份/恢复/删除 | 支持 | 支持 |
| 授权历史分页、metadata/read views、冷加载、缓存淘汰与连接预算 | 支持 | 支持 |
| Server Redis 分布式调度及后台任务 | 显式配置 | 相同配置 |

SDK Redis/PostgreSQL 使用 `pip install '.[postgres,redis]'`，插件配置 `dsn`、`redis_url`、可选 `table_prefix` / `key_prefix`、归档/保留/协调/预览参数与 Redis/MySQL 一致。Redis 必须启用 AOF 和 `noeviction`。PostgreSQL 归档用连接级 advisory lock 跨多次事务固定同一 Session 的归档所有权，锁释放结果不确定时丢弃连接。显式备份恢复先校验每个 Session 的所有者，再在拓扑/Session 锁内恢复；普通旧写入者仍不能越过删除标记。

业务对齐由 `test_sql_backend_feature_parity.py`、两种后端共同执行的 `test_redis_mysql_session_store.py` / `test_distributed_redis_mysql_session_store.py` 和 `test_mysql_incremental_archive.py` 验证；CI 同时提供 MySQL、PostgreSQL、启用 AOF 的 Redis，运行实库归档、重启、并发订阅、旧执行者隔离和远程调度。现有 MySQL 数据或历史 PostgreSQL 表不会自动迁移。

Run 进入 `COMPLETED` 时释放无需恢复的检查点。MySQL 和 PostgreSQL 的已有会话可用
`python -m app.v2.server.conversations.compact_session_mutations --database sage_v2` 盘点。
命令读取 Server 的数据库配置。PostgreSQL 使用 `--schema` 指定目标 schema，默认 `public`。
应用前先停止相关 Worker，Redis 模式先完成归档并退役对应 Session 命名空间，再加上 `--apply --offline`。
命令每批最多合并 128 条增量并原子提交，保留 Run 事件供回放和派生会话使用。

### MySQL 会话分资源升级

MySQL 直连与 Redis/MySQL 归档共用 `session_resources`。Run 状态和启动命令独立保存，检查点、交互、暂停、幂等回执及修订位置按各自的标识读取。单个资源压缩后按 256 KiB 分块，读取时校验顺序和摘要。事件仍在 `run_events`，附件仍在 `attachments`。主存储在同一事务中更新变化的资源、事件、索引和版本，无需定期重建整个 Session JSON。历史事件、有效检查点和幂等数据仍随业务增长。

先备份数据库、Redis 和共享数据，验证备份可恢复。发布支持新表的代码时保持 `SAGE_V2_MYSQL_RESOURCE_MODE=legacy`。自动建表关闭的环境先执行 `provision`，再重启所有实例让连接池识别新表。命令使用 Server 的 MySQL 配置，表前缀默认留空，非默认环境需传 `--table-prefix`。

```bash
python -m app.v2.server.conversations.upgrade_mysql_resources provision --database sage_v2
python -m app.v2.server.conversations.upgrade_mysql_resources status --database sage_v2 --session-id "$SID"
python -m app.v2.server.conversations.upgrade_mysql_resources shadow --database sage_v2 --session-id "$SID"
```

旧实例排空后再构建旁路数据。可重复指定 `--session-id`，逐个处理，避免同时回放多个大会话。迁移需要临时表权限和本地临时空间，建议设定受保护的 `TMPDIR`。使用独立维护进程，预留旧库、暂存表、新表和回滚日志所需空间。会话在校验期间变化时，本次发布失败，可在低峰重试。首次构建的耗时取决于历史数据量，发布时复制暂存行仍需要短期数据库写锁，优先选择闲置会话。

`shadow` 保留旧快照和增量，保留原读路径，后续在同一事务双写。切换前检查历史结果、事件、权限、幂等和冷恢复，并确认归档已追平。完成所有实例升级并排空旧读写者后，才可执行以下不可直接回退的步骤。

```bash
python -m app.v2.server.conversations.upgrade_mysql_resources promote --database sage_v2 --session-id "$SID" --retire-legacy
```

命令重新按旧格式独立回放，逐资源核对摘要、事件边界和回执引用。版本和旁路代次匹配后在一个事务中发布主存储、用小型头部替换旧快照并回收原增量。已切换的会话始终使用新格式。配置仅决定新会话格式，不能用修改环境变量回退已迁移会话。回滚应用时保留支持新格式的版本，回退到旧格式需要恢复一致备份并处理备份后的新增写入。PostgreSQL 和文件插件的存储格式不变。

### 诊断正文存储

模型诊断正文使用共享数据目录下的 `diagnostic-evidence/` 保存不可变 gzip 文件，SQL 仅保存小型记录与引用。部署与备份应一起保留数据库和该目录。查询及诊断包下载按需还原完整请求、响应和流式事件。成功请求正文保留 3 天，失败及未完成请求保留 7 天，诊断摘要和 SQL 性能指标保留 30 天。压缩正文默认预算为 4 GiB，超限时优先淘汰最早到期的终态记录，导出会标记正文过期原因。后台每分钟分批执行保留策略，未引用文件留出一小时宽限后回收。预算按当前有效引用计算，多实例通过 SQL 事务锁串行清理，避免滚动发布期间重复淘汰。

旧版内联诊断可以运行 `python -m app.v2.server.observability.maintenance` 分批无损迁移。受控维护连接可加 `--disable-binlog`，该选项仅关闭本次维护进程连接的 binlog，并要求相应 MySQL 权限。应先完成新版切流并排空旧实例，再迁移旧正文，迁移后逐条校验后才能安排表文件空间回收。Sage 的 MySQL SessionStore 连接使用会话级 `binlog_row_image=MINIMAL`，以避免会话版本号更新重复记录未变的快照字段。
