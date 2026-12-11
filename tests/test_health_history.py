"""D11：客户健康度每日历史、配置快照、360 趋势与补跑任务。"""
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d11_health")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (  # noqa: E402
    Customer,
    CustomerFollowup,
    CustomerHealthScore,
    Dept,
    HealthRuleConfig,
    OpLog,
    Permission,
    Role,
    User,
)
from jobs import health_recalc_job as job  # noqa: E402
from services import customer_health_history_service as history  # noqa: E402
from services import customer_health_service as health  # noqa: E402


NO = "D11H-"


class HealthHistoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        try:
            init_db()
            cls._seed()
        except Exception:
            db.session.remove()
            cls._ctx.pop()
            raise

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _seed(cls):
        role = Role.query.filter_by(name="D11员工").first()
        if role is None:
            role = Role(name="D11员工")
            db.session.add(role)
            db.session.commit()
        dept = Dept.query.filter_by(name="D11销售部").first()
        if dept is None:
            dept = Dept(name="D11销售部", sort=89, dept_type="sales")
            db.session.add(dept)
            db.session.commit()
        for action in ("view", "edit"):
            permission = Permission.query.filter_by(
                dept_id=dept.id, module="customer", action=action
            ).first()
            if permission is None:
                db.session.add(Permission(
                    dept_id=dept.id,
                    module="customer",
                    action=action,
                    allowed=True,
                ))
        user = User.query.filter_by(username="d11_owner").first()
        if user is None:
            user = User(username="d11_owner", password_hash="x")
            db.session.add(user)
        user.real_name = "D11主负责人"
        user.role_id = role.id
        user.dept_id = dept.id
        user.status = "启用"
        user.must_change_password = False
        db.session.commit()
        cls.role_id = role.id
        cls.dept_id = dept.id
        cls.user_id = user.id

    def setUp(self):
        db.session.rollback()
        customer_ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if customer_ids:
            CustomerHealthScore.query.filter(
                CustomerHealthScore.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)
        HealthRuleConfig.query.delete()
        OpLog.query.filter(OpLog.action == job.ACTION).delete(
            synchronize_session=False
        )
        db.session.commit()
        self.customer = Customer(
            customer_no=NO + "BASE",
            name="D11趋势客户",
            std_name="D11趋势客户",
            stage="意向",
            pool_status="private",
            owner_id=self.user_id,
            owner_name="D11主负责人",
            dept_id=self.dept_id,
            created_at=datetime.now() - timedelta(days=400),
        )
        db.session.add(self.customer)
        db.session.commit()
        db.session.add(CustomerFollowup(
            customer_id=self.customer.id,
            follow_date=date.today() - timedelta(days=1),
            way="电话",
            content="D11 健康度快照测试的有效进展记录。",
            status="active",
        ))
        db.session.commit()
        db.session.expire_all()
        self.customer = db.session.get(Customer, self.customer.id)

    def rows(self, *days):
        return (
            CustomerHealthScore.query
            .filter(
                CustomerHealthScore.customer_id == self.customer.id,
                CustomerHealthScore.calc_date.in_(days),
            )
            .order_by(CustomerHealthScore.calc_date)
            .all()
        )

    def login(self):
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.clear()
            session["_user_id"] = str(self.user_id)
            session["_fresh"] = True
        return client

    def test_same_day_upsert_and_cross_day_insert(self):
        day1 = date.today() - timedelta(days=2)
        day2 = date.today() - timedelta(days=1)

        first_stats = history.snapshot_day(day1)
        self.assertEqual(first_stats["failed"], 0)
        first = self.rows(day1)[0]
        first_id = first.id
        first_calculated_at = first.calculated_at

        second_stats = history.snapshot_day(day1)
        self.assertEqual(second_stats["succeeded"], first_stats["succeeded"])
        same_day = self.rows(day1)
        self.assertEqual(len(same_day), 1)
        self.assertEqual(same_day[0].id, first_id)
        self.assertGreaterEqual(
            same_day[0].calculated_at, first_calculated_at
        )

        history.snapshot_day(day2)
        self.assertEqual(len(self.rows(day1, day2)), 2)
        self.assertEqual(self.rows(day1)[0].id, first_id)

    def test_config_changes_leave_old_history_and_new_snapshot_uses_new_config(self):
        old_day = date.today() - timedelta(days=5)
        added_day = date.today() - timedelta(days=4)
        deleted_day = date.today() - timedelta(days=3)
        history.snapshot_day(old_day)
        old = self.rows(old_day)[0]
        old_snapshot = (
            old.score, old.level, old.dimensions_json, old.config_json
        )

        health.update_dimension(
            "stale_days", weight=0, updated_by=self.user_id
        )
        custom = health.add_dimension(
            "D11重点跟进",
            "followup_freq",
            10,
            {"target": 2, "window_days": 30},
            updated_by=self.user_id,
        )
        db.session.commit()
        history.snapshot_day(added_day)

        health.delete_dimension(custom.id, updated_by=self.user_id)
        db.session.commit()
        history.snapshot_day(deleted_day)

        db.session.expire_all()
        old_after = self.rows(old_day)[0]
        self.assertEqual(
            (
                old_after.score,
                old_after.level,
                old_after.dimensions_json,
                old_after.config_json,
            ),
            old_snapshot,
        )

        added = self.rows(added_day)[0]
        deleted = self.rows(deleted_day)[0]
        added_cfg = json.loads(added.config_json)
        deleted_cfg = json.loads(deleted.config_json)
        added_dims = json.loads(added.dimensions_json)
        deleted_dims = json.loads(deleted.dimensions_json)

        self.assertEqual(added_cfg["weights"]["stale_days"], 0)
        self.assertIn(
            "D11重点跟进", [row["label"] for row in added_cfg["dimensions"]]
        )
        self.assertEqual(len(added_dims), 5)
        self.assertNotIn(
            "D11重点跟进", [row["label"] for row in deleted_cfg["dimensions"]]
        )
        self.assertEqual(len(deleted_dims), 4)

    def test_history_and_trend_order(self):
        days = [
            date.today() - timedelta(days=2),
            date.today() - timedelta(days=1),
            date.today(),
        ]
        for day in days:
            history.snapshot_day(day)

        rows = history.history_for(self.customer, days=2)
        self.assertEqual(
            [row["calc_date"] for row in rows],
            [days[2], days[1]],
        )
        self.assertTrue(all(
            {"score", "level", "calculated_at"}.issubset(row)
            for row in rows
        ))
        trend = history.trend_for(self.customer, days=30)
        self.assertEqual(
            [row["date"] for row in trend], days
        )
        self.assertTrue(all(
            set(row) == {"date", "score", "level"} for row in trend
        ))

    def test_customer_360_renders_health_trend(self):
        day1 = date.today() - timedelta(days=1)
        day2 = date.today()
        history.snapshot_day(day1)
        history.snapshot_day(day2)
        response = self.login().get(f"/customers/{self.customer.id}")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="health-history-card"', html)
        self.assertIn("健康度趋势", html)
        self.assertIn(
            "每日 04:00 留档，改配置不影响历史。", html
        )
        latest = self.rows(day2)[0]
        self.assertIn(
            f'data-health-date="{day2.isoformat()}"', html
        )
        self.assertIn(
            f'data-health-score="{latest.score}"', html
        )

    def test_job_day_argument_backfills_and_writes_op_log(self):
        target = date.today() - timedelta(days=4)
        output = StringIO()
        with redirect_stdout(output):
            code = job.main(["--day", target.isoformat()])
        self.assertEqual(code, 0)
        self.assertEqual(len(self.rows(target)), 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["day"], target.isoformat())
        self.assertEqual(payload["failed"], 0)
        log = OpLog.query.filter_by(
            action=job.ACTION, object_id=target.isoformat()
        ).order_by(OpLog.id.desc()).first()
        self.assertIsNotNone(log)
        self.assertIn("重算客户数", log.detail)
        self.assertIn("失败数", log.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
