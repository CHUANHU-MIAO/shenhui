"""数据库后端切换（PostgreSQL 为主、SQLite 兜底）的单元测试。

不需要真实数据库：只校验连接串归一、生产模式守卫、以及 PG 方言下的建表 DDL。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from config import normalize_database_url  # noqa: E402


class TestDatabaseUrl(unittest.TestCase):

    def test_postgres_scheme_normalized_to_psycopg(self):
        self.assertEqual(
            normalize_database_url("postgres://u:p@10.0.0.5:5432/shenhui"),
            "postgresql+psycopg://u:p@10.0.0.5:5432/shenhui")
        self.assertEqual(
            normalize_database_url("postgresql://u:p@127.0.0.1/shenhui"),
            "postgresql+psycopg://u:p@127.0.0.1/shenhui")
        self.assertEqual(
            normalize_database_url("postgresql+psycopg2://u:p@127.0.0.1/shenhui"),
            "postgresql+psycopg://u:p@127.0.0.1/shenhui")

    def test_already_normalized_kept(self):
        url = "postgresql+psycopg://u:p@127.0.0.1:5432/shenhui"
        self.assertEqual(normalize_database_url(url), url)

    def test_empty_falls_back_to_sqlite(self):
        self.assertEqual(normalize_database_url(""), "")
        self.assertEqual(normalize_database_url(None), "")

    def test_env_drives_uri(self):
        import config

        old = os.environ.get("SHENHUI_DATABASE_URL")
        try:
            os.environ["SHENHUI_DATABASE_URL"] = "postgres://u:p@db:5432/shenhui"
            self.assertTrue(config.database_uri().startswith("postgresql+psycopg://"))
            self.assertTrue(config.is_postgres(config.database_uri()))
            del os.environ["SHENHUI_DATABASE_URL"]
            # 2026-12-03 起本地也统一 PostgreSQL，不再回落 SQLite。
            self.assertTrue(config.database_uri().startswith("postgresql+psycopg://"))
            self.assertTrue(config.is_postgres(config.database_uri()))
        finally:
            if old is None:
                os.environ.pop("SHENHUI_DATABASE_URL", None)
            else:
                os.environ["SHENHUI_DATABASE_URL"] = old


class TestPostgresDdl(unittest.TestCase):
    """PG 方言下的建表语句：id 自增、金额精确十进制、无 SQLite 专有类型。"""

    @classmethod
    def setUpClass(cls):
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.schema import CreateTable

        from models import Contract, Payment

        cls.dialect = postgresql.dialect()
        cls.contract_ddl = str(CreateTable(Contract.__table__).compile(dialect=cls.dialect))
        cls.payment_ddl = str(CreateTable(Payment.__table__).compile(dialect=cls.dialect))

    def test_ids_use_serial(self):
        self.assertIn("id SERIAL NOT NULL", self.contract_ddl)

    def test_money_is_numeric(self):
        self.assertIn("amount NUMERIC(14, 2)", self.contract_ddl)
        self.assertIn("amount NUMERIC(14, 2)", self.payment_ddl)
        self.assertNotIn("FLOAT", self.contract_ddl.upper())

    def test_no_sqlite_types(self):
        for token in ("DATETIME", "AUTOINCREMENT", "BLOB"):
            self.assertNotIn(token, self.contract_ddl.upper())

    def test_views_have_no_if_not_exists(self):
        from views.finance import VIEW_SQL

        for name, ddl in VIEW_SQL.items():
            self.assertNotIn("IF NOT EXISTS", ddl.upper(), f"{name} 用了 PG 不支持的三段式")


class TestPostgresStatements(unittest.TestCase):
    """代表性查询在 PG 方言下能编译出合法 SQL（不需要真库）。"""

    @classmethod
    def setUpClass(cls):
        from sqlalchemy.dialects import postgresql

        cls.dialect = postgresql.dialect()

    def _sql(self, stmt):
        return str(stmt.compile(dialect=self.dialect))

    def test_keyword_search_uses_ilike(self):
        from sqlalchemy import or_, select

        from models import Contract

        stmt = select(Contract.id).where(
            or_(Contract.name.ilike("%甲方%"), Contract.counterparty.ilike("%甲方%")))
        self.assertIn("ILIKE", self._sql(stmt).upper())

    def test_prefix_and_in_filters(self):
        from sqlalchemy import select

        from models import Contract

        stmt = select(Contract.id).where(
            Contract.contract_no.like("HT-2026-%"), Contract.status.in_(["pending", "active"]))
        sql = self._sql(stmt)
        self.assertIn("LIKE", sql.upper())
        self.assertIn("IN (", sql.upper())

    def test_boolean_and_order_by(self):
        from sqlalchemy import select

        from models import Contract

        stmt = (select(Contract.id)
                .where(Contract.snapshot_stale.is_(True))
                .order_by(Contract.end_date.asc()))
        sql = self._sql(stmt)
        self.assertIn("IS true", sql)
        self.assertIn("ORDER BY contracts.end_date ASC", sql)

    def test_bulk_delete_with_not_in(self):
        from sqlalchemy import delete

        from models import Permission

        stmt = delete(Permission).where(~Permission.module.in_(["contract"]))
        sql = self._sql(stmt)
        self.assertIn("DELETE FROM permissions", sql)
        self.assertIn("NOT IN", sql.upper())


class TestProdGuard(unittest.TestCase):
    """生产模式缺 PG 连接串时必须启动失败，避免静默落到本地文件库。"""

    def test_prod_without_postgres_raises(self):
        from app import create_app
        from config import Config

        class SqliteConfig(Config):
            SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"

        old = os.environ.get("SHENHUI_ENV")
        os.environ["SHENHUI_ENV"] = "prod"
        try:
            with self.assertRaises(RuntimeError):
                create_app(SqliteConfig)
        finally:
            if old is None:
                os.environ.pop("SHENHUI_ENV", None)
            else:
                os.environ["SHENHUI_ENV"] = old


if __name__ == "__main__":
    unittest.main()
