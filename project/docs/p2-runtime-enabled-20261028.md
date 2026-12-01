# P2 运维状态更新：开发运行开关已启用

执行日期：2026-10-28。用户明确要求立即启用运行功能供开发联调。

## 已完成

- 业务库已应用 `001_foundation.sql` 和 `002_runtime_management.sql`。
- 已在持久化配置 `/home/lion/.config/happynewmah/postgresql.env` 中设置 `RUNTIME_ENABLED=true`，保留原数据库连接配置及文件属主/0600 权限。请勿将该文件复制进项目或输出其内容。
- 通过 `managerctl restart` 仅重启 platform 主控进程，未重建或重启管理容器、数据库、sshd。
- 已以 lion 身份核实新进程的实际环境中 `RUNTIME_ENABLED=true`。
- `managerctl check` 成功；真实 `/api/health` 返回 HTTP 200：`{"ok":true,"stage":"P2-runtime","runtimeEnabled":true}`。
- 未登录访问 `/api/runtimes` 与 `/api/operations` 均返回 401。
- 宿主控制接口以 lion 身份可用，`runtimeIntegrationAllowed=true`；network=none 与现有配额未改变。
- 启用前无待执行运行任务；本次未创建、启停、删除任何用户运行容器。

## 开发侧接手

本次是运行开关启用及主控启动验证，不是完整业务功能验收。请继续完成真实宿主协议适配、Profile 生命周期、配置/凭据和 workspace 保留语义，以及网页端到端与恢复验收。不要仅凭 runtimeEnabled=true 判断所有功能已经实现。

实际宿主控制器与构建源码参考目录（管理容器内）：`/tmp/happynewmah-p2-contract.Ze2AbF`，含 manifest.json 和此前交接说明；临时目录建议及时读取。

`docs/p2-operations-handoff.md` 和参考目录内早先的说明是执行前/前一阶段记录，其中“未迁移”“旧 PID 41”“runtimeEnabled=false”已被本次结果取代。

## 审计与备份（宿主 root 可读）

- 本次开关启用：`/root/happynewmah-runtime-enable-audit/20261028T053010Z-8613a6/result.json`
- 前一阶段数据库迁移：`/root/happynewmah-p2-audit/20261028T051104Z-7a9477/result.json`
- 迁移前数据库归档：`/root/happynewmah-p2-backups/before-002-20261028T051105Z.qYOBHt.dump`
- 未做数据库恢复演练或定时备份配置。

## 日常操作

`managerctl status` 查看主控；`managerctl check` 做只读启动预检；`managerctl restart` 在代码更新后重启主控。
开发访问沿用原有 SSH 转发至容器 `127.0.0.1:4174` 的方式；本次没有新增 Web 监听地址或更改路由器、防火墙。
如需撤销本次运行功能，可将受限持久化配置中的 RUNTIME_ENABLED 改为 false，再重启 platform。不要恢复旧数据库归档来切换功能开关。
