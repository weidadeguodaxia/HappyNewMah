> **当前状态（2026-10-28）**：主控与运行环境已分离；每用户一个容器，内部 default + 多个子 Profile。离线隔离、持久化恢复和原生运行管理已验收，宿主允许管理接入；在线能力与 Web 接入继续按阶段验收。标准组为 **default + 3 个子 Profile**，default 不占组名额。当前规则见 [产品需求](product-requirements.md)，部署见 [运行管理说明](../README-runtime-management.md)，证据见 [部署验收摘要](runtime-deployment-verification.json)。
>
> **下文为历史排障记录**，保留当时的失败结论、临时方案和探测命令；其中“每 Profile 一个容器”“待宿主机执行”“隔离未通过”等已被当前部署取代。当前主控没有本地 Hermes，不应重新运行旧混合容器初始化/迁移步骤。2026-10-27 验收 JSON 保留原始值，不据此覆盖后来复核的宿主能力。

# P0 集成核验记录（历史）

首次核验：2026-10-26；复核更新：2026-10-27。最新修复结果见 [P0 修复与宿主机验收](p0-remediation.md)：源码 commit 已精确匹配，附加 GID 1000 导致权限越界已复现，原生文件/内置记忆测试通过；历史记录如下。结论：**P0 未通过，真实 Hermes 运行集成保持关闭**。本轮可继续实现不执行 Agent 的登录、平台权限、数据库事务与名额预留；不能据此交付多用户 Agent 运行环境。

本记录区分“实测”“源码确认”“待验证”。没有创建或删除原生 profile，没有启停现有 Gateway，没有读取实际聊天/记忆、配置密钥，没有发起模型消费或外部渠道消息。官方在线文档在本日查阅，可能比当前安装版本更新，最终以固定构建和复现验收为准。

## 1. 可复现检查

在项目目录，以 `lion` 执行：

```bash
node scripts/probe-environment.mjs
node scripts/probe-environment.mjs --runtime-identity
```

第二条仅通过已有 `sudo -n -u hermes` 执行同一只读脚本，确认真实运行 UID 的目录访问结果；不申请权限、不修改文件、不管理服务。无法切换身份时返回 `unavailable`，不能视为通过。脚本不会加载 `.env`，不会打印环境变量或敏感文件内容。它仅对固定路径执行访问权限检查，对公开安装源码计算 SHA-256。

`--strict` 用于发布检查：仍有未验收项时退出码为 2；普通探测成功输出报告时退出码为 0，**不代表 P0 通过**。脚本的 `runtimeIntegrationAllowed` 固定为 `false`，未来应由完整验收流程替代，不能仅依据探测器放开 Agent。

### 本次实测

| 项目 | 结果 | 判定 |
| --- | --- | --- |
| 开发身份 | `lion`，UID/GID 3122；Node `v26.12.1` | 可开发；不能作为 Web 生产权限边界 |
| 运行身份 | `hermes`，UID/GID 10000，附加组 1000/10000 | 身份切换可执行 |
| Hermes 安装 | `/opt/hermes`，版本 `0.21.0`，源码 release date `2026.8.31`，安装方式 `docker` | 版本字符串已确认 |
| 构建定位 | 初次无 `.git` / `.hermes_build_sha`；10-27 已完整对照上游 tree | 已锁定 commit `79445a496c86a19332ad786494b8384d2167e2d0`，镜像摘要仍待宿主机验证 |
| 非特权 namespace | `bwrap ... --unshare-all /usr/bin/true` 报不能创建 namespace | 当前环境不能使用该沙箱路径 |
| 容器运行入口 | PATH 无 Docker/Podman；标准 socket 不存在 | 无法在当前容器直接开展容器隔离验收 |
| Supervisor 元数据 | socket 显示 `root:root` / `0700`；`hgw` 为固定目标管理脚本 | 权限位存在，但实际访问边界未通过 |

本次九个集成关键源码文件的联合 SHA-256 为：

```text
065219f7d8394c8d738c675be88b06c2568d41c17bb70d1354ca76b097faad17
```

文件列表及逐文件摘要由探测器输出。这个摘要只帮助检测已检查文件的变化，**不能替代完整源码 commit、依赖锁和镜像摘要**。

## 2. 身份和文件隔离：实测失败

本次以真实 `hermes` 身份执行 Python `os.access` 和 Node `fs.access`，两者均报告可以读取 `lion` home、可以写项目源码及目录，可以访问 Supervisor socket。`/home/lion/.config/happynewmah/postgresql.env` 显示 `0600 lion:lion`，但 `hermes` 身份仍可成功打开只读文件描述符；检查立即关闭描述符，未读取任何字节或输出凭据。复核的 real/effective/saved UID 均为 10000，`CapEff` 为 0。

这说明当前执行环境中，**不能把展示的 Unix mode 位当作有效隔离证据**。10-27 已用相同 UID/GID、不同附加组对照定位 GID 1000 为决定因素；与宿主文件系统行为相关，具体内核实现尚未定位。详见修复记录。未实施写入、socket 调用或利用验证；写权限结论是访问检查结果，不能扩大为已经修改了目标文件或管理服务。

此外，多个平台用户共用 `hermes` 身份、只分 profile 目录，本身也不构成跨用户工具隔离。官方明确区分 profile、workspace 与 sandbox。[Profiles 官方说明](https://hermes-agent.nousresearch.com/docs/user-guide/profiles)

`lion` 当前拥有广泛免密 sudo，仅适用于受信任开发环境。应用服务不得把它继承为日常生产能力。现有 `hgw` 会自行调用 sudo，允许目标是 `lion:<profile>` 或 `hermes:<profile>`；平台 HTTP 请求不得直接传入这些目标或任何 shell 字符串。正式适配器应从可信归属记录解析目标，只暴露固定操作。

### 隔离方案比较及下一步

| 方案 | 当前证据 | 决策 |
| --- | --- | --- |
| 同一 `hermes` 下按目录分 profile | 原生 profile 提供状态分离；没有用户间 OS 边界 | 不作为多用户隔离方案 |
| 本机 bubblewrap / namespace | 空命令启动失败 | 当前不可用；需要部署环境能力变化后重测 |
| 独立容器或等效独立运行实例 | Hermes 有 Docker 工具后端源码；当前项目容器无管理入口 | 优先做宿主机部署验证；应用不直接获得 Docker socket |
| 只使用工具危险命令审批/文件规则 | 官方有多层工具保护，但不等于完整进程、文件、网络边界 | 作为附加保护，不能替代执行隔离 |

后续用两个**专用测试用户空间**验证：彼此文件、凭据、内存/进程环境、运行 API、网络可达性、符号链接、工具子进程、定时和子任务，均不能绕过归属。还必须验证运行身份不能写源码或读 `lion` 私有文件。宿主机隔离部署及测试在本轮未执行。[Security 官方说明](https://hermes-agent.nousresearch.com/docs/user-guide/security)

## 3. Profile 与 Gateway 调用路径

以下为已安装源码确认，**没有对现有服务执行生命周期操作**。

| 能力 | 本地入口 | 集成边界 |
| --- | --- | --- |
| 创建原生 profile | `hermes_cli/profiles.py:create_profile` | 使用服务端内部 ID；`no_alias=True` 避免生成用户命令别名；不能克隆默认 profile 凭据 |
| 查询与定位 | `list_profile_names`、`get_profile_dir` | 不采用当前 active profile；平台默认 profile 不自动归属普通用户 |
| 配置 | 原生 `config.yaml` 与 profile 级凭据文件；CLI setup 为交互式 | 应实现经过 schema 校验的受控配置适配器；不从 Web 暴露任意配置文件写入 |
| 删除 | `delete_profile` | 会处理原生服务、进程、墓碑及目录；仍需验证与本部署 Supervisor 的协调、重试和失败恢复 |
| 本部署运行管理 | `/usr/local/bin/hgw` | 使用 Supervisor；不得混用原生 systemd/launchd 管理命令 |

`hgw` 的启动、启用、停止、关闭自启、取消托管有不同语义，详见 [部署已有说明](../README-gateway-management.md)。本轮没有验证重启、自启及原生删除与 `hgw` 注册表之间的一致性，不能把源码存在认定为流程已通过。

## 4. 网页聊天与外部渠道

已安装 `gateway/platforms/api_server.py` 的路由表包含：

- 会话列表/创建：`GET/POST /api/sessions`。
- 会话元数据与历史：`GET /api/sessions/{id}`、`GET /api/sessions/{id}/messages`。
- 对话：`POST /api/sessions/{id}/chat`、`POST /api/sessions/{id}/chat/stream`。
- 长任务：`POST /v1/runs`，配套状态、事件流、停止接口。
- OpenAI 兼容接口：`POST /v1/chat/completions`、`POST /v1/responses`。
- 能力与健康：`GET /v1/capabilities`、`GET /health`、`GET /health/detailed`。

官方提供 HTTP + SSE 接入说明。[API Server](https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server)、[Programmatic Integration](https://hermes-agent.nousresearch.com/docs/developer-guide/programmatic-integration)

建议网页通过应用服务鉴权后代理同一 profile 的 Gateway API，使网页、外部渠道与定时任务走同一个受控运行入口；避免另起 CLI Agent 进程并发写同一个 Hermes home。API key 保留服务端，客户端不可自选 Hermes endpoint、profile header 或原生会话 ID。应用必须把平台会话归属映射到 Hermes 会话，流式订阅和停止操作也要重新检查所有权。此为基于源码和官方说明的设计判断，**同 profile 双入口并发、取消和重连尚未实测**。

首个真实外部渠道仍待选定专用测试应用并验证。飞书等国内平台在官方矩阵中列出，但本轮没有读取或借用现有机器人凭据，没有进行消息往返。保存配置、Gateway 存活和渠道真实连接须分别验收。[Messaging Gateway 官方矩阵](https://hermes-agent.nousresearch.com/docs/user-guide/messaging)

## 5. 记忆共享与迁移

官方外部记忆提供方与内置记忆并存。[Memory Providers](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory-providers)

已安装源码确认：

- `tools/memory_tool_store.py:MemoryStore` 保存 `MEMORY.md` / `USER.md`，且实例维护冻结的系统提示词快照；更改文件不证明已有会话已更新。
- `agent/memory_manager.py` 管理 provider 同步、后台任务和 `flush_pending`；内置记忆成功 add/replace/remove 后可通知外部 provider。
- 成功通知、后台任务和外部 provider 的实际一致性不是一个数据库事务。provider 的更新、删除、导入导出和租户权限还需逐一验证。

结论：仅给两个 profile 配同一 provider namespace，不能认定“全部共享”。不得共享整个 Hermes home。需要统一内置与外部记忆语义，服务端分配用户/用户+profile namespace，确认 provider 端授权，再实现用户级迁移锁、版本确认、快照、缓存失效和失败恢复。两 profile 并发写入及双向迁移均待实测；本轮不选定未经验证的 provider，也不设未经容量验证的快照自动清理时间。

## 6. 调用计量与费用

已安装源码确认：

| 位置 | 能力 | 与平台账本的差距 |
| --- | --- | --- |
| `agent/turn_usage.py:record_response_usage` | 主模型响应 usage、会话累计及无 usage 日志 | 无 usage 仍须追加“未知消费”调用记录，不能仅依赖累计数 |
| `agent/usage_pricing.py:normalize_usage` | 按协议区分缓存包含关系，处理 reasoning 明细 | 空 usage 返回空计量对象；平台须单独保留完整性，不能自动当 0 |
| `hermes_state_usage.py:_record_model_usage` | 按会话/模型/路由累计 usage | 累计行不是逐次供应商调用的不可变账本 |
| `record_auxiliary_usage` | 压缩、标题、视觉等辅助用量；允许聚合多个调用 | 可能聚合调用，不能直接提供完整尝试编号和幂等键 |

价格估算模块使用 Decimal 计算，但会话存储路径存在 float 转换；平台正式账本仍应使用 PostgreSQL NUMERIC 或整数微单位，并固定价格版本。已有源码不能证明 Web、外部渠道、cron、子任务、工具后续请求、取消/失败及真实重试均覆盖。需要在供应商实际调用边界采集原始 usage/请求 ID/尝试编号/状态，允许归一化未知，并保存幂等事件。未使用真实供应商样本核对价格、缓存和失败消费，不声明硬额度可用。

## 7. 本阶段门槛

可以推进：Node ESM 应用服务、原生 Web 页面、PostgreSQL 平台元数据、登录和权限、用户组策略、事务名额预留、审计、自动化权限测试。Hermes 自身 SQLite 保持原生用途，不迁入平台数据库。

仍待通过：Hermes 镜像与已安装依赖证明（源码已固定）、真实运行隔离、原生生命周期协调、同 profile 网页/Gateway 并发、真实外部渠道、全部共享语义、双向迁移恢复、全入口调用级计量。任何一项未经实测均继续标为待验证。安装升级后至少重跑源码指纹检查及上述接口/隔离回归；版本字符串相同也不能跳过。
