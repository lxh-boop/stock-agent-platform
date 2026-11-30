# Stock Agent — 独立任务执行服务改造

## 1. 拆分范围

本次是从模块化单体走向微服务的第一阶段，按长任务的业务执行边界拆分，而不是把每个 Python 文件单独部署。

| 服务 | 负责内容 | 入口 |
|---|---|---|
| frontend | React、Nginx、公网入口（3000） | 原入口不变 |
| api | 用户认证、业务查询、任务提交、审批入口、SSE、日更调度触发 | 原 FastAPI |
| agent-worker | Agent 新运行、审批后恢复、原 Agent Harness 和工具调用 | server.task_runtime.service --role agent |
| research-worker | 策略回测、因子分析、选股研究执行 | --role research |
| market-worker | 行情日更、滚动更新、模拟盘更新/回填、新闻调整 | --role market |
| postgres | 既有业务库、按用户隔离 schema、持久任务与事件队列 | 内部服务 |
| neo4j | 既有金融图谱 | 内部服务 |

三种执行服务各自拥有独立进程生命周期、并发上限、容器资源配额和健康检查；共享一个已审核的 Python 镜像，不重复安装依赖。API 对这些任务只写命令和查询状态，不再创建其执行进程。没有新公网端口、Redis、RabbitMQ 或 Kubernetes。

当前仍共享 PostgreSQL 与账号 workspace。账户、交易、行情查询、RAG 等同步领域能力仍是既有 Python 模块；Agent 内部调用不伪装成远程 RPC。本次尚未形成 database-per-service 的完整领域微服务，不宣称跨服务事务 exactly-once。后续若确有独立业务 API/数据库的需要，再用领域 API、Outbox 和读模型替换共享读写。

## 2. 调用链

    React -> Nginx -> API（身份认证、校验、原审批）
                      |
                      v
                  PostgreSQL task_runs / task_events
                     /        |        \
                 Agent     Research     Market
                 executor   executor    executor
                     \        |        /
                原领域服务 / 数据库 / 原用户目录

API 返回 Task ID；消费者根据服务类型领取任务；前端继续用原任务查询和 SSE。Agent 提交回测时只创建 research 命令，回测由 research-worker 执行，不占 Agent 的子进程。

### 数据和安全

- server-owned execution_service 决定任务归属；客户端不能指定消费者。
- PostgreSQL 事务内创建任务及初始事件；FOR UPDATE SKIP LOCKED 原子领取。每个服务角色用会话级 advisory lock 防止双实例同时运行，角色内默认一个子进程；不支持随意横向复制相同角色。
- claim_token 约束状态及事件写入，外部客户端不可见。API 重启只恢复 api 自己的任务，不改三个独立服务的状态。执行服务重启保留未领取的 queued，已领取的 running/cancelling 标 interrupted，不盲目重放交易或审批。
- 排队取消原子变为 cancelled；已领取任务先 cancelling，执行服务负责终止。正常完成/取消竞争按数据库终态处理。对于已产生的业务副作用仍需使用既有审批、幂等与核对逻辑；不能把取消等同于交易回滚。
- 每个独立 Worker 按原 owner_id 校验账户仍有效。Agent 使用提交时冻结的 API 模型 profile 描述，执行时只读取本人已保存的密钥并验证 endpoint/model/config hash；不把明文密钥写入队列、不回落系统公共密钥。若配置变化则拒绝并要求重新提交。独立部署不支持原来容器 loopback 的 Ollama 配置；使用已保存 API 模型。
- 数据库新增 execution_service（历史默认 api）、claim_token 和索引，延续原加法式 runtime_schema 迁移。无表删除、无数据迁移覆盖、无账户格式变更。

## 3. 部署方式

### 服务器资源

原生产 Compose 备注为 4C4G（须以你的实际服务器为准）。默认拆分版三个执行容器、API、数据库和前端的内存上限合计约 7.6 GiB，不是实际内存预留；建议 8 GiB 或以上。4 GiB 环境不能承诺稳定运行完整模型/回测/日更，默认 gateway 会拒绝低于 7 GiB 可见物理内存的 split 发布。若仅为低负载测试，可先核实实际内存、调整 server.env 中各容器的内存上限、保持各 worker 并发 1，并显式设置 STOCK_SPLIT_ALLOW_LOW_MEMORY=1；这是风险自担的测试选项，不是性能证明。

### 使用现有 GitHub Actions（推荐）

1. 审核并合并完整 PR，确认最新 commit 的所有 CI 通过。
2. 一次性升级服务器上的 restricted gateway（它不在业务源码目录内，旧版本不识别 deploy-split）。通过原来的普通 SSH 登录，使用已审核的提交 SHA，从 GitHub 取 deploy/actions/server_gateway.py，先比对代码与摘要、编译检查；保留旧入口备份，再将新版替换到 ~/.local/lib/stock-actions/server_gateway.py，权限 600。无需修改 authorized_keys 或上传私钥。不要运行 install_gateway.py 重新安装密钥。
3. 安排维护窗口，停止新提交、暂停定时任务，处理完排队/运行/审批任务；确认数据库备份和独立密钥备份。不要强行把活动写操作当成已取消。
4. GitHub Actions -> Tencent Server Operations -> Run workflow (main):
   - operation = deploy-split
   - revision = 已审查并通过 CI 的完整 40 位 SHA
   - confirmation = DEPLOY-SPLIT
5. 网关校验源包与资源、构建一次 API 镜像、备份、检查无活动任务、停止旧应用/消费者、运行增量初始化，启动三类执行服务并检查健康，再启动 API、前端。保留原卷、文件及旧镜像。出现失败时查看服务器私有日志，不自动恢复生产数据库。

回退时，在维护窗口确认无队列或活动任务，选择已审核的旧 revision 并使用 operation=deploy、confirmation=DEPLOY；新版 gateway 会停止旧的 split 消费者，恢复本地模式。不要在分布式任务排队期间仅修改环境变量为 local，否则这些命令将无人消费。已有审批逻辑继续用原 run/checkpoint。

### 手动 Compose（已将审核后的代码安全更新到服务器且备份后）

    docker compose -f docker-compose.prod.yml -f docker-compose.microservices.yml --env-file deploy/server.env config --quiet
    docker compose -f docker-compose.prod.yml -f docker-compose.microservices.yml --env-file deploy/server.env build api frontend
    docker compose -f docker-compose.prod.yml -f docker-compose.microservices.yml --env-file deploy/server.env up -d agent-worker research-worker market-worker api frontend
    docker compose -f docker-compose.prod.yml -f docker-compose.microservices.yml --env-file deploy/server.env ps

必须在维护窗口、无旧任务后启动；不要用 down -v，不要删除或重新创建数据库卷。此手动方案不替代网关的备份。

## 4. 验收清单

- Compose 七个服务正常；只有前端有宿主机端口映射。各执行服务健康。
- 登录普通用户、提交 Agent 任务：execution_service=agent，先 queued，再 claimed/running，最后 succeeded/failed；原 SSE 仍可用。
- Agent 发起已审批的回测，回测独立进入 research；同一 request_id 仍返回同一 Task ID；报告保持原归属。
- 日更/模拟盘长任务进入 market；禁止真实交易。
- 回测运行时重启 API，执行服务不重启，任务仍能完成，浏览器恢复后可查询结果。只能在隔离测试环境先做故障注入。
- 停止某执行服务后提交任务：仍保留 queued；恢复服务领取。排队取消不会再被领取。已领取任务异常停止后标 interrupted，不自动重放。
- 不能跨账号访问任务；错误 claim 不允许更新；模型端点变更后不得把新密钥发送到旧端点。
- 用真实测试账号执行 docs/DAY7_ACCEPTANCE.md；观察 CPU、内存、OOM 和耗时。离线 CI 不代表线上资源与真实模型效果已验证。
