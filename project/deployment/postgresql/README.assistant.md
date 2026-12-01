# 当前用户的 PostgreSQL

本环境已经配备独立 PostgreSQL 18，供当前用户的 Codex 助手保存业务数据。默认聊天与各项目共享本环境的数据库；项目之间不是安全沙箱。

## 连接

容器已经设置 `PGSERVICE=workspace`、`PGSERVICEFILE=/run/hm-postgresql/client/pg_service.conf`。密码由同目录只读 `pgpass` 文件提供，不要把文件内容输出到聊天、日志、源码、Git 或项目配置。

```sh
psql -X -v ON_ERROR_STOP=1 -c 'SELECT current_database(), current_user;'
psql -X -v ON_ERROR_STOP=1 <<'SQL'
CREATE TABLE IF NOT EXISTS app.example_items (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name text NOT NULL
);
SQL
```

客户端已安装 `psql`、`pg_dump`、`pg_restore` 和 Python `psycopg`。Python 示例：

```python
import psycopg
with psycopg.connect(service="workspace") as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT current_database(), current_user")
        database, user = cur.fetchone()
```

数据库为 `app`，账号为 `app_user`，默认 schema 为 `app`。连接地址是专属 Unix socket `/run/hm-postgresql/socket`，端口参数 5432；没有 TCP 监听或公网地址。使用参数化查询；不同项目建议使用不同表前缀，避免名字冲突。不要尝试连接平台数据库或其他用户实例。

## 权限与限制

业务账号可在 `app` schema 建表、索引和读写数据，没有超级用户、创建角色、创建数据库、复制或宿主文件权限。账号最多 10 个连接；实例最多 20 个连接。默认查询超时 30 秒、锁等待 5 秒、空闲事务 30 秒。CPU 上限 0.5 核，内存上限 512 MiB，数据库独立 ext4 文件系统总容量 2 GiB，包含系统表、WAL、临时文件和文件系统开销，可存业务数据少于 2 GiB。空间不足可能导致该用户数据库无法写入或启动，需要清理、恢复备份或由管理员处理；不要无限重试。

## 持久化、停止与备份

重启 Codex、升级或保留数据重建容器不清空数据库。停止用户环境会同步停止数据库；重新启动会恢复。显式清除环境数据才会删除数据库。凭据文件不等于备份。

当前没有定时或异机备份。重要变更前可执行 `pg_dump -Fc -f <用户授权的备份路径>`，备份包含用户业务数据，必须保护并及时转存；仅放在当前环境里的备份不能抵御整机故障。恢复有覆盖风险，先核对用户授权。故障时报告真实错误，不展示密码，不把“连接已配置”描述成“数据已备份”。
