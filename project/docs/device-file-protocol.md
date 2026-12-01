# 设备文件传输 v1

2026-11-07 开发协议。文件字节通过移动直连 HTTPS 传输，不经过 WSS，不整体读入内存，也不写入 PostgreSQL。下述“已测试”是隔离真实 PostgreSQL/ASGI 结果，不代表真实 Windows 或生产发布已验收。

## 助手从已绑定电脑取文件

助手按本次连接是否协商权限协议区分新旧客户端，而不是把「无人值守」一律解释成禁止传输。macOS 0.8.9 未协商新协议、也没有已保存的保护策略时，助手可以为用户明确指定的文件提交 `files.upload`；是否实际传出仍以任务结果和下载校验为准。已保存的保护规则、必须重新握手的设备，以及已同步新协议下的无人值守限制均不因此放宽。

2026-11-26：设备操作指引已更新，已核对 admin 运行容器内的指引与源码一致。9 个相关权限用例通过，覆盖旧版 macOS 上传的任务与传输入口、新协议握手和受限模式；未发起真机传输。

## 地址与认证

基址为 `https://c.device.hnm.151051.xyz:23989`。客户端每个请求使用 `Authorization: Bearer <device token>`，正常校验证书与域名，不接受平台登录 Cookie 作为设备凭据。

Web 通过原主站登录和 CSRF 接口申请短期文件票据，再向直连文件入口发送 `Authorization: Bearer file_...`。上传票据有效 15 分钟，只能访问一个文件的元数据、上传块和完成接口；下载票据有效 60 秒，只能读取单个已完成文件。票据仅摘要入库，不放 URL。每次请求重新校验设备、账户活动状态和 `startProfile` 权限；设备撤销后票据也失效。已开始的长下载不因票据 60 秒到期主动打断，但每传输 4 MiB 重新检查账户和设备撤销。

CORS 只允许 `https://hnm.151051.xyz` 和 `http://10.88.2.8:4174` 两个精确 Web Origin。允许 `GET/HEAD/PUT/POST/OPTIONS`，请求头限 `Authorization/Content-Type/Range`；暴露 `Content-Range/Accept-Ranges/Content-Length/ETag`。没有 `Access-Control-Allow-Credentials`，不支持通配 Origin。

## 元数据

所有成功的元数据、创建、块上传和完成响应结构为：

```json
{
  "transfer": {
    "id": "UUID",
    "deviceId": "UUID",
    "direction": "from_device",
    "name": "report.txt",
    "size": 1234,
    "sha256": "64位小写SHA-256",
    "offset": 0,
    "status": "uploading",
    "expiresAt": "ISO-8601"
  },
  "chunkSize": 4194304
}
```

`direction=from_device` 表示电脑上传到服务器，`to_device` 表示 Web 上传后供电脑保存。`status` 为 `uploading/complete/failed/expired`；只有 `complete` 才能下载。`name` 只能是普通 basename，不接受磁盘路径。元数据存于平台库；字节只使用服务端生成的 UUID 文件名。

默认单文件最多 2 GiB，每用户同时暂存最多 64 个文件、声明总大小最多 4 GiB。暂存期为 24 小时，每 5 分钟清理过期数据，清理成功后释放配额；为磁盘保留至少 256 MiB。限额不能替代底层存储容量和运维监控。

## 客户端上传与续传

1. `POST /files`，JSON `{id?,name,size,sha256}` 创建 `from_device` 传输。`id` 可使用 `files.upload` 任务的 `transferId`；截图可省略 `id` 由服务器分配。同 id、同内容声明创建幂等，声明不同返回 409。
2. `GET /files/{id}` 查询服务端已确认 `offset`。断线后以此为准继续，不假设请求发出就已确认。
3. `PUT /files/{id}/chunks?offset=N`，`Content-Type: application/octet-stream`，每块 1 字节至 4 MiB。成功响应还含 `replayed`。重复已确认的同偏移块只有大小与 SHA-256 一致才接受，其他偏移冲突返回 409。请求未提供 Content-Length 时仍执行 4 MiB 总量限制。
4. `POST /files/{id}/complete`，JSON `{}`。服务器流式核对总大小和完整 SHA-256；校验通过才发布为 `complete`。校验失败提交 `failed` 状态并返回 409，不能读取失败文件。

客户端不能向 `to_device` 文件写入数据。截图上传完成后可在任务结果返回 `{transferId,mimeType:"image/png",size,sha256}`，不把图片 Base64 放入 WSS。

## 客户端下载

- 先 `GET /files/{id}` 取得大小、SHA-256 和完成状态。
- `GET /files/{id}/content` 流式返回文件。支持单一 `Range: bytes=N-`、`bytes=N-M`、`bytes=-suffix`；范围响应为 206 和正确的 Content-Range。无效/越界范围为 416，包含 `Content-Range: bytes */size`。
- `HEAD /files/{id}/content` 可查询长度和 Range 响应头，不返回文件内容。
- 下载到客户端临时文件后再次验证完整大小与 SHA-256，成功后才保存到用户授权的位置。实际 Windows 落盘和取消行为由客户端执行器验收。

## Web 文件接口

主站同源接口需要本人的活动登录；所有写入校验 Origin 和 CSRF，管理员也不能操作他人设备。

| 方法 | 路径 | 结果 |
| --- | --- | --- |
| GET | `/api/devices/{deviceId}/files` | `{transfers:[...],chunkSize}`，最新在前，最多 64 项 |
| POST | `/api/devices/{deviceId}/files` | JSON `{name,size,sha256}`，创建 `to_device` |
| GET | `/api/devices/{deviceId}/files/{id}` | 本人文件元数据 |
| POST | `/api/devices/{deviceId}/files/{id}/ticket` | JSON `{operation:"upload"或"download"}`，返回 `{ticket,expiresAt,expiresIn,baseUrl,downloadUrl,transfer,chunkSize}` |

Web 上传按 4 MiB 分块增量计算完整 SHA-256，避免 `file.arrayBuffer()` 读取整个大文件；取得上传票据后直连 `/files/{id}/chunks` 和 `/complete`。完成后通过 `files.download` 任务让客户端在本地授权保存。

浏览器大文件下载使用原生 form：`POST /files/{id}/download`，`Content-Type: application/x-www-form-urlencoded`，正文仅 `ticket=file_...`。响应为流式附件，交给浏览器直接保存，不在 JavaScript 中拼接整个 Blob，也不在 URL 中包含票据。主站 CSP 的 `connect-src` 和 `form-action` 需精确允许直连 Origin。

全站 `Referrer-Policy: no-referrer` 可能使跨域原生 form 使用 `Origin: null`。仅 POST、上述规范小写 UUID 下载路径及表单 Content-Type 的组合允许进入路由；随后仍只依据正文中的 60 秒只读票据认证，Cookie、设备 Bearer 或 URL 参数均不能替代该票据。此例外不返回 `Access-Control-Allow-Origin: null` 或 credentials，不向跨域 JavaScript 开放响应；其他 Origin、`Origin: null` 的其余文件读写与 OPTIONS 均拒绝。过期、错误、其他文件或上传票据仍被拒绝，不修改全站 Referrer-Policy。

## 本人助手桥接

`app.state.device_files.owner_metadata(ownerId,id)` 返回经过本人/设备实时授权的元数据；`owner_read(ownerId,id,offset,length)` 返回原始 bytes，单次 `length` 最高 64 KiB，只有完整文件可读。调用者的 owner 只能来自可信 Unix socket 桥接身份，不接受助手任意指定 owner。主 Agent 可在本地有界桥接中 Base64 编码这一个小块，再由 CLI 写到本人的容器文件；这不是 WSS 传图。

## 存储和部署

模块：`backend/device_files.py`；迁移：`014_device_files.sql`，依赖 `013_devices.sql` 的设备表。

生产通过 `HM_DEVICE_FILES_ROOT=/home/lion/.local/share/happynewmah/device-files` 使用现有 home 挂载，对应宿主 `/opt/HappyNewMah/.lion-home/.local/share/happynewmah/device-files`，数据落在 `/opt` 存储盘，无需重建管理容器。部署者须预先创建目录，0700、owner UID 3122；程序不会把缺失目录自动建到容器根分区。未配置时默认 `/opt/HappyNewMah-device-files`，不存在或权限错误则返回 503，不能当作已准备好。

所有数据和锁文件均通过目录 FD、`O_NOFOLLOW` 和普通文件/单硬链接校验访问。分块先 fsync 字节，再提交确认 offset；若崩溃留下未提交尾部，下次只截掉已确认 offset 之后的字节。单文件非阻塞排他锁防并发覆盖，服务端同时处理最多 8 个上传/校验任务。临时字节到期删除，数据库保留过期记录和小锁文件作为去重/并发边界，不把它们当作用户文件。

注册方式：`register(app,db,origin=canonical)`，在通用 API catchall 之前调用；返回并设置 `app.state.device_files`。自定义 lifespan 在 DB 打开后调用 `.start()`，关闭 DB 前 `await .close()`，保证后台清理实际运行。独立 Nginx 的 `/files` 和 `/files/` 必须允许上述方法，上传正文限额至少 4 MiB，关闭请求/响应整段代理缓冲；不得把普通主站 API 全部暴露到直连端口。

本子任务不自行部署生产、不迁移生产库。统一发布前须备份平台库与受影响配置；保留用户数据。相关回归在隔离 PostgreSQL schema、临时磁盘目录中运行，不读写真实用户文件。

## 本轮开发验证

### 助手读取通道提速（2026-11-10）

- 本人 Unix 设备桥的 `file.meta` 响应新增顶层 `readChunkSize=1048576`；`file.read` 只允许非负整数偏移和 1 字节到 1 MiB 长度。`FileService.owner_read` 保留实时本人、设备、过期和完成状态检查。公网原生上传仍为 4 MiB 分块，未修改 PNG、截图分辨率或客户端版本。
- 宿主 broker 和 CLI 仅为 `file.read` 提供 1.5 MiB 的有界 JSON 响应空间，覆盖 1 MiB 原始字节的 base64 开销；其他动作仍为 192 KiB。全局 32、本人 4 的并发限制以及每账户每秒 2 / 突发 20 的请求限流保留，另将同时进行的大块读取限制为全局 8 个，控制桥接进程的峰值内存。
- 新 CLI 根据服务端能力协商分块；1 MiB 通道不加固定等待，遇到限流、临时繁忙或本地连接中断时仅对幂等文件读作有界退避，始终从原 transfer/offset 继续。无协商字段时兼容旧 64 KiB 通道及节流。保留大小/偏移检查、SHA-256、不覆盖和失败清理；不自动重放电脑操作。
- 141 项相关测试在正确身份下通过：后端/CLI/文件 86 项在平台用户 lion 下运行，宿主 broker 55 项在 root 下运行。覆盖大响应的 Content-Length/chunked/EOF 三种 framing、其他动作仍受小上限约束、跨账户/撤销、超限读取、旧服务兼容、下载完整性、大块并发限制及取消释放。首轮以 lion 执行 root 专用 broker 测试触发文件所有权断言，未修改安全检查，改为 root 和专属临时目录后通过。
- 已备份并原子替换宿主 broker 程序，重启 `happynewmah-device-agent.service` 和 manager 后端；用户容器通过既有只读公共挂载取得新 CLI，无重建容器或数据库迁移。本人容器使用相同 transfer 的 2,825,489 字节截图对比：优化前 26.813 秒；优化后连续两次 0.413 秒、0.393 秒，均 `sha256Verified=true`，完整 SHA-256 相同。以上计时包含 docker/CLI 启动及服务端到容器下载，不包含 Mac 新截图/上传和模型识图，不代表其他网络或文件大小的固定耗时。
- 部署后 broker 为 active、后端 RUNNING，MacBook Air 仍在线且本机操作开关保持；安装的 broker 与已测源码哈希一致。公网健康接口 200，未登录设备列表及 Mac 更新 manifest 均 401。项目 `scripts/publish.sh` 构建及静态站同步成功（TypeScript 0.94 秒、Vite 0.73 秒）。未变更 Mac/Windows 客户端发布版本。

恢复材料和实际计时：工作区上级 `deployment-archives/device-read-speed-20261110-195131/`；未在文档或发布包保存私人截图。定位、实现、重启未分别计时，不补估算值。

### 初次文件协议验证

在管理容器以实际平台用户 `lion` 运行：

```bash
HM_ENV_FILE=/home/lion/.config/happynewmah/postgresql.env .venv/bin/python -m pytest tests/test_device_files.py -q
```

结果为 **33 passed，0 skipped**。覆盖真实 PostgreSQL/ASGI 的超过 4 MiB 双块上传、断点 offset 与一致重试、重复内容冲突、SHA-256 成败、空文件、Range/HEAD/416、Web 双向文件与短票据作用域、原生 form 下载、实时撤销、精确 CORS、配额与过期清理、崩溃尾部恢复和符号链接拒绝，以及畸形元数据/超长 Range 参数。新增 `Origin: null` 原生附件下载成功、无效/上传/过期/其他文件票据拒绝、其他文件方法/非规范路径/OPTIONS/恶意 Origin 拒绝及无 ACAO/credentials 回归。此结果不代替生产直连代理、大文件压力、浏览器原生落盘或真实 Windows 设备验收。
