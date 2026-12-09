"""应用 CLI 命令：init-db / db-upgrade / remind / backup。

从 app.py 拆出（阶段 1）。V1.3 起结构变更走 ``db-upgrade``（Alembic），
``init-db`` 只负责迁移校验 + 幂等播种。
"""
import click

from cli.db_init import init_db


def _run_db_upgrade():
    """探测并迁移到 head；结构无法判定时以非零退出码结束。"""
    from migrations.versioning import SchemaStateError, prepare_database

    try:
        report = prepare_database()
    except SchemaStateError as exc:
        raise click.ClickException(f"数据库结构无法判定，已停止：{exc}")
    click.echo(
        f"数据库版本：{report.current_revision}"
        f"（原 {report.previous_revision or '未版本化'}；{report.message}）"
    )
    return report


def register_commands(app):
    @app.cli.command("init-db")
    def init_db_command():
        """迁移到 head 后播种基础数据（幂等，可重复执行）。"""
        report = init_db()
        click.echo(f"数据库初始化完成（版本 {report.current_revision}，{report.message}）")

    @app.cli.command("db-upgrade")
    def db_upgrade_command():
        """按 D12 二分支探测结构并迁移到 head（部署脚本/启动共用同一逻辑）。"""
        _run_db_upgrade()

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

    @app.cli.command("customer-recalc-stdname")
    @click.option("--apply", "apply_flag", is_flag=True,
                  help="确认执行重算并写库；默认只做 dry-run，不写任何数据。")
    def customer_recalc_stdname_command(apply_flag):
        """按当前名称归一规则重算客户 std_name（D62 数据卫生）。

        默认 dry-run：只扫描并打印计划。加 --apply 才在单事务内写入；存在
        重名冲突时命令以非零退出码结束，且不写任何数据。
        """
        from services import customer_stdname_service as svc

        with app.app_context():
            try:
                report = svc.apply() if apply_flag else svc.dry_run()
            except svc.StdNameConflictError as exc:
                click.echo(svc.format_report(exc.report))
                click.echo("存在重名冲突，已拒绝写入（未合并、未删行）。")
                raise click.exceptions.Exit(1)

            click.echo(svc.format_report(report))
            if not apply_flag:
                click.echo("（dry-run：未写入任何数据；确认无误后加 --apply 执行）")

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
    @click.option(
        "--output",
        type=click.Path(dir_okay=False, writable=True),
        default=None,
        help="写入指定文件；不传则输出到标准输出（推荐 docs/reference/ 下的路径）。",
    )
    def dump_schema_command(output):
        """渲染 PostgreSQL 建表脚本；默认不落盘，避免弄脏被跟踪的文件。"""
        from cli.db_init import export_schema_sql, render_schema_sql

        if output:
            path = export_schema_sql(output)
            click.echo(f"已导出 {path}")
            return
        click.echo(render_schema_sql(), nl=False)

    @app.cli.command("db-info")
    def db_info_command():
        """打印当前数据库后端与连通性，部署排错用。"""
        from config import Config
        from extensions import db

        uri = Config.SQLALCHEMY_DATABASE_URI
        click.echo("后端：PostgreSQL")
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
