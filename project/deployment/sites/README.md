# 受控站点运行层

本目录实现站点发布的宿主扩展、用户进程托管和禁网容器入口。宿主代码须复制到 root 所有、用户不可写的可信安装目录后运行，不能直接让 root 服务加载项目可写源码。

## 接线

- 将 `contract.py` 以 `sites_contract.py` 安装，与 `host_sites.py`、`runtime_sites.py`、`site_gateway.py`、`site_bridge.py` 放在同一个可信目录。宿主控制器导入 `host_sites` 后调用 `host_sites.install(module)`，沿用既有 `owned()` 校验和受限 Docker 接口。
- 控制请求有 `sites_sync`、`sites_status`、`site_project`、`site_process`、`site_logs`。精确字段见共享 contract；全用户快照最多 16 个站点，每条启动命令最多 2048 个 UTF-8 字节，以保留既有 64 KiB 宿主请求上限。
- 宿主可信状态在 `/var/lib/happynewmah-sites/owners/<UUID>.json`。目录和文件仅 root 可访问；Docker ID 和 instance 由已有宿主归属记录解析，浏览器不提供 IP、容器名或网络 namespace。
- Gateway 使用 `/run/happynewmah-sites/<站点 UUID>.sock`，目录 root:www-data 0750、socket 0660。子进程只进入已验证且由 FD 固定的租户网络 namespace，降至 nobody 后连接指定回环端口；不进入用户 mount namespace，也不执行用户文件。
- 独立 Nginx 使用 `/etc/happynewmah-sites/nginx.conf`。在 `http` 中定义 TLS 证书、`map $http_upgrade $hnm_connection_upgrade { default upgrade; "" close; }`，并 include `/etc/happynewmah-sites/conf.d/*.conf`。Gateway 生成其中 `sites.conf`：默认 8443 拒绝未知 Host，主站页面及 HMR WebSocket 代理到管理容器 5173，`/api`、`/device` 及子路径保留 4174 鉴权入口，`/internal` 及子路径拒绝公开访问；用户站点精确匹配已登记域名并代理到 Unix socket。2026-11-08 主站切为开发版，配置及验收见 [前端 HMR](../../docs/frontend-hmr.md)。
- Gateway 启动参数 `--reload-nginx` 会在内容变化或自身首次启动时执行固定的 Nginx 配置检查，然后 `systemctl reload happynewmah-sites-nginx.service`。失败恢复原文件并重试；不得据“文件相同”冒充实际重载成功。首次安装应先用空站点渲染启动独立 Nginx，再启动 Gateway。
- 主站页面模式由 root 私有的 `/etc/happynewmah-sites/conf.d/frontend-mode.json` 决定，缺省 development（5173），production 使用现有静态产物入口 4174。使用 [前端发布脚本](../../docs/frontend-release.md) 切换，Gateway 持续读取并应用，API 与租户站点路由保持原有入口。
- 部署的服务身份与 systemd 限制必须允许 Gateway 访问 Docker、读取 root-only 清单、打开目标 `/proc/PID/ns/net`，并使用 `nsenter`；不能将 Docker 权限或宿主管理 socket 提供给用户容器。Nginx 工作者只需要读取其自身配置、证书和连接上述 Unix socket。

## 生命周期与确认

用户助手在容器内执行固定 helper，身份为 UID/GID 10000。项目 UUID 在本用户 SQLite 中解析，工作目录逐级拒绝符号链接和越界；用户启动命令只在自己的容器内运行，平台/模型环境凭据不被继承，仍保留 `PGSERVICE=workspace` 等既有只读用户数据库连接说明。

空命令只代理用户自行启动的应用。非空命令由独立用户 supervisor 管理，支持启动、停止、重启；仅信号实际创建的进程组，不根据任意 PID 文件操作，不停止用户手动启动的服务。停止和禁用会关闭已托管的普通进程组；用户代码主动脱离进程组的行为仍属于该用户的同一信任域，并非新增项目沙箱。最多 16 个托管进程，失败重启有 2—60 秒退避；显式停止后本次 supervisor 生命周期不会自动重启。`autostart=true` 的命令在容器重启后由下次平台同步恢复，`false` 不在重启后自动启动。

进程配置保存在用户持久化 `/runtime/sites` 中；每站点日志滚动限制约 1 MiB，API 返回最近最多 64 KiB UTF-8 内容，并额外限制 JSON 转义膨胀。日志只向归属用户提供，不进入普通宿主日志。

Gateway 每约 2 秒核对清单与实际 Docker 归属、运行状态、PID/cgroup、网络 namespace。撤销或配置版本变化会先停止监听并关闭已有转发连接，再更新 Nginx。控制面连续 120 秒未保鲜时，该用户入口自动撤销；应用进程可继续在自己的容器内运行。快照只负责希望状态，不能替代实际授权和执行确认。

Gateway 在完成配置检查、实际平滑重载和旧连接撤销后，写 root-only `/var/lib/happynewmah-sites/applied/<UUID>.json`，确认准确 policy version 和清单 SHA256。宿主同步须等待准确确认后才返回成功，使后台仅在旧域名确实撤销后释放名称。Nginx 未运行、重载失败或租户 namespace 未验证时不确认对应新入口。

## 验证

单元与本地进程验证：

```sh
# 管理容器有既有 Python/pytest 依赖；root 用独立 pytest 用户名避免共用 lion 临时目录。
docker exec -u 0 -e USER=root -e LOGNAME=root happynewmah-manager \
  bash -lc 'cd /workspace/HappyNewMah && .venv/bin/python -m pytest -q tests/test_site_runtime.py'
```

2026-11-07：35 项通过，覆盖严格契约、域名/端口/请求体上限、项目归属及符号链接、真实进程启停与退避、环境凭据边界、日志体积、过期撤销、重复域名、主站 Origin 保留、准确 Gateway ACK，以及 Nginx 重载失败恢复与重试。

宿主 root 可运行 `verify_isolated.py`。它创建两个临时 `network=none` 容器和独立临时清单/Socket，不使用已有注册用户；正常和异常退出均清理临时容器及文件。2026-11-07 已在普通运行和同正式 `PrivateTmp=yes`、`ProtectSystem=full`、`ProtectHome=yes`、`NoNewPrivileges=yes` 的 systemd 隔离下验证通过：同端口用户隔离、UID10000、无平台/模型环境密钥、256 KiB 二进制上传、SSE 无缓冲、WebSocket 握手/帧、活动连接撤销及确认、另一用户不受影响、进程禁用、容器重启自启、网络 namespace 恢复、120 秒策略过期。隔离验证使用测试 include，不执行正式 Nginx 重载；公网证书、FRP、正式 Nginx、页面及既有上游业务的验收由部署流程另行记录。
