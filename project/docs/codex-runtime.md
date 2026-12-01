# Codex 用户运行架构

2026-11-09：按用户确认，用户运行容器的宿主默认进程／线程上限由 128 提高到 512，并热更新三个既有用户容器；创建或重建时控制器采用新默认值。各用户数据库容器仍为 128，CPU 和内存配额未变。三套环境的容器 ID、启动时间不变，均 healthy；运行控制器已重启并读取新配置，平台 health 200、未登录 session 401。禁网隔离测试在 152 个进程／线程已使用时通过模型桥接请求，厂商为本地替身。此前 admin 的一次发送失败与进程额度耗尽高度吻合，但原请求的桥接异常未留存，不能断言它是唯一原因；512 也不保证资源永不耗尽。未代发或重放失败任务。配置备份、回退说明及实际核验保存在 root 私有目录 `/opt/HappyNewMah/deployment-archives/codex-pids-512-20261109-110220/`，不可公开。定位、实施、验证和部署的分阶段耗时未单独测量。

2026-11-08：运行环境改为接入厂商，聊天输入区按消息选择该厂商下的模型。已发布到公网前端及两套用户运行组件；验证与边界见 [厂商与聊天模型选择](codex-provider-model-selection.md)。

2026-11-08 图片输入请求增量已发布：Codex 18889 专用回环桥、宿主代理与签名 Responses 入口允许最大 16 MiB 完整请求体，兼容 `view_image` 的 base64 历史；其他路径保持原限额。两套环境保留数据重建且不升级 Codex，真实官网任务续聊 completed。容器浏览器系统库仍未齐备，成品外部 Chrome 验收与恢复见 [官网对话验收](codex-official-site-chat-verification.md)。

2026-11-08 原生会话与受控版本更新：已发布并完成生产桌面／手机验收。支持 Codex **0.164.0、0.166.0**，推荐 **0.166.0**；两个既有用户均迁移成功，保留原 0.164.0／0.166.0，不自动升级。016 协议目录迁移已应用，网页是唯一受支持的用户聊天入口。原生线程与初始化迁移见 [网页聊天](codex-chat.md)，实际证据及验证边界见 [原生会话验收](codex-native-chat-verification.md)。

2026-11-07 页面排版更新：运行、网络和Skills统一缩进与标题层级，运行目录和模型说明按需展开，桌面Skills双列、手机单列。已发布并完成生产Chrome四种尺寸验收，详见 [运行环境页面](codex-runtime-ui-verification.md)。

2026-11-07 增量：已增加个人插件Skills管理、首次初始化14项固定默认Skills、平台／本人客户端HTTP(S)代理。容器继续 `network=none`，通过现有只读挂载的专属Unix桥；公共配置向工具shell设置 `HTTP_PROXY/HTTPS_PROXY` 等变量，真实App Server command/exec已验证自动继承并HTTPS200。模型仍走独立18889出口，权限互不替代；实际范围和依赖见 [扩展与代理网络](extensions-and-network.md)。

2026-11-06 后续：公共 Codex 指引引用容器内统一 `/run/hm-postgresql/client/ENVIRONMENT.md`，汇总当前权限、资源与数据库说明；账户/组策略和资源变更自动同步，不覆盖个人 Codex 指引或配置。详见 [Agent 环境描述与验收](agent-environment.md)。

2026-11-06：用户环境创建时增加独立 PostgreSQL 与受限业务账号；只读 client 和 socket 目录挂入 Codex 容器，公共助手指引引用使用说明。容器继续禁网，重建保留数据库和原 Codex 数据；当前镜像及发布入口、容量限制、备份和验收见 [用户数据库](user-postgresql.md)。

2026-11-04 起提供 CLI 安装、独立 App Server、持久化、公共基础配置与 Web 生命周期管理，以及复用「大模型管理」的 API 接入。2026-11-05 新增 Codex 网页聊天；无需创建 Hermes Profile 或登录 ChatGPT。渠道和用量展示尚待接入；配置已保存、服务运行与真实推理分别验收。

2026-11-05 修复首次初始化的启动时序：Docker 已运行时，Codex 控制 socket 仍可能尚未建立。初始化遇到该状态查询失败时，每 0.5 秒重新观测，等待窗口 30 秒；每次仍检查任务授权，只重试只读状态查询，不重放重启、升级或配置操作。其他错误及超出等待窗口的故障仍报告失败。已在生产 admin 帐号验证停止后启动，任务显示已完成；首次创建期间连续查询失败的恢复及等待上限由自动化测试覆盖，见[修复验收](codex-initialize-verification.json)。

## 容器与控制边界

沿用每用户一个容器，2026-11-05 起只运行 Codex，原 Hermes 数据仅保留归档。管理端没有 Docker socket；登录、归属、CSRF、用户状态和运行权限检查后，经既有宿主受控接口访问固定 helper，不接受任意命令、镜像、挂载或下载地址。Codex 操作复用平台后台任务、用户级串行锁、鉴权版本及操作审计。

基础用户镜像不预装任何 Agent 二进制。首次点击「初始化 / 在线安装」时，在平台任务提交时固定支持清单的推荐版本，由宿主受控安装器从官方 npm 源下载并校验对应 Codex 原生发行包，安装到 `/runtime/codex/releases/<version>` 后启动；包含 code-mode-host、rg、bubblewrap 等官方资源。安装期间显示后台任务阶段，失败可重新初始化。宿主可复用经过重新校验的发行包缓存。当前实现只支持 Linux x86_64，包选择和校验均固定该架构。App Server 以 UID/GID 10000 启动，监听容器内 Unix socket `/tmp/hm-codex-app.sock`，使用 WebSocket 握手和 initialize RPC 验证启动完成。生命周期管理器另用 `/tmp/hm-codex-control.sock`，均不暴露网络端口。

网页、后端、后台任务执行及宿主安装入口都检查开发者随发布材料交付的 `approved-versions.json`。支持清单包含固定版本、推荐版本及官方发行包 SHA-512；管理员不能通过界面批准任意版本。首次安装和升级拒绝清单外版本，不查询上游 `latest`。既有安装不因清单推荐变化而自动升级；已有任务重试复用原固定版本，旧任务仅保存未解析 `latest` 时失败并要求重新提交。清单损坏时禁止安装和升级，但状态读取保留实际运行状态及清单错误提示。

恢复停止或保留数据的用户环境时，初始化在确认 Codex 已运行后分批同步旧网页标题、归档状态与原生线程关系，每批最多 8 条并重新鉴权，直到迁移完成才允许任务成功；迁移失败、响应无法核验、没有进度或最终授权已撤销时明确失败。新环境的默认 Skills 初始化在会话迁移完成之后。发布时未启动的环境可保持停止，待用户明确初始化时补迁移；不会为迁移重发旧消息或改动会话目录。

容器保留 network=none、只读根文件系统、cap-drop ALL、no-new-privileges 和原有资源限制。当前宿主不能创建嵌套 user namespace，Codex 的 bubblewrap 沙箱无法使用，因此公共默认 `sandbox_mode="danger-full-access"`，隔离由用户容器提供；此设置允许访问同一用户的持久化目录，不增加宿主权限。审批策略为 on-request。模型出口和网页审批已有历史验收；本次原生重构的验证边界见下文，不以历史结果代替本次验收。

## 持久化布局

| 内容 | 容器路径 | 存储方式 |
| --- | --- | --- |
| 用户配置、认证、会话等 Codex 状态 | `/runtime/home/.codex` | `CODEX_HOME` 固定该目录，随用户专属 `/runtime` 持久化 |
| 聊天与项目文件 | 新聊天 `/runtime/workspaces/default`，新项目 `/runtime/workspaces/projects/<UUID>`；旧路径保留 | 同一用户的持久化挂载，详见 [工作区与项目](workspaces-and-projects.md) |
| 升级发行包和当前版本指针 | `/runtime/codex/releases/<version>`、`/runtime/codex/current` | 保留旧版本，容器重建后继续选用升级版本 |
| 操作完成/待核对标记 | `/runtime/codex/operations` | 避免相同操作重启两次；中断未确认时不自动重复执行 |
| 公共基础配置 | `/etc/codex` | 宿主项目 `project/codex/` 只读 bind mount |

用户的 `.codex` 不是公共目录，不复制主控开发账户的登录信息。用户运行数据沿用独立 ext4、UUID 目录、归属核验和保留数据重建流程；重建或升级不能清空用户 home。备份必须同时覆盖用户 `/runtime`、公共目录、宿主配置和数据库，运行数据应在停止或应用一致状态下备份。

## 公共配置的实际语义

`project/codex/config.toml` 直接由 Codex 作为系统配置读取。用户 `~/.codex/config.toml` 的优先级更高，公共目录是基础默认配置，不是强制策略；不要在公共目录放 API key、auth.json 或用户凭据。

2026-11-16：管理员全局指引已移至管理端，与用户个人指引分离。`/etc/codex/AGENTS.md` 仅保留不含全局正文的公开入口说明。首次初始化建立的 `~/.codex/AGENTS.md -> /etc/codex/AGENTS.md` 继续兼容，个人设置接口将该引用视为空补充；已有个人文件不覆盖。`AGENTS.override.md` 和项目规则只影响用户侧指引，不能删除平台模型出口独立注入的全局指引。

公共目录采用整目录挂载。修改宿主公共文件后，已有 App Server 通过网页「重启 Codex」重新加载。此操作重启该用户的 Codex 服务。原生二进制和内部启动器仍是 App Server 的依赖；本次实现只移除平台曾提供的用户 CLI 符号链接，不删除发行包或用户自建文件。不支持用户直接通过 CLI 聊天是产品支持范围，不能把隐藏启动器当作阻止手工进程的安全边界。

## Web 与 API

### 个性化设置

2026-11-16：按用户澄清，分为管理员全局指引与用户个人补充，两者合并生效。

- 管理员在「设置 → 全局 AGENTS.md」维护全站规则。`GET/PUT /api/admin/global-agents` 仅管理员可访问，写入沿用同源、会话、CSRF 与版本冲突检查；普通用户无此 tab，也不能读取或修改该接口。正文私有保存于管理容器持久化的 `/home/lion/.config/happynewmah/global-agents.md`（0600），不挂入用户容器；未定制时使用仅管理端可访问的 `backend/default-global-agents.md`，保留原公共指引作为初始内容。备份应覆盖该私有文件；后续部署不覆盖管理员已保存值。
- 用户在「Codex 运行环境 → 个性化设置」仅编辑本人的 `/runtime/home/.codex/AGENTS.md`。首次保存原子替换旧公共链接；本人且具有 `editProfile` 权限时可保存，管理员跨用户只读。个人内容留空仍应用全局规则；`AGENTS.override.md` 可影响个人补充的加载，不影响平台全局规则。保存个人补充后请新建会话。
- 管理端在每次实际模型出口请求中读取最新全局规则，并注入唯一的系统消息。客户端原 `instructions` 作为 developer 消息保留，客户端输入中的 system 角色降为 developer，个人及项目指引可补充但不能替换此系统消息；全局文件异常时拒绝模型转发，不静默跳过。全局更新对后续请求生效，无需重启 Codex；已发出的请求不变。
- 全局正文不写入客户端请求或用户容器，避免使用可能由 `response.created` 回显的 Responses `instructions` 字段；服务端固定 `store=false`，拒绝可附带竞争系统消息的上游 `prompt` 模板。模型回复仍可能复述上下文。用户已确认保护平台页面、接口与容器，保留自选模型；自建模型服务仍能看到收到的指令，不承诺对模型厂商或用户控制的厂商保密，也不以提示词代替代码权限控制。

管理员全局正文最多 32 KiB；用户个人补充最多 8 KiB（8192 字节），按 UTF-8 编码后的字节数校验。已有超过 8 KiB 的个人文件（原上限 32 KiB）仍可读取并缩减，超限禁止保存，不自动截断。两类编辑均支持保存结果、未保存草稿及重新读取前保留草稿；失败不清空草稿、不自动重发。个人接口为 `GET/PUT /api/codex/{owner UUID}/personalization`，PUT 提交 `content` 和 `expectedRevision`。冲突返回 409、超限 413，不接受自定义路径。用户 helper 固定以 UID/GID 10000 运行，拒绝非预期链接和特殊文件；审计仅记录版本，不记两类正文。无需数据库迁移或用户容器重建。后续完整原生发布继续同步 `codex_personalization_contract.py`。

实现与实际验证见 [个性化设置验收](codex-personalization-verification.md)。

### 服务与模型

- `GET /api/codex/{owner UUID}/status`：实际容器、进程、CLI 版本和路径状态，不返回认证信息或配置正文。
- `POST /api/codex/{owner UUID}/initialize`：按需创建或启动容器，检查/启动 Codex，并完成原生会话兼容迁移；不新建平台 Hermes Profile，不消耗子 Profile 名额。
- `POST /api/codex/{owner UUID}/restart`：后台任务单独重启 Codex；会中断该用户的 Codex 任务。
- `POST /api/codex/{owner UUID}/upgrade`：仅接受已发布支持版本；兼容 `{"version":"latest"}` 时只表示平台推荐版本，并在提交任务时固定具体版本。页面只展示支持清单，确认后排队下载、安装和重启；有更新的推荐版本时才提示升级。
- `POST /api/codex/{owner UUID}/configure`：提交 `expectedRevision`、`providerId`，从所属用户已启用且有模型的厂商中选择，后台保存并重启 Codex。页面同时提交 `model` 作为已保存的默认模型；兼容请求未传 `model` 时，厂商目录首个模型固定到本次任务。聊天页默认选中已保存模型，也可按消息临时选择该厂商下的其他模型。需要运行、配置和模型调用权限；版本冲突必须刷新重试。

写接口要求同源、CSRF 和 Idempotency-Key。普通用户仅操作本人，管理员可选择目标用户；停用用户不可启动，所属用户组的 startProfile 权限暂作为助手运行开关，不套用子 Profile 数量限制。之后可独立设计 Codex 组策略。

升级仅访问 npm 官方 `@openai/codex` Linux x64 原生发行包，拒绝自定义 URL 和重定向，同时核对支持清单与 npm 元数据的 SHA-512、包成员路径及大小，版本验证完成后原子切换用户版本指针。下载失败不切换版本；新版本启动失败时恢复旧指针并尝试启动原版本。旧发行包保留；回退目标仍须在支持清单中并与现有原生数据兼容，不能任选历史正式版本。下载缓存和固定操作计划在宿主 `/var/cache/happynewmah-codex`，可信 root 代码安装于 `/usr/local/lib/happynewmah-runtime`，不会从项目目录直接以 root 加载执行。操作不成功时在任务页保留失败原因，核对实际状态再提交新任务。

旧用户容器已保留数据替换为 Codex-only 镜像；新用户初始化时只分配 Codex 容器，不调用 Hermes 或创建原生 default。宿主注册表中的旧 Profile 字段仅为兼容历史元数据，不代表当前原生服务。Codex 页面状态与「已认证」「可调用模型」严格分开。

## 构建、发布和恢复

规范构建入口为 `deployment/codex/Dockerfile`，最终阶段使用 Python 3.11 slim，包含运行管理、模型桥接、websockets 依赖以及固定来源的 Node.js 22/npm，不复制任何 Agent 二进制。解释器为 `/usr/local/bin/python`，入口只启动 `runtime_codex.py`，未安装时健康检查核对管理组件可用，安装后核对 Codex 进程；不安装或启动 Hermes。管理镜像同样不包含 Hermes，Node 构建来源独立。

原生会话发布入口为 `scripts/release-native-chat-host.py`，冻结已验证源码、前端与镜像，覆盖 ready/retained 用户注册，备份平台库、停止后的用户运行数据、独立用户数据库与宿主模块后保留数据重建；原先停止的环境保持停止，并在后续初始化时迁移。完成原生迁移后，恢复材料必须理解新元数据，旧镜像不能重新暴露墓碑或覆盖新增会话。`scripts/release-hermes-retirement-host.py` 是此前 Codex-only 发布入口，当前补有原生元数据兼容保护；不能直接将旧版本配套恢复当作可用回退。应用代码和前端产物须配套，备份含私密数据，仅保存在 root 私有发布目录。

发布前 190 项整合测试、check 与 Vite 构建通过，两版发行包缓存 SHA-512 与支持清单一致。两版真实官方 Codex App Server 在 `network=none`、UID 10000、只读包和临时 `/runtime` 中，使用本地回环 Responses 替身完成线程、空线程重启、迁移、续聊、命令审批与停止验证；该隔离结果不等于真实厂商调用。生产 Chrome 1440／390px 已完成 0.164.0 真实厂商两轮续聊与刷新、旧 UUID／原生 ID 同历史、空线程改名／归档／恢复、跨用户只读及版本确认取消且未升级检查。协议目录健康且无告警，临时登录已退出并撤销。0.166.0 真实厂商调用、真实二进制 fileChange 审批未验，电脑工具与独立生图本轮未重验；完整证据见 [原生会话验收](codex-native-chat-verification.md)。

旧 `release-codex-runtime-host.py`、模型及聊天增量发布脚本仅为 Hermes/Codex 并存阶段的历史入口，不能直接用于新架构。已初始化用户重建时复用持久化版本；旧镜像内置的版本在迁移时由受控安装器安装同版本到用户目录，不更换用户版本。新用户首次初始化在线安装，后续初始化只启动已有版本。当前部署见 [原生会话验收](codex-native-chat-verification.md)，历史下线过程见 [下线记录](hermes-retirement.md)。

本次实际部署、浏览器及未验证范围见 [原生会话验收](codex-native-chat-verification.md)；首次运行环境发布的历史证据见 [验收记录](codex-runtime-verification.json)。

## API 模型接入

2026-11-05：已增加独立「Codex 聊天」入口，多会话、历史和流式任务直接接 App Server。使用方法、审批语义、备份和真实验证范围见 [网页聊天](codex-chat.md)。

在「Codex 运行环境 → API 模型接入」选择「大模型管理」中已经保存且启用的厂商，设置默认大模型，点击「保存厂商与默认模型」确认。随后在聊天输入区选择该厂商下的大模型，每轮可以更换，无需重启。无需重复填写地址或密钥，也不要求开启个人模型队列。平台按消息调用所选模型，不隐式切换其他厂商或模型；选择目录中的 `auto` 仍是固定调用上游 `auto` 模型，其内部行为由厂商决定。

链路为 Codex Responses API → 容器回环桥接（18889）→ 用户专属 Unix 模型出口 → 平台模型路由 → 原厂商 HTTPS 地址。容器保持 `network=none`。厂商 API Key 仍在平台加密存储；容器只保存用户专属代理令牌。每次调用重新检查账户、模型权限、厂商开关、模型目录与归属，停用或删除后不退回旧模型。

`/runtime/codex/model.json`（0600）持久保存平台模型覆盖与代理令牌，升级/重建不清空；CLI 启动器用受控 `-c` 参数及环境变量应用配置，不改写 `.codex/config.toml` 或 `auth.json`。保存使用预期版本，重启失败恢复旧覆盖；同一操作重复到达不会重复重启。公共配置仍从 `/etc/codex` 读取。

Codex 使用 `wire_api="responses"`；获取模型目录或聊天接口成功不代表兼容。代理支持 Codex 的 function、custom 和 namespace 本地工具定义，递归拒绝远端 web/MCP/computer 工具。已禁用模型出口自动重试与 Web 搜索；网页支持基础命令和文件审批，实际能力及本次重构的待验范围见 [网页聊天](codex-chat.md)，不能把 API 文本验证当作完整工具或聊天验收。

历史并存阶段的发布入口曾为 `scripts/release-codex-models-host.py`，备份数据库后应用 011 迁移，停止后的用户数据再归档，保留数据重建并恢复原 Gateway 状态；备份与回滚材料包含原宿主 Codex 模块、模型路由模块和共享配置。模型代理服务重启会触发当前依赖它的 Docker 重启，需核对管理服务、数据库、用户容器及渠道出口状态。API 接入的实际结果见 [模型验收记录](codex-models-verification.json)。

官方依据：[基础配置](https://developers.openai.com/codex/config-basic/)、[AGENTS.md](https://developers.openai.com/codex/guides/agents-md/)、[App Server](https://developers.openai.com/codex/app-server/)。

### 0.170.0 候选版本（2026-11-19，尚未开放升级）

- 官方 npm `latest` 为 `0.170.0`。候选白名单 `deployment/codex/releases/0.170.0.json` 固定 Linux x64 包 SHA-512，保留 0.164.0／0.166.0。正式后端与宿主仍使用各自的 `approved-versions.json`；不能先改推荐版本再更新运行镜像。
- 已从校验通过的官方二进制生成 126 项协议基线。候选镜像 `local/happynewmah-codex-runtime:protocol-0.170.0`（`sha256:800678f4f375dfa73ac1402380df82c0f25d36de3720173ccdf0a956a5930122`）只在现有线上镜像中新增该基线。版本、协议和运行环境相关测试 80 项通过（28.80 秒）；真实 App Server 在断网容器配合本地 Responses 替身通过续聊、审批、中断及并发验证。另用候选镜像的真实安装器依次安装 0.166.0 → 0.170.0，核实服务健康并成功加载新版基线。未调用生产模型或重放用户聊天。
- 待维护窗口：保留各用户原有 `/runtime` 挂载，先为存量容器和新建环境切换配套镜像，再同步宿主和后端白名单；切换前核对活跃任务，不以空闲聊天推断容器内无其他进程。未重建生产容器，未强制升级用户 CLI，生产升级尚未验收。
