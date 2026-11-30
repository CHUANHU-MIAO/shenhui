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
