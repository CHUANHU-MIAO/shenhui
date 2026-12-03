"""应用 CLI 命令：init-db / remind / backup。

从 app.py 拆出（阶段 1）。命令行为与历史一致。
"""
import click

from cli.db_init import init_db


def register_commands(app):
    @app.cli.command("init-db")
    def init_db_command():
        init_db()
        click.echo("数据库初始化完成")

    @app.cli.command("remind")
    def remind_command():
        from jobs.reminder_job import run
        result = run()
        click.echo(str(result))

    @app.cli.command("backup")
    def backup_command():
        from jobs.backup_job import run
        result = run()
        click.echo(str(result))

    @app.cli.command("dingtalk-sync")
    @click.option("--mode", default="all",
                  type=click.Choice(["all", "org", "history", "incremental"]),
                  help="同步范围：all/org/history/incremental")
    def dingtalk_sync_command(mode):
        """钉钉组织与审批数据同步（systemd timer / cron 调用，勿在 Web 进程内跑）。"""
        from services import dingtalk_sync_service as svc
        with app.app_context():
            try:
                if mode in ("all", "org"):
                    d, u = svc.sync_departments()
                    click.echo(f"部门：新增 {d}，更新 {u}")
                    d, u = svc.sync_members()
                    click.echo(f"成员：新增 {d}，更新 {u}")
                if mode in ("all", "history"):
                    click.echo(f"审批历史：新增 {svc.sync_approval_history()} 条")
                if mode in ("all", "incremental"):
                    click.echo(f"审批增量：新增 {svc.sync_approval_incremental()} 条")
                click.echo(f"最后成功：{svc.last_success()}")
            except svc.SyncError as exc:
                click.echo(f"同步失败：{exc}")
                raise click.exceptions.Exit(1)

    @app.cli.command("dump-schema")
    @click.option("--dialect", default=None, help="sqlite / postgresql；缺省用当前连接")
    def dump_schema_command(dialect):
        """导出建表脚本到 sql/schema.<dialect>.sql（可离线生成 PG 版本）。"""
        from cli.db_init import export_schema_sql
        click.echo(f"已导出 {export_schema_sql(dialect)}")

    @app.cli.command("db-info")
    def db_info_command():
        """打印当前数据库后端与连通性，部署排错用。"""
        from config import Config, is_postgres
        from extensions import db

        uri = Config.SQLALCHEMY_DATABASE_URI
        backend = "PostgreSQL" if is_postgres(uri) else "SQLite"
        click.echo(f"后端：{backend}")
        click.echo(f"连接串：{uri.split('@')[-1] if '@' in uri else uri}")
        try:
            with db.engine.connect() as conn:
                from sqlalchemy import text
                click.echo(f"连通性：OK（{conn.execute(text('SELECT 1')).scalar()}）")
                from sqlalchemy import inspect
                tables = inspect(conn).get_table_names()
                click.echo(f"表数量：{len(tables)}")
        except Exception as exc:  # noqa: BLE001
            click.echo(f"连通性：失败（{type(exc).__name__}: {exc}）")
