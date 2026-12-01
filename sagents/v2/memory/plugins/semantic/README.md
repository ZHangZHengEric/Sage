# 结构化记忆插件

本插件把已确认的偏好、事实、操作经验和临时状态保存为结构化条目。SessionStore 保留原始历史和发布事实；独立 SQLite 保存有效记忆及可靠执行所需的功能状态。

实现默认关闭，仅在宿主显式绑定时生效。当前代码已经有隔离测试和本地构建验证，尚未部署，真实模型学习效果尚未评测。

## 能力与边界

| 能力 | 插件 | 职责 |
| --- | --- | --- |
| 记忆引擎 | `sage.memory.engine.semantic` | 显式写入、修正、遗忘、读取、画像和发布后任务投递 |
| 原子存储 | `sage.memory.managed-sqlite` | 有效记录、CAS、FTS、暂存、幂等回执、屏障与学习任务 |
| 工具组合 | `sage.memory.tools.semantic` | 复用标准工具，替换记忆搜索并提供记住、详情、修正和遗忘，服从当前 Run 的工具权限与读写开关 |
| 来源枚举 | `sage.memory.source-feed.sessions` | 对宿主选定的根 Session 树分页补扫、读取和复核授权 |
| Server 来源适配 | `com.sage.server.memory-source-feed` | 复用工作区 Session 归属目录，并复核外部入口授权 |
| 动态画像 | `sage.context.memory-profile` | 向请求注入当前有效记忆或详情导航，控制预算和重复内容 |

引擎、画像和工具是不同扩展面，可以按需选择。新引擎不能同时注入旧 USER / MEMORY 文件记忆。它不接管 SessionStore、上下文压缩、平台工作记忆或知识库。

`SemanticMemoryService` 和 `SemanticSessionAccess` 属于本插件，承担结构化记忆协调与删除屏障。未绑定引擎时继续选择既有 MemoryService 和 Session 访问类，不创建新协调服务或学习任务。准入策略、搜索投影和学习模型请求也由插件管理；引擎实例按 Agent 修订隔离。

工具组合替代 `sage.tool.official`，两者不同时绑定。搜索输出和缓存清理通过本插件及既有工具/扩展生命周期完成，官方 MemoryTools 和 OfficialToolRuntime 保持原实现。注册统一放在现有 `memory/registrations.py`，不增加独立注册入口。

## 原理架构图

实线表示调用或数据读取，虚线表示发布通知或后台补投。后台模型调用不在 SQLite 事务中执行。

```mermaid
flowchart TB
    subgraph host["宿主与既有框架"]
        config["显式插件绑定与 Agent 读写配置"]
        admission["Run 准入<br/>冻结身份、开关、授权代次"]
        session[("SessionStore<br/>原始历史、工具结果、发布事实")]
        history["Session 历史检索"]
        model["既有 ModelProvider<br/>有界辅助模型调用"]
    end

    subgraph semantic["可选结构化记忆"]
        service["SemanticMemoryService<br/>按 Run 解析受信作用域"]
        tools["记住 / 详情 / 修正 / 遗忘"]
        search["插件 search_memory<br/>有效记忆与历史证据分组"]
        profile["当前画像与详情导航"]
        engine["SemanticMemoryEngine"]
        feed["授权来源 feed<br/>SDK / Server 适配"]
        worker["MemoryLearningWorker<br/>持久任务驱动"]
        db[("独立 managed SQLite<br/>有效条目、FTS、版本、回执、暂存、屏障、任务")]
    end

    subgraph context["请求上下文"]
        request["上下文组装"]
    end

    config --> admission
    admission --> session
    tools --> service
    search --> service
    search --> history
    profile --> service
    service --> engine
    engine --> db
    session -. "已发布来源引用" .-> service
    feed --> session
    feed -. "分页返回来源" .-> worker
    engine -. "任务入库后唤醒" .-> worker
    worker --> db
    worker --> feed
    worker --> model
    profile --> request
```

宿主决定身份、工作区、插件组合和工具权限；模型只判断记忆内容。有效记忆只有一个写入中心。

## 显式写入与审核发布

调用工具前必须有真实 Run invocation，并通过当前 Agent 的开关、工具授权、Session 归属和祖先发布边界检查。作用域由程序生成，工具不接受模型任意指定用户或租户。

```mermaid
flowchart TD
    invoke["记住 / 修正 / 遗忘工具调用"] --> auth["检查 Run 授权与冻结的写开关<br/>解析 scope、来源及祖先发布边界"]
    auth --> intent["校验输入，构造稳定意图与幂等键"]
    intent --> receipt{"同一意图已有持久回执？"}
    receipt -- "是，意图相同" --> replay["返回已有回执"]
    receipt -- "幂等键相同、意图不同" --> conflict["明确冲突"]
    receipt -- "否" --> validate["读取目标条目<br/>校验 ID 和 expected_revision"]
    validate --> review{"当前或祖先 snapshot 尚未发布？"}
    review -- "否" --> commit["SQLite 原子提交<br/>版本、授权代次、Session 屏障、记录、FTS、回执"]
    commit --> result["返回 committed"]
    review -- "是" --> stage["持久化待发布变更与版本<br/>返回 pending_publication"]
    stage --> decision{"全部祖先通过审核且来源已发布？"}
    decision -- "拒绝或仍未发布" --> invisible["有效记忆保持不变"]
    decision -- "是" --> version{"暂存 revision / generation 仍匹配？"}
    version -- "否" --> blocked["整批 blocked，清除暂存正文"]
    version -- "是" --> batch["整批原子提交<br/>暂存置 published，清除暂存正文"]
    batch --> result
```

| 工具 | 输入 | 行为 |
| --- | --- | --- |
| `remember_memory` | content、kind | 生成稳定 ID；直接提交或暂存 |
| `get_memory` | memory_id | 返回当前可见正文、revision、时间与来源引用 |
| `revise_memory` | memory_id、expected_revision、content | 原位更新同一逻辑条目并递增 revision；不覆盖并发版本 |
| `forget_memory` | memory_id、expected_revision | 删除有效正文和 FTS 内容，建立旧来源重提炼屏障 |

显式写入本身不调用学习模型。普通 Run 的授权操作立即提交；snapshot 操作只在审核发布后进入有效记忆。修正不维护一套完整版本正文历史。

拒绝的 snapshot 不发布有效记忆；当前没有“拒绝时立即擦除所有暂存正文”的独立处理器。会话删除或工作区清空会清理相关暂存内容。

## 后台学习与恢复流程

只处理已完成、已发布、写开关开启且来源授权有效的 Run。普通完成通知和 source-feed 补扫走同一幂等任务入口；通知只入库和唤醒，不等待模型。

```mermaid
flowchart TD
    published["Run 已发布<br/>完成通知或分页补扫"] --> pending["先发布合法暂存操作<br/>再幂等投递来源任务"]
    pending --> claim{"SQLite claim 成功？"}
    claim -- "否" --> idle["等待唤醒或下一轮扫描"]
    claim -- "是" --> read["按来源读取授权证据<br/>用户表达、助手上下文、实际工具结果"]
    read --> candidates["读取当前 scope revision<br/>FTS 候选与有界近期条目"]
    candidates --> infer["一次模型调用<br/>同时提炼与合并"]
    infer --> validation["校验 JSON、证据引用、类型<br/>更新目标及 expected_revision"]
    validation --> reauth["模型返回后复核来源授权"]
    reauth --> atomic["SQLite 原子检查并提交<br/>scope CAS、租约、owner、token、代次、屏障"]
    atomic --> completed["记忆 / FTS / 回执与任务 completed 同时落盘"]
    read -. "来源丢失或权限撤销" .-> cancelled["任务 cancelled"]
    reauth -. "权限撤销" .-> cancelled
    infer -. "超时、格式或预算错误" .-> retry["retry_wait，保留任务"]
    validation -. "非法决策" .-> retry
    atomic -. "版本或租约冲突" .-> retry
    retry -- "退避到期" --> claim
```

模型决策中 `new` 和 `update` 形成写入；`conflict` 和 `ignore` 当前均跳过，不另建持久冲突候选。空决策也是一次合法处理，可以把任务标记 completed。版本冲突后的重试重新读取证据和候选，重新计算结果。

分页游标只是一次扫描的位置。完成扫描后从头补扫，因此能够发现晚发布的 snapshot；来源幂等状态保存在 SQLite，不把内存游标当完成水位。重启可从根作用域找到已持久化的私有子任务，无须等待 feed 再次返回同一来源。

### 学习任务状态

```mermaid
stateDiagram-v2
    [*] --> pending: 授权来源幂等入库
    pending --> running: claim，递增 token
    retry_wait --> running: 到达重试时间后 claim
    running --> retry_wait: 可重试失败
    running --> running: 租约到期，新 owner 重新 claim
    running --> completed: 原子提交或合法空结果
    pending --> cancelled: 会话删除或工作区清空
    running --> cancelled: 来源丢失或授权撤销
    retry_wait --> cancelled: 会话删除或工作区清空
    pending --> blocked: 来源被遗忘屏障抑制
    running --> blocked: 来源被遗忘屏障抑制
    retry_wait --> blocked: 来源被遗忘屏障抑制
```

`token` 递增用于拒绝旧持有者提交；`generation` 表示遗忘或清空后的授权代次。租约有效性在数据库事务内检查。一次遗忘还会使同 scope 的无关未完成任务重新 pending，并使旧 token 失效；相关来源保持 blocked。

进程关闭取消执行载体，持久任务保留，running 租约到期后可重新领取。当前 worker 不周期续租；单次处理受模型时限和有限租约约束，过期则提交失败。

## 读取与上下文流程

读取结果只保留当前 scope 中 active 且未过期的条目。画像读取前后核对 scope revision；变化时最多重新计算三次，不返回已失效投影。

```mermaid
flowchart TD
    request["请求读取记忆"] --> scope["检查读开关与 Run 授权<br/>解析受信 scope"]
    scope --> path{"读取入口"}
    path -- "画像" --> profile["有界读取有效条目<br/>偏好优先，核对 scope revision"]
    profile --> budget["预算内放正文或摘要<br/>超预算放 get_memory 详情导航"]
    budget --> context["动态上下文片段"]
    path -- "search_memory" --> effective["FTS / BM25 有效记忆摘要"]
    path -- "search_memory" --> history["既有 Session 历史检索"]
    effective --> grouped["effective_memories 与 historical_evidence 分组返回"]
    history --> grouped
    path -- "get_memory" --> detail["按 scope 与 ID 读取当前有效正文"]
```

画像和搜索以 `memory_id + revision` 识别已经注入的版本，减少同一版本重复进入上下文。搜索不会递归扫描工作区文件。到期条目退出正常召回，当前没有自动清理过期正文的后台任务。

## 遗忘、删除与隔离

| 操作 | 正文与任务处理 | 原始 Session 历史 |
| --- | --- | --- |
| 遗忘一条记忆 | 删除有效正文与索引；屏蔽该条目的旧 Session + Run 来源；撤销旧 worker token | 保留，仍可作为历史证据查询 |
| 删除 Session 树 | 先建立实例屏障；成功后删除对应 session scope 记忆、清暂存并取消任务 | 由既有 SessionStore 删除 |
| 清空工作区 | 推进独立 workspace 授权代次，清理目标及相关私有范围的记录、暂存和任务 | 由宿主原有清理流程处理 |

### Session 删除流程

```mermaid
flowchart TD
    delete["宿主请求删除 Session 树"] --> authorize["核对归属，枚举 Session 实例"]
    authorize --> prepare["建立本次删除的临时屏障<br/>递增相关任务 token，保留暂存正文"]
    prepare --> canonical{"既有 canonical 删除成功？"}
    canonical -- "明确拒绝" --> rollback["只撤销本次临时屏障<br/>保留记录、暂存和完成回执"]
    canonical -- "结果不明" --> uncertain["保留屏障与恢复记录<br/>重新对账持久状态"]
    rollback --> failure["返回删除失败"]
    canonical -- "是" --> purge["永久屏蔽旧 Session 实例<br/>清 session scope 记录与暂存，取消未完成任务"]
    purge --> done["完成删除"]
    purge -. "清理故障" .-> guarded["屏障保留<br/>新实例使用不同命名空间"]
```

新 session scope 的命名空间由 canonical Session ID 与 Session 创建时刻生成。即使同 ID 被重新创建，也不能读到旧实例的私有条目。并发删除的回滚只能撤销自身 attempt，不能撤销其他删除或永久屏障。

删除 Session 不自动删除已积累的工作区范围记忆。需要删除某条有效记忆时使用 `forget_memory`；需要清整个工作区时由宿主调用工作区清理能力。恢复复用插件 worker，不新增独立跨库守护进程。

准入回执持久冻结授权代次。删除恢复记录与屏障原子落盘，启动和后台按页对账：已消失或重建的旧实例完成清理，明确回滚的原实例撤销自身屏障，仍存在的 pending 实例不猜测回滚，可重试删除。提交结果不明时保留记录和屏障；某次回滚失败不阻断其他实例处理。只读模式可以运行恢复而不调用学习模型。

canonical 删除在原有树锁内验证所有权、实例和准备的后代集合。暂存发布核对确切批次，临时屏障不清正文，过期行也不连带清除新版操作。来源补扫跳过已删除 Session，明确撤权取消任务；后台 Run 与普通子 Run 使用相同的来源审核和授权代次边界。

私有子 Agent 保留自身 scope，默认不提升到根。workspace 清空即使发生在“历史已发布、任务尚未入库”的窗口，旧来源也会因冻结的 authority generation 不匹配而被拒绝。

## 配置与初始化

| 配置 | 默认 / 条件 |
| --- | --- |
| `memory.engine` | 默认无绑定；要求 provider 完整支持 managed-mutations |
| `memory.source-feed` | 自动写开启时必须显式绑定，以便恢复补投 |
| `runtime.start_workers` | 以宿主最终 runtime 配置为准；false 时不启动学习 worker，任务仍可持久化 |
| Agent `memory.recall` | 控制读取和画像，仍需相应工具权限 |
| Agent `memory.auto_write` | 控制显式写入与来源学习 |
| `profile_max_chars` | 默认 4,096 字符 |
| `max_content_chars` | 默认 16,000 字符 |

服务对话选中存储插件后，创建实例时自动准备目录和 `semantic-memory.sqlite3`，无需手工初始化或另配 `path`。它与官方 `memory.sqlite3` 共用宿主记忆根目录，使用独立文件；完整建表后原子发布，并发创建复用完成的库，权限为 0600。已有库只校验，不覆盖或自动升级。安装、导入、注册及未选中插件的运行不会创建新库。只有 SQLite，没有旧数据迁移或新 libSQL 兼容分支。存储说明见 [managed SQLite](../managed_sqlite/README.md)。


## 当前验证范围

核心存储、工具、发布、学习恢复、删除保护有本地隔离测试。安装包与初始化已验证；真实模型效果和目标部署仍未完成。Desktop 保持默认流程，不属于新插件接入范围。详见 [使用与验证说明](../../../../../docs/zh/memory/semantic.md)。
