# 用户容器站点发布 Broker

可信宿主服务为每个已注册且实际运行的 `network=none` 用户容器建立一个 Unix socket。它不在用户容器中保存平台令牌，不重建用户容器，也不开放通用宿主操作。

## 安装与接口

- 可信程序：`/usr/local/lib/happynewmah-site-agent/broker.py`，root 所有、用户不可写。
- 单元：`happynewmah-site-agent.service`。使用随附配置中的 `ProtectSystem=strict`、`ProtectHome`、`NoNewPrivileges`、仅 `AF_UNIX` 和固定能力集合；仅客户目录及自己的 `/run` 目录可写。
- root-only 配置 `/etc/happynewmah-sites/site-agent.json` 精确为：

  ```json
  {"socket":"/opt/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock","key_file":"/etc/happynewmah-sites/site-agent-bridge.key"}
  ```

- 独立签名密钥为 root:root 0600 文件中的 64 个小写十六进制字符，HMAC 使用该文本的 ASCII 64 字节，不解码成 32 字节，不复用模型桥接密钥。后端需持有匹配的独立私有副本。
- 宿主用户 socket：`/opt/HappyNewMah-user-postgresql/<owner>/client/site-agent.sock`，root:10000 0660；通过既有只读目录挂载，容器中路径为 `/run/hm-postgresql/client/site-agent.sock`。目录只读仍允许连接 Unix socket。
- 客户端一行 JSON，只含 `action`、`params` 两个字段，`params` 为对象。允许操作：`whoami/list/projects/status/publish/update/enable/disable/delete/start/stop/restart/logs/probe`。业务参数由后端严格校验；Broker 拒绝客户端提供 owner、实例、容器、路径、URL 或 socket 等顶层路由参数。
- 单请求最多 16 KiB，包括换行；单行响应为 `{"ok":true或false,"status":HTTP状态,"result":后端JSON对象}` 后关闭连接。后台错误状态和业务 JSON 保留，不冒充成功。

## 身份与签名

Broker 每约 2 秒从 root 私有 registry 核对容器。每请求使用 `SO_PEERCRED`，要求 UID 10000；以宿主 PID 的启动时间和完整 cgroup 容器组件核对不可变容器 ID；Docker inspect 再检查运行状态、owner/instance/app/name、`network=none`，以及本用户 client 目录确为预期 Source/Target 的只读绑定。PID 检查在 inspect 前后重复，响应前再检查 registry 和 peer 身份。

Broker 将请求封装为：

```json
{"instance":"来自可信registry","containerId":"来自可信registry","request":{"action":"list","params":{}}}
```

UTF-8 紧凑 JSON 作为 HTTP 正文，只向配置中的私有 Unix socket 发送 `POST /internal/site-agent/<owner>`。平台 socket 必须为 UID 3122 所有、0600，并核对连接后的内核 peer UID 与文件 inode。签名头为 `X-HM-Timestamp`（19 位纳秒时间戳）和 `X-HM-Signature`。HMAC-SHA256 正文为四行拼接，中间一个换行、末尾无换行：

```text
hnm-site-agent-v1
<stamp>
<owner>
<sha256(raw body)十六进制>
```

后端独立检查时效、重放、当前实例、账户和运行权限、项目和站点归属；Broker 的内核校验不代替这些业务检查。停止、重建或 registry 撤销会先停止监听，再取消在途转发并关闭连接，最后等待服务器结束；不能在 Python 3.13 中先等 `wait_closed()` 而阻断活动连接撤销。已经被后端接受的副作用不能仅凭断线认定取消，客户端应核对状态后重试，并复用发布幂等 ID。

## 上限与辅助命令

全局最多 32 个请求，每用户最多 4 个，包括慢请求；每用户 token bucket 为每秒补充 2 个、突发 20 个。读取首行最多 5 秒，内部 HTTP 最多 55 秒，总请求最多 60 秒，响应最多 192 KiB。HTTP 解析限制头部、长度、chunked 总体积及 JSON 对象，拒绝含糊或重复长度字段。

每个新容器 ID 初次监听时可执行一次固定 `docker exec --user 10000:10000`，仅在缺失时创建 `/runtime/codex/bin/hnm-sites -> /etc/codex/bin/hnm-sites`；已有文件、目录、链接和断链接均保留。失败不影响绝对路径 `python3 /etc/codex/bin/hnm-sites`。不使用 root 写用户文件，也不在普通日志中记录请求正文、用户启动命令、认证密钥或平台响应。

## 已执行验证与复验

- `tests/test_site_agent_broker.py`：50 项通过，覆盖协议、请求限制、私有配置/独立 HMAC、Docker 和只读挂载、UID/cgroup/PID 复用、平台 socket 身份、HTTP/JSON 限制、速率及并发、旧实例活动请求撤销、别名不覆盖。
- `verify_isolated.py`：创建两个临时真实禁网容器及 UID3122 的隔离测试 HTTP 后端；验证 UID10000、只读 socket 访问、独立 HMAC、容器 root/跨用户/同 UID 宿主进程拒绝、伪造 owner 拒绝、长度限制、后端权限错误保留、用户别名、在途重建撤销、另一用户继续服务、实际容器替换及停止撤销。
- `verify_sandbox.py`：以与生产单元相同的受限选项执行上述 17 项真实检查，测试写入路径仅改为新建临时目录；验证通过后检查测试容器及临时服务均已清理。证据默认写到私有发布目录的 `isolated-verification.json`，不含任何生产或测试密钥。

复验命令：

```sh
docker exec -u 0 -e USER=root -e LOGNAME=root happynewmah-manager \
  bash -lc 'cd /workspace/HappyNewMah && .venv/bin/python -m pytest -q tests/test_site_agent_broker.py'
python3 /opt/HappyNewMah/project/deployment/site_agent/verify_sandbox.py
```

本目录验证不启动正式 Broker，也不替代正式平台内部路由、公共 CLI/skill、实际用户授权和生产操作验收。`fake_platform.py` 仅为隔离验证辅助，不安装为正式后端。
