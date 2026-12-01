# HappyNewMah 项目协作约定

## 项目与目录

HappyNewMah 是通过 Web 使用 Codex 的多用户 AI 工作空间，包含账户与权限、模型接入、隔离运行环境、项目和多会话聊天。2026-11-05 已移除 Hermes 及其 Profile 等入口；历史说明仅供追溯。实际支持范围以对应功能的最新实现和验收记录为准。

- 当前开发工作区为 `/opt/HappyNewMah`；应用源码在 `project/`，对应容器 `happynewmah-manager` 中的 `/workspace/HappyNewMah`。在宿主机开发时以 `project/` 为源码目录，管理容器通过挂载访问同一份源码。
- 正式技术栈为 Python/FastAPI、React/Vite/TypeScript 和 PostgreSQL；对应 `project/backend/`、`project/frontend/` 与 `project/migrations/`。`project/demo/` 和旧 Node 代码的定位见项目 README，不将模拟功能当成真实功能。
- 在 `project/` 及其子目录工作时，同时遵守 `project/AGENTS.md` 中的部署和全站界面风格约定。

## 计划与文档的使用

- 开始开发时先定位相关代码；仅按本次任务需要查阅 README、开发计划及相关需求、技术或验收文档的对应章节，不默认整篇读取，也不主动加载历史归档。根据最新代码、运行状态和验收记录核对进度，不能只根据历史日期或勾选状态认定功能已完成。搜索时默认排除 `*.archive-*.md`，需要追溯时再单独搜索。
- `project/docs/product-requirements.md`：产品目标、角色、功能范围与业务规则。`project/DESIGN.md`：设计说明。
- `project/docs/development-plan.md`：当前计划与历史归档入口。按需查阅任务涉及的阶段及依赖，工作完成后在相关功能文档记录实际验证证据；确需更新整体进度时再更新计划，避免累积冗长历史。
- `project/docs/technical-decisions.md`、`project/docs/stack-refactor.md`、`project/docs/platform-development.md`：架构决策、技术栈、开发与测试方式。
- `project/README-runtime-management.md`、`project/README-storage-location.md`、`project/docs/p2-operations-handoff.md`：运行管理、存储位置和运维交接；部署前核对当前实际环境，历史交接或部署文档中的地址、服务名和状态不保证仍然有效。
- `project/docs/access-and-usage.md`、`project/docs/user-models.md`、`project/docs/chat-integrations.md` 和 `project/docs/feishu-wizard.md`：分别说明权限与用量、用户模型、聊天渠道及飞书向导；按改动范围查阅。`project/docs/` 中的功能说明和验收记录用于追溯实现及验证边界。
- `项目交接.md` 汇总项目入口；`history/manager-codex/README.md` 是原管理容器中的 Codex 沟通记录索引。历史记录可能包含敏感信息，禁止提交或公开；不要将认证信息写入源码、普通日志或文档。
- 功能、接口、配置、部署或验收状态变化时，同步更新受影响的说明和实际验证结果；准确区分已开发、已部署、已应用到 Hermes 和已验证外部连接。

## 开发、验证与发布

1. 在宿主机源码目录完成开发，执行与改动相适应的检查和测试；前端日常修改无需生产构建或发布，检查使用 `npm run check:frontend`。遵循现有权限、数据保护、兼容性与界面风格约定。
2. 后端 Python 代码修改并通过必要验证后，执行 `docker exec happynewmah-manager managerctl restart` 重启后端；前端由 Supervisor 的 `frontend-dev` 程序持续运行 `npm run dev -- --host 10.88.2.8`（5173），Nginx 将页面与 HMR WebSocket 反代至该端口，API 保留现有鉴权入口（4174）。普通前端源码保存后自动生效，不运行构建、发布或后端重启。启动配置、依赖变更按需重启开发进程。涉及数据库迁移或运行环境升级时，保护已有数据、配置及凭据，按改动范围验证。
3. 检查容器和服务状态及鉴权，更新相关计划、说明和实际验收结果；无法完成浏览器或业务验证时明确说明，不以静态检查或模拟结果冒充。
4. 用户当轮另有部署或暂停要求时，以当轮要求为准。
5. 开发完成后，执行发布脚本 project/scripts/publish.sh 推送代码到公网服务器

## 备份职责

用户于 2026-11-16 明确：备份由用户定期磁盘快照负责，目前无需恢复到历史部署节点。

- Agent 专注维护当前代码、必要文档和相关验证；除非用户明确要求，不主动创建源码、数据库、运行目录或部署归档备份，不设计备份保留策略，也不将备份或恢复点检查作为开发、迁移、升级的前置条件。
- 继续保护正在使用的用户数据、配置和凭据。清理备份不扩大为清理业务数据。
- 本约定取代旧文档中要求 Agent 自动备份或保留恢复材料的流程。
