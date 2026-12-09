"""D62 std_name 重算入口回归测试。

覆盖：
1. dry-run 只读，零写库；
2. 修改名称归一配置后 apply 生效，且 op_logs 记录前后值；
3. 重算后出现重名时 apply 被拒、零写入；
4. 链式改名（A → B_old、B → C_old）两阶段写入，不触发唯一索引错误；
5. 重复 apply 幂等，第二次变更数为 0。

环境隔离按 tests/_env.py 约定：``setup_env`` 必须在 ``import app`` 之前调用。
"""
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _env import setup_env  # noqa: E402

setup_env("runtime_d2_stdname")

from sqlalchemy import update  # noqa: E402

from app import create_app, init_db  # noqa: E402
from domain.masterdata import (  # noqa: E402
    NAME_STRIP_BRACKETS_SETTING,
    NAME_SUFFIXES_SETTING,
    name_key,
)
from extensions import db  # noqa: E402
from models import Customer, OpLog, Setting, set_setting  # noqa: E402
from services import customer_stdname_service as svc  # noqa: E402

NAME_PRE = "重算标准名测试"
RULE_SETTING_KEYS = (NAME_SUFFIXES_SETTING, NAME_STRIP_BRACKETS_SETTING)


class StdNameRecomputeBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        with cls.app.app_context():
            init_db()

    def setUp(self):
        with self.app.app_context():
            self._wipe()

    @classmethod
    def _wipe(cls):
        ids = [
            row.id for row in Customer.query.filter(
                Customer.name.like(NAME_PRE + "%")).all()
        ]
        if ids:
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False)
        OpLog.query.filter_by(action=svc.ACTION_RECALC_STD_NAME).delete(
            synchronize_session=False)
        Setting.query.filter(Setting.key.in_(RULE_SETTING_KEYS)).delete(
            synchronize_session=False)
        db.session.commit()

    def _seed(self, name, old_std_name=None):
        """建一条有效客户；需要模拟旧规则结果时用 Core UPDATE 覆盖 std_name。"""
        customer_no = "KHD2" + uuid.uuid4().hex[:16].upper()
        with self.app.app_context():
            customer = Customer(
                customer_no=customer_no, name=name, type="企业",
                status="合作中", is_deleted=False,
            )
            db.session.add(customer)
            db.session.flush()
            customer_id = customer.id
            if old_std_name is not None:
                db.session.execute(
                    update(Customer)
                    .where(Customer.id == customer_id)
                    .values(std_name=old_std_name)
                    .execution_options(synchronize_session=False)
                )
            db.session.commit()
        return customer_id, customer_no

    def _set_rules(self, suffixes=None):
        with self.app.app_context():
            if suffixes is None:
                Setting.query.filter_by(key=NAME_SUFFIXES_SETTING).delete(
                    synchronize_session=False)
            else:
                set_setting(NAME_SUFFIXES_SETTING, suffixes)
            # 去括号开关回到默认值，避免用例之间互相污染。
            Setting.query.filter_by(key=NAME_STRIP_BRACKETS_SETTING).delete(
                synchronize_session=False)
            db.session.commit()

    def _std(self, customer_id):
        with self.app.app_context():
            return db.session.get(Customer, customer_id).std_name

    def _change_for(self, report, customer_id):
        for item in report["changes"]:
            if item["id"] == customer_id:
                return item
        return None


class TestStdNameRecompute(StdNameRecomputeBase):
    def test_01_dry_run_is_zero_write(self):
        customer_id, _customer_no = self._seed(NAME_PRE + "应用公司")
        self._set_rules("应用,有限公司,集团,公司")

        with self.app.app_context():
            before_std = db.session.get(Customer, customer_id).std_name
            before_logs = OpLog.query.count()

            report = svc.dry_run()

            after_std = db.session.get(Customer, customer_id).std_name
            after_logs = OpLog.query.count()

        self.assertEqual(after_std, before_std, "dry-run 不允许改数据")
        self.assertEqual(after_logs, before_logs, "dry-run 不允许写日志")
        self.assertEqual(report["conflicts"], [])

        change = self._change_for(report, customer_id)
        self.assertIsNotNone(change, "应按新规则算出变更")
        self.assertEqual(change["old_std_name"], before_std)
        self.assertEqual(change["new_std_name"], NAME_PRE)
        with self.app.app_context():
            self.assertEqual(change["new_std_name"], name_key(NAME_PRE + "应用公司"))

    def test_02_apply_after_rule_change_writes_logs(self):
        customer_id, customer_no = self._seed(NAME_PRE + "应用公司")
        old_std = self._std(customer_id)
        self._set_rules("应用,有限公司,集团,公司")

        with self.app.app_context():
            report = svc.apply()
            row = db.session.get(Customer, customer_id)
            log = OpLog.query.filter_by(
                action=svc.ACTION_RECALC_STD_NAME,
                object_id=customer_no,
            ).first()

        self.assertGreaterEqual(report["applied"], 1)
        self.assertEqual(report["logs"], report["applied"])
        self.assertEqual(row.std_name, NAME_PRE)
        self.assertIsNotNone(log, "重算必须逐条写 op_logs")
        self.assertIn(old_std, log.detail or "")
        self.assertIn(NAME_PRE, log.detail or "")
        self.assertIn("→", log.detail or "")

    def test_03_apply_rejects_conflicts_with_zero_write(self):
        first_id, first_no = self._seed(NAME_PRE + "冲突测试分部")
        second_id, second_no = self._seed(NAME_PRE + "冲突测试")
        self._set_rules("分部,有限公司,集团,公司")

        with self.app.app_context():
            before = {
                row.id: row.std_name
                for row in Customer.query.filter(
                    Customer.id.in_([first_id, second_id])).all()
            }
            before_logs = OpLog.query.count()
            report = svc.dry_run()

        conflict = None
        for group in report["conflicts"]:
            ids = {item["id"] for item in group["customers"]}
            if ids == {first_id, second_id}:
                conflict = group
                break
        self.assertIsNotNone(conflict, "重算后同名必须被识别为冲突组")
        self.assertEqual(conflict["new_std_name"], NAME_PRE + "冲突测试")
        self.assertIn(first_no, {item["customer_no"] for item in conflict["customers"]})
        self.assertIn(second_no, {item["customer_no"] for item in conflict["customers"]})

        with self.app.app_context():
            with self.assertRaises(svc.StdNameConflictError) as ctx:
                svc.apply()
            after = {
                row.id: row.std_name
                for row in Customer.query.filter(
                    Customer.id.in_([first_id, second_id])).all()
            }
            after_logs = OpLog.query.count()

        self.assertTrue(ctx.exception.report["conflicts"])
        self.assertEqual(after, before, "冲突时不允许写入任何一行")
        self.assertEqual(after_logs, before_logs, "冲突时不允许写操作日志")

    def test_04_chain_rename_uses_two_phase_write(self):
        # A 旧值「链键甲」→ 新值「链键乙」（= B 的旧值）
        # B 旧值「链键乙」→ 新值「链键丙」
        # 逐条直接写最终值会先撞上 B 仍占用的唯一索引。
        first_id, _first_no = self._seed(
            NAME_PRE + "链键乙", old_std_name=NAME_PRE + "链键甲")
        second_id, _second_no = self._seed(
            NAME_PRE + "链键丙", old_std_name=NAME_PRE + "链键乙")

        with self.app.app_context():
            report = svc.dry_run()
            first_change = self._change_for(report, first_id)
            second_change = self._change_for(report, second_id)
            self.assertEqual(first_change["new_std_name"], NAME_PRE + "链键乙")
            self.assertEqual(second_change["new_std_name"], NAME_PRE + "链键丙")
            self.assertEqual(first_change["new_std_name"], second_change["old_std_name"])
            self.assertEqual(report["conflicts"], [])

            result = svc.apply()
            first_std = db.session.get(Customer, first_id).std_name
            second_std = db.session.get(Customer, second_id).std_name

        self.assertGreaterEqual(result["applied"], 2)
        self.assertEqual(first_std, NAME_PRE + "链键乙")
        self.assertEqual(second_std, NAME_PRE + "链键丙")

    def test_05_second_apply_is_idempotent(self):
        self._seed(NAME_PRE + "幂等公司")
        self._set_rules("幂等,有限公司,集团,公司")

        with self.app.app_context():
            first = svc.apply()
            log_count = OpLog.query.filter_by(
                action=svc.ACTION_RECALC_STD_NAME).count()
            second = svc.apply()
            log_count_after = OpLog.query.filter_by(
                action=svc.ACTION_RECALC_STD_NAME).count()

        self.assertGreaterEqual(first["applied"], 1)
        self.assertEqual(second["applied"], 0)
        self.assertEqual(second["changed_count"], 0)
        self.assertEqual(log_count_after, log_count, "第二次不应再写日志")


if __name__ == "__main__":
    unittest.main()
