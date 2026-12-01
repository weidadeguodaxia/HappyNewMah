# 技术栈重构与界面更新

日期：2026-10-31。按用户确认，将正式平台技术栈调整为 **Python 3 + FastAPI，React + Vite + TypeScript**。PostgreSQL 与每用户独立运行容器的架构不变。

## 工程职责

| 路径 | 职责 |
| --- | --- |
| backend/ | FastAPI、账户及策略、异步 PostgreSQL、受控 Unix socket、Python 持久化任务 worker、运维命令 |
| frontend/ | React/TypeScript 正式前端，Vite 开发及生产构建 |
| migrations/ | 沿用 001/002，原文件校验和不变，本轮不迁移业务库 |
| requirements.lock | Python 运行与验收依赖的精确版本 |
| package-lock.json | React、Vite、TypeScript、图标及旧对照测试依赖锁 |
| server/start.mjs | 已安装 Supervisor 启动器的兼容入口，execve 替换为 Python，不运行 Node HTTP 服务或 worker |
| deployment/run-platform-python.sh | 后续管理镜像更新时可采用的直接 Python 入口 |
| server/ 其余 .mjs、web/ | 旧版迁移基线，仅供兼容回归比较；正式请求不再由其处理 |
| demo/ | 早期独立模拟原型，不代表正式平台能力 |

本轮新后端不是把 FastAPI 作为旧 Node 服务的代理；业务、鉴权、事务与运行任务已在 Python 实现。现有局域网预览仍由独立的受限 HTTP 入口转发到 loopback，无需改宿主网络或控制器。

## 数据及契约兼容

- 保留同一 schema、账户 ID、用户组、Profile、操作和审计记录。
- scrypt 格式保持 scrypt$salt$key，盐使用旧实现的十六进制文本 UTF-8 字节；已有密码无需重置。
- 沿用 hm_session、SHA-256 token 摘要、CSRF、12h 过期及持久化登录限速；现有会话可继续使用。
- API 路径、camelCase 响应、错误 code、幂等键、JSON 请求上限保持兼容。健康接口增加 backend=FastAPI、version=0.3.0。
- 每次请求/后台任务读取实时权限，default 不占子名额、停用撤销会话并持久化停止义务。
- 后台执行仍使用短事务及每用户 PostgreSQL session advisory lock，锁键与 Node 基线兼容；最多三路用户任务。未知宿主结果先核对，不提前释放名额。
- 运行状态继续分开处理宿主保守日志、原生进程观测与真实容器状态；不会把 registered ready 当作运行。

## 页面

参考已安装 popular-web-designs skill，建立 DESIGN.md 和本地组件：深蓝导航、浅蓝灰画布、蓝色主操作、清晰的状态及响应式布局。没有引入远程字体、图片或 CDN 运行依赖。

包含登录、Profile 卡片/列表、搜索、状态/所有者筛选、运行任务中心、用户、组策略、审计和账户页面。表单使用原生 dialog 管理焦点和键盘，提交期间阻止重复操作；局域网 HTTP 下生成幂等 UUID 使用 getRandomValues 回退，不依赖 secure-context randomUUID。

数据来自正式 API；无资源时展示初始化引导，不注入假 Profile 或使用 Demo localStorage。聊天和记忆入口明确未开放。

## 安装和开发

```bash
cd /workspace/HappyNewMah
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
npm ci
npm run build
```

终端一运行 API（使用项目外受保护的环境文件）：

```bash
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python -m backend
```

终端二运行 Vite：

```bash
npm run dev
```

Vite 在本机 5173 提供热更新并转发 /api 到 4174；生产使用 FastAPI 提供 frontend/dist。现有主控已运行时，不要重复占用 4174，日常仍用 managerctl check/status/restart。

新环境的数据库迁移/管理员初始化：

```bash
HM_ENV_FILE=/path/to/protected/postgresql.env .venv/bin/python -m backend.cli migrate
# admin 子命令只从 stdin 接收密码，不从 argv 获取。
HM_ENV_FILE=/path/to/protected/postgresql.env .venv/bin/python -m backend.cli check
```

已有环境本轮不重复迁移、不创建管理员、不重置账户。

## 验收

> 2026-11-08：日常开发改用[按改动范围验证](development-workflow.md)。下列命令记录初次重构验收；不再默认对每个小改动重复执行完整列表。当前 `test:ui` 已切换为 pytest 浏览器集合，旧 Profile 验收脚本仅供追溯。

```bash
npm run build
npm run check
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python -m pytest -q
node --env-file=/home/lion/.config/happynewmah/postgresql.env --test test/*.test.mjs
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python scripts/verify-react-ui.py
```

测试分三层：

1. 原 Node 基线与新 Python API/worker 同时跑契约回归。新 Python 专属部分为 37 项（含父测试），整体 JavaScript 测试 104 项。
2. Python 原生测试验证现有会话、密码、静态资源隔离、请求限制、协议观测、参数绑定、socket 超时及错误脱敏。
3. Chromium 实际驱动 React + FastAPI：登录退出、预留/取消、搜索及卡片/列表、组创建、用户创建/停用、审计、任务和 390px 手机导航，无 JS 异常和横向溢出。使用随机测试 schema，无真实宿主生命周期副作用。

截图位于 docs/ui-refactor/，其中展示的是隔离测试 schema 数据，不是向正式库预置的示例资源。浏览器验收额外需要 Playwright Chromium、管理容器浏览器共享库及中文字体；这部分不是 API 运行依赖。当前开发容器已补齐，重建镜像时按文档记录纳入开发镜像。

最终结果与上线健康见 [重构验收记录](stack-refactor-verification.json)。

> 后续更新（2026-10-31）：[P2 配置增量](p2-profile-configuration.md) 已实现结构化配置编辑及凭据保留，本页“未新增配置”描述本次重构自身范围；配置扩展已发布且现有 default 真实网页读写通过；新建实例及完整 P2 验收仍待完成。

## 仍保留的产品边界

本轮重构不宣称新增 Profile 配置编辑、模型/渠道连接、聊天、计量、记忆迁移或宿主遗留记录自动恢复。完整 P2 的真实容器生命周期验收仍待完成。生产 TLS/反向代理、Supervisor 直接 Python 入口和开发浏览器依赖的镜像固化是后续部署整理项，不需要修改已验收宿主隔离。
