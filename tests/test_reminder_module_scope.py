"""到期提醒作业的交付模块开关（D107）。

背景：``SHENHUI_OFF_MODULES`` 只裁 Web 入口，``reminder_job`` 仍会直查合同与
时效表并发邮件（客户已关闭的模块照样收到提醒）。本文件锁定：

1. 合同模块关闭 → 不收集合同；时效模块关闭 → 不收集时效；两者都关 → 空列表；
2. 两者都关时 ``run()`` 整次跳过：不发信、不写 ReminderLog、不动 last_remind_at；
3. 只关其一时，另一类仍按原口径提醒。
"""
import os
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_reminder_scope")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from jobs import reminder_job  # noqa: E402
from models import (  # noqa: E402
    Contract, ExpiryItem, ReminderLog, User, get_setting, set_setting,
)
from services import reminder_service as reminders  # noqa: E402

CONTRACT_NO = "D107-C-0001"
EXPIRY_NO = "D107-E-0001"


class ReminderModuleScopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with cls.app.app_context():
            init_db()
            cls._seed()

    @classmethod
    def _seed(cls):
        admin = User.query.filter_by(username="admin").one()
        admin.email = "d107_owner@example.com"
        admin.must_change_password = False
        set_setting("remind_enabled", "1")
        set_setting("mail_mode", "owner")
        set_setting("remind_w1", "10")
        set_setting("remind_w2", "3")
        today = date.today()

        for row in Contract.query.filter_by(contract_no=CONTRACT_NO).all():
            db.session.delete(row)
        for row in ExpiryItem.query.filter_by(item_no=EXPIRY_NO).all():
            db.session.delete(row)
        db.session.commit()

        db.session.add(Contract(
            contract_no=CONTRACT_NO, name="D107 测试合同",
            status="active", end_date=today + timedelta(days=5),
            owner_id=admin.id, owner_name=admin.real_name,
        ))
        db.session.add(ExpiryItem(
            item_no=EXPIRY_NO, name="D107 测试证照", category="证照",
            status="有效", expiry_date=today + timedelta(days=5),
            owner_id=admin.id, owner_name=admin.real_name,
        ))
        db.session.commit()
        cls.admin_id = admin.id

    def setUp(self):
        # 每个用例自己设置开关；_env 已在导入前清掉外层的该变量。
        os.environ["SHENHUI_OFF_MODULES"] = "contract,expiry"

    def tearDown(self):
        os.environ.pop("SHENHUI_OFF_MODULES", None)

    # ------------------------------------------------------------ collect_hits
    def test_both_modules_off_collects_nothing(self):
        os.environ["SHENHUI_OFF_MODULES"] = "contract,expiry"
        with self.app.app_context():
            self.assertEqual(reminders.collect_hits(), [])

    def test_expiry_off_keeps_contract_only(self):
        os.environ["SHENHUI_OFF_MODULES"] = "expiry"
        with self.app.app_context():
            items = reminders.collect_hits()
        self.assertEqual({i["biz_type"] for i in items}, {"contract"})

    def test_contract_off_keeps_expiry_only(self):
        os.environ["SHENHUI_OFF_MODULES"] = "contract"
        with self.app.app_context():
            items = reminders.collect_hits()
        self.assertEqual({i["biz_type"] for i in items}, {"expiry"})

    def test_both_on_collects_both(self):
        os.environ["SHENHUI_OFF_MODULES"] = ""
        with self.app.app_context():
            items = reminders.collect_hits()
        self.assertEqual({i["biz_type"] for i in items}, {"contract", "expiry"})

    # ------------------------------------------------------------ run()
    def test_run_skips_when_both_modules_off(self):
        os.environ["SHENHUI_OFF_MODULES"] = "contract,expiry"
        with self.app.app_context():
            before_logs = ReminderLog.query.count()
            before_last = get_setting("last_remind_at", "")
        with patch.object(reminder_job, "send_mail", return_value=(True, "ok")) as mail:
            result = reminder_job.run()
        self.assertFalse(result["enabled"])
        self.assertIn("已关闭", result["message"])
        mail.assert_not_called()
        with self.app.app_context():
            self.assertEqual(ReminderLog.query.count(), before_logs)
            self.assertEqual(get_setting("last_remind_at", ""), before_last)

    def test_run_with_expiry_off_sends_contract_only(self):
        os.environ["SHENHUI_OFF_MODULES"] = "expiry"
        with patch.object(reminder_job, "send_mail", return_value=(True, "ok")) as mail:
            result = reminder_job.run()
        self.assertTrue(result.get("enabled", True))
        mail.assert_called()
        with self.app.app_context():
            rows = ReminderLog.query.filter(
                ReminderLog.send_date == date.today()
            ).all()
        self.assertTrue(rows)
        self.assertEqual({row.biz_type for row in rows}, {"contract"})


if __name__ == "__main__":
    unittest.main()
