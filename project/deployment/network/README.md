# 禁网用户环境的 HTTP/HTTPS 代理

用户容器仍为 `network=none`。`tenant_proxy.py` 以 UID 10000 运行，监听本容器
`127.0.0.1:18890`，通过既有只读 `/run/hm-postgresql/client` 目录内的专属
`network.sock` 访问宿主 broker；不新增挂载或重建容器。

broker 复用已部署、root 所有且普通用户不可写的 device-agent 身份校验模块，验证
SO_PEERCRED、容器 cgroup、不可变 Docker ID、运行实例及只读挂载。该 root 服务
仅允许 AF_UNIX，不建立公网连接，不运行第三方脚本。它把目标主机/80或443端口
及可信用户身份签名后连接平台的专属 raw Unix stream 服务。

平台 `backend.network.NetworkServer` 实时核验有效账户、运行权限、用户组政策、
单用户覆盖及本人选择的出口。平台出口只连接所有 DNS 结果均为公网的主机，使用
已解析 IP 建连，拒绝私网、保留地址、IPv4-mapped 私网及IPv6转换隧道。
所有答案校验后可在尚未发送应用字节的TCP建连阶段尝试其他已验证IP，每IP最多4秒、
整次解析与建连最多15秒，以兼容IPv6不可达的宿主；不重新解析或重发应用请求。
客户端出口经 `backend.device_network`，由本人客户端再次核验目标及独立本机开关。
每两秒复查权限，保存政策后还可调用 `NetworkServer.reconcile()` 立即关闭受影响流。
不重发请求；断开或结果不明由调用程序自行核对。TLS 通过 CONNECT 透明传输。

## 发布集成

发布前备份平台数据库、公共 Codex 文件、后端、既有可信模块及服务配置。新增迁移
`015_network_policy.sql`；默认安装扩展允许、平台公网出口关闭，用户覆盖默认继承。

1. 安装 `broker.py` 到 `/usr/local/lib/happynewmah-network/broker.py`，root:root，0644。
2. 安装 service 到 `/etc/systemd/system/happynewmah-network.service`。
3. 将 `tenant_proxy.py` 复制到公共 `codex/bin/hnm-network-proxy`；保持与项目公共目录
   相同权限，只读挂入用户容器。
4. 产生独立的64位十六进制随机密钥：宿主
   `/etc/happynewmah-network/bridge.key` root:root 0600；配对复制为
   `/opt/HappyNewMah/.lion-home/.config/happynewmah/network-bridge.key` 3122:3122 0600。
   密钥不进入用户容器、源码、一般日志或验收记录。
5. 后端生命周期在真实worker运行环境启动 `NetworkServer(db, devices)`，关闭时先
   `close()`；默认平台 UDS 位于 `/home/lion/.config/happynewmah/network-routing.sock`
   0600，对应宿主 `.lion-home` 目录。
6. 集成API，统一沿用登录、CSRF和同源检查。公网入口不得暴露任何 raw UDS。
7. 在公共 Codex `shell_environment_policy.set` 配置 HTTP_PROXY/HTTPS_PROXY 及小写版本
   为 `http://127.0.0.1:18890`，NO_PROXY/no_proxy 为 `localhost,127.0.0.1,::1`。
   旧 App Server 需闲时重启 Codex 才继承配置，不重建用户容器，不打断正在运行的任务。
8. 重新加载systemd并启用服务。broker每30秒以docker exec --detach UID10000确保本地
   桥运行。已存在监听时新ensure进程立即退出，不杀死用户进程。

权限修改不要求重启代理或容器。首次桥和Codex环境配置上线与后续权限开关是两回事。
回滚停止新服务和平台raw listener，并恢复公共配置及后端兼容材料，不导入旧数据库
覆盖后续写入，不删除用户数据；新政策表可以保留等待兼容版本使用。

## 验证边界

首版为 HTTP/HTTPS 80/443，不是 SSH、SOCKS、任意 TCP/UDP 或内网访问。代理不提供
应用层重试、内容缓存或HTTPS解密。自动选择优先平台，否则选择本人指定或唯一在线且
开启网络代理的电脑；多台未指定时拒绝并提示选择。连接建立后不切换出口。

`tests/test_network_proxy.py` 使用真实 TCP/Unix 字节流验证透明转发与撤销，单独验证
DNS混合地址拒绝、IP固定、IPv6失败转IPv4、目标约束、签名与重放、HTTP代理头处理及
写端关闭后完整接收延迟响应。`verify_sandbox.py` 以生产等同systemd限制验证两个真实
临时禁网容器的内核身份、签名stream、跨用户拒绝、512KiB转发及128KiB半关闭响应。
这些测试不代表
生产部署、真实外部连接、Windows客户端或完整模型工具调用已验收。
