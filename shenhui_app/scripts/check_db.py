"""启动前数据库自检：能否连上、核心表是否已建。

供 一键启动.bat 决定要不要跑 init-db，也可单独执行排错：
    python scripts/check_db.py

退出码：0 = 结构就绪；1 = 缺表，需要初始化；2 = 连不上数据库。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

# 核心表：缺任意一张都视为"未初始化"，交给 init-db 建表 + 写初始数据。
REQUIRED = ("users", "roles", "depts", "settings", "permissions", "customers", "contracts")


def main():
    try:
        from sqlalchemy import inspect

        from app import create_app
        from extensions import db
    except Exception as exc:  # noqa: BLE001
        print("依赖导入失败：%s" % exc)
        return 2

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

    print("数据库结构正常（%d 张表）" % len(tables))
    return 0


if __name__ == "__main__":
    sys.exit(main())
