# Langfuse 后端加固与旧数据卷升级（L-2）

本文说明 `compose.yaml` 中 Langfuse 观测栈（`langfuse` profile / `advanced` preset）的容器降权、数据库与对象存储最小权限账号，以及已有数据卷的升级、回滚步骤。范围包括六个长期服务：`langfuse`、`lf-worker`、`lf-db`、`lf-redis`、`lf-clickhouse`、`lf-minio`，以及两个一次性初始化任务 `lf-db-init`、`lf-minio-init`。

未启用 Langfuse profile 时这些服务和任务不会启动。

## 1. 容器降权配置

六个长期服务和两个初始化任务全部设置 `cap_drop: [ALL]`、`security_opt: ["no-new-privileges:true"]`，均未使用 `cap_add`。所有服务都使用镜像内可用的非 root 用户并显式写出 `user:`，不依赖入口脚本从 root 执行 `gosu` 或提权。

| 服务 | `user` | `cap_drop` | `cap_add` | `security_opt` | 资源限制 | 权限理由与实测依据 |
| --- | --- | --- | --- | --- | --- | --- |
| `langfuse` | `65532:65532` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 1g`、`cpus: 1`、`pids_limit: 256` | 镜像默认非 root；Next.js/Prisma 不需要任何 capability。启动、Prisma 迁移、健康检查和 API 写入/回读均在 `CapEff=0`、`CapBnd=0`、`NoNewPrivs=1` 下通过。 |
| `lf-worker` | `65532:65532` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 1g`、`cpus: 1`、`pids_limit: 256` | 镜像默认非 root；事件消费和后台迁移不需要 capability。未配置 healthcheck，`docker inspect` 的 `State.Health` 为 `null`，以 running 状态和日志为准。 |
| `lf-db` | `999:999` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 512m`、`cpus: 1`、`pids_limit: 256` | 以镜像内 `postgres` 用户直接运行，避免旧配置的 root 入口 + 一次 `gosu`。`/proc/1/status` 显示 Uid/Gid 999、`CapEff=0`、`CapBnd=0`、`NoNewPrivs=1`，`docker exec` 默认身份也是 `999(postgres)`。已有卷的 PostgreSQL 数据目录由旧入口初始化为 uid 999，无需 chown。 |
| `lf-redis` | `65532:65532` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 256m`、`cpus: 1`、`pids_limit: 64` | 镜像默认非 root；AOF 数据卷属主为 65532。`tini` 及 `redis-server` 均以 65532 运行，健康检查通过。 |
| `lf-clickhouse` | `1001:1001` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 1g`、`cpus: 1`、`pids_limit: 1024` | 镜像默认 `clickhouse` 用户；数据卷属主为 1001，入口不需要 capability。ClickHouse 26.11 默认线程池在 256 pids 配额下空载/轻载即占用约 235–256，正常写入约 8–10 分钟即耗尽并导致健康检查无法 fork/exec；调到 1024 保留余量（实测见 5.2）。自定义入口脚本以本机回环、每次启动随机密码的独立 `langfuse_admin` 管理账号运行 `lf-clickhouse-init.sh`，幂等创建/更新受限 `langfuse_app` 账号（见 3.2）；无密码 `default` 用户已移除，健康检查使用受限 `langfuse_app`。 |
| `lf-minio` | `65532:65532` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 512m`、`cpus: 1`、`pids_limit: 128` | 镜像默认 `nonroot` 用户；`/data` 目录对新卷为 777、已有桶目录属主为 65532，入口 `mkdir -p /data/langfuse` 和 MinIO 服务端均无需 capability。 |
| `lf-db-init` | `999:999` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 128m`、`cpus: 1`、`pids_limit: 64` | 一次性 `psql` 初始化任务；`restart: "no"`，仅在 `lf-db` 健康后运行，成功后以 0 退出。 |
| `lf-minio-init` | `65532:65532` | `[ALL]` | 无 | `no-new-privileges:true` | `mem_limit: 128m`、`cpus: 1`、`pids_limit: 64` | 一次性 `mc` 初始化任务；额外设置 `read_only: true` 与 `/tmp` tmpfs，只在 `/tmp` 写临时 mc 配置；成功后以 0 退出。 |

镜像集差异：上表 `lf-redis` 的 `65532:65532` 适用于 DHI；默认的官方镜像集使用 `999:999`（官方 Redis 镜像的 `/data` 属主），由 `SOVEREIGNAI_IMAGES` 自动选择。其余服务的 `user:` 在两套镜像中相同。第 5 节的实测记录均使用 DHI 镜像。

实测检查方法（结果摘要见第 5 节）：

```sh
docker inspect <container> --format '{{.Config.User}} {{json .HostConfig.CapDrop}} {{json .HostConfig.CapAdd}} {{json .HostConfig.SecurityOpt}}'
docker run --rm --network none --pid container:<container> --entrypoint sh busybox \
  -c 'grep -E "^(Name|Uid|Gid|CapEff|CapBnd|NoNewPrivs):" /proc/1/status'
docker exec <container> sh -c 'id'   # 没有 shell 的镜像用镜像内工具或 docker top 验证
```

之前 `lf-db` 以 root 启动并执行一次 `gosu`，`CapBnd` 保留 Docker 默认值且 `NoNewPrivs=0`；本配置改为 `user: "999:999"` 后不再执行 `gosu`，权限上限为 0。`docker exec` 进入容器也默认是该服务配置的非 root 用户，不再是 root。

资源限制中 `lf-clickhouse` 的 `pids_limit` 已按真实持续运行测得的线程池占用调到 1024；其余资源限制为保守默认值，未做 OOM 或高并发压力测试。可按主机容量调整，但不要通过增加 capability 规避 OOM 或 pids 问题。

## 2. Langfuse 数据库账号设计

| 角色 | 属性 | 用途 | 凭据来源 |
| --- | --- | --- | --- |
| `langfuse` | 超级用户（`POSTGRES_USER` 初始化角色） | 仅 `lf-db` 初始化服务端和 `lf-db-init` 执行角色/所有权初始化与升级使用；不提供给 Langfuse Web/Worker | `LF_DB`，只出现在 `lf-db` 和 `lf-db-init` 的环境变量中 |
| `langfuse_app` | `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS`，拥有数据库 `langfuse` 及 `public` 模式下的应用对象 | Langfuse Web/Worker 的 `DATABASE_URL` 使用此账号；Prisma 启动迁移也以它执行 | `LF_DB_APP`，由 `init-langfuse` 随机生成（64 位十六进制），只提供给 Web/Worker 和 `lf-db-init` |

`lf-db-init` 是幂等的，启动顺序为 `lf-db` 健康 → `lf-db-init` 成功退出 → Web/Worker 启动。脚本行为：

1. 用 `\getenv` 从环境变量读取应用密码，不把密码放在命令行参数里，也不回显密码；会话通过 `PGOPTIONS` 加 `-c role=none`、固定 `search_path`、关闭库默认只读、设置 `log_min_error_statement=panic` 并把 `statement_timeout`/空闲会话超时清零、`lock_timeout=10000`（10 秒；若应用账号预先占住 `langfuse` 库内的 advisory lock 721148041，初始化会在限定时间内报 `lock timeout` 并以非 0 退出，不会无限等待；不按 catalog 竞争重试），失败语句不会把明文应用密码写进 PostgreSQL 日志（PostgreSQL 19.0 实测）。`-c role=none` 让应用账号（数据库属主）不断执行 `ALTER DATABASE langfuse SET role='langfuse_app'` 的竞争也无法把初始化/核对会话切走（实测紧密竞争下重试后 5 次初始化全部成功；手册 4.3/4.4.2 的固定参数同步包含该项）。两个初始化会话还会先取得 PostgreSQL advisory lock，避免并发 `lf-db-init` 互相触发 `tuple concurrently updated` 失败；若应用账号持续并发执行 `ALTER DATABASE ... SET role` 仍导致 PostgreSQL 报 catalog `tuple concurrently updated`/序列化冲突，脚本会按同一幂等语句自动重试（最多 100 次，每次间隔 0.1 秒；真实错误立即退出，不重试）。`PGPASSWORD`/`LF_DB_APP_PASSWORD` 仍存在于 `lf-db-init` 容器环境变量中（`docker inspect` 可见，这是初始化所必需的既有设计限制）。
2. 若 `langfuse_app` 不存在则创建，存在则把属性强制改为非超级用户并更新密码。
3. 将 `langfuse` 数据库所有者设为 `langfuse_app`，授予 `CONNECT`、`TEMPORARY` 以及 `public` 模式的 `USAGE`、`CREATE`。
4. 先连接到不受应用账号控制的 `postgres` 库执行 `ALTER DATABASE langfuse RESET ALL`，并撤销 `PUBLIC` 对 `postgres`、`template1` 的 `CONNECT`；主会话再执行一次 `ALTER DATABASE langfuse RESET ALL`、`ALTER ROLE langfuse_app RESET ALL` 和 `ALTER ROLE langfuse_app IN DATABASE langfuse RESET ALL`，并逐条撤销 `langfuse_app` 已有的角色成员关系（从 `pg_auth_members` 同时读取 `am.grantor::regrole`，对每个角色/授予者执行 `REVOKE %I FROM langfuse_app GRANTED BY <授予者>`，覆盖其他角色如 `helper` 通过 `ADMIN OPTION` 授予的 `pg_execute_server_program` 等关系），最后断言 `langfuse_app` 的成员关系数为 0，不为 0 则以非 0 退出失败（PostgreSQL 19.0 实测：中间角色授予 `pg_execute_server_program` 后重跑初始化，成员数变为 0 且 `COPY ... TO PROGRAM` 被拒）。这样即使应用账号（数据库属主）预先设置了默认 `role`、`search_path`、只读、超时等库级/角色级参数或给自己授予过成员关系，初始化也能恢复并清理，不会被阻断或提权。
5. 将 `public` 模式下原属于引导管理员 `langfuse` 的表、分区表、视图、物化视图、外部表、序列、函数、过程、聚合、域、枚举、范围和多范围类型的所有权逐项转给 `langfuse_app`，不转移系统模式或扩展对象（通过 `pg_depend.deptype = 'e'` 跳过扩展拥有的对象，含扩展函数）。
6. 不使用 `REASSIGN OWNED`：引导管理员同时拥有 PostgreSQL 模板数据库等系统必需对象，实测 `REASSIGN OWNED` 会因系统对象失败；逐项转移只处理 Langfuse 应用模式对象。

实测结果：

- 全新卷：`langfuse_app` 为 `rolsuper=f`、`rolcreatedb=f`、`rolcreaterole=f`、`rolreplication=f`、`rolbypassrls=f`、`rolcanlogin=t`；数据库和 107 张 `public` 表全部归 `langfuse_app`；Langfuse 启动时以非超级用户执行了 Prisma 迁移，日志无权限错误。
- 旧卷升级：旧卷原有 107 张表及 `_prisma_migrations`、`prompts` 等对象原属 `langfuse`，升级后所有 `public` 表归 `langfuse_app`，`prompts` 旧数据可读，新写入正常；查询 `public` 中属主仍为 `langfuse` 的非系统表数量为 0。
- 旧卷只安装了 `plpgsql` 扩展（系统默认），没有额外扩展需要管理员预创建；Prisma 迁移在非超级用户下完成。如果未来 Langfuse 需要非 trusted 扩展，应先在 `lf-db-init` 中用管理员预创建并记录。

`LF_DB_APP` 轮换流程：使用 `llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_DB_APP --generate` 更新私有 `.env.langfuse`（不打印、原子替换、保持 600），再执行 `up`；`lf-db-init` 会更新角色密码并重连 Web/Worker。`LF_DB` 是引导管理员密码，`lf-db` 初始化卷后修改环境变量不会自动改数据库内密码，旧环境的轮换与后门检查步骤见 4.4。

## 3. MinIO 与 ClickHouse 账号设计

### 3.1 MinIO 账号与桶策略设计

| 账号 | 用途 | 凭据来源 |
| --- | --- | --- |
| `langfuse-admin`（root/操作员） | 仅 MinIO 服务端和 `lf-minio-init` 管理使用；不提供给 Langfuse Web/Worker | `LF_S3`，只出现在 `lf-minio` 和 `lf-minio-init` 环境变量中 |
| `langfuse-app`（受限账号） | Langfuse Web/Worker 的 S3 事件上传配置使用；只允许 `langfuse` 桶的读写/列桶/分片操作 | `LF_S3_APP`，由 `init-langfuse` 随机生成，只提供给 Web/Worker 和 `lf-minio-init` |

策略 `langfuse-rw`（`llmops/langfuse/lf-minio-policy.json`）：

- 桶级资源仅 `arn:aws:s3:::langfuse`，动作仅 `s3:GetBucketLocation`、`s3:ListBucket`、`s3:ListBucketMultipartUploads`。
- 对象级资源仅 `arn:aws:s3:::langfuse/*`，动作仅 `s3:GetObject`、`s3:PutObject`、`s3:DeleteObject`、`s3:AbortMultipartUpload`、`s3:ListMultipartUploadParts`。
- 显式 `Deny` `admin:CreateServiceAccount`（资源 `arn:aws:s3:::*`）。2026-12-26 在固定 digest 的 MinIO 镜像上用真实受限账号实测：修复前 `langfuse-app` 可以用 `mc admin accesskey create app/` 给自己创建额外访问密钥（返回新 Access Key/Secret Key），也可以用 `mc admin user svcacct add app langfuse-app` 创建服务账号（两者内部都走该动作）；加入这一条 Deny 后两种创建均返回 `Access Denied`，而桶读写、读对象、列桶 (`mc pipe`/`mc cat`/`mc ls`) 仍正常。该策略版本只接受 `admin:CreateServiceAccount`，`admin:CreateAccessKey`、`admin:DeleteServiceAccount` 等会被 `mc admin policy create` 判为 unsupported action（实测），因此不能写入策略。已创建的额外密钥在轮换 `LF_S3_APP` 密码后仍继续有效（实测），所以升级旧卷时必须按 4.4.3 列出并删除多余密钥/服务账号。
- 不允许建桶、删桶、管理 IAM/策略或访问其他桶。实测用受限账号执行 `mc admin user ls` 和其他桶 `mc mb` 均被拒绝。受限账号读取自身 `mc admin user info ... langfuse-app` 是 MinIO 允许的只读元数据查询（只返回自身 AccessKey、状态和策略名，无修改权限）；查询其他用户被拒绝。`mc ls` 只返回授权桶 `langfuse`（MinIO 按 `s3:ListBucket` 权限过滤），不会列出或允许访问其他桶。

`lf-minio-init` 在 `lf-minio` 健康后幂等执行：

```sh
mc_local() {
  MC_HOST_local="http://${MINIO_ROOT_USER}:${MINIO_ROOT_PASSWORD}@lf-minio:9000" mc "$@"
}
mc_local mb --ignore-existing local/langfuse
mc_local admin policy create local langfuse-rw /etc/sovereignai/lf-minio-policy.json
mc_local admin user add local <<EOF
${LF_S3_APP_USER}
${LF_S3_APP_PASSWORD}
EOF
mc_local admin policy attach local langfuse-rw --user "$LF_S3_APP_USER"
mc_local admin accesskey sts-revoke local "$LF_S3_APP_USER" --all
# 用 --json 读取直接策略：必须恰好只有 langfuse-rw，多余的先 detach，仍不符则非 0 退出
# 用 --json 读取组列表和每个组成员：移除 langfuse-app 的所有组成员关系，失败非 0 退出
```
其中 `mc admin policy create` 会覆盖同名策略，`mc admin user add` 会创建或更新同名用户密码，重复执行不会丢失桶内数据；root 凭据只通过 `MC_HOST_local` 环境变量传给 `mc`，应用密码通过标准输入传给 `mc admin user add local`，都不出现在 `mc` 命令行参数/进程列表/日志里（容器环境变量仍由 Docker 操作者可见，属既有设计限制；临时 `mc` 配置目录在容器 `/tmp` tmpfs 中，随一次性任务退出消失）。脚本不打印凭据。`mc admin policy create` 会刷新策略的 `UpdateDate` 并可能改变 JSON 动作顺序，但解析后的 statements 等价、用户状态和对象列表一致；`init-langfuse` 对完整的 12 键环境文件只读无操作，重复运行字节不变。`lf-minio-init.sh` 在更新 `langfuse-app` 密码后会执行 `mc admin accesskey sts-revoke local "$LF_S3_APP_USER" --all`，撤销该用户通过 `AssumeRole` 取得的所有临时 STS 凭据（固定 digest 的 MinIO 版本在无 STS 时也返回成功，幂等；这些 STS 凭据不是普通访问密钥，`mc admin accesskey remove` 删不掉，密码轮换后仍有效，只有 `sts-revoke`、重建 MinIO root 或等待最长 365 天到期才失效）。脚本还会用 `mc admin group ls --json`/`mc admin group info --json` 解析所有组及成员并精确比较，发现 `langfuse-app` 属于任何组（包括旧 root 预埋的管理组，以及组名含冒号、空格、`*`、引号或其他特殊字符的情况）就用 `mc admin group rm local <group> langfuse-app` 移除并在 stderr 报告组名；不会打印凭据。直接策略同样用 `mc admin user info --json` 校验：必须恰好只有 `langfuse-rw`，发现 `consoleAdmin` 等额外直接策略会逐个 `mc admin policy detach` 并保留/重新附加 `langfuse-rw`，最终断言仍不符则非 0 退出。

JSON 输出由脚本内的 POSIX shell 结构化解析器处理（固定 MinIO 镜像没有 jq/python），字符串按 JSON 规则解码（含 `\uXXXX` 转义、引号/反斜杠/换行和 UTF-8），组名不会按空白或文本分隔符拆开；`mc` 命令失败、JSON 格式错误、无法 detach 策略、组信息查询失败或清理后仍有成员/额外策略都会以非 0 退出，不会报成功。旧卷首次用新版初始化时会移除 `langfuse-app` 上多余的直接策略和所有组成员关系，应用桶读写不受影响。初始化未自动检查 `mc admin config get`（外部登录、通知等）或桶复制配置，按 4.4.3 人工盘点并见第 6 节已知问题。旧卷升级实测：旧桶 `langfuse` 和旧 OTLP 对象在切换 root 用户名和受限账号后仍存在，受限账号可列出并读取旧对象（对象大小取决于 span 属性和负载，约 0.7–1 KB；本次约 700 B），也可写入/读取/删除新探针对象，管理命令和其他桶操作被拒绝。

Langfuse Web/Worker 只收到：

```text
LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID=langfuse-app
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=LF_S3_APP
```

管理员 root 密码 `LF_S3` 和数据库管理员密码 `LF_DB` 均不在 Web/Worker 环境变量中（已用环境变量比对验证）。

旧卷升级后 `LF_S3` 仍是旧 root 用户使用过的高权限密码，必须在启用前按 4.4 轮换并清理旧用户/密钥。

### 3.2 ClickHouse 账号设计（G-1 / F-9 / LF-N4）

- **`default` 用户已移除**：不再有本机无密码且 `access_management=1` 的 `default`。`users.d` 配置（`lf-clickhouse-users`，渲染在 `/etc/clickhouse-server/users.d/zz-langfuse.xml`）包含 `<default remove="remove">` 和独立管理账号 `langfuse_admin`；`langfuse_admin` 只允许 `127.0.0.1`/`::1`，`access_management=1`，密码不写进 Compose 配置或镜像，而是由自定义入口脚本 `llmops/langfuse/lf-clickhouse-entrypoint.sh` 每次容器启动时用 `/dev/urandom` 生成 64 位十六进制随机值，通过环境变量 `LF_CLICKHOUSE_ADMIN_PASSWORD` 注入 `users.d` 的 `<password from_env="..."/>`；同时写入容器内 `/tmp/lf-clickhouse-admin-password`（600，仅本容器内 root/clickhouse 用户可读，用于 4.4.4 运维盘点）。密码不出现在命令行参数/进程列表/日志/Compose 渲染结果中；容器内没有 `default` 无密码账号，远程容器也无法连接 `langfuse_admin`。重启 `lf-clickhouse` 会重新生成新的管理密码，不影响应用账号 `langfuse_app`。另外 ClickHouse 会把渲染后的配置（含管理账号 `langfuse_admin` 的明文密码）写入数据卷内 `/var/lib/clickhouse/preprocessed_configs/users.xml`（权限 0640，属主 `clickhouse`），因此该文件会随 `lf-v4-clickhouse` 数据卷备份一起落盘；密码每次容器启动都会重新生成，旧备份里的值在下次启动后失效，但当前卷备份仍应视为敏感数据并按第 6 节保护/加密，不要公开分享。
- **初始化 hook**：`lf-clickhouse` 的入口为 `["/bin/bash", "/etc/sovereignai/lf-clickhouse-entrypoint.sh"]`，不再使用镜像默认入口的用户初始化逻辑（不再设置 `CLICKHOUSE_SKIP_USER_SETUP`/`CLICKHOUSE_ALWAYS_RUN_INITDB_SCRIPTS`）。入口脚本在启动正式服务前，用只监听 `127.0.0.1` 的临时 ClickHouse 服务等待就绪，以 `CLICKHOUSE_USER=langfuse_admin`、`CLICKHOUSE_PASSWORD=$LF_CLICKHOUSE_ADMIN_PASSWORD` 环境变量（不进入 argv）运行 `/docker-entrypoint-initdb.d/lf-clickhouse-init.sh`：`CREATE USER IF NOT EXISTS` 创建 `langfuse_app`（`IDENTIFIED WITH sha256_password`，不删除已有账号），`ALTER USER ... IDENTIFIED` 更新/轮换密码，`REVOKE ALL ON *.*` 后只授予 `default` 库上的 `SELECT, INSERT, ALTER TABLE, CREATE TABLE, CREATE VIEW, DROP TABLE, DROP VIEW`，以及只读的 `SELECT ON system.parts`（Langfuse worker 的 event propagation/backfill 任务需要读取分区元数据，缺此权限会每分钟报 `Not enough privileges ... SELECT ON system.parts`；该授权只暴露只读分区元数据，不含管理/系统配置权限），随后停止临时服务并 `exec` 正式 `clickhouse-server`。全新卷、旧卷升级、重启和密码轮换每次启动都会幂等执行，不删除账号也不触碰已有数据表；即使 `langfuse_app` 已拥有依赖对象（例如应用创建的视图），重启和轮换密码也不会因删除账号失败（`HAVE_DEPENDENT_OBJECTS`）。密码通过标准输入以 SQL 发送，不出现在 `clickhouse-client` 参数/进程列表/日志中（ClickHouse 在 `system.query_log` 中隐去 `IDENTIFIED ... BY` 的密码），脚本拒绝含引号/空格等非 URL 安全字符的密码。
- **健康检查**：`lf-clickhouse-healthcheck.sh` 使用受限应用账号 `langfuse_app`（`CLICKHOUSE_USER`/`CLICKHOUSE_PASSWORD` 通过环境变量传给 `clickhouse-client`，不放入 argv）执行 `SELECT 1`；不使用管理账号。
- **应用连接**：Langfuse Web 与 Worker 仍只用受限账号：`CLICKHOUSE_USER=langfuse_app`，密码使用 `LF_CLICKHOUSE`（由 `init-langfuse` 生成的 64 位随机十六进制；不新增环境键，旧 10 键环境仍只自动补 `LF_DB_APP`/`LF_S3_APP`）。Web/Worker 不持有 `LF_CLICKHOUSE_ADMIN_PASSWORD`/管理密码，也不持有 `default`。
- **实测（固定 digest ClickHouse 26.11.25 + Langfuse 4.101.0）**：上述最小授权下 62 个迁移（124 条 `schema_migrations` 记录、24 张表）全部成功，`up.sh` 重跑为 `no change`；`langfuse_app` 可在 `default` 库建表/插入/查询/删表，读取已有 `traces`/`observations`/`scores` 表，并可只读查询 `system.parts` 供 worker 事件传播/回填任务使用，但 `CREATE DATABASE`、`CREATE USER` 等被拒绝；`default` 无密码或空密码连接均返回认证失败；`SHOW USERS` 只有 `langfuse_admin` 与 `langfuse_app`；旧卷预埋 URL 表升级后无法再借本机 `default` 提权（见 4.4.4 与 5.2）。
- **旧卷升级后的应用口令**：旧环境曾把 `LF_CLICKHOUSE` 给旧 Web/Worker 的 ClickHouse `default` 用户使用；升级后它只是受限 `langfuse_app` 的密码，如怀疑旧值泄露，可在 4.4.3 后按 `./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_CLICKHOUSE --generate` 并 `up -d --wait` 轮换，入口脚本会更新账号密码和授权（不删除账号）。
- **旧卷 ClickHouse 对象必须盘点**：升级会自动更新 `langfuse_app` 的密码和授权，但不会删除旧卷里由旧管理权限（包括 F-9 之前的配置或曾启用过的 `access_management=1`）预埋的其他用户或表；按 4.4.4 检查 `SHOW USERS` 和 `system.tables` 中非 MergeTree 系列/视图表并清理。
- **限制与剩余风险**：`langfuse_app` 拥有 `default` 库上的 DDL/DML 权限（迁移需要），因此被攻破的 Web/Worker 仍可修改/删除该库中的追踪数据（与 G-1 的剩余风险一致，但不含用户/权限/系统配置管理）；`langfuse_admin` 仍存在并具有本机管理权限，能进入 `lf-clickhouse` 容器（或读到容器 `/tmp/lf-clickhouse-admin-password`）的人可管理 ClickHouse（容器信任边界）；无 TLS。旧卷若确认曾被入侵，仍建议按 4.4.2 的说明导出到全新卷。

## 4. 已有数据卷升级步骤

适用场景：使用旧版本 `3e0ddaa` 或更早配置创建过 `lf-v4-pg19`、`lf-v4-redis`、`lf-v4-clickhouse`、`lf-v4-minio` 数据卷，并希望保留原有 Langfuse 数据。

### 4.1 备份环境文件、停止服务并备份卷（升级前必须）

顺序必须是：**备份环境文件 → `init-langfuse` → 停止服务并确认已停 → 备份四个卷**。旧版 `.env.langfuse` 只有 10 个 `LF_*` 键；新版 `stop`/`down`/`ps` 已兼容旧键，但先补齐凭据再停服可以避免在任何命令上卡住，并确保备份卷时没有任何 Langfuse 容器仍在写入。

1. 记录项目名和当前提交，备份私有环境文件（保持 600 权限，使用受保护路径且不要覆盖已有备份；不要放进仓库，勿提交或粘贴到日志）：

```sh
export PROJECT=sovereignai-opc   # 替换为该安装的 Compose 项目名
git rev-parse HEAD
umask 077
BACKUP_ROOT="${HOME}/sovereignai-langfuse-backups"
mkdir -p "$BACKUP_ROOT"
if [ -n "$(git -C "$BACKUP_ROOT" rev-parse --show-toplevel 2>/dev/null)" ]; then
  echo "BACKUP_ROOT must be outside a git repository" >&2; exit 1
fi
ENV_BACKUP="$BACKUP_ROOT/${PROJECT}-env-$(date -u +%Y%m%dT%H%M%SZ)"
( set -C; cat deploy/compose/.env.langfuse > "$ENV_BACKUP" )   # noclobber: 不覆盖旧备份
chmod 600 "$ENV_BACKUP"
```

2. 生成缺失的应用凭据（幂等；旧 10 键文件只追加 `LF_DB_APP`、`LF_S3_APP`，保留原有键和值）：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh init-langfuse
```

对于旧的 `.env.langfuse`（只有原 10 个 `LF_*` 键），该命令**只**追加缺少的 `LF_DB_APP`、`LF_S3_APP`，保留原有键顺序和值不变；若原文件末尾没有换行，会先补换行再追加，不会把新键接在 `LF_SECRET` 等最后一行后面。文件权限统一收紧为 600；写入通过同目录临时文件校验后原子替换，内容不变的完整 12 键文件不会改写内容（仅确保权限 600），再次运行保持字节不变。

缺少其他既有键（`LF_DB`、`LF_S3`、`LF_ENCRYPTION`、`LF_SALT`、`LF_AUTH`、`LF_REDIS`、`LF_CLICKHOUSE`、`LF_PASSWORD`、`LF_PUBLIC`、`LF_SECRET` 中任意一个）时，`init-langfuse` 会报错停止且不改写文件，绝不会静默生成新密钥（换掉无法轮换的 `LF_ENCRYPTION` 会导致旧数据无法解密）。`advanced`/`unified` preset 的 `up` 只有在没有旧数据卷时才自动补两个应用凭据；只要检测到旧卷而 `.env.langfuse` 缺失或缺少任意键（包括缺 `LF_DB_APP`/`LF_S3_APP` 或任一必需键），`up` 会停止并拒绝生成新密钥/自动补键原地升级，提示先按本节备份/恢复/人工处理。显式执行 `init-langfuse` 对旧 10 键文件仍只补 `LF_DB_APP`、`LF_S3_APP`，缺少其他键时报错且不改写文件（F-4 行为保持）；但若旧卷存在而整个 `.env.langfuse` 缺失，`init-langfuse` 也会拒绝生成新密钥，需先从备份恢复环境文件或按本节人工处理。未设置 `LLMOPS_PROJECT_NAME`/`PROJECT` 时，`init-langfuse` 与默认 `advanced`/`unified` `up` 会按默认 Compose 项目名 `sovereignai-opc` 检查旧卷，默认安装环境文件丢失或为空/缺少必需键时同样拒绝生成新密钥或继续，只有全新安装（默认项目下没有任何旧卷且没有环境文件）才生成新密钥。`init-langfuse` 遇到 `.env.langfuse` 是符号链接时会拒绝操作并以非 0 退出（不替换链接、也不改写目标；避免把链接变成普通文件而原目标仍保留旧内容）；请先解除链接或把符号链接指向真实文件后再运行（`lf-set-secret.sh` 会保留符号链接并更新真实目标）。`llmops/stack.sh` 在检查/修改环境文件或卷前先确认 Docker 引擎可连接（`docker info`），Docker 不可用时以非 0 退出且不修改任何文件（包括 `.env.langfuse` 和备份）；`docker volume inspect` 只有错误信息明确为 `no such volume`/`No such volume` 时才视为没有旧卷，权限、连接、Docker context 或未知错误等其他情况一律以非 0 停止且不补键、不生成新环境文件、不启动 Compose（与 `docker info` 的 Docker 不可用检查分开报告）；`lf-backup.sh`/`lf-restore.sh` 同样先确认 Docker 可连接。

3. 用新版和当前环境文件停止全部 Langfuse 服务与初始化任务，并确认六个长期服务都没有容器在运行：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc stop \
  langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse
for s in langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse; do
  ids=$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT}" \
    --filter "label=com.docker.compose.service=${s}")
  [ -z "$ids" ] || { echo "still running: $s ($ids)" >&2; exit 1; }
done
echo "all Langfuse containers stopped"
```

`./llmops/stack.sh opc ps` 中 `langfuse`/`lf-worker`/`lf-db`/`lf-redis`/`lf-clickhouse`/`lf-minio` 应显示 `Exited`（初始化任务也是 `Exited (0)`），不能有 `Up`。

4. 备份四个数据卷。脚本要求 `PROJECT` 已设置且四个卷都存在，确认没有 Langfuse 容器仍在运行，在仓库外新建 700 目录，拒绝覆盖已有备份，逐个打包后用 `tar tzf` 校验并在 `SHA256SUMS` 记录 sha256；任一步失败即停止并清理本次未完成的目录：

```sh
export PROJECT=sovereignai-opc   # 必须与 Compose 项目名一致
./llmops/langfuse/lf-backup.sh \
  "${HOME}/sovereignai-langfuse-backups/${PROJECT}-volumes-$(date -u +%Y%m%dT%H%M%SZ)"
```

脚本内部使用 `images.lock.env` 中固定的 PostgreSQL 镜像运行 `tar`，不依赖未固定的 `busybox`。脚本按卷用 `docker ps --filter volume=<卷名>` 检查运行中的容器（包括没有 Compose 标签但挂载目标卷的容器），发现即拒绝；仓库内路径检查逐级按真实路径/文件 inode 比较（不区分大小写的文件系统上也无法绕过）；收到 INT/TERM/HUP 信号时会清理本次未完成的备份目录。备份目录和文件只应留在仓库外并保持私有（目录 700、文件 600）；记录输出中的 `sha256` 或 `SHA256SUMS` 供回滚前核对。不要使用 `down --volumes`。注意归档本身未加密，且不要把环境文件备份与卷备份长期放在同一目录，见第 6 节。

如果直接用 `opc advanced up` 或 `opc unified up` 启动旧卷项目，而 `.env.langfuse` 仍是缺少 `LF_DB_APP`/`LF_S3_APP` 的旧 10 键文件（或缺失整个文件、缺少任意必需键），`stack.sh` 会检测到已有 `lf-v4-*` 卷并停止，提示先按本节备份/恢复/人工处理，不会再自动补键原地升级旧卷；手工按本节第 1–2 步备份环境文件并显式执行 `init-langfuse` 补齐两个应用凭据后才会继续。

### 4.2 应用新配置并执行初始化

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
```

或只启动 Langfuse 相关服务：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait \
  langfuse lf-worker lf-db lf-db-init lf-minio lf-minio-init lf-redis lf-clickhouse
```

启动顺序：`lf-db`/`lf-minio`/`lf-redis`/`lf-clickhouse` 健康 → `lf-db-init`、`lf-minio-init` 执行并以 0 退出 → `langfuse`、`lf-worker` 启动。初始化任务每次 `up` 都会重新执行，全部操作幂等；`lf-clickhouse` 自身入口也在每次启动时幂等更新 `langfuse_app` 的密码和授权（不删除账号），旧卷里已有的 ClickHouse 表数据保持不变、无需数据迁移。

容器 `user:` 从旧配置改成了非 root（`lf-db` 为 999:999，`lf-minio`/`lf-redis`/Web/Worker 为 65532:65532，`lf-clickhouse` 为 1001:1001）。旧版本创建的基线卷属主已经是这些用户：

| 卷 | 期望属主 | 旧基线卷实测 | 是否需要 chown |
| --- | --- | --- | --- |
| `lf-v4-pg19` | 999:999（数据目录 uid 999） | `/var/lib/postgresql` 为 999:999 1777，`19/docker` 数据目录属主 999、700；上层 `19` 为 0:0 755 可穿越 | 否 |
| `lf-v4-redis` | 65532:65532 | 65532:65532 | 否 |
| `lf-v4-clickhouse` | 1001:1001 | 1001:1001 | 否 |
| `lf-v4-minio` | 65532:65532（卷根目录 777 来自镜像） | 桶和 `.minio.sys` 为 65532:65532 | 否 |

使用默认官方镜像集时，`lf-v4-redis` 的期望属主是 999:999，下面对应命令也要改为 `999:999`；两套镜像之间不能直接切换该卷。

如果卷来自非标准创建方式、属主不符，停止服务后做一次性 chown（先确认卷名属于本项目，先备份）：

```sh
# 仅在对应服务停止且确认属主错误时执行
docker run --rm --user 0:0 -v "${PROJECT}_lf-v4-pg19:/data" busybox chown -R 999:999 /data
docker run --rm --user 0:0 -v "${PROJECT}_lf-v4-redis:/data" busybox chown -R 65532:65532 /data
docker run --rm --user 0:0 -v "${PROJECT}_lf-v4-clickhouse:/data" busybox chown -R 1001:1001 /data
docker run --rm --user 0:0 -v "${PROJECT}_lf-v4-minio:/data" busybox sh -c 'chmod 777 /data && chown -R 65532:65532 /data'
```

`lf-v4-pg19` 上层目录为 root 所有但数据目录为 999 时无需 chown；不要对运行中的服务执行 chown。

### 4.3 升级后验证

1. 服务和初始化任务状态：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps
# 两个初始化任务应显示 exited (0)；日志中不应出现权限或连接错误
```

2. 数据库角色与所有权：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc exec -T \
  -e "PGOPTIONS=-c role=none -c search_path=pg_catalog,pg_temp -c default_transaction_read_only=off -c log_min_error_statement=panic -c statement_timeout=0 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0" lf-db \
  psql -U langfuse -d langfuse -XAt -c \
  "SELECT rolname, rolsuper, rolcanlogin FROM pg_roles WHERE rolname IN ('langfuse','langfuse_app');
   SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='langfuse';
   SELECT tableowner, count(*) FROM pg_tables WHERE schemaname='public' GROUP BY 1;"
```

预期：`langfuse` 为超级用户但只用于管理，`langfuse_app` 非超级用户且可登录，数据库属主为 `langfuse_app`，所有 `public` 表属主为 `langfuse_app`。核对命令也以固定 `PGOPTIONS` 运行，防止应用账号修改库默认 `search_path` 后劫持超级用户会话里的 `pg_*` 名称。

3. MinIO 受限账号和旧数据：

```sh
docker exec <lf-minio-container> sh -c '
  lf_mc() {
    MC_HOST_local="http://${MINIO_ROOT_USER}:${MINIO_ROOT_PASSWORD}@127.0.0.1:9000" mc "$@"
  }
  lf_mc admin user info local langfuse-app
  lf_mc admin policy info local langfuse-rw
  lf_mc ls --recursive local/langfuse
'
```

使用容器内环境变量通过 `MC_HOST_local` 调用 `mc`，不把 root 密码写进命令行参数，也不写入 `~/.mc/config.json`/alias 文件。使用受限账号确认旧对象可读、新对象可写，管理操作被拒绝。

4. Langfuse API/页面回读旧数据（旧 prompt、trace 等）并写入一条新数据，确认没有数据丢失或权限错误；随后执行一次保留卷的停止/启动或 `compose restart`，再次回读确认持久化。

### 4.4 轮换旧管理员凭据与后门检查（旧环境启用前必做）

> **旧环境（基线 `3e0ddaa` 或更早创建的卷）启用前必须完成本节。** 升级不会改数据库超级用户 `langfuse` 的密码，也不会改 MinIO root 的 `LF_S3`；旧 Web/Worker 曾使用这两个最高权限凭据，旧环境文件或旧容器被入侵时它们可能已泄露。完成轮换和检查前，不要把新版暴露给不可信网络或用户。新装环境（使用 `init-langfuse` 全新生成的凭据）不需要轮换旧凭据，但仍可在升级窗口检查后门项。

以下命令不把密码放进命令行参数、不 echo、不写入 shell 或 psql 历史；`.env.langfuse` 通过 `lf-set-secret.sh` 在没有终端回显的情况下原子替换为 600 文件，临时文件在失败时清理。

#### 4.4.1 轮换数据库超级用户 `LF_DB`

1. 交互修改数据库内密码（`\password` 交互输入，不落 shell/psql 历史；容器内本地 socket 以 `langfuse` 连接）：

```sh
LF_DB_CONTAINER=$(LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps -q lf-db)
docker exec -it -e PSQL_HISTORY=/dev/null "$LF_DB_CONTAINER" \
  psql -X -U langfuse -d langfuse
# 在 psql 提示符中输入：
#   \password langfuse
#   输入两次新密码（屏幕不回显），看到 ALTER ROLE 后输入 \q 退出
```

2. 把同一个新密码写入 `.env.langfuse` 的 `LF_DB`（交互隐藏输入，不进入 argv/历史；原子替换并保持 600）：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_DB --prompt
```

3. 应用并重跑初始化；`lf-db` 会按新环境变量重建，现有卷保留，`lf-db-init` 用新密码登录并退出 0：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps
# lf-db-init 退出码应为 0（docker inspect 或 opc ps -a），其余服务 healthy/running
```

**旧密码验证必须从 `lf-data` 网络上的另一个容器执行**：官方 PostgreSQL 镜像的 `pg_hba.conf` 对本机 `127.0.0.1`/`::1`/本地 socket 是 `trust`，在 `lf-db` 容器内自测会用错误密码也登录成功从而误判。下面用固定镜像从 `lf-data` 网络发起密码认证；密码通过 stdin 管道传入容器内 shell 再赋给 `PGPASSWORD`，不出现在 docker/psql 命令行参数中（`ENV_BACKUP` 为 4.1 第 1 步轮换前备份的旧 env 文件，含旧 `LF_DB`）：

```sh
. deploy/compose/images.lock.env
out=$(grep -m1 '^LF_DB=' "$ENV_BACKUP" | cut -d= -f2- | \
  docker run --rm -i --network "${PROJECT}_lf-data" --entrypoint sh "$POSTGRES_IMAGE" \
    -c 'IFS= read -r pw; PGPASSWORD="$pw" psql -X -w -h lf-db -U langfuse -d langfuse -At -c "SELECT 1"' 2>&1) && {
  echo "old LF_DB password still accepted" >&2; exit 1; }
case "$out" in
  *"password authentication failed"*) echo "old LF_DB password rejected from lf-data network" ;;
  *) printf '%s\n' "$out" >&2; echo "old password check did not get authentication failure" >&2; exit 1 ;;
esac
# 新密码应可从同一网络成功登录（只输出 1，不打印密码）：
grep -m1 '^LF_DB=' deploy/compose/.env.langfuse | cut -d= -f2- | \
  docker run --rm -i --network "${PROJECT}_lf-data" --entrypoint sh "$POSTGRES_IMAGE" \
    -c 'IFS= read -r pw; PGPASSWORD="$pw" psql -X -w -h lf-db -U langfuse -d langfuse -At -c "SELECT 1"'
```

4. 可选：同时轮换应用账号 `LF_DB_APP`（不打印新值，随后 `up` 会重跑 `lf-db-init` 更新角色密码并重建 Web/Worker）：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_DB_APP --generate
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
```

**`lf-set-secret.sh` 的使用限制与加密密钥保护**

- `--prompt` 只接受 `[A-Za-z0-9._~-]` 字符（正则 `[A-Za-z0-9._~-]+`），拒绝 `$`、空格、`#`、引号等会被 Compose 展开或破坏 `.env` 语法的字符；密码只通过隐藏输入读取，不进入 argv/历史/日志。`--generate` 生成 64 位十六进制，满足限制。
- 环境文件是符号链接时先解析真实路径再原子替换目标文件，链接本身保持不变；同目录使用 `<env>.lock` 文件加 `flock` 串行化并发读取-修改-写回，避免同时修改两个键时丢失更新；锁随进程退出或被杀（TERM/HUP/KILL）由内核自动释放，`--prompt` 等待输入时被终止不会遗留阻塞后续运行的锁，替换文件保持 600。锁文件本身保留在环境文件旁（空文件，600，不会阻塞后续运行）；如果遇到旧版本遗留的 `<env>.lock` 目录，脚本会立即非 0 退出并提示：先确认没有其他 `lf-set-secret.sh`/`init-langfuse` 进程在运行，再移除该锁目录后重试；等待超过 30 秒也会明确提示检查是否有其他进程或残留锁。`init-langfuse` 目前不获取这把锁，不要与 `lf-set-secret.sh` 或手工编辑同时运行，以免并发覆盖丢失一次更新。
- **`LF_ENCRYPTION` 和 `LF_SALT` 不能像普通密钥一样直接轮换**：默认（包括 `--generate`/`--prompt`）一律拒绝修改。变更 `LF_ENCRYPTION`/`LF_SALT` 会使旧加密数据不可解（已加密的 Langfuse 数据/配置无法用新密钥解密，且不可逆），必须先备份旧环境文件、评估影响并在可恢复环境验证；只有在显式同时提供 `--replace-encryption --confirm` 时才允许替换，并且脚本会先把旧 env 文件按原内容备份到同目录的带 UTC 时间戳文件（如 `<env-file>.bak-YYYYMMDDTHHMMSSZ`，独占创建、权限 600、失败不改写原文件）。不要在未确认可丢弃/已迁移旧加密数据的生产环境随意执行：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_ENCRYPTION --generate --replace-encryption --confirm
```

#### 4.4.2 检查数据库多余管理员、事件触发器、ALTER SYSTEM 设置、扩展、SECURITY DEFINER 函数、pg_hba 规则与所有配置来源

所有查询以固定 `PGOPTIONS` 的超级用户会话执行，避免应用账号在 `public` 放置同名对象劫持核对命令；`PSQL_HISTORY=/dev/null` 不写历史。预期只有 `langfuse` 一个超级用户、`langfuse_app` 没有任何角色成员关系、没有事件触发器、没有 `ALTER SYSTEM`（`postgresql.auto.conf`）覆盖项、只有内置 `plpgsql` 扩展、没有其他 schema 的额外 SECURITY DEFINER 函数、`pg_hba_file_rules` 与镜像默认 7 条完全一致、`pg_settings` 的 `sourcefile` 只有镜像自带 `postgresql.conf` 的默认项；发现任何额外项都要先确认来源再删除/回滚。`lf-db-init` 每次运行也会回收并断言 `langfuse_app` 的成员关系为 0，若清理失败会非 0 退出。

> **如果怀疑或确认旧环境曾被入侵，不要只依赖这些盘点。** 旧 Web/Worker 曾以超级用户 `langfuse` 连接数据库，拥有最高权限的人可以预埋本手册无法穷举的后门（自定义触发器、规则、函数、类型输入函数、扩展、pg_hba/配置文件修改等）。仅靠查询清单无法证明旧卷干净。确认被入侵过的旧环境应将 Langfuse 数据（prompts、数据集、配置等）通过受控方式导出并导入到**全新的四个数据卷和新的项目名**，停用并保留旧卷作证据/取证，而不是继续用旧卷上线（旧超级用户可隐藏的位置列不完；本手册的盘点和清理只适用于未确认被入侵或需临时核查的环境）。

```sh
docker exec -i -e PSQL_HISTORY=/dev/null \
  -e "PGOPTIONS=-c role=none -c search_path=pg_catalog,pg_temp -c default_transaction_read_only=off -c log_min_error_statement=panic -c statement_timeout=0 -c lock_timeout=10000 -c idle_in_transaction_session_timeout=0 -c idle_session_timeout=0" \
  "$LF_DB_CONTAINER" psql -X -v ON_ERROR_STOP=1 -U langfuse -d langfuse -At <<'SQL'
-- 1) 超级用户与其他可提权/管理角色（预期仅 langfuse）
SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolreplication, rolcanlogin
FROM pg_catalog.pg_roles
WHERE rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication
ORDER BY 1;
-- 2) 角色成员关系（预期无多余成员；langfuse_app 不应属于任何角色）
SELECT r.rolname AS role, m.rolname AS member
FROM pg_catalog.pg_auth_members am
JOIN pg_catalog.pg_roles r ON r.oid = am.roleid
JOIN pg_catalog.pg_roles m ON m.oid = am.member
ORDER BY 1, 2;
-- 3) 事件触发器（预期 0 行）
SELECT evtname, evtevent, evtowner::regrole, evtfoid::regprocedure, evtenabled
FROM pg_catalog.pg_event_trigger ORDER BY 1;
-- 4) ALTER SYSTEM 写进 postgresql.auto.conf 的设置（预期 0 行）
SELECT name, setting, sourcefile
FROM pg_catalog.pg_settings
WHERE sourcefile LIKE '%postgresql.auto.conf' ORDER BY 1;
-- 5) 扩展（预期只有 plpgsql）
SELECT extname, extversion, extnamespace::regnamespace
FROM pg_catalog.pg_extension ORDER BY 1;
-- 6) 所有 SECURITY DEFINER 函数（含 pg_catalog 等内建/系统 schema；正常库预期 0 行）
SELECT p.oid::regprocedure AS function, p.proowner::regrole AS owner, n.nspname
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef
ORDER BY 1;
-- 7) pg_hba 规则全表（预期 7 行，见下方逐条预期；多出 trust/0.0.0.0 行即后门）
SELECT rule_number, type, database, user_name, address, netmask, auth_method, options, error
FROM pg_catalog.pg_hba_file_rules
ORDER BY rule_number;
-- 8) 所有带 sourcefile 的设置（不只 postgresql.auto.conf；预期只有下方列出的镜像默认 15 项）
SELECT name, setting, source, sourcefile, sourceline
FROM pg_catalog.pg_settings
WHERE sourcefile IS NOT NULL
ORDER BY CASE WHEN sourcefile LIKE '%postgresql.auto.conf' THEN 1 ELSE 0 END,
         sourcefile, sourceline, name;
SQL
```

预期结果与异常处理：

- 第 2 条：`langfuse_app` 不应属于任何角色；除 PostgreSQL 19 预定义角色（如 `langfuse` 作为超级用户默认属于 `pg_monitor` 等）外不应有额外成员关系。其他角色授予的成员关系要用 `REVOKE <role> FROM langfuse_app GRANTED BY <授予者>` 才能撤销；重跑新版 `lf-db-init` 会自动逐授予者撤销并断言为 0，不为 0 直接失败退出。
- 第 6 条：预期 **0 行**。正常 Langfuse/PostgreSQL 19.0 库的内置函数也没有 SECURITY DEFINER，因此查询不再按对象 oid 范围排除内置/系统函数：被改写为 SECURITY DEFINER 的内置函数（例如 `pg_catalog.obj_description`）也会被这条查出；旧条件会漏掉这种改造（安全复查 W-5 实测）。若出现任意 schema（包括 `pg_catalog` 和 `public`）中属于超级用户或其他角色的 SECURITY DEFINER 函数，应用账号可能借它建角色/执行管理语句；先确认不是 Langfuse 正常对象，再 `DROP FUNCTION ...` 或改回 `SECURITY INVOKER`（被替换过的内置函数需恢复镜像默认定义）。
- 第 7 条：固定 digest 的 PostgreSQL 19.0 镜像在未手工改动 `pg_hba.conf` 时预期恰好 **7 行**（`local all all trust`、`host all all 127.0.0.1/32 trust`、`host all all ::1/128 trust`、`local replication all trust`、`host replication all 127.0.0.1/32 trust`、`host replication all ::1/128 trust`、`host all all all scram-sha-256`；`database`/`user_name` 显示为 `{all}`，`rule_number` 1–7，`error` 为空）。任何额外行（尤其是 `host all all all trust`/`host all all 0.0.0.0/0 trust`）或 `error` 非空都是后门/篡改：恢复镜像默认 `pg_hba.conf` 并 `SELECT pg_reload_conf()`（或重建容器，重启后生效），确认网络连接仍为 `scram-sha-256`。
- 第 8 条：预期只有 `/var/lib/postgresql/19/docker/postgresql.conf` 的 15 个镜像默认项：`autovacuum_worker_slots=16`、`DateStyle=ISO, MDY`、`default_text_search_config=pg_catalog.english`、`dynamic_shared_memory_type=posix`、`lc_messages=en_US.utf8`、`lc_monetary=en_US.utf8`、`lc_numeric=en_US.utf8`、`lc_time=en_US.utf8`、`listen_addresses=*`、`log_timezone=Etc/UTC`、`max_connections=100`、`max_wal_size=1024`、`min_wal_size=80`、`shared_buffers=16384`、`TimeZone=Etc/UTC`；不应出现 `postgresql.auto.conf` 行（见第 4 条），也不应出现其他 `sourcefile` 路径。直接改 `postgresql.conf` 会改变这里列出的 `setting`（或增加行）；与上述默认值不符或出现其他文件时检查该文件并移除多余/篡改设置，重启型参数需重建 `lf-db`。

如发现额外项，在同一超级用户会话中处理（删除前先确认不是 Langfuse 正常对象）：

```sh
# 在 psql 提示符内（交互、无密码）：
#   多余超级/管理角色：先检查其拥有的对象，再 REVOKE 或 DROP ROLE <name>;
#   多余成员关系：REVOKE <role> FROM <member> GRANTED BY <授予者>;（或重跑 lf-db-init；成员数不为 0 会失败）
#   多余事件触发器：DROP EVENT TRIGGER <name>;
#   多余 ALTER SYSTEM 设置：ALTER SYSTEM RESET <name>;  （或确认后 ALTER SYSTEM RESET ALL;）再 SELECT pg_reload_conf();（重启型参数需重建 lf-db）
#   非内置扩展：DROP EXTENSION <name>;  （有依赖时先检查 CASCADE 影响）
#   额外 SECURITY DEFINER 函数：确认后 DROP FUNCTION <name>(<args>); 或改回 SECURITY INVOKER
#   pg_hba/extra postgresql.conf 行：恢复镜像默认文件（删除篡改行）并 reload/重建 lf-db
#   确认曾被入侵：按上文导出数据到全新的四个卷和新项目名，停止使用旧卷
```

#### 4.4.3 轮换 MinIO root `LF_S3` 并检查多余用户、密钥和策略

1. 生成新的 `LF_S3` 并写入环境文件（不显示、不进入 argv/历史）：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_S3 --generate
```

2. 重建 MinIO 和相关初始化，使新 root 密码立即生效（数据卷保留）：

```sh
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps
# lf-minio 为 healthy，lf-minio-init 为 Exited (0)
```

3. 使用容器内继承的 root 环境变量通过 `MC_HOST_local` 调用 `mc`，不把密码放进参数、不写 `mc` alias 文件；列出并清理多余用户、访问密钥、服务账号、策略和匿名桶权限：

```sh
LF_MINIO_CONTAINER=$(LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps -q lf-minio)
lf_mc() {
  docker exec "$LF_MINIO_CONTAINER" sh -c \
    'MC_HOST_local="http://${MINIO_ROOT_USER}:${MINIO_ROOT_PASSWORD}@127.0.0.1:9000" exec mc "$@"' \
    sh "$@"
}
lf_mc admin user ls local
lf_mc admin user info local langfuse-app
lf_mc admin accesskey ls local --all
lf_mc admin user svcacct ls local langfuse-app
lf_mc admin group ls local
for g in $(lf_mc admin group ls local); do lf_mc admin group info local "$g"; done
lf_mc admin policy ls local
lf_mc admin policy info local langfuse-rw
lf_mc anonymous get local/langfuse
lf_mc admin config get local
lf_mc replicate ls local/langfuse || true
lf_mc ls local
# 任何不是预期 langfuse-app / langfuse-rw 的用户、访问密钥、服务账号、组、策略或匿名权限都删除：
lf_mc admin accesskey remove local <多余访问密钥>
lf_mc admin user svcacct remove local <svcacct-access-key>
lf_mc admin group rm local <组> langfuse-app
lf_mc admin group rm local <多余组>
lf_mc admin user remove local <多余用户>
lf_mc admin policy detach local <多余策略> --user langfuse-app
lf_mc admin policy remove local <多余策略>
lf_mc anonymous set none local/langfuse
```

注意：

- **STS 临时凭据必须用 `sts-revoke` 删除**：`langfuse-app` 可通过 AssumeRole 取得最长 365 天的临时凭据，它显示为 `sts: true`，但普通 `mc admin accesskey remove` 会报 `service account is not found` 且凭据继续有效。`lf-minio-init.sh` 更新密码后已自动执行 `mc admin accesskey sts-revoke local langfuse-app --all`；手工盘点/清理时也必须使用它，并重跑 `up`/`lf-minio-init` 后再用 `admin accesskey ls local --all` 确认没有 `sts: true` 残留。
- **必须检查用户组**：旧 root 可能把 `langfuse-app` 加入挂有 `consoleAdmin` 等管理策略的组，此时 `admin user ls` 仍只显示用户的直接策略 `langfuse-rw`，但受限账号会获得管理权限。`lf-minio-init.sh` 会用 JSON 精确核对并自动移除 `langfuse-app` 的所有组成员关系和 `langfuse-rw` 之外的多余直接策略（无法清理或最终状态不符时非 0 退出）；手工盘点时用 `admin group ls`/`admin group info` 核对每个组的成员和策略（预期没有任何组包含 `langfuse-app`），并检查 `admin user info` 没有 `langfuse-rw` 之外的直接策略。
- 实测在策略加入 Deny 前由受限账号创建的额外访问密钥/服务账号，在随后轮换 `LF_S3_APP`（重跑 `lf-minio-init` 更新用户密码）后仍然有效，必须用上面的 `admin accesskey ls --all` 和 `admin user svcacct ls` 逐项核对并删除；升级旧卷时不能只换密码。
- `admin config get` 输出外部登录/LDAP、通知（webhook 等）等服务端配置（固定版本 `mc` 没有 `admin replication` 子命令，实测应使用 `mc replicate ls local/langfuse` 查看桶复制规则），`lf_mc ls local` 用于查看其他桶。发现非默认配置或未知桶/复制规则时先调查并移除；这些项尚未做自动化校验/真实后门验证，列入第 6 节已知问题。

4. 可选轮换 `LF_S3_APP`（生成新值、重建 MinIO 初始化并重连 Web/Worker）；`lf-minio-init` 会更新用户密码、执行 `admin accesskey sts-revoke local langfuse-app --all` 并移除 `langfuse-app` 的所有组成员关系。轮换后再次运行上一步的 `lf_mc admin accesskey ls local --all`、`admin accesskey sts-revoke` 检查和 `admin group ls`/`group info`，确认除 `langfuse-app` 自身凭据外没有旧密钥、STS 或组后门残留：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_S3_APP --generate
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
```

5. 可选轮换 `LF_CLICKHOUSE`（旧环境曾把它给旧 Web/Worker 的 ClickHouse `default` 用户使用；升级后 `default` 用户已移除，它只是受限 `langfuse_app` 的密码，管理账号 `langfuse_admin` 仅本机回环且每次容器启动随机密码。更换后 `lf-clickhouse` 入口脚本会幂等更新应用账号密码和授权，不删除账号）：

```sh
./llmops/langfuse/lf-set-secret.sh deploy/compose/.env.langfuse LF_CLICKHOUSE --generate
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc up -d --wait
```

#### 4.4.4 检查 ClickHouse 多余用户和可疑表引擎

升级旧卷（旧 Web/Worker 曾以无密码/共享凭据使用 ClickHouse `default`）后，除 4.4.1–4.4.3 外还必须盘点 ClickHouse。新配置移除了 `default` 用户；唯一管理账号 `langfuse_admin` 只能从容器本机回环连接、密码每次容器启动随机生成（仅在该容器内 `/tmp/lf-clickhouse-admin-password`，600），应用 Web/Worker 仍使用受限 `langfuse_app`/`LF_CLICKHOUSE`。旧卷中由旧账号预埋的 SQL 用户、URL/File/Distributed/S3 等引擎表不会因升级自动删除，必须列出并处理。

```sh
CH_C=$(LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc ps -q lf-clickhouse)
lf_ch() {
  docker exec "$CH_C" sh -c \
    'CLICKHOUSE_USER=langfuse_admin CLICKHOUSE_PASSWORD="$(cat /tmp/lf-clickhouse-admin-password)" exec clickhouse-client "$@"' \
    sh "$@"
}
lf_ch --query "SHOW USERS FORMAT TSV"
lf_ch --query "SELECT database, name, engine, create_table_query FROM system.tables WHERE database NOT IN ('system', 'information_schema', 'INFORMATION_SCHEMA') AND engine NOT LIKE '%MergeTree%' AND engine NOT IN ('View', 'MaterializedView', 'LiveView') ORDER BY database, name FORMAT Vertical"
lf_ch --query "SELECT database, name, engine, create_table_query FROM system.tables WHERE database NOT IN ('system', 'information_schema', 'INFORMATION_SCHEMA') AND engine IN ('View', 'MaterializedView', 'LiveView') ORDER BY database, engine, name FORMAT Vertical"
lf_ch --query "SELECT name, origin, create_query FROM system.functions WHERE origin = 'SQLUserDefined' ORDER BY name FORMAT Vertical"
lf_ch --query "SELECT name, origin, create_query FROM system.functions WHERE origin != 'System' ORDER BY origin, name FORMAT Vertical"
```

预期：

- `SHOW USERS` 只应有 `langfuse_admin` 和 `langfuse_app`（不应有 `default` 或任何旧/未知用户）。任何额外用户都是后门，确认后以管理员执行 `DROP USER IF EXISTS <name>`。
- 可疑表查询预期 **0 行**：Langfuse 正常表都在 `default` 库且引擎为 MergeTree 系列或视图。出现 `URL`、`File`、`Distributed`、`Executable`、`Merge`、`Buffer`、`S3`、`MySQL`、`PostgreSQL`、`Kafka`、`MongoDB`、`Redis`、`ODBC`、`SQLite`、`Null`、`Set`、`Log` 等引擎的表（特别是 `ENGINE=URL('http://127.0.0.1:8123/...')` 指向本机 HTTP 接口的预埋表）必须调查来源，确认后 `DROP TABLE <db>.<table>`（或 `DETACH TABLE <db>.<table> PERMANENTLY` 后移走数据）；不要保留。
- 视图/物化视图清单（第三条查询）会列出所有非系统库中的 `View`/`MaterializedView`/`LiveView` 及完整 `create_table_query`：固定版本 Langfuse 4.101.0 的基线只有 `default` 库的 3 个视图（`analytics_traces`、`analytics_observations`、`analytics_scores`）和 6 个物化视图（`billable_events_observations_mv`、`billable_events_scores_mv`、`billable_events_topic_facet_summaries_mv`、`billable_events_traces_mv`、`events_core_mv`、`topic_assignments_by_trace_mv`），且定义中不带 `DEFINER`/`SQL SECURITY DEFINER`。任何额外视图、物化视图、`LiveView`、其他数据库中的对象、或带 `DEFINER`/`SQL SECURITY DEFINER` 的定义都必须调查来源，确认后 `DROP VIEW <db>.<name>` / `DROP TABLE <db>.<name>`（物化视图同样用 `DROP TABLE` 或 `DETACH TABLE ... PERMANENTLY`）；旧卷预埋的物化视图即使不报错也会继续复制新写入的数据，不能保留。`analytics_*` 视图若缺失或被改写也应按 Langfuse 迁移基线核对。
- SQL 用户自定义函数（第四条查询）预期 **0 行**：固定 digest 的 ClickHouse 26.11.25 已实测存在 `system.functions.origin` 列（枚举 `System`/`SQLUserDefined`/`ExecutableUserDefined`/`WasmUserDefined`）和 `create_query` 列，`WHERE origin = 'SQLUserDefined'` 可正常查询并列出 `CREATE FUNCTION ... AS ...` 定义。出现任何 SQL 函数（或其他非 `System` 的 `ExecutableUserDefined`/`WasmUserDefined` 函数，第五/六条查询合并列出）必须调查来源，确认后 `DROP FUNCTION <name>`；旧卷预埋函数可能被应用借调用或读取，不能保留。
- 旧版本 F-9 曾使用无密码 `default` + `access_management=1`，旧卷预埋的 URL 表可借应用账号 INSERT 向 `http://127.0.0.1:8123/` 发 `CREATE USER`/`GRANT` 提权。新配置下 `default` 已移除、`langfuse_admin` 有随机密码且仅回环，URL 表请求不带管理员凭据会被拒绝/认证失败，不能提权；删除预埋表后 `langfuse_app` 应用读写正常。实测见 5.2。
- 如确认旧 ClickHouse 卷曾被入侵，除清理上述对象外，仍应优先按 4.4.2 的说明把数据导出到全新卷/新项目。

### 4.5 回滚步骤（完整命令与核对）

回滚**不能只换回旧配置**：新配置已把数据库对象所有权转给 `langfuse_app`、把 MinIO root 用户名改为 `langfuse-admin`、并创建了 ClickHouse 专用账号。直接换回旧配置而不恢复卷会混用新旧账号/所有权；必须按下述顺序用升级前备份恢复到**新的项目名**和**四个全新空卷**，**保留且不覆盖原项目卷**。

回滚前确认已记录：`PROJECT`（原 Compose 项目名）、`ENV_BACKUP`（4.1 第 1 步在 `init-langfuse`/升级前备份的旧 10 键 `.env.langfuse`，600）、`VOLUME_BACKUP`（4.1 第 4 步的四个 `.tgz` 和 `SHA256SUMS`，700 目录）。旧配置未加固且使用超级用户/旧 MinIO root/ClickHouse `default`，**只能临时使用**、保持回环绑定，不要对外开放，并安排尽快重新升级。

1. 用**新版和当前环境文件**停止全部 Langfuse 服务并确认没有容器在运行（原项目四个卷保持不动）：

```sh
export PROJECT=sovereignai-opc   # 原项目名
export ENV_BACKUP="$HOME/sovereignai-langfuse-backups/${PROJECT}-env-..."
export VOLUME_BACKUP="$HOME/sovereignai-langfuse-backups/${PROJECT}-volumes-..."
LLMOPS_LANGFUSE=1 ./llmops/stack.sh opc stop \
  langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse
for s in langfuse lf-worker lf-db lf-db-init lf-redis lf-minio lf-minio-init lf-clickhouse; do
  ids=$(docker ps -q --filter "label=com.docker.compose.project=${PROJECT}" \
    --filter "label=com.docker.compose.service=${s}")
  [ -z "$ids" ] || { echo "still running: $s ($ids)" >&2; exit 1; }
done
echo "all Langfuse containers stopped for ${PROJECT}"
```

2. 核对备份的 sha256、文件列表和归档内容（不要跳过；备份含敏感数据，目录应 700、文件应 600）：

```sh
ls -la "$ENV_BACKUP" "$VOLUME_BACKUP"
if command -v sha256sum >/dev/null 2>&1; then
  ( cd "$VOLUME_BACKUP" && sha256sum -c SHA256SUMS )
else
  ( cd "$VOLUME_BACKUP" && shasum -a 256 -c SHA256SUMS )
fi
for v in lf-v4-pg19 lf-v4-redis lf-v4-clickhouse lf-v4-minio; do
  tar tzf "$VOLUME_BACKUP/${PROJECT}_${v}.tgz" >/dev/null || { echo "bad archive: $v" >&2; exit 1; }
done
```

3. 用**新的项目名**恢复到四个全新空卷并准备旧环境文件副本（600）；脚本会校验 sha256/`tar tzf`、拒绝覆盖已有卷或同项目、在仓库外新建 700 目录、失败时只清理本次创建的新卷和目录：

```sh
export NEW_PROJECT="${PROJECT}-rollback-$(date -u +%Y%m%d%H%M%S)"
export RESTORE_DIR="${HOME}/sovereignai-langfuse-backups/${NEW_PROJECT}-env"
./llmops/langfuse/lf-restore.sh "$NEW_PROJECT" "$VOLUME_BACKUP" "$ENV_BACKUP" "$RESTORE_DIR"
```

`$RESTORE_DIR/.env.langfuse` 是备份的旧 10 键环境文件（600），`$RESTORE_DIR/.env` 是当前基础 `.env` 的副本（600）；原项目四个卷和原项目容器/网络不被修改。脚本会为每个新卷写入本次运行的唯一标签 `com.sovereignai.restore.run` 并在建卷后核对归属：并发使用同一新项目名的另一恢复会因标签不匹配被拒绝，且失败只清理本次已确认创建的卷与目录；INT/TERM/HUP 信号也会清理本次创建的卷和恢复目录。

4. 切到旧版本（升级前基线 `3e0ddaa`）并用**新项目名**和旧环境文件启动（旧配置仅供临时回滚验证，只绑定回环）：

```sh
OLD_COMMIT=3e0ddaa68e8985037eb901cd36303f36d1341274
OLD_DIR=$(mktemp -d /tmp/sovereignai-langfuse-old.XXXXXX)
git archive "$OLD_COMMIT" | tar -x -C "$OLD_DIR"
export LLMOPS_ENV_FILE="$RESTORE_DIR/.env"
export LLMOPS_PROJECT_NAME="$NEW_PROJECT"
export LF_PORT=3000   # 若 3000 被占用，改成空闲回环端口
# 隔离演练或避免触碰共享模型卷时使用自有模型卷（正常已有部署可沿用现有模型卷）
export LLMOPS_MODEL_VOLUME="${NEW_PROJECT}-models"
docker volume create "$LLMOPS_MODEL_VOLUME" >/dev/null
(cd "$OLD_DIR" && LLMOPS_LANGFUSE=1 sh llmops/stack.sh opc up -d --wait langfuse lf-worker lf-db lf-redis lf-clickhouse lf-minio)
(cd "$OLD_DIR" && LLMOPS_LANGFUSE=1 sh llmops/stack.sh opc ps)
# 预期六个服务 Up/healthy（旧版无初始化任务）；旧 Web 只监听 127.0.0.1:${LF_PORT}
```

5. 核对数据与登录（全部只读核对；不要把密码放在命令行参数或历史里）：

```sh
DB_C=$(docker ps --filter "label=com.docker.compose.project=${NEW_PROJECT}" \
  --filter "label=com.docker.compose.service=lf-db" --format '{{.Names}}')
# 表数量（基线旧库约 107 张 public 表）、Prisma 迁移记录数
docker exec "$DB_C" psql -U langfuse -d langfuse -XAt -c \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';"
docker exec "$DB_C" psql -U langfuse -d langfuse -XAt -c \
  "SELECT count(*) FROM public._prisma_migrations;"
# 提示词记录与旧 prompt 可读（v4 的 Postgres 没有 traces 表，追踪记录看 ClickHouse）
docker exec "$DB_C" psql -U langfuse -d langfuse -XAt -c \
  "SELECT count(*) FROM public.prompts; SELECT name FROM public.prompts ORDER BY 1;"
# 旧 MinIO 桶对象数量
MINIO_C=$(docker ps --filter "label=com.docker.compose.project=${NEW_PROJECT}" \
  --filter "label=com.docker.compose.service=lf-minio" --format '{{.Names}}')
docker exec "$MINIO_C" sh -c \
  'MC_HOST_local="http://${MINIO_ROOT_USER}:${MINIO_ROOT_PASSWORD}@127.0.0.1:9000" mc ls --recursive local/langfuse | wc -l'
# 旧 ClickHouse 表仍在且可读（v4 用 events_full/events_core；旧 traces/observations 表可为空）
CH_C=$(docker ps --filter "label=com.docker.compose.project=${NEW_PROJECT}" \
  --filter "label=com.docker.compose.service=lf-clickhouse" --format '{{.Names}}')
docker exec "$CH_C" clickhouse-client --query \
  "SELECT 'events_full', count() FROM default.events_full UNION ALL SELECT 'schema_migrations', count() FROM default.schema_migrations FORMAT TSV"
```

网页登录与旧数据回读：也可在浏览器打开 `http://127.0.0.1:${LF_PORT:-3000}`，用旧环境文件里的 `admin@example.org` / `LF_PASSWORD` 登录（密码只输入浏览器，不放命令行/历史）。下面的只读 Python 检查从旧环境文件读取项目 API 密钥，不打印凭据，确认旧 prompt 可通过 API 读回：

```sh
PROMPT_NAME=$(docker exec "$DB_C" psql -U langfuse -d langfuse -XAt -c \
  "SELECT name FROM public.prompts ORDER BY 1 LIMIT 1;")
python3 - "$RESTORE_DIR/.env.langfuse" "$PROMPT_NAME" <<'PY'
import base64, json, os, pathlib, sys, urllib.parse, urllib.request
env = {}
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        env[key] = value
port = os.environ.get("LF_PORT") or env.get("LF_PORT", "3000")
base = f"http://127.0.0.1:{port}"
token = base64.b64encode(
    f"pk-lf-{env['LF_PUBLIC']}:sk-lf-{env['LF_SECRET']}".encode()
).decode()
request = urllib.request.Request(
    base + "/api/public/v2/prompts/" + urllib.parse.quote(sys.argv[2], safe="") + "?label=latest",
    headers={"Authorization": "Basic " + token},
)
with urllib.request.urlopen(request, timeout=10) as response:
    payload = json.load(response)
print("prompt readable:", payload["name"])
assert payload.get("prompt"), "restored prompt has no content"
PY
```

网页登录流程（CSRF + credentials 登录 + session 校验；不打印密码）：

```sh
python3 - "$RESTORE_DIR/.env.langfuse" <<'PY'
import http.cookiejar, json, os, pathlib, sys, urllib.parse, urllib.request
env = {}
for line in pathlib.Path(sys.argv[1]).read_text().splitlines():
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        env[key] = value
port = os.environ.get("LF_PORT") or env.get("LF_PORT", "3000")
base = f"http://127.0.0.1:{port}"
cookies = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                     urllib.request.HTTPCookieProcessor(cookies))
def request(method, path, data=None, headers=None):
    req = urllib.request.Request(base + path, data=data, headers=headers or {}, method=method)
    with opener.open(req, timeout=20) as response:
        return response.status, response.read()
status, html = request("GET", "/")
assert status == 200 and b"<html" in html.lower()
status, body = request("GET", "/api/auth/csrf")
csrf = json.loads(body)["csrfToken"]
form = urllib.parse.urlencode({
    "email": "admin@example.org",
    "password": env["LF_PASSWORD"].strip(),
    "csrfToken": csrf,
    "callbackUrl": base + "/",
}).encode()
status, _ = request("POST", "/api/auth/callback/credentials", data=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
assert status == 200
status, body = request("GET", "/api/auth/session")
session = json.loads(body)
assert session.get("user", {}).get("email") == "admin@example.org"
print("web login ok:", status, session["user"]["email"])
PY
```

6. 保留原卷并安排重新升级：

- 原项目 `${PROJECT}` 的四个卷保持停止状态，不删除、不执行 `down --volumes`、不被本次恢复覆盖；回滚出的 `${NEW_PROJECT}` 及 `$RESTORE_DIR` 只用于临时验证/回退，保留到确认无需对照为止。
- 旧版本未加固（数据库超级用户 `langfuse`、MinIO root 管理员、ClickHouse 共享 `default`，仍使用旧 10 键环境文件），只能在回环端口临时使用，不要对外提供服务；请立即安排按本手册重新升级（重新执行 4.1 备份 → `init-langfuse` → 停止 → 4.2 启动 → 4.3 验证 → 4.4 轮换旧管理员凭据与后门检查）。
- 验证完毕后停止回滚项目（保留其卷用于对照）：

```sh
(cd "$OLD_DIR" && LLMOPS_LANGFUSE=1 sh llmops/stack.sh opc stop \
  langfuse lf-worker lf-db lf-redis lf-clickhouse lf-minio)
```

### 4.6 幂等性说明

- `init-langfuse` 遇到 `.env.langfuse` 为符号链接时拒绝并以非 0 退出，不替换链接也不改目标（需先解除链接或改用 `lf-set-secret.sh` 更新真实目标）；对已有完整 12 键文件是只读无操作（仅收紧权限为 600）；对旧 10 键文件只追加缺失的 `LF_DB_APP`、`LF_S3_APP`（补末尾换行、原子替换）；缺少其他既有键会报错停止且不改写，不会轮换已有 `LF_DB`/`LF_S3`/其他凭据；旧卷存在且整个 `.env.langfuse` 缺失时拒绝生成新密钥（不会覆盖/新建假凭据）。`init-langfuse` 不使用 `lf-set-secret.sh` 的 `<env>.lock`，两者同时运行或与手工编辑并发时可能丢失一次更新，请串行执行。
- `stack.sh` 的 `init`、`init-db`、`init-langfuse`、`opc`/`enterprise` 命令以及备份/恢复脚本都会先执行 `docker info` 确认 Docker 可连接；不可用时非 0 退出且不修改环境文件或备份/恢复目录。`init-langfuse` 和 `advanced`/`unified` 的 `up` 未显式设置项目名时按默认项目名 `sovereignai-opc` 检查旧卷；旧卷存在而环境文件缺失、为空或缺键时拒绝生成/继续，不会自动补键原地升级。检查旧卷时只有 `docker volume inspect` 明确返回 `no such volume`/`No such volume` 才视为不存在，其他 inspect 错误一律非 0 停止且不修改任何文件。
- `lf-db-init`、`lf-minio-init` 可重复运行：角色/用户密码按当前环境变量更新，所有权/策略/桶保持幂等，不删除数据；`lf-minio-init` 每次运行都会把 `langfuse-app` 的直接策略收敛为仅 `langfuse-rw`，并移除其所有组成员关系（JSON 解析/清理失败则非 0 退出）；`lf-clickhouse` 入口脚本每次启动幂等更新 `langfuse_app` 并授权，已有数据表保持不动。
- `lf-db-init` 的两次 `psql` 会话都会取得同一个 PostgreSQL advisory lock，串行化并发初始化；会话异常退出时 PostgreSQL 自动释放锁。初始化会话设置 `lock_timeout=10000`：若应用账号或其他会话先占住 advisory lock 721148041，初始化最多等待 10 秒后明确报 `lock timeout` 并以非 0 退出（不误报成功，也不按 catalog 竞争重试）。`PGOPTIONS` 固定 `-c role=none` 等参数，应用账号修改库级默认 `role`/`search_path`/只读/超时不会阻断初始化或手册核对查询；对仍可能出现的 catalog 并发更新错误（`tuple concurrently updated`/序列化冲突）自动重试幂等语句（见 5.2 实测）。
- 升级后新增的写入不会自动出现在回滚项目中：回滚恢复的是升级前卷备份，升级后新写入的数据随备份恢复而回退，回滚前确认可接受。不要用 `down --volumes` 代替备份/恢复。
- 数据库超级用户 `langfuse` 在升级后仍保留，必要情况下具有读取应用对象的能力；生产回滚仍建议按完整卷备份恢复，避免新旧所有权和账号配置混用。
- 备份文件包含数据库、对象存储数据与 Langfuse 密钥，应按敏感数据保护，不提交到仓库。

## 5. 实测记录

以下结果均在 linux/arm64、Docker 29.10.2、Docker Compose v5.8.1、`images.lock.env` 固定摘要镜像和合成随机凭据下，于隔离的临时 Compose 项目、独立数据卷、回环端口和临时目录中实测；未读取真实密钥或真实数据，结束后只按记录的自家资源名称/标签清理自建容器、卷、网络和临时目录（未执行 prune，未按名称删除他人容器/卷，未改动其他项目或共享资源）。

### 5.1 旧数据卷升级、备份与回滚结果

| 步骤 | 结果 |
| --- | --- |
| 旧卷基线（`3e0ddaa`） | 六个服务未加固（`lf-db` root 入口、无 `cap_drop`/`no-new-privileges`、旧默认凭据）；写入合成 prompt 与 OTLP generation 可读回；旧库 107 张 `public` 表、`_prisma_migrations` 536、`prompts` 1、`events_full` 1、`schema_migrations` 124、MinIO 对象 1。 |
| 环境文件备份与 `init-langfuse` | 旧 10 键 `.env.langfuse` 备份权限 600；`init-langfuse` 仅追加 `LF_DB_APP`、`LF_S3_APP`，原 10 键逐字节保留，文件 600；缺少既有必需键时报错且不改写；旧卷存在而整个文件缺失时拒绝生成新密钥。 |
| 卷备份与恢复 | `lf-backup.sh` 创建 700 目录、四个 600 归档和 `SHA256SUMS`，`sha256sum -c` 与 `tar tzf` 全部通过；拒绝覆盖已有备份和仓库内路径；`lf-restore.sh` 用新项目名建四个带唯一标签的新卷、700 目录和 600 旧 10 键环境文件（与备份逐字节一致），原项目卷未改；并发/信号场景只清理本次已确认资源。 |
| 升级 | 同一项目同一四卷启动六服务为 healthy/running、两初始化任务退出 0；六服务非 root、`CapDrop=["ALL"]`、`CapAdd=null`、`no-new-privileges`，`/proc/1/status` 的 `CapEff=0`/`CapBnd=0`/`NoNewPrivs=1`；Web/Worker 不持有管理员凭据；旧 prompt（`?label=latest`）与旧 OTLP observation 可读，升级后新写入可读；107 张 `public` 表归 `langfuse_app`，MinIO 受限账号可读旧对象且管理操作被拒。 |
| 轮换与盘点 | 交互 `psql \password` + `lf-set-secret --prompt` 后 `up`，旧数据库超级用户密码从另一容器认证失败、新密码成功；MinIO root 轮换后旧 root/旧 STS 失效，`LF_S3_APP` 轮换后旧值失效且新 `sts-revoke` 生效；组与多余策略、ClickHouse `default` 与预埋对象盘点符合 4.4 预期。 |
| 回滚 | 按 4.5 用新项目名和旧环境文件启动旧版本六服务 healthy；107 表、`_prisma_migrations` 536、`prompts` 1、`events_full` 1、`schema_migrations` 124、MinIO 对象 1 与备份一致；旧 prompt API 200、旧 observation 200，升级后新写入请求返回 404；旧版网页登录 session 成功；随后停止回滚项目并清理自家资源。 |

### 5.2 安全复查与修复验证结果

- **F-1/F-7/F-8（PostgreSQL 19.0）**：应用账号预置库级 `role`、`search_path`、只读/超时默认值、角色成员关系和假 `public.pg_roles` 视图后重跑 `lf-db-init` 均返回 0，未产生越权角色、成员关系清零、库级/角色级设置重置、应用不能连接 `postgres`/`template1`；应用密码不出现在初始化命令参数或 PostgreSQL 错误日志；`lf-db-init` 在使用 `PGOPTIONS=-c role=none` 等固定参数下可抵御应用账号并发 `ALTER DATABASE SET role` 竞争（重试后连续多次成功）。
- **F-9 / M-1 / W-1（真实固定摘要容器）**：ClickHouse `default` 用户已移除、`langfuse_admin` 仅回环且密码每次启动随机生成；`langfuse_app` 仅保留约定的 `default.*` 最小权限和只读 `system.parts`，即使应用账号已拥有依赖对象（视图），重启与密码轮换仍成功，旧密码被拒、新密码可用，额外授予在重启后被收回；MinIO 旧卷中多余的直接策略和组成员关系（包括含冒号、空格、`*`、引号/转义字符的组名）会被新 `lf-minio-init` 用 JSON 解析清理为仅 `langfuse-rw` 策略并移除全部组成员关系，应用桶 put/get/rm/list 正常，创建访问密钥/服务账号/管理命令被拒；无法解析或清理时以非 0 退出不报成功。
- **LF-N1..LF-N5**：回滚项目名原文命令生成合法名称并恢复成功；STS 撤销、旧 root 与旧应用密钥失效；数据库多级授予、特殊角色和内置 `SECURITY DEFINER` 函数盘点均能检出（W-5：去掉对象 oid 过滤后，真实 PG19 正常库 0 行，被改写为 `SECURITY DEFINER` 的 `pg_catalog.obj_description` 会被新查询检出而旧条件漏掉）；ClickHouse 旧卷预埋 URL 表、视图/物化视图与 SQL UDF 可被新盘点查询列出（W-6：固定 ClickHouse 26.11.25 的 `system.functions.origin`/`create_query` 可用，基线为 3 个 `analytics_*` 视图与 6 个物化视图）；Docker 不可连/旧卷保护/默认项目名 `sovereignai-opc` 检查与 `docker volume inspect` 错误关闭（W-2/W-3）均通过假 docker 单测。
- **W-4 / L-1 / L-10**：真实 PG19 中应用账号占住 `langfuse` 库 advisory lock 721148041 时，`lf-db-init` 在约 10 秒内报 `lock timeout` 并以非 0 退出，放锁后恢复成功；并发初始化在 catalog 竞争重试下成功。
- **W-7**：`lf-set-secret.sh` 在 `--prompt` 隐藏输入阶段收到 TERM/HUP/KILL 后锁由内核自动释放，随后 `--generate` 立即成功；并发修改 4 个键无丢失；旧版本遗留的 `<env>.lock` 目录和活跃锁超时都会给出明确非 0 提示；`init-langfuse` 不共享该锁，文档已注明需串行执行。
- **W-8（真实隔离 Langfuse 栈 + 基线对照）**：解除 `langfuse_app` 缺少 `SELECT ON system.parts` 导致的 worker 每分钟 `ACCESS_DENIED` 报错（补授权后连续多个周期无错误、event propagation 任务正常完成）；旧式 `/api/public/ingestion` 的 HTTP 207 在加固版与基线 `3e0ddaa` 上返回逐项相同的 `status:400` 错误（Langfuse 4.101.0 默认 `LANGFUSE_MIGRATION_V4_WRITE_MODE=events_only`，仅接受 score 事件），非本加固引入也非数据丢失，OTLP 写入约 3 秒内可读回，score 事件被接受；详见第 6 节已知问题。
- **W-9**：手册 4.4.2/4.4.4 盘点查询、ClickHouse 管理密码在 `preprocessed_configs/users.xml`（0640）中的说明、MinIO 复制盘点命令、`init-langfuse` 拒绝符号链接、`LLMOPS_AGENT=1` 警告中的预设行为说明均已更新并由单测覆盖。
- **D-1 / 持久化**：`lf-clickhouse` `pids_limit=1024` 在全新卷约 32 分钟持续写入/重启（峰值约 298/1024）和旧卷约 15 分钟持续写入/重启（峰值约 334/1024）下保持 healthy、exec/查询 0 失败，重启后数据与账号配置保持。
- **自动化检查与浏览器**：全量单元测试、隔离临时环境下的 `guardrails-check`（6 PASS）/`l3-check`（3 PASS）/`kya-check`（13 PASS）、`sh -n`/`dash -n`、`python3 -m compileall`、`git diff --check` 通过；在隔离 Langfuse 栈上用无头浏览器用合成管理员账号登录并打开一条 OTLP trace 详情页，页面显示该 trace 名称/ID（截图与临时日志仅保存在临时目录并在结束后清理，不提交仓库）。

### 5.3 未完成的本轮完整栈验证

完整 OPC 栈需要自有模型卷中已存在配置的本地聊天模型（默认 `qwen3.5:2b`，四个 OPC 模型合计约 9 GB 下载量）才能运行 `langfuse-smoke` 网关到 Langfuse 链路；本次环境 Docker 可用内存约 8.2 GB 且同时有其他工作负载，未下载模型、未使用共享模型卷，因此完整 OPC 栈与 `langfuse-smoke` 未在本轮执行，留待具备模型下载条件与足够内存的环境补测（隔离 Langfuse 栈的无头浏览器登录与 trace 页面验证见 5.2）。

## 6. 未验证项与剩余风险

- **本轮修复范围**：LF-N1 至 LF-N5 与 L-1 至 L-10 已修复并测试（实测见 5.2），但**没有消除**需部署方书面接受的剩余风险：`langfuse_app` 仍可用其正常应用权限读取、修改、删除追踪数据（PostgreSQL 应用库和 ClickHouse `default.*` 数据）；没有 TLS/KMS；PostgreSQL libxml2 漏洞仍未修复。这些风险需部署方书面接受后才能上线。
- **STS 仍可在持有当前 `LF_S3_APP` 时重新签发**：`lf-minio-init.sh` 会在每次轮换/初始化时用 `sts-revoke --all` 撤销旧 STS，固定版本 MinIO 的策略也不支持拦截 `sts:AssumeRole`；因此拿到当前 `LF_S3_APP` 的攻击者仍可再次 AssumeRole 取得临时凭据（最长 365 天），直到下次轮换/初始化撤销或 root 轮换。轮换 `LF_S3_APP` 后务必重跑 `up`/`lf-minio-init` 并确认 `admin accesskey ls local --all` 无 `sts: true`；彻底禁止需要 MinIO 版本/网络/身份层进一步限制。
- **备份未加密且默认与环境文件备份同目录**：`lf-backup.sh` 生成的四个 `.tgz` 没有加密，手册 4.1 的环境文件备份与卷备份默认都放在 `${HOME}/sovereignai-langfuse-backups` 下；拿到该目录或其副本的人同时拥有数据与 `LF_ENCRYPTION`/`LF_SALT` 等密钥，`SHA256SUMS` 只能发现损坏、不能防篡改。建议分开存放（环境文件/密钥与卷备份不同介质/位置）、对归档加密并离线保管密钥，限制目录访问；本轮未改变归档加密格式。
- **MinIO 外部登录/通知/桶复制等后门未自动验证**：旧 root 可能配置了外部身份登录（LDAP/OIDC）、通知 webhook、桶复制、额外桶或配置项；4.4.3 已给出 `lf_mc admin config get local`、`lf_mc replicate ls local/langfuse`、`lf_mc ls local`、`admin group ls/info`、`admin user info`、`admin accesskey ls --all` 和 `sts-revoke` 等人工盘点/清理命令，`lf-minio-init.sh` 会自动撤销 STS 并移除 `langfuse-app` 的组关系，但外部登录/通知/复制等配置未做自动化真实后门验证，需人工逐项核对；旧 root 改名后其遗留访问密钥不再有权限，但 `admin accesskey ls` 也列不出来（已实测）。确认旧环境曾被入侵时仍应迁移到全新卷/重新初始化 MinIO。
- 仅在 linux/arm64 上做了实际运行验证；linux/amd64 运行时未验证（镜像索引已锁定，需在 amd64 目标上重复本文件的启停、账号、升级和回滚检查）。自定义 ClickHouse 入口脚本/健康检查、LF-N2 真实 STS/组撤销、LF-N3 真实 PG19 成员/盘点、LF-N4 URL 表验证均在 linux/arm64 实测，未在 amd64 重做。
- 完整隔离演练已跑通 Langfuse 六服务+两初始化任务、旧卷升级、备份回滚、HTTP 网页登录与数据核对；未启动 LiteLLM/Ollama 完整 OPC 栈，未执行 `langfuse-smoke` 网关到 Langfuse 链路（需要本地模型；本轮不触碰共享模型卷），也未做真实浏览器 DOM 级渲染检查；这些需在具备模型/完整 OPC 的环境补测。
- 资源限制已对 `lf-clickhouse` `pids_limit` 做 32 分钟持续写入/重启和旧卷 15 分钟持续写入验证（5.2 节）；未做高并发大批量导入、内存 OOM 或 CPU 饱和压力测试；Langfuse Web/Worker 未设置只读根文件系统（Next.js 等可能需要可写目录）。
- MinIO root 和 PostgreSQL 引导超级用户凭据仍存在于对应服务端容器和一次性初始化任务的环境变量中（这是初始化和升级所必需），但没有提供给 Web/Worker；容器被攻破时这两个服务端的凭据仍是高价值目标，需结合网络隔离、文件权限和密钥管理使用。
- **旧式 `/api/public/ingestion` 在 Langfuse 4.101.0 默认 `events_only` 模式下不接受 trace/generation 事件（安全复查 W-8）**：当前加固配置与基线 `3e0ddaa` 旧配置实测返回完全相同的 HTTP 207，但响应体 `successes:[]`，非 score 事件在 `errors[]` 中为 `status:400`、`Event type "trace-create"/"generation-create" ... is not accepted ... when LANGFUSE_MIGRATION_V4_WRITE_MODE is events_only. This endpoint only accepts score events`。这是上游 Langfuse 4.101.0 默认写模式的行为，不是本加固引入，也不是数据丢失（被拒事件没有写入 ClickHouse，`events_full`/`observations` 计数不增加；`score-create` 返回 `successes:[{status:201}]`；两个 OTLP 写入各约 3 秒内可在 v2 API 读回）。旧式 ingestion 只适合发送 score；trace/observation 应升级 SDK 或改用 `POST /api/public/otel/v1/traces`。若确需临时兼容旧 SDK，需按上游提示在 web 和 worker 同时设置 `LANGFUSE_MIGRATION_V4_WRITE_MODE=dual` 后重新部署（本加固未验证 dual 模式双写一致性，需自行评估）；v1 `/api/public/traces/<id>` 在 events_only 模式返回 404。排查 ingestion 不能只看 HTTP 207，必须检查响应体 `successes`/`errors`。
- ClickHouse 应用连接使用专用最小权限账号 `langfuse_app`（仅 `default.*` 表级 DDL/DML + 只读 `system.parts`），无密码 `default` 已移除；`langfuse_admin` 是仅本机回环、每次容器启动随机密码的独立管理账号（密码存在于容器进程环境/容器内 `/tmp/lf-clickhouse-admin-password` 600，属于容器信任边界）。但应用账号仍有 `default` 库内的 DDL 权限（迁移所需），被攻破的 Web/Worker 仍可读改删追踪数据；`langfuse_admin` 仍在容器内可管理 ClickHouse；Redis 仍使用 requirepass（仅本机/内部网络，无 TLS）。旧卷里由旧管理权限预埋的 SQL 用户/可疑表不会自动删除，升级时必须按 4.4.4 盘点清理；确认曾被入侵时仍建议全新卷。
- 凭据进程参数/日志限制：`lf-minio-init` 不再把 root 或应用密码放进 `mc` 参数（改用 `MC_HOST_local` 环境变量和 stdin），`lf-db-init` 设置 `log_min_error_statement=panic` 且密码只在环境变量与 stdin 中；`lf-redis` 密码改为从只读配置文件读取，不再出现在 `redis-server --requirepass` 进程参数中。限制：`lf-db`/`lf-db-init`/`lf-minio`/`lf-minio-init`/`lf-redis` 的容器环境变量、Compose 渲染结果和配置文件内容仍可被能操作 Docker 的主机用户或 `docker inspect` 看到（既有设计；Web/Worker 不持有管理员凭据）；Redis `REDISCLI_AUTH` 也仍在容器环境中；没有 TLS 或外部密钥管理；主机进程/日志权限仍是边界。
- PostgreSQL libxml2 漏洞（安全审查 R-1/13.5）仍可能被任何可执行 SQL 的角色触发；`langfuse_app` 非超级用户降低了被攻破后的影响，但不能阻止 XML 函数暴露，需等待 PostgreSQL/Debian 镜像修复并关注上游。
- 数据库属主 `langfuse_app` 在运行期间仍可执行 `ALTER DATABASE langfuse SET ...`/`ALTER ROLE langfuse_app SET ...` 修改库级/角色级默认参数（这是属主权限，无法只靠授权收回），可能让 Langfuse 自身新连接异常；但初始化任务使用 `PGOPTIONS=-c role=none` 固定参数并先经 `postgres` 库重置默认值、逐授予者撤销成员关系并断言为 0，`lf-db-init` 还有 advisory lock，不能借默认 `role` 竞争阻断初始化或获得更高权限（PostgreSQL 19.0 实测，见 5.2）。如需进一步禁止，可后续评估将数据库属主转给不可登录的 NOLOGIN 角色并单独授权。
- 没有 TLS、外部密钥管理、HA 或自动备份；按 README 的备份和隔离要求执行。
- 升级/回滚验证基于基线 `3e0ddaa` 旧卷；更早版本或经过人工改动的卷需先检查属主并保留备份。
