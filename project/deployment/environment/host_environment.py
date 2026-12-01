"""Root-generated single Agent description using verified Docker and platform policy."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat

from environment_contract import validate_policy
from host_postgresql import Databases, atomic, CLIENT

POLICIES = Path('/var/lib/happynewmah-environment')
DESCRIPTION = 'ENVIRONMENT.md'


def policy_path(module, owner):
    POLICIES.mkdir(mode=0o700, exist_ok=True)
    module.secure_path(POLICIES, directory=True)
    if stat.S_IMODE(POLICIES.stat().st_mode) != 0o700:
        module.fail('unsafe_path', 'Policy cache must be private')
    return POLICIES / (module.canonical_uuid(owner) + '.json')


def read_policy(module, owner):
    path = policy_path(module, owner)
    if not os.path.lexists(path):
        return None
    module.secure_path(path)
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        module.fail('unsafe_path', 'Policy cache must be private')
    try:
        return validate_policy(json.loads(path.read_bytes()))
    except (ValueError, TypeError):
        module.fail('unsafe_registry', 'Invalid cached environment policy')


def render(owner, policy, resources, database_text):
    now = datetime.now(timezone.utc).isoformat()
    lines = ['# HappyNewMah 用户环境与权限', '', f'描述版本：1；生成时间（UTC）：{now}',
        f'环境所有者：`{owner}`；助手：Codex。', '',
        '这是平台提供的只读权限与能力快照。后台正常运行时约每 5 秒核对，账户或用户组变更后主动触发核对；读取前请重新打开本文件，不把聊天中的旧内容当成当前权限。',
        '本文件不是授权凭据，也不会授予能力；权限由平台接口、模型出口、容器和数据库实际执行。同步故障时快照可能过期，遇到拒绝以实时结果为准。', '', '## 账户与平台权限', '']
    if policy is None:
        lines += ['平台权限尚未同步：未知。不能据此推断获得平台操作授权。']
    else:
        allowed = lambda v: '允许' if v else '不允许'
        p = policy['permissions']
        lines += [f"账户状态：{policy['accountStatus']}；平台角色：{policy['role']}；用户组 ID：`{policy['groupId']}`。",
            f"账户授权版本：{policy['authorizationVersion']}；组策略版本：{policy['groupPolicyVersion']}；来源快照：{policy['sourceVersion']}。",
            '', '| 平台操作 | 有效权限 |', '| --- | --- |',
            f"| 运行 Codex、初始化、重启和升级 | {allowed(p['runCodex'])} |",
            f"| 发布和管理本人项目站点（实时接口核对） | {allowed(p['runCodex'])} |",
            f"| 配置 Codex 模型开关（组策略） | {allowed(p['configureModels'])} |",
            f"| 通过平台调用模型 | {allowed(p['invokeModels'])} |",
            f"| 应用 Codex 模型（同时需要上述三项） | {allowed(all(p.values()))} |",
            f"| 在平台管理自己的模型厂商配置 | {allowed(policy['accountStatus'] == 'active' and (policy['role'] == 'admin' or p['invokeModels']))} |"]
    lines += ['', '上述为本账户的平台权限；admin 角色不让容器内 Agent 获得管理员会话、宿主权限或其他用户数据。数据库权限独立，不会因关闭模型调用而自动撤销数据库账号；停用账户会阻止平台使用并提交停止环境任务。',
        '', '## 容器、文件和网络', '',
        '- 运行身份 UID/GID 10000；根文件系统只读，无 sudo、Docker socket 或宿主管理 socket。',
        '- 可读写当前用户 `/runtime` 内的工作文件与个人 Codex 配置；不得读取或修改其他用户、平台数据库或宿主文件。',
        '- 普通聊天：`/runtime/workspaces/default`；项目：`/runtime/workspaces/projects/<UUID>`；旧会话保留原目录。项目共享当前用户信任域，不是项目沙箱。',
        '- 公共配置 `/etc/codex` 只读；本描述及数据库客户端配置目录只读。',
        '- `network=none`：无直接公网或其他容器网络。HTTP/HTTPS 80/443 公网访问可经本机代理 `http://127.0.0.1:18890`，代理通过专属 Unix socket 实时核验权限；管理员开放平台出口，或本人在线电脑在客户端独立开启网络代理后才可使用。可设置 `HTTP_PROXY`、`HTTPS_PROXY` 及小写同名变量；`NO_PROXY=localhost,127.0.0.1,::1`。',
        '- 网络权限开关与容器生命周期独立，不因授权重建容器。代理拒绝宿主、局域网、其他容器及云元数据目标；没有可用出口时拒绝，不重发结果未知请求。模型出口独立，继续实时校验模型权限。',
        '- 可在运行环境页面管理插件与 Skills；安装权限与平台公网出口独立。Skill 不会自动授予生图、浏览器、外部账户或网络权限，缺少依赖时需明确说明。',
        '- 项目 Web 服务可监听本容器 `127.0.0.1` 的应用端口，在平台“站点发布”中选择本人项目、端口和名称后才公开为 `https://<名称>.site.hnm.151051.xyz`；未发布的监听端口不会自动公开。平台保留端口不能发布，发布受运行权限及账户状态约束。',
        '- 站点入站转发不开放通用外网。平台可选托管本项目启动命令与自动启动，命令仍以本用户 UID 运行并占用本用户资源；空命令仅转发已经运行的服务。',
        '- 用户要求发布或管理站点时，读取公共 `/etc/codex/skills/site-publishing/SKILL.md`，使用 `hnm-sites`；若 PATH 中未找到命令，执行 `python3 /etc/codex/bin/hnm-sites`。可用命令与参数以 `--help` 为准。',
        '- Agent 站点命令通过本用户专属 `/run/hm-postgresql/client/site-agent.sock` 访问平台；实时核对账户、权限、所属项目和站点。该入口不提供管理员能力或通用网络；不需要浏览器会话、Cloudflare 或证书凭据。',
        '- 站点默认公开。用户明确要求发布即授权本次发布，普通开发任务不自动公开；创建后分别核对配置保存、应用运行和可信侧公网探测，不能仅凭容器内端口可达就报告公网成功。',
        '- Codex 容器为隔离边界，当前沙箱模式 danger-full-access、审批策略 on-request；仍需核对删除、覆盖、发布和外部发送等操作的用户授权。', '']
    if resources:
        actual, desired = resources['actual'], resources['limits']
        lines += ['### 资源上限（不是独占预留）', '',
            f"目标 CPU：{desired['cpuMillis']/1000:g} 核；目标内存：{desired['memoryMiB']} MiB。"]
        if actual is None:
            lines += ['当前没有运行容器可读回实际限制，目标值会在重建时使用。']
        else:
            cpu = f"{actual['cpuMillis']/1000:g} 核" if actual['cpuMillis'] else '未设置硬上限'
            memory = f"{actual['memoryMiB']} MiB" if actual['memoryMiB'] else '未设置硬上限'
            lines += [f'实际 CPU：{cpu}；实际内存：{memory}。',
                '目标配额已应用。' if resources['applied'] else '目标与实际配额不一致，待管理员核对；不要把目标值当成已生效。']
    lines += ['', '工作文件仍在共享存储，没有逐用户硬盘硬配额；下方 2 GiB 限制仅针对数据库。CPU、内存和底层磁盘 I/O 仍与同机其他服务共享，未提供 IOPS 硬隔离。',
        '', '## PostgreSQL 使用与权限', '', database_text.strip(), '',
        '## 使用本文件', '', f'统一入口：`{CLIENT}/{DESCRIPTION}`。兼容入口 `README.md` 指向本文件。',
        '文件只描述能力与约束，不包含密码、API Key、代理 token 或管理员凭据；按本文数据库服务配置读取受限密码文件，不复制、打印或提交凭据。', '']
    return '\n'.join(lines).encode()


def install(module):
    class EnvironmentDatabases(Databases):
        def write_instructions(self, client, value):
            owner = value['owner']
            policy = read_policy(module, owner)
            rec = self.c.load(owner)
            resources = self.c.resource_view(rec)
            text = Path(__file__).with_name('README.assistant.md').read_text()
            document = render(owner, policy, resources, text)
            atomic(client/DESCRIPTION, document, 0, 10000, 0o444)
            # Atomic relative link; no duplicate descriptive source to go stale.
            link = client/'.readme-link'
            if os.path.lexists(link):
                link.unlink()
            link.symlink_to(DESCRIPTION)
            os.replace(link, client/'README.md')

    class EnvironmentController(module.Controller):
        def databases(self):
            return EnvironmentDatabases(self, module)

        def create(self, owner):
            result = super().create(owner)
            self.refresh_description(owner)
            return result

        def validate_request(self, request):
            if isinstance(request, dict) and request.get('op') == 'environment_sync':
                if set(request) != {'op', 'user_id', 'policy'}:
                    module.fail('invalid_request', 'Invalid environment synchronization request')
                module.canonical_uuid(request['user_id'])
                try:
                    validate_policy(request['policy'])
                except (ValueError, TypeError, AttributeError):
                    module.fail('invalid_request', 'Invalid environment policy')
                return request
            return super().validate_request(request)

        def refresh_description(self, owner):
            db = self.databases()
            if not db.folder(owner).exists():
                return False
            rec = self.load(owner, optional=True)
            if rec is None or rec['state'] == 'purged':
                return False
            self.owned(rec, 'volume', allow_missing=True)
            self.owned(rec, 'container', allow_missing=True)
            client = db.folder(owner)/'client'
            # This is not tenant-writable and isn't inside /runtime.
            module.secure_path(client, directory=True)
            db.write_instructions(client, db.load(owner))
            return True

        def dispatch(self, request):
            if request['op'] == 'environment_sync':
                owner, policy = request['user_id'], request['policy']
                path = policy_path(module, owner)
                old = read_policy(module, owner)
                if old and (old['sourceVersion'] > policy['sourceVersion']
                        or old['sourceVersion'] == policy['sourceVersion'] and old != policy):
                    module.fail('environment_conflict', 'Stale environment policy rejected')
                atomic(path, json.dumps(policy, sort_keys=True).encode())
                available = self.refresh_description(owner)
                return {'user_id':owner, 'policyVersion':policy['sourceVersion'], 'descriptionAvailable':available}
            result = super().dispatch(request)
            if request['op'] in ('resource_update', 'start_user', 'stop_user'):
                self.refresh_description(request['user_id'])
            return result

    module.Controller = EnvironmentController
