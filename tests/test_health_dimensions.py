"""D6：可配置健康度维度、指标参数、评分与看板维护权限。"""
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _env import setup_env  # noqa: E402

setup_env("runtime_d6_health")
sys.path.insert(0, str(ROOT / "shenhui_app"))

from app import create_app, init_db  # noqa: E402
from extensions import db  # noqa: E402
from models import (Customer, CustomerFollowup, Dept, HealthRuleConfig,  # noqa: E402
                    Permission, Role, User)
from services import customer_health_service as health  # noqa: E402

NO = "D6H-"


class HealthDimensionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["WTF_CSRF_ENABLED"] = False
        cls.app.config["TESTING"] = True
        cls._ctx = cls.app.app_context()
        cls._ctx.push()
        init_db()
        cls._seed()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls._ctx.pop()

    @classmethod
    def _role(cls, name):
        row = Role.query.filter_by(name=name).first()
        if row is None:
            row = Role(name=name)
            db.session.add(row)
            db.session.commit()
        return row

    @classmethod
    def _user(cls, username, real_name, role, dept):
        row = User.query.filter_by(username=username).first()
        if row is None:
            row = User(username=username, password_hash="x")
            db.session.add(row)
        row.real_name = real_name
        row.role_id = role.id
        row.dept_id = dept.id
        row.status = "启用"
        row.must_change_password = False
        db.session.commit()
        return row

    @classmethod
    def _seed(cls):
        cls.staff_role = cls._role("D6员工")
        cls.manager_role = cls._role("部门经理")
        cls.gm_role = cls._role("总经理")
        cls.super_role = cls._role("超级管理员")
        cls.dept = Dept.query.filter_by(name="D6销售部").first()
        if cls.dept is None:
            cls.dept = Dept(name="D6销售部", sort=96, dept_type="sales")
            db.session.add(cls.dept)
            db.session.commit()
        for action in ("view", "edit"):
            row = Permission.query.filter_by(
                dept_id=cls.dept.id, module="customer", action=action
            ).first()
            if row is None:
                db.session.add(Permission(
                    dept_id=cls.dept.id, module="customer",
                    action=action, allowed=True,
                ))
        db.session.commit()
        cls.staff = cls._user(
            "d6_staff", "D6员工", cls.staff_role, cls.dept
        )
        cls.manager = cls._user(
            "d6_manager", "D6经理", cls.manager_role, cls.dept
        )
        cls.gm = cls._user("d6_gm", "D6总经理", cls.gm_role, cls.dept)
        cls.super = cls._user(
            "d6_super", "D6超管", cls.super_role, cls.dept
        )

    def setUp(self):
        db.session.rollback()
        ids = [
            row.id for row in Customer.query.filter(
                Customer.customer_no.like(NO + "%")
            ).all()
        ]
        if ids:
            CustomerFollowup.query.filter(
                CustomerFollowup.customer_id.in_(ids)
            ).delete(synchronize_session=False)
            Customer.query.filter(Customer.id.in_(ids)).delete(
                synchronize_session=False
            )
        HealthRuleConfig.query.delete()
        db.session.commit()

    def customer(self, no, *, followup_days_ago=None, stage="线索"):
        row = Customer(
            customer_no=NO + no,
            name="健康度客户" + no,
            std_name="健康度客户" + no,
            stage=stage,
            pool_status="private",
            owner_id=self.staff.id,
            owner_name=self.staff.real_name,
            dept_id=self.dept.id,
            created_at=datetime.now() - timedelta(days=400),
        )
        db.session.add(row)
        db.session.commit()
        if followup_days_ago is not None:
            db.session.add(CustomerFollowup(
                customer_id=row.id,
                follow_date=date.today() - timedelta(days=followup_days_ago),
                way="电话",
                content="健康度测试进展内容不少于十个字。",
                status="active",
            ))
            db.session.commit()
        db.session.expire_all()
        return db.session.get(Customer, row.id)

    def login(self, user):
        # 测试类长期持有 app context，而 Flask-Login 会把当前用户缓存在 g；
        # 连续模拟不同账号时必须先清缓存。
        from flask import g

        g.pop("_login_user", None)
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess.clear()
            sess["_user_id"] = str(user.id)
            sess["_fresh"] = True
        return client

    def test_default_four_dimensions_keep_original_score(self):
        customer = self.customer("DEFAULT", followup_days_ago=40)
        cfg = health.health_config()
        self.assertEqual(
            [row["code"] for row in cfg["dimensions"]],
            ["followup_freq", "stale_days", "stage", "deal"],
        )
        self.assertEqual(
            [row["weight"] for row in cfg["dimensions"]],
            [40.0, 25.0, 20.0, 15.0],
        )
        self.assertEqual(tuple(cfg["levels"]), (80.0, 60.0, 40.0))
        self.assertEqual(
            health.health_score(customer),
            (26, "停滞"),
            "默认四维算法与 0016 之前保持一致",
        )
        self.assertEqual(
            HealthRuleConfig.query.count(), 0,
            "只读评分不得把虚拟默认维度写库",
        )

    def test_add_dimension_and_weight_change_score(self):
        customer = self.customer("WEIGHT", followup_days_ago=1)
        before, _ = health.health_score(customer)
        row = health.add_dimension(
            "重点客户跟进", "followup_freq", 10,
            {"target": 1, "window_days": 30},
            updated_by=self.super.id,
        )
        db.session.commit()
        after_add, _ = health.health_score(customer)
        self.assertGreater(after_add, before)

        health.update_dimension(
            row.id, weight=20, updated_by=self.super.id
        )
        db.session.commit()
        after_weight, _ = health.health_score(customer)
        self.assertGreater(after_weight, after_add)

    def test_delete_or_disable_dimension_no_longer_scores(self):
        customer = self.customer("TOGGLE", followup_days_ago=1)
        base, _ = health.health_score(customer)
        row = health.add_dimension(
            "临时跟进维度", "followup_freq", 10,
            {"target": 1, "window_days": 30},
        )
        db.session.commit()
        with_dimension, _ = health.health_score(customer)
        self.assertGreater(with_dimension, base)

        health.update_dimension(row.id, enabled=False)
        db.session.commit()
        self.assertEqual(health.health_score(customer)[0], base)

        health.update_dimension(row.id, enabled=True)
        health.delete_dimension(row.id)
        db.session.commit()
        self.assertEqual(health.health_score(customer)[0], base)

    def test_each_dimension_uses_its_own_params(self):
        customer = self.customer("PARAMS", followup_days_ago=1)
        for row in health.list_dimensions():
            health.update_dimension(row["code"], weight=0)
        first = health.add_dimension(
            "单次触达", "followup_freq", 10,
            {"target": 1, "window_days": 30},
        )
        health.add_dimension(
            "高频维护", "followup_freq", 10,
            {"target": 2, "window_days": 30},
        )
        db.session.commit()
        initial, _ = health.health_score(customer)
        self.assertEqual(initial, 15, "10 分 + 10×1/2 = 15")

        health.update_dimension(
            first.id, params={"target": 4, "window_days": 30}
        )
        db.session.commit()
        changed, _ = health.health_score(customer)
        self.assertEqual(changed, 8, "第一条改为 target=4 后为 10×1/4 + 10×1/2 = 7.5")

    def test_dimension_validation_keeps_one_enabled(self):
        cases = (
            ("", "followup_freq", 10, {"target": 1, "window_days": 30}),
            ("指标错误", "bogus", 10, {}),
            ("权重错误", "deal", 101, {"window_days": 30}),
            ("参数错误", "stale_days", 10,
             {"full_days": 30, "half_days": 10, "zero_days": 20}),
        )
        for label, metric, weight, params in cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    health.add_dimension(label, metric, weight, params)
        self.assertEqual(
            HealthRuleConfig.query.count(), 0,
            "非法新增不得先写入四维默认行",
        )

        dimensions = health.list_dimensions()
        health.update_dimension(dimensions[0]["code"], weight=0)
        for row in dimensions[1:]:
            health.update_dimension(row["code"], enabled=False)
        db.session.commit()
        remaining = HealthRuleConfig.query.filter_by(enabled=True).all()
        self.assertEqual(len(remaining), 1)
        with self.assertRaises(ValueError):
            health.delete_dimension(remaining[0].id)
        with self.assertRaises(ValueError):
            health.update_dimension(remaining[0].id, enabled=False)

    def test_board_add_delete_http_and_non_admin_403(self):
        # P2-07：健康度规则控件已从客户看板迁入「系统设置→客户维护设置」
        #（仅超管可见），看板页不再出现规则入口；GM/超管的维护权限仍由
        # 服务端 _health_admin_guard 保证（下方超管 POST 用例覆盖）。
        gm_html = self.login(self.gm).get("/crm/board").get_data(as_text=True)
        self.assertNotIn("健康度规则", gm_html)
        manager_html = self.login(self.manager).get(
            "/crm/board"
        ).get_data(as_text=True)
        self.assertNotIn("健康度规则", manager_html)

        super_client = self.login(self.super)
        response = super_client.post(
            "/crm/health/dimensions/add",
            data={
                "label": "HTTP新增维度",
                "metric": "followup_freq",
                "weight": "8",
                "followup_target": "2",
                "followup_window_days": "45",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        row = HealthRuleConfig.query.filter_by(label="HTTP新增维度").first()
        self.assertIsNotNone(row)

        response = super_client.post(
            "/crm/health/dimensions/delete",
            data={"dimension_id": row.id},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(HealthRuleConfig, row.id))

        before = HealthRuleConfig.query.count()
        response = self.login(self.manager).post(
            "/crm/health/dimensions/add",
            data={
                "label": "越权维度",
                "metric": "deal",
                "weight": "10",
                "deal_window_days": "30",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(HealthRuleConfig.query.count(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
