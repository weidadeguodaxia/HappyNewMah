# 电脑客户端开发计划

2026-11-08 macOS 增量：已新增 Apple Silicon（M1 及以上、macOS 13+）arm64 首版源码与 `.app` ZIP，共用现有设备协议；实现与实际验证边界见 [macOS 客户端](device-macos.md)。历史 Windows 阶段不代表 macOS 已完成真机验收。

2026-11-07 增量：0.4.0 独立本机网络授权、服务端 HTTP/HTTPS 代理及 Web 出口设置已部署，真实 Go TLS/WSS 与禁网容器代理链路通过；Windows 网络共享真机待验，详见 [扩展与网络](extensions-and-network.md)。下方阶段和历史证据保持原范围。

类型：现有多用户 AI 工作空间的设备功能，沿用全站蓝色管理界面。

2026-11-07 用户批准制定计划后安排子 Agent 开发。移动直连网络基础已部署；本计划从真实设备绑定开始，不重复开发已验通的 DDNS、TLS 和端口映射。

## 交付目标

Windows 用户运行轻量客户端，在 Web 的“我的电脑”生成短期绑定码并在客户端填写。客户端只显示绑定/连接状态、允许操作开关、敏感操作本地授权及解除绑定；不显示线路。用户在现有 Web 助手中要求操作已绑定电脑，可执行命令、操作专用浏览器和基本桌面、通过直连 HTTPS 分块传输文件。先移动，macOS 仅预留适配接口。

首版保守授权：固定只读工具在开关开启后执行；任意 Shell、文件修改/传出、浏览器与桌面交互等无法可靠判断业务后果的动作必须本地授权。授权只对应本次具体任务与参数，不把模型的敏感等级声明当成权限。客户端不提权，不支持绕过锁屏/UAC 安全桌面。

## 分工与顺序

| 阶段 | 负责人 | 内容与完成条件 |
| --- | --- | --- |
| P0 协议与计划 | 主 Agent | 冻结下列 v1 协议，划分写入边界；保留开发、部署、真实 Windows 验收的独立状态 |
| P1 设备服务 | 子 Agent A | PostgreSQL 设备/绑定/任务；本人鉴权与 CSRF；WSS 心跳、撤销、任务串行、停止、重连结果核对；真实协议回归 |
| P2 Windows 客户端 | 子 Agent B | 可交叉编译的轻量 Windows 程序、原生简单界面与授权、凭据保护、执行器、持久去重、心跳重连及文件客户端；生成可下载 EXE 和校验值 |
| P3 文件服务 | 子 Agent C | 设备/所有者授权的分块上传、查询续传、下载 Range、完成校验、限额/临时文件清理；大文件不进入 WSS 或内存整体缓冲 |
| P4 Web 与助手 | 主 Agent | “我的电脑”绑定/列表/撤销/任务进度及下载；本人 Agent 工具桥接和说明；沿用用户容器禁网及现有权限 |
| P5 联调与发布 | 主 Agent 统筹 | 必要测试、前端构建、数据库备份和兼容迁移、现有运维入口发布、实际外网与生产 Chrome 桌面/手机验收 |
| P6 真实 Windows 验收 | 真实 Windows 设备 | 安装运行、DPAPI、弹窗/开关、Edge、截图/输入、真实文件、锁屏/断线；没有 Windows 执行环境时明确列为待验收，不用 Linux 测试代替 |

不要求各阶段单独等待用户批准。各子 Agent 不自行部署或修改不属于自己的源码；主 Agent 完成跨模块联调和统一发布。

## v1 协议约定

唯一设备基址：`https://c.device.hnm.151051.xyz:23989`，WSS 同域同端口，默认 TLS 验证不得关闭。Web 登录仍经原主站。客户端不持有平台登录密码、模型密钥或 Cloudflare token。

### 绑定与控制面

- Web 本人接口前缀 `/api/devices`，所有写入沿用登录、同源和 CSRF；管理员也不能操作他人电脑。
- `GET /api/devices` → `{devices:[...]}`；设备含 `id,name,platform,clientVersion,online,enabled,lastSeenAt,revokedAt`。
- `POST /api/devices/pairings`，正文 `{}` → `{code,expiresAt,endpoint}`；绑定码只展示本次，数据库仅保存摘要，10 分钟有效、一次使用。
- 客户端 `POST /device/pair`，正文 `{code,name,platform:"windows",clientVersion}` → `{deviceId,token,owner:{displayName},endpoint}`。设备 token 只发一次，服务器仅保存摘要；客户端以 Windows DPAPI 保护。
- `DELETE /api/devices/{deviceId}` 撤销本人设备，后续握手/心跳/文件请求失效，取消尚未执行任务。
- `POST /api/devices/{deviceId}/tasks`，正文 `{requestId,action,params}`；UUID 幂等，参数变化不复用原编号。离线、开关关闭、设备忙或有结果未知任务时拒绝新操作。
- `GET /api/devices/{deviceId}/tasks` → `{tasks:[...]}`；`POST /api/devices/{deviceId}/tasks/{taskId}/cancel` 请求停止，不能把请求停止直接当成停止成功。

### WebSocket

客户端以 `Authorization: Bearer <device token>` 连接 `/device/connect`；不把 token 放在 URL。v1 消息是 JSON，控制帧有大小上限，单设备只保留一个有效连接。

- 客户端首帧 `{type:"hello",protocol:1,name,platform,clientVersion,enabled,running:[taskId...]}`。
- 服务端 `{type:"welcome",deviceId,heartbeatSeconds:20}`。
- 每 20 秒 `{type:"heartbeat",enabled,running:[...]}`，服务端 `{type:"heartbeat_ack"}`；失联后暂停后续交互步骤，退避重连并重新解析域名。
- 服务端下发 `{type:"command",taskId,action,params,expiresAt}`；客户端先持久记录编号与参数摘要，确认未执行后才运行，重复编号仅回传状态。禁止重连后自动重放任务。
- 客户端回传 `{type:"task",taskId,state,result?,error?}`；状态为 `received,awaiting_approval,running,succeeded,failed,cancelled,denied,interrupted`。`result` 是有界 JSON；截图通过文件接口，WSS 不携带图片 Base64 或整文件。
- 服务端 `{type:"cancel",taskId}`。客户端关闭开关也应取消待授权与可中止执行，并报告真实状态。
- 断线/服务重启时未确认结果保守标记 `unknown`，客户端通过持久状态回传核对；不能自动当成失败并再次执行。

### 工具动作

| action | params | 首版授权 |
| --- | --- | --- |
| `system.info` | `{}` | 开关开启即可 |
| `fs.list` | `{path}` | 开关开启即可，拒绝凭据目录/特殊设备 |
| `fs.read` | `{path,maxBytes?}` | 有界普通文本；敏感位置要求授权 |
| `shell.exec` | `{command,cwd?,timeoutSeconds?}` | 本地明确授权，超时与输出有界 |
| `fs.write` | `{path,content}` | 本地明确授权 |
| `browser.open` | `{url}` | 本地授权，仅 HTTP/HTTPS，专用 Edge 用户目录 |
| `browser.snapshot` | `{}` | 开关开启即可，返回有界页面结构 |
| `browser.click` | `{selector}` | 本地明确授权 |
| `browser.type` | `{selector,text}` | 本地明确授权 |
| `desktop.screenshot` | `{}` | 开关开启即可，截图经文件接口返回 |
| `desktop.click` | `{x,y}` | 本地明确授权 |
| `desktop.type` | `{text}` | 本地明确授权 |
| `desktop.key` | `{keys:[...]}` | 本地明确授权 |
| `files.upload` | `{path,transferId}` | 本地明确授权：本机文件上传服务器 |
| `files.download` | `{path,transferId}` | 本地明确授权：服务器文件保存本机 |

助手入口复用已验证的本人 Unix socket 桥接架构；仅设备列表、任务创建/状态/取消和受控文件操作，不允许调用者指定 owner、目标 IP、平台路径或任意内部 RPC。大结果或截图的模型可见路径需单独验收，不能把能上传截图当成模型已看到截图。

### 文件面

- 文件接口由 `/files` 前缀承载，在独立 TLS 入口访问；设备用 Bearer token，Web 使用短期、限定文件和操作的票据（不复用跨域登录 Cookie）。具体路由和内部 Python 服务契约由子 Agent C 尽早补充，本节作为唯一协调入口。
- 传输记录含 UUID、owner/device、方向、总大小、预期 SHA-256、当前 offset、状态与过期时间；客户端发起上传/下载连接。
- 建议分块 4 MiB，按服务端确认 offset 续传；重复块须校验，禁止任意 offset 覆盖或跨用户文件访问。下载支持单一 Range，完成后校验大小及 SHA-256。
- 明确单文件和用户总暂存限额，查询实际磁盘空间；未完成文件不作为可下载成品。生产临时存储使用现有 home 挂载：容器内 `/home/lion/.local/share/happynewmah/device-files`，对应宿主 `/opt/HappyNewMah/.lion-home/.local/share/happynewmah/device-files`，不写平台数据库或根分区。
- 文件路径只由服务端 UUID 生成，拒绝符号链接与路径穿越；凭据不进入文件元数据或普通日志。

## 发布与验收约束

新增平台迁移前备份平台 PostgreSQL，保留旧后端/前端静态资源、入口配置及新服务停止方式。不覆盖用户数据、不重建用户容器；优先增加只读工具文件与专属 socket 挂载目录内容。Web 构建与必要回归通过后直接发布，再用生产 Chrome 验证桌面和手机、绑定码/撤销/权限、任务状态、网络请求及控制台。

使用真实协议连接器在隔离账户验证服务端，不把该连接器冒充 Windows 客户端；真实 Windows 不可用时照实保留 P6 未完成。Windows 包未签名时如实说明签名状态，不指导绕过证书校验或系统防护。

## 当前状态

- [x] P0：用户需求与 v1 协议已记录。
- [x] P1—P4：设备/文件服务、Windows 客户端源码与 EXE、Web 和本人助手桥已完成；执行器跨编译不等于真机通过。
- [x] P5：备份平台库并应用 013/014、发布管理服务/独立 Nginx/broker，保留现有用户容器；后端/前端/协议与真实用户桥验证见 [实际验收](device-client.md)。
- [ ] P6：Windows 10 amd64 已验证窗口、独立目录绑定/DPAPI 保留、system.info、手动/远程更新与失败回退；交互桌面敏感授权、Edge/桌面、弱网/大文件、arm64 真机仍待验。EXE 无 Authenticode 签名；macOS 首版已实现，真机验收待完成。
- [x] 更新增量：0.2.2 新版提示、手动更新、独立默认关闭的自动更新授权及 Web 指令、Ed25519/哈希校验、启动失败回退；Web 显示名修改与重连保留，已发布且经过真实 Windows 与生产 Chrome 验证。见 [更新与验收](device-updates.md)。

## 一分钟授权与完全控制增量（2026-11-07）

- [x] 共享一分钟授权截止、本机迟到保护、服务端补偿取消、CLI 默认等待和聊天提示。
- [x] 独立本机完全控制开关、普通操作免逐次授权、保守风险规则与只读状态协商，旧版兼容。
- [x] 后端/CLI、Go race/vet/构建与 React 测试通过；生产 Web/协议模拟验证完成。
- [x] 0.3.1 Windows 10 独立目录/Session 0：免授权写入/命令、脚本确认、删除60秒取消且文件保留、主开关/重启复位及绑定保留通过。
- [ ] 完整真实模型到交互桌面的端到端验收；详见 [控制规则和实际验证](device-control.md)，不以规则宣称通用恶意行为识别。


## 2026-11-07 线路增量

客户端 0.5.0 增加自动优选和固定线路，现有任务去重/重连核对保持。双域名 DNS、证书及仅设备端口的联通回程已部署；用户应用路由器映射后，韩国公网与 Chrome 双线 HTTPS/WSS 以及固定联通任务/文件均已复验通过。详细结果见 [客户端线路验收](device-client.md)。
