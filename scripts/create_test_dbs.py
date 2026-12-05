"""测试库初始化脚本 · 幂等建库。

用途：
    tests/*.py 里的测试按 SHENHUI_DATA_DIR 的目录名（runtime_xxx）推导 PostgreSQL 库名，
    但仓库里没有建库动作。换一台机器时库不存在，测试会整片报"库不存在"。
    本脚本扫描 tests/*.py 提取全部 runtime_* 库名，补上主库 shenhui，一次性建好。

运行：
    python scripts\\create_test_dbs.py            # 建缺失的库，已存在的跳过
    python scripts\\create_test_dbs.py --dry-run  # 只打印将要做的事，不修改任何库

说明：
    - 幂等：重复执行不会重复建库，全部已存在时输出 created=0 skipped=N total=N。
    - 连接串默认 postgresql://postgres@127.0.0.1:5432/postgres（本机 trust 免密），
      可用环境变量 SHENHUI_ADMIN_DATABASE_URL 覆盖。
    - 只建库，不建表；表结构由 Alembic 迁移负责。
    - 失败时打印原因并以非 0 退出码结束（成功为 0）。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "tests"

MAIN_DB = "shenhui"
ADMIN_URL_ENV = "SHENHUI_ADMIN_DATABASE_URL"
DEFAULT_ADMIN_URL = "postgresql://postgres@127.0.0.1:5432/postgres"

# 测试文件里以 SHENHUI_DATA_DIR = ROOT / "runtime_xxx" 的形式出现
DB_NAME_PATTERN = re.compile(r"runtime_[a-z0-9_]+")
VALID_DB_NAME = re.compile(r"^(?:runtime_[a-z0-9_]+|shenhui)$")

CREATE_SQL = sql.SQL(
    "CREATE DATABASE {} OWNER postgres ENCODING 'UTF8' TEMPLATE template0"
)


def collect_db_names() -> tuple[list[str], int]:
    """扫描 tests/*.py，收集 runtime_* 库名，外加主库 shenhui。

    返回 (去重排序后的库名列表, 扫描到的测试文件数)。
    """
    names: set[str] = set()
    files = sorted(TESTS_DIR.glob("*.py"))
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"警告：读取 {path.name} 失败，已跳过：{exc}")
            continue
        for match in DB_NAME_PATTERN.findall(text):
            name = match.rstrip("_")
            if name != "runtime":
                names.add(name)
    names.add(MAIN_DB)
    return sorted(names), len(files)


def existing_databases(conn: psycopg.Connection) -> set[str]:
    """取当前实例上已存在的库名。"""
    with conn.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database")
        return {row[0] for row in cur.fetchall()}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按 tests/*.py 里的 runtime_* 目录名，幂等创建本地 PostgreSQL 测试库"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要做的事，不执行 CREATE DATABASE",
    )
    args = parser.parse_args()

    if not TESTS_DIR.is_dir():
        print(f"错误：测试目录不存在：{TESTS_DIR}")
        print("created=0 skipped=0 total=0")
        return 1

    names, file_count = collect_db_names()
    total = len(names)
    print(f"扫描 tests/*.py：{file_count} 个文件，待检查 {total} 个库（含主库 {MAIN_DB}）")

    env_url = os.environ.get(ADMIN_URL_ENV, "").strip()
    admin_url = env_url or DEFAULT_ADMIN_URL
    if env_url:
        print(f"连接：使用环境变量 {ADMIN_URL_ENV} 指定的管理库")
    else:
        print(f"连接：{DEFAULT_ADMIN_URL}")

    if args.dry_run:
        print("[dry-run] 只打印计划，不建立或修改任何数据库。")

    created = 0
    skipped = 0
    failures: list[str] = []

    try:
        conn = psycopg.connect(admin_url, autocommit=True)
    except Exception as exc:  # 连接失败：打印原因并以非 0 退出
        print(f"错误：无法连接管理库：{exc}")
        print(f"created=0 skipped=0 total={total}")
        return 1

    with conn:
        existing = existing_databases(conn)
        for index, name in enumerate(names, 1):
            if not VALID_DB_NAME.match(name):
                failures.append(f"{name}: 库名不合法，已拒绝")
                print(f"[{index}/{total}] 失败 {name}：库名不合法，已拒绝")
                continue
            if name in existing:
                skipped += 1
                print(f"[{index}/{total}] 跳过 {name}：已存在")
                continue
            if args.dry_run:
                created += 1
                print(f"[{index}/{total}] 将创建 {name}（dry-run，未执行）")
                continue
            try:
                with conn.cursor() as cur:
                    cur.execute(CREATE_SQL.format(sql.Identifier(name)))
                created += 1
                print(f"[{index}/{total}] 已创建 {name}")
            except Exception as exc:
                failures.append(f"{name}: {exc}")
                print(f"[{index}/{total}] 失败 {name}：{exc}")

    print(f"created={created} skipped={skipped} total={total}")
    if failures:
        print("失败明细：")
        for item in failures:
            print(f"  - {item}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
