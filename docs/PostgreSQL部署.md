# PostgreSQL 部署与本地开发指南

> 所有环境统一使用 **PostgreSQL 15 + psycopg3**；不提供其他数据库兜底。
> 表结构变更统一通过 Alembic revision 管理。

## 一、连接方式由环境变量决定

| 场景 | 环境变量 | 实际后端 |
| --- | --- | --- |
| 正式部署 | `SHENHUI_DATABASE_URL=postgresql://用户:密码@127.0.0.1:5432/shenhui` | PostgreSQL |
| 本地开发 / 单测 | 显式配置连接串，或连接本机默认 PostgreSQL | PostgreSQL |

- 连接串会自动归一：`postgres://` / `postgresql://` / `postgresql+psycopg2://`
  一律转成 `postgresql+psycopg://`（psycopg3）。
- **数据库守卫**：任何环境检测到非 PostgreSQL 连接串时，应用启动直接报错。

## 二、服务器部署（Ubuntu）

一键脚本已经包含全部步骤，正常不需要手工操作：

```bash
sudo bash deploy/install_ubuntu.sh 目标IP
```

脚本第 4～5 步会自动完成：

1. `apt install postgresql postgresql-client`（已装则跳过），`systemctl enable --now postgresql`；
2. 创建角色 `shenhui`（复用上次密码，没有则随机生成 24 位）；
3. 创建数据库 `shenhui`，`OWNER shenhui`、`ENCODING UTF8`；
4. 写连接串到 `/etc/shenhui/db.env`（权限 `640 root:www-data`，密码不进日志、不进 git）；
5. `flask --app shenhui_app/app.py db-upgrade` 按下方 §五 的二分支规则完成
   Alembic 结构迁移（空库 / 真实旧库 / 旧 `create_all` 库自动判别）；
6. `flask --app shenhui_app/app.py init-db` 只做幂等播种（部门、角色、账号、
   字典、权限模板、设置），不再建表、不再导出建表脚本；
7. `flask db-info` 打印后端与表数量，确认连通。

可用环境变量覆盖：`PG_DB`、`PG_USER`（默认都是 `shenhui`）。

### 手工部署（不用一键脚本时）

```bash
sudo apt install -y postgresql postgresql-client
sudo systemctl enable --now postgresql

sudo -u postgres psql -c "CREATE ROLE shenhui LOGIN PASSWORD '换成强密码'"
sudo -u postgres psql -c "CREATE DATABASE shenhui OWNER shenhui ENCODING 'UTF8'"

sudo mkdir -p /etc/shenhui
echo "SHENHUI_DATABASE_URL=postgresql://shenhui:换成强密码@127.0.0.1:5432/shenhui" \
  | sudo tee /etc/shenhui/db.env
sudo chown root:www-data /etc/shenhui/db.env && sudo chmod 640 /etc/shenhui/db.env

cd /opt/shenhui
sudo -u www-data env SHENHUI_ENV=prod SHENHUI_DATA_DIR=/opt/shenhui/runtime \
  PYTHONPATH=/opt/shenhui/shenhui_app \
  SHENHUI_DATABASE_URL="$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)" \
  .venv/bin/python3 -m flask --app shenhui_app/app.py db-upgrade
sudo -u www-data env SHENHUI_ENV=prod SHENHUI_DATA_DIR=/opt/shenhui/runtime \
  PYTHONPATH=/opt/shenhui/shenhui_app \
  SHENHUI_DATABASE_URL="$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)" \
  .venv/bin/python3 -m flask --app shenhui_app/app.py init-db
sudo systemctl restart shenhui
```

## 三、本地开发（Windows / macOS）

装好 PostgreSQL 后，设置环境变量再启动：

```bash
# PowerShell
$env:SHENHUI_DATABASE_URL = "postgresql://shenhui:密码@127.0.0.1:5432/shenhui"
python app.py init-db
python app.py
```

不设变量则连接本机默认 PostgreSQL；本地开发与单元测试也必须先启动 PostgreSQL。

## 四、常用运维命令

| 目的 | 命令 |
| --- | --- |
| 看后端与连通性 | `flask --app shenhui_app/app.py db-info` |
| 手动备份 | `sudo -u postgres pg_dump -Fc shenhui > /tmp/shenhui.dump` |
| 恢复 | `sudo -u postgres pg_restore --clean --if-exists -d shenhui /tmp/shenhui.dump` |
| 进库看数据 | `sudo -u postgres psql shenhui` |
| 导出建表脚本 | `flask --app shenhui_app/app.py dump-schema`（默认输出到标准输出；需要落盘时 `--output docs/reference/schema.postgresql.sql`，命令不会再写回被 git 跟踪的 `shenhui_app/sql/`） |

应用内的「设置 → 备份」统一使用 `pg_dump`（`system.dump`），附件依旧增量归档。
恢复前会自动做一次快照。**服务器需安装 `postgresql-client`**，否则备份任务会提示找不到 `pg_dump`。

## 五、Alembic 迁移流程（三种"旧库"必须分开处理）

> 代码实现：`shenhui_app/migrations/versioning.py`。启动自检（`server.py`）、
> `init-db`、部署脚本、以及启动前的 `scripts/check_db.py` **共用同一份**探测与
> 判定口径（D89：早前 `check_db.py` 只数表，会先说"结构正常"再由启动自检拒绝，
> 两处结论自相矛盾，已统一）。

**先备份**，再执行（本机 Windows 的完整前置检查与命令见 §5.2 / §5.3）：

```bash
# 1) 备份（没有备份不要升级：downgrade 不恢复数据）
pg_dump -U postgres -Fc -f ~/shenhui-$(date +%Y%m%d-%H%M).dump shenhui
# 2) 看当前版本（无表 = 未版本化）
python -m alembic current
# 3) 自动判定三种旧库并迁移到 head（幂等，可重复执行）
flask --app shenhui_app/app.py db-upgrade
```

> **不要**用 `python -m alembic upgrade head` 代替第 3 步：它**不跑**下面的探测与判定，
> 直接按 revision 顺序执行 DDL；对未版本化的 `create_all` 旧库会撞 0001 的
> `DuplicateTable`，对已 stamp 成 `0001` 的 `create_all` 库会撞 0002/0006 的
> `DuplicateColumn`。
>
> **也不要**用 `python app.py db-upgrade`：它升级完会**继续启动 Web 服务**、占住 8000
> 端口且命令永不退出（D102，见 §5.3）。

`db-upgrade`（以及启动自检、`init-db`）执行前会只读探测 `customers` 是否有
`std_name` 列、业务表与 `HEAD_INDEXES` 的唯一索引是否齐全、`alembic_version` 是否有值，
再决定动作：

| 探测到的库 | 判定依据 | 实际动作 |
| --- | --- | --- |
| 空库 | 无 `customers`、无业务表、无版本 | `upgrade head`（0001→head 全建，含视图） |
| 空库但版本表残留 | 无业务表，版本表仍在 | `stamp base` → `upgrade head` |
| **旧 `init_db`（`create_all`）库** | `customers` **有** `std_name`，版本为空或 `0001`，且业务表 + `HEAD_INDEXES` 齐全 | **`stamp 0006_customer_followup_v13` → `upgrade head`**：只重跑 0007 的纯数据清理与 0008～0012 的**幂等 DDL**（全部 `IF NOT EXISTS`），不重复建列/表 |
| **真实 pre-V1.3 发布版** | `customers` **无** `std_name`，版本为空或 `0001` | `stamp 0001_baseline_current_schema` → `upgrade head`（0002 加列/回填 … 0012） |
| 已版本化的 0002…0011 库 | 版本号匹配迁移链 | `upgrade head`（只跑后续 revision） |
| 已在 head | 版本 = `0012_permission_code_unique` | 幂等校验（`upgrade head` 无操作） |
| 无法判定 | `customers` 缺失但存在其它业务表；版本与结构互相矛盾；`alembic_version` 多行或版本号不在迁移链；**有 `std_name` 但缺 `HEAD_INDEXES` 里的唯一索引** | **抛错并拒绝启动/返回非零退出码**，不静默建表 |

### 5.1 特例：`create_all` 库缺索引（"结构停在 0003"）

`create_all` 只建**缺失的表**，不会给已存在的表补索引/列。如果模型后来才把某个
索引写进 `__table_args__`，这种库会永久缺它，于是被判「结构并未真正到达 head」而
拒绝启动（2026-12-06 本地主库 `shenhui` 就是这样：缺 0004 的
`ux_customer_claims_pending`，同时缺 0006 的 4 个 `customer_followups` 列）。

**不能**对这类库 `stamp head`（会跳过后续 DDL 与数据修订）。正确做法是
stamp 到「缺失内容由哪一版建立」的**前一版**，再 upgrade：

```bash
# 例：缺 0004 建立的 ux_customer_claims_pending → 结构等同 0003
# （这是**人工指定 stamp 点**后的补跑，属于有意绕过自动判定；不要用它代替 db-upgrade）
python -m alembic stamp 0003_customer_integrity
python -m alembic upgrade head     # 依次执行 0004…0012
```

判断"停在 0003"的依据（只读自查）：

```sql
select indexname from pg_indexes where schemaname='public'
 and indexname in ('ux_customers_std_name_active','ux_customers_tax_no_active',
                   'ux_customer_co_owners_active','ux_customer_relations_active_pair',
                   'ux_customer_claims_pending');
-- 前 4 个在、最后一个缺 ⇒ 停在 0003
```

迁移完成后 `init-db` 只做幂等播种，不建表：

```bash
flask --app shenhui_app/app.py init-db
```

- 回滚（部署脚本已把 `alembic.ini` 复制到 `/opt/shenhui`）：

  ```bash
  cd /opt/shenhui
  sudo -u www-data env SHENHUI_DATA_DIR=/opt/shenhui/runtime \
    SHENHUI_DATABASE_URL="$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)" \
    .venv/bin/python3 -m alembic downgrade -1
  ```

  涉及数据回填的回滚会丢失新增字段/表数据，必须先备份。
- `alembic check` 只用于开发期比对"模型 vs 迁移"，不作为部署步骤。

### 5.2 升级前检查：备份、长事务与锁超时

> 以下是本机 Windows 验证环境的写法（实测 2026-12-08）。服务器 Ubuntu 把 `D:\`
> 换成 `/opt/shenhui`、`pg_dump/psql` 前面加 `sudo -u postgres`，SQL 与判定完全一样。
> 备份/升级/回滚的完整清单见 `docs/运维手册-数据库迁移与备份.md`。

**1）先备份，并核对文件大小**（回滚不恢复数据，见 `docs/运维手册-数据库迁移与备份.md` §4）

```powershell
cd D:\opc\shenhui\shenhui\shenhui_app
$env:SHENHUI_PG_HOST = '192.168.1.140'      # D100：回环被 WFP 过滤时走本机局域网 IP
$stamp = Get-Date -Format 'yyyyMMdd-HHmm'
$dump  = "D:\opc\shenhui\backup\shenhui-before-upgrade-$stamp.dump"
& 'D:\opc\shenhui\pg\pgsql\bin\pg_dump.exe' -h $env:SHENHUI_PG_HOST -p 5432 -U postgres -Fc -f $dump shenhui
Write-Output "pg_dump_exit=$LASTEXITCODE"
Get-Item $dump | Select-Object Name, Length
```

- `-Fc` 是自定义格式（可用 `pg_restore` 整库/按表恢复），**不要**用纯文本 dump 代替；
- 本机库实测 160～190 KB：2026-12-08 两次升级前的备份为
  `shenhui-before-0010-20261208-1729.dump`（168,410 字节）与
  `shenhui-before-0012-20261208-1926.dump`（189,462 字节）；本次用同一命令 dump 到临时目录为
  190,601 字节、退出码 0；
- **文件大小对不上、或只有几 KB/0 字节，就是备份失败**：先看 `pg_dump` 退出码，再升级；
- 备份、升级、回滚用**同一个** `SHENHUI_PG_HOST`，避免连到另一个实例。

**2）确认没有 `idle in transaction` 长事务**（`0010`/`0011` 的 `ALTER TABLE ... ADD COLUMN`
要短暂 **ACCESS EXCLUSIVE** 锁；一个没提交的旧事务就能让升级一直等锁）

```powershell
& 'D:\opc\shenhui\pg\pgsql\bin\psql.exe' -h $env:SHENHUI_PG_HOST -U postgres -d shenhui `
  -c "select pid, usename, state, now()-state_change as idle_for, left(query,60) as query from pg_stat_activity where datname='shenhui' and state like 'idle in transaction%' order by xact_start"
```

有行先确认是谁的连接（开发工具的未提交事务、被 Ctrl+C 的脚本、连接池泄漏）。确认是僵尸会话后再终止：

```powershell
& 'D:\opc\shenhui\pg\pgsql\bin\psql.exe' -h $env:SHENHUI_PG_HOST -U postgres -d shenhui `
  -c "select pg_terminate_backend(pid) from pg_stat_activity where datname='shenhui' and state like 'idle in transaction%' and now()-state_change > interval '1 minute'"
```

**3）给本次升级设锁等待上限**：`0007` 自己执行 `SET LOCAL lock_timeout = '5s'`，但它只在
**本次升级包含 0007**（库 ≤ 0006）时才生效；从 `0008` 及之后开始的升级没有任何上限，等锁是无限期的。
用 `PGOPTIONS` 给整段升级统一设上限（只影响当前窗口里的进程）：

```powershell
$env:PGOPTIONS = '-c lock_timeout=5000'      # 毫秒；实测 psycopg3 连接读到 lock_timeout = 5s
```

超时错误的 SQLSTATE 是 `55P03`（`LockNotAvailable`），不是迁移写坏：本次升级事务已回滚、
库回到命令开始前的状态，按上面清掉长事务后**原命令重跑**即可。

**4）升级期间停写**：不要一边升级一边在 Web、导入、审批里写数据（AGENTS §6.8「迁移期间
禁止启动旧代码写新表」）。原因：DDL 要对目标表拿 ACCESS EXCLUSIVE 锁；`0004`/`0007`/`0010`
的审计与回填会读全表，并发写入可能让唯一索引建不上或让回填口径失真。
最稳妥是先停应用进程，升完再启动。

### 5.3 非交互升级（脚本 / Agent / CI）

**前置条件**（三条都要满足）：

1. `cd D:\opc\shenhui\shenhui\shenhui_app` —— `--app app` 按**当前目录**解析 `app.py`，
   在仓库根执行会报找不到应用；
2. `$env:SHENHUI_PG_HOST = '192.168.1.140'` —— D100 回环绕行（见 `docs/验证环境.md`）；
3. 先按 §5.2 备份并清掉长事务；`pg_isready` 对该地址返回 `accepting connections`。

```powershell
cd D:\opc\shenhui\shenhui\shenhui_app
$env:SHENHUI_PG_HOST = '192.168.1.140'
$env:PGOPTIONS = '-c lock_timeout=5000'
& '..\.venv\Scripts\python.exe' -m flask --app app db-upgrade
Write-Output "exit=$LASTEXITCODE"
```

- 这是注册在 `cli/commands.py` 里的 **Flask CLI 命令**（`flask --app app --help` 可列出
  `db-upgrade` / `init-db`；本机 2026-12-08 已实测）。它跑完 `prepare_database()` 就结束进程，
  **不会启动 Web 服务**；
- 成功时最后一行是版本汇总（格式来自 `cli/commands.py::_run_db_upgrade`）：

  ```text
  数据库版本：0012_permission_code_unique（原 0012_permission_code_unique；库已在 head，仅做幂等校验（upgrade head 无操作））
  ```

  结构无法判定时它会 `raise click.ClickException` 并以非零退出码结束，不静默降级；
- 需要**播种**（部门/角色/字典/权限/设置）时单独跑 `flask --app app init-db`，不要用
  它代替升级。

**不要**用 `python app.py db-upgrade`（D102）：

- `server.py::main()` 只识别 `argv[1] == 'init-db'` 这一个参数；`db-upgrade` 不匹配任何分支，
  于是先执行 `ensure_schema()`（内部就是同一个 `prepare_database()`，**升级会真的做**），
  随后继续进入 waitress 启动流程，**占住 8000 端口、命令永不退出**；
- 2026-12-08 本地实测踩到：升级确实完成，所以现场看起来"成功"，只是进程一直挂着；
  下一次启动会因 8000 被占而报错。发现后结束该进程再继续；
- 同理，任何"跑一下命令就返回"的场景（脚本、Agent、CI）都必须走 `flask --app app ...`。

**`python app.py init-db` 的实测结论**（与 `db-upgrade` 不是一回事）：

- **不会**启动 Web 服务。`server.py::main()` 对 `argv[1] == 'init-db'` 有显式分支：执行
  `init_db()`、打印 `数据库初始化完成` 后直接 `return`，不进入监听分支；
  本次以入口桩验证（把 `init_db()` 换成记录调用的桩、其余走真实入口）：输出该行、退出码 0、
  8000 端口无监听；
- 但它是**升级 + 播种**的合体（`init_db()` 先 `prepare_database()` 再写部门/角色/字典/权限/设置），
  不是"只升级"；非交互升级仍用上面的 `flask --app app db-upgrade`。

| 写法 | 实际行为 | 依据 |
| --- | --- | --- |
| `flask --app app db-upgrade` | 自动判定 + 升级，命令结束即退出，不启动 Web | `cli/commands.py`；`flask --app app --help` 实测 |
| `python app.py db-upgrade` | 升级后**继续启动 Web**，占 8000、命令不退出（D102） | 2026-12-08 实测；`server.py` 无该参数分支 |
| `python app.py init-db` | 升级 + 播种后打印 `数据库初始化完成` 并**退出**，不启动 Web | `server.py:86-90`；入口桩实测 |
| `flask --app app init-db` | 同上，走 CLI（推荐） | `cli/commands.py` |
| `python -m alembic upgrade head` | 直接按 revision 跑，**跳过**三种旧库判定；对 `create_all` 库会 `DuplicateTable`/`DuplicateColumn` | 见本节开头与 §5.1 |

## 六、排错

| 现象 | 原因与处理 |
| --- | --- |
| 启动报「仅支持 PostgreSQL」 | `SHENHUI_DATABASE_URL` 不是 PostgreSQL 连接串；检查 `/etc/shenhui/db.env` |
| `ModuleNotFoundError: psycopg` | venv 没装新依赖，`pip install -r requirements.txt` |
| 备份失败提示找不到 `pg_dump` | `apt install postgresql-client` |
| `password authentication failed` | 重跑安装脚本会 `ALTER ROLE` 对齐密码，或手工改 `db.env` 后重启 |
| 建表后中文乱码 | 库不是 UTF8：`createdb -E UTF8` 重建（安装脚本已固定 UTF8） |
| `db-upgrade` 跑完不退出、8000 端口被占 | **D102**：用了 `python app.py db-upgrade`（升级成功后继续启动 Web）。结束该进程，改用 `flask --app app db-upgrade`（§5.3） |
| 升级报 `DuplicateColumn` / `DuplicateTable` | 绕过了自动判定：直接跑 `python -m alembic upgrade head`，或 `alembic_version` 停在比真实结构更早的 revision（stamp 走错）。不要手工删列；先按 §5.1 的只读 SQL 确认结构，再 `alembic stamp` 到「缺失内容的前一版」并用 `flask --app app db-upgrade` 补跑；详见 `docs/运维手册-数据库迁移与备份.md` §5.3 |
| 升级卡住/报 `canceling statement due to lock timeout`（55P03） | 有 `idle in transaction` 会话占着 ACCESS EXCLUSIVE 锁；或 `0007` 自带的 5s 上限到了。按 §5.2 清理长事务后重跑原命令 |
| 启动/升级报「数据库结构无法判定」 | `SchemaStateError`：版本与结构矛盾、缺 `HEAD_INDEXES`、版本不在迁移链等。按 §五 的判定表处理；**不要** `stamp head` 绕过 |
