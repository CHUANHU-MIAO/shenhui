"""客户批量导入的异步落库任务。

Waitress 为 8 线程单进程运行，本模块使用进程内后台线程即可把确认请求与逐行
落库解耦，不引入 Celery/Redis。任务状态持久化在 ``customer_import_jobs``；
预览另存为任务级 JSON，后台线程只依赖 job_id 和 Flask app，可在新的 app
context 中安全执行。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta

from sqlalchemy import func, text

from config import SUPER_ADMIN
from extensions import db
from models import CustomerImportJob, User
from services import customer_import_service as import_svc
from utils.audit import write_log

ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "failed")
MAX_ERRORS = 200
ORPHAN_AFTER = timedelta(hours=2)
STATUS_LABELS = {
    "queued": "排队中",
    "running": "导入中",
    "succeeded": "已完成",
    "failed": "失败",
}


class ImportJobConflict(RuntimeError):
    """同一用户已有排队中或运行中的导入任务。"""

    def __init__(self, job_id):
        super().__init__("已有导入任务正在执行")
        self.job_id = job_id


def _job_preview_path(job_id):
    return import_svc.IMPORT_DIR / "jobs" / f"{int(job_id)}.json"


def _stage_preview(job_id, preview):
    path = _job_preview_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(preview, ensure_ascii=False),
        encoding="utf-8",
    )


def _load_staged_preview(job_id):
    path = _job_preview_path(job_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _drop_staged_preview(job_id):
    path = _job_preview_path(job_id)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _load_errors(raw):
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return ["历史失败明细无法解析"]
    return value if isinstance(value, list) else []


def _dump_errors(errors):
    return json.dumps(list(errors)[:MAX_ERRORS], ensure_ascii=False)


def _append_error(errors, message):
    if len(errors) < MAX_ERRORS:
        errors.append(str(message))


def create_job(preview, user):
    """创建 queued 任务并暂存预览，返回已提交的任务。

    PostgreSQL 事务级 advisory lock 保证同一用户的并发确认请求也只能成功创建
    一条任务；活跃任务检查与 insert 在同一事务内完成。
    """
    if user is None or getattr(user, "id", None) is None:
        raise ValueError("导入任务必须绑定登录用户")
    items = preview.get("items")
    if not isinstance(items, list):
        raise ValueError("导入预览内容无效")

    job = None
    try:
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(20261211, :user_id)"),
            {"user_id": int(user.id)},
        )
        active = CustomerImportJob.query.filter(
            CustomerImportJob.user_id == user.id,
            CustomerImportJob.status.in_(ACTIVE_STATUSES),
        ).order_by(CustomerImportJob.created_at.desc()).first()
        if active is not None:
            raise ImportJobConflict(active.id)

        filename = str(preview.get("filename") or "")[:255] or None
        job = CustomerImportJob(
            user_id=user.id,
            filename=filename,
            status="queued",
            total_rows=len(items),
            processed_rows=0,
            success_rows=0,
            failed_rows=0,
            errors_json="[]",
        )
        db.session.add(job)
        db.session.flush()
        _stage_preview(job.id, preview)
        db.session.commit()
        return job
    except ImportJobConflict:
        db.session.rollback()
        raise
    except Exception:
        db.session.rollback()
        if job is not None and job.id is not None:
            _drop_staged_preview(job.id)
        raise


def _claim_job(job_id):
    """原子领取 queued 任务，避免同一 job 被两个线程同时执行。"""
    job = db.session.get(CustomerImportJob, job_id)
    if job is None:
        raise LookupError(f"导入任务 {job_id} 不存在")
    if job.status != "queued":
        return None

    claimed = CustomerImportJob.query.filter(
        CustomerImportJob.id == job_id,
        CustomerImportJob.status == "queued",
    ).update(
        {
            CustomerImportJob.status: "running",
            CustomerImportJob.started_at: datetime.now(),
            CustomerImportJob.errors_json: "[]",
        },
        synchronize_session=False,
    )
    db.session.commit()
    if claimed != 1:
        return None
    return db.session.get(CustomerImportJob, job_id)


def _persist_progress(job, processed, succeeded, failed, errors):
    job.processed_rows = processed
    job.success_rows = succeeded
    job.failed_rows = failed
    job.errors_json = _dump_errors(errors)
    db.session.commit()


def _mark_job_failed(
    job_id, message, *, processed=None, succeeded=None, failed=None,
):
    job = db.session.get(CustomerImportJob, job_id)
    if job is None:
        return None
    current_errors = _load_errors(job.errors_json)
    current_errors.insert(0, str(message))
    job.errors_json = _dump_errors(current_errors)
    if processed is not None:
        job.processed_rows = processed
    if succeeded is not None:
        job.success_rows = succeeded
    if failed is not None:
        job.failed_rows = failed
    job.status = "failed"
    job.finished_at = datetime.now()
    db.session.commit()
    return job


def run_job(job_id, app):
    """在独立 app context 中执行任务；基础设施异常落 failed 后继续抛出。"""
    terminal = False
    with app.app_context():
        succeeds, failures, processed = 0, 0, 0
        errors = []
        try:
            job = _claim_job(job_id)
            if job is None:
                return

            preview = _load_staged_preview(job_id)
            if preview is None:
                raise RuntimeError("导入预览已过期或暂存文件不可读")
            user = db.session.get(User, job.user_id)
            if user is None:
                raise RuntimeError("导入用户不存在")

            items = preview.get("items", [])
            job.total_rows = len(items)
            db.session.commit()

            state = import_svc.new_commit_state(user)
            for item in items:
                success, error = import_svc.commit_row(item, user, state)
                if success:
                    # 每行单独提交，500 行不会形成一个长时间持有锁的大事务。
                    db.session.commit()
                    succeeds += 1
                else:
                    db.session.rollback()
                    failures += 1
                    _append_error(errors, error)
                processed += 1

                if processed % 10 == 0:
                    job = db.session.get(CustomerImportJob, job_id)
                    _persist_progress(
                        job, processed, succeeds, failures, errors,
                    )

            job = db.session.get(CustomerImportJob, job_id)
            job.processed_rows = processed
            job.success_rows = succeeds
            job.failed_rows = failures
            job.errors_json = _dump_errors(errors)
            job.status = "succeeded"
            job.finished_at = datetime.now()
            write_log(
                "导入", "客户", "Excel",
                f"{job.filename or ''}：成功 {succeeds} 条 / 失败 {failures} 条"
                f"（异步任务 #{job.id}）",
            )
            db.session.commit()
            terminal = True
        except Exception as exc:
            db.session.rollback()
            app.logger.exception("客户批量导入任务 #%s 执行失败", job_id)
            try:
                _mark_job_failed(
                    job_id,
                    f"任务异常：{exc.__class__.__name__}: {exc}",
                    processed=processed,
                    succeeded=succeeds,
                    failed=failures,
                )
            finally:
                terminal = True
            raise
        finally:
            if terminal:
                _drop_staged_preview(job_id)
            db.session.remove()


def start_job(job_id, app):
    """启动 daemon 后台线程；仅适用于当前 Waitress 单进程部署。"""
    thread = threading.Thread(
        target=run_job, args=(job_id, app),
        name=f"customer-import-{job_id}", daemon=True,
    )
    thread.start()
    return thread


def get_job(job_id):
    return db.session.get(CustomerImportJob, job_id)


def recent_jobs(user, limit=50):
    """返回用户可见的最近任务；超级管理员可看全部。"""
    query = CustomerImportJob.query
    if not _is_admin(user):
        query = query.filter(CustomerImportJob.user_id == user.id)
    return query.order_by(
        CustomerImportJob.created_at.desc()).limit(limit).all()


def fail_job(job_id, message):
    """把启动失败等任务级异常持久化为 failed，并清理暂存预览。"""
    job = _mark_job_failed(job_id, message)
    _drop_staged_preview(job_id)
    return job


def recover_orphans():
    """把运行超过 2 小时的任务置 failed，返回处理数量。"""
    cutoff = datetime.now() - ORPHAN_AFTER
    jobs = CustomerImportJob.query.filter(
        CustomerImportJob.status == "running",
        func.coalesce(
            CustomerImportJob.started_at,
            CustomerImportJob.created_at,
        ) < cutoff,
    ).all()
    for job in jobs:
        errors = _load_errors(job.errors_json)
        errors.insert(0, "任务超过 2 小时仍未完成，系统已标记失败")
        job.errors_json = _dump_errors(errors)
        job.status = "failed"
        job.finished_at = datetime.now()
    if jobs:
        db.session.commit()
        for job in jobs:
            _drop_staged_preview(job.id)
    return len(jobs)


def _is_admin(user):
    return bool(
        user is not None
        and getattr(user, "role", None) is not None
        and user.role.name == SUPER_ADMIN
    )


def status_for(job, user):
    """返回任务进度；仅本人或超级管理员可读取，越权抛 PermissionError。"""
    if job is None:
        raise LookupError("导入任务不存在")
    if user is None or (
        job.user_id != getattr(user, "id", None) and not _is_admin(user)
    ):
        raise PermissionError("无权查看该导入任务")

    errors = _load_errors(job.errors_json)
    total = int(job.total_rows or 0)
    processed = int(job.processed_rows or 0)
    percent = 100 if job.status == "succeeded" else (
        min(100, int(processed * 100 / total)) if total else 0
    )
    return {
        "id": job.id,
        "filename": job.filename or "",
        "status": job.status,
        "status_label": STATUS_LABELS.get(job.status, job.status),
        "total_rows": total,
        "processed_rows": processed,
        "success_rows": int(job.success_rows or 0),
        "failed_rows": int(job.failed_rows or 0),
        "progress": percent,
        "terminal": job.status in TERMINAL_STATUSES,
        "errors": errors[:MAX_ERRORS],
        "errors_truncated": int(job.failed_rows or 0) > len(errors),
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
