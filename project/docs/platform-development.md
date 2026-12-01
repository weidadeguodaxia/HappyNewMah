# 平台基础版开发与验收

> 2026-10-31 技术栈已重构为 Python/FastAPI + React/Vite/TypeScript。以下旧 Node 启动和 npm run dev=Demo 的说明保留历史参考；当前安装、构建、API 启动、Python 运维命令及验收以 [重构说明](stack-refactor.md) 为准。已有账号和数据库保留，无需再次初始化。


> 后续状态更新（2026-10-28）：002 已应用，主控开启运行管理入口并通过运维验收。本文 P1 部分保留历史接口说明；当前部署与协议修复见 [状态适配说明](p2-state-adaptation.md)，运维发现问题时的记录见 [运维验收](p2-operations-acceptance.md)。

当前 Web 实现 P1 的真实账户、用户组权限和 Profile 名额预留。2026-10-27 已完成一用户一容器的离线基础设施验收；Web 尚未接入宿主运行控制器，因此网页操作仍不创建原生 workspace，也没有真实聊天、渠道或记忆迁移。原有 Demo 保留在独立的 4173 端口。

2026-10-28 用户确认：标准组可创建 3 个子 Profile，另有不占子 Profile 名额的 default。default 建档与计数适配已在 P2 增量编码并通过隔离测试，尚未启用到当前业务部署；真实宿主验收仍待完成。

## P2 增量说明（2026-10-28）

仓库新增运行生命周期核心、新迁移 002 与后台任务 worker，默认 `RUNTIME_ENABLED=false`。本说明的 P1 接口保持兼容；子 Profile 计数已在代码中排除 default，旧预留不自动创建。业务库尚未应用新迁移，本轮未重启服务。更新服务之前须完成宿主真实响应契约核验，再按 [P2 增量与验收边界](p2-runtime-development.md) 的顺序部署；当前源码启动要求 002 已应用，不能使用旧数据库直接启动新版代码。

## 1. 安装与数据库初始化

在项目目录使用 `lion` 和 Node.js 22 或更新版本。当前环境已安装 Node.js 26.12.1、PostgreSQL 18.6，连接说明见 [数据库文档](../README-postgresql.md)。

```bash
npm ci
node --env-file=/home/lion/.config/happynewmah/postgresql.env scripts/migrate.mjs
```

迁移使用项目数据库下的专用 `happynewmah` schema，支持重复执行与内容校验；不会改动 `public` 或 Hermes 数据。默认组自动建立，`profile_limit=3` 的产品语义为 3 个子 Profile（不含 default）；新安装会依次执行 001 与 002，002 增加运行记录、默认类型及原生映射；既有业务部署尚未应用 002。可通过 `DATABASE_SCHEMA` 改用其他专用 schema。真实凭据从项目外加载，`.env.example` 仅提供无密码示例。

## 2. 建立首个管理员

没有默认密码，也不会从 Demo 导入账户。下面命令在交互式 bash 中从隐藏输入获取密码，经 stdin 交给初始化脚本，不将密码写入命令历史或命令参数：

```bash
read -r -s -p '设置管理员密码（至少 12 字符）: ' HM_ADMIN_PASSWORD
printf '\n'
printf '%s' "$HM_ADMIN_PASSWORD" | ADMIN_USERNAME=admin node --env-file=/home/lion/.config/happynewmah/postgresql.env scripts/bootstrap-admin.mjs
unset HM_ADMIN_PASSWORD
```

`ADMIN_USERNAME` 可改为 3—64 位小写账号；`ADMIN_DISPLAY_NAME` 可选。已存在任何管理员时脚本拒绝重复初始化。之后通过管理员页面创建用户、重置密码或新增管理员。至少保留一个启用的管理员。

P1 初次交付只应用了迁移，没有预置管理员密码；当前部署是否已有账户须以数据库为准，不重复初始化。自动化测试账户使用独立临时 schema 并在测试后清理。

## 3. 启动真实平台

当前管理容器的日常状态和重启使用 `managerctl status` / `managerctl restart`，SSH 转发与受控运行接口见 [运行管理说明](../README-runtime-management.md)。以下为手动开发启动方式，避免与已运行的服务占用同一端口。

```bash
node --env-file=/home/lion/.config/happynewmah/postgresql.env server/start.mjs
```

打开 [平台基础版](http://127.0.0.1:4174)，使用刚创建的账户登录。运行 `npm start` / `npm run dev:app` 时需事先显式加载数据库环境变量。使用 `Ctrl+C` 停止。

服务固定监听 loopback。若通过 SSH 转发，浏览器使用相同的 `127.0.0.1:4174` 地址；若变更访问域名或端口，同时设置 `APP_ORIGIN`，否则登录将因来源校验被拒绝。例如使用 `localhost` 时应明确配置 `APP_ORIGIN=http://localhost:4174`。非回环访问地址必须使用 HTTPS；HTTPS 反向代理需设置公开 `APP_ORIGIN=https://...` 和 `COOKIE_SECURE=true`；当前开放方式为 loopback + SSH 转发，公网部署仍须独立验收。

当前登录限流不信任代理头，反向代理后的客户端共享每 15 分钟 60 次登录尝试预算（含成功登录）。这是开发基础版限制；公开多用户部署前须完成可信代理地址配置及分布式限流验收。

原有模拟 Demo 仍可独立启动：

```bash
npm run demo
```

`npm run dev` 继续指向 Demo 以兼容原使用方式。Demo 的 localStorage 角色切换不适用于真实平台。

## 4. P1 部署可操作内容

- 管理员：创建/编辑账户、重置密码、换组、启停账户、创建/编辑用户组、删除非默认空组、按所有者查看预留、代建和取消预留、查看最近 200 条成功操作审计。
- 普通用户：登录/退出、查看自身资料与 Profile、按组权限预留和取消名额。不能列出他人账户或 Profile，也不能访问管理员审计。
- 所有预留都明确标识“名额已预留”，不显示伪造的运行或连接状态。降低上限或换组保留已有记录；管理员代建受相同限制。

账户停用会拒绝登录、撤销会话及阻止新预留；当前没有运行任务。后续接入运行层后，还必须实现停止该账户任务和外部入口撤权，不能把当前状态修改当作已完成运行停止。

七项权限已保存并可管理；当前有实际操作的创建/取消预留权限在后端执行，其余权限等待对应功能接入。四项模型调用配额、调用计量/费用、普通用户额度百分比接口尚未实现；真实页面不从 Demo 读取这些数据。

## 5. P1 接口契约（P2 扩展见增量说明）

所有业务接口要求有效会话。登录使用 `Origin: APP_ORIGIN`，其余写操作发送 `X-CSRF-Token`；JSON 写入使用 `Content-Type: application/json`。错误统一为 `{ "error": { "code": "...", "message": "..." } }`。

| 方法与路径 | 用途 |
| --- | --- |
| GET `/api/health` | 数据库连通与阶段信息；公开且不含内部连接信息 |
| POST `/api/login` | `{username,password}`；写入 HttpOnly 会话 cookie |
| GET `/api/session` | 当前用户、CSRF token、功能权限及 Profile 上限 |
| POST `/api/logout` | 正文 `{}`；服务端撤销会话并清除 cookie |
| GET `/api/profiles` | 普通用户仅本人，管理员全部；返回 `runtimeEnabled:false` |
| GET `/api/profiles/:id` | 相同所有权校验，越权返回 404 |
| POST `/api/profiles` | `{displayName,ownerId?}`；UUID `Idempotency-Key`；ownerId 仅管理员可指定他人 |
| DELETE `/api/profiles/:id/reservation` | 取消 reserved 预留；无原生运行数据；重复取消不会多释放 |
| GET/POST `/api/admin/users` | 用户列表/创建；创建字段 username、displayName、password、role、groupId |
| PATCH `/api/admin/users/:id` | displayName、password、role、groupId、status 的部分修改 |
| GET/POST `/api/admin/groups` | 组列表/创建；name、profileLimit、permissions |
| PATCH/DELETE `/api/admin/groups/:id` | 编辑策略/删除空组 |
| GET `/api/admin/audit` | 最近 200 条成功操作审计；不含密码和会话令牌 |

所有成功 JSON 写操作当前返回 200。组权限字段为 createProfile、editProfile、startProfile、deleteProfile、invokeModel、bindChannels、shareMemory；提交 permissions 时必须包含全部七项布尔值。角色为 admin/user，账户状态为 active/disabled。预留返回 `{profile,operation,replayed}`；未知额外字段会被拒绝，不接受客户端状态、目录、服务名或命令。

## 6. 自动化验收

```bash
npm run check
node --env-file=/home/lion/.config/happynewmah/postgresql.env --test test/platform.test.mjs
npm run test:p0
```

集成测试在随机 `hm_test_*` schema 内建立测试账户并启动临时 HTTP 端口，完成后删除自己的 schema；不会清空应用数据。缺少 `DATABASE_URL` 时 `npm test` 明确显示跳过，**跳过不算验收通过**。

2026-10-26 P1 交付验收结果：真实 PostgreSQL 测试 12/12 通过（含父测试）、0 跳过；语法检查通过。覆盖并发 8 次预留不能超过 3、幂等并发与正文冲突、跨用户资源、CSRF、换组降额、权限即时撤销、默认/非空组保护、停用与退出会话、最后管理员保护、重复取消只释放一次、各种未清理生命周期状态继续占额、敏感字段不返回。生命周期状态由测试 SQL 注入，只验证名额规则，不代表 Hermes 生命周期验收。

旧 `probe-environment.mjs --runtime-identity` 面向混合容器中的本地 Hermes；当前主控按设计不安装 Hermes，该脚本不再是主控的当前部署验收入口。`npm run test:p0` 验证工具本身，不代表运行部署验收。实际部署证据见 [验收摘要](runtime-deployment-verification.json)，当前管理能力可用只读 `hmc list_users` 核对；P2 另验收 default + 3 个子 Profile 的 Web 全流程。

2026-10-26 真实浏览器验收亦已通过：管理员建用户/组、改策略、换组、停用、删除空组、代预留和审计；普通用户仅见本人并可取消预留；390px 移动端无横向溢出。使用随机 `hm_ui_*` 测试 schema，结束后已清理，未借用实际账户。
