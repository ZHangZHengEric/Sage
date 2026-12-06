# Sage Server 部署

本目录维护 Server 与 Web 的独立部署。v2 配置详见 [服务指南](../app/v2/server/README.md)，仅支持单 worker。v1 的部署文件与说明位于 [app/v1/deploy](../app/v1/deploy/README.md)。

- `deploy/compose_v2.sh`：v2 部署入口
- `deploy/standalone/`：v2 Compose 和 nginx 配置
- `deploy/images/`：v2 镜像及沙箱前端测试工具构建资源

## Docker Compose

`deploy/compose_v2.sh` 使用 `deploy/standalone/docker-compose.yml`，仅启动 `sage-server-v2`、`sage-web-v2`。后端通过 Python 3.12 执行 `python -m app.v2.server`；Web 构建自 `app/v2/server/web`，Nginx 代理 `/api`、`/a2a` 等 v2 路由并支持 SSE。

V2 后端镜像与源码安装统一使用根目录 `pyproject.toml` 的核心依赖及 `server,postgres,otel` extras。镜像先读取元数据安装依赖以保留缓存，再通过 `--no-deps` 安装源码。Desktop 使用 `desktop` extra；v1 独立使用 `app/v1/requirements.txt`。

该镜像不预装旧版抓取和文档处理工具包；在容器内执行需要这些包的 Skill 或自定义 MCP 子进程时，需在自定义镜像中按其要求安装依赖。修改业务源码仍可复用依赖层，修改 V2 专用依赖文件才会使该层重新安装（前置构建层不变时）。

在仓库根目录执行：

```bash
cp .env.example deploy/standalone/.env
# 编辑 deploy/standalone/.env，填写 MySQL 或 PostgreSQL URL、随机 JWT 密钥和管理员密码
# JWT 密钥可用 openssl rand -hex 32 生成
deploy/compose_v2.sh up -d --build
```

Web 地址为 `http://localhost:32001/`（Studio 为 `/studio`），后端为 `http://localhost:32000`。宿主机端口分别由 `SAGE_WEB_PORT`、`SAGE_SERVER_PUBLISHED_PORT` 控制；容器内部后端固定监听 `8090`。`SAGE_SERVER_PUBLIC_URL` 填浏览器/外部 Agent 实际可访问的 Web 地址。

v2 不读取旧版 MySQL 分项变量、`SAGE_JWT_KEY`、OpenSandbox 或 S3 配置。已有旧模板 `.env` 需要按新模板更新，必要配置为：

```dotenv
SAGE_SERVER_MYSQL_URL=mysql://sage:password@host.docker.internal:3306/sage_v2
SAGE_SERVER_JWT_SECRET=replace-with-a-random-secret-at-least-32-bytes
SAGE_SERVER_ADMIN_USERNAME=admin
SAGE_SERVER_ADMIN_PASSWORD=change_this_admin_password
```

使用 PostgreSQL 时，删除或注释 `SAGE_SERVER_MYSQL_URL`，改为：

```dotenv
SAGE_SERVER_POSTGRES_URL=postgresql://sage:password@host.docker.internal:5432/sage_v2
```

两种 URL 只能设置一个。v2 镜像包含 PostgreSQL 驱动；数据库需预先创建并允许该账号建表、建索引。未配置 Redis 时 PostgreSQL 自动选择 `sage.session.postgres`；配置 `SAGE_SERVER_REDIS_URL` 后自动选择 `sage.session.redis-postgres`，提供共享状态、跨实例订阅、原子执行权校验和 PostgreSQL 归档。设置 `SAGE_SERVER_SCHEDULER_PLUGIN=sage.scheduler.redis-distributed` 可启用分布式调度及后台任务，与 Redis/MySQL 使用相同执行协议。MySQL 与 PostgreSQL 的现有数据不会自动互相迁移。远程连接可在 URL 中设置 `sslmode=verify-full` 等 libpq 连接参数。

MySQL 请准备独立的 `sage_v2` 数据库及账号权限，不与 v1 共用业务表。URL 中用户名和密码的特殊字符需要百分号编码，例如 `@` 写为 `%40`。同机 MySQL 使用 `host.docker.internal` 和宿主机映射端口；远程 MySQL 使用可访问的 IP 或域名。Compose 不启动 MySQL、Redis、RustFS 或观测服务，也不依赖外部共享网络。

长期记忆和会话检索索引使用本地 SQLite，持久化目录沿用 Server 数据目录。

```bash
deploy/compose_v2.sh build sage-server
长期记忆和会话检索索引使用本地 SQLite，持久化目录沿用 Server 数据目录。
```

已有 SQLite 记忆的部署使用[数据导入命令](../app/v2/server/README.md#长期记忆与会话检索索引)。

数据与日志分别持久化到 `${SAGE_ROOT}/sage-server/data`、`${SAGE_ROOT}/sage-server/logs`；相对路径以 `deploy/standalone/` 为基准。只运行单个后端进程，并发额度通过 `SAGE_SERVER_MAX_CONCURRENT_RUNS` 等变量设置。

默认的进程内调度器支持管理员通过 `GET /api/admin/runtime/concurrency` 查看当前并发，并通过 `PUT /api/admin/runtime/concurrency` 在线修改。

```json
{"max_concurrent_runs": 16, "max_concurrent_runs_per_user": 4}
```

修改后立即应用到 Run 调度和全局模型调用配额。调低时，在途工作自然完成，排队任务随额度释放继续执行。新值写入数据卷的 `config/run-concurrency.json`，后续启动优先使用该文件。Redis 分布式调度的并发额度由部署配置管理，接口返回 `hot_reload_supported: false`。

V2 镜像自动创建 `sage-sandbox` 用户（UID/GID `10001:10001`），服务主进程继续以 root 运行，沙箱命令降权后执行。镜像默认设置 `SAGE_SERVER_LINUX_EXECUTION_UID/GID`，已有 `.env` 无需补充即可生效。服务仅调整各用户 `workspace` 及子 Agent 工作目录的属主，不递归修改挂载目录、已有文件、数据库或日志；拒绝通过符号链接调整目录。宿主机无需创建同名账号。如需匹配已有非 root 目录，可在 `.env` 同时覆盖这两个数字 ID；已有文件的读写权限仍需与该身份匹配。NFS root-squash 等禁止 root 修改属主的挂载需由宿主机管理员预先设置工作目录权限。

后端 Compose 的 `systempaths=unconfined` 允许内层 bubblewrap 在独立 PID/user namespace 中挂载 `/proc`，否则 Docker 默认遮蔽的 proc 子挂载会触发 `bwrap: Can't mount proc on /proc: Operation not permitted`。该设置取消外层容器的默认系统路径遮蔽/只读限制；内层沙箱仍保留非 root 身份、独立命名空间、能力清除和 seccomp，不使用 privileged 或宿主机 PID namespace。修改后需要 `deploy/compose_v2.sh up -d --force-recreate sage-server` 重建容器，仅 restart 不会应用新的权限设置。

根目录 [`.env.example`](../.env.example) 是 Server 与 Compose 共用的唯一环境变量模板。脚本默认读取 `deploy/standalone/.env`，不受调用时工作目录影响；可用 `ENV_FILE=/path/to/.env` 指定其他配置，显式传入的相对路径以当前工作目录为基准。数据与日志的相对路径仍以 `deploy/standalone/` 为基准。项目名默认为 `sage_standalone`，可用 `SAGE_COMPOSE_PROJECT_NAME` 覆盖。支持 `deploy/compose_v2.sh down`、`deploy/compose_v2.sh logs -f sage-server` 等 Compose 命令，可从任意工作目录调用。

Server 本地沙箱的预装前端测试环境、离线调用及隔离限制见
[前端测试环境说明](images/frontend-test/README.md)。

## withling 后端自动恢复

Sage 收到停止信号后给 HTTP 连接 15 秒排空。进程的总退出期限为 60 秒，超时会向标准错误写出线程栈并退出，由 Docker 的 `restart: always` 拉起。

withling 的 `sage-v2-recovery.timer` 每 30 秒检查当前发布。后端容器连续至少三次未通过 `/livez` 且宿主机直接复核失败时，巡检会重启该容器，给进程 65 秒退出。同一容器两次巡检重启至少间隔 10 分钟。巡检与切流使用同一把锁。数据库、Redis 和公网入口就绪状态仍由 `sage-v2-verify.timer` 独立检查。

安装时将 `recover_v2.py` 放在宿主机 `release_v2.py` 旁，将本目录的 `sage-v2-recovery.service` 和 `sage-v2-recovery.timer` 安装到 `/etc/systemd/system/`，执行 `systemctl daemon-reload` 和 `systemctl enable --now sage-v2-recovery.timer`。可用 `journalctl -u sage-v2-recovery.service` 查阅重启记录。

## withling 蓝绿发布（包括后端热修复）

统一使用 `release_v2.py`，不再单独替换在线后端容器。每个 release 创建独立 Compose 项目和网络，前后端名称及 Web upstream 从同一个 release ID 生成。需要 Linux、Python 3、Docker Compose v2、Caddy 和 root 权限。使用不可变镜像 tag（推荐 digest）；先在构建环境构建并将两份镜像放到部署主机。

复制 `deploy/release_v2.example.json` 为受限权限的发布清单，填写唯一 release ID、镜像、两个空闲的候选端口，以及每个入口当前的端口。`env_file` 和 `data_root` 必须指向该环境的实际配置与数据。新旧实例并行前，确认 Redis/数据库的分布式执行和调度配置支持并行实例；数据库迁移必须保持旧版本兼容，否则不要使用蓝绿发布。

如果部署主机的 Docker 默认地址池已满，在发布清单中填写 `network_subnet`，指定与现有 Docker 网络和主机路由均不重叠的 IPv4 网段。

在部署主机执行：

```bash
python3 deploy/release_v2.py prepare /path/to/release.json
python3 deploy/release_v2.py cutover /path/to/release.json
python3 deploy/release_v2.py verify /path/to/release.json
# 观察期内需要回滚时
python3 deploy/release_v2.py rollback /path/to/release.json
```

`prepare` 从现有 Compose 配置生成一整套候选前后端，向后端注入 `SAGE_SCHEDULER_RELEASE_ID`。候选版可以通过健康检查，等待 Redis 中的活动版本切换后才领取任务。生成的配置包含环境变量，保存在权限受限的 release 目录中，不应提交 Git。验收同时检查 API 和前端入口的 readiness JSON、health、登录接口空请求返回 422。业务级验收还应使用专用测试账号验证会话读取和 SSE。

`cutover` 使用发布锁，检查旧端口唯一匹配并备份入口配置。Caddy 配置校验通过后，先将 Redis 活动版本从 `previous_release` 切换到 `release`，再重载 Caddy。旧 worker 只能继续处理已领任务。两个域名均经过完整链路验收，默认观察 60 秒。切换或验收失败会恢复 Redis 活动版本和入口，并验证恢复后的公网链路。进程被 SIGKILL 或主机掉电时，使用 release 目录的 `rollback.json` 和 rollback 命令恢复。回滚会拒绝覆盖后续发布或人工改动的入口配置。

从不支持事件引用回执和存储历史窗口检查点的版本升级时，先用 `legacy_session_writes: true` 发布过渡版本。过渡版本可读取两种格式，首次发布仍写旧格式。旧 worker 排空后，再以新的 release ID 发布并省略该字段来启用新格式。之后如需回滚，应回到可读取两种格式的版本。

首次启用检查点历史引用时，先发布支持引用读取的镜像，保持 `checkpoint_history_references` 为默认的 `false`。上一版排空后，再用同一镜像发布并设为 `true`。需要回滚时，使用支持引用读取的过渡版镜像。

同一环境的新副本使用相同的发布 ID、Redis 和数据库身份。它们共享队列、租户配额与会话，并通过任务租约及 fencing token 区分写入所有权。独立环境使用各自的数据库身份和 Redis 配置。首次启用交接时，`previous_release` 填 `null`。此前的旧镜像没有版本检查，须在维护窗口先暂停旧版流量，排空并停止旧 worker，再切换公网入口。如果要临时回滚到该旧版，需重新启动旧实例。

新版通过观察期后，安全排空旧 worker，再停止并移除上一版 Sage v2 的前后端容器，删除对应的旧版镜像。核对旧容器和镜像引用均已消失、共享 Redis 队列只由当前版本领取任务，并再次验证公网入口。完成这些检查后才算发布结束。清理范围为上一版容器和镜像，生产共享数据卷及发布记录继续保留。若清理后需要回滚，先重建或拉取对应版本的镜像，再依照发布记录恢复旧实例和入口。

持续监测可通过 systemd timer 每分钟运行当前 release 的 `verify` 命令。巡检等待发布锁释放后读取最新清单，然后检查本机和公网入口。检查失败以非零退出码写入 journal，接入现有告警平台。Docker unhealthy 只提供状态，不代表会自动重启或发送告警。

withling 已安装工具至 `/opt/sage-release/deploy/release_v2.py`，当前巡检清单为 `/opt/sage-release/current.json`，定时器为 `sage-v2-verify.timer`。示例中的 `monitor_manifest` 指向这份已存在的巡检清单；切流和回滚会一起更新它，使巡检跟随当前版本。其他主机未安装巡检时可删除该字段。查看最近结果：`journalctl -u sage-v2-verify.service -n 30`。当前巡检不发送外部通知。
