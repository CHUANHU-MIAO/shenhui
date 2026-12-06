"""数据库自举：首次启动时创建目标库，并把"连不上"的原因说清楚（D93）。

为什么需要
----------
一键启动脚本负责"起 PostgreSQL 进程"，但**不负责建库**：`shenhui` 库在开发机上是
手工 `CREATE DATABASE` 建的，换一台电脑克隆代码后，第一处卡点就是
``FATAL: database "shenhui" does not exist``，界面上只显示"连不上数据库"。

本模块在启动链路（``check_db.py`` / ``app.py`` / ``init-db``）上做一次**幂等自举**：
连 ``postgres`` 维护库 → 目标库不存在就 ``CREATE DATABASE``（UTF8 / template0）。
库已存在时只做一次只读查询，开销可忽略。

错误分诊（把"连不上"翻译成可执行的下一步）
------------------------------------------
* 连不上主机/端口 → PostgreSQL 没启动、端口不对、被防火墙拦；
* 认证失败 → ``pg_hba.conf`` 要求密码，或连接串里的用户/密码不对；
* 建库无权限 → 当前账号没有 ``CREATEDB``；
* 其他 → 原样抛出底层错误，便于排查。
"""
from __future__ import annotations

import os
import re

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, ProgrammingError

# 连接超时（秒）：避免"主机不可达"时无限等待把启动脚本卡住。可用环境变量覆盖。
CONNECT_TIMEOUT = int(os.environ.get("SHENHUI_DB_CONNECT_TIMEOUT", "5") or 5)

# 库名只允许常规标识符（本项目的库名都是小写字母/数字/下划线），
# 这样拼进 CREATE DATABASE 的标识符是安全的，不需要额外引号处理。
_SAFE_DATABASE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DatabaseBootstrapError(RuntimeError):
    """数据库不可用，且本模块无法自动修复；message 里带"下一步该做什么"。"""


def _maintenance_url(url):
    """同一个实例上的维护库 ``postgres``（建库必须在它上面执行）。"""
    return url.set(database="postgres")


def describe_target(uri=None):
    """给日志/报错用的一行目标描述（隐藏密码）。"""
    from config import database_uri

    url = make_url(uri or database_uri())
    return f"{url.host or '127.0.0.1'}:{url.port or 5432}/{url.database}"


def ensure_database_exists(uri=None):
    """确保连接串里的目标库存在。

    返回 ``"exists"`` / ``"created"``；无法确认或无法创建时抛
    :class:`DatabaseBootstrapError`（message 已包含原因与处理办法）。
    """
    from config import database_uri

    url = make_url(uri or database_uri())
    name = url.database
    host = url.host or "127.0.0.1"
    port = url.port or 5432
    where = f"PostgreSQL {host}:{port}"

    if not name:
        raise DatabaseBootstrapError(
            f"连接串里没有库名（{where}）。请设置 SHENHUI_DATABASE_URL，"
            "例如 postgresql://postgres@127.0.0.1:5432/shenhui"
        )
    if not _SAFE_DATABASE_NAME.match(name):
        raise DatabaseBootstrapError(
            f"库名 {name!r} 不是常规标识符，拒绝自动建库；请人工创建后重试。"
        )

    engine = create_engine(
        _maintenance_url(url),
        isolation_level="AUTOCOMMIT",
        connect_args={
            "connect_timeout": CONNECT_TIMEOUT,
            # gssencmode=disable：libpq 默认先做 GSS 加密协商，个别 Windows 环境
            # 会在这一步卡到超时（表现为 connection timeout expired）。本系统用
            # trust/scram，不需要 GSS（D93 现场排查项）。
            "gssencmode": os.environ.get("SHENHUI_DB_GSSENCMODE", "disable"),
        },
    )
    try:
        try:
            with engine.connect() as connection:
                exists = connection.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": name},
                ).scalar()
                if exists:
                    return "exists"
                connection.execute(
                    text(f'CREATE DATABASE "{name}" ENCODING \'UTF8\' TEMPLATE template0')
                )
                return "created"
        except OperationalError as exc:
            raise DatabaseBootstrapError(
                f"连不上 {where}：{_root_error(exc)}\n"
                "  处理：1) 数据库进程没起？双击 pg\\start_pg.bat 或让一键启动拉起；\n"
                "        2) 端口不是 5432？设 SHENHUI_PG_PORT / SHENHUI_DATABASE_URL；\n"
                "        3) 认证失败？检查 pg_hba.conf 与本机 trust 配置。"
            ) from exc
        except ProgrammingError as exc:
            raise DatabaseBootstrapError(
                f"库 {name!r} 不存在，但当前账号没有建库权限：{_root_error(exc)}\n"
                "  处理：用超级用户执行 CREATE DATABASE "
                f'"{name}" ENCODING \'UTF8\' TEMPLATE template0; 后重试，'
                "或改用有 CREATEDB 权限的账号。"
            ) from exc
    finally:
        engine.dispose()


def _root_error(exc):
    """取底层驱动错误的一句话描述（psycopg 的 exc.orig 比 SQLAlchemy 包装更可读）。"""
    orig = getattr(exc, "orig", None)
    text_ = str(orig if orig is not None else exc).strip()
    return text_.splitlines()[0] if text_ else exc.__class__.__name__
