"""客户健康度每日重算任务。

默认重算当天；运维补跑使用 ``--day YYYY-MM-DD``。任务调用
``customer_health_history_service.snapshot_day``，不依赖 HTTP，并向
``op_logs`` 写入重算客户数和失败数。
"""
import argparse
from datetime import date, datetime
import json
from pathlib import Path
import sys

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from models import OpLog  # noqa: E402
from services import customer_health_history_service as svc  # noqa: E402


ACTION = "健康度每日重算"


def _write_job_log(stats):
    if not isinstance(stats.get("day"), date):
        raise ValueError("重算结果缺少日期")
    failed = int(stats.get("failed", 0))
    log = OpLog(
        operator="系统",
        action=ACTION,
        object_type="客户健康度",
        object_id=stats["day"].isoformat(),
        detail=(
            f"重算客户数 {stats.get('scanned', 0)}；"
            f"成功数 {stats.get('succeeded', 0)}；失败数 {failed}"
        ),
        ip="计划任务",
        result="失败" if stats.get("fatal") else ("部分失败" if failed else "成功"),
    )
    db.session.add(log)
    db.session.commit()
    return log


def _run(day=None):
    try:
        stats = svc.snapshot_day(day=day, actor="系统")
    except Exception as exc:  # noqa: BLE001 - 任务必须留下可追溯失败日志
        db.session.rollback()
        target_day = day or date.today()
        if isinstance(target_day, datetime):
            target_day = target_day.date()
        stats = {
            "day": target_day,
            "scanned": 0,
            "succeeded": 0,
            "failed": 1,
            "failures": [{"customer_id": None, "error": str(exc)}],
            "fatal": f"{type(exc).__name__}: {exc}",
        }
    _write_job_log(stats)
    return stats


def run(day=None):
    """在已有 Flask 上下文中执行，否则创建独立应用上下文。"""
    from flask import has_app_context

    if has_app_context():
        return _run(day)

    app = create_app()
    with app.app_context():
        try:
            return _run(day)
        finally:
            db.session.remove()


def main(argv=None):
    parser = argparse.ArgumentParser(description="客户健康度每日重算")
    parser.add_argument(
        "--day",
        type=date.fromisoformat,
        default=None,
        help="手工补跑指定自然日，格式 YYYY-MM-DD；默认当天",
    )
    args = parser.parse_args(argv)
    stats = run(day=args.day)
    print(json.dumps(
        {
            "day": stats["day"].isoformat(),
            "scanned": stats["scanned"],
            "succeeded": stats["succeeded"],
            "failed": stats["failed"],
            "fatal": stats.get("fatal"),
        },
        ensure_ascii=False,
    ))
    return 1 if stats.get("fatal") else 0


if __name__ == "__main__":
    sys.exit(main())
