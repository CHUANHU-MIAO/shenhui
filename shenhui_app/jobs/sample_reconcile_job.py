"""样品快递完整性对账作业：对比最近 7 天，缺失自动补拉，差异写补数日志。

依据 V1.3 L873-876（第十一章）：「每日对比最近 7 天数据完整性，缺失自动补拉；发现
差异写入补数日志，人工可查看与重试」。

调度方式（本波**不引入 APScheduler**，调度底座未定：见审计 §四.5）：
    python -m jobs.sample_reconcile_job            # 最近 7 天
    python -m jobs.sample_reconcile_job --days 3   # 自定义窗口
    python -m jobs.sample_reconcile_job --retry 12 # 人工重试某条对账记录

Windows 任务计划 / systemd timer 直接调上面的命令即可；也可从
``/samples/reconcile`` 页面点「重试补拉」。
"""
import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import create_app  # noqa: E402
from services import dingtalk_sync_service as svc  # noqa: E402


def run(days=svc.RECONCILE_DAYS, retry_id=None):
    """执行对账（或重试某条记录），返回一句可打印的摘要。"""
    app = create_app()
    with app.app_context():
        if retry_id is not None:
            log = svc.retry_reconcile(retry_id)
        else:
            log = svc.reconcile_recent(days)
        return (f"对账#{log.id} {log.status}：窗口 "
                f"{log.window_start:%Y-%m-%d %H:%M}~{log.window_end:%Y-%m-%d %H:%M}，"
                f"应拉取 {log.remote_count}，补拉 {log.filled_count}，"
                f"仍缺 {log.missing_count}，未关联 {log.unmatched_count}，"
                f"字段缺失 {log.missing_field_count}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="样品快递最近 7 天完整性对账与补数")
    parser.add_argument("--days", type=int, default=svc.RECONCILE_DAYS,
                        help=f"对账窗口天数（默认 {svc.RECONCILE_DAYS}）")
    parser.add_argument("--retry", type=int, default=None,
                        help="只重试指定对账记录 ID 的缺失实例，不做全新对账")
    args = parser.parse_args(argv)
    print(run(args.days, args.retry))
    return 0


if __name__ == "__main__":
    sys.exit(main())
