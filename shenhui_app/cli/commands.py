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
