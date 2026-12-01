# P2 运行管理增量与验收边界

> 后续开发更新：本页记录中发现的两项状态适配已完成代码修复，65 项回归通过；真实业务验收仍待完成。最新状态见 [状态适配修复](p2-state-adaptation.md)。


日期：2026-10-28。

> 后续部署与验收更新：002 已应用，主控已重启并开启 RUNTIME_ENABLED=true；早期“业务库未迁移 / 未重启 / 未启用”描述已成为历史。真实协议核对发现两项应用状态适配问题，详见 [运维验收](p2-operations-acceptance.md)。

本轮交付运行生命周期核心代码，默认关闭宿主写入。**尚未对真实容器执行本轮 Web 全流程验收，P2 未完成**。业务库未应用 002，运行服务未重启；现有 P1 部署状态以健康接口为准。

## 已实现代码

- 新迁移 `002_runtime_management.sql`：每用户唯一运行记录、唯一 default、原生映射、workspace 保留标记、任务阶段和账户授权版本。001 保持原样，旧预留仍是无原生映射的子 Profile。
- 标准组为 default + 3 个子 Profile。default 只在显式初始化时建档，不占组名额；组上限 0 时仍可按功能权限初始化 default。预留、创建中、运行、停止、删除中和清理失败的子 Profile 均占额。
- 固定 Unix socket JSON 适配器；目标来自可信数据库归属与原生映射，不执行 shell，不接收客户端路径、命令、容器名或 Docker 参数。宿主原始错误、配置和环境变量不向客户端返回。
- 持久化任务在 HTTP 短事务提交后执行；同用户跨进程使用 PostgreSQL session advisory lock，不在事务或全平台锁内等待宿主。不同用户最多 3 路并行。
- 初始化 / 恢复用户容器、default 建档、预留正式创建、Gateway 启停、子 Profile 删除、状态核对及操作进度页面。只有核对到目标状态才完成任务；超时先重新观测再决定是否重做。原生删除未确认前不释放名额。
- 子 Profile 原生名称由服务端根据记录 UUID 生成，显示名称独立。原生名称唯一约束覆盖已删除记录；workspace 默认保留，相同显示名称的新 Profile 使用新映射，不覆盖保留目录。
- 后台执行重新读取操作者、所有者、实时组权限及创建额度。账户停用 / 启用、角色或密码变化更新授权版本，旧任务不能在重新启用后复活。
- 停用账户在同一事务撤销会话并写入停止容器任务；该任务优先于同用户其他任务，失败持久化重试。安全停止不依赖在线 / 离线能力标志，重新启用账户不会自动启动容器。

## 接口

沿用现有会话、Origin、CSRF、JSON 和所有权规则。运行写操作要求 UUID `Idempotency-Key`，返回 `{operation,replayed,profile?}`；这是任务接收确认，不是宿主执行完成。相同请求重放返回原任务，不创建新副作用；相同 key 改换目标或动作返回 409。

| 方法与路径 | 参数与行为 |
| --- | --- |
| GET `/api/runtimes` | 普通用户仅本人，管理员全局；状态、最后观测时间、过期标志、脱敏错误与已观测宿主限制 |
| GET `/api/operations` | 本人 / 管理员全局最近 100 条运行任务；含阶段、尝试次数与脱敏错误 |
| POST `/api/runtime/initialize` | `{ownerId?}`，管理员可代操作；按需创建 / 恢复容器及唯一 default |
| POST `/api/runtime/reconcile` | `{ownerId?}`，核对运行容器中的原生 Profile；不隐式启动已停止容器 |
| POST `/api/profiles/:id/create` | `{}`，用户显式将已有预留正式创建；不会自动转换旧预留 |
| POST `/api/profiles/:id/start` | `{}`，启动单个 Gateway；default 参与宿主运行数限制 |
| POST `/api/profiles/:id/stop` | `{}`，停止单个 Gateway；不释放子 Profile 名额 |
| POST `/api/profiles/:id/delete` | `{}`，仅子 Profile；停止后删除，确认不存在再释放名额，保留 workspace |

`POST /api/profiles` 继续只预留子名额；取消接口继续只接受 `reserved`。`GET /api/profiles` 增加类型、原生名称、观测和保留标志。网页只在 `/api/session.runtimeEnabled=true` 时提供运行操作。

`RUNTIME_BUSY` 表示同用户已有待完成任务；`PROFILE_LIMIT` 为组上限；`HOST_PROFILE_LIMIT` / `HOST_NAMED_PROFILE_LIMIT` / `HOST_RUNNING_PROFILE_LIMIT` 区分宿主保护。最终宿主仍负责全平台用户环境与运行环境准入。已观测限制来自宿主，不作为固定套餐。未知宿主结果保持名额并以退避方式重试观测，不能当作清理成功。

## 尚待确认的宿主响应契约

本轮只读 `hmc list_users` 已复核 `runtimeIntegrationAllowed:true`、`network:none` 及 5/4/2/16/8 限制。真实测试容器的创建和清理被自动审批拒绝，因此**原生 profile 返回结构仍未实测确认**。

适配器当前要求 `profile list` 的成功响应为：

```json
{"ok":true,"profiles":[{"name":"default","running":false,"enabled":false}]}
```

这是本轮接口夹具使用的契约，**不能当作已证实的部署返回格式**。如果安装版本使用其他字段或嵌套结构，适配器将返回 `INVALID_PROFILE_OBSERVATION` 并保留待核对状态；必须基于真实输出调整显式归一化层，不能用缺失字段猜测停止 / 删除成功。原生名称长度规则及容器状态字段也须在该联调中确认。

## 验证

```bash
npm run check
node --env-file=/home/lion/.config/happynewmah/postgresql.env --test test/platform.test.mjs test/runtime-client.test.mjs test/runtime.test.mjs
```

所有 PostgreSQL 测试使用随机专用 schema，并清理自己的 schema；接口夹具不连接真实控制器。2026-10-28 核心测试 31/31 通过、0 跳过；包含原有 Hermes 源码锁验证的全部 JavaScript 测试 47/47 通过、0 跳过，涵盖原 P1 权限回归及 P2 适配器、default + 3、组上限 0、宿主命名 / 运行保护、并发重放、跨用户拒绝、超时副作用恢复、删除确认、停用停止失败恢复、授权版本、排队后降额、跨用户并发及长调用期间平台策略可写。

另有两项静态页面能力协商测试，验证新版页面兼容未重启的 P1 服务及仅在已认证能力开启后读取运行 API。

这些结果不替代真实 Docker、Hermes 进程、文件保留或浏览器交互验收。当前环境未发现可用浏览器自动化依赖，本轮网页仅通过语法及接口逻辑核对。

## 启用前顺序

1. 获准后，仅使用隔离测试账户及专属测试容器，核对真实控制器响应契约并完成生命周期验收；测试结束只清理本轮资源。
2. 补齐配置编辑的全量替换、未编辑字段与凭据保留方案；完善保留 workspace 清单及单独确认清理流程。
3. 在既有业务库备份与迁移审查后运行 `npm run db:migrate`，应用 002；这一步不能由普通 HTTP 请求触发。
4. 在受保护服务环境中显式设置 `RUNTIME_ENABLED=true` 后再重启主控。默认示例为 false，未启用时不启动运行 worker，停止任务仍保存在库中等待恢复。
5. 完成实际网页、容器重建、跨应用重启、账户停用与宿主故障验收，再更新 P2 勾选项。保持用户网络 none，在线聊天 / 渠道等继续随 P3 接入。

## P2 未完成内容

配置编辑及凭据受控保留、保留 workspace 的独立清单与彻底清理确认、真实宿主容量准入并发验收、真实容器删除 / 保留数据重建及进程级应用重启验收仍待完成。前端“运行中”仅表示最近观测的容器 / Gateway 进程状态；模型、渠道、聊天、用量和共享记忆未接入。
