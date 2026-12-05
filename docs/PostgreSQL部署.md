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

## 五、Alembic 迁移流程（两种"旧库"必须分开处理）

> 代码实现：`shenhui_app/migrations/versioning.py`。启动自检、`init-db`、
> 部署脚本共用同一份探测逻辑，下面的规则与代码逐分支对应。

先备份，再执行：

```bash
flask --app shenhui_app/app.py db-upgrade
```

`db-upgrade` 先只读探测 `customers` 是否存在 `std_name` 列与
`alembic_version`，再决定动作；幂等，可重复执行。

| 探测到的库 | 判定依据 | 实际动作 |
| --- | --- | --- |
| 空库 | 无 `customers`、无任何业务表、无版本 | `upgrade head`（建 0001→0002→0003） |
| 空库但 `alembic_version` 残留 | 无业务表，版本表仍在 | `stamp base` → `upgrade head` |
| **旧 `init_db`（`create_all`）库** | `customers` **有** `std_name`，版本为空或 `0001` | 校验业务表与 0003 唯一索引齐全后 **`stamp 0003_customer_integrity`**（不执行任何 DDL，故不会再报 `DuplicateColumn`） |
| **真实 pre-V1.3 发布版** | `customers` **无** `std_name`，版本为空或 `0001` | `stamp 0001_baseline_current_schema` → `upgrade head`（0002 加列/回填，0003 审计后建唯一索引） |
| 已版本化的 0002 库 | 版本 = `0002_customer_core_v13` | `upgrade head` 执行 0003 |
| 已版本化的 0003 库 | 版本 = `0003_customer_integrity` | 仅幂等校验（`upgrade head` 无操作） |
| 无法判定 | `customers` 缺失但存在其它业务表；版本与结构互相矛盾；`alembic_version` 多行或版本号不在本仓库迁移链 | **抛错并拒绝启动/返回非零退出码**，不静默建表 |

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

## 六、排错

| 现象 | 原因与处理 |
| --- | --- |
| 启动报「仅支持 PostgreSQL」 | `SHENHUI_DATABASE_URL` 不是 PostgreSQL 连接串；检查 `/etc/shenhui/db.env` |
| `ModuleNotFoundError: psycopg` | venv 没装新依赖，`pip install -r requirements.txt` |
| 备份失败提示找不到 `pg_dump` | `apt install postgresql-client` |
| `password authentication failed` | 重跑安装脚本会 `ALTER ROLE` 对齐密码，或手工改 `db.env` 后重启 |
| 建表后中文乱码 | 库不是 UTF8：`createdb -E UTF8` 重建（安装脚本已固定 UTF8） |
