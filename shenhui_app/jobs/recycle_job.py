"""回收候选定时作业：按表 4-3 阶段期限批量算出回收候选并写入候选表。

由计划任务每日调用（与 ``jobs/reminder_job.py`` 同一写法：本文件只做"进程 + 应用
上下文"这一 I/O 边界，业务规则全在 ``services/recycle_service.py``）。

V1.3 §5.6：「回收候选由定时任务按阶段期限批量算出并写入候选表，复核动作在候选表
上闭环，**客户状态只在复核结论确认后才变更**。」因此本作业**只写候选表**
（＋站内待办＋操作日志），绝不动 ``pool_status`` / ``owner_id``。

幂等：同一客户在被复核闭环之前只保留 1 条未决候选；重复执行不产生重复候选，
「延长跟进」的延期期内也不会重复生成（见 ``recycle_service._open_candidate_ids``）。

手动运行（CLI 注册在禁改的 ``cli/``，本波用模块入口）::

    .\\.venv\\Scripts\\python.exe -m jobs.recycle_job
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from services import recycle_service as svc  # noqa: E402


def run(today=None):
    """生成回收候选并返回统计字典；已应用上下文时可直接复用当前上下文。"""
    from flask import has_app_context

    if has_app_context():
        return svc.generate_candidates(today=today)

    app = create_app()
    with app.app_context():
        stats = svc.generate_candidates(today=today)
        db.session.remove()
        return stats


if __name__ == "__main__":
    print(run())
