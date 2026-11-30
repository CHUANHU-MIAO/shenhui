import sqlite3

from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from sqlalchemy import event
from sqlalchemy.engine import Engine

db = SQLAlchemy()
login_manager = LoginManager()
csrf = CSRFProtect()

login_manager.login_view = "auth.login"
login_manager.login_message = "请先登录"
login_manager.session_protection = "basic"


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_connection, connection_record):
    """SQLite 连接级参数：WAL 让读写不互相阻塞，busy_timeout 让写等锁而不是立刻报错。

    waitress 默认 8 线程共享一个数据库文件，默认的 rollback journal 模式下
    写会阻塞读，并发保存合同时容易出现 "database is locked"。
    WAL + busy_timeout 是 SQLite 的单机并发标准解（不需要换库）。
    迁到 PostgreSQL 后本监听自然不生效（连接不是 sqlite3.Connection）。
    """
    if not isinstance(dbapi_connection, sqlite3.Connection):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()
