"""备份作业：SQLite 在线备份 + 附件增量 + 30 份轮转 + 第三处介质镜像。

由 Windows 计划任务每日 02:00 调用：python -m jobs.backup_job
"""
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import create_app  # noqa: E402
from config import BACKUP_DIR, DB_PATH  # noqa: E402
from extensions import db  # noqa: E402
from models import get_setting, set_setting  # noqa: E402

NAME_RE = re.compile(r"^backup_\d{8}_\d{6}$")
KEEP = 30


def get_backup_dir():
    custom = (get_setting("backup_dir", "") or "").strip()
    return Path(custom) if custom else BACKUP_DIR


def get_upload_dir():
    from utils.attachments import get_upload_dir as _get

    return _get()


def _dir_size(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def list_backups():
    base = get_backup_dir()
    if not base.exists():
        return []
    result = []
    for d in sorted(base.glob("backup_*"), reverse=True):
        if not d.is_dir() or not NAME_RE.match(d.name):
            continue
        db_file = d / "system.db"
        att_dir = d / "uploads"
        files = sum(1 for p in att_dir.rglob("*") if p.is_file()) if att_dir.exists() else 0
        stamp = d.name[7:]
        try:
            pretty = datetime.strptime(stamp, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pretty = stamp
        result.append(
            {
                "name": d.name,
                "time": pretty,
                "size_mb": round(_dir_size(d) / 1024 / 1024, 2),
                "files": files,
                "has_db": db_file.exists(),
            }
        )
    return result


def run():
    app = create_app()
    with app.app_context():
        base = get_backup_dir()
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = base / f"backup_{stamp}"
        dest.mkdir(parents=True)
        (dest / "uploads").mkdir(exist_ok=True)

        # SQLite 在线备份 API，避免直接复制时写到一半
        src_conn = sqlite3.connect(str(DB_PATH))
        dst_conn = sqlite3.connect(str(dest / "system.db"))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        last_raw = get_setting("last_backup_at", "") or ""
        try:
            last_dt = datetime.fromisoformat(last_raw) if last_raw else None
        except ValueError:
            last_dt = None

        upload = get_upload_dir()
        copied = 0
        if upload.exists():
            for p in upload.rglob("*"):
                if not p.is_file():
                    continue
                mtime = datetime.fromtimestamp(p.stat().st_mtime)
                if last_dt and mtime <= last_dt:
                    continue
                target = dest / "uploads" / p.relative_to(upload)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                copied += 1

        manifest = {
            "created_at": datetime.now().isoformat(),
            "mode": "incremental" if last_dt else "full",
            "attachments": copied,
            "db": "system.db",
        }
        (dest / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 30 份轮转
        backups = sorted(
            [d for d in base.glob("backup_*") if d.is_dir() and NAME_RE.match(d.name)],
            reverse=True,
        )
        removed = 0
        for old in backups[KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
            removed += 1

        # 第三处介质镜像
        mirror = (get_setting("backup_mirror", "") or "").strip()
        if mirror:
            try:
                mirror_path = Path(mirror) / dest.name
                if mirror_path.exists():
                    shutil.rmtree(mirror_path, ignore_errors=True)
                shutil.copytree(dest, mirror_path)
            except OSError:
                pass

        set_setting("last_backup_at", datetime.now().isoformat())
        db.session.commit()
        return {
            "name": dest.name,
            "attachments": copied,
            "size_mb": round(_dir_size(dest) / 1024 / 1024, 2),
            "removed": removed,
        }


def restore(name):
    if not NAME_RE.match(name or ""):
        return False, "备份名称非法"
    source = get_backup_dir() / name
    if not source.is_dir() or not (source / "system.db").exists():
        return False, "备份不存在"

    app = create_app()
    with app.app_context():
        # 恢复前先对当前状态做快照，可回退
        snapshot = run()
        db.session.remove()

        src_att = source / "uploads"
        if src_att.exists():
            target_upload = get_upload_dir()
            for p in src_att.rglob("*"):
                if not p.is_file():
                    continue
                dest = target_upload / p.relative_to(src_att)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)

        src_conn = sqlite3.connect(str(source / "system.db"))
        dst_conn = sqlite3.connect(str(DB_PATH))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return True, f"已从 {name} 恢复；恢复前快照 {snapshot['name']}"


if __name__ == "__main__":
    print(run())
