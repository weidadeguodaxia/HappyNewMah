# Host controller deployment-source snapshot

2026-11-06 后续：维护源增加受限数据库 client/socket 挂载核验及 PostgreSQL 扩展加载，扩展位于 `project/deployment/postgresql/`。已安装版本、配套镜像、生产验收与恢复材料见 `project/docs/user-postgresql.md`；下方旧快照校验和继续只代表历史源集。

2026-11-06: `host_controller.py` is now maintained deployment source, including Codex and per-user resource limits. The version/checksum manifest below describes the historical 2026-10-28 snapshot, not the current edited program. Current resource extension sources are `project/deployment/resources/`; deployment and verification are recorded in `project/docs/user-resources.md`. Trusted installed copies and rollback materials were retained before release.

Snapshot version: `controller-installed-20261028T055118Z-a94257e0a1c2`
Source-set SHA256: `a94257e0a1c207eea0a6ce7605ddf2ef0496cfc5d71913d7c40028481c025428`

Authoritative source: `/usr/local/lib/happynewmah-runtime`. Four Python files were copied byte-for-byte to `/data/HappyNewMah/docker/controller`; no deployed programs or services were changed.
The source set has no explicit release constant and no Git commit, so this content-addressed snapshot is the version identifier.

## Verification
Run `sha256sum -c SHA256SUMS` from the deployment directory or installed snapshot directory. Keep all four Python modules together: host_controller imports online_support and also uses host_model_proxy; manager_client is the matching installed client module.

## Rebuild / rollback boundary
`installed/` is the complete captured controller Python source set. `previous-deployment/` retains the prior deployment source and checksums, NOT an independently qualified old runtime release. The original deployment directory only contained host_controller.py.
Restoring deployment-source files is not a live deployment. Installing source into /usr/local/lib, restarting services and validating lifecycle behavior require a separately approved operation against an explicit version.
Configuration, credentials, registry, user data and container images are intentionally excluded. Runtime image reference is recorded as metadata; its image content is not archived here.
The separate running model-proxy install currently has the same host_model_proxy.py checksum, but was not modified.

## Copies
Host archive: `/data/HappyNewMah/deployment-archives/controller/controller-installed-20261028T055118Z-a94257e0a1c2`.
Developer-readable reference in manager: `/workspace/HappyNewMah/docs/deployment-reference/controller/controller-installed-20261028T055118Z-a94257e0a1c2`.
No Git operations, DB migrations, runtime flag changes, service restarts or tenant lifecycle operations were performed.
