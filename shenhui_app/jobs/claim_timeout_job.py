"""认领审批超时作业：把超过 SLA 的 pending 认领单标记为 ``expired``。

口径（V1.3 §5.5 / 系统设置 ``crm_claim_sla_hours``，默认 48 小时）
----------------------------------------------------------------
* 只处理 ``status='pending'`` 且 ``submitted_at < now - SLA`` 的认领单；
* 状态选 ``expired``（不是 ``cancelled``）：与「申请人主动撤回」和「经理手工
  退回超时申请」在审计上可区分；三者都不计入 R2-5 驳回冷却期；
* 同事务清空客户 ``claim_status`` 的待审批镜像，客户重新进入可认领状态；
* 逐单写 ``op_logs``（操作人=系统），便于追溯；
* 幂等：重复执行不会重复处理同一单。

本文件只做「进程 + 应用上下文 + 提交边界」；业务规则全部在
``services.customer_transfer_service.expire_overdue_claims``。

手动执行（在 shenhui_app 目录或项目根均可，按实际解释器路径调整）::

    D:\\opc\\shenhui\\shenhui\\.venv\\Scripts\\python.exe shenhui_app\\jobs\\claim_timeout_job.py
    D:\\opc\\shenhui\\shenhui\\.venv\\Scripts\\python.exe shenhui_app\\jobs\\claim_timeout_job.py --now 2026-12-10T09:00:00

计划任务：直接调用本模块的 ``run()``，或在 CLI 中执行上面的命令；本波不接入
APScheduler/Windows 计划任务，避免与部署脚本产生耦合。
"""
import argparse
import os
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402
from services import customer_transfer_service as flow  # noqa: E402


def run(now=None):
    """执行超时扫描；已有应用上下文时直接复用，否则创建独立应用上下文。"""
    from flask import has_app_context

    if has_app_context():
        return flow.expire_overdue_claims(now=now)

    app = create_app()
    with app.app_context():
        stats = flow.expire_overdue_claims(now=now)
        db.session.remove()
        return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description="认领审批超时扫描")
    parser.add_argument(
        "--now",
        type=datetime.fromisoformat,
        default=None,
        help="按指定时间点扫描（ISO 格式，如 2026-12-10T09:00:00），默认当前时间",
    )
    args = parser.parse_args(argv)
    result = run(now=args.now)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
