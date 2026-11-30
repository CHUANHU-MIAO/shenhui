"""AI 识别作业的进度登记（进程内，无需 Redis/消息队列）。

一次识别在后台线程里跑，前端轮询进度：
- OCR 阶段：附件 → 文字（可能十几秒到一分钟）
- 字段阶段：文字 → 标准字段（几秒）

waitress 是单进程多线程，作业表放模块级字典即可；进程重启后作业丢失，
前端会得到 404，重新识别即可。临时文件在作业结束、放弃或超时后删除。
"""
import threading
import time
import uuid
from pathlib import Path

_LOCK = threading.RLock()
_JOBS = {}
# 作业结果最多保留 30 分钟，足够用户核对；超时后连临时文件一起清掉
_TTL_SECONDS = 30 * 60


def _remove_temp(job):
    path = job.get("temp_path")
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_locked():
    cutoff = time.time() - _TTL_SECONDS
    for job_id, job in list(_JOBS.items()):
        if job.get("updated_at", job.get("created_at", 0)) < cutoff:
            _JOBS.pop(job_id, None)
            _remove_temp(job)


def create(user_id, user_name, cid, aid, temp_path, source_path, filename, mime, preview_kind, **extra):
    """登记一个作业。temp_path 为 None 表示识别已入库的附件。"""
    job_id = uuid.uuid4().hex
    now = time.time()
    job = {
        "job_id": job_id,
        "user_id": user_id,
        "user_name": user_name,
        "cid": cid,
        "aid": aid,
        "temp_path": str(temp_path) if temp_path else None,
        "source_path": str(source_path) if source_path else None,
        "filename": filename or "",
        "mime": mime or "",
        "preview_kind": preview_kind,
        "stage": "queued",
        "message": "正在上传文件…",
        "progress": 2,
        "pages": 0,
        "elapsed": 0,
        "fields": {},
        "extra": "",
        "raw": "",
        "error": "",
        "created_at": now,
        "updated_at": now,
    }
    job.update(extra)  # 扩展字段（如时效识别的 biz_no），不影响既有调用
    with _LOCK:
        _cleanup_locked()
        _JOBS[job_id] = job
    return job_id


def get(job_id):
    with _LOCK:
        _cleanup_locked()
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def update(job_id, **changes):
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        job.update(changes)
        job["updated_at"] = time.time()
        job["elapsed"] = round(job["updated_at"] - job["created_at"], 1)


def remove(job_id):
    """删除作业并清理临时文件（保存成功或用户放弃时调用）。"""
    with _LOCK:
        job = _JOBS.pop(job_id, None)
    if job:
        _remove_temp(job)
