# 用户环境 PostgreSQL

2026-11-06 后续：容器内数据库使用说明已合并到统一 `/run/hm-postgresql/client/ENVIRONMENT.md`，旧 `README.md` 为其兼容链接；同时提供自动同步的账户/组权限、资源与隔离边界。数据库权限和凭据不变，本页下方原 README 路径继续可读。当前同步实现与发布入口见 [统一环境描述](agent-environment.md)。

2026-11-06：已开发并发布到现有服务，完成生产 Chrome DevTools 与真实 Codex 使用验证。助手为 Codex，Hermes 已下线。实际验证结果见本页末尾。

## 分配与连接

每个用户环境一个独立 PostgreSQL 18 容器、独立业务数据库 `app` 和业务账号 `app_user`。默认聊天和该用户的各项目共享数据库；项目不是安全隔离边界。平台核心 PostgreSQL 不供助手访问。

创建环境时，可信宿主控制器分配数据库、初始化权限并等待数据库就绪，再创建用户容器。已有环境在本次发布中保留数据重建。单独重启或升级 Codex 不重建数据库。

用户容器与数据库容器均保持 `network=none`。专属只读目录 `/run/hm-postgresql/socket` 提供 Unix socket；数据库不监听 TCP、不加入平台网络、不发布端口。用户只能看到本人的 socket 与客户端文件，不能读取 PGDATA、宿主注册表或管理员凭据。

管理员初始全局指引 `backend/default-global-agents.md` 指引 Codex 读取 `/run/hm-postgresql/client/ENVIRONMENT.md`，旧 `README.md` 入口继续兼容。全局正文由管理端模型出口独立提供，不再放入公共 `codex/AGENTS.md`。环境说明包含 psql/Python 示例、权限、容量、生命周期和备份方式，不含密码。容器设置 `PGSERVICE=workspace` 和 `PGSERVICEFILE`；密码保存在用户可读的只读 `pgpass`（UID/GID 10000、0400）文件。业务凭据不通过网页 API 返回。没有将平台库或模型厂商凭据复制给用户。

用户镜像安装 PostgreSQL 18 客户端和 `psycopg 3.2.13`；基础镜像继续不预装任何 Agent。初始化仍在线安装 Codex，已安装版本在重建后复用。

## 权限与资源

- `app_user` 是普通登录角色，最多 10 个连接，仅有业务库 CONNECT 与 `app` schema 内建表、索引和读写权限。数据库本身由管理员角色持有；撤销 public schema 权限及其他默认库的公共连接权限。
- 不赋予超级用户、创建角色/数据库、复制、BYPASSRLS、宿主文件和程序执行权限。管理连接为数据库容器内 postgres UID 的 peer 认证，不向助手提供管理员密码。
- 每个实例固定 0.5 CPU、512 MiB 内存及 swap 总上限、128 个进程；只读根文件系统、cap-drop ALL、no-new-privileges，Docker 日志最多两份各 1 MiB。
- 数据库存储使用独立的 **2 GiB ext4 文件系统**，含表、索引、系统表、WAL、临时文件和文件系统开销。可存业务数据少于 2 GiB；磁盘耗尽可能导致该用户实例写入或启动失败，需要显式恢复，不自动清空数据。
- backing file 预分配实际空间，mkfs 禁止 discard，避免把稀疏文件标称大小当成物理预留。创建前要求分配后宿主至少保留 8 GiB 空间；同时遵守既有用户数、同时运行数限制。预留不覆盖宿主其他服务的未来写入。
- 实例最多 20 个连接、shared_buffers 64 MiB、work_mem 4 MiB、maintenance_work_mem 32 MiB；默认查询超时 30 秒、锁等待 5 秒、空闲事务 30 秒，临时文件上限 128 MiB/进程。这些查询时间是默认设置，普通客户端可修改可由用户设置的参数；CPU、内存、连接数和文件系统容量才是相应硬边界。

CPU、内存、数据盘分别受限，但同机仍共享内核与底层磁盘 I/O，本次没有实现 IOPS/带宽硬隔离或宿主整机资源预留。用户工作文件仍在原共享运行存储中，没有新增工作文件硬配额。不要把数据库配额说成整个用户环境的磁盘配额。

## 生命周期与恢复

- 停止用户环境（包括停用账户任务）后同步停止数据库；启动环境时先检查归属与准入，再启动数据库。
- 保留数据删除用户容器时，数据库停止并保留。重建沿用原数据库、业务密码、Codex 安装、项目及历史。
- 只有显式 `delete_user` 的 `purge_data:true` 才清除数据库及环境数据。先校验两侧归属，保留环境记录，删除数据库容器并卸载/清除数据库盘后才清除运行数据；数据库清理失败时保留可恢复的运行数据。
- Docker 数据库容器不自行随 daemon 启动，避免 backing file 尚未挂载时写进底层目录。控制器启动后为运行中的用户容器校验、挂载和恢复数据库；单用户数据库恢复失败记录安全错误，不阻断其他用户和控制面。数据库进程故障后，可信运维可通过受控 `start_user` 对该用户重新核对并启动；没有新增网页数据库恢复按钮或自动故障修复循环。
- 宿主 `/opt/HappyNewMah-user-postgresql/<用户 UUID>/` 保存 root-only 元数据（含业务密码）、`data.ext4`、`data/` 挂载点、socket 和只读 client 目录。数据库文件不在用户 `/runtime` 内，备份不能只备份 runtime。
- 控制器在 systemd 挂载命名空间中运行，固定 mount/umount 通过 PID 1 的 mount namespace 执行，确保 Docker 可见；拒绝不匹配的文件系统 UUID、目录和容器标签/镜像/挂载/资源限制。

重要业务变更前可通过 `pg_dump -Fc` 备份并保护转存。宿主一致性备份可在停止对应数据库后备份完整用户数据库目录及运行目录；不要在线复制单个 backing file 当成一致备份。**当前没有定时或异机备份**。

## 接口与运维入口

沿用受控 `create_user` / `start_user` / `stop_user` / `delete_user`，不允许客户端提交镜像、SQL、目录或 Docker 参数。网页权限、账户停用、CSRF、后台任务授权与用户归属仍由现有平台执行。`GET /api/codex/<owner UUID>/status` 可返回数据库是否分配、运行状态和经过校验的资源上限，不返回密码或宿主路径。本次没有新增数据库管理页面。

数据库模块源代码在 `deployment/postgresql/`，控制器安装于 `/usr/local/lib/happynewmah-runtime/`，固定启用配置为 `/etc/happynewmah-runtime/postgresql.json`（root-only，不入库）。当前发布入口是 `scripts/release-user-postgresql-host.py`；它沿用 managerctl、systemd、平台库备份及停止后 runtime 归档流程，先完成备份与逐文件哈希核对，再保留数据重建。不进行平台数据库迁移。

私有发布材料在 `/opt/HappyNewMah/deployment-archives/user-postgresql-20261106/`，禁止提交或公开。`rollback` 恢复旧控制器、用户镜像、后端状态投影与公共指引，保留当前数据库和用户运行数据，不以历史备份覆盖新写入。回退前核对新增用户；本次快照只记录发布时存在的环境，后续新增环境需单独纳入恢复方案。

## 验证记录

- 自动化：`test_user_postgresql.py`、`test_resources.py`、`test_codex_runtime.py`、`test_codex_models.py`、`test_codex_chat.py`、`test_hermes_retirement.py`、`test_project_release.py` 共 **124 项通过、0 跳过**。覆盖权限、归属、弱化资源配置拒绝、跨用户挂载、停止/重建/清除顺序、失败保留、API 状态脱敏及 Codex 回归。`npm run check` 和宿主 Python 编译检查通过；两个新镜像构建成功。本次未改前端源码，未重新发布前端构建。
- 真实隔离验证：在与正式控制器一致的 systemd `PrivateTmp`、`ProtectSystem`、`ProtectHome`、`NoNewPrivileges` 配置下创建两个临时环境，验证独立实例、SCRAM 业务连接、Python 客户端、权限拒绝、跨用户表隔离、停止/启动、保留数据重建、凭据不变和控制器恢复。
- 将其中一个临时数据库文件系统实际写至 ENOSPC；另一个用户仍能查询，平台 health 仍为 200。已验证 PostgreSQL 18 `pg_dump` 成功。临时容器、数据库盘、运行数据及注册表记录已清理。
- 已备份并用 `pg_restore --list` 核对平台数据库，归档停止后的两个真实用户运行目录、宿主模块、注册表及恢复材料；重建前逐文件哈希一致。两个 Codex 版本 0.164.0、0.166.0 与模型配置保留，两个业务数据库均实际返回 `app|app_user`。管理服务、宿主控制器及六个当前容器健康，平台 readiness 检查通过。
- 生产 Chrome DevTools：1440×900 桌面、390×844 手机运行环境和聊天，页面无横向溢出；本人及管理员读取另一用户数据库状态均为 200，返回真实配额与 Unix transport；缺 CSRF 的初始化 POST 为 403，未登录 session 为 401，health 为 200。未改动已有账户密码、模型凭据、资源配额或业务数据。
- 真实 Codex 先读取助手文档，再执行 `SELECT current_database(), current_user;`，回复 `PG_CODEX_OK app app_user`。原生记录另行核对确认实际文档读取、psql 命令和业务账号返回；保留验收会话。手机刷新后历史和回复正常。
- 首次发送后并发读取该新原生线程历史时出现一次 `CODEX_RPC_REJECTED` / 503，任务、两个工具调用和最终回复均成功，后续历史请求为 200；页面错误提示在刷新后消失。未将该现象当成数据库故障或宣称整个聊天无错误；本次没有修改原生历史并发逻辑。刻意的 CSRF 负向检查另有预期 403 控制台记录。
- 浏览器使用独立上下文及短期运维验收会话，令牌不写入文档或日志，结束后注销撤销；不重置真实用户密码。没有重启整台宿主机或验证异机备份恢复，启动恢复通过同等 systemd 配置下的隔离实例验证。

脱敏机器可读摘要见 [验收 JSON](user-postgresql-verification.json)。
