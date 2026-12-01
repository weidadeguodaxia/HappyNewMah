# P2 运维交接验收（2026-10-28）

> 后续开发更新：本页记录中发现的两项状态适配已完成代码修复，65 项回归通过；真实业务验收仍待完成。最新状态见 [状态适配修复](p2-state-adaptation.md)。


结论：本次数据库迁移、启动就绪、源码交接和运行开关启用的运维工作通过所核验范围的验收。P2 业务验收未通过，存在两个已隔离复现的应用协议适配问题。本轮没有创建 / 启停 / 删除真实用户容器，没有迁移业务库、重启服务或改变开关。

## 已核验

- 业务库 001、002 均已应用；user_runtimes 及 Profile 映射、任务阶段和授权版本字段存在。
- managerctl check 通过，平台进程运行。健康接口 HTTP 200，stage=P2-runtime，runtimeEnabled=true。以本次后续启用记录为准，早期交接结果中的旧 PID / P1 / false 属历史状态。
- 未登录访问 /api/runtimes 和 /api/operations 均为 401。
- hmc list_users 成功，runtimeIntegrationAllowed=true，network=none，宿主上限保持 5/4/2/16/8。当前仅 3 条历史 purged 记录，没有现存用户容器。
- 业务库没有运行环境、运行操作或 Profile 记录，没有正在失败重试的运行任务。
- 交接目录 manifest 的 7 个文件 SHA-256 全部匹配。
- 全部 JavaScript 回归 47/47 通过，0 跳过；JavaScript 语法检查通过。这些测试仍使用接口夹具，不能证明实际协议适配正确。

备份依据运维交接记录：采用数据库容器内 PostgreSQL 18.6 工具，归档目录和 SQL 解码检查完成。备份仅宿主 root 可读，本次没有独立读取归档本体，也未进行恢复演练。

## 两个开发阻塞

1. **Profile 的保守占额与实际状态被混用。** 实际控制器的 profiles 列表来自宿主注册记录，包含 running/enabled/uncertain；runtime_observations 才是本次原生进程观测。当前 profileList 仅返回 profiles.running/enabled。用交接的实际 Controller.profile 方法配合纯内存替身，复现了 profiles.running=true、uncertain=true，而 runtime_observations.state=stopped 的响应；应用仍解释为 running=true。创建中断后的宿主预留也不能据此当作原生 Profile 已存在。需分开建模占额与实际进程，缺少或未知观测不能宣告成功。

2. **用户注册状态与容器启停状态被混用。** 宿主注册 state=ready 表示用户环境已建成，stop_user 后不改为 stopped。status_user 返回的 running 才是容器实际状态。实际 Controller.status 的隔离复现得到 state=ready、running=false；现有 worker 却从 list_users.state 判断停止确认和是否恢复启动，会让停止任务一直重试，并影响容器恢复。需使用 status_user 的实时观测核对。

两项复现直接执行交接的控制器方法，以内存函数替代持久化和 Docker；没有真实运行副作用。证据见 [JSON 记录](p2-operations-acceptance.json)。

## 交接脚本修正及部署留档

原 scripts/host-p2-handoff.sh 使用管理容器的 pg_dump / pg_restore；实测版本是 PostgreSQL 17.11，不能用于 PostgreSQL 18 服务端备份。此前脚本未核对版本是开发侧遗漏，运维已使用 18.6 工具完成本次备份。项目脚本现已改为数据库容器中的工具，语法与五种假 Docker 场景（成功、数据库未运行、备份失败、归档不可读、迁移失败）通过。修正版尚未在真实宿主执行，本次备份和迁移无需重做。

安装中的 host_controller.py 与 controller-build/host_controller.py 校验和不同（分别以 4ec4eb9c、57e4c319 开头）。本次协议判断基于安装版本；后续应同步可复现的宿主构建 / 部署来源，并核对 runtime 构建源码与实际镜像内程序一致性。此项不影响本次源码交接已完成的结论。

接下来由开发侧修正状态归一化与 worker，补齐配置 / 凭据和 workspace 保留流程，再进行真实生命周期与恢复验收。运行开关已开启仅说明代码入口可用，尚无真实容器业务验收证据。
