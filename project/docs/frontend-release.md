# 前端发布脚本

**当前公开入口已调整**：用户将前端静态文件部署在美国节点 `/var/www/hnm/`，该节点仅反代后端路径。本脚本仍只构建及管理本机 `frontend/dist` 和宿主入口，不上传美国节点；其 status/dev/rollback 也不代表美国前端状态。美国节点发布需另行同步产物，见 [美国静态入口](us-static-entry.md)。以下命令的模式切换均指宿主入口。

脚本在宿主机上以 root 运行：`/opt/HappyNewMah/project/scripts/release-frontend-host.py`。只使用 Python 标准库和现有 Docker、curl、Nginx，不安装新依赖，不重启后端或用户容器，不修改数据库。

日常默认使用 HMR；本脚本只有显式执行 `publish`、`dev` 或 `rollback` 才改变线上模式。新增脚本本身不会将域名切为发布版。

## 命令

```sh
# 查看配置模式和本机 TLS 入口实际返回的模式
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py status

# 预览发布步骤，不写文件、不构建、不切换模式
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py publish --dry-run

# TypeScript 检查和真实构建，仅生成候选产物，不覆盖现有 dist 或切换模式
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py build

# 构建并发布；域名页面切到发布版 4174，API 保持 4174
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py publish

# 切回 Vite 开发版 5173；确保 frontend-dev 已启动，保留发布版产物
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py dev

# 用 publish 输出的发布编号回退，恢复该次发布前的产物和页面模式
sudo python3 /opt/HappyNewMah/project/scripts/release-frontend-host.py rollback RELEASE_ID
```

`publish` 每次从当前源码重新构建；`build` 用于独立验证，并不自动激活其候选产物。构建错误详情写入命令起始时打印的 `build.log`。

## 发布与回退

1. 核对管理容器的可写源码挂载、现有产物和服务。通过宿主锁防止多个脚本同时构建或切换。
2. 以容器 lion 用户先运行 `npm run check:frontend`，再执行 Vite 构建，输出至独立的 `.frontend-releases/<编号>/dist`。当前正在服务的 `frontend/dist` 在构建期间保持不变。旧版 assets 中缺少于新目录的文件会保留，供发布前已打开的页面继续加载旧散列资源。
3. 校验产物、记录原模式与新产物摘要，然后使用 Linux `renameat2(RENAME_EXCHANGE)` 原子交换候选目录与 `frontend/dist`。整个交换期间 dist 路径持续存在；原产物保留在该编号的候选目录中。
4. 原子写入 root 所有、0600 的 `/etc/happynewmah-sites/conf.d/frontend-mode.json`。Gateway 每次同步读取模式并生成 Nginx 配置，应用前执行配置检查；无需重启 Gateway。不存在模式文件时默认 development；不合法、非 root 所有或权限不安全的配置不应用，保留上一份正常路由。
5. 最长等待 30 秒，直接通过宿主 Nginx 的本地 TLS 入口验证页面模式、发布版 HTML 与入口资源字节、API 健康和未登录 401，并执行 `nginx -t`。验证或发布记录写入失败时，自动交换回原产物并恢复原模式。脚本失败会返回非零退出码。

发布版页面仍由原 FastAPI 静态文件路由提供，不新增发布版进程或端口。`frontend-dev` 保持运行，便于切回开发版；发布版页面不受前端源码保存影响，需再次 publish 才更新。

发布记录、构建日志在宿主 `/opt/HappyNewMah/deployment-archives/frontend-releases/<编号>/`，产物与回退目录在源码 `/opt/HappyNewMah/project/.frontend-releases/<编号>/`。不自动清理历史文件；需要回退的编号对应目录不可删除或修改。显式 rollback 只允许当前产物摘要仍匹配的已发布记录，避免覆盖后续版本；成功后标记 rolled_back，拒绝重复回退。

自动回退覆盖正常命令失败和可捕获中断；断电、SIGKILL 或回退本身也失败时，按保存的编号检查 `release.json`、候选目录和模式文件，不能把错误提示当成恢复成功。

## Gateway 安装

此版本依赖支持 `frontend-mode.json` 的 Gateway。源码为 `deployment/sites/site_gateway.py`，宿主安装文件为 `/usr/local/lib/happynewmah-runtime/site_gateway.py`。首次安装该功能时按现有站点运维入口更新可信安装文件并重启一次 `happynewmah-site-gateway.service`。脚本会拒绝在缺少该功能的旧 Gateway 上执行模式切换。

日常只通过脚本切换模式，不直接编辑生成的 `sites.conf`。日常 HMR 规则见 [开发版运行说明](frontend-hmr.md)。

## 实际验证

2026-11-08 14:25（Asia/Shanghai）：

- Gateway 相关测试 38 项通过；发布脚本最终版本测试 12 项通过（pytest 0.29 秒，验证入口总计 1.21 秒）。包含真实临时目录交换、构建失败不改变线上文件、验证失败/记录写入失败后的自动恢复、显式回退和过期版本拒绝。服务调用在这些测试中隔离，未对线上执行 production 切换。
- 宿主真实执行 `build` 成功，TypeScript 与 Vite 总构建耗时 2.28 秒；产物编号 `20261108T062048Z-04175c`，状态 prepared，未覆盖当前 dist。构建有既存的大包体积提示（主包超过 500 kB），不影响构建结果。`publish --dry-run` 和 `dev --dry-run` 正常，非法回退编号被拒绝。
- 开发版和发布版两套 Nginx 候选配置均通过 `nginx -t`。新版 Gateway 已安装到可信目录并重启，当前未创建模式文件，仍使用默认 development。变更前的源码与安装文件备份在宿主 `/opt/HappyNewMah/deployment-archives/frontend-script-20261108-061819/`。
- 宿主真实执行发布前检查与开发版验证：挂载、服务、本地 TLS 页面、健康接口、未登录 401 和 Nginx 检查通过；公网域名仍返回 `/@vite/client`。frontend-dev、后端、Gateway 与 Nginx 状态正常。另在项目实际文件系统的临时目录验证原子目录交换成功，并完成清理。
- 未实际执行 publish/dev/rollback 改变线上模式，未执行发布版公网浏览器或已登录业务流程；自动回退和显式回退的执行证据来自隔离文件操作测试，不冒充公网发布验收。

定位和初始设计未单独计时。备份后的实现、测试、构建与 Gateway 安装阶段实测 306.04 秒；至本地服务及公网检查完成再用 76.87 秒，总计 382.91 秒，不含此后文件系统验证及文档收尾。阶段时间点在上述变更备份目录的 `timing.json` 中。
