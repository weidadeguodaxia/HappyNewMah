# 飞书接入向导

> 2026-11-05 当前产品已移除 Hermes 服务、Profile、旧聊天/飞书/共享记忆及个人模型队列。以下旧 Hermes 阶段规则和验收仅作历史追溯，以[当前需求](product-requirements.md)及[下线记录](hermes-retirement.md)为准；模型厂商、账户、权限与 Codex 能力继续保留。

> 2026-11-04 更新：已发布“开始配置”后台任务和受控飞书出口。用户确认配置后，任务会写入目标 Profile、重启其 Gateway，并等待飞书 WebSocket 握手；只有握手成功才报告接入成功。研究助手已于 2026-11-04 14:35（北京时间）应用配置、重启并建立飞书长连接；真实飞书消息收发尚未验收。以下 2026-11-01 的交付记录保留历史语境。

日期：2026-11-01。正式 React / FastAPI 已实现飞书四步向导及受保护的真实数据库保存。当前交付范围是**平台保存的待应用配置**；尚未将配置写入 Hermes、开放飞书网络或建立外部连接。用户确认“开发完成后部署”后，正式库已应用 004，专用凭据密钥已初始化，主控已重启。真实局域网页面的加密保存、保留密钥、移除及手机布局验收通过；测试配置已清理，default Gateway 保持运行。见 [正式发布验收](feishu-wizard-release-verification.json)。

## 用户流程

从已正式创建的 Profile 卡片上的“飞书接入向导”按钮进入；详情也提供“配置飞书”。使用所属组 bindChannels 权限；管理员按现有规则代管理，账户停用或 Profile 未就绪时拒绝新操作。

1. **准备应用**：企业自建应用、机器人能力、消息权限、长连接事件、应用发布与可用范围说明。内置飞书开放平台及 Hermes 官方说明入口。
2. **凭据授权**：填写 App ID / App Secret；编辑已有配置可保留 Secret。更换 App ID 必须提供新 Secret。首版固定国内飞书、企业自建应用、WebSocket，不提供扫码创建或国际版配置。
3. **访问范围**：私聊可选所有可访问机器人的用户，或指定 1—50 个不重复、ou_ 开头的用户 Open ID；群聊可独立选择所有用户 @机器人、仅名单用户 @机器人或禁用。选择所有私聊用户时默认将群聊设为开放；名单模式且名单为空时群聊消息会被拒绝。保存配置实际应用后是否启用的意向。访问控制会在开始配置时写入原生 Profile。群聊还受 Gateway 用户授权约束，选择开放群聊并不绕过指定用户名单。
4. **核对保存**：明确目标 Profile、App ID、允许用户、连接方式、启用意向和密钥保留/替换动作；不显示 Secret。最终确认才写库。上一步保留本次输入；关闭或取消不保存，重新打开不恢复未保存密钥。

保存后显示配置与连接状态，可点击“开始配置”。任务显示等待、停止、应用、重启和连接阶段；关闭页面后任务继续，重新打开可查看进度。已应用的绑定暂不支持更换 App ID、停用或移除，以免遗留运行中的原生渠道；可修改其他设置后重新应用。

“检查接入条件”核对平台配置、凭据可解密状态和最近的运行环境观测；原生接口、网络及飞书连接在开始配置时核对。检查本身不向飞书发请求，也不验证 App Secret 的真实性。**配置已保存、Gateway 已启动、飞书已连接是不同状态。**

## API

业务接口保持会话、同源及 CSRF 校验。读写都实施资源归属和实时权限检查。

| 方法与路径 | 请求与行为 |
| --- | --- |
| GET `/api/profiles/:id/channels/feishu` | 返回 binding（或 null）、版本、凭据存储就绪状态、固定连接方式和 Gateway 最后观测；只返回 secretConfigured，不返回密钥或密文 |
| POST `/api/profiles/:id/channels/feishu` | UUID Idempotency-Key；`{expectedVersion,appId,secretAction,appSecret?,allowedUsers,groupPolicy,enabled}`；secretAction 为 keep 或 replace；keep 时不提交 appSecret |
| DELETE `/api/profiles/:id/channels/feishu` | UUID Idempotency-Key；`{expectedVersion}`；移除尚未应用的配置并清空密文及允许用户 |
| POST `/api/profiles/:id/channels/feishu/apply` | UUID Idempotency-Key；`{expectedVersion}`；排队执行应用、重启和长连接验证，查询向导状态可获取任务进度 |
| POST `/api/profiles/:id/channels/feishu/prerequisites` | `{}`；只检查接入条件，返回 connectionAttempted:false，不产生真实连接 |

API 中 `allowedUsers=[]` 表示选择所有可访问机器人的用户；非空表示指定名单，不能使用通配符。`groupPolicy` 为 `open`、`allowlist` 或 `disabled`，省略时兼容旧客户端默认 `allowlist`。当前运行镜像的 Hermes 中，空名单本身是私聊配对模式，开放所有私聊用户还必须设置 `FEISHU_ALLOW_ALL_USERS=true`；本功能针对全员设置该值，名单模式设置为 false，并分别写入 `FEISHU_ALLOWED_USERS` 和 `FEISHU_GROUP_POLICY`。Gateway 的用户鉴权仍会约束群聊开放策略。飞书应用可用范围仍由飞书平台控制。

版本从 0 开始；已移除记录保留递增版本，防止过期页面重建覆盖。相同幂等键及请求返回重放结果；参数变化冲突。并发保存只有匹配当前版本的请求成功。一个飞书应用只允许一个未移除的平台绑定，避免多个 Profile 争抢同一机器人。平台策略锁把保存与权限、账户、Profile 生命周期变更排序；同用户有运行任务时先等待完成。

原生子 Profile 删除只有在确认成功后才清空该 Profile 的平台凭据与绑定；删除失败继续保留。此清理不影响其他 Profile。

## 凭据与迁移

004 创建 channel_bindings、channel_binding_requests，以及 Profile/owner 的复合归属约束。数据库只保存加密密文；操作请求保存的是带密钥的请求指纹，不保存明文 Secret。API、审计和 UI 摘要不回显 Secret 或密文。前端只在当前组件内存保留输入，不写 localStorage/sessionStorage。

凭据采用 cryptography Fernet；密文内包含 ownerId、profileId、provider 绑定信息，解密时重新核对，防止把密文复制到其他用户/Profile。密钥文件必须为服务账户所有、0600 的普通文件，不接受符号链接；缺失或不可读时保存失败，不回退为明文。

**密钥须与数据库分开安全保管并一起纳入恢复计划。** 数据库备份中可能保留旧密文；删除记录不是备份数据擦除。丢失密钥后需重新提供 Secret，不能从数据库恢复原明文。更换密钥不能直接覆盖文件，须另行实现受控轮换流程。

部署步骤（本次已执行，后续新环境按同一顺序）：

```bash
# 在服务账户环境中，先安装锁定依赖。
.venv/bin/python -m pip install -r requirements.txt

# HM_CHANNEL_KEY_FILE 指向项目外的受保护位置。
# 只初始化一次；已有文件绝不覆盖，也不输出密钥。
HM_CHANNEL_KEY_FILE=/home/lion/.config/happynewmah/channel-credentials.key \
  .venv/bin/python -m backend.cli channel-key

# 先备份业务库，再通过既有运维入口应用 004。
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env \
  .venv/bin/python -m backend.cli migrate
npm run build
managerctl check
managerctl restart
```

默认密钥位置即上述路径，也可通过服务环境指定；不要把真实密钥写入 .env.example 或源码。新代码就绪检查要求 004，不能缺迁移直接重启。页面按新后端 session 中的 feishuWizardEnabled 声明显示入口；旧后端未声明时保持禁用，避免混合发布时发送未支持的接口请求。

## 验证

```bash
npm run build
npm run check
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python -m pytest -q
node --env-file=/home/lion/.config/happynewmah/postgresql.env --test test/*.test.mjs
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python scripts/verify-react-ui.py
```

测试使用随机 PostgreSQL schema，结束清理；浏览器使用测试账户及虚构 Secret。覆盖加密/归属、错误密钥、版本与幂等、App ID 冲突、跨用户及实时权限、CSRF、取消/重开、凭据保留、移除、Profile 删除失败/成功，以及 390px 布局和 JS 错误。截图在 docs/ui-feishu-wizard，结果见 [验收记录](feishu-wizard-verification.json)。

## 本次发布记录

- 发布目录：宿主 `/root/happynewmah-releases/feishu-wizard-20261101T012145Z`；保留迁移前数据库可读归档、应用源码快照及用户运行环境前后观测。
- 凭据主密钥使用服务账户所有、0600 的独立文件，并在宿主 `/root/happynewmah-channel-key-backups/` 下单独备份，不并入数据库或应用源码归档。
- 主控暂停后完成备份和 004 迁移，启动检查通过，再启动新版本；用户运行容器未重建、Gateway 未启停，容器 ID、镜像、network=none 及 default running 状态均保持。
- 通过临时、带审计且结束即撤销的验收会话，在正式网页保存虚构配置，核验数据库加密与 API 脱敏、重新打开保留密钥、移除并清空测试凭据。没有使用真实飞书凭据或发起外部连接。
- 访问地址仍为 `http://10.88.2.8:4174`，刷新后从 Profile 卡片的飞书按钮进入。当前无遗留有效测试绑定。

[开发验收记录](feishu-wizard-verification.json) 保留发布前的状态；当前部署事实以正式发布验收为准。项目 [AGENTS.md](../AGENTS.md) 已记录开发验证后主动部署的长期约定。

## 后续真实接入

1. 在用户运行容器中实现固定飞书配置读写及连接观测接口，保留模型、其他渠道和未编辑凭据；操作继续受停止、版本与后台授权约束。
2. 提供飞书所需的受控网络出口，同时验证跨用户、主控及宿主访问边界；不能直接取消现有隔离。
3. 在原生适配中落实应用凭据、访问名单、启停、解绑和重复消息处理，核对重启恢复及允许用户的授权语义。
4. 使用真实飞书应用验证权限、事件订阅、发布、实际收发、未授权用户拒绝和连接恢复，再开放“连接测试”及“已连接”状态。

官方依据：Hermes [飞书](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/feishu)；凭据加密使用 [Fernet](https://cryptography.io/en/latest/fernet/)。已只读核对当前运行镜像的 gateway/config_env.py：支持 FEISHU_APP_ID / FEISHU_APP_SECRET、国内 domain、websocket mode；本轮没有写入这些原生配置。

## 2026-11-04 访问范围更新

按 Hermes 官方文档增加所有私聊用户及独立群聊策略，原有名单默认保留 `allowlist`；迁移 007 已应用。隔离数据库飞书回归 28 项通过，新增浏览器测试覆盖全员保存、重读及 390px 布局。生产主控已发布，Chrome 在生产地址验证了桌面和手机向导、全员选择和核对页，读取 API 返回 200；健康接口 200、未登录访问受保护接口 401，容器及主控运行中；未在生产中保存虚构凭据。控制台存在 `/favicon.ico` 404。配置仍仅存平台，Hermes 原生应用和飞书外部连接尚未验证。

## 2026-11-04 自动接入发布与验证

- 008 增加任务类型与应用版本、连接验证时间。后台任务使用已有的所有权、绑定权限、启动权限、幂等、版本和逐用户互斥机制；任务不记录明文凭据。应用前失败会尽力恢复原有 Gateway 运行状态；应用后如连接失败，Gateway 保持启动并显示错误供重试。中断任务会继续核对并恢复。已应用配置暂不能直接移除或更换应用。
- 宿主和运行镜像增加固定飞书配置、重启和 WebSocket 握手状态接口。密钥只通过受控 Unix 接口及容器标准输入传输，原生 `.env` 以受限权限保存；其他 Profile 配置不变。Gateway 进程存活不算飞书连接成功。
- 用户容器仍为 `network=none`。仅用户主动发起接入且通过授权后，为该用户建立私有出口套接字；仅允许 `open.feishu.cn` 和 `msg-frontier.feishu.cn` 的 443 端口，拒绝非公网 DNS 地址、TLS SNI 不匹配及其他目标，通信 TLS 不解密。其他飞书域名和媒体下载暂未开放；研究助手已使用真实应用凭据在上述范围内建立长连接；其他域名和媒体能力未验证。
- 部署前生成数据库和停止后的运行数据备份；迁移 008 已应用，新镜像及控制器和受控出口已发布。原有两个 Gateway 运行状态和配置文件摘要恢复一致；主控、数据库及运行容器健康。发布本身没有为任何用户创建飞书出口授权。
- 119 项后端回归通过；飞书接入、出口及安全检查专项 34 项通过。隔离容器中以虚构凭据验证配置写入和 Gateway 启动，未连接时不会报成功；隔离浏览器以运行夹具验证开始、等待和成功提示。生产 Chrome 验证桌面及 390px 手机入口、已保存配置、开始按钮及 API 读取，未对实际绑定执行开始配置。
- 尝试启动研究助手已保存的全员访问配置时，自动审批拒绝该实际操作，原因是会重启该助手并向可访问机器人者开放使用；需要用户明确授权该具体配置。真实飞书凭据、握手及消息收发均尚未验证。

## 2026-11-04 14:35 实际接入验收

用户明确授权重启研究助手并启用已保存的全员访问配置后，通过生产 Chrome 点击“开始配置”。POST 返回 200，任务一次成功；页面显示等待、连接和成功提示。原生接口读回研究助手 `state=running`、`connected=true`，绑定版本 1，平台记录连接验证时间；手机视图无横向溢出。默认助手持续运行，默认配置摘要和研究助手非飞书配置与升级前备份一致。用户容器仍为 `network=none`，受控出口服务和主控健康。先前关于“等待用户授权、未启动”的记录为历史状态，本次授权和验收已解除该阻塞。

验收只确认凭据应用、Hermes 重启及飞书 WebSocket 握手，没有代用户发送消息，也未验证模型回复、权限与应用发布是否覆盖所有目标用户。控制台仅见站点既有 favicon 404，接入 API 和轮询均为 200。

### 2026-11-04 18:55 飞书 hihihi 无回复排查

只读检查研究助手：Gateway 和飞书长连接正常，连接标记持续更新；消息去重表为空，原生 sessions/messages 均为 0，未见该消息进入处理链路。飞书后台当前版本 1.0.2 已发布，已使用长连接并订阅 `im.message.receive_v1`；当日事件日志查询暂无结果。平台原生配置允许所有私聊用户、群策略 open，未发现本地允许名单阻挡。

飞书后台已开通 `im:message`、`im:message:send_as_bot` 和群聊 @ 事件权限，但没有 `im:message.p2p_msg:readonly`（或历史 `im:message.p2p_msg`）。飞书当前“接收消息”官方文档明确要求私聊事件单独具备此权限，通用 `im:message` 不替代它。因此如果用户这次是在单聊发送，缺少单聊事件权限是已确认的配置缺口；如果在群聊发送，还需核对是否 @ 机器人，当前只有群聊 @ 事件范围。未更改飞书权限、发布版本或代用户发消息，尚未验证补权后的实际收发。

参考：https://open.feishu.cn/document/server-docs/im-v1/message/events/receive 。飞书长连接成功仅表示接入在线，不代表具备对应消息事件权限或消息投递已验证。
