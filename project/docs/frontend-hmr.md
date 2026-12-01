# 线上开发版与 HMR

最新入口调整：用户已将公开站点前端放在美国节点 `/var/www/hnm/` 直接提供，只有后端路径走反代。该入口不再随本机 HMR 更新；以下描述保留宿主/管理容器开发入口的运行方式。具体边界见 [美国静态入口](us-static-entry.md)。

2026-11-08 用户指定 `https://hnm.151051.xyz` 直接使用开发版前端。

- 源码：宿主 `/opt/HappyNewMah/project` 挂载到管理容器 `/workspace/HappyNewMah`。
- 前端：Supervisor `frontend-dev` 以 lion 身份持续运行 `npm run dev -- --host 10.88.2.8`，监听管理容器私网 5173；容器自启、进程异常自动恢复。
- 入口：宿主 `happynewmah-sites-nginx.service` 在 8443 终结 TLS，现有公网链路保持不变。页面、Vite 模块和 `/__vite_hmr` WebSocket 转发到 `10.88.2.8:5173`；客户端使用 `wss://hnm.151051.xyz:443`。
- API：Nginx 将 `/api`、`/device` 及其子路径继续转发到 `10.88.2.8:4174`，由原有 LAN 入口保留公开域名 Origin 检查、`__Host-hm_session` Cookie 转换和后端 CSRF 校验；`/internal` 及子路径拒绝公开访问。Vite 不代理 API、不改写 Origin。
- 文件范围：Vite 只允许公开 frontend 和 node_modules；保留默认敏感文件拒绝规则。开发模式按要求公开前端源码；不能把服务端凭据写入前端或 Vite 环境变量。
- 页面保留禁止嵌入、nosniff、禁止 Referer 和 no-store 响应头。开发版 CSP 为 Vite/React 的内联刷新脚本、CSS 和指定域名的 HMR WebSocket 放行；API 继续使用后端原有 CSP。

## 日常操作

2026-11-16：LAN／公网入口方法白名单增加 PUT，支持个人补充和管理员全局指引保存。Origin、会话 Cookie 和 CSRF 校验继续保留。修改 `scripts/lan-preview.mjs` 后需执行 `docker exec happynewmah-manager supervisorctl -c /etc/supervisor/happynewmah-manager.conf restart lan-preview` 才生效；重启后核对 health、未登录鉴权及真实请求方法，不能只验证绕过代理的隔离 API。

前端源码保存即触发 HMR，必要时 Vite 自动刷新；不执行 `npm run build`、复制 `frontend/dist` 或另行发布。按改动范围运行 TypeScript 和相关验证，并检查域名中的实际页面。后端 Python 保存后不会自动重载，完成必要验证后执行：

```sh
docker exec happynewmah-manager managerctl restart
```

查看状态或在依赖、启动配置变更后重启开发进程：

```sh
docker exec happynewmah-manager supervisorctl -c /etc/supervisor/happynewmah-manager.conf status
docker exec happynewmah-manager supervisorctl -c /etc/supervisor/happynewmah-manager.conf restart frontend-dev
```

`npm run check:frontend` 只做 TypeScript 检查，`npm run build` / `check:release` 保留为明确需要生产产物时的工具。

显式发布、切回开发版和回退使用 [前端发布脚本](frontend-release.md)。普通前端开发仍通过 HMR 生效，不自动执行 publish。

## 配置维护与恢复

`deployment/frontend-dev.supervisor.conf` 为源码中的运行定义，管理容器主 Supervisor 配置通过 `[include]` 加载它；镜像配置模板在宿主 `docker/manager/supervisor-manager*.conf` 中同步保留 include。修改程序定义后通过 `supervisorctl reread`、`supervisorctl update frontend-dev` 应用。

Nginx include 由 `deployment/sites/site_gateway.py` 生成；对应宿主安装文件 `/usr/local/lib/happynewmah-runtime/site_gateway.py`。不要只修改 `/etc/happynewmah-sites/conf.d/sites.conf`，否则下一次站点同步会覆盖。修改渲染代码后先运行相关站点测试，再更新安装文件、重启 `happynewmah-site-gateway.service` 并检查 `nginx -t -c /etc/happynewmah-sites/nginx.conf` 和实际路由。

初次 HMR 切换前的源码、Supervisor 配置、安装版 Gateway 与 Nginx include 保存在宿主 `/opt/HappyNewMah/deployment-archives/vite-hmr-20261108-122927/`。当前版本通过发布脚本的 publish/dev/rollback 选择模式，无需恢复旧版 Gateway；模式由 root 私有的 `conf.d/frontend-mode.json` 保存，缺省 development。本次初始切换不迁移数据库、不重建用户容器。

## 实际验证

2026-11-08 12:35（Asia/Shanghai），已在现有管理容器和公网域名完成切换并验证：

- `npm run check:frontend` 通过。站点运行层测试 36 项通过（pytest 1.31 秒，验证入口总耗时 2.17 秒），LAN 入口现有鉴权测试 2 项通过（Node 总耗时 196.88 毫秒）。站点测试要求 root 所有的清单与 Socket；首次误以 lion 运行有 6 项权限相关失败，改用文档指定的 root 和独立临时目录后全部通过。
- 候选配置和应用后的 `nginx -t` 均通过；`frontend-dev`、`platform`、`lan-preview` 为 RUNNING，站点 Gateway 和 Nginx 为 active。Vite 首次因历史 root 所有的生成缓存无法写入而退出，仅修正 `frontend/node_modules/.vite` 缓存归属为 lion 后启动成功。
- 公网 `/` 返回 200，HTML 包含 `/@vite/client`；`/@vite/client`、`/src/main.tsx` 均返回 JavaScript 200。实际浏览器显示登录表单，控制台出现 `[vite] connected.`。窄窗口下无横向溢出；未执行已登录业务流程。
- 实际浏览器加载临时 CSS 后，将磁盘文件的 CSS 变量从 before 改为 after，浏览器自动更新为 after，`performance.timeOrigin` 不变，窗口内验证标记保持不变；控制台出现 `hot updated`。保留页面响应头的最终配置生效后再次完成相同验证。临时验证文件已删除。
- 公网 `/api/health` 返回 200，未登录 `/api/session` 返回 401，带不可信 Origin 的 POST 返回 403。`/internal` 和子路径返回 404，Vite 读取实际后端源码路径返回 403，私网开发端口的不可信 Host 返回 403。公网响应已核对 no-store、DENY、nosniff、no-referrer 和开发版 CSP。
- 本次没有生产构建、覆盖 `dist`、修改数据库或重建用户容器；后端 Python 业务代码未修改，现有后端进程保持运行。只新增前端开发进程并更新站点 Gateway/Nginx 路由。

定位阶段未单独计时。备份后到最终 HMR 验证的实测墙钟为 366.86 秒：实现与前置验证合计 130.03 秒，启动开发服务及应用路由 54.93 秒，公网浏览器、响应头补齐与最终验证 181.90 秒；不包含此后文档收尾。具体时间点保存在上述备份目录的 `timing.json` 中。
