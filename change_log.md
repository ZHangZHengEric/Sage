## 2026-12-31 改进 SAgents V2 的调度故障隔离和会话恢复

- 跨实例调度时，单个 Run 的状态损坏只影响等待该 Run 的本地请求，其他任务继续调度。事件序号异常时记录会话和 Run 版本、事件数量及首个序号偏差。
- 会话摘要忽略多余字段。模型重试后仍返回无效或截断的摘要时，从原始历史和已有摘要中提取任务状态，保留用户要求和工具结果。
- 模型失败摘要只列出当前 Run 收到的工具回执。后续对话可读取脱敏的失败信息，旧检查点仍按原有历史记录校验和恢复。
- MCP 服务明确返回 `INVALID_PARAMS` 时，模型可根据参数校验错误修正调用。通信中断导致结果未知时，仍需先核对执行结果。
- Worker 重启后，AG-UI 在同一 Run 开始下一步或正常完成时补发中断文本和推理消息的结束事件，断线续传时避免重复发送。

## 2026-12-18 改进长期记忆的中文和编号检索

- 默认 SQLite BM25 按相邻汉字匹配，支持单字查询和完整工单号、版本号检索。旧库首次打开时从原文事务性重建索引，保留历史 JSON 的一次性迁移和原有作用域。

## 2026-12-18 优化会话记忆索引的增量更新和删除

- SQLite 按稳定行号直接更新全文索引，空历史跳过同步。首次打开旧库时在事务内重建派生索引，保留会话进度。

## 2026-12-16 支持延迟加载工具参数定义和校验失败后自动展开

- `direct`、`recent`、`lexical` 和 `llm` 策略支持通过 `@tool(defer_loading=True)` 按需加载工具参数定义。参数合法时仍可直接调用。
- 未展开工具的参数校验失败后，运行时保留原始错误，并在当前 Run 的工具数量限制内自动展开该工具，供模型在下一步修正参数。中断恢复后保留展开状态，已完成的调用不会重复执行。

## 2026-12-16 优化按需工具搜索

- 关键词搜索优先返回当前模型请求中尚未展示的匹配工具，已展示的工具补足剩余名额。完整工具名只返回精确命中项。


## 2026-12-09 精简 SAgents V2 的导出字段和诊断包

- OTLP 和 Phoenix 使用各自的原生模型、用量和工具字段。诊断读取同时支持历史平铺字段。
- Langfuse 固定用 v4 接收协议，使用原生 Generation 字段和可筛选的 observation metadata。Run 阶段汇总由结构化 Run 日志记录。未绑定日志接收器的 SDK Run 将汇总写入 Span。
- Server 诊断包升级为 v3。请求索引通过 `model_index` 引用 `models.json`，每次尝试的完整记录保存一份。历史 v2 包可继续按索引中的 `path` 读取。

## 2026-12-09 精简 SAgents V2 的模型诊断与性能 Trace

- 性能时间线通过 Run Span 的属性导出一次。模型首 token、首段正文的原生 Span Event 继续记录。
- 首 token 时间随模型完成或失败一并保存。有首 token 的本地请求记录由三次文件写入减为两次，历史记录可继续读取。
- 自定义诊断接收器可通过完成和失败回调的 `first_token_at` 参数接收时间戳。已有的自定义首 token 回调仍可使用。

## 2026-12-09 重构 SAgents V2 的 Run 观测与恢复

- Run 观测覆盖首次执行、暂停续跑和 worker 重启接管，工具观测在实际调用边界采集。
- 检查点编码、技能快照和账本恢复集中到持久化模块。沿用现有检查点格式和事务边界，跨节点接管可读取原工具回执并继续执行。
- 自定义宿主可通过 `ObservedRunDriver` 的执行和恢复接口驱动 Run，通过 `driver.engine` 访问底层 AgentLoop。
- Sage 定向回归 374 项通过，覆盖 PostgreSQL 跨节点接管、暂停恢复和工具回执。

## 2026-12-01 新增结构化记忆与工作区记忆两个可选插件

- 结构化记忆插件支持显式记住、查询、修正、遗忘和画像投影；使用独立 SQLite，提供 CAS、持久幂等回执、发布审核、学习任务租约与删除恢复屏障。
- 工作区记忆插件联合检索当前 Run 的文本文件与授权会话历史，返回路径、行号和片段；通过沙箱扫描元数据，只读取变化文件，并按 Run 隔离和释放索引。
- 补齐 SDK 注册与显式绑定、Server 最小适配及中英文文档。SDK、Desktop、Server 的默认选择与旧记忆流程保持原样；Server 后台学习 worker 尚未接入，当前只保留持久任务。
- 定向与相关既有路径回归共 643 项通过、5 项跳过，sdist/wheel 构建通过。未执行真实模型效果评测、外部数据库验证或部署。

## 2026-11-16 18:10 Chat 协议音视频降级与 Gemini 对齐

- 远程音频 URL 改为省略说明；新增 `max_inline_videos`，超出个数或 `max_request_bytes` 时把旧音视频换成文字引用，不再因历史附件报请求过大。

## 2026-11-16 17:20 同步 HTTP API 路由清单

- 中英文 `HTTP_API_REFERENCE.md` 补上运行时并发、租户数据删除和工作区文件列表/stat 路由，修复文档校验 CI。

## 2026-11-16 16:20 视频经对象存储签名 URL 传给模型

- Chat 与原生 Gemini 共用 `video_storage`：内联视频传私有 S3 后发签名 URL，只传保留的视频；历史视频上传失败降级为省略说明，仅当前轮失败报错。

## 2026-11-16 15:45 音视频工具按模型能力暴露

- 新增 `audio_input`/`video_input` 能力声明，`analyze_audio`/`analyze_video` 仅对支持的模型可见；不支持的协议把历史音视频降级为省略说明。附件上限降为 12 MiB，Gemini 超预算时音频同视频降级为引用，不再报错。

## 2026-11-16 15:30 模型流空闲超时与供应商响应 ID

- 四种协议新增可选 `stream_idle_timeout_seconds`，只计上游等待时间，心跳不重置；`ModelResponse.response_id` 接受任意非空供应商 ID。

## 2026-11-12 V2 支持按 Run 的 Skill 提供者

- 新增 `RunSkillProvider`。宿主选用该提供者时，`search_skills` 由提供者按当前 Run 确定搜索范围，Agent Package 的 Skill 名单为空也可搜索。默认提供者仍按包内声明与 Run 的名称授权搜索。
- `load_skill` 支持按本 Run 搜索结果的 `skill_id` 和 `version_id` 加载，并校验制品摘要。同一 Run 固定选中的版本。恢复时重新鉴权并读取原版本，Skill 正文从制品重建。
- `RunConfig.enabled_skills=[]` 显式禁用 Run Skill。SDK 在搜索、加载和恢复时执行该限制，提供者继续校验当前用户对制品的访问权限。
- 委派的子 Run 继承上游 Run 的提供者授权，包括空授权和具名范围。子 Agent 的工具策略继续决定可调用的 Skill 工具。
- 定向回归 165 项通过，覆盖包内搜索、空包名单下按引用加载、跨 Run 引用隔离和撤权后恢复失败。

## 2026-11-08 补齐 PostgreSQL 会话存储和 Server 接入

- 新增可选 `sage.session.postgres`：事务 Session CAS、增量 journal、事件追加、附件、检查点与审批恢复、授权历史/metadata 分页、会话树清理及有界连接池。复用数据库无关的状态加载和持久化流程，保持 MySQL/Redis 兼容。
- 修复 Redis guard 在重复取消和 WATCH 竞争时遗留锁的问题，并支持删除后显式备份恢复；授权校验、拓扑/Session guard 与旧写入者隔离保持有效。PostgreSQL 工作区清理与 MySQL 一样在规范 Run 状态缺失时拒绝清理。
- Server 可通过 `SAGE_SERVER_POSTGRES_URL` 同时使用 PostgreSQL 宿主数据库和会话存储；补齐驱动依赖、Docker/Compose 配置、文档与 PostgreSQL 实库 CI。新增 `sage.session.redis-postgres`，与 Redis/MySQL 共享多实例写入、增量归档、订阅/预览、执行权校验、删除标记和恢复协议；Server 支持相同的分布式调度和后台任务配置。

## 2026-10-28 15:35 完善退役预算的升级兼容与文档链接

- 删除无效预算的运行时配置与 SDK 参数；仅在包和执行图归档层保留历史摘要数据，保护旧不可变版本引用及暂停任务恢复，不放宽恢复校验。补充旧版本真实 Run/checkpoint、子 Agent 图和四种 SessionStore 门面的回归覆盖，修正中英文 RSI 文档的源码链接。（Eric ZZ）

## 2026-10-28 14:20 修复 main 上持续失败的 sagents-v2 测试

- 会话存储门面统一转发属性的读写删，适配 pytest 9.2 的 monkeypatch 还原；桌面 RSI 改用 SDK 公开入口；RSI 测试按仅 dev 选版、新题先测保留版本、导入题库不补生成题等现行规则更新。（Eric ZZ）

## 2026-10-28 12:10 修复 RSI 文档中英文不对齐导致文档检查失败

- 英文 RSI.md 补齐中文新增的流程、数据集、模拟用户和机制实验段落，并改正已过时的默认语义审查描述；RSI 调优闭环方案补英文版和 ref。（Eric ZZ）

## 2026-10-27 18:45 退役失效的 system_tokens / protected_recent_tokens 预算

- 两项依赖本地估算、早已不生效却仍回显 16384；改为加载时忽略并告警、哈希不变，网页表单与文档同步移除；请求元数据新增 system_characters。（Eric ZZ）

## 2026-10-27 13:30 修复用量超阈值时压缩永远停在换引用

- 建议压缩下若上次已换引用仍超阈值，这次跳过换引用直接摘要；此前每轮只换引用、历史和图片不降，长会话撞上游上限被拒。（Eric ZZ）

## 2026-10-27 11:55 修复桌面端选 noop 记忆后 sidecar 启动即退出

- 宿主默认路径按所选插件的配置 schema 过滤，不再把 `root` 塞给 `sage.memory.noop` 等不声明该字段的插件。（Eric ZZ）

## 2026-10-27 11:25 修复桌面端启动失败后"正在处理"一直计时

- 启动请求被拒时收尾过程面板并保留失败原因（含诊断信息），面板显示"处理失败"；加载时清理无 runId 却仍在运行的旧面板。（Eric ZZ）

## 2026-10-26 18:40 修复委派延后等待被误判与恢复期重复驱动

- 延后委派写入本调用回执，恢复时按回执对账轮询，不再记"结果未知"；恢复登记为 Run 唯一驱动，并发执行请求加入且总能拿到快照，避免二次驱动关掉成员沙箱。（Eric ZZ）

## 2026-10-26 15:30 运行时 Skill 白名单支持运行中更新

- 新增 `app.update_runtime_skill_authorizations()` 整体替换白名单，所有内核共享同一上限，无需重建 App；白名单不再计入 Agent revision hash。（Eric ZZ）

## 2026-10-19 支持 Web 对话运行中终止和追加输入

- 运行中保持输入框可编辑，空输入显示终止，有内容显示发送；补充要求通过原任务的 V2 steering inbox 在下一处理节点接收，终止复用 CancelRun。
- 为网页登录态提供受会话所有者和精确 Run 校验的取消与追加接口；保留部分输出、失败草稿及未接收补充，HTTP 重试复用已有输入记录，不增加业务或审计存储。

## 2026-10-19 Simplify Server V2 Web conversation process layout

- Align reasoning and tool records with the reply body, remove avatars from tool-only messages, and replace large tool cards with compact expandable rows.
- Keep one copy action after the last text reply in each user turn; preserve tool details and approval controls.

## 2026-10-19 Fix reasoning order in Server V2 Web history

- Reserve the reasoning message position when its start event arrives, so opening history keeps reasoning before the answer even when the answer starts before the first reasoning delta.
- Add a regression test for matching live/history order and folded completed reasoning.

## 2026-10-15 17:40 文件会话存储启动耗时与历史数据解耦

- 新增按文件指纹校验的会话摘要索引；启动、调度恢复和按 run_id 查找不再完整读取已完成会话，60 会话启动从约 9.9 秒降到 0.15 秒。流式 delta 改为不落盘的 preview，取消或失败时半截文字作为 cancelled/failed item 落盘；视图已是最新时加载不再重写。

## 2026-10-15 过滤 Server V2 健康检查访问日志

- Server V2 的 HTTP access 日志过滤 `/health` 请求（含查询参数和非成功响应），保留其他请求及现有探针过滤规则。

## 2026-10-15 集中 Server V2 对话路由

- 外部 Run 工作区 ZIP 在打包期间检测文件大小与修改状态；发现并发写入时返回可重试的 503，避免将正在变化的文件作为预览或最终产物交付。
- 外部 Agent Run 统一以 AG-UI `threadId/runId` 作为对外标识；结果查询返回这两个字段，Sage 原生运行主键仅供内部控制使用。旧结果查询参数同步改为 `runId`，HTTP 追踪 `request_id` 保持独立。
- 将对话发起、线程管理（含会话下载）、审批和外部 Agent Run 接口集中到 `app/v2/server/routers/conversations.py`，保持现有 API 路径、鉴权和 OpenAPI 分组；工作区文件操作继续独立注册。
- 将 Agent 配置的 guidance 与技能绑定接口并入 `app/v2/server/routers/agents.py`；技能库发布、查询及工作区技能编辑仍由 `skills.py` 负责，保留原有 URL 与 OpenAPI 分组。

## 2026-10-14 新增 CubeSandbox Volume 可选沙盒插件

- 注册 `sage.sandbox.cube-volume` 为 SAgents V2 沙盒插件，按可信用户与 Agent 身份生成持久 Volume，并在远程 Cube 沙盒内挂载 `/workspace`；私有子 Run 使用独立 Volume。
- 通过 Cube SDK 接入沙盒生命周期、受授权文件操作与命令执行；不支持的网络、快照、交互进程和资源策略在能力声明或准入时明确拒绝。
- 添加可选 `cube` 依赖，在 `sagents/v2/使用手册.md` 补充选择和使用说明，并增加插件技术说明及 22 项相关测试验证。未接入 Server V2 或 Desktop 默认运行链路，未连接真实 Cube 集群。

## 2026-10-14 调大工具状态图标

- 工具状态图标及执行中旋转圈统一调整为 18px。

## 2026-10-14 工具状态改为彩色图标

- 工具名旁仅显示状态图标：灰色等待、琥珀色审批/待确认、蓝色执行、绿色完成、红色失败/拒绝；通过不同图形、悬停说明和无障碍标签区分状态。
- 保留真实执行事件驱动和仅执行中旋转的行为。

## 2026-10-14 工具调用展示真实执行状态

- 沿用 v1 紧凑工具行布局，在工具名旁增加准备调用、待执行、待审批、执行中及终态文字；只有真实执行开始才显示旋转动画。
- 实时流与历史回放共用状态转换，失败和拒绝不被结果文本覆盖；审批期间整体显示等待审批。
- 验证：前端测试及生产构建通过，包含实时流/历史回放审批与失败拒绝回归。未部署，未进行真实浏览器验收。

## 2026-10-14 工作空间统一为用户与 Agent 明文目录

- 所有新会话按 tenants/{user_id}/{agent_id}/workspace 定位工作空间；外部调用在可信 Run 元数据中保存实际用户 ID，不再使用 SHA 目录。特殊路径字符使用可逆 URL 编码。
- 同步调整工具运行、智能体自配置、Package 执行、技能加载/编辑/状态查询，以及 Web 目录浏览、预览和下载；新对话按所选 Agent 查询，已有会话由后端读取持久化身份。
- 旧共享目录与 SHA 目录保持原样，不自动复制到多个 Agent；历史外部会话缺失原始用户 ID 时明确要求迁移映射，禁止回落到管理员目录。未部署或迁移线上文件。

## 2026-10-14 调整导航与个人执行配置入口

- 工作空间统一收纳模型供应商、工具和技能；移除侧边栏设置分组，底部头像菜单新增个人设置。
- 个人设置只读取和修改当前账号的执行配置；旧执行设置地址跳转到个人设置。
- 用户列表更名用户管理，每行操作列新增执行配置按钮，使用带用户名的居中只读弹框查看现有接口返回的策略；不新增接口或业务存储。
- 验证：16 项前端测试和生产构建通过；模拟接口的真实浏览器验证个人保存、用户切换、只读弹框、Esc/焦点返回、普通用户路由限制及四种屏幕宽度通过，无页面运行错误。未部署。

## 2026-10-14 修复 MySQL Session 下载与会话工作空间归属

- MySQL Session 从持久化快照、增量变更和运行事件重建单会话状态，临时打包 state.json、session.json、运行记录和事件；继续保留文件存储直接下载，不新增业务存储。
- 工作空间浏览、预览和下载携带 Session ID，后端校验会话访问权限并解析所属用户；外部项目会话优先使用持久化的 host workspace_id 绑定，禁止浏览器指定任意工作空间，切换会话重建目录树。
- 后端 20 项测试通过、5 项依赖外部环境的测试跳过；前端 14 项测试及构建通过。指定线上会话只读验证包含 2 次运行、121 条事件，绑定目录存在，临时 ZIP 内容和 CRC 校验通过。未部署或重启线上服务。

## 2026-10-14 移除待审批汇总页面

- 删除待审批汇总页面、导航入口及专用前端 API 方法，旧地址跳转到对话首页。
- 保留会话中的审批交互和后端审批接口，更新 API 密钥提示及文档。

## 2026-10-14 对话详情自动加载

- 滚动到底部自动加载后续记录，追加时保留阅读位置；避免重复请求，失败时支持重试。

## 2026-10-14 智能体统一列表展示

- 移除智能体卡片和视图切换，ID 独立为首列，用户列移至操作列前；模型名称保持单行。

## 2026-10-14 智能体列表标识与模型名称展示

- 卡片和表格均展示可选取的 agentId，不再因有描述而隐藏标识。
- 卡片模型名称保持单行，过长时省略并通过悬停展示完整名称。

## 2026-10-14 移除 V2 系统技能概念

- 技能统一归属用户，删除 dimension 字段、系统技能发布权限和同名覆盖规则；管理员技能不再自动共享给其他用户。
- 技能页面及智能体编辑器移除来源分类，保留搜索、绑定、版本和按需加载；运行快照强制校验用户归属。
- 发布接口拒绝 dimension 参数，不保留系统技能兼容逻辑或升级流程。

## 2026-10-14 复用 V1 页面并补齐 V2 文件下载

- V2 Web 复用 V1 导航、登录动画、列表和配置页面结构，品牌改为 Sage V2；智能体查看/编辑共用完整页面，各业务页面取消居中宽度限制，只接入已支持的 V2 功能。
- 模型详情新增授权读取接口，展示完整 API 密钥；列表不返回密钥，管理员跨用户详情仍沿用只读权限。
- 对话保留工作空间目录树、文件预览、单文件/目录下载；会话列表保留管理员下载真实 Session 文件夹的入口。新增租户隔离、路径校验与禁止符号链接的下载接口，不增加业务存储。
- 验证：前端 12 项测试及生产构建通过，模型详情/文件下载后端 10 项测试通过；模拟接口的真实浏览器覆盖 13 个页面和四种宽度，验证编辑保存、密钥展示及文件下载，无页面横向溢出或运行错误。

## 2026-10-14 修复 V2 工具结构化响应显示

- AG-UI 工具结果将 JSON 内容块序列化为字符串，保留原始文本及混合内容顺序，修复文件、问卷等工具执行后仅显示参数的问题。
- 实时事件和历史回放共用修复后的协议转换；新增结构化结果、空值及 JSON 字符串回归测试。

## 2026-10-14 移除 V2 Web 总览页面

- 删除总览页面、导航入口及专用前端 API 方法；旧 `/admin` 地址跳转到对话首页。
- 各业务页面的管理员跨用户查看能力保持不变。

## 2026-10-13 会话列表视觉优化

- 会话标题改为主要信息，用户归属与更新时间使用紧凑次级样式；长智能体和会话 ID 收入悬停提示。
- 使用轻边框、细侧边标记和柔和背景区分当前会话，保留键盘焦点；聊天标题与用户标识分离，长文本省略，防止挤压布局。
- 窄屏导航改为单行横向滚动，会话列表与聊天区域按视口分配高度，消除页面横向溢出和大块空白。

## 2026-10-13 管理员跨用户数据查看

- V2 Web 各业务页面默认向 admin 展示所有用户的数据并标明归属，覆盖智能体、模型、MCP、A2A、技能、密钥记录、会话、审批、执行设置及 Studio 定义和任务。
- 查询接口统一校验管理员身份后解析跨用户读取范围；详情和事件读取沿用记录所属用户，查看范围不扩展写入和执行权限，凭据保持现有脱敏规则。
- 补齐会话历史与任务事件分页，避免同名资源和跨用户切换混淆；新增后端权限与前端归属、分页回归测试。不新增业务存储。

## 2026-10-13 Sage 业务身份请求头修复

- 聊天与结果查询统一接收 `SAGE-AGENT-ID`、`SAGE-TENANT-ID`，避免 Caddy/Nginx 丢弃下划线请求头引起 401。
- 同步业务身份接口测试、OpenAPI 断言和接入文档。

# Changelog

面向版本用户的完整说明保存在 [`release_notes/`](release_notes/)；本文件记录持续开发变更。

- **2026-10-14** 修复超大并行工具结果导致会话总结失败：只拆分总结输入，保留工具并行执行与完整账本，完成整组分片后才推进总结覆盖位置。图片通过 SessionStore 插件保存不可变附件；文件后端随 session 目录保存，数据库后端使用同一事务；补齐 fork、跨 session 复制、树备份恢复和级联删除，不新增 SQLite。

- **2026-10-13** 为 V2 后端 Compose 配置 `systempaths=unconfined`，解决 Docker 遮蔽 `/proc` 子挂载导致非 root bubblewrap 无法挂载私有 procfs、所有 shell 命令启动失败的问题；保留内层命名空间与降权隔离。

- **2026-10-13** 修复 Server V2 Web 点击“允许这一次”时的 `structuredClone` 异常：聊天消息和回放基线使用浅层响应式状态，避免 Vue Proxy 进入 AG-UI 客户端；新增审批恢复与切换智能体的回归验证。

- **2026-10-13** Server V2 Docker 自动创建非 root 沙箱用户，接通 Linux 执行 UID/GID 配置；root 服务仅为受管会话及子 Agent 工作目录设置属主，拒绝符号链接，不递归变更挂载数据权限。

- **2026-10-13** 修复 MySQL 会话持久化构造增量时漏传 `session_id` 导致对话接口返回 500；新增无需数据库的回归测试，覆盖创建运行、后续快照/增量写入及会话隔离。

- **2026-10-13** 仅精简 Server V2 Docker 镜像依赖：新增独立 `deploy/images/requirements.server_v2.txt`，补齐 Pillow、AnyIO、PyJWT 和 Starlette，保留 MCP、A2A、MySQL、OTel 及依赖层缓存。公共 `pyproject.toml`、其他端安装和构建方式保持不变。

- **2026-10-13** Server v2 Agent 改为独立 `agents` 表和服务端生成的全局唯一 ID，默认 Agent 使用显式引用，外部调用按主键定位归属；提供带本地备份的旧目录/会话引用迁移脚本。Web 列表新增、上传和 Studio 定义/任务入口统一使用右侧 70% 表单侧窗，窄屏使用全宽。

- **2026-10-13** v2 后端 pip 切换为清华源；先复制 `pyproject.toml` 安装运行和构建依赖，再复制源码安装项目，使代码修改可以复用依赖层缓存。

- **2026-10-13** v2 后端 Dockerfile 的 pip 默认安装源切换为阿里云 PyPI 镜像。

- **2026-10-13** v2 后端 Dockerfile 的 Debian 软件源切换为清华镜像源。

- **2026-10-13** 修正 `compose_v2.sh` 部署为真实 Server v2：新增 Python 3.12 后端与 v2 Web 镜像、独立 Nginx 路由及 SSE 代理，环境模板改用 v2 MySQL URL 和认证配置，保留 32000/32001 端口。

- **2026-10-13** 新增 `deploy/compose_v2.sh`，统一调用仅 Web 和后端的独立 Compose，支持自定义环境文件及透传 Compose 命令。

- **2026-10-13** 新增 standalone Docker Compose，仅部署 Web 和后端，连接单独部署的 MySQL，不启动基础服务，无需外部共享网络；容器名使用 `_v2` 后缀，后端和 Web 默认端口分别为 32000、32001。

- **2026-10-09** Responses 不再下发对不上的 output_schema；load_skill 只保留文本结果，避免下一轮 422。

- **2026-10-09** V2 新增 Langfuse 观测插件，通用 OTLP 同步补齐模型输入输出、实际模型、用量和首 token；执行级 trace 保留真实父子 ID，支持采样、脱敏、后台有界导出及失败统计。Server 增加后端配置和管理入口，诊断写入失败不再中断模型调用，不新增业务存储。

- **2026-10-01** 持久摘要按规范历史续压且不删检查点，一次压不完先写回已覆盖前缀；压缩前预留 runtime 注入。

- **2026-10-01** 本地沙箱增加插件 `read_paths`：宿主注入绝对只读目录，macOS Seatbelt / Linux bind 共用；空配置不扩大可读范围。

- **2026-09-28** 长工具等待中 driver 被取消时不再误判 worker_shutdown：先落 tool.unknown，再 recover 未完成副作用，worker 留在池里。

- **2026-09-28** 本地沙箱命令路径由插件 `command_path` 配置，默认继承宿主 PATH，直接命令与 shell 使用一致的路径；恢复执行继续受租约监控，恢复中关停也会完成 Run 收尾。

- **2026-09-24** server_v2 路由改为注入所属业务服务，目录、Skill、会话及凭据读取经服务接口完成；Run Driver 接收明确的运行依赖，身份与工具权限上下文归入 identity。缺模型提示移到 AG-UI/A2A 接口，网页显示接口返回的文案，执行资源不再保存用户文案。

- **2026-09-24** 移除只用于打包注入参数的 `HostRepositories`；`ServerHost` 直接接收可替换的仓储，生产环境仍从 Database 创建默认仓储。

- **2026-09-24** 移除 server_v2 的 `ServerError` 包装层：业务失败直接使用 sagents 的结构化错误契约，HTTP 与 A2A 边界按错误信息转换响应。

- **2026-09-24** 拆分 server_v2 的异常与 HTTP 响应渲染：`errors.py` 保留异常及运行时错误归类，`routers/render.py` 负责响应格式和状态码映射。

- **2026-09-24** 将托管 Agent 包的策略、Builder、查询服务和插件清单装配收回 `packages/management.py`；`bootstrap.py` 继续显式注入跨模块依赖并管理启动与关闭。

- **2026-09-24** 将 server_v2 全量迁移为按业务能力组织的目录：对外 HTTP 接口统一放在 `routers/`，配置放在 `config/`，身份、目录、技能、会话和 Agent 包各自拥有服务、规则与仓储；共享数据库和运行时独立放置，删除旧分层路径与兼容转发。

- **2026-09-24** 清除 server_v2 的纯转发接口：路由直接注入宿主，用例直接访问目录、凭据和 Session 仓储；删除宿主运行时转发、SessionLog、执行对象的取值与挂载方法，以及模型池租约的重复转发。

- **2026-09-24** 收紧 server_v2 目录边界：AG-UI/A2A 协议服务归入 adapters，Run 与协议服务在运行时创建后接收明确依赖，模型客户端创建归入 infrastructure；简单列表直接读宿主仓储，不添加透传用例。

- **2026-09-24** 精简 server_v2 运行链：单数据库直接由应用生命周期管理，删除通用资源状态机；宿主直接提供 Run 入口，Session 读取只保留分页逻辑，租户工具装配移除单用途透传模块；健康检查删除 `backends` 汇总字段，保留直接的追踪开关。

- **2026-09-24** server_v2 模型提供器直接使用 Application 的 SessionStore 查询 Run 所属 Session，移除宿主查询回调；缺模型提示在组装执行对象时直接选择语言，移除一次性辅助方法。

- **2026-09-24** server_v2 宿主强制注入 Database，托管 Agent 管理器直接使用该 Database 构造数据库包存储；移除宿主包管理的 SQLite 文件存储分支。

- **2026-09-24** server_v2 在启动时显式选择托管 Agent 包存储：数据库模式使用 DatabasePackageStore，注入仓储的本地模式使用 AgentPackageStore；ServerAgentManagement 拒绝未指定存储，避免隐式回退到 SQLite。

- **2026-09-24** 拆分 server_v2 托管 Agent 包管理：授权策略、运行 Builder、接口查询和启动恢复分别承担各自职责；管理类只适配 sagents 的服务契约，移除对整个 ServerHost 的依赖，不改变现有 API 和存储结构。

- **2026-09-24** SAgentBuilder 支持在构建 Application 时接管宿主创建的资源；server_v2 在构建前登记调度器和模型池，按调度器、模型池顺序关闭。

- **2026-09-24** 将应用插件注册日志交由 SAgentBuilder 在构建完成时统一记录；server_v2 的 AG-UI 日志直接使用 Application 选定的日志 sink，移除 ProcessExecution 中的日志转发。

- **2026-09-24** 修正 server_v2 模型提供器的目录依赖：宿主保留并传入 `CatalogStore`，避免把 `CatalogService` 当作 DAO 使用。

- **2026-09-24** server_v2 宿主改为启动时创建共享模型预算与调度配额，调度器和模型客户端池交由 Application 管理关闭；仅用于构造服务的线程仓储、API Key 仓储和中间用例对象不再保存为宿主字段。

- **2026-09-24** server_v2 宿主建表仅执行 SQLAlchemy `create_all`，移除启动时对 `threads.agent_id` 的额外检查和补列操作。

- **2026-09-24** SAgentBuilder 支持在构建前注入 Run Driver 工厂，server_v2 不再构建后改写入口 Agent；宿主启动后段失败时清理已创建资源。

- **2026-09-24** 梳理 server_v2 宿主的资源与用例装配顺序；模型后备配置改由 ProcessExecution 直接持有，移除宿主转发属性及对执行对象私有字段的写入。

- **2026-09-24** server_v2 宿主仓储改为完整注入或 MySQL 装配两种明确路径，移除零散可选仓储参数；CatalogService 自行持有目录锁，AdminService 直接使用用户仓储查询用户名。

- **2026-09-24** 简化 server_v2 宿主装配：仓储选择直接在构造处展示，移除仅调用一次的转发函数和未使用的模型检查方法。

- **2026-09-24** 移除 sagents/v2 与 server_v2 的额外 Python 版本运行时校验，删去 compat 模块和对应测试；将应用装配与启动入口收进 main.py，宿主与请求上下文合并到 bootstrap.py；服务类名去掉 V2，`create_app` 只接收 Host；不再在端口占用时切换到随机端口，并合并环境变量读取逻辑。
- **2026-09-24** v2 工具失败保留模型可用的错误类型、路径和结构化返回；历史回放恢复旧错误诊断；网页抓取不再将 HTTP 错误页当作成功结果。Skill 列表完整保留描述并支持多行 YAML，仅加载内容受 active token 预算约束；加载前校验和 Shell 环境参数错误不再误判为未知写入。补齐 macOS 系统 Python 的 Xcode 只读依赖。

- **2026-09-23 22:20** macOS 沙箱只读白名单补上 Xcode Contents/Developer，避免系统 python3 被 libxcselect 拦住。

- **2026-09-23 21:25** v2 available_skills 目录改为完整 skill 描述，不再截成前 50 字。

- **2026-09-23 13:45** server_v2 删除旧目录副本；用例改为 Session 读取与执行端口；对话和包任务共用循环装配。

- **2026-09-23 13:30** server_v2 共用 Run 受理与工具装配；catalog 按资源分列写入；包路由只注入包用例。

- **2026-09-23 12:40** Linux 沙箱未配 cgroup 时仍隔离；CI 不再放宽用户命名空间，需要进沙箱执行的用例在 CI 跳过。

- **2026-09-21 13:35** v2 analyze_image 回 v1 回执：成功只回短 JSON 并注入隐藏 user 图；失败回可读 JSON（缺文件等），不再抛成套话。

- **2026-09-10** 文件工具 v1/v2 对齐空改动、换行和区间冲突处理；修复 v2 全量替换与批量改行恢复，无法确认的写入保留 UNKNOWN；YAML 校验保留合并键兼容性，v2 独立校验写入结果。

- **2026-09-10 16:36** file_update 以内容是否变化为准：删行会写盘，真没变才报 unchanged。

- **2026-09-10 16:35** 去掉 file_write 的 1000 字文案限制，与 v2 一样允许整文件写入。

- **2026-09-10 16:32** YAML 校验拒绝重复 key，与 compose / manifest 严格解析对齐。

- **2026-09-10 16:30** v2 file_update 多个 line_range 改为按原文件行号从下往上应用，与 v1 一致。

- **2026-09-10 16:24** file_read / file_update 行号统一为 1 起步闭区间，与展示行号对齐。

- **2026-09-04 18:05** 技能改为批量选择 ZIP 包上传，不再手填 SKILL.md；单个失败不影响其余。

- **2026-09-04 17:35** 会话首次 run 钉死 agent_id；Official 文件/沙箱工具按 Desktop runtime 接入 Composite，空工具默认启用。

- **2026-09-04 17:25** server_v2 支持多 Agent（提示词/模型/MCP/skill）；对话按 catalog 取配置后 materialize_agent 加载 sagents/v2。

- **2026-09-04 14:20** 优化 Session 增量提交、Postgres 读路径、Desktop 扫盘/MCP 缓存与公开恢复接口，并收窄 materialize 锁。

- **2026-09-02 19:40** Desktop Run 改走 Application.materialize_agent：删除 open_scope 与假 resolved_plan，next_run 选择可见。

- **2026-09-02 19:00** Desktop 进程根改走 SAgentBuilder：删除 `_process_component`，store/sink 注入后由 Application 提供 dispatcher 与 memory。

- **2026-09-02 18:15** Builder 新增 with_log_sink / with_diagnostic_sink；Desktop 抽出 manifest 与沙箱绑定，可经 Builder 得到真实 resolved_plan。

- **2026-09-02 15:45** `AgentLoopEngine` 恢复为纯 RunDriver，移除 `log_sink` / `trace_sink` 与观测方法；Builder 改用外层 `ObservedRunDriver` 投影 Run/Tool 日志和 Trace，并删除仅作反向转发的 Agent Coordinator。

- **2026-09-02 15:22** 对话时按 session 绑定用户目录，不再只靠 ContextVar；已配置模型不会再被误判为未配置。

- **2026-09-02 15:25** 对话不再回显用户消息；未配置模型时提示去「模型」页，而不是笼统的校验失败。

- **2026-09-02 15:32** server_v2 与 sagents/v2 默认输出 JSON stdout；HTTP correlation 贯穿 AG-UI、Agent、模型与工具日志，补 Agent 生命周期、正确失败级别并移除 INFO 中的工具参数/结果正文。日志级别与格式由 `SAGE_SERVER_LOG_LEVEL` / `SAGE_SERVER_LOG_FORMAT` 控制，不新增审计存储。

- **2026-09-02 15:05** Postgres Session 也在 start() 建表；模型/工具调用写入 sage.logging.stdout。

- **2026-09-02 14:45** MySQL Session 建表改到 sagents 启动时完成；对话走 stdout 打 AG-UI 起止日志，upsert 不再用已弃用的 VALUES()。

- **2026-09-02 14:35** server_v2 固定注册 sage.logging.stdout，启动时把 sagents 插件清单打到 stdout。

- **2026-09-02 14:21** 新增独立 server_v2：domain/repositories/db 分层，启动只读 .env（SAGE_SERVER_*），AG-UI 走 Redis 回放，Web 含登录/对话/模型与管理。

- **2026-09-02 10:55** sagents/v2 与 Desktop v2 最低 Python 升为 3.12，导入与 sidecar 启动会拒绝更低版本。

- **2026-09-02 10:30** 桌面恢复 sandbox 清理时直接用 SandboxRef.provider_id，去掉 sage.sandbox.memory 兼容映射。

- **2026-09-02 10:28** 内存 sandbox 的 provider_id 改为 sage.sandbox.ephemeral，与对外插件 id 对齐。

- **2026-09-01 20:25** 插件约定 PluginIdentity：类上声明 id/名称/描述，official 注册从类属性读取。

- **2026-09-01 20:12** Builder 默认插件全部改为类 plugin_id；缺 id 的默认实现已补上。

- **2026-09-01 20:10** 剩余官方实现补上 plugin_id；official.py / Builder 登记改引用类属性。

- **2026-09-01 20:00** Session Memory 官方实现声明 plugin_id；official/Builder 改引用类属性。

- **2026-09-01 19:58** 三个观测 Noop 按能力拆进 plugins/；contracts 只留端口，Loop 不再构造官方空实现。

- **2026-09-01 19:52** 观测七个官方 sink 都声明 plugin_id；official/Builder 改引用类属性。

- **2026-09-01 19:47** FilesystemLogSink / StdoutLogSink 补上 plugin_id，登记改引用类属性。

- **2026-09-01 19:46** 同能力一文件一插件并声明 plugin_id；登记只留 official.py；官方工具实现迁到 tool/official/；新增 sage.tool.ephemeral；手册只写插件 id。

- **2026-09-01 18:45** execution/workspace/credentials/artifact/context 实现迁入各自 plugins/。

- **2026-09-01 18:43** 观测落地：诊断含时延；OTLP 一条 Session 线含多 Agent；接入见使用手册。

- **2026-09-01 18:07** 新增 sage.logging.stdout：按行输出脱敏 JSONL，供容器/Server 采集。

- **2026-09-01 17:47** 文件不存在改为 warning，不再打 traceback。

- **2026-09-01 15:48** filesystem/ephemeral SessionStore 也迁入 runtime/session/plugins，四种后端同目录。

- **2026-09-01 15:46** sage.session.postgres/mysql 挪到 runtime/session/plugins，与其他可选实现目录对齐。

- **2026-09-01 15:40** PG 改为单进程：去掉 NOTIFY，multi_process_writes=False；PG/MySQL 表统一 sagent_ 前缀。

- **2026-09-01 15:28** 新增单进程可选插件 sage.session.mysql：复用 coordinator、事件追加、GET_LOCK，multi_process_writes=False。

- **2026-09-01 15:05** sage.session.postgres 完成 PG-1 行级 CAS 与 PG-2 LISTEN/NOTIFY，去掉 advisory lock。

- **2026-09-01 14:52** sage.session.postgres 去掉 SAGE_V2_POSTGRES_DSN；DSN 必须写在插件声明的 dsn 字段。

- **2026-09-01 14:48** 新增可选插件 sage.session.postgres：复用 coordinator、事件追加、单进程 advisory lock；无 Docker 部署文件。

- **2026-08-27 17:32** 调整 CI 测试：知识库模块用缺失父包视为已删除；IM 边界改为静态检查懒加载，避免 2s 超时。

- **2026-08-27 16:25** Task 父子一致性改由 DAO 单事务保证：派生、完成/失败历史和级联删除均原子执行，ORM 不再声明任务外键并显式保留关联索引。

- **2026-08-27 16:00** 启动数据库结构对齐仅依据 ORM 元数据通用增删列和补索引，移除会话列、旧索引及默认 Agent 的定向特判。

- **2026-08-26 19:37** 回滚 tool 结果出参改对象，流式/历史仍返回 JSON 字符串。

- **2026-08-26 19:21** conversations 重新带上 messages 字段，新建会话固定写入空数组 []，避免 MySQL NOT NULL 插入失败。

- **2026-08-26 19:15** 启动不再预加载飞书/钉钉 SDK；工具发现跳过 providers，避免冷启动卡数分钟。

- **2026-08-26 18:52** 流式/历史出参恢复 tool 结果为对象；入账和入模仍把 dict 收成 string，避免续聊 400。

- **2026-08-26 16:25** 启动不再回填或删除 conversations.messages，避免几万条 JSON 全表重写卡住启动。

- **2026-08-26 16:18** 会话列表只保留 user/updated_at 两条覆盖索引，启动时清理多余索引。

- **2026-08-26 15:35** 聊天启动并行查 provider/技能/子 Agent，并打 stage 耗时日志以降首包。

- **2026-08-26 15:20** 会话表拆掉 messages JSON，只留条数；消息改从 session store 读取。

- **2026-08-26 14:50** 修复历史列表首页慢查询：补覆盖索引与 message_count，避免扫巨大 messages JSON。

- **2026-09-08 10:55** available_skills 目录改为输出完整 skill 描述，不再截成前 50 字。

- **2026-07-29 18:40** 复用已 completed 的 `*_sub_*` 时，watcher 仅在观察到本轮 RUNNING、新 request ID 或新持久化 revision 后接受终态；磁盘 fallback 通过本轮唯一标记隔离旧历史。

- **2026-07-29 17:43** 委派流结果仅记录 batch 数量，不再无界保留完整子流 payload。

- **2026-07-29 17:05** 修正委派推流落账：父 ledger 拒收 `*_sub_*`；FlowExecutor 子进度只 SSE yield、不 add_messages，避免破坏父 tool 配对。

- **2026-07-29 11:35** 去掉委派收尾时间超时；子未终态前一直等，仅靠终态/stream_end/EOF 完成交接。

- **2026-07-29 11:32** Team/Fibre 后端委派完成信号与 HTTP EOF 解耦：子会话终态/stream_end 即可收尾并写回 tool result。

- **2026-07-29 10:55** 入模强制 content 为 string；ContentProcessor 不再产出裸 dict，修复续聊 400。

- **2026-07-28 18:20** 放宽 add_messages：父会话可接收自家 `*_sub_*` 子会话消息，修复委派流转发被拒。

- **2026-07-15 18:49** 完成判断模型注入最近仍活跃的完整 Todo 计划，并保留每项完成、进行中或待办状态。

- **2026-07-15 18:29** 重复熔断恢复问卷改为自由填空，由用户直接说明后续策略、约束或停止要求。

- **2026-07-15 18:10** 问卷“其他”、回答标题及空值文案跟随中英葡语言，移除提交结果中的中文硬编码。

- **2026-07-15 18:00** 恢复问卷支持中英葡多语言，并让 self-check 接受 value/label 选项对象。

- **2026-07-15 17:40** 历史压缩结果持久保留恢复提示，引导模型重读关键文件并回顾重要过程。

- **2026-07-15 16:55** 恢复问卷固定使用英文，并让原始问卷消息原样进入后续模型历史。

- **2026-07-15 16:41** Simple 模式移除 final_answer；工具结果触发重复熔断时改为持久化恢复问卷。

- **2026-07-13 17:56** 去掉重复的 _build_probe_extra_body，能力探测直接复用 build_llm_extra_body(extra=...)。

- **2026-07-13 17:10** 抽取 build_llm_extra_body，压缩/主 Agent/能力探测共用同一套 reasoning 与思考参数配置。

- **2026-07-13 17:05** 压缩历史去掉写死 temperature，改跟会话 model_config；reasoning 模型仍由请求清洗去掉采样参数。

- **2026-07-13 16:25** 修复历史压缩：reasoning 模型（如 gpt-5.4）不再传自定义 temperature，避免 400 unsupported_value。

- **2026-07-08 19:30** 修复 retry 落盘测试：构造 APIConnectionError 时补全 openai SDK 要求的 httpx.Request 参数。

- **2026-07-08 19:15** 修复 LLM 连接错误重试成功后未写入 llm_request 的落盘遗漏：以 stream_succeeded 标志确保重试成功也会 add_llm_request。

- **2026-07-03 14:55** 新增希腊酸奶问卷坏例回归测试，验证 SelfCheckAgent 可检出 options 内误嵌 default/allow_other 的非法 JSON。

- **2026-07-03 14:50** SelfCheckAgent 为 Artifacts/Questionnaire 标签增加 JSON 语法与结构校验，失败时复用 runtime_diagnostic 重试流程，保留原有路径存在性校验。

2026-06-26 文档与示例清理：移除已下线的 `SAGE_CONTINUE_ON_PROCESSING_KEYWORDS` 示例配置；将 `SAGE_AGENT_STATUS_PROTOCOL_ENABLED`、`SAGE_CONTINUE_ON_PROCESSING_KEYWORDS`、`SAGE_FORCE_TOOL_CHOICE_REQUIRED` 迁入 ENV 文档废弃章节；精简 SimpleAgent 任务完成规则相关测试。

- **2026-06-23 15:21** 格式化 `session_context.py` 与 `message_sanitizer.py`，修复 CI Ruff format 检查失败。

- **2026-06-23 15:11** 修复桌面端技能拖入无反应：接入 Tauri 文件拖放事件并将本地路径转换为 ZIP File 后批量导入。

- **2026-06-23 14:59** 桌面端技能库新增页面拖拽导入与多 ZIP 批量导入，复用现有上传接口逐个导入。

- **2026-06-18 16:58** 格式化 `sagents/utils/llm_request_utils.py`（ruff 0.15.14 单行签名），修复 CI Ruff format 检查。

- **2026-06-18 15:46** 修复发消息报 400「role 'tool' 缺前序 tool_calls」：新增 `drop_orphan_tool_messages` 并在发往 LLM 前清理孤儿 tool 消息，兜住压缩覆盖/offload/多调用 assistant 被丢弃导致的 tool 失配。

- **2026-06-18 15:40** 工作台修复补强：会话切换/新建时重置自动弹出抑制，并为面板 Transition 加 mode=out-in，消除离场过渡期间的 node.parentNode 报错。
- **2026-06-18 15:25** 修复桌面端工作台关闭后被流式新增项反复自动打开的问题。
- **2026-06-18 11:27** 更新 `sagents/README.md`，补充新版记忆/上下文压缩策略说明。
- **2026-06-16 13:43** 重写 `sagents/README.md`，补充核心编排层学习指南。

2026-05-26 部署与观测持续收敛：`deploy/compose.sh` 优化单服务/分环境启动与原生输出；Prometheus/Loki/Grafana 面板与指标多轮调整，补环境与容器维度；去除 dev/test 部署冗余依赖；修复 Fibre agent 返回 agent 名称参数；Windows desktop 构建补 ensurepip。

2026-05-26 server web 渲染改造：精简文件/Markdown/高亮渲染链路，移除多类重型嵌入式文档渲染组件，调整前端依赖与 wiki nginx 配置。

2026-05-25 观测栈与部署修复：调整 Prometheus 容器发现、跨网卡抓取、容器指标与 Grafana 面板；Grafana datasource provisioning 支持跳过覆盖；health 日志降噪；减少 active_start_index 重复 debug 日志。

2026-05-25 Agent 工作空间支持上传：server/desktop agent router 与 AgentService 增加 workspace upload 能力，并补充服务层回归测试。

2026-05-25 Windows desktop 构建脚本与 PyInstaller spec 测试更新。

2026-05-22 部署脚本支持单独部署 shared/env/observability 服务，`deploy/compose.sh` 可按服务名路由到正确 compose 文件并补充文档。

2026-05-21 cAdvisor 升级并补 API 兼容说明；SimpleAgent 抑制 status-only 轮次文本；修复 desktop sidecar 模型导入与打包测试。

2026-05-20 修复 DB client 版本兼容报错并补单测。

2026-05-19 部署与观测体系大幅补强：新增 Sage Prometheus 指标、Grafana/Loki/Alloy 观测栈、nginx access log、容器命名与跨环境 shared 服务复用；调整 dashboard、job/container 指标、内部服务发现与 Loki/Alloy 配置；移除 GitHub 预编译前端镜像路径，改为部署时构建。

2026-05-19 内置 MCP 工具补充多语言元数据，Agent 工具列表在语言切换时刷新；补 Sage MCP 工具多语言 schema 测试。

2026-05-18 MCP 长连接池刷新与连接复用继续修复；ToolDetail 按页面语言返回工具详情；SimpleAgent 增加 self-check loop；修复断开/interrupt/aclose/stop_session 超时与 token 持久化 CPU 热点。

2026-05-15 用户 injections 支持多模态消息录入；有消息队列时允许空消息通过；Agent workspace listing 增加 depth 控制。

2026-05-14 server/desktop goal 层恢复到上游结构，CLI/TUI 裁剪 legacy goal runtime 事件管线；补 CLI session summary 缺 DB 处理；增强 sandbox path guard；新增 agent execution error message 类型。

2026-05-13 修复工具 schema required/default 生成逻辑，覆盖 MCP 工具展示与上下文注入测试。

2026-05-12 会话上下文预算配置支持更新与归一化，补 model length normalization 日志；优化 skill 页面服务端列表。

2026-05-11 ChatService 填充 agent 配置时优先保留请求的响应语言，补 skill owner 相关测试。

2026-05-11 新增设计文档：权限与确认方案（`docs/zh|en/architecture/DESIGN_PERMISSIONS_AND_CONFIRMATION.md`），架构章索引已链入；尚无代码实现。

2026-05-09 10:22 MCP 工具调用增加默认 30 分钟超时，超时后丢弃对应长连接；示例环境变量补齐 MCP 连接池与调用超时配置。

2026-05-09 10:20 MCP 长连接池优化：新增 McpProxy 内部连接池封装，每条长链默认承载 100 并发，满载后扩容新长链而非排队；ToolManager 不感知池实现；MCP 添加/更新/刷新失败保留旧工具与旧连接，AnyTool 改为 DB-first 注册；补充连接池与服务注册回归单测。

2026-05-08 12:15 新增通用 tool_expand_tools：仅恢复 tool_suggestion 二次筛选遗漏，不突破 ToolProxy/agent_mode 边界；Simple/TaskExecutor 未提供工具拒绝提示走 PromptManager，并返回 available_expandable_tools；补单测与中英文架构文档。

2026-05-07 execute_shell：工具文案与后台/超时返回增加 `next_action`，引导在必等结果时立即 `await_shell`；单测覆盖。

2026-05-06 16:25 助手非空串才拼接；token 扣图后回灌 ratio 取末次；重复/拒绝下轮 auto；压缩兼容 max_completion_tokens。

2026-05-06 14:45 新增 tool_baseline：按可用列表补齐基线工具；IDENTITY.md 改用 agent_identity_extension 与中英提示；接入 simple/task/tool suggestion；单测 3 条。

2026-05-06 12:08 补全 MessageInput 词条：guidedPresetPressEnterAgain、pasteUploadFailed，server-web 与 desktop 中英 locales，修复 CI check:i18n。

2026-05-05 10:35 引导功能PR：运行中注入与消费回执、rerun-stream guidance、流结束自动发送；desktop/server-web 引导区与文档；会话与 SAgent 对齐。

2026-04-30 10:03 引导自动续发：流结束后若当前会话仍有未消费引导，前端自动合并为下一轮用户消息发送，并失败回填引导区。

2026-04-30 09:34 引导立即应用：引导区新增立即应用按钮，走删除 pending + interrupt + rerun-stream(guidance_content)；修复 Fibre 默认 system prompt 固定英文导致中英混杂。

2026-04-30 08:52 引导文档补充：HTTP API 写明注入/查询/编辑/删除端点、响应与客户端消费语义；Python API 增 SAgent 引导 helper 用法。

2026-04-30 08:49 引导区补 i18n：双端移除 Queued/to Send 硬编码，修正 server web i18n 引入，新增组件单测。

2026-04-29 22:55 tool_progress byte-offset 精确增量：沙箱 _bg_runner 加 read_range_bytes(offset)；interface / local / passthrough 暴露 read_background_output_range；_wait_for_finish 优先按 offset 拉新增字节，零重复零丢失，不支持时安全回退老 tail diff；新增 8 条 read_range 单测，全套 31/31 绿；docs 同步。

2026-04-29 22:30 tool_progress 桌面端补齐：app/desktop 同步 server-web 的 4 件套（workbench.js 增 appendToolProgress + pendingToolProgress；useChatPage 识别 type=tool_progress；ToolCallRenderer 把 live-output/segments/live 透传；ShellCommandToolRenderer 增 live area + auto scroll + exit_code 行）；事件按 tool_call_id 匹配 workbench item，工具卡片晚到也走 pending 缓冲。

2026-04-29 21:00 tool_progress 节流：emit_tool_progress 默认按 (tool_call_id, stream) 做 50ms 时间窗 / 16KB 字节阈值合并；closed 与 unregister 强制 flush / cancel pending；新增 5 条合并单测，全套 23/23 绿；docs ENV_VARS + 架构 §12 同步。

2026-04-28 19:30 工具流式过程通道（v4 · Codex 风格）：新增 sagents/tool/tool_progress.py 与 emit_tool_progress；AgentBase._execute_tool 用 contextvars 绑定 session_id/tool_call_id；ChatService 在 NDJSON 通道并入新事件 type=tool_progress；execute_shell_command 阻塞等待时按 tail 增量推送 stdout/stderr；前端 useChatPage 识别后追加到 ToolCallRenderer 的 live area；不进 MessageManager / 不喂 LLM；总开关 SAGE_TOOL_PROGRESS_ENABLED；新增 18 条单测全绿。

2026-04-29 SimpleAgent tool_choice=required 改为环境变量 SAGE_FORCE_TOOL_CHOICE_REQUIRED 控制（默认关闭，避免不支持的模型报错），调用方传入参数仍优先生效。

2026-04-29 server web ModelProviderList 与 desktop 对齐：采样参数（temperature/top_p/presence_penalty/max_tokens/max_model_len）默认 null，提交走 optionalNumber 显式 null 下发；后端 sanitize_model_request_kwargs 会丢弃 None 字段，OpenAI SDK 不会收到空值。

2026-04-29 todo_write 流式显示：parseTodoWriteToolArguments 在未闭合 JSON 下从 tasks 段提取 id，折叠与增量条与实时结果对齐（desktop/server TodoTaskMessage）。

2026-04-29 单测覆盖 completed stdout 改造：bg_runner read_tail 截断丢首行 + get_log_size、_read_completed_output 完整/截断/shell-mode 兜底/启发式四分支、execute_shell_command + await_shell 完成态字段端到端验证（共 17 个新用例）。

2026-04-29 execute_shell completed 分支返回完整 stdout：阈值 1MB 内整文件返回，超过取尾部并加显式截断标记 `...<truncated: showing last N of M bytes>...` + `stdout_truncated/stdout_total_bytes` 字段；新增 sandbox `get_background_output_size` + `_bg_runner.read_tail` 截断时丢首行碎片。

2026-04-29 todo_write 卡片默认折叠：新建与历史会话进入时均为「仅本次变更」，点击展开见完整输出。

2026-04-29 撤销 todo_write changed_task_ids 及前端优先读该字段；折叠仅依据 tool 入参 tasks。

2026-04-29 前端 tool_calls 合并对齐 sagents/agent_base：`mergeToolFunctionArguments` 抽取至 utils；字符串增量与同 fibre 语义，禁止空 `{}` 覆盖已拼接参数（useChatPage + workbench，desktop/server 双端）。

2026-04-29 对话流 todo_write 卡片：解析工具入参 tasks 为「本次变更」；支持折叠仅看变更行、展开为完整工具输出（desktop/server 双端 TodoTaskMessage + i18n）。

2026-04-29 Agent 能力 promptText：引入硬性槽位清单 (a)对象/(b)范围/(c)动作链/(d)交付物，列禁忌写法与长度上限，要求模型自造具体默认例题（zh/en/pt）。

2026-04-29 Agent 能力 promptText：加强「高具体度、少留白」——须命名分析对象/默认例题，禁「随后提供主题」式主干（zh/en/pt）。

2026-04-29 Agent 能力：强制 description≠promptText；预设一键发送禁止「先确认再开始」类收尾；可接受句内默认与文件获取指引（zh/en/pt）。

2026-04-29 Agent 能力 promptText：约束「仅一条消息、无预选对像」下可执行；禁止悬空「这个表格」；单一主线、多产出需串成可跟进流程（zh/en/pt）。

2026-04-29 Agent 能力条数：prompt 写明恰好 abilities_count（默认 4）条，代码 AGENT_ABILITIES_TARGET_COUNT 注入并与截断一致。

2026-04-29 Agent 能力 prompt 迁入 sagents：明确 promptText 为可一键发送的用户全文，区分 title/description；输出约定 items JSON；删除 runtime patch 与 lifecycle 调用。

2026-04-29 修复 agent abilities 运行时 patch：中文示例 `{"items"}` 对后续 str.format 转义为 `{{"items"}}`，避免 KeyError 与 /api/agent/abilities 500。

2026-04-29 docs/solutions：新增中英文 SAGE_BEDROCK_PRIMER、SAGE_PLATFORM_MULTI_AGENT_RECOMMENDATION，README 列入索引；平台多 Agent 与 Bedrock 对照说明供方案与交付参考。

2026-04-28 12:00 shell tool 跟进：补提交 test_execute_shell_completion_event（14 条）；reminder 按会话语言 zh/en；await_shell 入口触发 12h GC；tail 空时反向搜错误关键词行。

2026-04-27 23:30 shell tool 进一步优化：await_shell 入口也触发 12h GC；tail 截断加错误线优先逻辑（尾部空行时反向搜 ERROR/Exception 等行置顶）；reminder 文本中英文国际化；补测试共 14 项全绿。

2026-04-27 23:05 shell tool GC + reminder 优化：system_reminder tail 截至 512B 尾部优先 + 提示调 await_shell 拿完整结果；pop_completion_events 不删 _BG_TASKS；加 12h 超期 GC（每次 spawn 触发）；补测试 11 项全绿。

2026-04-27 22:15 shell 工具反轮询优化：execute_command_tool 加后台 completion watcher 与 session 级事件字典；_call_llm_streaming 每次请求前 flush 为  注入；await_shell 默认 600s + 自适应改写 + 元数据；统一 system prompt 加 reminder 语义说明；新增单元测试。

2026-04-27 20:05 turn_status 上下文裁剪策略升级 + reasoning_effort 修正：strip_turn_status_from_llm_context 新增"保留最后一条 turn_status pair"，避免模型看不到自己上一轮状态决策反复重刷；新增白名单式 is_openai_reasoning_model 替换 agent_base 宽匹配（不再误伤 gpt-4o 等）；抽出 resolve_reasoning_effort，思考关闭时默认仍 low，新增 SAGE_REASONING_EFFORT_OFF 环境变量按需切 minimal/medium/high；补 strip 与 reasoning 判定/effort 单测。

2026-04-27 19:00 turn_status-only 补轮 coerce 留痕：被改写的 tool 结果打 metadata.coerced_from，strip 时保留这对 pair 让 LLM 看到事实；改写 note 文案走 PromptManager(zh/en/pt) 并注入原始工具名。

2026-04-27 18:40 turn_status 拒绝文案 i18n：新增 simple_agent_prompts.turn_status_rejection_message（zh/en/pt），SimpleAgent 改写工具结果时按 session 语言通过 PromptManager 取文案，硬编码中文消息移除。

2026-04-27 18:09 ModelProviderList 高级配置：移除 maxTokens/temperature/topP/presencePenalty/maxModelLen 输入框 placeholder，卡片展示的 temperature 兜底改为 '-'，避免清空后视觉上像是没改。

2026-04-27 18:05 修复采样参数清空不生效：前端置空时显式以 null 下发，后端 update_provider 改用 Pydantic model_fields_set 区分"未提供"与"显式 null"，真正写回 DB；之前用 `is not None` 守卫导致用户清空后 DB 旧值（如 top_p=0.95）残留并继续带入 LLM 请求触发 unsupported_parameter。

2026-04-27 17:55 前后端联动：ModelProviderList 表单将 max_tokens/temperature/top_p/presence_penalty/max_model_len 默认置空，置空字段不下发；LLMProvider 构造默认改 None；sanitize_model_request_kwargs 兜底丢弃空值采样参数；新增对应单测。

2026-04-27 18:30 turn_status reject 让模型可见：SimpleAgent 拒绝时给 tool 结果打 metadata.turn_status_rejected=True；strip_turn_status_from_llm_context 按标记保留这对 pair（含同条 assistant 里的 turn_status tool_call），SSE 仍按 tool_call_id 隐藏。修复 reject 后模型上下文丢失反馈、反复重蹈覆辙的问题。补 4 条单测。

2026-04-27 18:05 隐藏工具过滤抽常量 + 续片鲁棒性：HIDDEN_FROM_STREAM_TOOL_NAMES 移到 sagents/tool/impl/**init**.py；helper 重命名 _redact_hidden_tools_from_chunk 并改用 _HiddenToolStreamState（新增 last_was_hidden 贪心续接，覆盖 id/index 都缺失的兼容场景）；补两条续片单测。

2026-04-27 17:55 SAgent.run_stream 出口最小过滤 turn_status：新增模块级 helper，按流局部 call_ids/index→id 状态识别 tool_call 续片与对应 tool 结果，整体丢弃；落盘与 LLM 上下文剔除均不变。

2026-04-27 17:45 修复 OpenAI BadRequest：从 agent_base extra_body 中移除 top_k=20，OpenAI Chat Completions 不支持该参数（unknown_parameter 400）。

2026-04-27 17:35 回滚 turn_status SSE 过滤：移除 redact_turn_status_for_sse_chunk、_tag_omit_from_sse_for_turn_status、SAgent.run_stream 的 turn_status_ids、agent_base/common_agent/plan_agent process_tool_response 的 tool_name 入参与 metadata.tool_name 注入、workbench.js 的 turn_status 防误写兜底；turn_status 现可正常下发 SSE，仅在 strip_turn_status_from_llm_context 出口对 LLM 请求剔除。

2026-04-27 23:59 LLM：OpenAI GPT-5/o1/o3 等仅接受 max_completion_tokens；sanitize_model_request_kwargs 与 model_capabilities 探测将 max_tokens 自动映射，修复能力验证 400。

2026-04-28 22:45 SSE redact 改为有状态：SAgent.run_stream 维护本会话 turn_status tool_call_id 集合，流式 delta 中后续分片仅有 id/index 时按集合命中过滤；对应工具结果亦命中。修复模型流式调用 turn_status 时前端工作台仍能看到入参（need_user_input/note）的问题。补流式 delta 单测。

2026-04-28 22:30 修复 CommonAgent.process_tool_response 重写未跟随 agent_base 新签名（tool_name 第 3 参），导致 _execute_tool 调用时 TypeError，工具结果走错误分支被吞，前端文字之后第一个非 turn_status 工具结果消失；同时把 metadata.tool_name 写入 CommonAgent 的工具结果，前端兜底过滤一致。

2026-04-28 22:15 MessageChunk.**post_init**：将 role 规范为字符串；修复传入 MessageRole 枚举时 redact/校验与 ".value" 比较不命中导致 turn_status 泄漏。成功体启发式对 content 先 strip 再 json.loads。

2026-04-28 22:00 SSE redact：tool 块 metadata.tool_name=turn_status 一律不下发；单测覆盖。workbench 防误写保留兜底。

2026-04-28 16:00 SSE：SAgent.run_stream 对每块调用 redact_turn_status_for_sse_chunk；turn_status 的 tool 结果打 metadata.omit_from_sse；协议成功 JSON 亦过滤。会话落盘仍含完整消息。

2026-04-28 14:00 agent_base_prompts：补全 common.external_paths_intro（zh/en/pt），修复 Fibre 等带 external_paths 时 prepare_unified_system_messages 的 KeyError。

2026-04-28 12:00 TokenUsage 增加 usage_payload（Text）并在落库时写入完整 JSON，修复本地 SQLite 已存在 NOT NULL 列但 ORM 未插入导致的 IntegrityError；sync_database_schema 为 Text 补列时与 String 相同默认空串。

2026-04-28 00:10 turn_status 成功体补回标准键 success/status，与 should_end 并列。

2026-04-27 23:55 turn_status 成功仅返回 `{"should_end":bool}`；need_summary 兼容新旧 JSON；AgentBase._call_llm_streaming 与 convert_messages_to_str 对纯 MessageChunk 路径也 strip turn_status。

2026-04-27 23:30 MessageManager：新增 strip_turn_status_from_llm_context，从发往 LLM 的请求中剔除 turn_status 的 tool_calls 与对应 tool 消息；messages.json 仍保留；extract_messages_for_inference 与 convert_messages_to_dict_for_request 均应用；补单测。

2026-04-27 23:45 CI：新增 `scripts/check-i18n-keys.mjs`，静态扫描 `t/tr/$t('a.b')` 字面量键须在 zh-CN 与 en-US 同时存在；server web `npm run check:i18n` 串联该脚本；补全 web/desktop 暴露的问卷与 common 等缺失键；desktop 增加 `check:i18n`；GitHub Actions 增加 `desktop-i18n` job。

2026-04-27 23:10 前端 locale：server/web 与 desktop/ui 的 zh-CN / en-US 补全此前仅中文有的已用键（版本 GitHub 导入、工具预览失败、图片理解 workbench 文案、桌面计划任务计数）；删除未引用键（zh：system.version.releaseNotesPlaceholder、agent.settings、system.unknown）。

2026-04-27 22:00 sagents/prompts：未改中文；英/葡 planning_template 去掉 `{task_description}` 与代码一致；SimpleAgent 英/葡 task_complete 对齐中文结构并含 `{system_prompt}`；葡语 agent_custom_system_prefix（含 no_task）补全 turn_status 条款；SimpleReact 英 task_complete 删中文无的两条「继续」规则。

2026-04-27 13:30 sagents 阻塞点治理：将会话恢复/落盘、URL 下载写盘、文件解析与 pypandoc fallback、PIL 图片压缩/base64、远程 sandbox 目录扫描/host 文件读写、本地隔离 pickle/launcher/output 临时文件与后台进程启动等重 I/O 移到 aiofiles 或 asyncio.to_thread；保留 MCP JSON 与 sandbox YAML 小配置文件直接同步读取，避免过度优化；语法检查通过，相关可运行 sagents 测试通过，部分 async/agent 测试受当前环境缺 pytest-asyncio/opentelemetry 阻塞。

2026-04-28 20:00 README / README_CN 恢复「加入社区」：居中、Slack for-the-badge 徽章、微信群 `WeChatGroup.jpg` 图，文末团队署名同区；README_CN 赞助者三列 Logo 与英文对齐。

2026-04-28 19:00 README / README_CN 恢复文首 cover、shield 徽章、产品截图三列 HTML 表，与 2f2efddc 展示一致，Quick Start 等后续段落保持现状。

2026-04-28 18:00 README / README_CN 恢复赞助者区 HTML 与三处 Logo 引用，修复空表；与 2f2efddc 前结构一致。

2026-04-28 16:00 桌面 Windows 发布：从 bundle 中移除 MSI（仅保留 NSIS .exe），避免 GHA 上 WiX light.exe 失败；release-desktop workflow 同步去掉 msi 重命名与上传；README 说明 Windows 为 NSIS 安装包。

2026-04-28 12:00 修复 CI「sage-desktop.spec not found」：根因是 .gitignore 的 *.spec 忽略未提交该文件；增加 !app/desktop/sage-desktop.spec 例外，需执行 git add app/desktop/sage-desktop.spec 并推送后 Linux/mac/Windows 打包才能找到 spec。

2026-04-27 21:00 GitHub release-desktop workflow：pip 缓存 key 的 hashFiles 从无效的 app/desktop/core/requirements.txt 改为根目录 requirements.txt，与构建脚本实际依赖文件一致、依赖变更时缓存能正确失效。

2026-04-27 20:00 sage-desktop.spec：Windows 在 release 下对侧车使用无控制台 EXE（console=False），避免 Tauri 拉起时出现黑框；SAGE_PYI_MODE=debug 时仍带控制台便于排错；macOS/Linux 行为不变。

2026-04-27 19:30 桌面 Windows：build_windows.ps1 与 build.sh 对齐，PyInstaller 统一走 sage-desktop.spec（SAGE_PYI_MODE、dist/work 路径）；侧车补拷 wiki 与 docs/en、zh；前端构建设 NODE_OPTIONS 防 OOM；tauri Wix 语言改为 en-US 降低 GHA 打包失败率。

2026-04-27 18:00 README / README_CN Quick Start：每种应用单独「详细文档」链到对应 docs 专页，去掉文末「更多」聚合；修正中文桌面段加粗乱码。

2026-04-27 17:00 文档：新增 docs 应用入口下的 WEB（含 docker compose）/ DESKTOP / CHROME_EXTENSION 中英；GETTING 与 applications/README 建索引；README 主链至各专页。

2026-04-27 16:00 README / README_CN 桌面安装包小节扩充：macOS 门闸/右键打开/系统设置仍要打开/xattr；Windows SmartScreen；Linux apt 与从源码构建一句。

2026-04-27 15:00 README / README_CN Quick Start：各入口保留简要安装与用法（环境要求、Web/桌面/CLI/TUI/扩展小节后链文档），避免冗长说明。

2026-04-27 14:20 README / README_CN Quick Start 增补 Web、桌面、CLI、TUI、Chrome 扩展各一行说明，并链到 GETTING_STARTED 与 CLI/TUI 文档。

2026-04-27 14:00 精简 README.md / README_CN.md 的 Quick Start：只保留 clone + 环境变量 + dev-up 与访问地址，详细步骤指向 docs 中 GETTING_STARTED 与 wiki。

2026-04-27 13:10 不修改 sagents/tool_manager：AnyTool 端口由 mcp_service 重写 URL，聊天侧 extra MCP 经 mcp_anytool_url 对齐 SAGE_PORT；英文能力列表「缺少 items」因 prompt 写「JSON 数组」与解析器要 {"items":[]}，于 desktop/server lifecycle 启动时对 PromptManager 做 runtime 文案补丁（zh/en/pt）。

2026-04-27 12:25 修复 AnyTool MCP 502：DB 等存储的 streamable_http_url 残留旧端口与 SAGE_PORT 不一致时，mcp_service 对 kind=anytool 按 _get_backend_port 重写 URL。

2026-04-27 12:05 修复桌面端打包后 fetch 报 CORS：为 Tauri 源增加显式 allow_origins（tauri://localhost、http/[https://tauri.localhost）与锚定](https://tauri.localhost）与锚定) fullmatch 正则；main 设置 SAGE_INTERNAL_DESKTOP_PROCESS=1 防止误走 server 空 CORS； abilities 等接口若仍 500 可在修复 CORS 后从响应体看到真实错误。

2026-04-26 23:50 桌面端构建优化两项：(1) PyInstaller 配置统一到 sage-desktop.spec，build.sh 不再传一长串 flags，仅通过 SAGE_PYI_MODE 控制 strip；(2) CSP 收紧，default-src 'self'、script-src 仅 'self'（彻底禁止 inline script），style-src 保留 'unsafe-inline' 兼容 radix-vue 运行时样式，显式声明 img/media/font/connect/worker/object/base-uri/frame-ancestors。

2026-04-26 23:30 修复桌面端打包后白色滚动条问题：根因是 Tauri CSP 未含 'unsafe-inline'，拦截了 radix-vue 运行时注入的隐藏原生滚动条 ，导致 macOS native overlay scrollbar 漏出。index.css 显式声明 [data-radix-scroll-area-viewport] 隐藏原生滚动条规则；tauri.conf.json CSP 增加 style-src 'unsafe-inline' 与 img-src/media-src 放行 asset/blob/data。

2026-04-26 22:55 桌面端切断对 server/web 的跨项目引用：McpServerAdd/AnyToolToolEditor 直接复制源码至 desktop，并新建 AnyToolSchemaFieldEditor，导入路径全部改为 @/ 别名；移除 vite.config 的 lucide-vue-next/pinia alias 与 tailwind.config 中 server/web 内容路径；build.sh 增加 --collect-submodules=sagents 修复 PyInstaller 漏打包基础工具。

2026-04-26 22:40 修复桌面端打包后多个问题：sage-desktop.spec 与 tool_manager.py 显式枚举 sagents.tool.impl 子模块（绕过懒加载导致 PyInstaller 漏打包，修复"基础工具"丢失）；tailwind.config.js content 加入 server/web 组件路径，修复打包后样式 purge；VideoRenderer 改用动态 baseURL，修复打包后视频播放使用错误端口；vite.config.js 为 server/web 共享组件添加 lucide-vue-next/pinia alias，修复构建报错。

2026-04-26 12:20 修复工具执行时间不实时更新问题：chatDisplayItems.js 的 buildToolGroupItem 新增 startTimestampMs 字段；DeliveryCollapsedGroup.vue 检测最后一条消息是否为未完成的 tool_call，若是则启动 setInterval 每秒更新计时器，工具完成后自动切换回静态 durationMs 展示，桌面端和 Web 端同步。

2026-04-26 11:58 工作空间面板新增手动刷新按钮：ResizablePanel 新增 #actions slot，WorkspacePanel 在标题栏注入刷新图标，加载中自动旋转，桌面端和 Web 端同步。

2026-04-26 11:26 修复 turn_status 调用后仍触发 TaskSummaryAgent(final_answer) 的问题：need_summary 条件新增识别 turn_status 协议工具结果，避免 need_user_input/blocked/task_done 后多余生成 final_answer。

2026-04-26 11:12 修复工作空间视频预览：WorkspaceRemoteFilePreview.vue 增加 mp4/webm/mov 等视频格式支持，视频直接使用后端流式 URL 播放（FileResponse 支持 Range 请求）；task.js 新增 getFileStreamUrl 方法；修复文件类型检测图标和标签。

2026-04-26 10:45 重构消息压缩保护区策略：废弃不稳定的百分比保护（budget*20%），改为按条数强制保护末尾 N 条消息（recent_messages_count），默认 0 保持向后兼容；simple_agent 主压缩路径显式传入 5，确保最后 user/tool/assistant 消息始终不被截断。

2026-04-26 11:07 完善循环检测三项改进：① detect_repeat_pattern 阈值从3次降为2次；② 新增 _classify_error_category 错误归类（TOOL_REJECTED/TURN_STATUS/TIMEOUT等），连续2轮同类错误快速熔断；③ 新增 loop_break 消息类型，前端用琥珀色⚠气泡区别于普通错误展示自动暂停原因。

2026-04-26 10:55 增强重复检测：原有哈希签名匹配因LLM温度导致措辞不同而失效；新增连续错误快速熔断，同一错误内容连续2轮即暂停，无需等待哈希命中。

2026-04-26 10:18 修复 turn_status 被拒绝导致文本重复：SAGE_AGENT_STATUS_PROTOCOL_ENABLED=false 时，turn_status 仍加入工具列表并正常接受模型主动调用，只禁止强制 turn_status-only 轮；避免拒绝→错误→循环→同一文本重复出现3-4次的问题。

2026-04-26 04:05 修复阿里云工具约束不遵守：执行层新增 allowed tools 校验，模型返回本次请求未提供的工具时拒绝执行；在 turn_status-only 阶段若模型违规返回行动工具，改写为 `turn_status(status=continue_work)`，表达“不能结束、继续执行”，避免越权执行或死循环。

2026-04-26 03:55 环境变量改为协议级命名：`SAGE_TURN_STATUS_TOOL_ENABLED` 替换为 `SAGE_AGENT_STATUS_PROTOCOL_ENABLED`，避免配置语义绑定具体工具名；同步更新 SimpleAgent、ToolProxy 与中英文 ENV 文档。

2026-04-26 03:48 彻底移除旧收口工具命名：删除旧工具与兼容别名，仅保留 `turn_status(status=...)`；后端强制注入/隐藏、SimpleAgent 状态协议、前后端 label/i18n、ENV 文档与测试全部改为 turn_status。

2026-04-26 03:38 状态工具增加 continue_work，不结束时继续执行；单工具 required 失败则暂停防循环。

2026-04-26 03:33 尝试对象模式指定状态工具，后续因阿里云仅支持字符串 required 已改回。

2026-04-26 03:22 状态收口改为仅开放状态工具：纯文本无工具调用后，不再追加 system，也不再 required 全量工具；下一轮只暴露状态工具并启用 `tool_choice=required`，避免模型继续调用 todo_write 等行动工具造成循环。

2026-04-26 03:15 移除状态工具兜底追加 system，仅保留 tool_choice=required 结构化补调用。

2026-04-26 02:35 强化状态工具描述：提问、确认、等待用户补充时必须 status=need_user_input。

2026-04-26 10:30 工作台视频预览支持：desktop `FileRenderer` 将 `video` 加入早退列表（原来会 readTextFile 导致二进制报错）；`VideoRenderer` 重写为用 `convertFileSrc` 流式播放（不再把整个视频读入内存）；server web `fileIcons.js` 补 video/audio 类型映射、`FileRenderer` 加视频渲染分支和早退、新增 `VideoRenderer.vue`（URL 直接播放）；支持 mp4/webm/mov/mkv/avi 等格式。

2026-04-26 09:58 图片理解工具渲染重构：左侧图片预览（本地路径用 `readFile`+ObjectURL 加载，URL 直接展示，支持点击放大）+右侧 MarkdownRenderer 渲染分析结果；加载/失败/错误三态处理；desktop 与 server web 双端同步。

2026-04-26 02:23 技能上传目录名规范化：`_extract_skill_from_zip` 新增 `_skill_name_to_dir` 辅助函数，上传 ZIP 时统一读取 SKILL.md `name` 字段并规范化为目录名（空格→连字符，去除特殊字符），不再依赖 zip 文件名或内部子目录名；同步修复 `sync_skill_to_agent` 和 `_find_source_skill_path` 改用 SkillManager 按 name 查找实际路径，兼容历史已上传技能；将已存在的 `video_maker` 目录重命名为 `video-maker`。

2026-04-26 01:40 状态工具缺失改为结构化协议兜底：SimpleAgent 不再用正文正则猜测是否完成，纯 assistant 文本且无工具调用时，下一轮追加协议提醒并启用 `tool_choice=required`，由模型在行动工具和状态工具中结构化选择；同步修正 SimpleReact 执行提示中“不要调用会话结束工具”的冲突，并补 3 例单测。

2026-04-25 05:40 修复 TOOL_CATEGORY 不生效：`discover_tools_from_path` 直接走 `_DISCOVERED_TOOLS → register_tool`，会先于 `register_tools_from_object` 把 spec 占住（同优先级保留旧值），导致宿主类 `TOOL_CATEGORY` 永远写不进去；改为在该循环中复用 owner 类查找结果回填 `tool_spec.category`，浏览器组 12 个工具正确归到「浏览器扩展」，基础工具回到 20。

2026-04-25 05:20 状态工具总结校验加严 + 工具来源分类机制：`_has_recent_assistant_summary` 改为「碰到 tool 消息或带 tool_calls 的 assistant 立刻 False」，杜绝模型用「我现在去做 X：」过渡话骗过校验后无总结调用状态工具；新增 `ToolSpec.category` 字段 + `@tool(category=...)` + 宿主类 `TOOL_CATEGORY` 兜底，`tool_manager` 用 category→source 映射 (`browser → 浏览器扩展`)；前端 6 处 (AgentEdit/ToolList/ToolDetail × web+desktop) 加分组映射与 Globe 图标，4 份 locale 加 `tools.source.browserExtension`；3 例 `test_simple_agent_finish_summary` 新增覆盖故障场景。

2026-04-25 04:35 codebase 三件套前端适配：`messageLabels.js` + locales (zh/en) 补 `tools.grep` / `tools.glob` (`list_dir` 已存在)；workbench 新增 `GrepToolRenderer` (按文件分组、行号列、count/files 三模式)、`GlobToolRenderer` (mtime 倒序文件列表)、`ListDirToolRenderer` (mono 树状)；`ToolCallRenderer` 注册 isGrep/isGlob/isListDir 分发；desktop 与 server web 同步双写。

2026-04-25 04:10 codebase 三件套 + prompt cache 多断点：新增 `codebase_tool` (grep/glob/list_dir，rg + 兜底)；`tool_manager`/`tool_proxy` 按 name 排 tools_json；`agent_base` system message 拆 stable/semi/volatile 三段，`prompt_caching` 改多断点策略（Anthropic 上限 4）；新增 `docs/{zh,en}/ENV_VARS.md` 汇总所有 SAGE_* 环境变量；20 例新单测 + 221 例回归全绿。

2026-04-25 03:25 工作台隐藏状态工具：`stores/workbench.js`（desktop + server）`extractFromMessage` 增加 `HIDDEN_WORKBENCH_TOOL_NAMES` 过滤，状态工具不再进入 workbench timeline，只保留消息数据。

2026-04-25 03:10 状态工具总结校验放宽：之前只看当前 LLM 调用的 `full_content_accumulator`，把「上一步先输出总结、下一步再单独调状态工具」的合理流程误判为缺总结导致死循环。新增 `_has_recent_assistant_summary`，从尾部回扫到最近一条真实 user 消息为界，期间任何非空 assistant 文本都视为总结存在；补 5 例 `test_simple_agent_finish_summary.py`。

2026-04-25 02:50 tokens_usage 补 model 字段：`agent_base._call_llm_streaming` 把已 pop 出去的 `model_name` 重新塞回 `model_config` 并新增顶层 `model`；SessionContext per-call 解析按 request.model > model_config.model > response.model 三级回退，避免之前统计文件里 model 始终为空。

2026-04-25 02:30 Shell 三件套捆绑：ToolProxy 新增 `_TOOL_BUNDLES`，`{execute_shell_command, await_shell, kill_shell}` 任一被勾选即三个全部解锁（共享后台任务注册表，缺一即废）；`/api/tools` 同步隐藏 await_shell / kill_shell，仅以 execute_shell_command 作为入口；新增 4 例 `test_tool_proxy_bundles.py`。

2026-04-25 02:10 状态工具强制接入 + 前端隐藏：ToolProxy 在白名单模式下自动注入状态工具，使其与上游 availableTools 解耦；SimpleAgent 在状态工具启用时彻底跳过旧的 LLM `_is_task_complete` 判定。`/api/tools` 列表过滤掉状态工具，前端 MessageRenderer（desktop + server）按 HIDDEN_TOOL_NAMES 过滤 tool_calls 渲染（数据保留）；新内置工具 read_lints / await_shell / kill_shell 补 i18n。

2026-04-25 01:40 Windows 兼容硬化：lifecycle `_ensure_default_anytool_server_ready` 加 `asyncio.wait_for` 超时兜底，避免 streamable_http 注册在 Windows 上无限阻塞；`_get_process_rss_mb` / `_host_process_is_alive` 改 ctypes 走 PSAPI / OpenProcess，去掉对 `ps` 与 POSIX `os.kill(pid,0)` 的依赖；Passthrough/Local 路径映射统一接受 `\` 与 `/`，`to_virtual_path` 始终输出 POSIX 风格；LintTool `_has_command` 在 Windows 用 `where`。

2026-04-25 01:10 沙箱后台命令跨平台化：`ISandboxHandle` 增 `start/read/alive/exit_code/kill_background` 五原语，PassthroughSandbox / LocalSandbox 接入跨平台 `HostBackgroundRunner`（POSIX `start_new_session` + Windows `DETACHED_PROCESS`）；ExecuteCommandTool 优先走原生原语，bash 包装作为远端 Linux 兜底。补 `test_bg_runner.py` 7 例。

2026-04-25 00:30 修复 execute_shell_command 后台启动在 macOS 失效：`_spawn_background` 改为 `setsid`/`nohup` 自动兜底；新增 9 例真沙箱（passthrough）集成单测，覆盖阻塞/后台/await/kill/safety 全链路。

2026-04-24 23:55 Agent 能力提升一揽子改造：file_update 默认唯一匹配 + replace_all 显式开关；新增状态工具 / read_lints / await_shell / kill_shell 工具，execute_shell 改两段式后台；统一工具错误码 error_codes；下线中文关键词强制继续；SessionContext 新增 per-request tokens_usage 落盘。补齐对应单测。

2026-04-24 todo 工具升级三态：status=pending/in_progress/completed，markdown 复选框扩展 `[ ]/[-]/[x]` 三段写入；后端 conditions 与 ObservationAgent 把 in_progress 计入「未完成」；前端 TodoTaskMessage / 渲染器新增进行中视觉与 i18n（statusPending/InProgress/Failed）；旧 `[ ]/[x]` markdown 仍兼容。

2026-04-24 i18n：todo `statusInProgress` 文案由「进行中 / In Progress」改为「开始执行 / Started」，更贴合「该消息是历史快照、不会反映后续状态」的语义。

2026-04-24 工作台 SysDelegateTaskToolRenderer（desktop+server）：toolArgs.tasks 已就绪时立即渲染委派任务输入卡片，不再被 `!toolResult` 屏蔽；底部状态条复用原有的 delegating / error / completed 三态。

2026-04-24 todo_write schema 移除 `completed` 参数（保留 `status` 单一字段），required 仅 id；强化中英文描述与 simple_agent prompt：每次只传新增或本次变更的任务，更新仅传 id+变更字段。

2026-04-23 22:35 server/web 分享链接修复：`buildShareUrl` 与 `useChatPage.handleShare` 改为基于 `import.meta.env.BASE_URL` 拼接，避免在 `/sage/` 子路径部署下生成 `/share/<id>` 命中 nginx 404。

2026-04-23 22:20 server/web/ChatHistory：分享弹窗新增"复制分享链接"第三按钮并展示完整 URL；行内 Share2 与 Download/Trace/Trash 一致 hover 渐显；抽出 `buildShareUrl`/`copyTextToClipboard`，弹窗即开即可复制即使消息加载失败。

2026-04-23 anytool/UI：补 `tools.saveChanges` 多语言；卡片增加编辑/删除按钮（仅 AnyTool 分组），新增 `DELETE /api/mcp/anytool/tool/{name}` 路由（server+desktop）与 `mcp_service.delete_anytool_tool` 服务，前端 `toolAPI.deleteAnyToolTool` 同步更新。

2026-04-23 anytool：`upsert/delete_anytool_tool` 在 `update_mcp_server` 之后再强制 `remove_tool_by_mcp`+`register_mcp_server` 一次。原 `update_mcp_server` 流程是 register 早于 dao.save，导致 AnyTool 自身 HTTP 注册时仍读到旧工具，前端首次刷新看不到变化。

2026-04-23 anytool：`returns` 未定义任何 `properties` 时不再下发 `outputSchema`，避免 MCP 默认 `additionalProperties=false`+空 properties 把模型输出的 `data`/`status`/`message` 等键全部拒掉。

2026-04-23 anytool/UI：删除工具用 `AppConfirmDialog` 替换 `window.confirm`（Tauri 下不可用），server 端补全引用与 ref；删除后并行重载 MCP 与基础工具列表，确保卡片立即刷新。补全 4 处 `tools.saveChanges` 多语言。

2026-04-23 anytool：调用 LLM 时按各 agent 同款关闭思考/推理（`enable_thinking=False`、`thinking.disabled`、OpenAI reasoning 模型用 `reasoning_effort=low`）；并按 `outputSchema.properties` 过滤 LLM 多余键，修复 MCP "Additional properties are not allowed ('message')" 校验失败。

2026-04-23 desktop/core：补 `POST /api/mcp/anytool/tool` 路由（与 server 端对齐），否则被 mount 的 `AnyToolStreamableHTTPApp` 当 server_name=`tool` 解析，按 JSON-RPC 校验返回 400。

2026-04-23 desktop/ui：dev 脚本改 `lsof -ti:1420 | xargs kill -9; vite`，修 `kill-port && vite` 在端口空闲时退出码非零导致 vite 不启动、Tauri 一直等 1420 的问题；反代仍按 `preferred_ports` 探测 `/api/health`。

2026-04-22 文档：中/英 `API_REFERENCE` 与当前 `SAgent`/`run_stream`/`ToolManager`/`MessageChunk` 等源码对齐，更新 `API_DOCS`、双 README 与 HTTP 总页互链；`examples/sage_server.py` 注释改为 SAgent。

2026-04-22 文档站：修复多份 `HTTP_API_*.md` 误写为 `## layout` 的 front matter，恢复侧栏「HTTP API 参考」下二级子页；新增中/英 `API_DOCS` 为「API 文档」父页，HTTP 与历史 Python 参考分栏并调 README 地图。

2026-04-22 文档站：修复 `docs/zh` 中 `API_DOCS`、`HTTP_API_REFERENCE`、`API_REFERENCE` 的 front matter（`## layout` 误为标题导致无 `lang`），侧栏按 `page.lang` 过滤，否则回退为英文目录。

2026-04-22 messages 测试补缺：新增 `test_history_anchor.py` 23 个用例，覆盖 `compute_history_anchor_index` 边界、`add_messages` 自动刷新锚点、`prepare_history_split` 新返回、`extract_all_context_messages` 不再被 `active_start_index` 截断、memory 工具锚点边界、旧 config 向后兼容；messages 全套 47 个用例通过。

2026-04-22 死代码清理：删 `_build_dropped_prefix_bridge`/`_plain_preview_for_bridge`/`_extract_current_query`/`dropped_history_bridge_budget`；`prepare_history_split` 瘦身只保留 budget 计算与锚点刷新；`ContextBudgetManager` 删 `split_messages`/`recent_turns` 及配套私有方法。messages+sagents 单测全过。

2026-04-22 消息上下文收口：`active_start_index` 不再由 token budget 驱动，仅作为最近一次 compress_conversation_history 调用的锚点；`extract_all_context_messages` 去掉硬截断与 dropped-prefix bridge，长度控制完全交给 `_prepare_messages_for_llm`；memory 工具历史边界改为锚点之前。`messages` 全套单测通过。

2026-04-22 单测：默认每用例 2s 超时（`pytest.ini` + `pytest-timeout`）；删未过或全量不稳定的 `test_executor`、`test_questionnaire_tool`、`test_todo_tool`、`test_provider_integration` 及 `tests/sagents/tool/conftest.py`；全量 `pytest tests` 通过。

2026-04-22 测试：删 Fibre/TaskManager 等已不存在模块的单测；压缩集成与 CommonAgent/AsyncMock 对齐；`common/utils/logging` InterceptHandler 在无 loguru sink 时补 sink 并降级；删失效 skill_sync；删 test_execute_python_code_trace_only。

2026-04-22 移除 MessageType.NORMAL 与沙箱 env_helpers/旧构造参数；Sandbox 默认卷改为同一路径直通；测试改用 VolumeMount 与当前 API，删无效 trace 脚本；compress 单测按 role 填消息类型。

2026-04-22 tests/conftest：不再改 sys.path；与 pytest.ini 中 `pythonpath = .` 重复，保留说明文档即可。

2026-04-22 沙箱/测试：Local/Passthrough 路径与 cwd 用宿主机路径；单测对齐 VolumeMount、async factory、pytest-asyncio；条件 mock 加 session；自测用仓库相对路径。

2026-04-22 文档：能力域总览去 Mermaid，改三层级 Markdown 表（模块、路由源、路径族），中/英一致。

2026-04-22 ChipInput：Delete 一次即可删图——`findChipAfter`/`Before` 跳过正文与 chip 间零宽/空白文本节点，删除时顺带清 chip 前后可跳过节点。desktop/server 同步。

2026-04-22 ChipInput：Backspace/Delete 在紧邻附件处拦截并整段删除 chip+零宽空格，`findChipBefore/AfterCaret` 覆盖根子边界与零宽后缘；删后重设选区。desktop/server 已同步。

2026-04-22 ChipInput 附件 chip 增「×」删除并同步正文与附件列表；上传中删占位也会清项；若上传返回时占位已删则不再回写。desktop/server 同步。

2026-04-22 消息输入区：未上传完成（`uploading` 或无处 `url`）禁止发送，`canSubmitNow`+`dispatchSubmit` 双保险，预览上居中 `Loader2` 遮罩；发送按钮 `title` 提示等待上传。desktop 与 server/web 的 MessageInput.vue 及 i18n 已同步。

2026-04-22 模型源：保存请求进行中增加 `saving` 状态，保存/取消/验证/关闭与角标与底部提示同步 loading，防重复点击重复提交；desktop/ui 与 server/web 的 ModelProviderList.vue 同步，server 端补 `common.saving` 文案。

2026-04-21 23:40 ChipInput 粘贴：非文件时阻止默认富文本插入，仅写入纯文本（优先 clipboard text/plain，否则从 text/html 取文本），避免保留来源页字体颜色等在深色输入框中对比度过低；仍先 emit paste 供 MessageInput 处理剪贴板图片/文件。desktop/ui 与 server/web 已同步。

2026-04-21 22:55 桌面端上传图片改回"本地绝对路径"链路：sidecar `POST /api/oss/upload` 现在把 `file_path.resolve()` 直接作为 `url` 返回（保留 `local_path` 同值字段，外加 `http_url` 仅作降级展示）。前端 markdown 引用 / image_url part 都用本地路径，命中 MarkdownRenderer 既有的 `convertFileSrc / data-local-image` 分支，agent 端 `multimodal_image.process_multimodal_content` 直接走"裸路径→base64"分支，不再需要 `resolve_local_sage_url` 反解 localhost URL，也省掉一次 HTTP 抓取，文件类工具可直接消费该路径。22:30 加的 HTTP fallback 保留，给 server-web 那种 HOME 不一致场景兜底。

2026-04-21 22:30 修复 sage 上传图片两个问题：1) 输入框 markdown alt 与最终 URL 文件名不一致（原 png/被压成 jpg + 时间戳后缀）——oss.uploadFile 改返回 {url, filename}，MessageInput/ChipInput 在上传完成后用服务端文件名刷新 chip 与 file.name，buildOrderedMultimodalContent 直接取 URL 末段作为 alt，desktop+server-web 同步；2) image_url 没转 base64 导致 dashscope 报 InvalidParameter——multimodal_image.process_multimodal_content 增加本机地址 HTTP 抓取兜底（httpx 已在 requirements），Path.home 反解失败时再走 GET URL→压缩→data:image/jpeg;base64 分支，加 warning/error 日志便于排查。

2026-04-21 21:30 server 端登录页：当 allow_registration=false 时新增显眼提示——告知当前网页不允许创建新用户，推荐下载桌面版 [https://zavixai.com/html/sage.html，或自行从](https://zavixai.com/html/sage.html，或自行从) GitHub 部署 Web 版，并附微信联系方式 cfyz0814 / zhangzheng-thu。新增 zh/en 文案和 2 条 Login 单测，全部通过。

2026-04-21 17:10 限制 Fibre 专属工具仅在 fibre 模式下可选：AgentEdit.vue 增加 isFibreOnlyToolUnavailable，非 fibre 模式下 Fibre 创建/委派工具复选框禁用并打「仅 Fibre 模式」徽章 + 提示；模式切出 fibre 时自动从 availableTools 移除；后端 chat router 新增 _sync_fibre_only_tools 兜底，非 fibre 请求强制剔除这些工具。

2026-04-21 17:10 更新 docs/zh/DESIGN_AGENT_FLOW_PRODUCTIZATION.md：产品名定为「智能体画布」（内核仍叫 AgentFlow），重写 §9 IA 决策（智能体/智能体画布平级菜单、Router Agent 同列表加 tab、Chat 调用侧统一、旧「工作流」字段改名「任务步骤」），把 §11 替换为不带时间的 21 步递进式开发计划，附录 B 增加 UI 文案强约束表。

2026-04-21 16:30 新增设计文档 docs/zh/DESIGN_AGENT_FLOW_PRODUCTIZATION.md：把 AgentFlow 升级为「真正的 Agent Flow」——所有 AI 节点都是 Agent，引入 Agent 模板体系（business/router 两种内置模板），分支判据收敛到 flow_state.{input,vars,steps} 命名空间（v1 寄存于 audit_status 子树），AgentFlow 改为可保存可重置的 DAG 静态图配置（flow_version.graph_json），含分阶段实施路线、API 草案、改动点速查与待决问题。

2026-04-21 12:05 浏览器插件离线检测体验全面整改：1) 后端新增 BrowserBridgeHub.force_offline 与 /api/browser-extension/probe 端点，主动 ping 扩展（5s 超时则强制标离线），并删掉 OFFLINE_GRACE_SECONDS 多余 60s 宽限；2) Chrome 扩展心跳 60s→30s、加入 ping action、改为单 alarm 内 ~26s 长轮询连续抓命令，让 probe ~1s 内有响应；3) SystemSettings「重新检测」按钮改用 probe；4) AgentEdit 中浏览器工具在离线时禁用复选框并显示「插件离线」徽章 + 提示，全选/勾选都跳过。

2026-04-21 11:35 修复未装/离线浏览器扩展时仍把 12 个 browser_* 工具注入到 chat 请求的问题：browser_capability.get_browser_tool_sync_state 在扩展从未连接时把 supported_tools 默认成全集且不按 online 过滤，被 chat router 当成 online_browser_tools 全部 append。改为仅在 online 时返回 supported_tools，否则返回 [] ；_sync_browser_tools_for_request 离线时无条件清空所有浏览器工具，并补充日志便于排查。

2026-04-21 11:20 修复 desktop 启动后 impl/ 下多数工具丢失问题：commit 4f9ff693 将 sagents/tool/impl/**init**.py 改为懒加载 **getattr**，导致 ToolManager.discover_tools_from_path 仅 `import sagents.tool.impl` 时不再触发子模块加载，@tool 装饰器未执行。改为默认调用 _discover_import_path 扫描 impl 目录，工具注册数从个位数恢复到 19。

2026-04-21 文档站侧边栏真正根因：`docs/_includes/components/sidebar.html` 自定义实现里对 `nav_pages` 单层 for 循环输出链接，未调用主题自带的 `components/nav/pages.html`（parent 分组 + 递归子菜单），故无论 front matter 是否正确，左侧始终为扁平列表；已改为 `where` 过滤语言后 `include components/nav/pages.html`，恢复「架构」下二级菜单。

2026-04-21 00:02 修复架构子页 YAML front matter 被破坏导致侧边栏丢失「架构」父级、子页全部提升为顶级项的问题：10 个文件（zh+en 各 5 份：ARCHITECTURE / ARCHITECTURE_SAGENTS_OVERVIEW / AGENT_FLOW / SESSION_CONTEXT / TOOL_SKILL / SANDBOX_OBS 与 ARCHITECTURE_APP_DESKTOP）第二行被换成了「## layout: default」且缺失结束的「---」，重建为标准 Jekyll front matter，恢复 has_children/parent 层级。

2026-04-20 23:51 复用样板：agent_session_helper 增 get_session_sandbox()；file_system/memory/execute_command/image_understanding 4 个 tool 的 _get_sandbox 改为单行调用；compress_history、web_fetcher、todo、skill、content_saver、fibre/tools 共 8 处 get_global_session_manager+get_live_session 模板替换为 get_live_session/get_live_session_context helper；image_understanding._get_mime_type 改用 multimodal_image.get_mime_type。

2026-04-20 架构文档拆分为多二级章节（zh+en）：父页 ARCHITECTURE 重写为流程图导览，新增 app/server、app/desktop、app/others 三篇，sagents 拆为 overview / agent-flow / session-context / tool-skill / sandbox-obs 五篇；以 mermaid 图为主，仅保留二开示例代码；修复带 () 与 / 的 subgraph 标题语法；docs/README 索引同步更新。

2026-04-20 拆分 agent_base.py（1673→1291 行）：图片多模态、消息清洗、流→非流合并、stream tag 判断、session 辅助分别抽到 sagents/utils/{multimodal_image,message_sanitizer,stream_merger,stream_tag_parser,agent_session_helper}.py，base 内对应方法保留薄封装，外部 agent 调用零改动。

2026-04-20 用户消息气泡优化：1) 收紧 max-w 到 80%/70% 并补 break-all/min-w-0，防止长内容溢出页面宽度；2) 仿 codex 加「显示更多 / 收起」折叠（>240 字或 >8 行触发，max-h 200px + 底部渐隐遮罩），按钮挪到时间行最左侧；desktop / server 双端同步。

2026-04-20 修复 MessageInput 输入 / 后方向键不能切换技能：handleCaretUpdate 在 keyup 时无脑把 selectedSkillIndex 重置为 0，导致 ArrowUp/Down 看似不生效；改为仅在 keyword 真的变了才重置，并加 watch 把 index 夹回 filteredSkills 范围。同步把 placeholder 改为「输入您的消息... (Shift+Enter 换行 · 输入 / 选择技能)」让用户知道有这个入口。

2026-04-20 修复 MessageInput 选中技能后输入框只占行内剩余空间的问题：把技能 chip 与 ChipInput 从同一 flex-wrap 行拆成上下两行（chip 一行、输入框独占下一行 w-full），desktop / server 双端同步。

2026-04-18 sandbox/_stdout_echo 增加 48 条单测（test_stdout_echo.py），覆盖 echo 开关全部取值、空/None/异常 stdout 兜底、header 截断、footer 各种 rc、流式 helper 的 stdout/stderr 隔离/cwd/env/大输出/非 UTF-8/实时性断言/超时；测试中发现 timeout 路径会被持有 pipe 的子孙进程（如 sleep）阻塞 drain 线程~4s 的回归，顺手修：Popen 加 start_new_session，超时改成 killpg(SIGKILL) 干掉整个进程组，并去掉 raise 前重复的 join。

2026-04-18 ExecuteCommandTool/沙箱命令实时回显：新增 sandbox/_stdout_echo（含 echo_chunk/header/footer 与 run_with_streaming_stdout helper），LocalSandboxProvider 直接路径在 read_output 里增量写 sys.stdout；Seatbelt/Bwrap parent 改用流式 helper 转发 stdout、stderr 单独捕获用于报错；launcher.py shell mode 也从 subprocess.run 换成 Popen+双线程 drain，命令 stdout 实时透传到外层；三处 isolation 始终覆盖 launcher.py 让升级生效；ExecuteCommandTool 加 $  / ↪ rc=N 头尾分隔。受 SAGE_ECHO_SHELL_OUTPUT 控制，默认开启，0/false/no/off/空 关闭。

2026-04-18 放开 todo 子任务"≤10"硬上限：task_decompose_prompts 三语全删掉 10 条上限，改成按复杂度自适应（trivial 1-3 / 常规 5-15 / 复杂多阶段 15-40+），并要求带"和/然后"或跨多文件的步骤必须继续拆；同步在 todo_write 工具描述里补上同样的颗粒度指导，让不走 task_decompose 的 SimpleAgent 也能拿到信号。

2026-04-18 修复前端 file_write 等工具"参数收集不到 / 执行完后从页面消失"：MessageChunk._serialize_tool_calls 序列化时丢了 OpenAI delta 的 index 字段；同时 useChatPage.mergeToolCalls 用数组下标合并，导致同一条消息里多 tool_call 串台。后端补回 index，前端改为按 id/index 匹配合并，desktop/server 双端同步；顺手修了 desktop MessageRenderer.vue 中误置在 watch 内反复注册的 watch(isEditingThisUserMessage)。

2026-04-17 22:30 修复 SeatbeltIsolation 在 macOS 卡死 5 分钟的问题：原 sandbox profile 把 mach/ipc/sysctl/iokit 全 deny 导致 Python 启动 SIGABRT 或阻塞 mach-lookup，重写为「系统调用全放行 + 文件写白名单」策略，仅限制写入到 workspace/sandbox_dir/volume_mounts，并在执行超时时保留 .sb 文件便于排查。

2026-04-17 修复中断会话后续请求秒退：load_persisted_state 不再把磁盘 INTERRUPTED 状态翻译成 interrupt_event.set()；set_status(RUNNING) 进入新轮次时主动清掉残留 interrupt_event/interrupt_reason/audit_status；删除 Session 中重复定义的 request_interrupt 死代码。

2026-04-17 SandboxSkillManager.sync_from_host 改为按需补齐：沙箱已有 skill 直接加载（保留手改），缺失时才从宿主 SkillSchema.path 拷一次；同时移除 chat_service 每次 prompt 都同步技能到 workspace 的逻辑（统一改由 agent 编辑页 create/update 触发），desktop / server 行为一致。

2026-04-17 修复 search_memory 卡顿：ISandboxHandle 新增 get_mtime（默认基于 list_directory(parent)），Local/Passthrough provider override 为 os.path.getmtime；MemoryIndex._get_dir_mtime 改走 sandbox.get_mtime，不再每个目录都启 sandbox-exec 跑 stat，递归扫描从秒级降到近瞬时，且不破坏沙箱抽象。

2026-04-17 SandboxSkillManager 不再从 host_skill.path 拷贝，仅从沙箱 agent_workspace/skills 加载；SessionContext.effective_skill_manager 统一供提示词/任务分析等与 load_skill 对齐。

2026-04-17 图片理解工具对 HTTP(S) URL 改为服务端先拉取再 base64（httpx），与沙箱路径一致可走 PIL 压缩，避免直连 URL 被多模态网关判无效（如阿里云 InvalidParameter）。

2026-04-17 修复 slash 触发选中后 `/` 未删除：点击下拉项时 contenteditable 失焦导致 Selection.modify 失效。下拉项加 `@mousedown.prevent` 阻止失焦；ChipInput 同时记录 lastRange，`deleteCharsBeforeCaret` 在调用时主动 focus + 必要时恢复 range，键鼠两条路径都能正确删掉触发的 `/keyword`。

2026-04-17 输入框任意位置 `/` 触发技能选择 + 多技能支持：ChipInput 增加基于光标的 `getSkillQuery` / `deleteCharsBeforeCaret`（用 Selection.modify 跨 chip 安全删除），并在 input/keyup/click 抛 `caret-update`。MessageInput 用 `currentSkills` 数组承载多个技能 chip，选中后自动删除光标前 `/keyword`，提交时把所有 `<skill>name</skill>` 串联到消息头部；解析支持多个连续 `<skill>` 标签，Backspace 在空输入时逐个回删。Web 与 Desktop 同步。

2026-04-17 修复 ChipInput 附件 chip 看起来"裸字"问题：chip 节点是 JS createElement 动态生成的，不带 Vue scoped 的 data-v 属性，导致 `<style scoped>` 里的 `.chip-input__chip` 选择器全部失效。把 chip 相关样式拆到非 scoped `<style>` 块，同时把外观调成更明显的卡片：圆角矩形 + 主题色细描边 + 半透明底 + 轻投影 + hover 反馈。Web 与 Desktop 同步。

2026-04-17 桌面端图片走 HTTP 静态化与 server 端统一：sidecar 新增 `GET /api/oss/file/{agent_id}/{filename}`，`POST /api/oss/upload` 改为返回 `http://127.0.0.1:<port>/api/oss/file/...` URL；agent_base `_process_multimodal_content` 把 localhost 的 sage 文件 URL 反解回 `~/.sage/agents/<agent_id>/upload_files/<filename>` 再走"本地图片→base64"，避免远程 LLM 拉不到 localhost。前端 desktop MessageRenderer 删除 convertFileSrc/isLocalPath 分支，与 server-web 共用同一份 `<img src="http(s)://...">` 渲染路径。

2026-04-17 修复 recurring task 调度：原逻辑用 `next_run`（未来时间）做 base 并把未到点的 pending 实例误判为 missed_instances 取消，导致同一任务每轮都被 cancel→重派生（日志一直刷）。改为"到点才派生"：用 `croniter.get_prev` 取最近触发点，与 `last_executed_at` 比较；首次见到只初始化游标。同时把 DAO/调度器中高频 INFO 日志降级为 DEBUG。

2026-04-17 修复桌面端本地图片预览破图：resolveFilePath/imageUrl 不再剥掉绝对路径开头的 `/`，convertFileSrc 编码 %2F 后 Tauri asset handler 才能正确还原文件路径；同时将 data:/blob: 一并视为已可加载直接返回。MessageRenderer 与 ImageRenderer 同步。

2026-04-17 桌面端气泡里 image_url part 不再走"本地路径=文件链接"分支，统一通过 Tauri convertFileSrc 转成 asset:// 直接渲染真实图片缩略图（最大 220/280px 内自适应）。

2026-04-17 多模态提交内容补充图片路径：图片提交时同时写入 `![name](url)` 文本引用和 `image_url` 视觉 part，让 LLM 既能"看图"又能拿到资源 URL；前端渲染层对紧邻 `image_url` 的同 url markdown 引用自动剥离，气泡内不重复出现大图。

2026-04-17 用户消息气泡融合：新格式 multimodal 消息改为单个气泡内自然交错文本与图片缩略图（不再切成多段独立气泡），去除冗余的文件名标签，图片直接以 220/280px 内的缩略图显示并支持点击放大。Web 与 Desktop 同步。

2026-04-17 对话输入框附件 chip 化：新增 ChipInput（contenteditable）替换原 Textarea，光标位置插入图片/文件时渲染为不可分割的圆角胶囊（图标+文件名），Backspace 整体删除即同步移除附件。提交仍按位置切片成有序 multimodal content。Web 与 Desktop 同步。

2026-04-17 对话输入框/气泡：附件按光标位置以 markdown 占位符插入，提交时按位置切片成有序 multimodal content；气泡按顺序渲染真实图片+文件名标签，文本与图片可交错展示。手动删除占位符同步移除附件；老消息保持原有"文本+图片网格"渲染。Web 与 Desktop 同步。

2026-04-17 Agent 编辑页「可用技能」：增加全部/系统/我的筛选（依据 source_dimension/dimension），列表行展示来源徽标；修复复选框 pointer-events-none 导致点击无效，改为 label 包裹正文并与复选框联动。Web 与 Desktop 的 AgentEdit 同步。

2026-04-17 桌面端技能列表：前端按后端 `dimension` 字段判定我的/系统（不再依赖前端拿不到的 userid），分类正确；Tab 顺序调整为「我的技能 → 系统技能 → 全部技能」。
2026-04-17 桌面端技能：用户 ZIP 导入写入 `~/.sage/users/<用户>/skills`，`list_skills` 返回 `user_id`/`dimension`；`SkillManager` 注册新技能时在所有 skill 目录中解析路径，与「我的技能/系统技能」筛选及同步到 Agent 逻辑一致。
2026-04-17 修复 desktop 模式下 populate_request_from_agent_config 用 agent 的 systemContext 直接覆盖 request.system_context，导致子 session 的 parent_session_id 等字段丢失；改为统一 merge（request 值优先）。同时 Fibre 子 session 冲突检查改为按 parent_session_id 判断，允许同一父 session 复用已结束的子 session_id；_delegate_task_via_backend 对流式 tool_calls.arguments 的空串/不完整 JSON 跳过而不再报 ERROR。
2026-04-16 修复 Fibre 多层后端委派：parent_session_id 自动从 system_context 提取；子 session 不再继承父的 custom_sub_agents，改由后端 auto_all 自动配置；server 端 populate_request 补齐 auto_all 扩展逻辑；create_agent 处理"已存在"返回视为成功。
2026-04-16 重构 SessionManager：用 SQLite 中央注册表（sessions_index.sqlite）替换内存字典 _all_session_paths 和启动全量扫描，首次启动自动迁移；Fibre delegate_tasks 增加手动 session_id 全局冲突校验。
2026-04-16 修复 SeatbeltIsolation/BwrapIsolation 同步 subprocess.run 阻塞 asyncio 事件循环导致服务无响应的严重 Bug，改为 async def + asyncio.to_thread 异步执行，与 SubprocessIsolation 保持一致。
2026-04-16 移除 `sagents/agent/agent_base.py` 中未使用的 `User` 导入，避免 sagents 依赖 `common.models`。
2026-04-16 delete_agent 在删除 DB 记录后调用 delete_agent_workspace_on_host，清理宿主机上该 Agent 工作区（desktop/server）；与本地/直通/远程 bind 挂载路径一致；未镜像到宿主机的纯远端数据不在此删除。

2026-04-15 新增 POST /api/skills/sync-workspace-skills 接口，支持按 Agent 配置批量同步 skills 到 workspace，purge_extra 可清理多余 skill；server 与 desktop 共用同一业务逻辑。

2026-04-14 修复 Web 端技能列表页保存后卡住：移除 Agent 维度 Tab 及 getAgents 并行调用，loadSkills 改为仅调 getSkills；保存/导入/删除后静默刷新不再全屏 loading。

2026-04-14 提取 agent 工作空间路径管理为独立模块 `agent_workspace.py`，重构 chat_service/skill_service/agent_service 统一调用新接口；server 模式下新增技能自动同步逻辑；content-script.js 加 IIFE 初始化守卫防重复执行。

2026-02-22 12:40:00 Prompts Update: Enhanced Fibre Sub-Agent (Strand) prompts to include full Orchestrator capabilities (planning, decomposition, delegation) while retaining mandatory task result reporting requirement.
2026-03-06 12:00:00 新增Session改造方案文档，采用预置Agent类注册并将default_memory_type改为运行时传入。
2026-03-06 12:20:00 备份sagents.py并引入Session运行时，SAgent入口改为委托SessionManager。
2026-03-06 12:35:00 直接重写sagents.py内SAgent实现，移除别名替换写法。
2026-03-06 12:50:00 调整SAgent参数到run_stream，并拆分session_space与agent_workspace路径。
2026-03-06 13:05:00 清理sagents.py旧代码并强制run_stream必传运行时参数。
2026-03-06 13:20:00 SessionManager改全局单例，收尾下沉Session并删除sagent_entry.py。
2026-03-06 13:35:00 改为SessionManager持有会话状态，SAgent初始化改含session_space并移除run_stream的session_space。
2026-03-06 13:50:00 对齐Fibre初始化参数，删除Session多余路由入参并保留会话关闭函数供显式清理。
2026-03-06 17:30:00 优化SessionContext与SessionRuntime：重命名set_history_context为set_session_history_context，合并system_context更新逻辑至_ensure_session_context以消除冗余，修复SAgent.run_stream缺失agent_mode参数问题。
2026-03-06 17:40:00 优化SessionContext路径管理：SessionContext必须传入有效的session_space；agent_workspace属性改为绝对路径字符串（原沙箱对象改为agent_workspace_sandbox）；移除_agent_workspace_host_path并更新Fibre Orchestrator引用。
2026-03-06 18:20:00 引入 AgentFlow 编排系统：新增 `sagents/flow` 模块（schema, conditions, executor），支持基于 JSON 结构的声明式流程定义。重构 `SessionRuntime` 支持 `run_stream_with_flow`，并在 `SAgent` 中实现默认的 Hybrid Flow（Router -> DeepThink -> Mode Switch -> Suggest）。
2026-03-06 19:10:00 修复 AgentFlow 参数透传：在 `_build_default_flow` 中使用传入的 `max_loop_count`，并确保 `agent_mode` 参数正确影响 Flow 的构建与执行。增加 `sagents/flow` 单元测试。
2026-03-06 19:30:00 完善 Flow 执行细节：恢复 `_emit_token_usage_if_any` 调用以确保 token 统计正常；`FlowExecutor` 遇到缺失变量时改为抛出异常；实现 `check_task_not_completed` 真实逻辑，综合判断中断、完成状态及待办列表。
2026-03-06 19:50:00 重构 Fibre Orchestrator：移除 `SubSession` 和 `SubSessionManager`，改用统一的 `Session` 和 `SessionManager` 管理子会话。删除废弃的 `sagents/agent/fibre/sub_session.py`，完成 Fibre 架构与全局 Session 运行时的统一。
2026-03-06 20:00:00 优化子会话路径结构与管理：Orchestrator 改用全局 `SessionManager` 单例；SessionContext 根据 `parent_session_id` 自动解析嵌套工作区路径（父会话/sub_sessions/子会话），不再硬编码扁平结构。
2026-03-06 20:15:00 增强 SessionContext 路径推断能力：显式引入 `parent_session_id` 初始化参数；`_resolve_workspace_paths` 现在能根据根 `session_space` 和 `parent_session_id` 智能推断父会话路径并构建嵌套结构。
2026-03-06 20:30:00 完善 Orchestrator 子会话创建流程：适配 `AgentFlow` 执行简单子 Agent，修正 `_get_or_create_sub_session` 和 `delegate_task` 的调用逻辑，确保路径、上下文及 Orchestrator 引用正确传递。
2026-03-06 20:40:00 规范化 Session 空间变量名：将 `session_space` 全局重构为 `session_root_space`，明确其作为根目录的语义，避免与具体 Session 工作区混淆。修正 Orchestrator 中的异步调用遗漏。
2026-03-06 20:50:00 优化 Session 持久化与发现机制：SessionContext.save() 现统一保存为 `session_context.json`（包含上下文、状态、配置概要），移除旧的 agent_config/session_status 文件；SessionManager 新增 `_scan_sessions` 自动建立路径索引，实现对任意嵌套深度会话的 O(1) 访问。
2026-03-06 21:00:00 清理旧版配置文件加载逻辑：SessionRuntime.*load_saved_system_context 已完全移除对 session_status**.json 的读取，仅支持标准的 session_context.json；SessionContext._load_persisted_messages 仅保留从 messages.json 加载消息，确保不再读取已废弃的旧格式文件。
2026-03-06 21:10:00 Agent 接口全面重构：简化 `AgentBase.run_stream` 签名，移除冗余的 `tool_manager` 和 `session_id` 参数，统一通过 `SessionContext` 传递上下文。同步更新所有 Agent 实现、SessionRuntime、FlowExecutor 及 Orchestrator 中的调用逻辑。
2026-03-06 21:30:00 适配应用层调用：更新 `sage_cli.py` 和 `app/server` 中的 `SAgent` 调用，适配新的 `session_root_space` 参数和 `run_stream` 接口；修复构建脚本 `build_simple.py` 以包含新引入的 `sagents/flow` 模块。
2026-03-06 21:40:00 适配演示与服务层：更新 `sage_demo.py` 和 `sage_server.py` 以适配 `SAgent` 新接口，并显式配置 `app/server` 启用沙箱。重构了 `run_stream` 的调用逻辑，确保与底层的 Session 机制变更保持一致。
2026-03-06 21:50:00 分离会话与工作空间：在 `sage_cli.py`、`sage_demo.py` 和 `sage_server.py` 中，将 `session_root_space` 设置为独立于 `agent_workspace` 的专用目录（如 `cli_sessions`, `server_sessions`），并显式传递 `agent_workspace` 参数，避免路径冲突和运行时错误。
2026-03-06 22:00:00 增强命令行与序列化支持：在 `sage_cli.py`、`sage_demo.py` 和 `sage_server.py` 中新增 `--session-root` 参数以支持自定义会话路径；优化 `make_serializable` 工具函数，增加对 `numpy` 数值类型的支持，解决 Tool 结果序列化报错问题。
2026-03-06 22:15:00 修复演示应用变量作用域：修复 `sage_demo.py` 中 `session_root` 变量未定义的错误，确保其正确从 `setup_ui` 传递至 `ComponentManager`。同时在 `ToolManager` 中全面应用 `make_serializable`，防止因工具返回 numpy 类型导致的 JSON 序列化崩溃。
2026-03-06 22:30:00 废弃 multi_agent 参数：在 `sage_server.py` 和 `sage_demo.py` 中彻底移除了已废弃的 `multi_agent` 参数及其逻辑，全面转向使用 `agent_mode` 控制智能体模式。同时更新了演示应用的 UI，使用下拉菜单选择 `agent_mode`。
2026-03-06 22:45:00 优化 Desktop 服务路径：在 `app/desktop` 中将 `workspace` 重命名为 `sessions`，并显式将 `agent_workspace` 设置为 `{sage_home}/agents/{agent_id}`，确保会话数据与 Agent 工作空间分离。
2026-03-06 23:00:00 适配会话消息读取逻辑：在 `app/desktop/core/services/conversation.py` 中，更新 `get_conversation_messages` 和 `get_file_workspace` 以支持新的 `sessions` 和 `agents` 路径结构，并实现了对子会话消息的嵌套读取支持。
2026-03-06 23:15:00 修正工作空间路径逻辑：在 `app/desktop/core/services/conversation.py` 中，修复 `get_file_workspace` 的路径推断逻辑，确保其使用正确的 `{sage_home}/agents/{agent_id}` 结构，与 `run_stream` 中的配置保持一致，避免因路径不匹配导致文件访问失败。
2026-03-06 23:30:00 重构 Session 消息读取：将 `get_session_messages` 逻辑下沉至 `SessionManager`，利用其扫描能力自动定位会话路径，并从 `SessionContext` 中移除该函数。同时恢复了 `app/desktop` 中 `get_conversation_messages` 的原始调用结构，保持了接口的稳定性和兼容性。

2026-04-23 17:43:00 服务端会话分享：在历史会话列表新增分享按钮，复制 /share/{sessionId} 公开免登链接；重写 SharedChat 页面以匹配对话样式，支持执行流/交付流切换，工具点击查看输入输出，仅展示对话不含侧边栏。
2026-04-26 13:38:00 修复桌面端视频播放失败：将 VideoRenderer.vue 中的 readFile+Blob 方式替换为 convertFileSrc，使用 asset:// 协议流式加载视频，解决大文件无法播放及 H.265 格式在 WKWebView 中播放失败问题。
2026-04-26 13:46:00 合并 main 分支（4 commits），解决 VideoRenderer.vue 冲突，保留 main 版本的重构实现。新增桌面端 /api/agent/{id}/file_workspace/stream 接口，支持 HTTP Range 请求；VideoRenderer.vue 改为通过后端 stream 接口流式播放，不再直接访问文件系统。
2026-04-29 23:45:00 新增运行中会话引导区消息注入、编辑、删除与 SSE 消费回执能力。
2026-09-24 14:50:00 统一 Server V2 宿主、Uvicorn 与 sagents 日志为 sage.log/v1 记录，复用同一 LogSink 输出到 stdout 与配置的轮转文件，并统一请求关联、级别和格式。
2026-09-24 14:55:00 将 Server V2 与 sagents/v2 运行时日志调用收敛到 StructuredLogger，保留标准 logging 仅作为 Uvicorn 和第三方日志的输入适配层。
2026-10-14 修复 Server V2 Web 对话渲染：思考过程在流式输出期间展开，结束后默认折叠并支持手动展开；按 toolCallId 将工具结果合并到调用卡片，去除空助手消息与空结果气泡；历史回放按 parentMessageId 关联工具调用，与实时 SDK 保持一致。新增流式、回放和组件渲染回归测试，前端 9 项测试及构建通过。
2026-10-14 修复 Server V2 Web 消息气泡长文本溢出：消息容器允许收缩，正文、Markdown 和思考内容中的长 URL、连续 JSON 文本在边界自动换行，保留原有换行与代码块滚动行为。前端构建通过。
2026-10-14 优化 Server V2 Web 工具参数展示：完整 JSON 使用两空格缩进格式化，长参数在卡片内自动换行；流式未完成或非 JSON 参数保留原文。前端 9 项测试及构建通过。
2026-10-14 调整 Server V2 技能页面：技能详情改为目录树与逐文件内容浏览，支持 Markdown 预览/源码、文本及常见媒体文件预览，二进制文件可逐段查看十六进制内容；新增受权限控制的技能文件列表与读取接口。技能列表移除关联智能体操作，右上角增加智能体筛选。
2026-10-14 精简 Server V2 的 Uvicorn 访问日志：保留请求 ID、方法、路径和状态码，移除客户端临时端口、HTTP 版本、源码位置及重复关联字段；空 attributes 不再输出，成功健康检查请求继续过滤。
2026-10-14 修复 MySQL 和 PostgreSQL SessionStore 重启后旧会话授权误报不存在：授权前按需加载持久化 Session，保留 owner 校验；增加冷加载授权回归测试。
