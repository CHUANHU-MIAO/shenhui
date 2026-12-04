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

脚本第 4 步会自动完成：

1. `apt install postgresql postgresql-client`（已装则跳过），`systemctl enable --now postgresql`；
2. 创建角色 `shenhui`（复用上次密码，没有则随机生成 24 位）；
3. 创建数据库 `shenhui`，`OWNER shenhui`、`ENCODING UTF8`；
4. 写连接串到 `/etc/shenhui/db.env`（权限 `640 root:www-data`，密码不进日志、不进 git）；
5. `python -m alembic upgrade head` 执行版本化结构迁移；
6. `python app.py init-db` 写入基础数据、权限与视图；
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
  SHENHUI_DATABASE_URL="$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)" \
  .venv/bin/python3 -m alembic upgrade head
sudo -u www-data env SHENHUI_ENV=prod SHENHUI_DATA_DIR=/opt/shenhui/runtime \
  SHENHUI_DATABASE_URL="$(grep -m1 SHENHUI_DATABASE_URL /etc/shenhui/db.env | cut -d= -f2-)" \
  .venv/bin/python3 shenhui_app/app.py init-db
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
| 导出建表脚本 | `flask --app shenhui_app/app.py dump-schema --dialect postgresql` |

应用内的「设置 → 备份」统一使用 `pg_dump`（`system.dump`），附件依旧增量归档。
恢复前会自动做一次快照。**服务器需安装 `postgresql-client`**，否则备份任务会提示找不到 `pg_dump`。

## 五、Alembic 迁移流程

- 新空库：`alembic upgrade head`。
- 已存在的生产库：先备份，确认结构与 `0001_baseline_current_schema` 一致，执行
  `alembic stamp 0001_baseline_current_schema`，再执行 `alembic upgrade head`。
- 回滚：`alembic downgrade -1`；涉及数据回填的回滚会丢失新增字段/表数据，必须先备份。

## 六、排错

| 现象 | 原因与处理 |
| --- | --- |
| 启动报「仅支持 PostgreSQL」 | `SHENHUI_DATABASE_URL` 不是 PostgreSQL 连接串；检查 `/etc/shenhui/db.env` |
| `ModuleNotFoundError: psycopg` | venv 没装新依赖，`pip install -r requirements.txt` |
| 备份失败提示找不到 `pg_dump` | `apt install postgresql-client` |
| `password authentication failed` | 重跑安装脚本会 `ALTER ROLE` 对齐密码，或手工改 `db.env` 后重启 |
| 建表后中文乱码 | 库不是 UTF8：`createdb -E UTF8` 重建（安装脚本已固定 UTF8） |
