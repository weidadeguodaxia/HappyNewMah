# Profile 聊天工具接入

> 2026-11-05 当前产品已移除 Hermes 服务、Profile、旧聊天/飞书/共享记忆及个人模型队列。以下旧 Hermes 阶段规则和验收仅作历史追溯，以[当前需求](product-requirements.md)及[下线记录](hermes-retirement.md)为准；模型厂商、账户、权限与 Codex 能力继续保留。

核对日期：2026-10-26。依据 Hermes 官方在线文档；实际部署还需锁定版本并验证适配器、账号资格及依赖。本文区分官方能力、Web 产品要求和当前 Demo。

## 显示范围

Web 当前只展示国内聊天工具：飞书、钉钉、企业微信、微信、QQ、元宝。企业微信的机器人和自建应用是不同适配器，拆成两个入口，因此页面有 7 张接入卡片。

国外工具从可选目录、Profile 标签和管理员绑定摘要隐藏，飞书只提供国内版配置，不展示 Lark 国际版选项。已有隐藏渠道配置不自动删除或停用；历史调用记录也不删除，国外渠道来源在用量页归为“其他渠道”。隐藏入口不等于底层禁用，若后续要求禁止运行，应作为独立管理策略实现。

## 官方能力与 Web 字段

| 工具 / 适配器 | 文档核实的接入方式 | Web 中应收集或引导的内容 | 官方说明 |
| --- | --- | --- | --- |
| 飞书 `feishu` | 支持扫码创建、手动 WebSocket 或 Webhook | App ID、App Secret、允许用户；国内域固定为飞书。Demo 展示手动长连接 | [飞书](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/feishu) |
| 钉钉 `dingtalk` | Stream 长连接；向导有扫码及手动配置 | Client ID / AppKey、Client Secret / AppSecret、允许用户 | [钉钉](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/dingtalk) |
| 企业微信机器人 `wecom` | AI Bot WebSocket，支持扫码或手动 | Bot ID、Bot Secret、允许用户。与普通群机器人单向 Webhook 区分 | [企业微信机器人](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/wecom) |
| 企业微信自建应用 `wecom_callback` | 接收加密回调，需要公网 HTTPS | Corp ID、Corp Secret、Agent ID、回调 Token、43 位 EncodingAESKey、允许用户；平台提供该 Profile 的回调入口 | [自建应用回调](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/wecom-callback) |
| 微信 `weixin` | iLink 扫码授权后长轮询 | 展示授权二维码并等待手机确认，由服务端保存授权信息；配置允许用户 | [微信](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/weixin) |
| QQ `qqbot` | 官方 QQ Bot API v2，通过 WebSocket 收消息 | App ID、App Secret、允许用户、测试/正式环境 | [QQ](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/qqbot) |
| 元宝 `yuanbao` | WebSocket 机器人，需要机器人创建权限 | APP_ID、APP_SECRET、允许用户；实际接入核实账号权限与有效服务端点 | [元宝](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/yuanbao) |

微信授权得到的是 iLink Bot 身份，普通微信群事件通常不能送达，不能承诺扫码后即可接收普通群聊。企业微信回调模式与机器人模式的消息能力不同，官方当前将回调模式的入站文本列为主要能力。界面应按实际适配器提供能力，不把全部渠道视为同一配置模板。[微信限制](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/weixin)、[企业微信回调限制](https://hermes-agent.nousresearch.com/docs/user-guide/messaging/wecom-callback)

## Web 操作要求

1. Profile 卡片与配置页均提供“聊天工具”入口，点击后选中对应 Profile。
2. 用户可查看绑定、填写对应工具字段和允许使用的外部身份，保存配置。
3. 分开显示配置是否保存、Profile 服务是否运行、渠道是否启用，以及平台连接状态。保存不能直接算连接成功。[Gateway 状态说明](https://hermes-agent.nousresearch.com/docs/user-guide/messaging)
4. 提供启用、停用、连接测试与解绑；解绑前确认，只影响当前 Profile 的目标渠道。
5. 微信提供扫码授权、等待确认、过期刷新和撤销流程；不能把固定或模拟二维码当作有效授权。Demo 仅提供文字步骤与明确标注的模拟授权勾选，不生成伪二维码。
6. 使用所属用户组的“绑定聊天工具”权限；普通用户只管理自己名下的 Profile，管理员可管理全部。保存、启停、测试和解绑都需要服务端复核权限。
7. 渠道消息产生的模型消耗归入所属用户，并受统一 Token / 费用限制；渠道接入不绕过用量控制。

## 正式后端接入计划

- 在 `hermes` 运行权限下定位目标 Profile，写入其原生配置及凭据；不能误写默认 Profile 或其他用户的目录。
- 密钥保存在服务端受限存储，Web 不回传已有明文；区分保留、替换和删除凭据，不将密钥放入 localStorage、操作日志或普通 API 响应。
- 扫码授权会话绑定当前平台用户与 Profile，限制有效期；后端轮询真实授权结果，取消或过期后清理临时信息。
- 回调入口需要独立定位 Profile、签名/加密验证、防重放与幂等路由。公网地址由受信部署配置生成，不能接受任意回调目标。
- 在目标 Profile 受控应用配置，必要时重载或重启对应 Gateway；验证凭据冲突、安装依赖、连接、断线恢复、解绑后的停止效果及跨用户路由。
- UI 采用后端实际状态，展示失败原因及最后检查时间。前端界面或配置校验通过不能代替真实连接测试。
- 首批上线渠道只标记实际验证通过的项目；官方支持并不意味着本项目已完成接入。

## 2026-11-01 正式飞书向导增量（历史记录）

正式 React / FastAPI 已实现四步向导和加密平台保存，可保留/替换凭据、限制用户、检查接入条件并移除待应用配置。当前仍未应用到 Hermes 或连接飞书；004 与凭据密钥已部署，真实网页保存/保留/移除验收通过，用户运行容器及 Gateway 未改变。详见 [飞书向导说明](feishu-wizard.md)，不能用“平台保存成功”替代原生授权或连接验收。

## 2026-11-04 飞书自动接入

飞书向导保存后可开始后台配置：写入目标 Profile、重启对应 Gateway，并在 WebSocket 握手成功后报告接入成功；失败显示错误并可重试。主控和运行扩展已发布，研究助手已于 2026-11-04 经授权应用真实绑定、重启并验证飞书长连接；消息收发、模型回复及其他域名媒体能力仍待验证。安全出口和授权细节见 [飞书向导](feishu-wizard.md)。

## 当前 Demo

已实现七种接入入口、按工具展示字段、填充虚构凭据、Profile 归属、访问名单、保存/更新、启停、模拟测试、确认解绑及国内工具过滤。支持 QQ 的环境选项和微信的模拟授权步骤。

仅持久化非敏感演示配置与布尔状态；Secret、回调 Token、AES Key 不持久化。这里没有真实凭据校验、Hermes 文件写入、授权请求或消息收发。任何“已连接”均明确标为“模拟已连接”。

## Web 绑定操作向导

参考官方 [`hermes gateway setup`](https://hermes-agent.nousresearch.com/docs/user-guide/messaging#quick-setup) 的交互流程：选择平台、配置凭据和访问控制，结束时提示启动或重启 Gateway。Web 以当前 Profile 为固定目标，不要求普通用户操作终端。

| 步骤 | Web 行为 |
| --- | --- |
| 准备 | 展示该平台的账号、应用、权限、事件与发布要求，提供平台入口和官方说明；用户确认准备要求 |
| 凭据授权 | 说明各字段从哪里获取；手动输入或微信扫码授权；Demo 可填虚构配置或勾选模拟授权 |
| 访问范围 | 选择允许所有用户或填写外部用户 ID；飞书还可独立设置群聊策略，选择是否启用渠道 |
| 检查保存 | 核对目标 Profile、平台、接入方式、访问名单、环境和启用状态；敏感凭据不显示在摘要中 |
| 保存后 | 显示配置、服务和连接三个独立状态；可完成退出、按权限启动 Profile、模拟测试，或进入管理绑定 |

只有最后确认才写入演示配置。上一步保留本次输入；取消、关闭或 Escape 不保存草稿，关闭后清理表单中的凭据；刷新不恢复敏感输入。逐步校验必填项和回调 AES Key 长度，错误停留在对应步骤。保存失败的正式后端流程需保留可重试状态，不显示虚假成功。

已有绑定保留快捷管理，同时提供“重新运行向导”。重新运行时允许保留既有凭据；取消不改变已有配置，重新保存后需要再测试。停用渠道不会自动启动，停止的 Profile 需先启动才能测试；启动仍受用户组权限和账户状态限制。

当前飞书、钉钉和企业微信机器人向导演示手动凭证路径，并提示官方的扫码创建能力。微信演示手机确认步骤，不提供可扫描的授权二维码。正式服务需要补充扫码会话、待扫码/待确认/过期/失败状态、刷新重试与取消撤销；根据实际 Gateway 状态受控启动或重启，并执行真实消息往返验证。上述均应在 `hermes` 运行身份、目标 Profile 范围内完成。
