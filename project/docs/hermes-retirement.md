# Hermes 下线与 Agent 在线安装验收

日期：2026-11-05。按用户要求移除 Hermes 及相关功能，随后调整为“基础容器不预装 Agent，初始化时在线安装”。已开发、发布到现有服务，并使用生产 Chrome DevTools 验证。[工作空间](http://10.88.2.8:4174/)。

## 最终产品

- 默认进入 Codex 聊天；保留 Codex 运行环境、运行任务、账户、大模型厂商管理、用户/用户组和审计。
- 移除 Profile 工作台、原生 Profile/Gateway 操作、旧在线聊天、旧飞书向导、共享记忆占位、Profile 数量配置及个人模型自动队列。旧 `/api/profiles`、`/api/runtime/*`、`/api/runtimes`、`/api/models/routing` 返回 410；后台仅领取 Codex 与停用账户停止容器任务，宿主拒绝旧 Profile、配置、飞书、旧聊天与用量操作。
- 模型页只管理厂商和目录，厂商开关改为独立 `/api/models/provider-state`，保留归属、CSRF、策略锁和预期版本校验。Codex 使用明确选择的单一模型，旧 Hermes 模型别名与队列路由关闭。
- 旧 Hermes 数据、数据库记录和镜像仅作为归档及恢复材料，不自动转换成 Codex 会话，不删除已有凭据或工作文件。

## 最终运行架构

规范构建文件为 `deployment/codex/Dockerfile`。镜像 `local/happynewmah-codex-minimal:20261105`，不可变 ID 为 `sha256:9c3fd3a7fed68968380a86b271225359ea168db1d8205e9143fc2f05ee3cdb6d`。

基础镜像包含 Python 管理组件、模型桥接及必要系统依赖，不包含 Hermes、Codex 等 Agent 二进制；空运行目录中没有 `codex` 命令。首次点击「初始化 / 在线安装」，后台显示安装阶段，由宿主受控流程解析官方正式版本、固定操作计划、下载并校验 SHA-512、包成员和版本，再安装到 `/runtime/codex/releases/<version>`，原子切换 `current` 并启动 App Server。CLI 命令仅在安装完成后提供。下载失败明确报告；已有安装初始化只启动，不自动升级。

用户容器继续 `network=none`、只读根文件系统、UID/GID 10000、cap-drop ALL 与独立持久化目录。下载由宿主完成，缓存使用前重新校验官方完整性信息。安装、会话和模型覆盖随用户数据保留，重建不重新下载已安装版本。

已保留数据重建两个现有用户容器；原来的 0.164.0 和 0.166.0 分别保留。原先镜像内置的 0.164.0 在迁移时安装同版本到持久化目录。两个用户容器、管理容器及数据库健康。管理容器没有 Hermes，旧飞书出口服务已停止并禁用开机启动，模型出口继续服务于 Codex。

## 验证结果

- 前端构建通过；管理容器内 `npm run check` 通过。
- 相关自动化测试 56 项通过：旧路由对 GET/POST/PATCH/DELETE 均返回 410；厂商开关归属/CSRF/预期版本；Codex 权限与任务；首次安装成功和下载失败；会话、流式、停止、恢复、模型选择与浏览器流程。执行范围为 `test_hermes_retirement.py`、`test_codex_runtime.py`、`test_codex_models.py`、`test_codex_chat.py`、`test_codex_chat_ui.py`，未宣称全量历史 Hermes 测试通过。
- 独立真实空容器验证：镜像无 Agent、无 `codex` 命令；官方源安装 0.164.0 后 App Server 启动，删除并重建容器后仍使用持久化版本。发行包在线校验，本轮使用空下载缓存从官方源实际下载发行包（不是只读取已有缓存），具体证据见[配套 JSON](hermes-retirement-verification.json)。
- 生产 Chrome DevTools：登录后的默认页、保留的聊天历史、运行状态、用户组及账户页通过；旧入口不出现且自动网络请求没有旧 Profile/队列 API。旧路由实际返回 410。
- 生产真实文本对话先返回 `CODEX_ONLY_OK`；发布最终精简镜像后在同一会话继续对话返回 `ONLINE_INSTALL_OK`，前一轮历史仍可见。聊天、原生历史及 SSE 请求返回 200。
- 1440px 桌面和 390px 手机检查无页面横向溢出；手机抽屉导航、运行环境说明及模型页正确。展开用户组表单仅显示三个 Codex 权限，不显示 Profile 配额；展开模型厂商表单未回显密钥，输入框未溢出。未提交更改现有凭据或组策略。
- 生产同值保存厂商开关返回 200，厂商开关和历史队列数据未改写。最终正常操作后的控制台无错误或警告；主动访问旧接口所产生的预期 410 单独记录。
- `/api/health` 返回 200、`stage=Codex-workspace`，未登录 `/api/session` 返回 401。

## 备份与恢复

无业务数据库迁移。沿用 `managerctl` 与受控宿主控制器，在停止平台后备份数据库，停止用户容器后归档全部真实用户运行目录，并保存注册表、旧控制器、镜像 ID、前端产物和源文件恢复材料。重建前逐文件哈希核对持久化数据。归档不包含运行时 socket（tar 忽略 socket），这些不是持久化业务数据。

私有发布材料：`/opt/HappyNewMah/deployment-archives/remove-hermes-20261105` 与 `/opt/HappyNewMah/deployment-archives/codex-online-install-20261105`。目录权限 0700，数据库及用户归档为 0600；包含用户数据及凭据，不提交或公开。

宿主入口 `scripts/release-hermes-retirement-host.py` 支持 `activate`、`rollback`；回退前先停止平台。rollback 恢复旧镜像与宿主模块并保留当前用户数据，按需恢复匹配的前端/后端后再启动平台。不要以旧数据库/运行目录归档覆盖发布后的业务写入；不要直接重用仅支持单用户的旧增量发布脚本。

Codex 飞书等渠道、客户端、完整工具审批与用量对账未在本轮新增或外部验收。生产未新建临时用户执行首次安装；首次安装核心链路通过隔离真实空容器及任务自动化验证，生产验证覆盖现有用户的迁移、运行、历史和真实推理。
