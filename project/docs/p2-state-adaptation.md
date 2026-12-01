# P2 运行状态适配修复（2026-10-28）

本轮修复运维验收中发现的两个协议适配问题，不新增迁移、不修改 001/002。基础数据库和运行开关沿用已完成的运维部署。P2 全流程仍未验收。

## 实际协议及处理

| 宿主信息 | 语义 | 应用处理 |
| --- | --- | --- |
| profile 响应的 profiles | 宿主保守占额日志，含 running/enabled/uncertain；可能与真实进程不同 | 判断 Profile 总数、命名数、运行/自启名额；不据此认定原生实例存在或进程运行 |
| runtime_observations | 本次原生读回，含 name/state/enabled；可能缺项或无法确认 | 判断创建存在、Gateway 运行和停止；未知、失败、缺失分别处理 |
| list_users.state | 用户环境注册阶段，停止容器后仍可为 ready | 只判断注册身份；不判断实际启停 |
| status_user.container_present/running/volume_present | 经过宿主归属检查后的实际容器/数据状态 | 初始化、停止确认、恢复和状态核对的依据 |

Profile 响应要求所属 UUID 和 operation=list 匹配，预留和观测中名称不重复，观测名称必须属于宿主管理记录。只提取固定字段，不持久化或返回原始 config/env。容器响应要求所属用户、布尔字段、注册阶段和存在性一致，缺失字段不当作 false。

## 任务行为

- 创建超时后，只有原生观测确认存在且状态明确，才完成创建。仅有宿主预留不能成功，也不能盲目重复 create。
- 启动按真实进程状态判断；目标自身已有保守名额不算成另一个实例，其余 Profile 的宿主保守名额继续计入保护。
- 实际已停止但宿主仍记录 running/uncertain 时，显式 stop 会核对并清理该运行预留。临时停止不会取消 enabled 自启名额。
- 删除需要预留和原生观测都确认目标已不在，才释放平台名额；未知或中断不会提前释放。
- 停用账户的 stop_runtime 通过 status_user 核对。停止已生效但应答丢失时，下次观察到 running=false 即可完成，不重复停止。仅收到成功应答但容器仍运行时，任务继续重试。
- 核对已停止容器会记录 stopped，不隐式启动。显式初始化/恢复才调用 start_user；保留数据重建继续使用原有 default 和子 Profile 映射。
- 恢复已有容器或 retained 数据可能触发自启，因此额外检查所有者当前 startProfile 权限；管理员代操作也受该检查约束。
- 宿主记录为 ready 但容器实际缺失，不直接重建，返回 RUNTIME_RECOVERY_REQUIRED，保留待核对状态。
- 已确认的容器状态与 Profile 的观测异常分别记录；单个 Profile 未确认不等于容器没有运行。容器副作用开始后，必须重新读回才能确认状态。

## HTTP 与页面

Profile 响应新增 stateVerified。其值仅在有原生映射、有确认时间、没有核对错误、生命周期为 running/stopped 时为 true。status 保留生命周期/最后已确认状态；发生核对错误后，不能单独根据 status 当作当前运行状态。

原生观测未知或缺失时不刷新原来的确认时间。整个快照无效时，该用户映射的 Profile 也会标记核对失败，包括没有单个 profile_id 的用户级 reconcile。页面把这些记录显示为“状态待核对”或“进程异常”，不显示成已确认运行中。容器停止可以证明 Gateway 没有运行，但不会把待创建或待删除记录转成已完成。

## 验证

```bash
npm run check
node --env-file=/home/lion/.config/happynewmah/postgresql.env --test test/*.test.mjs
```

65/65 测试通过，0 跳过；语法检查通过。真实 PostgreSQL 测试使用随机 schema，测试结束清理自己的 schema。协议夹具取自运维交接控制器方法的无副作用执行，保留来源 SHA-256，见 test/fixtures/host-runtime-contract.json。

新增覆盖包括保守日志与实际状态相反、只有预留没有实例、保守运行容量、未知/失败/畸形快照、停止应答丢失、虚假停止应答、ready 但实际停止、保留数据重建、容器缺失、恢复启动权限撤销，以及整个快照失败时的页面校验标记。

开发主控加载和健康检查结果见 [验证记录](p2-state-adaptation-verification.json)。本轮没有创建、启停或删除真实用户运行容器，未进行真实浏览器或真实容器全流程验收。

## 仍待完成

当前控制器会在 create/delete 中断后保留宿主日志。如果日志中有目标但原生实例不存在，现有接口不提供安全的显式日志恢复操作。应用以 PROFILE_RECONCILIATION_REQUIRED 结束该次任务、保留名额和映射，不将其伪装成已创建/已删除；恢复后可用新幂等键重试。此异常恢复能力需要后续控制器方案，不能据本轮修复宣称 P2 所有故障恢复已完成。

后续更新（2026-10-31）：[结构化配置与凭据保留代码](p2-profile-configuration.md) 已完成隔离数据库/原生文件/浏览器验证，扩展已发布且现有 default 真实网页读写通过，新建实例与完整故障恢复验收待完成；workspace 保留清单和独立清理、真实 Web/容器生命周期及恢复验收继续待完成。此前运维验收报告保留发现问题时的历史结论，本页及新验证记录描述本轮修复状态。
