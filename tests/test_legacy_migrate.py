"""历史数据搬运 CLI / migrate_columns：dry-run 零写库、apply 幂等、grants 表开关。

覆盖割接前人工执行的 ``flask migrate-legacy-data``：

* 默认 dry-run 只 SELECT 计数，不写库、不写 op_logs；
* ``--apply`` 才回填 owner_name 快照、挂接合同、修正 edit⊆view；
* 重复 apply 计数为 0（数据层幂等）；
* 历史 ``grants`` 表默认只报告，``--drop-legacy-grants`` 才删除。
"""
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))  # 保证能 import _env
from _env import setup_env  # noqa: E402

setup_env("runtime_d5_migrate")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from sqlalchemy import inspect, text  # noqa: E402

from app import create_app, init_db  # noqa: E402
from cli.db_init import LEGACY_MIGRATE_ACTION, migrate_columns  # noqa: E402
from extensions import db  # noqa: E402
from models import Contract, Customer, OpLog, User  # noqa: E402

# 测试数据前缀：只清理本文件创建的行，不碰 runtime 库里的其它历史数据。
PREFIX = "LEGACY-T-"


class LegacyMigrateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        with cls.app.app_context():
            init_db()
            admin = User.query.filter_by(username="admin").first()
            cls.admin_id = admin.id
            cls.admin_name = admin.real_name

    def setUp(self):
        self.ctx = self.app.app_context()
        self.ctx.push()
        self._cleanup()

    def tearDown(self):
        db.session.rollback()
        try:
            self._cleanup()
        finally:
            db.session.remove()
            self.ctx.pop()

    # ------------------------------------------------------------------ 夹具
    def _cleanup(self):
        """清掉本文件的数据与 grants 测试表，保证每个用例起点一致。"""
        db.session.execute(
            text("DELETE FROM contracts WHERE contract_no LIKE :p"),
            {"p": PREFIX + "%"},
        )
        db.session.execute(
            text("DELETE FROM customers WHERE customer_no LIKE :p"),
            {"p": PREFIX + "%"},
        )
        db.session.execute(text("DROP TABLE IF EXISTS grants"))
        db.session.commit()

    def _make_customer(self, tag):
        """造一条只有 owner_id、owner_name 为空的老客户（模拟历史数据）。"""
        suffix = uuid.uuid4().hex[:8]
        row = Customer(
            customer_no=f"{PREFIX}{tag}-{suffix}",
            name=f"搬运测试客户{tag}{suffix}",
            owner_id=self.admin_id,
            owner_name=None,
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _make_contract(self, tag, counterparty):
        suffix = uuid.uuid4().hex[:8]
        row = Contract(
            contract_no=f"{PREFIX}{tag}-{suffix}",
            name=f"搬运测试合同{tag}{suffix}",
            counterparty=counterparty,
            type="销售合同",
        )
        db.session.add(row)
        db.session.commit()
        return row.id

    def _owner_name(self, customer_id):
        return db.session.execute(
            text("SELECT owner_name FROM customers WHERE id = :i"),
            {"i": customer_id},
        ).scalar()

    def _log_count(self):
        return OpLog.query.filter_by(action=LEGACY_MIGRATE_ACTION).count()

    def _has_grants_table(self):
        return inspect(db.engine).has_table("grants")

    # ------------------------------------------------------------------ 用例
    def test_dry_run_writes_nothing(self):
        """默认 dry-run：报告有计划，但库里 owner_name 仍为空、op_logs 不新增。"""
        customer_id = self._make_customer("dry")
        logs_before = self._log_count()

        report = migrate_columns()

        self.assertTrue(report["dry_run"])
        self.assertGreaterEqual(report["names_filled"], 1)
        self.assertIsNone(self._owner_name(customer_id))
        self.assertEqual(self._log_count(), logs_before)

    def test_apply_backfills_owner_name_and_links_contract(self):
        """--apply 后姓名快照回填、合同挂接生效，并写一条汇总 op_logs。"""
        customer_id = self._make_customer("apply")
        customer_name = db.session.execute(
            text("SELECT name FROM customers WHERE id = :i"), {"i": customer_id}
        ).scalar()
        contract_id = self._make_contract("apply", customer_name)
        logs_before = self._log_count()

        report = migrate_columns(dry_run=False)

        self.assertFalse(report["dry_run"])
        self.assertGreaterEqual(report["names_filled"], 1)
        self.assertGreaterEqual(report["contracts_linked"], 1)
        self.assertEqual(self._owner_name(customer_id), self.admin_name)
        linked_customer = db.session.execute(
            text("SELECT customer_id FROM contracts WHERE id = :i"),
            {"i": contract_id},
        ).scalar()
        self.assertEqual(linked_customer, customer_id)
        self.assertEqual(self._log_count(), logs_before + 1)

    def test_repeat_apply_is_idempotent(self):
        """第一次 apply 有变更，第二次各项计数均为 0。"""
        self._make_customer("idem")

        migrate_columns(dry_run=False)
        report = migrate_columns(dry_run=False)

        self.assertEqual(report["names_filled"], 0)
        self.assertEqual(report["contracts_linked"], 0)
        self.assertEqual(report["permissions_fixed"], 0)

    def test_legacy_grants_table_kept_unless_flag(self):
        """grants 表：dry-run 只报告；默认 apply 不删；带开关才删。"""
        db.session.execute(text("CREATE TABLE grants (id INTEGER PRIMARY KEY)"))
        db.session.commit()

        dry_report = migrate_columns()
        self.assertTrue(dry_report["legacy_grants_present"])
        self.assertFalse(dry_report["legacy_grants_dropped"])
        self.assertTrue(self._has_grants_table())

        kept_report = migrate_columns(dry_run=False)
        self.assertTrue(kept_report["legacy_grants_present"])
        self.assertFalse(kept_report["legacy_grants_dropped"])
        self.assertTrue(self._has_grants_table())

        dropped_report = migrate_columns(dry_run=False, drop_legacy_grants=True)
        self.assertTrue(dropped_report["legacy_grants_dropped"])
        self.assertFalse(self._has_grants_table())

    def test_cli_defaults_to_dry_run(self):
        """命令注册为 migrate-legacy-data，默认输出计划且不写库。"""
        customer_id = self._make_customer("cli")

        result = self.app.test_cli_runner().invoke(args=["migrate-legacy-data"])

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("dry-run", result.output)
        self.assertIn("将回填姓名快照", result.output)
        self.assertIn("将挂接合同", result.output)
        self.assertIn("将修正 edit⊆view", result.output)
        self.assertIn("legacy grants 表", result.output)
        self.assertIsNone(self._owner_name(customer_id))


if __name__ == "__main__":
    unittest.main()
