"""备份作业：数据库转储 + 附件增量 + 30 份轮转 + 第三处介质镜像。

数据库按实际后端走：
- PostgreSQL：pg_dump（custom 格式，可 pg_restore 精确恢复）
- SQLite（本地开发）：sqlite3 在线备份 API，避免直接复制时写到一半

由计划任务每日 02:00 调用：python -m jobs.backup_job
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from sqlalchemy.engine import make_url  # noqa: E402

from app import create_app  # noqa: E402
from config import BACKUP_DIR, Config, is_postgres  # noqa: E402
from extensions import db  # noqa: E402
from models import get_setting, set_setting  # noqa: E402

NAME_RE = re.compile(r"^backup_\d{8}_\d{6}$")
KEEP = 30

#: 备份目录里数据库文件名（按后端区分，恢复时两个都认）
SQLITE_DB_FILE = "system.db"
PG_DB_FILE = "system.dump"


def database_uri():
    return Config.SQLALCHEMY_DATABASE_URI


def db_dump_name(uri=None):
    return PG_DB_FILE if is_postgres(uri or database_uri()) else SQLITE_DB_FILE



def get_backup_dir():
    custom = (get_setting("backup_dir", "") or "").strip()
    return Path(custom) if custom else BACKUP_DIR


def get_upload_dir():
    from utils.attachments import get_upload_dir as _get

    return _get()


def _dir_size(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _pg_env(url):
    env = os.environ.copy()
    if url.password:
        env["PGPASSWORD"] = url.password
    return env


def _pg_args(url):
    """把连接串拆成 pg_dump/pg_restore 的参数，密码走环境变量不落盘。"""
    args = ["-h", url.host or "127.0.0.1", "-p", str(url.port or 5432)]
    if url.username:
        args += ["-U", url.username]
    args += ["-d", url.database or "shenhui"]
    return args


def _run_pg(command, url):
    try:
        subprocess.run(
            command, env=_pg_env(url), check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError(
            f"未找到 {command[0]}，请先安装 postgresql-client（Ubuntu: apt install postgresql-client）"
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", "ignore").strip()
        raise RuntimeError(f"{command[0]} 失败：{detail}") from exc


def dump_database(target):
    """把当前数据库导出到 target 文件。"""
    uri = database_uri()
    if is_postgres(uri):
        url = make_url(uri)
        _run_pg(["pg_dump", *_pg_args(url), "-Fc", "--no-owner", "--no-privileges",
                 "-f", str(target)], url)
        return PG_DB_FILE

    from config import DB_PATH

    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return SQLITE_DB_FILE


def restore_database(source):
    """用备份文件覆盖当前数据库。"""
    from config import DB_PATH

    uri = database_uri()
    if is_postgres(uri):
        url = make_url(uri)
        _run_pg(["pg_restore", *_pg_args(url), "--clean", "--if-exists",
                 "--no-owner", "--no-privileges", str(source)], url)
        return

    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(DB_PATH))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _existing_db_file(backup_dir):
    for name in (PG_DB_FILE, SQLITE_DB_FILE):
        candidate = backup_dir / name
        if candidate.exists():
            return candidate
    return None


def list_backups():
    base = get_backup_dir()
    if not base.exists():
        return []
    result = []
    for d in sorted(base.glob("backup_*"), reverse=True):
        if not d.is_dir() or not NAME_RE.match(d.name):
            continue
        db_file = _existing_db_file(d)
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
                "has_db": db_file is not None,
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

        # 数据库转储：PG 走 pg_dump，SQLite 走在线备份 API（均不会读到写一半的文件）
        db_file = dump_database(dest / db_dump_name())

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
            "db": db_file,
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
    if not source.is_dir():
        return False, "备份不存在"
    backup_file = _existing_db_file(source)
    if backup_file is None:
        return False, "备份里没有数据库文件"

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

        restore_database(backup_file)
        return True, f"已从 {name} 恢复；恢复前快照 {snapshot['name']}"


if __name__ == "__main__":
    print(run())
