# Docker 存储位置与迁移验收

2026-11-16（Asia/Shanghai），按用户授权暂停服务，将本机 Docker 数据从根分区迁移至 `/opt/docker`。本次只调整本机 Docker 存储和启动依赖，没有修改或发布应用代码。

## 当前配置

- Docker 使用 `overlay2`，`DockerRootDir=/opt/docker`。
- `/opt` 是独立 ext4 分区，由 `/etc/fstab` 挂载。
- `/etc/docker/daemon.json` 保留原有 `features.containerd-snapshotter=false`，新增 `"data-root": "/opt/docker"`。
- `/etc/systemd/system/docker.service.d/data-root.conf` 设置 `[Unit]` 下的 `RequiresMountsFor=/opt/docker`。已有运行数据挂载、模型代理和宿主网络依赖保持不变。
- `/var/lib/docker` 现在是指向 `/opt/docker` 的兼容符号链接，没有保留两份数据。该链接兼容原已停止诊断容器元数据中的旧绝对路径；Docker 实际配置使用新目录。
- `/var/lib/containerd` 约 788 KB，本次未迁移；当前未启用 containerd 镜像存储。

PostgreSQL 数据仍使用原来的 `/opt/HappyNewMah/postgresql` 和 `/opt/HappyNewMah-user-postgresql` 绑定挂载。用户运行数据挂载点 `/var/lib/happynewmah-runtime-data` 的实际镜像文件为 `/opt/HappyNewMah-runtime-storage.ext4`，本次未移动这些业务数据。

## 执行与验证

1. 记录全部 9 个容器、镜像、网络、绑定挂载及运行服务；其中 8 个容器运行，`happynewmah-codex-api-check` 原已停止。
2. 暂停依赖 Docker 的运行控制、网络、设备和站点服务，正常停止应用、运行容器及四个数据库，再停止 `docker.service` 和 `docker.socket`。
3. 使用 `rsync -aHAXS --numeric-ids` 复制数据，再以 `rsync -aHAXScn --numeric-ids --delete --itemize-changes` 只读核对文件内容和元数据，差异为空。复制约 75 秒，校验约 24 秒。
4. `dockerd --validate` 通过后应用新路径和挂载依赖，启动 Docker。容器 ID、镜像、重启策略和绑定挂载保持一致；自定义网络保持原 ID，内置 `bridge` 网络在 daemon 重启时生成了新 ID。
5. 显式恢复用户数据库、用户运行容器和依赖服务，并执行 `docker exec happynewmah-manager managerctl start` 恢复默认不自动启动的后端 `platform` 程序。
6. 8 个原运行容器均恢复 `healthy`，四个数据库健康；管理容器 `frontend-dev`、`lan-preview`、`platform` 和 `sshd` 均为 `RUNNING`。原已停止的诊断容器保持停止。
7. 内网及公网 `/`、`/api/health` 返回 200，健康接口实际执行数据库 `SELECT 1`；未登录 `/api/session`、`/api/projects` 返回 401。隔离浏览器正常显示公网登录页面。
8. 检查 291 个进程的挂载及打开文件，未发现旧目录被使用。删除旧数据后建立兼容符号链接，重新验证所有运行容器可执行命令、健康状态正常、公网页面/API/鉴权正常，原诊断容器的日志接口仍可读取。

| 文件系统 | 迁移前 | 迁移后 |
| --- | --- | --- |
| 根分区 `/`，45 GB | 使用率 91%，可用 4.1 GB | 使用率 71%，可用 13 GB |
| `/opt`，98 GB | 使用率 22%，可用 77 GB | 使用率 31%，可用 68 GB |

23:50:52 开始停止服务，23:55:02 完成首次网站/API恢复验收，23:56:06 清理旧数据，23:57:05 完成清理后验收。停止服务至首次 HTTP 验收约 4 分 10 秒，包含迁移、恢复及验证时间，并非连续测量的精确中断时长。定位阶段未单独计时。

## 验证边界与已有问题

- 本次未执行整机重启、登录后的聊天或外部模型推理。Docker 的 `/opt` 挂载依赖已通过 systemd 实际配置核对。
- `happynewmah-stack.service` 在迁移前已为 `failed`，迁移后仍为该状态；迁移时按原运行清单手动恢复了容器、宿主依赖服务及 `platform`。2026-11-19 已修复并上线 [用户环境开机恢复](runtime-boot-recovery.md)，生产整机重启待计划内维护窗口复核。
- `/root/hnm-stream-performance-20261108`、`/root/hnm-history-limit-20261108` 等其他根分区目录没有清理。
- 未生成源码、数据库或运行目录备份；旧 Docker 数据仅在校验和恢复验收通过后删除。

## 2026-11-17 历史目录清理

用户进一步明确要求清理 `/root/hnm-stream-performance-20261108` 和 `/root/hnm-history-limit-20261108`。复核没有容器挂载、进程文件/工作目录引用或挂载使用这两个目录后，仅删除这两个历史备份与验收目录。实际增加可用空间约 19.98 GiB；根分区使用率从 71% 降至 24%，可用空间从约 13 GB 增至 33 GB。没有停止服务，也没有删除当前 Docker、数据库或用户工作区数据。两份对应功能验收说明已同步注明旧恢复材料不再保留。
