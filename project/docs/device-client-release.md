2026-11-18：macOS 正式版更新到 **0.8.9**，默认下载与签名更新清单均指向经用户确认的同一构建；已撤下单独局域网入口。详见 [macOS 验收](device-macos.md)。Windows 保持 0.9.1。

2026-11-13：Windows 最新 **0.9.0** amd64/arm64 更新包已签名并发布，增加电脑操控屏幕边缘流光；macOS 保持 0.8.7。Go race/vet、双架构构建、管理容器读取版本/签名/文件摘要校验通过；Windows 真机流光待验收。公网主站与联通入口健康，移动入口从本次宿主检查超时。发布恢复材料与完整验证边界见 [Windows 流光](device-control-glow.md)。下文为此前发布历史。

2026-11-07 最新客户端 **0.5.0**，双线路包已发布。移动公网与双域名 TLS 有效；用户应用映射后联通公网 TLS/WSS 与固定联通任务/文件已验通，详见 [线路验收](device-client.md)。客户端的 Windows 真机线路 UI 未验收。

# 电脑客户端发布与恢复

2026-11-07 最新包为0.4.0，增加独立本机网络授权。签名包恢复材料 `deployment-archives/device-package-20261107-121505/`，Web／代理后端与015迁移恢复材料 `deployment-archives/extensions-network-20261107/`；沿用现有签名发布器和本机更新授权，不直接覆盖旧EXE或降级。生产Go协议链路已验，Windows网络真机待验，详见 [扩展与网络](extensions-and-network.md)。

2026-11-07：本次首版已激活并完成服务端/浏览器验收，Windows 真机仍待验。

## 发布材料与顺序

宿主入口为 `scripts/release-device-client-host.py`，私有材料在 `/opt/HappyNewMah/deployment-archives/device-client-20261107/`，目录及 `backup/` 均为 root:root、0700。这里含平台数据库备份及私有配置，不能提交、公开或复制进普通日志。

`verification.json` 必须在源码和 Windows 包冻结、必要检查通过后生成。脚本核对其中的源码 SHA-256；`release.json` 记录是否尝试及完成激活。存在发布记录时不能直接重跑，应先查明上次实际停在何处。源码挂载不代表静态资源已经构建或服务已经重启。

脚本先保留 manager 环境和入口服务配置，停止 manager，再创建并检查 `backup/platform-before-activate.dump` 的归档目录；随后准备目录和共享密钥、更新设备配置与可信 broker、应用 013/014 增量迁移，检查并启动 manager，最后校验暂存 Nginx 配置后替换和平滑 reload，启用并重启设备 broker。`pg_restore --list` 只核对归档可读及目录，不代表已执行完整恢复演练。

设备文件使用容器 `/home/lion/.local/share/happynewmah/device-files`，映射宿主 `/opt/HappyNewMah/.lion-home/.local/share/happynewmah/device-files`，0700、UID/GID 3122。`.device-ingress` 为 2750、UID 3122/GID 33，供独立 Nginx 访问受控 Unix socket。发布脚本会把原宿主探测程序保存为 `backup/device-transport.py`，更新 `/usr/local/lib/happynewmah-devices/transport.py` 并重启 `happynewmah-device-transport.service`。外部 `/health` 与探测 WSS 仅表明 `scope=transport-probe`；平台 API `/api/health` 才负责数据库健康。首次生成的宿主和 manager 桥接密钥必须保留并保持一致；不得输出内容或在失败重试时随意重置。

本发布不重建用户容器，不变更默认路由、主站或韩国入口。完成脚本后仍须分别检查服务、本人鉴权与生产浏览器；跨平台协议测试不能替代 Windows 本地授权、DPAPI、Edge 和桌面操作验收。

## 故障时先核对状态

`activationFailed` 说明发布过程抛错，并不表示所有进程已停止或已经回退。先查看 `release.json`、失败阶段与下列只读状态，不重复下发可能已经执行的电脑任务：

```bash
systemctl status happynewmah-devices-nginx happynewmah-device-agent --no-pager
nginx -t -c /etc/happynewmah-devices/nginx.conf
docker exec -u lion happynewmah-manager managerctl status
```

若尚未修改配置或迁移，只在核对服务及备份后恢复 manager；若已迁移或已有设备/任务/文件写入，优先修复当前版本继续启动。发布失败后 manager 可能保持停止，须明确恢复其可用性。恢复前补做当前平台库及相关文件的一致备份，并保留故障现场与日志；日志中不要包含绑定码、设备 token 或密钥。

## 需要撤回功能时

1. 先关闭客户端允许操作开关，核对运行或结果未知的任务。停止设备 broker：`systemctl disable --now happynewmah-device-agent.service`；该操作不会关闭独立设备 Nginx、DNS 和证书定时器。
2. 若要关闭外部设备 API，用 `backup/device-nginx.conf` 恢复此次发布前的只读入口；先用独立暂存文件执行 `nginx -t -c <暂存绝对路径>`，通过后替换 `/etc/happynewmah-devices/nginx.conf` 并 reload 对应服务。不要改主站配置。保留健康/探测服务及证书自动续期；如需恢复其原始响应代码，将 `backup/device-transport.py` 原子恢复到 `/usr/local/lib/happynewmah-devices/transport.py` 后重启 `happynewmah-device-transport.service`。
3. 在短暂停止 manager 后恢复与原迁移状态兼容的应用和完整前端构建。`backup/backend/app.py`、`backup/backend/__main__.py` 和 `backup/frontend-dist/` 是本轮前置材料；恢复前与后续修改核对，只撤回本功能相关改动。前端必须连同对应 assets 恢复，不能只复制 `index.html`。配置仅撤回本次增加的设备项；`manager-before.env` 用于比对，避免整份覆盖发布后新增配置。
4. 运行 `managerctl check`、启动 manager，并验证主站、登录、既有会话及用户环境。明确记录设备 API、broker、前端各自实际状态；对设备和任务结果作核对，不能自动重放旧任务。

013/014 为新增数据表和索引，撤回界面与入口不要求删除这些表。必须保留发布后产生的设备、任务、文件记录及其文件目录和密钥；禁止把 `platform-before-activate.dump` 或更旧的平台库直接导回正式库覆盖新写入。需要分析历史快照时，恢复到隔离数据库；正式数据修复必须基于当前库按需处理并另行验证。文件元数据和字节应同时核对，不单独回退其中一边，不清空用户运行目录或重建用户容器。

## 实际发布与验收记录

- 北京时间 2026-11-07 15:34 首次激活；备份平台 PostgreSQL 并通过 pg_restore --list，013/014 已应用，manager readiness 与 migration checksums 通过。
- manager、设备 Nginx/transport/broker、既有站点入口/助手桥均正常，六个原有容器健康。没有重建用户容器、改默认路由或替换旧证书。
- 162 项最终后端回归、61 项 broker/CLI、25 项真实 Nginx/TLS/UDS、1 项 React 交互通过；Windows 28 项 Go race/vet/两种架构构建通过，均无跳过。
- 真实域名验证 TLS/WSS 绑定、只读协议任务、双向 4 MiB+ 分块/offset/重复块/Range/SHA-256/表单及撤销；Windows 下载包摘要与 manifest 一致。连接器仅 mock system.info，未执行 Windows 动作。
- 两个真实禁网用户容器本人身份/列表通过；宿主 root 及挂载同 socket 的未登记容器均 403，临时容器已移除。
- Chrome 使用单独临时普通用户会话验证 LAN 的桌面/390px 手机绑定、在线状态、任务完成、真实跨域 4 MiB+ 上传、解绑取消与确认。原生下载首次遇 Origin:null 403，窄修回归后重启 manager；随后 LAN 和正式 HTTPS 下载均 200，HTTPS 页面保留且控制台无错误/警告。LAN HTTP 发起下载会出现 Chrome 不安全发起页面提示，不描述为零错误；用户下载应使用正式 HTTPS 工作空间。
- 临时浏览器账户、会话、3 台协议设备和3份文件已清理；两轮生产协议脚本创建的独立临时账户/设备/文件也已清理。验收使用预置短期测试会话，不代表本轮重测了密码登录。
- 私有 source-final/ 与 verification-final.json 保存最终校验版本；release.json 保留初次激活及 null-origin 下载修复记录。不得将旧 verification.json 当成补丁后的唯一源码摘要。
- 未完成：真实 Windows UI/DPAPI/Edge/桌面/锁屏/长期断网/2 GiB 压力、自然语言模型实际触发电脑任务及模型视觉。客户端 0.1.0 未签名，macOS/联通尚未实现。

## 2026-11-07：双线路 0.5.0

0.5.0 为移动/联通自动优选、固定线路及 RTT 展示增加 signed package。发布恢复归档见 `/opt/HappyNewMah/deployment-archives/device-package-20261107-140824/`；源码、配置和旧移动证书恢复材料见私有目录 `/opt/HappyNewMah/deployment-archives/device-routes-20261107-135011/`。DNS 与两域名证书已部署；设备回包策略仅影响联通路由器转发到设备 TCP 23989 的连接，默认路由不变。首轮联通入口未连通；用户应用映射后韩国公网与 Chrome 设备入口通过 TLS/WSS。固定联通业务脚本验证任务、双向 4 MiB+ 文件、续传和撤销并清理临时数据。去掉仅适用于宿主本机 DNAT 的条件后，实际入站和回包标记规则命中增长。

恢复回程规则时，先停止/禁用 `happynewmah-device-return-route.timer`，再执行 `/usr/bin/python3 -I /usr/local/lib/happynewmah-devices/return_route.py remove`，最后删除 Nginx 对返回路由 oneshot 的依赖 drop-in。恢复入口配置前，检查 DNS 定时器的 `enabledEntries` 与 Cloudflare 现有记录；不要删除仍在使用的记录。恢复 Nginx 需用带 `nginx -t` 的 staged copy 后平滑 reload。设备证书旧 pair 在归档 `backup/device-tls-before/`，Certbot 自身旧 lineage 版本仍保留；不要恢复主站证书或覆盖设备/任务数据库。Windows 客户端拒绝降级，修复需签发更高版本。
