> **当前状态（2026-10-28）**：主控与运行环境已分离；每用户一个容器，内部 default + 多个子 Profile。离线隔离、持久化恢复和原生运行管理已验收，宿主允许管理接入；在线能力与 Web 接入继续按阶段验收。标准组为 **default + 3 个子 Profile**，default 不占组名额。当前规则见 [产品需求](product-requirements.md)，部署见 [运行管理说明](../README-runtime-management.md)，证据见 [部署验收摘要](runtime-deployment-verification.json)。
>
> **下文为历史排障记录**，保留当时的失败结论、临时方案和探测命令；其中“每 Profile 一个容器”“待宿主机执行”“隔离未通过”等已被当前部署取代。当前主控没有本地 Hermes，不应重新运行旧混合容器初始化/迁移步骤。2026-10-27 验收 JSON 保留原始值，不据此覆盖后来复核的宿主能力。

> **宿主部署更新（2026-10-27）**：已按用户确认改为“一平台用户一容器，用户内多个 profile”，不是每 profile 一容器。管理容器已移除 Hermes，离线双用户隔离、独立 ext4 持久化/恢复、原生多 profile/Gateway、宿主受控接口及配额已实测。在线模型/渠道/计量等未验收，网页运行入口仍关闭。当前部署与准确验收边界见 `../README-runtime-management.md` 和 `runtime-deployment-verification.json`。下文保留原排障记录。

# P0 修复进度与宿主机验收（历史）

更新：2026-10-27。本轮已解决源码版本溯源，定位文件权限越界根因，并实测原生文件生命周期和内置记忆。**现有混合开发/运行容器的隔离问题尚未完成部署修复，运行入口继续关闭。**

## 1. 权限根因与修复方向

相同 UID/GID 10000、`NoNewPrivs=1`、有效/允许/环境 capabilities 全为 0，仅切换附加组得到：

| 探测 | 无附加组或仅 GID 10000 | 仅附加 GID 1000 |
| --- | --- | --- |
| 打开 lion 的 0600 数据库凭据文件（不读取字节） | EACCES | 成功 |
| 项目源码读写权限 | 拒绝 | 允许 |
| 现有 Hermes home 访问 | 拒绝 | 允许 |
| `/tmp` 自建 mode000 canary 原始 openat | EACCES | 成功 |
| mode000 匿名内存文件（tmpfs） | EACCES | EACCES |

`hostdata` 的 GID 是 1000。结果指向宿主 fnOS/底层文件系统对该组的特殊权限行为，**具体内核实现仍未定位**。不是因为忘记切换 UID，也不能用 chmod 600/700 修复；同一进程只改变附加组就能重现结果。此前“目录模式不可信”的发现现在已有可复现的决定因素。

复验（不修改用户/组，不输出任何密钥字节）：

```bash
python3 scripts/verify-runtime-identity.py --strict
```

现有环境预期退出 2。三个身份子进程都启用 no-new-privs，报告内含实际 UID、GID、附加组及 capabilities。临时 canary 会清理。

不能直接从现有 `hermes` 账户删除 hostdata：这样会同时切断现有 Gateway 的 home 访问，而且多个平台用户共用进程可见范围的问题仍未解决。本轮未更改账户附加组、未重启或迁移现有 Gateway。

选定方向：每个运行 Profile 一个独立容器，保持进程 UID/GID 10000 (`hermes`)，无 hostdata 补充组；容器根文件系统只读，仅暴露自己的状态目录及 workspace，不挂载 lion home、项目源码、数据库凭据、Supervisor/Docker socket 或其他用户数据。持久化存储必须先证明在无 hostdata 时可访问且权限有效；不能把现有宿主 `/data` 任意 bind mount 后视为完成。当前先用独立 tmpfs 验证进程和挂载边界。

容器还需要单独的网络边界。第一轮验收禁用网络，因此不能宣称能上线使用；后续按 Profile 设置网络、受控模型代理与外部渠道出口，验证不能访问其他用户运行 API、平台数据库或宿主服务。应用服务不能获取 Docker socket；宿主受控运行服务按可信归属记录执行固定操作。参考 [Docker security](https://docs.docker.com/engine/security/) 和 [Bridge network](https://docs.docker.com/engine/network/drivers/bridge/)。

## 2. Hermes 固定源码版本：已解决

通过官方 GitHub 完整 tree 对比确认，当前 `/opt/hermes` 对应：

- 仓库：[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
- commit：[79445a496c86a19332ad786494b8384d2167e2d0](https://github.com/NousResearch/hermes-agent/commit/79445a496c86a19332ad786494b8384d2167e2d0)
- 版本字符串：0.21.0
- 上游文件：11,778 个；11,766 个原始字节完全相同，12 个 PowerShell 文件仅为上游 `.gitattributes` 明确规定的 CRLF 换行转换。
- 完整源码及安装标记 SHA-256：`aa84785f1f27bb6de1c623bcc42968b552614e5b5559d14db9f275952005c17c`

完整基线见 `docs/hermes-build-lock.json`，包括上游 blob、安装字节 SHA-256、执行位及六份依赖锁摘要。校验脚本不读真实 profile、密钥或 venv；新增、删除、改写、符号链接、执行位变更均应拒绝。旧锁不能原地覆盖，升级需显式生成新基线并评审差异。

```bash
node scripts/hermes-build.mjs verify
# 可联网时重新对照官方完整 tree：
node scripts/hermes-build.mjs verify --remote
```

两种校验本轮均通过。该结果证明源码身份，不能代替镜像 digest、已安装依赖及系统组件证明。宿主机验收要求传入不可变 `sha256:` 镜像 ID，后续正式发布仍须记录镜像构建过程和持久化备份恢复策略。

## 3. 原生文件生命周期与内置记忆：已实测

```bash
sudo -n /usr/bin/setpriv --reuid=10000 --regid=10000 --clear-groups --no-new-privs \
  /opt/hermes/.venv/bin/python -I -B - < scripts/verify-hermes-native.py
```

脚本通过 stdin 传入，避免为了运行脚本重新赋予 hermes 项目目录访问权。环境在 import Hermes 前清空，HOME/HERMES_HOME 指向自己新建的临时目录，不克隆默认 profile，不调用模型或外部渠道。成功后报告 `ok:true`、`temporary_root_removed:true`。

实际通过：两个原生 Profile 创建/列举/查询、原生配置 API 保存和读取独立 workspace、MEMORY.md 与 USER.md 独立读写及重载、更新/删除不影响兄弟 Profile、删除 Profile 不影响兄弟记忆，最终全部清理。

还验证了内置提示词快照的缓存行为：写入后旧提示词快照不变，`load_from_disk` 后刷新。共享迁移时必须处理这一缓存及运行中会话，不能只修改磁盘文件或 provider namespace。

测试的 Python audit hook 只防误碰现有进程及服务，阻断了上游的子进程/其他进程环境探测；**不是执行沙箱，也没有验证 Gateway 启停、副作用清理或隔离性**。双向共享、外部 provider、并发写入和异常恢复仍需后续验证。

## 4. 宿主机离线双容器验收：已备好，待运行

当前开发容器没有 Docker/Podman 客户端、管理 socket 或可用 namespace，不能在容器内完成真实容器部署，也不把宿主机 socket 挂进 Web 服务。以下脚本须在宿主机项目目录执行。本轮未执行宿主机命令，也未创建测试容器。

脚本仅新建两个随机命名 `hm-p0-*` 临时容器，不执行 Compose 全栈 down/up，不启停现有 Gateway 或 PostgreSQL，不拉取/构建镜像；使用 tmpfs、禁网、只读根文件系统、UID/GID 10000、cap-drop ALL、no-new-privileges、进程/内存/CPU 上限。结束时仅清理带本次随机标签的容器，一般失败也清理；强制 SIGKILL 或宿主机故障无法保证自动清理。报告 `cleanup` 任一 `removed:false` 时需按对应精确名称检查遗留资源。

先查看并选定现有项目运行镜像（不要选数据库镜像）：

```bash
cd /data/HappyNewMah/project
docker image ls --no-trunc
```

把完整 `sha256:` 镜像 ID 作为参数（以下占位符需要替换）：

```bash
python3 scripts/verify-runtime-containers.py --image sha256:<完整64位镜像ID>
```

可使用 `docker inspect --format '{{.Image}}' <实际项目容器名>` 获取不可变镜像 ID。不要将 image tag 当作固定版本。本脚本依赖宿主机 Python 3.9+ 和 Docker；镜像内须有 `/usr/bin/env`、`/opt/hermes/.venv/bin/python` 和已固定源码。含隐式 `VOLUME` 或非空敏感环境变量的镜像会被拒绝，须使用清洁的运行镜像，不得放宽脚本去挂载现有数据。

验收内容：

- 两个容器的相同路径仅见各自标记；看不到开发目录、真实凭据、管理 socket 或其他用户挂载。
- PID/root 与符号链接访问不能跨容器，工具子进程仍受同样约束。
- 安装源码和系统文件不可写，无额外网络接口，无法访问宿主和数据库地址。
- 镜像内源码符合锁定基线；原生文件生命周期与内置记忆脚本仍通过。
- 测试容器结束后清理。运行环境不继承真实模型/渠道凭据。

脚本本身的语法和拒绝不安全配置测试在开发环境完成（容器配置/源码完整性/清理归属负向测试 9/9 通过），不能替代宿主机执行结果。运行 `npm run test:p0` 可复验工具本身；测试未启动 Docker。即便上述测试通过，报告仍返回 `runtimeIntegrationAllowed:false`，因为在线网络、持久化、真实 Gateway、外部消息和共享记忆尚未验收。

## 5. P0 仍需完成

| 项目 | 本轮结果 / 下一步 |
| --- | --- |
| 源码版本 | 已固定并校验；宿主机补充不可变镜像证明 |
| 身份越权 | 根因已定位；独立容器修复方案待宿主机实测 |
| 原生生命周期 | 文件/配置流程已通过；服务启停、崩溃和重启恢复待测 |
| 网页/Gateway 协调 | 已确认源码 API；需专用隔离实例和模型凭据实测 |
| 外部渠道 | 需选定专用测试平台及凭据，完成真实消息往返 |
| 全部共享及迁移 | 内置记忆缓存已验证；外部 provider、授权、并发、迁移恢复未通过 |
| 全入口计量 | 源码入口已识别；需真实供应商样本与各调用入口追踪 |

下一步所需的具体外部条件是宿主机执行入口（或由维护者运行上面的验收命令并提供 JSON 结果）。这不是让 Web 取得系统管理权限。
