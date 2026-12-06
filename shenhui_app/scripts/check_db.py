"""启动前数据库自检：能否连上、核心表是否已建、结构是否需要 upgrade。

供 一键启动.bat 决定要不要跑 init-db，也可单独执行排错：
    python scripts/check_db.py

退出码：0 = 结构就绪（已在 head）；1 = 需要 init-db / upgrade；2 = 连不上数据库。

为什么不能只数表（D89）：旧实现只看 7 张核心表在不在，于是"结构落后于 head"
的库（模型后来加了索引/列，create_all 不会补）会被判成"正常"，启动脚本跳过
init-db，紧接着 `server.py` 的 `prepare_database()` 又以「结构并未真正到达 head」
拒绝启动 —— 屏幕上先显示"数据库结构正常"再说启动失败，自相矛盾。
现在改为复用 `migrations.versioning` 的**同一份**只读探测与判定口径，
两处结论不可能再不一致。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

# 核心表：缺任意一张都视为"未初始化"，交给 init-db 建表 + 写初始数据。
REQUIRED = ("users", "roles", "depts", "settings", "permissions", "customers", "contracts")


def _revision_ready(report_action):
    """判定「结构是否真的到 head」：只有无事的 upgrade 才算就绪。"""
    return report_action == "upgrade"


def main():
    try:
        from sqlalchemy import inspect

        from app import create_app
        from db_bootstrap import (DatabaseBootstrapError, describe_target,
                                  ensure_database_exists)
        from extensions import db
    except Exception as exc:  # noqa: BLE001
        print("依赖导入失败：%s" % exc)
        return 2

    # 目标库不存在时先建库（D93：新机器克隆后第一次运行就卡在
    # database "shenhui" does not exist，界面上只显示"连不上数据库"）
    print("目标数据库：%s" % describe_target())
    try:
        state = ensure_database_exists()
    except DatabaseBootstrapError as exc:
        print("数据库不可用：%s" % exc)
        return 2
    if state == "created":
        print("已创建数据库（首次运行）")

    try:
        application = create_app()
        with application.app_context():
            tables = set(inspect(db.engine).get_table_names())
    except Exception as exc:  # noqa: BLE001
        print("数据库连接失败：%s" % exc)
        return 2

    missing = [name for name in REQUIRED if name not in tables]
    if missing:
        print("缺少数据表：%s" % "、".join(missing))
        return 1

    # 与启动自检共用同一份判定（只读，不落库、不 stamp）
    try:
        from alembic.script import ScriptDirectory

        from migrations import versioning
    except Exception as exc:  # noqa: BLE001
        print("迁移模块导入失败：%s" % exc)
        return 2

    try:
        with application.app_context():
            with db.engine.connect() as connection:
                probe = versioning.probe_database(connection)
            script = ScriptDirectory.from_config(versioning._alembic_config())
            action, reason = versioning.plan_migration(probe, script)
    except versioning.SchemaStateError as exc:
        print("数据库结构无法判定，需要人工处理：%s" % exc)
        return 1
    except Exception as exc:  # noqa: BLE001
        print("结构探测失败：%s" % exc)
        return 2

    if probe.revision == versioning.HEAD_REVISION and _revision_ready(action):
        print("数据库结构正常（%d 张表，版本 %s）" % (len(tables), probe.revision))
        return 0

    print("数据库结构需要初始化/升级：%s（当前版本 %s，目标 %s）"
          % (reason, probe.revision or "未版本化", versioning.HEAD_REVISION))
    return 1


if __name__ == "__main__":
    sys.exit(main())
