"""Alembic environment: PostgreSQL only, using the application's SQLAlchemy metadata."""
from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy.engine import make_url

PROJECT_ROOT = Path(__file__).resolve().parents[2]
APP_DIR = PROJECT_ROOT / "shenhui_app"
for path in (PROJECT_ROOT, APP_DIR):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)

from app import create_app  # noqa: E402
from extensions import db  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

app = create_app()
with app.app_context():
    database_url = app.config["SQLALCHEMY_DATABASE_URI"]
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        raise RuntimeError(
            f"Alembic 仅支持 PostgreSQL，当前连接方言为 {url.get_backend_name()!r}"
        )

    # ConfigParser 使用 % 插值；密码中的百分号必须先转义。
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    target_metadata = db.metadata

    def run_migrations_offline() -> None:
        context.configure(
            url=database_url,
            target_metadata=target_metadata,
            literal_binds=True,
            compare_type=True,
            dialect_opts={"paramstyle": "named"},
        )
        with context.begin_transaction():
            context.run_migrations()

    def run_migrations_online() -> None:
        with db.engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                transactional_ddl=True,
            )
            with context.begin_transaction():
                context.run_migrations()

    try:
        if context.is_offline_mode():
            run_migrations_offline()
        else:
            run_migrations_online()
    finally:
        # 程序化调用（versioning.prepare_database）会为每次迁移新建一个临时
        # Flask app/Engine；用完立即释放，避免连接池与 ResourceWarning 泄漏。
        if not context.is_offline_mode():
            db.engine.dispose()
